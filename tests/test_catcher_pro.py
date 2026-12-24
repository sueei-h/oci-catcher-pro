"""Comprehensive unit & integration test suite for OCI Catcher Pro."""

from __future__ import annotations

import asyncio
from pathlib import Path
import random
import tempfile
from types import SimpleNamespace
import unittest

import oci

from oci_catcher.catcher import BackoffController, CatcherWorker
from oci_catcher.classifier import classify_oci_exception
from oci_catcher.config import ConfigError, TargetProfileConfig, load_from_env, load_from_yaml
from oci_catcher.models import AccountTier, RetryCategory, ShapeSpec, TenancySnapshot
from oci_catcher.oci_service import OciServiceWrapper, ResolvedLaunchPlan
from oci_catcher.state import StateLockStore
from oci_catcher.telegram_bot import TelegramController


def _make_service_error(status: int, code: str, message: str) -> oci.exceptions.ServiceError:
    return oci.exceptions.ServiceError(
        status=status,
        code=code,
        headers={},
        message=message,
    )


class TestErrorClassifier(unittest.TestCase):
    def test_capacity_on_500_and_400(self) -> None:
        e500 = classify_oci_exception(_make_service_error(500, "InternalError", "Out of host capacity."))
        self.assertEqual(e500.category, RetryCategory.OUT_OF_CAPACITY)
        self.assertTrue(e500.is_retryable)

        e400 = classify_oci_exception(_make_service_error(400, "InvalidParameter", "Out of capacity for shape VM.Standard.A1.Flex"))
        self.assertEqual(e400.category, RetryCategory.OUT_OF_CAPACITY)
        self.assertTrue(e400.is_retryable)

    def test_throttled_429(self) -> None:
        e429 = classify_oci_exception(_make_service_error(429, "TooManyRequests", "Too many requests for the user"))
        self.assertEqual(e429.category, RetryCategory.THROTTLED)
        self.assertTrue(e429.is_retryable)

    def test_server_5xx(self) -> None:
        e503 = classify_oci_exception(_make_service_error(503, "ServiceUnavailable", "Backend busy"))
        self.assertEqual(e503.category, RetryCategory.SERVER_ERROR)
        self.assertTrue(e503.is_retryable)

    def test_network_timeout_preserves_idempotency_category(self) -> None:
        enet = classify_oci_exception(oci.exceptions.RequestException("Read timed out"))
        self.assertEqual(enet.category, RetryCategory.NETWORK_ERROR)
        self.assertTrue(enet.is_retryable)

    def test_fatal_errors_stop_immediately_with_hints(self) -> None:
        for status, code, msg in [
            (400, "LimitExceeded", "The following service limits were exceeded: standard-a1-core-count"),
            (401, "NotAuthenticated", "The required information to complete authentication was not provided"),
            (404, "NotAuthorizedOrNotFound", "Authorization failed or requested resource not found"),
            (400, "InvalidParameter", "Invalid image OCID"),
        ]:
            res = classify_oci_exception(_make_service_error(status, code, msg))
            self.assertEqual(res.category, RetryCategory.FATAL, f"Expected FATAL for {code}")
            self.assertFalse(res.is_retryable)
            self.assertIsNotNone(res.hint)


class TestBackoffController(unittest.TestCase):
    def test_jitter_and_exponential_429_backoff_and_cooldown(self) -> None:
        ctrl = BackoffController(
            min_seconds=60.0,
            max_seconds=100.0,
            multiplier_429=2.0,
            max_backoff_seconds=500.0,
            rng=random.Random(42),
        )
        # Normal capacity error stays in [60, 100]
        d_norm = ctrl.next_delay(RetryCategory.OUT_OF_CAPACITY)
        self.assertTrue(60.0 <= d_norm <= 100.0)
        self.assertFalse(ctrl.in_cooldown)

        # First 429 escalates above normal max (~200s)
        d_429_1 = ctrl.next_delay(RetryCategory.THROTTLED)
        self.assertTrue(ctrl.in_cooldown)
        self.assertGreater(d_429_1, 150.0)

        # Second consecutive 429 escalates further (~400s, capped <= 500s)
        d_429_2 = ctrl.next_delay(RetryCategory.THROTTLED)
        self.assertGreater(d_429_2, d_429_1)
        self.assertLessEqual(d_429_2, 500.0)

        # Subsequent capacity errors gradually cool down back to normal bounds
        d_cool_1 = ctrl.next_delay(RetryCategory.OUT_OF_CAPACITY)
        self.assertTrue(ctrl.in_cooldown)
        d_cool_2 = ctrl.next_delay(RetryCategory.OUT_OF_CAPACITY)
        self.assertFalse(ctrl.in_cooldown)
        self.assertTrue(60.0 <= d_cool_2 <= 100.0)

        # Network error retries quickly (10-20s) to recover dropped response
        d_net = ctrl.next_delay(RetryCategory.NETWORK_ERROR)
        self.assertTrue(10.0 <= d_net <= 20.0)


