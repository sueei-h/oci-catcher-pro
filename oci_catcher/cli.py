"""CLI entrypoint for OCI Catcher Pro v2: `run`, `setup`, `check`, `instances`, `discover`, `unlock`."""

from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path
import signal
import sys
from typing import List, Optional

from oci_catcher import __version__, timeutil
from oci_catcher.catcher import CatcherWorker
from oci_catcher.config import AppConfig, ConfigError, expand_path, load_config
from oci_catcher.log_utils import setup_logging
from oci_catcher.models import ExitCodes, QuotaLimits
from oci_catcher.oci_service import OciServiceWrapper
from oci_catcher.state import StateLockStore
from oci_catcher.telegram_bot import TelegramController

logger = logging.getLogger("oci_catcher.cli")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="oci-catcher-pro",
        description=(
            "OCI Catcher Pro v2 - High-efficiency Oracle Cloud instance hunter "
            "(Full AD Sweep, Adaptive AIMD Pacing, Quota Guard, Minimalist Telegram Bot)."
        ),
    )
    parser.add_argument("--version", action="version", version=f"oci-catcher-pro {__version__}")
    parser.add_argument("-c", "--config", type=Path, default=None, help="Path to config.yaml or .env")
    parser.add_argument("-e", "--env-file", type=Path, default=None, help="Path to .env file")
    parser.add_argument("-p", "--profile", type=str, default=None, help="Run only one named profile")

    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="Start hunting OCI instances (default)")
    run_p.add_argument("--unlock", action="store_true", help="Clear existing .caught.lock before running")
    run_p.add_argument(
        "--exit-on-complete",
        action="store_true",
        help="Exit process immediately after all profiles finish instead of keeping Telegram Bot online",
    )

    sub.add_parser("setup", help="Interactive step-by-step setup wizard")
    sub.add_parser("check", help="Read-only check of OCI API credentials, Home Region, and Free Tier Quota")
    sub.add_parser("instances", help="List active instances and Public IPs across configured OCI accounts")

    disc_p = sub.add_parser("discover", help="Auto-discover OCIDs from OCI API and print .env template")
    disc_p.add_argument("--os", default="Canonical Ubuntu", help="Operating system name")
    disc_p.add_argument("--shape", default="VM.Standard.A1.Flex", help="Target compute shape")

    sub.add_parser("unlock", help="Clear .caught.lock files to allow hunting new instances")

    return parser


def _filter_profiles(app_cfg: AppConfig, profile_filter: Optional[str]) -> None:
    if not profile_filter:
        return
    matched = [p for p in app_cfg.profiles if p.name == profile_filter]
    if not matched:
        available = ", ".join(p.name for p in app_cfg.profiles)
        raise ConfigError(f"Khong tim thay profile '{profile_filter}'. Hien co: {available}")
    app_cfg.profiles = matched


def cmd_check(app_cfg: AppConfig) -> int:
    """Read-only diagnostic check of credentials, Home Region, and Free-Tier Quota usage."""
    all_ok = True
    for prof in app_cfg.profiles:
        print("\n" + "=" * 64)
        print(f" PROFILE: {prof.name} | Target: {prof.primary_shape_spec().label()}")
        print("=" * 64)
        try:
            svc = OciServiceWrapper(prof)
            comp_id = prof.compartment_id or svc.tenancy_id
            snap = svc.audit_tenancy_resources(compartment_id=comp_id)
            limits = QuotaLimits.for_tier(prof.account_tier)

            print("  [OK] Xac thuc OCI thanh cong")
            print(f"  Tenancy        : {snap.tenancy_name} ({svc.tenancy_id})")
            if snap.account_email:
                print(f"  Email          : {snap.account_email}")
            print(f"  Region         : {snap.region}")
            if snap.home_region:
                home_status = (
                    "OK (Home Region)"
                    if snap.is_home_region
                    else f"WARNING: Khac Home Region ({snap.home_region})"
                )
                print(f"  Home Region    : {snap.home_region} -> {home_status}")
            print(f"  ADs ({len(snap.availability_domains)})        : {', '.join(snap.availability_domains)}")
            print(f"  Speed Mode     : {prof.speed_mode.value} ({prof.retry_min_seconds:g}s-{prof.retry_max_seconds:g}s, sweep_ads={prof.sweep_all_ads})")
            print(f"  Account Tier   : {prof.account_tier.value}")
            print(
                f"  ARM A1 Used    : {snap.active_a1_ocpus:g}/{limits.max_a1_ocpus:g} OCPU | "
                f"{snap.active_a1_memory_gb:g}/{limits.max_a1_memory_gb:g} GB RAM"
            )
            print(f"  AMD Micro Used : {snap.active_e2_micro_count}/{limits.max_e2_micro_instances}")
            print(
                f"  Storage Used   : {snap.used_storage_gb}/{limits.max_total_storage_gb} GB "
                f"(Free: {max(0, limits.max_total_storage_gb - snap.used_storage_gb)} GB)"
            )

            subnet_id, subnet_label = svc.discover_subnet(comp_id, want_public=prof.assign_public_ip)
            print(f"  Public Subnet  : {subnet_label} -> {subnet_id}")

            if not prof.boot_volume_id:
                img_id, img_label = svc.discover_image(
                    comp_id, prof.shape, prof.operating_system, prof.operating_system_version
                )
                print(f"  OS Image       : {img_label} -> {img_id}")

            for spec in prof.all_shape_specs():
                svc.validate_quota_guard(snap, spec, prof.boot_volume_gb, prof.boot_volume_id)
            print(f"  Quota Guard    : PASS - San sang san '{prof.display_name}'")
        except Exception as exc:
            all_ok = False
            print(f"  [ERROR] {exc}", file=sys.stderr)

    return ExitCodes.SUCCESS if all_ok else ExitCodes.USAGE_OR_CONFIG_ERROR


