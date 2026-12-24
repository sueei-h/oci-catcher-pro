"""Smart Catcher Engine: Hybrid Jitter + Exponential 429 Backoff, Idempotent Tokens, and Live Control."""

from __future__ import annotations

import asyncio
import datetime
import logging
import random
import secrets
import time
from typing import Callable, List, Optional, Protocol

from oci_catcher.classifier import classify_oci_exception
from oci_catcher.config import ConfigError, TargetProfileConfig
from oci_catcher.models import (
    CaughtInstance,
    ClassifiedError,
    RetryCategory,
    ShapeSpec,
    WorkerStats,
)
from oci_catcher.oci_service import OciServiceWrapper, ResolvedLaunchPlan
from oci_catcher.state import StateLockStore

logger = logging.getLogger("oci_catcher.engine")


def generate_retry_token() -> str:
    """Cryptographically strong 32-char hex `opc-retry-token` (valid for 24h on OCI)."""
    return secrets.token_hex(16)


class BackoffController:
    """Hybrid Random Jitter + Exponential 429 Backoff with gradual cooldown."""

    def __init__(
        self,
        min_seconds: float = 60.0,
        max_seconds: float = 120.0,
        multiplier_429: float = 1.8,
        max_backoff_seconds: float = 600.0,
        rng: Optional[random.Random] = None,
    ) -> None:
        self.min_seconds = min_seconds
        self.max_seconds = max_seconds
        self.multiplier_429 = multiplier_429
        self.max_backoff_seconds = max_backoff_seconds
        self._rng = rng or random.SystemRandom()
        self._penalty_level: int = 0

    def update_bounds(self, min_seconds: float, max_seconds: float) -> None:
        if min_seconds < 5 or max_seconds < min_seconds:
            raise ValueError("Khoảng thời gian phải thỏa mãn: 5 <= min <= max.")
        self.min_seconds = min_seconds
        self.max_seconds = max_seconds
        self._penalty_level = 0

    @property
    def in_cooldown(self) -> bool:
        return self._penalty_level > 0

    def next_delay(self, category: RetryCategory) -> float:
        if category == RetryCategory.NETWORK_ERROR:
            # Fast idempotent resend with the SAME opc-retry-token to check/recover lost response
            return round(self._rng.uniform(10.0, 20.0), 1)

        if category == RetryCategory.THROTTLED:
            self._penalty_level = min(self._penalty_level + 1, 8)
            base = self.max_seconds * (self.multiplier_429 ** self._penalty_level)
            capped = min(base, self.max_backoff_seconds)
            jittered = capped * self._rng.uniform(0.9, 1.1)
            return round(min(jittered, self.max_backoff_seconds), 1)

        # Gradual cooldown recovery after a 429 spike passes
        if self._penalty_level > 0:
            self._penalty_level -= 1
            if self._penalty_level > 0:
                base = self.max_seconds * (self.multiplier_429 ** self._penalty_level)
                capped = min(base, self.max_backoff_seconds)
                return round(capped * self._rng.uniform(0.85, 1.05), 1)

        # Normal capacity / 5xx polling: uniform random jitter in [min_seconds, max_seconds]
        return round(self._rng.uniform(self.min_seconds, self.max_seconds), 1)


class EventCallbacks(Protocol):
    """Hooks for Telegram Bot / CLI notifications."""

    async def on_worker_started(self, stats: WorkerStats, plan: ResolvedLaunchPlan) -> None: ...
    async def on_instance_caught(self, caught: CaughtInstance, lock_path: str) -> None: ...
    async def on_worker_fatal(self, stats: WorkerStats, error: ClassifiedError) -> None: ...