class TestConfigAndQuotaGuard(unittest.TestCase):
    def test_rejects_private_ssh_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            priv = Path(tmp) / "id_ed25519"
            priv.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n", encoding="utf-8")
            cfg = TargetProfileConfig(ssh_key_file=str(priv))
            with self.assertRaises(ConfigError) as ctx:
                cfg.validate()
            self.assertIn("PRIVATE KEY", str(ctx.exception))

    def test_loads_multi_profile_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pub = Path(tmp) / "id.pub"
            pub.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest user@vps\n", encoding="utf-8")
            yml = Path(tmp) / "config.yaml"
            yml.write_text(
                f"""
telegram:
  bot_token: "123:ABC"
  chat_id: "999"
defaults:
  ssh_key_file: "{pub.as_posix()}"
  retry_min_seconds: 45
  retry_max_seconds: 90
profiles:
  - name: "payg-acc"
    ocpus: 4
    memory_gb: 24
    fallback_shapes:
      - ocpus: 2
        memory_gb: 12
    account_tier: "payg_free_guard"
  - name: "free-acc"
    ocpus: 2
    memory_gb: 12
    account_tier: "free_new"
""",
                encoding="utf-8",
            )
            app_cfg = load_from_yaml(yml)
            self.assertTrue(app_cfg.telegram.enabled)
            self.assertEqual(len(app_cfg.profiles), 2)
            self.assertEqual(app_cfg.profiles[0].account_tier, AccountTier.PAYG_FREE_GUARD)
            self.assertEqual(len(app_cfg.profiles[0].all_shape_specs()), 2)
            app_cfg.profiles[0].validate()
            app_cfg.profiles[1].validate()

    def test_quota_guard_enforces_free_new_payg_and_storage_caps(self) -> None:
        # Construct dummy OciServiceWrapper bypassing __init__ SDK calls
        svc = OciServiceWrapper.__new__(OciServiceWrapper)
        svc.cfg = TargetProfileConfig(
            name="test",
            display_name="arm-1",
            account_tier=AccountTier.FREE_NEW,
            require_home_region=True,
        )

        snap = TenancySnapshot(
            tenancy_name="my-cloud",
            region="ap-singapore-1",
            home_region="ap-singapore-1",
            availability_domains=["AD-1"],
            active_a1_ocpus=1.0,
            active_a1_memory_gb=6.0,
            used_storage_gb=100,
        )

        # Requesting 1 OCPU / 6 GB fits inside FREE_NEW (1+1 <= 2, 6+6 <= 12)
        svc.validate_quota_guard(snap, ShapeSpec("VM.Standard.A1.Flex", 1.0, 6.0), 50, None)

        # Requesting 2 OCPU / 12 GB exceeds FREE_NEW (1+2 > 2) -> blocked!
        with self.assertRaises(ConfigError):
            svc.validate_quota_guard(snap, ShapeSpec("VM.Standard.A1.Flex", 2.0, 12.0), 50, None)

        # Switching tier to PAYG_FREE_GUARD allows 2 OCPU / 12 GB (1+2 <= 4), blocks 4 OCPU (1+4 > 4)
        svc.cfg.account_tier = AccountTier.PAYG_FREE_GUARD
        svc.validate_quota_guard(snap, ShapeSpec("VM.Standard.A1.Flex", 2.0, 12.0), 50, None)
        with self.assertRaises(ConfigError):
            svc.validate_quota_guard(snap, ShapeSpec("VM.Standard.A1.Flex", 4.0, 24.0), 50, None)

        # Storage overflow > 200 GB is blocked!
        with self.assertRaises(ConfigError):
            svc.validate_quota_guard(snap, ShapeSpec("VM.Standard.A1.Flex", 1.0, 6.0), 120, None)

        # Non-home region is blocked!
        wrong_region_snap = TenancySnapshot(
            tenancy_name="my-cloud",
            region="us-ashburn-1",
            home_region="ap-singapore-1",
            availability_domains=["AD-1"],
        )
        with self.assertRaises(ConfigError):
            svc.validate_quota_guard(wrong_region_snap, ShapeSpec("VM.Standard.A1.Flex", 1.0, 6.0), 50, None)


