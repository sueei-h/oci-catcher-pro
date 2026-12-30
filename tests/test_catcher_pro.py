"""Comprehensive unit & integration test suite for OCI Catcher Pro v2.0."""

from __future__ import annotations

import asyncio
from pathlib import Path
import random
import re
import tempfile
from types import SimpleNamespace
import unittest

import oci

from oci_catcher import timeutil
from oci_catcher.catcher import CatcherWorker
from oci_catcher.classifier import classify_oci_exception
from oci_catcher.config import (
    ConfigError,
    TargetProfileConfig,
    TelegramConfig,
    load_from_env,
    load_from_yaml,
    persist_timezone,
)
from oci_catcher.models import (
    AccountTier,
    CaughtInstance,
    ClassifiedError,
    FaultDomainMode,
    InstanceSummary,
    RetryCategory,
    ShapeSpec,
    SpeedMode,
    TenancySnapshot,
)
from oci_catcher.oci_service import OciServiceWrapper, ResolvedLaunchPlan
from oci_catcher.pacing import AdaptivePacer
from oci_catcher.state import StateLockStore
from oci_catcher.telegram_bot import TelegramController


# Unicode ranges covering emojis, dingbats, symbols, and pictographs
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0000FE0F"
    "]"
)


def _make_service_error(
    status: int, code: str, message: str, headers: dict[str, str] | None = None
) -> oci.exceptions.ServiceError:
    return oci.exceptions.ServiceError(
        status=status,
        code=code,
        headers=headers or {},
        message=message,
    )


class TestErrorClassifierV2(unittest.TestCase):
    def test_capacity_on_500_400_503(self) -> None:
        for status, code, msg in [
            (500, "InternalError", "Out of host capacity."),
            (400, "InvalidParameter", "Out of capacity for shape VM.Standard.A1.Flex"),
            (503, "ServiceUnavailable", "Insufficient capacity in availability domain"),
        ]:
            res = classify_oci_exception(_make_service_error(status, code, msg))
            self.assertEqual(res.category, RetryCategory.OUT_OF_CAPACITY)
            self.assertTrue(res.is_retryable)

    def test_throttled_429_extracts_retry_after(self) -> None:
        e429 = classify_oci_exception(
            _make_service_error(
                429,
                "TooManyRequests",
                "Too many requests for the user",
                headers={"Retry-After": "42"},
            )
        )
        self.assertEqual(e429.category, RetryCategory.THROTTLED)
        self.assertEqual(e429.retry_after, 42.0)
        self.assertTrue(e429.is_retryable)

    def test_5xx_never_false_positive_fatal(self) -> None:
        # Even if a 500 error message contains words like "service limit" or "not found",
        # HTTP >= 500 is an Oracle server error and MUST remain retryable!
        e500 = classify_oci_exception(
            _make_service_error(500, "InternalError", "Backend host pool service limit check not found")
        )
        self.assertEqual(e500.category, RetryCategory.SERVER_ERROR)
        self.assertTrue(e500.is_retryable)

    def test_limit_exceeded_sets_reconciliation_flag(self) -> None:
        elim = classify_oci_exception(
            _make_service_error(400, "LimitExceeded", "The following service limits were exceeded: standard-a1-core-count")
        )
        self.assertEqual(elim.category, RetryCategory.FATAL)
        self.assertTrue(elim.is_limit_exceeded)
        self.assertIsNotNone(elim.hint)

    def test_fatal_4xx_errors(self) -> None:
        for status, code, msg in [
            (401, "NotAuthenticated", "Authentication failed"),
            (404, "NotAuthorizedOrNotFound", "Resource not found"),
            (400, "InvalidParameter", "Invalid image OCID"),
        ]:
            res = classify_oci_exception(_make_service_error(status, code, msg))
            self.assertEqual(res.category, RetryCategory.FATAL)
            self.assertFalse(res.is_retryable)
            self.assertIsNotNone(res.hint)