def cmd_instances(app_cfg: AppConfig) -> int:
    """List active compute instances and their Public IPs across configured profiles."""
    for prof in app_cfg.profiles:
        print(f"\n[{prof.name}]")
        try:
            svc = OciServiceWrapper(prof)
            comp_id = prof.compartment_id or svc.tenancy_id
            snap = svc.audit_tenancy_resources(compartment_id=comp_id, include_ips=True)
            print(f"Account: {snap.tenancy_name} ({snap.region}) | Active instances: {len(snap.instances)}")
            for inst in snap.instances:
                print(
                    f"  - {inst.display_name} | {inst.shape} ({inst.ocpus:g} OCPU / {inst.memory_gb:g} GB) | "
                    f"{inst.lifecycle_state} | Public IP: {inst.public_ip or '-'} | Private IP: {inst.private_ip or '-'}"
                )
        except Exception as exc:
            print(f"  [ERROR] {exc}", file=sys.stderr)
            return ExitCodes.USAGE_OR_CONFIG_ERROR
    return ExitCodes.SUCCESS


def cmd_discover(app_cfg: AppConfig, os_name: str, shape: str) -> int:
    """Auto-discover OCIDs directly from OCI API and output clean .env lines."""
    prof = app_cfg.profiles[0]
    svc = OciServiceWrapper(prof)
    comp_id = prof.compartment_id or svc.tenancy_id
    ads = svc.list_availability_domains()
    subnet_id, subnet_label = svc.discover_subnet(comp_id, want_public=True)
    img_id, img_label = svc.discover_image(comp_id, shape, os_name)
    home = svc.get_home_region() or svc.region

    ssh_line = 'SSH_KEY_FILE="~/.ssh/id_ed25519.pub"'
    for cand in ("~/.ssh/id_ed25519.pub", "~/.ssh/id_rsa.pub"):
        if expand_path(cand).is_file():
            ssh_line = f'SSH_KEY_FILE="{cand}"'
            break

    default_ocpus = 1 if shape == "VM.Standard.E2.1.Micro" else 2
    default_mem = 1 if shape == "VM.Standard.E2.1.Micro" else 12

    print(f"# Auto-Discovered Config (Region: {svc.region} | Home: {home})")
    print(f'OCI_CONFIG_FILE="{prof.oci_config_file}"')
    print(f'OCI_PROFILE="{prof.oci_profile}"')
    print(f'COMPARTMENT_ID="{comp_id}"')
    print(f'AVAILABILITY_DOMAINS="{",".join(ads)}"')
    print(f'SUBNET_ID="{subnet_id}"  # {subnet_label}')
    print(f'IMAGE_ID="{img_id}"  # {img_label}')
    print(ssh_line)
    print('DISPLAY_NAME="oci-free-1"')
    print(f'SHAPE="{shape}"')
    print(f"OCPUS={default_ocpus}")
    print(f"MEMORY_GB={default_mem}")
    print('ACCOUNT_TIER="free_new"')
    print('SPEED_MODE="adaptive"')
    print('SWEEP_ALL_ADS="true"')
    print("RETRY_MIN=12")
    print("RETRY_MAX=35")
    print('TELEGRAM_BOT_TOKEN=""')
    print('TELEGRAM_CHAT_ID=""')
    return ExitCodes.SUCCESS


