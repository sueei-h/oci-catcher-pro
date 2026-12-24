"""Exit codes, domain models, and error taxonomy for OCI Catcher Pro."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional


class ExitCodes:
    """Process exit codes designed for clean Systemd & Docker integration.

    Systemd unit sets `Restart=on-failure` and `RestartPreventExitStatus=2 78`,
    ensuring fatal config/quota errors never cause an infinite restart loop.
    """

    SUCCESS = 0
    RUNTIME_CRASH = 1
    USAGE_OR_CONFIG_ERROR = 2
    FATAL_OCI_ERROR = 78  # EX_CONFIG / non-retryable OCI rejection


class AccountTier(str, Enum):
    """Account tier governs safety quota caps to prevent unexpected PAYG charges."""

    FREE_NEW = "free_new"      # Post-June 2026 Always Free: 2 OCPU / 12 GB ARM + 2 Micro + 200 GB
    FREE_LEGACY = "free_legacy"  # Pre-June 2026 Always Free / PAYG Free Cap: 4 OCPU / 24 GB ARM + 2 Micro + 200 GB
    PAYG_FREE_GUARD = "payg_free_guard"  # PAYG account strictly locked to 4 OCPU / 24 GB ARM + 200 GB (Zero Bill Guard)
    UNLIMITED = "unlimited"    # Explicit opt-out of free-tier guardrails (for paid instances)


@dataclass(frozen=True)
class QuotaLimits:
    """Maximum free-tier ceilings enforced by the pre-flight and runtime Quota Guard."""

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
    """Compute shape & flexible sizing."""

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
            ocpu_str = f"{self.ocpus:g}" if self.ocpus is not None else "default"
            mem_str = f"{self.memory_gb:g}" if self.memory_gb is not None else "default"
            return f"{self.shape} ({ocpu_str} OCPU / {mem_str} GB)"
        return self.shape


class RetryCategory(str, Enum):
    """Classification of a failed LaunchInstance attempt."""

    OUT_OF_CAPACITY = "out_of_capacity"
    THROTTLED = "throttled"          # HTTP 429
    SERVER_ERROR = "server_error"    # HTTP 5xx (non-capacity)
    NETWORK_ERROR = "network_error"  # Timeout / Connection reset (unknown if reached OCI!)
    UNKNOWN_TRANSIENT = "unknown_transient"  # Unrecognized error kept alive by safety valve
    FATAL = "fatal"                  # Non-retryable 4xx / Auth / LimitExceeded / Config


@dataclass
class ClassifiedError:
    """Structured error classification with Vietnamese & technical hints."""

    category: RetryCategory
    status: Optional[int]
    code: str
    message: str
    hint: Optional[str] = None

    @property
    def is_retryable(self) -> bool:
        return self.category != RetryCategory.FATAL

    def short_line(self) -> str:
        status_part = f"HTTP {self.status} " if self.status else ""
        return f"{status_part}{self.code}: {self.message}"


@dataclass
class TenancySnapshot:
    """Point-in-time audit of existing resources in the target compartment/tenancy."""

    tenancy_name: str
    region: str
    home_region: Optional[str]
    availability_domains: List[str]
    active_a1_ocpus: float = 0.0
    active_a1_memory_gb: float = 0.0
    active_e2_micro_count: int = 0
    used_storage_gb: int = 0
    existing_display_names: List[str] = field(default_factory=list)
    existing_instance_ids: Dict[str, str] = field(default_factory=dict)  # display_name -> ocid

    @property
    def is_home_region(self) -> bool:
        if not self.home_region:
            return True  # Best-effort if IAM policy hides region subscriptions
        return self.region.lower() == self.home_region.lower()


@dataclass
class CaughtInstance:
    """Details of a successfully launched OCI instance."""

    profile_name: str
    instance_id: str
    display_name: str
    shape_label: str
    availability_domain: str
    region: str
    lifecycle_state: str
    public_ip: Optional[str] = None
    private_ip: Optional[str] = None
    attempts: int = 1
    elapsed_seconds: float = 0.0

    @property
    def console_url(self) -> str:
        return f"https://cloud.oracle.com/compute/instances/{self.instance_id}?region={self.region}"


@dataclass
class WorkerStats:
    """Live telemetry for a single hunting profile, displayed on Telegram Live Dashboard."""

    profile_name: str
    display_name: str
    region: str = ""
    tenancy_name: str = ""
    status: str = "INITIALIZING"  # INITIALIZING, RUNNING, PAUSED, COOLDOWN_429, CAUGHT, STOPPED_FATAL
    current_shape: str = ""
    current_ad: str = ""
    attempts: int = 0
    capacity_errors: int = 0
    throttle_429_errors: int = 0
    network_errors: int = 0
    server_errors: int = 0
    consecutive_unknown: int = 0
    last_error: str = "Chưa có"
    last_attempt_utc: str = "—"
    next_wait_seconds: float = 0.0
    started_monotonic: float = 0.0
    caught: Optional[CaughtInstance] = None
    fatal_reason: Optional[str] = None