class CatcherWorker:
    """Asynchronous worker managing one OCI profile's hunt lifecycle."""

    def __init__(
        self,
        profile_cfg: TargetProfileConfig,
        state_store: StateLockStore,
        callbacks: Optional[EventCallbacks] = None,
        service_factory: Optional[Callable[[TargetProfileConfig], OciServiceWrapper]] = None,
    ) -> None:
        self.cfg = profile_cfg
        self.state_store = state_store
        self.callbacks = callbacks
        self._service_factory = service_factory or OciServiceWrapper

        self.stats = WorkerStats(
            profile_name=profile_cfg.name,
            display_name=profile_cfg.display_name,
            current_shape=profile_cfg.primary_shape_spec().label(),
            started_monotonic=time.monotonic(),
        )
        self.backoff = BackoffController(
            min_seconds=profile_cfg.retry_min_seconds,
            max_seconds=profile_cfg.retry_max_seconds,
            multiplier_429=profile_cfg.backoff_429_multiplier,
            max_backoff_seconds=profile_cfg.max_backoff_seconds,
        )

        self._shapes: List[ShapeSpec] = profile_cfg.all_shape_specs()
        self._paused_event = asyncio.Event()
        self._paused_event.set()  # Set = not paused
        self._wake_sleep_event = asyncio.Event()
        self._stop_requested = False

        self._service: Optional[OciServiceWrapper] = None
        self._plan: Optional[ResolvedLaunchPlan] = None

    # ── Live Interactive Controls (invoked from Telegram Bot) ──────────────────

    @property
    def is_paused(self) -> bool:
        return not self._paused_event.is_set()

    def pause(self) -> None:
        if self.stats.status in ("RUNNING", "COOLDOWN_429"):
            self._paused_event.clear()
            self.stats.status = "PAUSED"
            logger.info("[%s] Đã tạm dừng săn theo lệnh người dùng.", self.cfg.name)

    def resume(self) -> None:
        if not self._paused_event.is_set():
            self._paused_event.set()
            self.stats.status = "RUNNING"
            self._wake_sleep_event.set()
            logger.info("[%s] Đã tiếp tục săn theo lệnh người dùng.", self.cfg.name)

    def stop(self) -> None:
        self._stop_requested = True
        self._paused_event.set()
        self._wake_sleep_event.set()

    def set_interval(self, min_sec: float, max_sec: float) -> None:
        self.backoff.update_bounds(min_sec, max_sec)
        self.cfg.retry_min_seconds = min_sec
        self.cfg.retry_max_seconds = max_sec
        self._wake_sleep_event.set()
        logger.info("[%s] Đã đổi chu kỳ săn sang %.0fs - %.0fs.", self.cfg.name, min_sec, max_sec)

    def set_shape(self, ocpus: float, memory_gb: float) -> ShapeSpec:
        """Hot-update target OCPU / RAM with instant Quota Guard validation."""
        new_spec = ShapeSpec(shape=self.cfg.shape, ocpus=ocpus, memory_gb=memory_gb)
        if self._service and self._plan:
            self._service.validate_quota_guard(
                snapshot=self._plan.snapshot,
                shape_spec=new_spec,
                boot_volume_gb=self._plan.boot_volume_gb,
                boot_volume_id=self._plan.boot_volume_id,
            )
        self.cfg.ocpus = ocpus
        self.cfg.memory_gb = memory_gb
        self._shapes = [new_spec]
        self.stats.current_shape = new_spec.label()
        self._wake_sleep_event.set()
        logger.info("[%s] Đã đổi cấu hình săn nóng sang %s.", self.cfg.name, new_spec.label())
        return new_spec

    async def _interruptible_sleep(self, seconds: float) -> None:
        self._wake_sleep_event.clear()
        try:
            await asyncio.wait_for(self._wake_sleep_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    # ── Core Execution Loop ───────────────────────────────────────────────────

    async def run(self) -> bool:
        """Run pre-flight checks and hunt loop. Returns True if instance caught, False on fatal error."""
        # Layer 3 Guard: Check persistent lockfile first!
        existing_lock = self.state_store.read_caught(self.cfg.name, self.cfg.display_name)
        if existing_lock:
            inst_id = existing_lock.get("instance_id", "unknown")
            self.stats.status = "CAUGHT"
            logger.warning(
                "[%s] ĐÃ SĂN THÀNH CÔNG TRƯỚC ĐÓ (%s - instance %s). "
                "Bỏ qua để bảo vệ tài khoản không đẻ máy thứ 2! (Dùng `--unlock` nếu muốn săn lại).",
                self.cfg.name,
                self.cfg.display_name,
                inst_id,
            )
            return True

        # Pre-flight initialization & quota guard (run blocking SDK setup in worker thread)
        try:
            self._service = await asyncio.to_thread(self._service_factory, self.cfg)
            self._plan = await asyncio.to_thread(self._service.prepare_launch_plan)
        except ConfigError as exc:
            err = ClassifiedError(
                category=RetryCategory.FATAL,
                status=None,
                code="PreFlightGuard",
                message=str(exc),
            )
            await self._handle_fatal(err)
            return False
        except Exception as exc:
            err = classify_oci_exception(exc)
            err.category = RetryCategory.FATAL
            await self._handle_fatal(err)
            return False

        assert self._service is not None and self._plan is not None
        plan = self._plan
        service = self._service

        self.stats.region = plan.snapshot.region
        self.stats.tenancy_name = plan.snapshot.tenancy_name
        self.stats.status = "RUNNING"

        logger.info(
            "[%s] Khởi động săn thành công | Tenancy: %s | Region: %s | ADs: %s | Subnet: %s | Image: %s | Shape: %s",
            self.cfg.name,
            plan.snapshot.tenancy_name,
            plan.snapshot.region,
            ", ".join(plan.availability_domains),
            plan.subnet_name,
            plan.image_name or plan.boot_volume_id,
            ", ".join(s.label() for s in self._shapes),
        )

        if self.callbacks:
            await self.callbacks.on_worker_started(self.stats, plan)

        ad_index = 0
        shape_index = 0
        retry_token = generate_retry_token()
        token_created_at = time.monotonic()

        while not self._stop_requested:
            # Wait if paused via Telegram `/pause`
            await self._paused_event.wait()
            if self._stop_requested:
                break

            # Refresh retry token if older than 20 hours (OCI tokens expire at 24h)
            if time.monotonic() - token_created_at > 20 * 3600:
                retry_token = generate_retry_token()
                token_created_at = time.monotonic()

            ads = plan.availability_domains
            shapes = self._shapes
            current_ad = ads[ad_index % len(ads)]
            current_shape = shapes[shape_index % len(shapes)]

            self.stats.attempts += 1
            self.stats.current_ad = current_ad
            self.stats.current_shape = current_shape.label()
            self.stats.last_attempt_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

            logger.info(
                "[%s] Lần thử #%d | AD: %s | Shape: %s",
                self.cfg.name,
                self.stats.attempts,
                current_ad,
                current_shape.label(),
            )

            try:
                instance_data = await asyncio.to_thread(
                    service.launch_once,
                    plan,
                    current_ad,
                    current_shape,
                    retry_token,
                )
                return await self._handle_success(service, plan, instance_data, current_ad, current_shape)

            except Exception as exc:
                classified = classify_oci_exception(exc)

            # Update telemetry counters
            self.stats.last_error = classified.short_line()
            if classified.category == RetryCategory.OUT_OF_CAPACITY:
                self.stats.capacity_errors += 1
                self.stats.consecutive_unknown = 0
            elif classified.category == RetryCategory.THROTTLED:
                self.stats.throttle_429_errors += 1
                self.stats.consecutive_unknown = 0
            elif classified.category == RetryCategory.NETWORK_ERROR:
                self.stats.network_errors += 1
                self.stats.consecutive_unknown = 0
            elif classified.category == RetryCategory.SERVER_ERROR:
                self.stats.server_errors += 1
                self.stats.consecutive_unknown = 0
            elif classified.category == RetryCategory.UNKNOWN_TRANSIENT:
                self.stats.consecutive_unknown += 1
                if (
                    self.cfg.max_consecutive_unknown > 0
                    and self.stats.consecutive_unknown >= self.cfg.max_consecutive_unknown
                ):
                    classified = ClassifiedError(
                        category=RetryCategory.FATAL,
                        status=classified.status,
                        code="MaxConsecutiveUnknown",
                        message=f"Gặp {self.stats.consecutive_unknown} lỗi lạ liên tiếp ({classified.short_line()})",
                        hint="Dừng an toàn để tránh treo vòng lặp vô hạn trên lỗi không xác định.",
                    )

            # Check fatal error
            if not classified.is_retryable:
                # Edge case: If `InvalidatedRetryToken` happens, rotate token once instead of dying
                if classified.code.lower() == "invalidatedretrytoken":
                    retry_token = generate_retry_token()
                    token_created_at = time.monotonic()
                    continue
                await self._handle_fatal(classified)
                return False

            # Check max_attempts ceiling
            if self.cfg.max_attempts is not None and self.stats.attempts >= self.cfg.max_attempts:
                exhausted = ClassifiedError(
                    category=RetryCategory.FATAL,
                    status=classified.status,
                    code="MaxAttemptsReached",
                    message=f"Đã đạt giới hạn MAX_ATTEMPTS={self.cfg.max_attempts} lần thử.",
                )
                await self._handle_fatal(exhausted)
                return False

            # Token & AD/Shape rotation rules (best-of-breed from Repo 1 + Fallback Shapes):
            # - On NETWORK_ERROR: keep the EXACT SAME AD, Shape, and `opc-retry-token`!
            # - On definite OCI rejection (Capacity / 429 / 5xx): rotate AD (and fallback shape after full AD sweep) + mint a fresh token.
            if classified.category != RetryCategory.NETWORK_ERROR:
                next_ad_pos = (ad_index + 1) % len(ads)
                if next_ad_pos == 0 and len(shapes) > 1:
                    shape_index = (shape_index + 1) % len(shapes)
                ad_index = next_ad_pos
                retry_token = generate_retry_token()
                token_created_at = time.monotonic()

            wait_sec = self.backoff.next_delay(classified.category)
            self.stats.next_wait_seconds = wait_sec
            if not self.is_paused:
                self.stats.status = "COOLDOWN_429" if self.backoff.in_cooldown else "RUNNING"

            logger.info(
                "[%s] -> [%s] %s | Chờ %.1fs...",
                self.cfg.name,
                classified.category.value,
                classified.short_line(),
                wait_sec,
            )

            await self._interruptible_sleep(wait_sec)

        return False

    async def _handle_success(
        self,
        service: OciServiceWrapper,
        plan: ResolvedLaunchPlan,
        instance_data: object,
        availability_domain: str,
        shape_spec: ShapeSpec,
    ) -> bool:
        instance_id = getattr(instance_data, "id", "unknown")
        initial_state = getattr(instance_data, "lifecycle_state", "PROVISIONING") or "PROVISIONING"
        elapsed = time.monotonic() - self.stats.started_monotonic

        logger.info(
            "[%s] SĂN THÀNH CÔNG INSTANCE %s! Đang lấy địa chỉ Public IP...",
            self.cfg.name,
            instance_id,
        )

        # Immediately write preliminary lockfile BEFORE waiting 60s for VNIC IP so a sudden crash/reboot still locks!
        preliminary = CaughtInstance(
            profile_name=self.cfg.name,
            instance_id=instance_id,
            display_name=self.cfg.display_name,
            shape_label=shape_spec.label(),
            availability_domain=availability_domain,
            region=plan.snapshot.region,
            lifecycle_state=initial_state,
            attempts=self.stats.attempts,
            elapsed_seconds=elapsed,
        )
        self.state_store.write_caught(preliminary)

        public_ip, private_ip, final_state = await asyncio.to_thread(
            service.wait_for_instance_ips,
            plan.compartment_id,
            instance_id,
            90,
        )

        caught = CaughtInstance(
            profile_name=self.cfg.name,
            instance_id=instance_id,
            display_name=self.cfg.display_name,
            shape_label=shape_spec.label(),
            availability_domain=availability_domain,
            region=plan.snapshot.region,
            lifecycle_state=final_state,
            public_ip=public_ip,
            private_ip=private_ip,
            attempts=self.stats.attempts,
            elapsed_seconds=elapsed,
        )
        lock_path = self.state_store.write_caught(caught)
        self.stats.caught = caught
        self.stats.status = "CAUGHT"
        self.stats.next_wait_seconds = 0.0

        logger.info(
            "[%s] HOÀN TẤT! Name=%s | Public IP=%s | Private IP=%s | State=%s | Lock=%s",
            self.cfg.name,
            caught.display_name,
            caught.public_ip or "Đang cấp phát (kiểm tra OCI Console)",
            caught.private_ip or "—",
            caught.lifecycle_state,
            lock_path,
        )

        if self.callbacks:
            await self.callbacks.on_instance_caught(caught, str(lock_path))
        return True

    async def _handle_fatal(self, error: ClassifiedError) -> None:
        self.stats.status = "STOPPED_FATAL"
        self.stats.fatal_reason = error.short_line()
        self.stats.last_error = error.short_line()
        logger.error("[%s] DỪNG KHẨN CẤP (FATAL): %s", self.cfg.name, error.short_line())
        if error.hint:
            logger.error("[%s] Gợi ý khắc phục: %s", self.cfg.name, error.hint)
        if self.callbacks:
            await self.callbacks.on_worker_fatal(self.stats, error)