class TestAdaptivePacer(unittest.TestCase):
    def test_aimd_acceleration_and_429_retry_after_recovery(self) -> None:
        pacer = AdaptivePacer(
            speed_mode=SpeedMode.ADAPTIVE,
            min_seconds=10.0,
            max_seconds=30.0,
            ad_step_seconds=1.5,
            backoff_429_multiplier=1.5,
            max_backoff_seconds=120.0,
            rng=random.Random(7),
        )
        initial_base = pacer.current_base_delay

        # Repeated clean capacity responses accelerate base delay toward min_seconds (10s)
        for _ in range(8):
            d = pacer.record_outcome_and_get_delay(RetryCategory.OUT_OF_CAPACITY)
            self.assertTrue(10.0 <= d <= 34.0)
        self.assertLessEqual(pacer.current_base_delay, initial_base)
        self.assertAlmostEqual(pacer.current_base_delay, 10.0, delta=2.0)

        # HTTP 429 with Retry-After=45 steps base up to at least 45s without freezing for 10 mins
        d_429 = pacer.record_outcome_and_get_delay(RetryCategory.THROTTLED, retry_after=45.0)
        self.assertTrue(pacer.in_cooldown)
        self.assertGreaterEqual(d_429, 40.0)
        self.assertLessEqual(d_429, 120.0)

        # Clean responses smoothly decay back into normal band
        for _ in range(5):
            pacer.record_outcome_and_get_delay(RetryCategory.OUT_OF_CAPACITY)
        self.assertFalse(pacer.in_cooldown)
        self.assertLessEqual(pacer.current_base_delay, 30.0)

        # Network timeout uses fast idempotent retry (5-10s)
        d_net = pacer.record_outcome_and_get_delay(RetryCategory.NETWORK_ERROR)
        self.assertTrue(5.0 <= d_net <= 10.0)


class FakeOciServiceV2:
    """Scriptable fake OCI service recording (ad, shape, token, fd) calls."""

    def __init__(
        self,
        cfg: TargetProfileConfig,
        outcomes: list[object],
        preflight_failures: int = 0,
        reconciled_instance: object | None = None,
    ) -> None:
        self.cfg = cfg
        self.tenancy_id = "ocid1.tenancy.oc1..demo"
        self.outcomes = list(outcomes)
        self.preflight_failures = preflight_failures
        self.reconciled_instance = reconciled_instance
        self.calls: list[tuple[str, str, str, str | None]] = []

    def prepare_launch_plan(self) -> ResolvedLaunchPlan:
        if self.preflight_failures > 0:
            self.preflight_failures -= 1
            raise oci.exceptions.RequestException("Temporary boot DNS timeout")

        snap = TenancySnapshot(
            tenancy_name="demo-cloud",
            account_email="admin@example.com",
            region="ap-tokyo-1",
            home_region="ap-tokyo-1",
            availability_domains=["JP:AP-TOKYO-1-AD-1", "JP:AP-TOKYO-1-AD-2"],
            instances=[
                InstanceSummary(
                    id="ocid1.instance.oc1..existing",
                    display_name="web-1",
                    shape="VM.Standard.E2.1.Micro",
                    ocpus=1.0,
                    memory_gb=1.0,
                    lifecycle_state="RUNNING",
                    availability_domain="JP:AP-TOKYO-1-AD-1",
                    public_ip="140.83.1.2",
                )
            ],
        )
        return ResolvedLaunchPlan(
            compartment_id=self.tenancy_id,
            availability_domains=snap.availability_domains,
            subnet_id="ocid1.subnet.oc1..demo",
            subnet_name="public-subnet",
            image_id="ocid1.image.oc1..demo",
            image_name="Ubuntu-24.04-aarch64",
            boot_volume_id=None,
            boot_volume_gb=None,
            assign_public_ip=True,
            ssh_authorized_keys="ssh-ed25519 AAAA test",
            user_data_b64=None,
            snapshot=snap,
        )

    def audit_tenancy_resources(
        self, compartment_id: str, availability_domains: object = None, include_ips: bool = False
    ) -> TenancySnapshot:
        return self.prepare_launch_plan().snapshot

    def validate_quota_guard(
        self, snapshot: TenancySnapshot, shape_spec: ShapeSpec, boot_volume_gb: object, boot_volume_id: object
    ) -> None:
        if (shape_spec.ocpus or 0) > 4:
            raise ConfigError("Vuot tran 4 OCPU")

    def find_instance_by_name(self, compartment_id: str, display_name: str) -> object | None:
        return self.reconciled_instance

    def launch_once(
        self,
        plan: ResolvedLaunchPlan,
        availability_domain: str,
        shape_spec: ShapeSpec,
        opc_retry_token: str,
        fault_domain: str | None = None,
    ) -> object:
        self.calls.append((availability_domain, shape_spec.compact_label(), opc_retry_token, fault_domain))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def wait_for_instance_ips(
        self, compartment_id: str, instance_id: str, max_wait_seconds: int = 75
    ) -> tuple[str, str, str]:
        return "152.67.200.99", "10.0.0.25", "RUNNING"


