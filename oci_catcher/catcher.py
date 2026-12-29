"""High-Efficiency Catcher Engine v2: Full AD Sweep, AIMD Adaptive Pacing, Shape Cascade,
Fault Domain Probing, Idempotent Retry Tokens, and Live Instance Reconciliation.
"""

from __future__ import annotations

import asyncio
import datetime
import inspect
import logging
import secrets
import time
from typing import Any, Callable, List, Optional, Protocol, Tuple

from oci_catcher.classifier import classify_oci_exception
from oci_catcher.config import ConfigError, TargetProfileConfig, parse_fallback_shapes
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
    WorkerStats,
)
from oci_catcher.oci_service import OciServiceWrapper, ResolvedLaunchPlan
from oci_catcher.pacing import AdaptivePacer
from oci_catcher.state import StateLockStore

logger = logging.getLogger("oci_catcher.engine")


def generate_retry_token() -> str:
    """Cryptographically random 32-char hex `opc-retry-token`."""
    return secrets.token_hex(16)


def _short_ad(ad_name: str) -> str:
    if ":" in ad_name:
        ad_name = ad_name.split(":", 1)[1]
    parts = ad_name.split("-")
    if len(parts) >= 2 and parts[-2].upper() == "AD":
        return f"AD-{parts[-1]}"
    return ad_name


class EventCallbacks(Protocol):
    """Notification hooks invoked by CatcherWorker."""

    async def on_worker_started(self, stats: WorkerStats, plan: ResolvedLaunchPlan) -> None: ...
    async def on_instance_caught(self, caught: CaughtInstance, lock_path: str) -> None: ...
    async def on_worker_fatal(self, stats: WorkerStats, error: ClassifiedError) -> None: ...


