"""Domain models, enums, quota limits, and telemetry types for OCI Catcher Pro v2."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Tuple


class ExitCodes:
    """Standard process exit codes for Systemd and Docker integration."""

    SUCCESS = 0
    RUNTIME_CRASH = 1
    USAGE_OR_CONFIG_ERROR = 2
    FATAL_OCI_ERROR = 78


class AccountTier(str, Enum):
    """Quota guard policy tiers preventing unexpected charges."""

    FREE_NEW = "free_new"                # Post-June 2026 Always Free: 2 OCPU / 12 GB ARM, 2 Micro, 200 GB
    FREE_LEGACY = "free_legacy"          # Pre-June 2026 Always Free: 4 OCPU / 24 GB ARM, 2 Micro, 200 GB
    PAYG_FREE_GUARD = "payg_free_guard"  # PAYG locked strictly to Always Free ceiling (4 OCPU / 24 GB + 200 GB)
    UNLIMITED = "unlimited"              # Paid / unrestricted


class SpeedMode(str, Enum):
    """Hunting cadence presets tuned for OCI Compute rate limits."""

    TURBO = "turbo"        # Fast burst for peak drop windows: 5s - 12s, ad_step 1.0s
    ADAPTIVE = "adaptive"  # AIMD auto-tuning sweet spot: 12s - 35s, ad_step 1.5s
    BALANCED = "balanced"  # Steady 24/7 multi-account: 25s - 50s, ad_step 2.0s
    SAFE = "safe"          # Conservative polling: 60s - 120s, ad_step 3.0s
    CUSTOM = "custom"      # Explicit user min/max/ad_step

    def preset_bounds(self) -> Tuple[float, float, float]:
        """Return (min_seconds, max_seconds, ad_step_seconds) for preset modes."""
        table: Dict[SpeedMode, Tuple[float, float, float]] = {
            SpeedMode.TURBO: (5.0, 12.0, 1.0),
            SpeedMode.ADAPTIVE: (12.0, 35.0, 1.5),
            SpeedMode.BALANCED: (25.0, 50.0, 2.0),
            SpeedMode.SAFE: (60.0, 120.0, 3.0),
            SpeedMode.CUSTOM: (15.0, 40.0, 1.5),
        }
        return table[self]


class FaultDomainMode(str, Enum):
    """Fault domain placement strategy inside each Availability Domain."""

    AUTO = "auto"      # Omit fault_domain (OCI hypervisor picks any available rack)
    HYBRID = "hybrid"  # Alternate AUTO (None) with explicit FAULT-DOMAIN-1..3 across cycles
    ROTATE = "rotate"  # Rotate explicitly through FAULT-DOMAIN-1, FAULT-DOMAIN-2, FAULT-DOMAIN-3


@dataclass(frozen=True)
class QuotaLimits:
    """Free-tier resource ceilings enforced by Quota Guard."""

    max_a1_ocpus: float
    max_a1_memory_gb: float
    max_e2_micro_instances: int
    max_total_storage_gb: int

    @classmethod
    def for_tier(cls, tier: AccountTier) -> "QuotaLimits":
        if tier == AccountTier.FREE_NEW:
            return cls(
                max_a1_ocpus=2.0,
                max_a1_memory_gb=12.0,
                max_e2_micro_instances=2,
                max_total_storage_gb=200,
            )
        if tier in (AccountTier.FREE_LEGACY, AccountTier.PAYG_FREE_GUARD):
            return cls(
                max_a1_ocpus=4.0,
                max_a1_memory_gb=24.0,
                max_e2_micro_instances=2,
                max_total_storage_gb=200,
            )
        return cls(
            max_a1_ocpus=9999.0,
            max_a1_memory_gb=99999.0,
            max_e2_micro_instances=9999,
            max_total_storage_gb=999999,
        )


@dataclass(frozen=True)
class ShapeSpec:
    """Compute shape and sizing configuration."""

    shape: str = "VM.Standard.A1.Flex"
    ocpus: Optional[float] = 2.0
    memory_gb: Optional[float] = 12.0

    @property
    def is_flex(self) -> bool:
        return self.shape.endswith(".Flex")

    @property
    def is_a1(self) -> bool:
        return self.shape == "VM.Standard.A1.Flex"

    @property
    def is_e2_micro(self) -> bool:
        return self.shape == "VM.Standard.E2.1.Micro"

    def label(self) -> str:
        if self.is_flex or (self.ocpus is not None and self.memory_gb is not None):
            ocpu_str = f"{self.ocpus:g}" if self.ocpus is not None else "auto"
            mem_str = f"{self.memory_gb:g}" if self.memory_gb is not None else "auto"
            return f"{self.shape} ({ocpu_str} OCPU / {mem_str} GB)"
        return self.shape

    def compact_label(self) -> str:
        short_shape = self.shape.replace("VM.Standard.", "")
        if self.is_e2_micro:
            return short_shape
        if self.ocpus is not None and self.memory_gb is not None:
            return f"{short_shape} {self.ocpus:g}C/{self.memory_gb:g}G"
        return short_shape


class RetryCategory(str, Enum):
    """Deterministic classification of a failed LaunchInstance call."""

    OUT_OF_CAPACITY = "out_of_capacity"
    THROTTLED = "throttled"                # HTTP 429 TooManyRequests
    SERVER_ERROR = "server_error"          # HTTP 5xx or transient 409 conflict
    NETWORK_ERROR = "network_error"        # Timeout / Reset (idempotent resend required)
    UNKNOWN_TRANSIENT = "unknown_transient"
    FATAL = "fatal"


@dataclass
class ClassifiedError:
    """Normalized OCI API error with optional Retry-After and troubleshooting hint."""

    category: RetryCategory
    status: Optional[int]
    code: str
    message: str
    hint: Optional[str] = None
    retry_after: Optional[float] = None
    is_limit_exceeded: bool = False

    @property
    def is_retryable(self) -> bool:
        return self.category != RetryCategory.FATAL

    def short_line(self) -> str:
        status_part = f"HTTP {self.status} " if self.status else ""
        msg = (self.message or "").strip()
        if len(msg) > 140:
            msg = msg[:137] + "..."
        return f"{status_part}{self.code}: {msg}" if msg else f"{status_part}{self.code}"


@dataclass(frozen=True)
class SubnetInfo:
    """Discovered VCN Subnet summary."""

    id: str
    display_name: str
    cidr_block: str
    is_public: bool

    def label(self) -> str:
        visibility = "public" if self.is_public else "private"
        return f"{self.display_name} ({self.cidr_block}, {visibility})"


@dataclass(frozen=True)
class ImageInfo:
    """Discovered OS Image summary."""

    id: str
    display_name: str
    operating_system: str
    operating_system_version: str


@dataclass(frozen=True)
class BootVolumeInfo:
    """Discovered Boot Volume summary."""

    id: str
    display_name: str
    availability_domain: str
    size_gb: int


@dataclass(frozen=True)
class InstanceSummary:
    """Existing compute instance summary for live audit and Telegram inspection."""

    id: str
    display_name: str
    shape: str
    ocpus: float
    memory_gb: float
    lifecycle_state: str
    availability_domain: str
    public_ip: Optional[str] = None
    private_ip: Optional[str] = None


@dataclass
class TenancySnapshot:
    """Live audit snapshot of tenancy/compartment resources."""

    tenancy_name: str
    account_email: Optional[str]
    region: str
    home_region: Optional[str]
    availability_domains: List[str]
    active_a1_ocpus: float = 0.0
    active_a1_memory_gb: float = 0.0
    active_e2_micro_count: int = 0
    used_storage_gb: int = 0
    instances: List[InstanceSummary] = field(default_factory=list)
    existing_display_names: List[str] = field(default_factory=list)
    existing_instance_ids: Dict[str, str] = field(default_factory=dict)

    @property
    def is_home_region(self) -> bool:
        if not self.home_region:
            return True
        return self.region.lower() == self.home_region.lower()


@dataclass
class CaughtInstance:
    """Result record for a successfully created (or reconciled) OCI instance."""

    profile_name: str
    tenancy_name: str
    account_email: Optional[str]
    instance_id: str
    display_name: str
    shape_label: str
    availability_domain: str
    fault_domain: Optional[str]
    region: str
    lifecycle_state: str
    public_ip: Optional[str] = None
    private_ip: Optional[str] = None
    attempts: int = 1
    cycles: int = 1
    elapsed_seconds: float = 0.0
    caught_at: float = 0.0  # epoch seconds (rendered in display timezone)

    @property
    def console_url(self) -> str:
        return f"https://cloud.oracle.com/compute/instances/{self.instance_id}?region={self.region}"


@dataclass
class WorkerStats:
    """Real-time telemetry for a single hunting profile."""

    profile_name: str
    display_name: str
    region: str = ""
    tenancy_name: str = ""
    account_email: str = ""
    status: str = "INIT"  # INIT, RUNNING, PAUSED, THROTTLED, CAUGHT, STOPPED
    speed_mode: str = "adaptive"
    current_shape: str = ""
    fallback_summary: str = ""
    current_ad: str = ""
    current_fd: str = ""
    ad_count: int = 1
    attempts: int = 0
    cycles: int = 0
    capacity_errors: int = 0
    throttle_429_errors: int = 0
    network_errors: int = 0
    server_errors: int = 0
    consecutive_unknown: int = 0
    last_error: str = "-"
    last_attempt_ts: float = 0.0  # epoch seconds (rendered in display timezone)
    current_base_delay: float = 0.0
    next_wait_seconds: float = 0.0
    started_monotonic: float = 0.0
    caught: Optional[CaughtInstance] = None
    fatal_reason: Optional[str] = None
