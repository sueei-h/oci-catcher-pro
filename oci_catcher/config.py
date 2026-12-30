"""Configuration loader supporting single-account (.env) and multi-account (config.yaml)."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import dotenv_values
import yaml

from oci_catcher.models import AccountTier, FaultDomainMode, ShapeSpec, SpeedMode
from oci_catcher.timeutil import DEFAULT_TIMEZONE, parse_timezone


class ConfigError(ValueError):
    """Raised when configuration or credentials fail validation."""


@dataclass
class TelegramConfig:
    """Minimalist two-way Telegram Bot and notification configuration."""

    bot_token: Optional[str] = None
    chat_id: Optional[str] = None
    dashboard_update_seconds: int = 25
    interactive_commands: bool = True
    keep_bot_alive: bool = True
    webhook_url: Optional[str] = None

    @property
    def allowed_chat_ids(self) -> List[str]:
        if not self.chat_id:
            return []
        items = [x.strip() for x in str(self.chat_id).split(",") if x.strip()]
        return [
            x for x in items
            if x.lower() not in ("xxxx", "your_chat_id", "none", "null")
        ]

    @property
    def primary_chat_id(self) -> Optional[str]:
        ids = self.allowed_chat_ids
        return ids[0] if ids else None

    @property
    def enabled(self) -> bool:
        return bool(
            self.bot_token
            and self.primary_chat_id
            and self.bot_token.strip().lower() not in ("", "xxxx", "your_bot_token")
        )


@dataclass
class TargetProfileConfig:
    """Configuration for a single OCI hunting worker."""

    name: str = "default"
    enabled: bool = True

    # Auth Option A: ~/.oci/config
    oci_config_file: str = "~/.oci/config"
    oci_profile: str = "DEFAULT"

    # Auth Option B: inline credentials
    tenancy_ocid: Optional[str] = None
    user_ocid: Optional[str] = None
    fingerprint: Optional[str] = None
    key_file: Optional[str] = None
    key_content: Optional[str] = None
    pass_phrase: Optional[str] = None
    region: Optional[str] = None

    # Placement & network (empty = auto-discover)
    compartment_id: Optional[str] = None
    availability_domains: List[str] = field(default_factory=list)
    subnet_id: Optional[str] = None
    assign_public_ip: bool = True

    # Compute shape & cascade fallbacks
    display_name: str = "oci-free-arm-1"
    shape: str = "VM.Standard.A1.Flex"
    ocpus: Optional[float] = 2.0
    memory_gb: Optional[float] = 12.0
    fallback_shapes: List[ShapeSpec] = field(default_factory=list)
    primary_priority_cycles: int = 1

    # Boot source
    image_id: Optional[str] = None
    operating_system: str = "Canonical Ubuntu"
    operating_system_version: Optional[str] = None
    boot_volume_gb: Optional[int] = None
    boot_volume_id: Optional[str] = None

    # SSH & cloud-init
    ssh_public_key: Optional[str] = None
    ssh_key_file: Optional[str] = None
    cloud_init_file: Optional[str] = None

    # Safety & Adaptive Pacing Engine
    account_tier: AccountTier = AccountTier.FREE_NEW
    require_home_region: bool = True
    speed_mode: SpeedMode = SpeedMode.ADAPTIVE
    sweep_all_ads: bool = True
    ad_step_seconds: float = 1.5
    fault_domain_mode: FaultDomainMode = FaultDomainMode.AUTO
    retry_min_seconds: float = 12.0
    retry_max_seconds: float = 35.0
    backoff_429_multiplier: float = 1.45
    max_backoff_seconds: float = 180.0
    max_attempts: Optional[int] = None
    max_consecutive_unknown: int = 15

    def primary_shape_spec(self) -> ShapeSpec:
        if self.shape == "VM.Standard.E2.1.Micro":
            return ShapeSpec(shape=self.shape, ocpus=1.0, memory_gb=1.0)
        return ShapeSpec(shape=self.shape, ocpus=self.ocpus, memory_gb=self.memory_gb)

    def all_shape_specs(self) -> List[ShapeSpec]:
        specs = [self.primary_shape_spec()]
        for fb in self.fallback_shapes:
            if fb not in specs:
                specs.append(fb)
        return specs

    def fallback_compact_summary(self) -> str:
        if not self.fallback_shapes:
            return ""
        return ", ".join(s.compact_label() for s in self.fallback_shapes)

    def resolve_ssh_authorized_keys(self) -> str:
        """Load and validate SSH public key (.pub), strictly rejecting private keys."""
        raw_key = (self.ssh_public_key or "").strip()
        if not raw_key and self.ssh_key_file:
            key_path = expand_path(self.ssh_key_file)
            if not key_path.is_file():
                raise ConfigError(
                    f"[{self.name}] Khong tim thay file SSH public key: {key_path}"
                )
            raw_key = key_path.read_text(encoding="utf-8").strip()

        if not raw_key and not self.boot_volume_id:
            for candidate in (
                "~/.ssh/id_ed25519.pub",
                "~/.ssh/id_rsa.pub",
                f"~/.ssh/oci_{self.name}.pub",
            ):
                p = expand_path(candidate)
                if p.is_file():
                    raw_key = p.read_text(encoding="utf-8").strip()
                    break

        if not raw_key and not self.boot_volume_id:
            raise ConfigError(
                f"[{self.name}] Thieu SSH Public Key. Hay cau hinh SSH_PUBLIC_KEY hoac SSH_KEY_FILE (.pub)."
            )

        if "PRIVATE KEY" in raw_key:
            raise ConfigError(
                f"[{self.name}] LOI BAO MAT: Ban dang tro vao PRIVATE KEY. "
                "Chi duoc phep dung SSH PUBLIC KEY (file .pub bat dau bang ssh-ed25519 / ssh-rsa)."
            )
        return raw_key

    def validate(self) -> None:
        if self.retry_min_seconds < 2.0:
            raise ConfigError(
                f"[{self.name}] RETRY_MIN ({self.retry_min_seconds}s) qua thap (< 2s)."
            )
        if self.retry_max_seconds < self.retry_min_seconds:
            raise ConfigError(
                f"[{self.name}] RETRY_MAX ({self.retry_max_seconds}s) phai >= RETRY_MIN ({self.retry_min_seconds}s)."
            )
        if self.ad_step_seconds < 0.3:
            raise ConfigError(
                f"[{self.name}] AD_STEP_SECONDS ({self.ad_step_seconds}s) phai >= 0.3s."
            )
        if self.primary_priority_cycles < 1:
            raise ConfigError(
                f"[{self.name}] PRIMARY_PRIORITY_CYCLES phai >= 1."
            )
        if self.boot_volume_gb is not None:
            if self.boot_volume_gb < 47:
                raise ConfigError(
                    f"[{self.name}] BOOT_VOLUME_GB={self.boot_volume_gb} nho hon muc toi thieu cua OCI (47-50 GB)."
                )
            if self.account_tier != AccountTier.UNLIMITED and self.boot_volume_gb > 200:
                raise ConfigError(
                    f"[{self.name}] BOOT_VOLUME_GB={self.boot_volume_gb} vuot qua 200 GB Always Free."
                )
        if self.shape.endswith(".Flex"):
            if not self.ocpus or self.ocpus <= 0 or not self.memory_gb or self.memory_gb <= 0:
                raise ConfigError(
                    f"[{self.name}] Shape {self.shape} bat buoc co OCPUS > 0 va MEMORY_GB > 0."
                )
        self.resolve_ssh_authorized_keys()


@dataclass
class AppConfig:
    """Top-level runtime configuration."""

    telegram: TelegramConfig
    profiles: List[TargetProfileConfig]
    state_dir: Path = Path("./state")
    log_dir: Path = Path("./logs")
    log_level: str = "INFO"
    timezone: str = DEFAULT_TIMEZONE
    source_path: Optional[Path] = None


def _validated_timezone(raw: Any) -> str:
    try:
        name, _tz = parse_timezone(_clean_opt_str(raw))
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    return name


def persist_timezone(path: Optional[Path], tz_name: str) -> bool:
    """Write TIMEZONE into the active .env or config.yaml so it survives restarts."""
    if not path or not path.is_file():
        return False
    if path.suffix.lower() in (".yaml", ".yml"):
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            return False
        raw["timezone"] = tz_name
        path.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8")
        return True

    lines = path.read_text(encoding="utf-8").splitlines()
    out: List[str] = []
    replaced = False
    for line in lines:
        if line.strip().startswith("TIMEZONE="):
            if not replaced:
                out.append(f'TIMEZONE="{tz_name}"')
                replaced = True
            continue
        out.append(line)
    if not replaced:
        out.append(f'TIMEZONE="{tz_name}"')
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return True


def expand_path(raw: str) -> Path:
    """Cross-platform path expansion for ~, $HOME, ${HOME}, %USERPROFILE%."""
    home = str(Path.home())
    expanded = (
        raw.strip()
        .replace("${HOME}", home)
        .replace("$HOME", home)
        .replace("%USERPROFILE%", home)
    )
    return Path(os.path.expanduser(os.path.expandvars(expanded)))


def _clean_opt_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in ("xxxx", "none", "null"):
        return None
    return s


def _parse_bool(val: Any, default: bool = True) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if not s:
        return default
    return s in ("1", "true", "yes", "y", "on")


def _parse_csv_list(val: Any) -> List[str]:
    if not val:
        return []
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip() and str(x).strip().lower() != "xxxx"]
    return [x.strip() for x in str(val).split(",") if x.strip() and x.strip().lower() != "xxxx"]


def parse_fallback_shapes(raw: Any, default_shape: str = "VM.Standard.A1.Flex") -> List[ShapeSpec]:
    """Parse fallback shapes from YAML list or compact string like '2:12,1:6'."""
    if not raw:
        return []
    result: List[ShapeSpec] = []
    if isinstance(raw, str):
        for token in raw.split(","):
            token = token.strip()
            if not token:
                continue
            if ":" in token:
                parts = token.split(":")
                if len(parts) == 2:
                    result.append(
                        ShapeSpec(shape=default_shape, ocpus=float(parts[0]), memory_gb=float(parts[1]))
                    )
                elif len(parts) == 3:
                    result.append(
                        ShapeSpec(
                            shape=parts[0].strip(),
                            ocpus=float(parts[1]),
                            memory_gb=float(parts[2]),
                        )
                    )
            elif token == "VM.Standard.E2.1.Micro":
                result.append(ShapeSpec(shape=token, ocpus=1.0, memory_gb=1.0))
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                sh = item.get("shape", default_shape)
                oc = float(item["ocpus"]) if item.get("ocpus") is not None else None
                mem = float(item["memory_gb"]) if item.get("memory_gb") is not None else None
                result.append(ShapeSpec(shape=sh, ocpus=oc, memory_gb=mem))
            elif isinstance(item, str):
                result.extend(parse_fallback_shapes(item, default_shape))
    return result


def parse_tier(raw: Optional[str]) -> AccountTier:
    if not raw:
        return AccountTier.FREE_NEW
    norm = raw.strip().lower()
    mapping = {
        "free_new": AccountTier.FREE_NEW,
        "free": AccountTier.FREE_NEW,
        "free_2026": AccountTier.FREE_NEW,
        "free_legacy": AccountTier.FREE_LEGACY,
        "legacy": AccountTier.FREE_LEGACY,
        "payg": AccountTier.PAYG_FREE_GUARD,
        "payg_free_guard": AccountTier.PAYG_FREE_GUARD,
        "unlimited": AccountTier.UNLIMITED,
        "paid": AccountTier.UNLIMITED,
    }
    if norm not in mapping:
        raise ConfigError(
            f"ACCOUNT_TIER '{raw}' khong hop le. Chon: free_new, free_legacy, payg_free_guard, unlimited."
        )
    return mapping[norm]


def parse_speed_mode(raw: Optional[str]) -> SpeedMode:
    if not raw:
        return SpeedMode.ADAPTIVE
    norm = raw.strip().lower()
    mapping = {
        "turbo": SpeedMode.TURBO,
        "fast": SpeedMode.TURBO,
        "adaptive": SpeedMode.ADAPTIVE,
        "auto": SpeedMode.ADAPTIVE,
        "balanced": SpeedMode.BALANCED,
        "normal": SpeedMode.BALANCED,
        "safe": SpeedMode.SAFE,
        "slow": SpeedMode.SAFE,
        "custom": SpeedMode.CUSTOM,
    }
    if norm not in mapping:
        raise ConfigError(
            f"SPEED_MODE '{raw}' khong hop le. Chon: turbo, adaptive, balanced, safe, custom."
        )
    return mapping[norm]


def parse_fault_domain_mode(raw: Optional[str]) -> FaultDomainMode:
    if not raw:
        return FaultDomainMode.AUTO
    norm = raw.strip().lower()
    mapping = {
        "auto": FaultDomainMode.AUTO,
        "none": FaultDomainMode.AUTO,
        "hybrid": FaultDomainMode.HYBRID,
        "rotate": FaultDomainMode.ROTATE,
    }
    if norm not in mapping:
        raise ConfigError(
            f"FAULT_DOMAIN_MODE '{raw}' khong hop le. Chon: auto, hybrid, rotate."
        )
    return mapping[norm]


def _resolve_timing(
    raw_mode: Optional[str],
    raw_min: Optional[Any],
    raw_max: Optional[Any],
    raw_ad_step: Optional[Any],
    raw_single_interval: Optional[Any] = None,
) -> tuple[SpeedMode, float, float, float]:
    """Resolve SpeedMode and (min_s, max_s, ad_step_s) consistently across .env and YAML."""
    mode = parse_speed_mode(raw_mode)
    preset_min, preset_max, preset_step = mode.preset_bounds()

    min_clean = _clean_opt_str(raw_min)
    max_clean = _clean_opt_str(raw_max)
    step_clean = _clean_opt_str(raw_ad_step)
    single_clean = _clean_opt_str(raw_single_interval)

    if min_clean is not None or max_clean is not None:
        retry_min = float(min_clean) if min_clean is not None else preset_min
        retry_max = float(max_clean) if max_clean is not None else max(retry_min, preset_max)
        if raw_mode is None:
            mode = SpeedMode.ADAPTIVE
    elif single_clean is not None:
        base = max(2.0, float(single_clean))
        retry_min = base
        retry_max = round(max(base + 3.0, base * 1.5), 1)
    else:
        retry_min, retry_max = preset_min, preset_max

    ad_step = float(step_clean) if step_clean is not None else preset_step
    return mode, retry_min, retry_max, ad_step


def load_from_env(env_file: Optional[Path] = None) -> AppConfig:
    """Load configuration from environment variables and optional .env file."""
    file_vars: Dict[str, Optional[str]] = {}
    if env_file and env_file.is_file():
        file_vars = dotenv_values(env_file)

    def get(key: str, *aliases: str, default: Any = None) -> Any:
        for k in (key, *aliases):
            if k in os.environ and os.environ[k].strip() != "":
                return os.environ[k].strip()
        for k in (key, *aliases):
            if k in file_vars and file_vars[k] is not None and str(file_vars[k]).strip() != "":
                return str(file_vars[k]).strip()
        return default

    telegram = TelegramConfig(
        bot_token=_clean_opt_str(get("TELEGRAM_BOT_TOKEN", "BOT_TOKEN")),
        chat_id=_clean_opt_str(get("TELEGRAM_CHAT_ID", "UID")),
        dashboard_update_seconds=int(get("TELEGRAM_UPDATE_SECONDS", default="25")),
        interactive_commands=_parse_bool(get("TELEGRAM_INTERACTIVE"), default=True),
        keep_bot_alive=_parse_bool(get("KEEP_BOT_ALIVE"), default=True),
        webhook_url=_clean_opt_str(get("WEBHOOK_URL")),
    )

    shape = _clean_opt_str(get("SHAPE", default="VM.Standard.A1.Flex")) or "VM.Standard.A1.Flex"
    ads = _parse_csv_list(get("AVAILABILITY_DOMAINS")) or _parse_csv_list(get("AVAILABILITY_DOMAIN"))

    mode, retry_min, retry_max, ad_step = _resolve_timing(
        raw_mode=_clean_opt_str(get("SPEED_MODE")),
        raw_min=get("RETRY_MIN"),
        raw_max=get("RETRY_MAX"),
        raw_ad_step=get("AD_STEP_SECONDS"),
        raw_single_interval=get("MINIMUM_TIME_INTERVAL", "RETRY_INTERVAL"),
    )

    boot_gb_raw = _clean_opt_str(get("BOOT_VOLUME_GB", "BOOT_VOLUME_SIZE_IN_GBS"))
    max_attempts_raw = _clean_opt_str(get("MAX_ATTEMPTS"))
    default_ocpus = "1" if shape == "VM.Standard.E2.1.Micro" else "2"
    default_mem = "1" if shape == "VM.Standard.E2.1.Micro" else "12"

    profile = TargetProfileConfig(
        name=_clean_opt_str(get("PROFILE_NAME", default="default")) or "default",
        oci_config_file=_clean_opt_str(get("OCI_CONFIG_FILE", default="~/.oci/config")) or "~/.oci/config",
        oci_profile=_clean_opt_str(get("OCI_CLI_PROFILE", "OCI_PROFILE", default="DEFAULT")) or "DEFAULT",
        tenancy_ocid=_clean_opt_str(get("OCI_TENANCY_OCID")),
        user_ocid=_clean_opt_str(get("OCI_USER_OCID")),
        fingerprint=_clean_opt_str(get("OCI_FINGERPRINT")),
        key_file=_clean_opt_str(get("OCI_KEY_FILE")),
        key_content=_clean_opt_str(get("OCI_KEY_CONTENT")),
        pass_phrase=_clean_opt_str(get("OCI_KEY_PASSPHRASE")),
        region=_clean_opt_str(get("OCI_REGION")),
        compartment_id=_clean_opt_str(get("COMPARTMENT_ID")),
        availability_domains=ads,
        subnet_id=_clean_opt_str(get("SUBNET_ID")),
        assign_public_ip=_parse_bool(get("ASSIGN_PUBLIC_IP"), default=True),
        display_name=_clean_opt_str(get("DISPLAY_NAME", "INSTANCE_NAME", default="oci-free-arm-1")) or "oci-free-arm-1",
        shape=shape,
        ocpus=float(get("OCPUS", default=default_ocpus)),
        memory_gb=float(get("MEMORY_GB", "MEMORY_IN_GBS", default=default_mem)),
        fallback_shapes=parse_fallback_shapes(get("FALLBACK_SHAPES"), default_shape=shape),
        primary_priority_cycles=int(get("PRIMARY_PRIORITY_CYCLES", default="1")),
        image_id=_clean_opt_str(get("IMAGE_ID")),
        operating_system=_clean_opt_str(get("OPERATING_SYSTEM", default="Canonical Ubuntu")) or "Canonical Ubuntu",
        operating_system_version=_clean_opt_str(get("OPERATING_SYSTEM_VERSION")),
        boot_volume_gb=int(boot_gb_raw) if boot_gb_raw else None,
        boot_volume_id=_clean_opt_str(get("BOOT_VOLUME_ID")),
        ssh_public_key=_clean_opt_str(get("SSH_PUBLIC_KEY", "SSH_AUTHORIZED_KEYS")),
        ssh_key_file=_clean_opt_str(get("SSH_KEY_FILE")),
        cloud_init_file=_clean_opt_str(get("CLOUD_INIT_FILE")),
        account_tier=parse_tier(_clean_opt_str(get("ACCOUNT_TIER", default="free_new"))),
        require_home_region=_parse_bool(get("REQUIRE_HOME_REGION"), default=True),
        speed_mode=mode,
        sweep_all_ads=_parse_bool(get("SWEEP_ALL_ADS"), default=True),
        ad_step_seconds=ad_step,
        fault_domain_mode=parse_fault_domain_mode(_clean_opt_str(get("FAULT_DOMAIN_MODE"))),
        retry_min_seconds=retry_min,
        retry_max_seconds=retry_max,
        backoff_429_multiplier=float(get("BACKOFF_429_MULTIPLIER", default="1.45")),
        max_backoff_seconds=float(get("MAX_BACKOFF_SECONDS", default="180")),
        max_attempts=int(max_attempts_raw) if max_attempts_raw else None,
        max_consecutive_unknown=int(get("MAX_CONSECUTIVE_UNKNOWN", default="15")),
    )

    return AppConfig(
        telegram=telegram,
        profiles=[profile],
        state_dir=expand_path(str(get("STATE_DIR", default="./state"))),
        log_dir=expand_path(str(get("LOG_DIR", default="./logs"))),
        log_level=str(get("LOG_LEVEL", default="INFO")),
        timezone=_validated_timezone(get("TIMEZONE", "DISPLAY_TIMEZONE", default=DEFAULT_TIMEZONE)),
        source_path=env_file if env_file and env_file.is_file() else None,
    )


def load_from_yaml(yaml_path: Path) -> AppConfig:
    """Load multi-account / multi-target configuration from config.yaml."""
    if not yaml_path.is_file():
        raise ConfigError(f"Khong tim thay file cau hinh YAML: {yaml_path}")

    raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigError("Cau truc file YAML khong hop le.")

    tg_raw = raw.get("telegram") or {}
    telegram = TelegramConfig(
        bot_token=_clean_opt_str(os.environ.get("TELEGRAM_BOT_TOKEN") or tg_raw.get("bot_token")),
        chat_id=_clean_opt_str(os.environ.get("TELEGRAM_CHAT_ID") or tg_raw.get("chat_id")),
        dashboard_update_seconds=int(tg_raw.get("dashboard_update_seconds", 25)),
        interactive_commands=_parse_bool(tg_raw.get("interactive_commands"), default=True),
        keep_bot_alive=_parse_bool(tg_raw.get("keep_bot_alive"), default=True),
        webhook_url=_clean_opt_str(os.environ.get("WEBHOOK_URL") or tg_raw.get("webhook_url")),
    )

    defaults = raw.get("defaults") or {}
    profiles_raw = raw.get("profiles") or []
    if not profiles_raw:
        raise ConfigError("File YAML phai khai bao it nhat 1 muc trong `profiles:`.")

    profiles: List[TargetProfileConfig] = []
    seen_names = set()
    for idx, item in enumerate(profiles_raw, start=1):
        merged = {**defaults, **(item or {})}
        name = _clean_opt_str(merged.get("name")) or f"profile-{idx}"
        if name in seen_names:
            raise ConfigError(f"Trung ten profile '{name}' trong file YAML.")
        seen_names.add(name)

        shape = _clean_opt_str(merged.get("shape")) or "VM.Standard.A1.Flex"
        default_ocpus = 1.0 if shape == "VM.Standard.E2.1.Micro" else 2.0
        default_mem = 1.0 if shape == "VM.Standard.E2.1.Micro" else 12.0

        mode, retry_min, retry_max, ad_step = _resolve_timing(
            raw_mode=_clean_opt_str(merged.get("speed_mode")),
            raw_min=merged.get("retry_min_seconds"),
            raw_max=merged.get("retry_max_seconds"),
            raw_ad_step=merged.get("ad_step_seconds"),
        )

        prof = TargetProfileConfig(
            name=name,
            enabled=_parse_bool(merged.get("enabled"), default=True),
            oci_config_file=_clean_opt_str(merged.get("oci_config_file")) or "~/.oci/config",
            oci_profile=_clean_opt_str(merged.get("oci_profile")) or "DEFAULT",
            tenancy_ocid=_clean_opt_str(merged.get("tenancy_ocid")),
            user_ocid=_clean_opt_str(merged.get("user_ocid")),
            fingerprint=_clean_opt_str(merged.get("fingerprint")),
            key_file=_clean_opt_str(merged.get("key_file")),
            key_content=_clean_opt_str(merged.get("key_content")),
            pass_phrase=_clean_opt_str(merged.get("pass_phrase")),
            region=_clean_opt_str(merged.get("region")),
            compartment_id=_clean_opt_str(merged.get("compartment_id")),
            availability_domains=_parse_csv_list(
                merged.get("availability_domains") or merged.get("availability_domain")
            ),
            subnet_id=_clean_opt_str(merged.get("subnet_id")),
            assign_public_ip=_parse_bool(merged.get("assign_public_ip"), default=True),
            display_name=_clean_opt_str(merged.get("display_name")) or f"oci-{name}",
            shape=shape,
            ocpus=float(merged.get("ocpus", default_ocpus)),
            memory_gb=float(merged.get("memory_gb", default_mem)),
            fallback_shapes=parse_fallback_shapes(merged.get("fallback_shapes"), default_shape=shape),
            primary_priority_cycles=int(merged.get("primary_priority_cycles", 1)),
            image_id=_clean_opt_str(merged.get("image_id")),
            operating_system=_clean_opt_str(merged.get("operating_system")) or "Canonical Ubuntu",
            operating_system_version=_clean_opt_str(merged.get("operating_system_version")),
            boot_volume_gb=int(merged["boot_volume_gb"]) if merged.get("boot_volume_gb") is not None else None,
            boot_volume_id=_clean_opt_str(merged.get("boot_volume_id")),
            ssh_public_key=_clean_opt_str(merged.get("ssh_public_key")),
            ssh_key_file=_clean_opt_str(merged.get("ssh_key_file")),
            cloud_init_file=_clean_opt_str(merged.get("cloud_init_file")),
            account_tier=parse_tier(_clean_opt_str(merged.get("account_tier"))),
            require_home_region=_parse_bool(merged.get("require_home_region"), default=True),
            speed_mode=mode,
            sweep_all_ads=_parse_bool(merged.get("sweep_all_ads"), default=True),
            ad_step_seconds=ad_step,
            fault_domain_mode=parse_fault_domain_mode(_clean_opt_str(merged.get("fault_domain_mode"))),
            retry_min_seconds=retry_min,
            retry_max_seconds=retry_max,
            backoff_429_multiplier=float(merged.get("backoff_429_multiplier", 1.45)),
            max_backoff_seconds=float(merged.get("max_backoff_seconds", 180.0)),
            max_attempts=int(merged["max_attempts"]) if merged.get("max_attempts") is not None else None,
            max_consecutive_unknown=int(merged.get("max_consecutive_unknown", 15)),
        )
        if prof.enabled:
            profiles.append(prof)

    if not profiles:
        raise ConfigError("Khong co profile nao dang bat (`enabled: true`).")

    return AppConfig(
        telegram=telegram,
        profiles=profiles,
        state_dir=expand_path(str(raw.get("state_dir", "./state"))),
        log_dir=expand_path(str(raw.get("log_dir", "./logs"))),
        log_level=str(raw.get("log_level", "INFO")),
        timezone=_validated_timezone(
            os.environ.get("TIMEZONE") or raw.get("timezone") or DEFAULT_TIMEZONE
        ),
        source_path=yaml_path,
    )


def load_config(config_path: Optional[Path] = None, env_path: Optional[Path] = None) -> AppConfig:
    """Auto-detect config.yaml vs .env configuration."""
    if config_path:
        if config_path.suffix.lower() in (".yaml", ".yml"):
            return load_from_yaml(config_path)
        return load_from_env(config_path)

    if env_path:
        return load_from_env(env_path)

    for candidate in (Path("config.yaml"), Path("config.yml")):
        if candidate.is_file():
            return load_from_yaml(candidate)

    default_env = Path(".env")
    return load_from_env(default_env if default_env.is_file() else None)
