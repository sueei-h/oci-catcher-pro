"""CLI interface for OCI Catcher Pro: `run`, `check`, `discover`, and `unlock`."""

from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path
import signal
import sys
from typing import List, Optional

from oci_catcher import __version__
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
            "OCI Catcher Pro — Tool săn VPS Oracle Cloud (ARM A1.Flex & AMD E2.1.Micro) "
            "thế hệ mới với Auto-Discovery, Quota Guard chống trừ tiền & Telegram Bot 2 chiều."
        ),
    )
    parser.add_argument("--version", action="version", version=f"oci-catcher-pro {__version__}")
    parser.add_argument(
        "-c", "--config",
        type=Path,
        default=None,
        help="Đường dẫn tới file config.yaml (đa tài khoản) hoặc .env",
    )
    parser.add_argument(
        "-e", "--env-file",
        type=Path,
        default=None,
        help="Đường dẫn tới file .env (mặc định tự tìm config.yaml rồi tới .env)",
    )
    parser.add_argument(
        "-p", "--profile",
        type=str,
        default=None,
        help="Chỉ chạy riêng 1 tên profile cụ thể trong config.yaml",
    )

    sub = parser.add_subparsers(dest="command")

    # `run` (default)
    run_p = sub.add_parser("run", help="Bắt đầu săn instance OCI (mặc định)")
    run_p.add_argument(
        "--unlock",
        action="store_true",
        help="Xóa file khóa .caught.lock cũ trước khi chạy nếu muốn săn lại",
    )

    # `check` (read-only audit)
    sub.add_parser(
        "check",
        help="Kiểm tra kết nối API Key, Home Region, ADs và hạn mức Quota hiện tại (Read-only)",
    )

    # `discover` (auto-generate ready-to-use .env)
    disc_p = sub.add_parser(
        "discover",
        help="Tự động dò tìm toàn bộ OCID (Compartment, ADs, Public Subnet, Image) và in ra mẫu .env",
    )
    disc_p.add_argument("--os", default="Canonical Ubuntu", help="Tên hệ điều hành (mặc định: 'Canonical Ubuntu')")
    disc_p.add_argument("--shape", default="VM.Standard.A1.Flex", help="Shape cần dò Image (mặc định: VM.Standard.A1.Flex)")

    # `unlock`
    sub.add_parser("unlock", help="Xóa khóa .caught.lock để cho phép săn máy mới")

    # `setup` (Interactive step-by-step wizard — no nano required!)
    sub.add_parser(
        "setup",
        help="Trình cài đặt tương tác hỏi-đáp từng bước (Dán thẳng key & config, không cần dùng nano)",
    )

    return parser


def _filter_profiles(app_cfg: AppConfig, profile_filter: Optional[str]) -> None:
    if not profile_filter:
        return
    matched = [p for p in app_cfg.profiles if p.name == profile_filter]
    if not matched:
        available = ", ".join(p.name for p in app_cfg.profiles)
        raise ConfigError(f"Không tìm thấy profile '{profile_filter}'. Các profile hiện có: {available}")
    app_cfg.profiles = matched


def cmd_check(app_cfg: AppConfig) -> int:
    """Read-only diagnostic check of credentials, Home Region, and Free-Tier Quota usage."""
    all_ok = True
    for prof in app_cfg.profiles:
        print(f"\n══════════════════════════════════════════════════════════════")
        print(f" 🔍 KIỂM TRA PROFILE: {prof.name} (Shape mục tiêu: {prof.primary_shape_spec().label()})")
        print(f"══════════════════════════════════════════════════════════════")
        try:
            svc = OciServiceWrapper(prof)
            comp_id = prof.compartment_id or svc.tenancy_id
            snap = svc.audit_tenancy_resources(compartment_id=comp_id)
            limits = QuotaLimits.for_tier(prof.account_tier)

            print(f"  ✅ Xác thực OCI thành công!")
            print(f"  • Tenancy       : {snap.tenancy_name} ({svc.tenancy_id})")
            print(f"  • Region        : {snap.region}")
            if snap.home_region:
                home_badge = "✅ ĐÚNG Home Region (Miễn phí Always Free)" if snap.is_home_region else f"⚠️ KHÁC Home Region ({snap.home_region}) - Coi chừng phát sinh phí!"
                print(f"  • Home Region   : {snap.home_region} -> {home_badge}")
            print(f"  • ADs ({len(snap.availability_domains)})       : {', '.join(snap.availability_domains)}")
            print(f"  • Hạn mức bảo vệ: {prof.account_tier.value}")
            print(f"  • ARM A1 đang có: {snap.active_a1_ocpus:g}/{limits.max_a1_ocpus:g} OCPU | {snap.active_a1_memory_gb:g}/{limits.max_a1_memory_gb:g} GB RAM")
            print(f"  • AMD Micro có  : {snap.active_e2_micro_count}/{limits.max_e2_micro_instances} máy")
            print(f"  • Ổ cứng đã dùng: {snap.used_storage_gb}/{limits.max_total_storage_gb} GB (Còn trống {max(0, limits.max_total_storage_gb - snap.used_storage_gb)} GB)")

            subnet_id, subnet_label = svc.discover_subnet(comp_id, want_public=prof.assign_public_ip)
            print(f"  • Public Subnet : {subnet_label} -> {subnet_id}")

            if not prof.boot_volume_id:
                img_id, img_label = svc.discover_image(comp_id, prof.shape, prof.operating_system, prof.operating_system_version)
                print(f"  • OS Image gợi ý: {img_label} -> {img_id}")

            svc.validate_quota_guard(snap, prof.primary_shape_spec(), prof.boot_volume_gb, prof.boot_volume_id)
            print(f"  🛡️ Quota Guard  : ĐẠT — Sẵn sàng săn '{prof.display_name}' an toàn 100%!")
        except Exception as exc:
            all_ok = False
            print(f"  ❌ LỖI KIỂM TRA : {exc}", file=sys.stderr)

    return ExitCodes.SUCCESS if all_ok else ExitCodes.USAGE_OR_CONFIG_ERROR