class FakeOciService:
    """Deterministic fake OCI service for testing AD rotation, retry tokens, and lockfile safety."""

    def __init__(self, cfg: TargetProfileConfig, outcomes: list[object]) -> None:
        self.cfg = cfg
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, str, str]] = []  # (ad, shape_label, token)

    def prepare_launch_plan(self) -> ResolvedLaunchPlan:
        snap = TenancySnapshot(
            tenancy_name="demo-tenancy",
            region="ap-chuncheon-1",
            home_region="ap-chuncheon-1",
            availability_domains=["AD-1", "AD-2"],
        )
        return ResolvedLaunchPlan(
            compartment_id="ocid1.tenancy.oc1..demo",
            availability_domains=["AD-1", "AD-2"],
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

    def validate_quota_guard(self, snapshot: TenancySnapshot, shape_spec: ShapeSpec, boot_volume_gb: object, boot_volume_id: object) -> None:
        if (shape_spec.ocpus or 0) > 4:
            raise ConfigError("Vượt trần 4 OCPU!")

    def launch_once(self, plan: ResolvedLaunchPlan, availability_domain: str, shape_spec: ShapeSpec, opc_retry_token: str) -> object:
        self.calls.append((availability_domain, shape_spec.label(), opc_retry_token))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def wait_for_instance_ips(self, compartment_id: str, instance_id: str, max_wait_seconds: int = 90) -> tuple[str, str, str]:
        return "152.67.100.88", "10.0.0.15", "RUNNING"


class TestCatcherWorkerEngine(unittest.TestCase):
    def test_ad_rotation_idempotent_network_retry_and_lockfile_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateLockStore(Path(tmp))
            cfg = TargetProfileConfig(
                name="acc1",
                display_name="arm-pro-1",
                ssh_public_key="ssh-ed25519 AAAA test",
                ocpus=4.0,
                memory_gb=24.0,
                fallback_shapes=[ShapeSpec("VM.Standard.A1.Flex", 2.0, 12.0)],
                retry_min_seconds=5.0,
                retry_max_seconds=5.0,
            )

            outcomes = [
                # 1) AD-1 (4/24): Out of capacity -> rotates to AD-2, new token
                _make_service_error(500, "InternalError", "Out of host capacity."),
                # 2) AD-2 (4/24): Network timeout -> MUST resend SAME AD-2, SAME 4/24, SAME token!
                oci.exceptions.RequestException("Connection reset by peer"),
                # 3) AD-2 (4/24) resend: Out of capacity -> completed AD sweep, rotates to AD-1 + Fallback shape (2/12)!
                _make_service_error(500, "InternalError", "Out of host capacity."),
                # 4) AD-1 (2/12): Success!
                SimpleNamespace(id="ocid1.instance.oc1..caught999", lifecycle_state="PROVISIONING"),
            ]
            fake_svc = FakeOciService(cfg, outcomes)

            worker = CatcherWorker(
                profile_cfg=cfg,
                state_store=store,
                service_factory=lambda _: fake_svc,  # type: ignore[arg-type]
            )
            # Speed up sleep in unit test
            async def _instant_sleep(_sec: float) -> None:
                await asyncio.sleep(0.001)

            worker._interruptible_sleep = _instant_sleep  # type: ignore[method-assign]

            ok = asyncio.run(worker.run())
            self.assertTrue(ok)
            self.assertEqual(len(fake_svc.calls), 4)

            ad1, sh1, tok1 = fake_svc.calls[0]
            ad2, sh2, tok2 = fake_svc.calls[1]
            ad3, sh3, tok3 = fake_svc.calls[2]
            ad4, sh4, tok4 = fake_svc.calls[3]

            # Call 1 -> Call 2 rotated AD and changed token
            self.assertEqual(ad1, "AD-1")
            self.assertEqual(ad2, "AD-2")
            self.assertNotEqual(tok1, tok2)

            # Call 2 (network error) -> Call 3 preserved exact same AD, Shape, and opc-retry-token!
            self.assertEqual((ad2, sh2, tok2), (ad3, sh3, tok3))

            # Call 3 (capacity error at end of AD list) -> Call 4 rotated back to AD-1 and stepped to fallback shape 2/12
            self.assertEqual(ad4, "AD-1")
            self.assertIn("2 OCPU / 12 GB", sh4)
            self.assertNotEqual(tok3, tok4)

            # Lockfile was persisted with public IP
            saved = store.read_caught("acc1", "arm-pro-1")
            self.assertIsNotNone(saved)
            assert saved is not None
            self.assertEqual(saved["public_ip"], "152.67.100.88")

            # Running a second worker on the same profile immediately exits True with 0 API calls (Zero Duplicate!)
            fake_svc_2 = FakeOciService(cfg, [])
            worker_2 = CatcherWorker(
                profile_cfg=cfg,
                state_store=store,
                service_factory=lambda _: fake_svc_2,  # type: ignore[arg-type]
            )
            ok2 = asyncio.run(worker_2.run())
            self.assertTrue(ok2)
            self.assertEqual(len(fake_svc_2.calls), 0)

    def test_telegram_dashboard_renders_clean_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateLockStore(Path(tmp))
            cfg = TargetProfileConfig(name="vip<1>", display_name="node&1", ssh_public_key="ssh-ed25519 AAAA")
            worker = CatcherWorker(profile_cfg=cfg, state_store=store)
            from oci_catcher.config import TelegramConfig
            tg = TelegramController(TelegramConfig(bot_token="xxxx", chat_id="xxxx"), [worker])
            rendered = tg.render_dashboard()
            self.assertIn("OCI CATCHER PRO", rendered)
            self.assertIn("vip&lt;1&gt;", rendered)
            self.assertIn("node&amp;1", rendered)


class TestInteractiveWizard(unittest.TestCase):
    def test_parses_oci_preview_and_writes_clean_env_and_yaml(self) -> None:
        from oci_catcher.wizard import _parse_oci_preview_block, _write_env_file, _write_yaml_file

        preview = """
[DEFAULT]
user=ocid1.user.oc1..aaaa111
fingerprint=aa:bb:cc:dd:ee
tenancy=ocid1.tenancy.oc1..tttt222
region=ap-singapore-1
key_file=<path to your private keyfile> # TODO
"""
        parsed = _parse_oci_preview_block(preview)
        self.assertEqual(parsed["user"], "ocid1.user.oc1..aaaa111")
        self.assertEqual(parsed["fingerprint"], "aa:bb:cc:dd:ee")
        self.assertEqual(parsed["tenancy"], "ocid1.tenancy.oc1..tttt222")
        self.assertEqual(parsed["region"], "ap-singapore-1")

        sample_prof = {
            "name": "acc1",
            "oci_config_file": "~/.oci/config",
            "oci_profile": "DEFAULT",
            "account_tier": "payg_free_guard",
            "shape": "VM.Standard.A1.Flex",
            "ocpus": 4.0,
            "memory_gb": 24.0,
            "fallback_shapes": "2:12",
            "display_name": "oci-arm-1",
            "operating_system": "Canonical Ubuntu",
            "boot_volume_gb": None,
            "ssh_key_file": "",
            "ssh_public_key": "ssh-ed25519 AAAATEST user@pc",
            "retry_min_seconds": 45.0,
            "retry_max_seconds": 90.0,
            "compartment_id": "",
            "subnet_id": "",
            "image_id": "",
        }
        with tempfile.TemporaryDirectory() as tmp:
            env_p = Path(tmp) / ".env"
            _write_env_file(env_p, "123:TOKEN", "999888", sample_prof)
            loaded_env = load_from_env(env_p)
            self.assertTrue(loaded_env.telegram.enabled)
            self.assertEqual(loaded_env.profiles[0].account_tier, AccountTier.PAYG_FREE_GUARD)
            self.assertEqual(loaded_env.profiles[0].ocpus, 4.0)
            self.assertEqual(len(loaded_env.profiles[0].all_shape_specs()), 2)
            loaded_env.profiles[0].validate()

            yaml_p = Path(tmp) / "config.yaml"
            _write_yaml_file(yaml_p, "123:TOKEN", "999888", [sample_prof])
            loaded_yaml = load_from_yaml(yaml_p)
            self.assertEqual(len(loaded_yaml.profiles), 1)
            self.assertEqual(loaded_yaml.profiles[0].display_name, "oci-arm-1")
            loaded_yaml.profiles[0].validate()


if __name__ == "__main__":
    unittest.main()