class TestCatcherEngineV2(unittest.TestCase):
    def test_full_ad_sweep_cascade_idempotent_retry_and_resilient_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateLockStore(Path(tmp))
            cfg = TargetProfileConfig(
                name="acc1",
                display_name="arm-v2",
                ssh_public_key="ssh-ed25519 AAAA test",
                ocpus=4.0,
                memory_gb=24.0,
                fallback_shapes=[ShapeSpec("VM.Standard.A1.Flex", 2.0, 12.0)],
                sweep_all_ads=True,
                fault_domain_mode=FaultDomainMode.HYBRID,
                speed_mode=SpeedMode.TURBO,
            )

            outcomes = [
                # Cycle 1 (odd -> fd=None), sweeps AD-1 (4C/24G), AD-2 (4C/24G), AD-1 (2C/12G), AD-2 (2C/12G):
                _make_service_error(500, "InternalError", "Out of host capacity."),  # 0: AD-1, 4C/24G
                oci.exceptions.RequestException("Socket reset mid-flight"),          # 1: AD-2, 4C/24G -> triggers idempotent lock!
                # Idempotent retry MUST resend exact same AD-2, 4C/24G, token, fd=None:
                _make_service_error(500, "InternalError", "Out of host capacity."),  # 2: AD-2, 4C/24G (resent!)
                # Cycle 2 (even -> explicit FD, rotated start AD -> starts at AD-2!):
                _make_service_error(500, "InternalError", "Out of host capacity."),  # 3: AD-2, 4C/24G, FD-1
                _make_service_error(500, "InternalError", "Out of host capacity."),  # 4: AD-1, 4C/24G, FD-2
                SimpleNamespace(id="ocid1.instance.oc1..caught_v2", lifecycle_state="PROVISIONING"),  # 5: AD-2, 2C/12G, FD-1 -> CAUGHT!
            ]
            fake_svc = FakeOciServiceV2(cfg, outcomes, preflight_failures=1)
            worker = CatcherWorker(
                profile_cfg=cfg,
                state_store=store,
                service_factory=lambda _: fake_svc,  # type: ignore[arg-type]
            )

            async def _fast_sleep(_sec: float) -> None:
                await asyncio.sleep(0.001)

            worker._interruptible_sleep = _fast_sleep  # type: ignore[method-assign]

            ok = asyncio.run(worker.run())
            self.assertTrue(ok)
            self.assertEqual(worker.stats.status, "CAUGHT")
            self.assertEqual(len(fake_svc.calls), 6)

            # Call 1 (network error) and Call 2 (idempotent recovery) have IDENTICAL AD, Shape, Token, and FD
            self.assertEqual(fake_svc.calls[1], fake_svc.calls[2])

            # Cycle 2 rotated starting AD to AD-2 and used explicit Fault Domain (HYBRID even cycle)
            self.assertTrue(fake_svc.calls[3][0].endswith("AD-2"))
            self.assertEqual(fake_svc.calls[3][3], "FAULT-DOMAIN-1")

            # Cycle 2 cascaded to 2C/12G fallback inside the same cycle and caught!
            self.assertEqual(fake_svc.calls[5][1], "A1.Flex 2C/12G")

            saved = store.read_caught("acc1", "arm-v2")
            self.assertIsNotNone(saved)
            assert saved is not None
            self.assertEqual(saved["public_ip"], "152.67.200.99")
            self.assertTrue((Path(tmp) / "caught_history.jsonl").is_file())

    def test_live_reconciliation_recovers_dropped_launch_on_limit_exceeded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateLockStore(Path(tmp))
            cfg = TargetProfileConfig(
                name="acc1",
                display_name="arm-reconciled",
                ssh_public_key="ssh-ed25519 AAAA test",
                ocpus=4.0,
                memory_gb=24.0,
            )
            reconciled_vm = SimpleNamespace(
                id="ocid1.instance.oc1..recovered777",
                lifecycle_state="RUNNING",
                availability_domain="JP:AP-TOKYO-1-AD-1",
            )
            outcomes = [
                _make_service_error(400, "LimitExceeded", "Service limit standard-a1-core-count exceeded"),
            ]
            fake_svc = FakeOciServiceV2(cfg, outcomes, reconciled_instance=reconciled_vm)
            worker = CatcherWorker(
                profile_cfg=cfg,
                state_store=store,
                service_factory=lambda _: fake_svc,  # type: ignore[arg-type]
            )
            ok = asyncio.run(worker.run())
            self.assertTrue(ok)
            self.assertEqual(worker.stats.status, "CAUGHT")
            assert worker.stats.caught is not None
            self.assertEqual(worker.stats.caught.instance_id, "ocid1.instance.oc1..recovered777")