def cmd_discover(app_cfg: AppConfig, os_name: str, shape: str) -> int:
    """Print ready-to-paste `.env` configuration discovered directly from OCI API."""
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

    print(f"# ── OCI Catcher Pro Auto-Discovered Config (Region: {svc.region} | Home: {home}) ──")
    print(f'OCI_CONFIG_FILE="{prof.oci_config_file}"')
    print(f'OCI_PROFILE="{prof.oci_profile}"')
    print(f'COMPARTMENT_ID="{comp_id}"')
    print(f'AVAILABILITY_DOMAINS="{",".join(ads)}"')
    print(f'SUBNET_ID="{subnet_id}"  # {subnet_label}')
    print(f'IMAGE_ID="{img_id}"  # {img_label}')
    print(ssh_line)
    print(f'DISPLAY_NAME="oci-free-1"')
    print(f'SHAPE="{shape}"')
    print(f"OCPUS={default_ocpus}")
    print(f"MEMORY_GB={default_mem}")
    print('ACCOUNT_TIER="free_new"  # Đổi thành payg_free_guard hoặc free_legacy nếu acc có 4 OCPU / 24 GB')
    print("RETRY_MIN=60")
    print("RETRY_MAX=120")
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
                print(f"🔓 Đã mở khóa .caught.lock cho profile '{prof.name}' ({prof.display_name}).")
    if removed == 0 and not quiet:
        print("ℹ️ Không có file khóa .caught.lock nào cần xóa.")
    return ExitCodes.SUCCESS


async def _run_async(app_cfg: AppConfig, unlock: bool = False) -> int:
    if unlock:
        cmd_unlock(app_cfg, quiet=False)

    store = StateLockStore(app_cfg.state_dir)
    workers: List[CatcherWorker] = [
        CatcherWorker(profile_cfg=prof, state_store=store)
        for prof in app_cfg.profiles
    ]
    tg = TelegramController(config=app_cfg.telegram, workers=workers)
    for w in workers:
        w.callbacks = tg

    # Graceful shutdown on SIGINT / SIGTERM
    loop = asyncio.get_running_loop()

    def _request_shutdown() -> None:
        logger.info("Nhận tín hiệu dừng hệ thống (SIGINT/SIGTERM), đang đóng an toàn...")
        for w in workers:
            w.stop()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, _request_shutdown)
            except NotImplementedError:
                # Windows ProactorEventLoop fallback
                signal.signal(sig, lambda *_: _request_shutdown())

    await tg.start()
    try:
        results = await asyncio.gather(*(w.run() for w in workers), return_exceptions=True)
    finally:
        await tg.stop()

    any_crash = any(isinstance(r, BaseException) for r in results)
    if any_crash:
        for r in results:
            if isinstance(r, BaseException):
                logger.exception("Lỗi hệ thống không mong muốn trong worker:", exc_info=r)
        return ExitCodes.RUNTIME_CRASH

    all_succeeded = all(r is True for r in results)
    if all_succeeded:
        return ExitCodes.SUCCESS

    # Stopped cleanly due to non-retryable OCI fatal / quota guard error -> Exit 78 so Systemd won't restart-loop!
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
    except ConfigError as exc:
        print(f"❌ Lỗi cấu hình: {exc}", file=sys.stderr)
        return ExitCodes.USAGE_OR_CONFIG_ERROR
    except Exception as exc:
        print(f"❌ Không thể đọc cấu hình: {exc}", file=sys.stderr)
        return ExitCodes.USAGE_OR_CONFIG_ERROR

    if cmd == "discover":
        try:
            return cmd_discover(app_cfg, os_name=args.os, shape=args.shape)
        except Exception as exc:
            print(f"❌ Lỗi auto-discover: {exc}", file=sys.stderr)
            return ExitCodes.USAGE_OR_CONFIG_ERROR

    setup_logging(log_dir=app_cfg.log_dir, level=app_cfg.log_level)

    if cmd == "check":
        return cmd_check(app_cfg)
    if cmd == "unlock":
        return cmd_unlock(app_cfg)

    unlock_flag = getattr(args, "unlock", False)
    try:
        return asyncio.run(_run_async(app_cfg, unlock=unlock_flag))
    except KeyboardInterrupt:
        return ExitCodes.SUCCESS


if __name__ == "__main__":
    sys.exit(main())