def cmd_unlock(app_cfg: AppConfig, quiet: bool = False) -> int:
    store = StateLockStore(app_cfg.state_dir)
    removed = 0
    for prof in app_cfg.profiles:
        if store.clear_lock(prof.name, prof.display_name):
            removed += 1
            if not quiet:
                print(f"Da mo khoa .caught.lock cho profile '{prof.name}' ({prof.display_name}).")
    if removed == 0 and not quiet:
        print("Khong co file khoa .caught.lock nao can xoa.")
    return ExitCodes.SUCCESS


async def _run_async(app_cfg: AppConfig, unlock: bool = False, exit_on_complete: bool = False) -> int:
    if unlock:
        cmd_unlock(app_cfg, quiet=False)

    store = StateLockStore(app_cfg.state_dir)
    workers: List[CatcherWorker] = [
        CatcherWorker(profile_cfg=prof, state_store=store)
        for prof in app_cfg.profiles
    ]

    shutdown_event = asyncio.Event()

    def _request_shutdown() -> None:
        logger.info("Nhan tin hieu dung he thong, dang dong an toan...")
        for w in workers:
            w.stop()
        shutdown_event.set()

    tg = TelegramController(
        config=app_cfg.telegram,
        workers=workers,
        state_store=store,
        shutdown_callback=_request_shutdown,
        config_path=app_cfg.source_path,
    )
    for w in workers:
        w.callbacks = tg

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, _request_shutdown)
            except NotImplementedError:
                signal.signal(sig, lambda *_: _request_shutdown())

    await tg.start()
    try:
        async def _staggered_start(idx: int, worker: CatcherWorker) -> bool:
            if idx > 0 and len(workers) > 1:
                await asyncio.sleep(min(10.0, idx * 1.0))
            return await worker.run()

        for idx, w in enumerate(workers):
            w._active_task = asyncio.create_task(_staggered_start(idx, w))

        results = await asyncio.gather(*(w._active_task for w in workers if w._active_task), return_exceptions=True)

        keep_alive = (
            tg.enabled
            and app_cfg.telegram.interactive_commands
            and app_cfg.telegram.keep_bot_alive
            and not exit_on_complete
            and not shutdown_event.is_set()
        )
        if keep_alive:
            logger.info(
                "Tat ca worker da hoan tat vong hien tai. Giu Telegram Bot truc tuyen de quan ly "
                "(/instances, /quota, /name, /unlock, /resume, /stopbot)."
            )
            await shutdown_event.wait()
    finally:
        await tg.stop()

    any_crash = any(isinstance(r, BaseException) for r in results)
    if any_crash:
        for r in results:
            if isinstance(r, BaseException):
                logger.exception("Loi he thong trong worker:", exc_info=r)
        return ExitCodes.RUNTIME_CRASH

    all_succeeded = all(w.stats.status == "CAUGHT" for w in workers)
    if all_succeeded or shutdown_event.is_set():
        return ExitCodes.SUCCESS

    return ExitCodes.FATAL_OCI_ERROR


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command or "run"

    if cmd == "setup":
        from oci_catcher.wizard import run_interactive_wizard
        return run_interactive_wizard()

    try:
        app_cfg = load_config(config_path=args.config, env_path=args.env_file)
        _filter_profiles(app_cfg, args.profile)
        timeutil.set_timezone(app_cfg.timezone)
    except ConfigError as exc:
        print(f"[CONFIG ERROR] {exc}", file=sys.stderr)
        return ExitCodes.USAGE_OR_CONFIG_ERROR
    except Exception as exc:
        print(f"[ERROR] Khong the doc cau hinh: {exc}", file=sys.stderr)
        return ExitCodes.USAGE_OR_CONFIG_ERROR

    if cmd == "discover":
        try:
            return cmd_discover(app_cfg, os_name=args.os, shape=args.shape)
        except Exception as exc:
            print(f"[ERROR] Auto-discover that bai: {exc}", file=sys.stderr)
            return ExitCodes.USAGE_OR_CONFIG_ERROR

    setup_logging(log_dir=app_cfg.log_dir, level=app_cfg.log_level)

    if cmd == "check":
        print(f"Display timezone: {timeutil.get_timezone_name()} ({timeutil.offset_label()}) | Now: {timeutil.fmt_full()}")
        return cmd_check(app_cfg)
    if cmd == "instances":
        return cmd_instances(app_cfg)
    if cmd == "unlock":
        return cmd_unlock(app_cfg)

    unlock_flag = getattr(args, "unlock", False)
    exit_flag = getattr(args, "exit_on_complete", False)
    try:
        return asyncio.run(_run_async(app_cfg, unlock=unlock_flag, exit_on_complete=exit_flag))
    except KeyboardInterrupt:
        return ExitCodes.SUCCESS


if __name__ == "__main__":
    sys.exit(main())