class TestMinimalistZeroIconTelegramUI(unittest.TestCase):
    def test_zero_icons_in_dashboard_alerts_reports_and_keyboards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateLockStore(Path(tmp))
            cfg = TargetProfileConfig(
                name="vip<1>",
                display_name="node&1",
                ssh_public_key="ssh-ed25519 AAAA",
            )
            fake_svc = FakeOciServiceV2(cfg, [])
            worker = CatcherWorker(
                profile_cfg=cfg,
                state_store=store,
                service_factory=lambda _: fake_svc,  # type: ignore[arg-type]
            )
            tg = TelegramController(
                TelegramConfig(bot_token="xxxx", chat_id="xxxx"),
                [worker],
                state_store=store,
            )

            dashboard = tg.render_dashboard()
            help_txt = tg._render_help_text()
            logs_txt = tg._render_logs_report(10)
            quota_txt = asyncio.run(tg._render_quota_report([worker]))
            inst_txt = asyncio.run(tg._render_instances_report([worker]))
            kb = tg._build_dashboard_keyboard()

            self.assertIn("OCI CATCHER", dashboard)
            self.assertIn("vip&lt;1&gt;", dashboard)
            self.assertIn("node&amp;1", dashboard)

            # Verify strictly ZERO emojis / decorative icons across all Telegram views & buttons!
            for sample in (dashboard, help_txt, logs_txt, quota_txt, inst_txt):
                self.assertIsNone(_EMOJI_RE.search(sample), f"Found unexpected icon in:\n{sample}")

            for row in kb["inline_keyboard"]:
                for btn in row:
                    self.assertIsNone(_EMOJI_RE.search(btn["text"]), f"Found icon in button: {btn}")

            # Also test caught & fatal message rendering via capture subclass
            sent_messages: list[str] = []

            async def _capture_send(html_text: str, **kwargs: object) -> int:
                sent_messages.append(html_text)
                return 1

            tg.send_message = _capture_send  # type: ignore[method-assign]

            caught = CaughtInstance(
                profile_name="acc1",
                tenancy_name="mycloud",
                account_email="me@test.com",
                instance_id="ocid1.instance.oc1..xyz",
                display_name="arm-1",
                shape_label="VM.Standard.A1.Flex (4 OCPU / 24 GB)",
                availability_domain="AD-1",
                fault_domain=None,
                region="ap-tokyo-1",
                lifecycle_state="RUNNING",
                public_ip="152.67.1.1",
                private_ip="10.0.0.2",
                attempts=55,
                cycles=19,
                elapsed_seconds=620,
            )
            asyncio.run(tg.on_instance_caught(caught, "lock"))
            asyncio.run(
                tg.on_worker_fatal(
                    worker.stats,
                    ClassifiedError(RetryCategory.FATAL, 400, "LimitExceeded", "Exceeded", hint="Lower OCPU"),
                )
            )
            self.assertEqual(len(sent_messages), 2)
            for m in sent_messages:
                self.assertIsNone(_EMOJI_RE.search(m), f"Found unexpected icon in alert:\n{m}")

    def test_telegram_commands_update_worker_live(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateLockStore(Path(tmp))
            cfg1 = TargetProfileConfig(name="acc1", display_name="arm-1", ssh_public_key="ssh-ed25519 AAAA")
            cfg2 = TargetProfileConfig(name="acc2", display_name="arm-2", ssh_public_key="ssh-ed25519 AAAA")
            w1 = CatcherWorker(profile_cfg=cfg1, state_store=store)
            w2 = CatcherWorker(profile_cfg=cfg2, state_store=store)
            w1.stats.status = "RUNNING"
            w2.stats.status = "RUNNING"
            tg = TelegramController(
                TelegramConfig(bot_token="123:ABC", chat_id="777"),
                [w1, w2],
                state_store=store,
            )
            # Disable actual HTTP calls during callback test
            async def _noop_api(method: str, payload: dict[str, object], timeout: float = 20.0) -> dict[str, object]:
                return {"message_id": 1}

            tg._call_api = _noop_api  # type: ignore[method-assign]

            # Multi-account dashboard shows account summary & Scope selector row
            dash = tg.render_dashboard()
            self.assertIn("Accounts: <b>2</b>", dash)
            self.assertIn("Scope: <code>ALL</code>", dash)
            kb = tg._build_dashboard_keyboard()
            self.assertEqual(kb["inline_keyboard"][0][0]["text"], "[ALL]")

            # Selecting scope acc2 via inline button applies Pause ONLY to acc2 while acc1 keeps running!
            asyncio.run(
                tg._handle_callback_query(
                    {"id": "1", "data": "cb:scope:acc2", "message": {"chat": {"id": "777"}, "message_id": 1}}
                )
            )
            self.assertEqual(tg._selected_scope, "acc2")
            asyncio.run(
                tg._handle_callback_query(
                    {"id": "2", "data": "cb:pause", "message": {"chat": {"id": "777"}, "message_id": 1}}
                )
            )
            self.assertFalse(w1.is_paused)
            self.assertTrue(w2.is_paused)

            # Slash command with explicit profile or ALL
            asyncio.run(tg._dispatch_command("/mode turbo acc1"))
            self.assertEqual(w1.cfg.speed_mode, SpeedMode.TURBO)
            self.assertEqual(w2.cfg.speed_mode, SpeedMode.ADAPTIVE)

            asyncio.run(tg._dispatch_command("/shape 2 12 1:6 acc1"))
            self.assertEqual(w1.cfg.ocpus, 2.0)
            self.assertEqual(len(w1.cfg.fallback_shapes), 1)

            asyncio.run(tg._dispatch_command("/name arm-second acc2"))
            self.assertEqual(w2.cfg.display_name, "arm-second")


class TestConfigAndWizardV2(unittest.TestCase):
    def test_quota_guard_and_wizard_serialization(self) -> None:
        from oci_catcher.wizard import _parse_oci_preview_block, _write_env_file, _write_yaml_file

        preview = "[DEFAULT]\nuser=ocid1.user..u1\nfingerprint=11:22\ntenancy=ocid1.tenancy..t1\nregion=ap-singapore-1\nkey_file=/tmp/k.pem # comment\n"
        parsed = _parse_oci_preview_block(preview)
        self.assertEqual(parsed["region"], "ap-singapore-1")
        self.assertEqual(parsed["key_file"], "/tmp/k.pem")

        prof = {
            "name": "acc1",
            "oci_config_file": "~/.oci/config",
            "oci_profile": "DEFAULT",
            "account_tier": "payg_free_guard",
            "shape": "VM.Standard.A1.Flex",
            "ocpus": 4.0,
            "memory_gb": 24.0,
            "fallback_shapes": "2:12,1:6",
            "display_name": "oci-arm-1",
            "operating_system": "Canonical Ubuntu",
            "boot_volume_gb": None,
            "boot_volume_id": "",
            "ssh_key_file": "",
            "ssh_public_key": "ssh-ed25519 AAAATEST user@pc",
            "speed_mode": "adaptive",
            "ad_step_seconds": 1.5,
            "fault_domain_mode": "hybrid",
            "retry_min_seconds": 12.0,
            "retry_max_seconds": 35.0,
            "compartment_id": "",
            "subnet_id": "",
            "image_id": "",
        }
        with tempfile.TemporaryDirectory() as tmp:
            env_p = Path(tmp) / ".env"
            _write_env_file(env_p, "123:TOK", "888,999", prof)
            cfg_env = load_from_env(env_p)
            self.assertEqual(cfg_env.telegram.allowed_chat_ids, ["888", "999"])
            self.assertEqual(cfg_env.profiles[0].fault_domain_mode, FaultDomainMode.HYBRID)
            self.assertEqual(len(cfg_env.profiles[0].all_shape_specs()), 3)
            cfg_env.profiles[0].validate()

            yaml_p = Path(tmp) / "config.yaml"
            _write_yaml_file(yaml_p, "123:TOK", "888", [prof])
            cfg_yaml = load_from_yaml(yaml_p)
            self.assertEqual(cfg_yaml.profiles[0].speed_mode, SpeedMode.ADAPTIVE)
            cfg_yaml.profiles[0].validate()

        # Quota guard validation
        svc = OciServiceWrapper.__new__(OciServiceWrapper)
        svc.cfg = TargetProfileConfig(
            name="qtest",
            display_name="arm-1",
            account_tier=AccountTier.FREE_NEW,
            require_home_region=True,
        )
        snap = TenancySnapshot(
            tenancy_name="t",
            account_email=None,
            region="ap-singapore-1",
            home_region="ap-singapore-1",
            availability_domains=["AD-1"],
            active_a1_ocpus=1.0,
            active_a1_memory_gb=6.0,
            used_storage_gb=100,
        )
        svc.validate_quota_guard(snap, ShapeSpec("VM.Standard.A1.Flex", 1.0, 6.0), 50, None)
        with self.assertRaises(ConfigError):
            svc.validate_quota_guard(snap, ShapeSpec("VM.Standard.A1.Flex", 2.0, 12.0), 50, None)

    def test_timezone_sync_and_live_telegram_switch(self) -> None:
        # Default Asia/Ho_Chi_Minh (UTC+7)
        name = timeutil.set_timezone("vn")
        self.assertEqual(name, "Asia/Ho_Chi_Minh")
        self.assertEqual(timeutil.offset_label(), "UTC+7")
        # Epoch 2026-12-30 00:00:00 UTC -> 07:00:00 in UTC+7
        self.assertEqual(timeutil.fmt_clock(1798588800.0), "07:00:00")

        # Switch to Singapore (UTC+8) -> 08:00:00
        timeutil.set_timezone("sg")
        self.assertEqual(timeutil.offset_label(), "UTC+8")
        self.assertEqual(timeutil.fmt_clock(1798588800.0), "08:00:00")

        # Custom numeric offset +05:30
        norm_off = timeutil.set_timezone("+5:30")
        self.assertEqual(norm_off, "UTC+5:30")

        # Live /tz command updates active timezone AND persists into .env
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text('OCI_PROFILE="DEFAULT"\n', encoding="utf-8")
            store = StateLockStore(Path(tmp))
            w = CatcherWorker(
                TargetProfileConfig(name="acc1", display_name="arm-1", ssh_public_key="ssh-ed25519 AAAA"),
                store,
            )
            w.stats.last_attempt_ts = 1798588800.0
            tg = TelegramController(
                TelegramConfig(bot_token="xxxx", chat_id="xxxx"),
                [w],
                state_store=store,
                config_path=env_file,
            )
            asyncio.run(tg._dispatch_command("/tz vn"))
            self.assertEqual(timeutil.get_timezone_name(), "Asia/Ho_Chi_Minh")
            self.assertEqual(timeutil.offset_label(), "UTC+7")
            self.assertIn('TIMEZONE="Asia/Ho_Chi_Minh"', env_file.read_text(encoding="utf-8"))

            dash = tg.render_dashboard()
            self.assertIn("UTC+7", dash)
            self.assertIn("Check   : 07:00:00", dash)
            self.assertIsNone(_EMOJI_RE.search(dash))

            # Also verify YAML timezone persistence
            yml_file = Path(tmp) / "config.yaml"
            yml_file.write_text("profiles: []\n", encoding="utf-8")
            self.assertTrue(persist_timezone(yml_file, "Asia/Singapore"))
            self.assertIn("Asia/Singapore", yml_file.read_text(encoding="utf-8"))
            timeutil.set_timezone("Asia/Ho_Chi_Minh")


if __name__ == "__main__":
    unittest.main()