class CatcherWorker:
    """Asynchronous hunting worker for a single OCI account/target profile."""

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

        self.pacer = AdaptivePacer(
            speed_mode=profile_cfg.speed_mode,
            min_seconds=profile_cfg.retry_min_seconds,
            max_seconds=profile_cfg.retry_max_seconds,
            ad_step_seconds=profile_cfg.ad_step_seconds,
            backoff_429_multiplier=profile_cfg.backoff_429_multiplier,
            max_backoff_seconds=profile_cfg.max_backoff_seconds,
        )
        self._shapes: List[ShapeSpec] = profile_cfg.all_shape_specs()

        self.stats = WorkerStats(
            profile_name=profile_cfg.name,
            display_name=profile_cfg.display_name,
            speed_mode=profile_cfg.speed_mode.value,
            current_shape=profile_cfg.primary_shape_spec().compact_label(),
            fallback_summary=profile_cfg.fallback_compact_summary(),
            current_base_delay=self.pacer.current_base_delay,
            started_monotonic=time.monotonic(),
        )

        self._paused_event = asyncio.Event()
        self._paused_event.set()
        self._wake_sleep_event = asyncio.Event()
        self._stop_requested = False

        self._service: Optional[OciServiceWrapper] = None
        self._plan: Optional[ResolvedLaunchPlan] = None
        self._active_task: Optional[asyncio.Task[bool]] = None

    # ── Live Interactive Controls (Telegram Bot & CLI) ────────────────────────

    @property
    def is_paused(self) -> bool:
        return not self._paused_event.is_set()

    @property
    def is_hunting(self) -> bool:
        return self.stats.status in ("INIT", "RUNNING", "THROTTLED", "PAUSED") and not self._stop_requested

    def pause(self) -> None:
        if self.stats.status in ("RUNNING", "THROTTLED", "INIT"):
            self._paused_event.clear()
            self.stats.status = "PAUSED"
            logger.info("[%s] Da tam dung san.", self.cfg.name)

    def resume(self) -> bool:
        """Resume from PAUSED, or restart background hunt if STOPPED / unlocked CAUGHT."""
        if not self._paused_event.is_set():
            self._paused_event.set()
            self.stats.status = "RUNNING"
            self._wake_sleep_event.set()
            logger.info("[%s] Da tiep tuc san.", self.cfg.name)
            return True

        if self.stats.status in ("STOPPED", "CAUGHT"):
            if self._active_task is None or self._active_task.done():
                self._stop_requested = False
                self.stats.fatal_reason = None
                self.stats.caught = None
                self.stats.status = "INIT"
                self._active_task = asyncio.create_task(self.run())
                logger.info("[%s] Da khoi dong lai tien trinh san tu Telegram.", self.cfg.name)
                return True

        self._wake_sleep_event.set()
        return False

    def trigger_now(self) -> None:
        """Wake current sleep timer to fire an immediate attempt."""
        if self.is_paused:
            self._paused_event.set()
            self.stats.status = "RUNNING"
        self._wake_sleep_event.set()

    def stop(self) -> None:
        self._stop_requested = True
        self._paused_event.set()
        self._wake_sleep_event.set()

    def set_speed_mode(self, mode: SpeedMode) -> None:
        self.pacer.apply_mode(mode)
        self.cfg.speed_mode = mode
        self.cfg.retry_min_seconds = self.pacer.min_seconds
        self.cfg.retry_max_seconds = self.pacer.max_seconds
        self.cfg.ad_step_seconds = self.pacer.ad_step_seconds
        self.stats.speed_mode = mode.value
        self.stats.current_base_delay = self.pacer.current_base_delay
        self._wake_sleep_event.set()
        logger.info(
            "[%s] Doi che do toc do sang %s (%.0fs-%.0fs, ad_step=%.1fs).",
            self.cfg.name,
            mode.value,
            self.pacer.min_seconds,
            self.pacer.max_seconds,
            self.pacer.ad_step_seconds,
        )

    def set_interval(self, min_sec: float, max_sec: float, ad_step: Optional[float] = None) -> None:
        self.pacer.update_bounds(min_sec, max_sec, ad_step)
        self.cfg.speed_mode = SpeedMode.CUSTOM
        self.cfg.retry_min_seconds = min_sec
        self.cfg.retry_max_seconds = max_sec
        if ad_step is not None:
            self.cfg.ad_step_seconds = ad_step
        self.stats.speed_mode = SpeedMode.CUSTOM.value
        self.stats.current_base_delay = self.pacer.current_base_delay
        self._wake_sleep_event.set()
        logger.info("[%s] Doi chu ky san sang %.0fs - %.0fs.", self.cfg.name, min_sec, max_sec)

    def set_shape(self, ocpus: float, memory_gb: float, fallback_raw: Optional[str] = None) -> ShapeSpec:
        """Hot-update target OCPU / RAM (and optional fallbacks) with Quota Guard check."""
        new_spec = ShapeSpec(shape=self.cfg.shape, ocpus=ocpus, memory_gb=memory_gb)
        new_fallbacks = (
            parse_fallback_shapes(fallback_raw, default_shape=self.cfg.shape)
            if fallback_raw is not None
            else []
        )
        all_specs = [new_spec] + [fb for fb in new_fallbacks if fb != new_spec]

        if self._service and self._plan:
            for sp in all_specs:
                self._service.validate_quota_guard(
                    snapshot=self._plan.snapshot,
                    shape_spec=sp,
                    boot_volume_gb=self._plan.boot_volume_gb,
                    boot_volume_id=self._plan.boot_volume_id,
                )

        self.cfg.ocpus = ocpus
        self.cfg.memory_gb = memory_gb
        self.cfg.fallback_shapes = new_fallbacks
        self._shapes = all_specs
        self.stats.current_shape = new_spec.compact_label()
        self.stats.fallback_summary = self.cfg.fallback_compact_summary()
        self._wake_sleep_event.set()
        logger.info("[%s] Doi cau hinh san sang %s.", self.cfg.name, new_spec.label())
        return new_spec

    def set_display_name(self, new_name: str) -> str:
        cleaned = new_name.strip()
        if not cleaned or len(cleaned) > 64:
            raise ConfigError("Ten may khong hop le (1-64 ky tu).")
        self.cfg.display_name = cleaned
        self.stats.display_name = cleaned
        self._wake_sleep_event.set()
        logger.info("[%s] Doi DISPLAY_NAME sang '%s'.", self.cfg.name, cleaned)
        return cleaned

    def set_account_tier(self, tier: AccountTier) -> None:
        self.cfg.account_tier = tier
        logger.info("[%s] Doi ACCOUNT_TIER sang '%s'.", self.cfg.name, tier.value)

    async def fetch_live_snapshot(self, include_ips: bool = False) -> TenancySnapshot:
        """Query live OCI tenancy quota and active instances on demand (for Telegram `/quota` & `/instances`)."""
        svc = self._service
        if svc is None:
            svc = await asyncio.to_thread(self._service_factory, self.cfg)
            self._service = svc
        comp_id = self.cfg.compartment_id or getattr(svc, "tenancy_id", "")
        snap = await asyncio.to_thread(svc.audit_tenancy_resources, comp_id, None, include_ips)
        if self._plan is not None:
            self._plan.snapshot = snap
        return snap

    async def _interruptible_sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        self._wake_sleep_event.clear()
        try:
            await asyncio.wait_for(self._wake_sleep_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def _select_fault_domain(self, cycle_num: int, ad_pos: int) -> Optional[str]:
        mode = self.cfg.fault_domain_mode
        if mode == FaultDomainMode.AUTO:
            return None
        if mode == FaultDomainMode.ROTATE:
            idx = ((cycle_num - 1 + ad_pos) % 3) + 1
            return f"FAULT-DOMAIN-{idx}"
        # HYBRID: odd cycles use None (hypervisor auto-pick), even cycles probe explicit FDs
        if cycle_num % 2 == 1:
            return None
        idx = (((cycle_num // 2) - 1 + ad_pos) % 3) + 1
        return f"FAULT-DOMAIN-{idx}"

    def _build_cycle_targets(
        self, ads: List[str], cycle_num: int
    ) -> List[Tuple[str, ShapeSpec, Optional[str]]]:
        """Construct ordered (AD, ShapeSpec, FaultDomain) probe list for one sweep cycle."""
        # Rotate starting AD each cycle so every AD gets equal first-probe priority
        start_offset = (cycle_num - 1) % len(ads)
        if self.cfg.sweep_all_ads:
            ordered_ads = [ads[(start_offset + i) % len(ads)] for i in range(len(ads))]
        else:
            ordered_ads = [ads[start_offset]]

        shapes = self._shapes
        active_shapes = [shapes[0]]
        if len(shapes) > 1 and (cycle_num % max(1, self.cfg.primary_priority_cycles) == 0):
            active_shapes.extend(shapes[1:])

        targets: List[Tuple[str, ShapeSpec, Optional[str]]] = []
        for shape_spec in active_shapes:
            for pos, ad in enumerate(ordered_ads):
                fd = self._select_fault_domain(cycle_num, pos)
                targets.append((ad, shape_spec, fd))
        return targets

    def _call_launch_once(
        self,
        service: OciServiceWrapper,
        plan: ResolvedLaunchPlan,
        ad: str,
        shape_spec: ShapeSpec,
        token: str,
        fd: Optional[str],
    ) -> Any:
        # Backward-compatible with test doubles whose launch_once doesn't take fault_domain
        sig = inspect.signature(service.launch_once)
        if len(sig.parameters) >= 5:
            return service.launch_once(plan, ad, shape_spec, token, fd)
        return service.launch_once(plan, ad, shape_spec, token)

    async def _try_reconcile_existing(
        self,
        service: OciServiceWrapper,
        plan: ResolvedLaunchPlan,
        fallback_shape: ShapeSpec,
    ) -> Optional[bool]:
        """Check if target `display_name` was already created on OCI (e.g. after dropped packet)."""
        finder = getattr(service, "find_instance_by_name", None)
        if not callable(finder):
            return None
        found = await asyncio.to_thread(finder, plan.compartment_id, self.cfg.display_name)
        if not found:
            return None
        ad = getattr(found, "availability_domain", "") or (
            plan.availability_domains[0] if plan.availability_domains else ""
        )
        fd = getattr(found, "fault_domain", None)
        logger.info(
            "[%s] PHAT HIEN INSTANCE '%s' (%s) DA TON TAI TREN OCI -> Thu hoi trang thai CAUGHT!",
            self.cfg.name,
            self.cfg.display_name,
            getattr(found, "id", "unknown"),
        )
        return await self._handle_success(service, plan, found, ad, fallback_shape, fd)

    # ── Main Hunt Lifecycle ───────────────────────────────────────────────────

    async def run(self) -> bool:
        """Execute resilient pre-flight check and high-efficiency hunt loop."""
        existing_lock = self.state_store.read_caught(self.cfg.name, self.cfg.display_name)
        if existing_lock:
            inst_id = existing_lock.get("instance_id", "unknown")
            self.stats.status = "CAUGHT"
            logger.warning(
                "[%s] Da co khoa .caught.lock (%s -> %s). Bo qua de chong tao trung may.",
                self.cfg.name,
                self.cfg.display_name,
                inst_id,
            )
            return True

        # Resilient Pre-flight: retry transient network / 5xx / 429 glitches at VPS boot!
        preflight_attempt = 0
        while not self._stop_requested:
            preflight_attempt += 1
            try:
                self._service = await asyncio.to_thread(self._service_factory, self.cfg)
                self._plan = await asyncio.to_thread(self._service.prepare_launch_plan)
                break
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
                # Allow up to 3 retries on 401 during startup to absorb OCI IAM API Key propagation delay (15-60s)
                is_startup_401 = err.status == 401 and preflight_attempt <= 3
                if (not err.is_retryable and not is_startup_401) or preflight_attempt >= 8:
                    err.category = RetryCategory.FATAL
                    await self._handle_fatal(err)
                    return False
                wait_pre = min(60.0, 8.0 * preflight_attempt)
                self.stats.last_error = f"Preflight retry #{preflight_attempt}: {err.short_line()}"
                logger.warning(
                    "[%s] Loi tam thoi khi khoi tao OCI (%s). Thu lai sau %.0fs...",
                    self.cfg.name,
                    err.short_line(),
                    wait_pre,
                )
                await self._interruptible_sleep(wait_pre)

        if self._stop_requested or self._service is None or self._plan is None:
            return False

        service = self._service
        plan = self._plan

        self._shapes = self.cfg.all_shape_specs()
        self.stats.region = plan.snapshot.region
        self.stats.tenancy_name = plan.snapshot.tenancy_name
        self.stats.account_email = plan.snapshot.account_email or ""
        self.stats.ad_count = len(plan.availability_domains)
        self.stats.current_shape = self._shapes[0].compact_label()
        self.stats.fallback_summary = self.cfg.fallback_compact_summary()
        self.stats.status = "PAUSED" if self.is_paused else "RUNNING"

        logger.info(
            "[%s] San sang | Account: %s | Region: %s | ADs (%d): %s | Mode: %s | Shapes: %s",
            self.cfg.name,
            plan.snapshot.tenancy_name,
            plan.snapshot.region,
            len(plan.availability_domains),
            ", ".join(_short_ad(a) for a in plan.availability_domains),
            self.pacer.speed_mode.value,
            ", ".join(s.compact_label() for s in self._shapes),
        )

        if self.callbacks:
            await self.callbacks.on_worker_started(self.stats, plan)

        retry_token = generate_retry_token()
        token_created_at = time.monotonic()
        pending_idempotent: Optional[Tuple[str, ShapeSpec, Optional[str]]] = None
        consecutive_net_errors = 0

        while not self._stop_requested:
            await self._paused_event.wait()
            if self._stop_requested:
                break

            if time.monotonic() - token_created_at > 18 * 3600 and pending_idempotent is None:
                retry_token = generate_retry_token()
                token_created_at = time.monotonic()

            if pending_idempotent is not None:
                # Idempotent network recovery: resend exact same AD + Shape + FD + opc-retry-token
                targets = [pending_idempotent]
            else:
                self.stats.cycles += 1
                targets = self._build_cycle_targets(plan.availability_domains, self.stats.cycles)

            cycle_category = RetryCategory.OUT_OF_CAPACITY
            cycle_retry_after: Optional[float] = None

            for idx, (current_ad, current_shape, current_fd) in enumerate(targets):
                if self._stop_requested or self.is_paused:
                    break

                self.stats.attempts += 1
                self.stats.current_ad = _short_ad(current_ad)
                self.stats.current_fd = current_fd or "auto"
                self.stats.current_shape = current_shape.compact_label()
                self.stats.last_attempt_utc = datetime.datetime.now(
                    datetime.timezone.utc
                ).strftime("%H:%M:%S")

                try:
                    instance_data = await asyncio.to_thread(
                        self._call_launch_once,
                        service,
                        plan,
                        current_ad,
                        current_shape,
                        retry_token,
                        current_fd,
                    )
                    return await self._handle_success(
                        service, plan, instance_data, current_ad, current_shape, current_fd
                    )
                except Exception as exc:
                    classified = classify_oci_exception(exc)

                self.stats.last_error = f"{classified.code}: {classified.message}"[:110]

                if classified.category == RetryCategory.NETWORK_ERROR:
                    self.stats.network_errors += 1
                    self.stats.consecutive_unknown = 0
                    consecutive_net_errors += 1
                    if consecutive_net_errors >= 3 and hasattr(service, "reset_clients"):
                        await asyncio.to_thread(service.reset_clients)
                    # Lock onto exact same target & token for fast idempotent recovery
                    pending_idempotent = (current_ad, current_shape, current_fd)
                    cycle_category = RetryCategory.NETWORK_ERROR
                    break

                # Received a definite HTTP response from OCI -> clear idempotent lock
                consecutive_net_errors = 0
                pending_idempotent = None

                if classified.category == RetryCategory.OUT_OF_CAPACITY:
                    self.stats.capacity_errors += 1
                    self.stats.consecutive_unknown = 0
                elif classified.category == RetryCategory.THROTTLED:
                    self.stats.throttle_429_errors += 1
                    self.stats.consecutive_unknown = 0
                    cycle_category = RetryCategory.THROTTLED
                    cycle_retry_after = classified.retry_after
                    retry_token = generate_retry_token()
                    token_created_at = time.monotonic()
                    # Stop sweeping remaining ADs immediately when rate-limited
                    break
                elif classified.category == RetryCategory.SERVER_ERROR:
                    self.stats.server_errors += 1
                    self.stats.consecutive_unknown = 0
                    cycle_category = RetryCategory.SERVER_ERROR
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
                            message=f"{self.stats.consecutive_unknown} loi la lien tiep ({classified.short_line()})",
                            hint="Dung an toan de tranh lap vo han tren loi khong xac dinh.",
                        )

                if not classified.is_retryable:
                    if classified.code.lower() == "invalidatedretrytoken":
                        retry_token = generate_retry_token()
                        token_created_at = time.monotonic()
                        continue

                    if classified.is_limit_exceeded:
                        reconciled = await self._try_reconcile_existing(service, plan, current_shape)
                        if reconciled:
                            return True

                    await self._handle_fatal(classified)
                    return False

                if self.cfg.max_attempts is not None and self.stats.attempts >= self.cfg.max_attempts:
                    exhausted = ClassifiedError(
                        category=RetryCategory.FATAL,
                        status=classified.status,
                        code="MaxAttemptsReached",
                        message=f"Da dat MAX_ATTEMPTS={self.cfg.max_attempts}.",
                    )
                    await self._handle_fatal(exhausted)
                    return False

                # Definite rejection -> mint fresh token before next AD/shape
                retry_token = generate_retry_token()
                token_created_at = time.monotonic()

                # Short inter-AD stagger inside the same sweep cycle
                if idx < len(targets) - 1 and not self._stop_requested and not self.is_paused:
                    step_wait = self.pacer.next_ad_step_delay()
                    await self._interruptible_sleep(step_wait)

            if self._stop_requested:
                break

            # Periodic lightweight reconciliation every 25 cycles
            if pending_idempotent is None and self.stats.cycles > 0 and self.stats.cycles % 25 == 0:
                reconciled = await self._try_reconcile_existing(service, plan, self._shapes[0])
                if reconciled:
                    return True

            wait_sec = self.pacer.record_outcome_and_get_delay(cycle_category, cycle_retry_after)
            self.stats.current_base_delay = self.pacer.current_base_delay
            self.stats.next_wait_seconds = wait_sec
            if not self.is_paused:
                self.stats.status = "THROTTLED" if self.pacer.in_cooldown else "RUNNING"

            logger.info(
                "[%s] Cycle #%d (Try #%d, %s) -> %s | Delay %.1fs (base %.1fs)",
                self.cfg.name,
                self.stats.cycles,
                self.stats.attempts,
                self.stats.current_ad,
                cycle_category.value,
                wait_sec,
                self.stats.current_base_delay,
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
        fault_domain: Optional[str] = None,
    ) -> bool:
        instance_id = getattr(instance_data, "id", "unknown")
        initial_state = getattr(instance_data, "lifecycle_state", "PROVISIONING") or "PROVISIONING"
        elapsed = time.monotonic() - self.stats.started_monotonic

        logger.info("[%s] TAO INSTANCE THANH CONG: %s. Dang lay Public IP...", self.cfg.name, instance_id)

        # Write preliminary lock immediately before waiting for VNIC attachment
        preliminary = CaughtInstance(
            profile_name=self.cfg.name,
            tenancy_name=plan.snapshot.tenancy_name,
            account_email=plan.snapshot.account_email,
            instance_id=instance_id,
            display_name=self.cfg.display_name,
            shape_label=shape_spec.label(),
            availability_domain=availability_domain,
            fault_domain=fault_domain,
            region=plan.snapshot.region,
            lifecycle_state=initial_state,
            attempts=max(1, self.stats.attempts),
            cycles=max(1, self.stats.cycles),
            elapsed_seconds=elapsed,
        )
        self.state_store.write_caught(preliminary, record_history=False)

        public_ip, private_ip, final_state = await asyncio.to_thread(
            service.wait_for_instance_ips,
            plan.compartment_id,
            instance_id,
            75,
        )

        caught = CaughtInstance(
            profile_name=self.cfg.name,
            tenancy_name=plan.snapshot.tenancy_name,
            account_email=plan.snapshot.account_email,
            instance_id=instance_id,
            display_name=self.cfg.display_name,
            shape_label=shape_spec.label(),
            availability_domain=availability_domain,
            fault_domain=fault_domain,
            region=plan.snapshot.region,
            lifecycle_state=final_state,
            public_ip=public_ip,
            private_ip=private_ip,
            attempts=max(1, self.stats.attempts),
            cycles=max(1, self.stats.cycles),
            elapsed_seconds=elapsed,
        )
        lock_path = self.state_store.write_caught(caught, record_history=True)
        self.stats.caught = caught
        self.stats.status = "CAUGHT"
        self.stats.next_wait_seconds = 0.0

        logger.info(
            "[%s] HOAN TAT | Name=%s | PublicIP=%s | PrivateIP=%s | State=%s | Lock=%s",
            self.cfg.name,
            caught.display_name,
            caught.public_ip or "pending",
            caught.private_ip or "-",
            caught.lifecycle_state,
            lock_path,
        )

        if self.callbacks:
            await self.callbacks.on_instance_caught(caught, str(lock_path))
        return True

    async def _handle_fatal(self, error: ClassifiedError) -> None:
        self.stats.status = "STOPPED"
        self.stats.fatal_reason = error.short_line()
        self.stats.last_error = error.short_line()
        self.stats.next_wait_seconds = 0.0
        logger.error("[%s] DUNG SAN (FATAL): %s", self.cfg.name, error.short_line())
        if error.hint:
            logger.error("[%s] Huong xu ly: %s", self.cfg.name, error.hint)
        if self.callbacks:
            await self.callbacks.on_worker_fatal(self.stats, error)
