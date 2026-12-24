"""OCI SDK wrapper with disabled internal retries, Auto-Discovery, Quota Guard, and Public IP resolver."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

import oci

from oci_catcher.config import ConfigError, TargetProfileConfig, expand_path
from oci_catcher.models import (
    AccountTier,
    QuotaLimits,
    ShapeSpec,
    TenancySnapshot,
)

logger = logging.getLogger("oci_catcher.oci")


@dataclass
class ResolvedLaunchPlan:
    """Validated and auto-discovered OCI resource identifiers ready for LaunchInstance."""

    compartment_id: str
    availability_domains: List[str]
    subnet_id: str
    subnet_name: str
    image_id: Optional[str]
    image_name: Optional[str]
    boot_volume_id: Optional[str]
    boot_volume_gb: Optional[int]
    assign_public_ip: bool
    ssh_authorized_keys: str
    user_data_b64: Optional[str]
    snapshot: TenancySnapshot


class OciServiceWrapper:
    """Encapsulates all OCI Compute, Identity, VirtualNetwork, and Blockstorage calls.

    Crucial design: `retry_strategy=oci.retry.NoneRetryStrategy()` disables the OCI Python SDK's
    hidden internal exponential retry loop so our Smart Catcher Engine retains 100% control over
    timing, jitter, AD rotation, and `opc-retry-token` preservation.
    """

    def __init__(self, profile_cfg: TargetProfileConfig) -> None:
        self.cfg = profile_cfg
        self.oci_config = self._build_sdk_config(profile_cfg)
        self.tenancy_id: str = self.oci_config["tenancy"]
        self.region: str = self.oci_config["region"]

        no_retry = oci.retry.NoneRetryStrategy()
        timeout = (20.0, 60.0)  # (connect_timeout, read_timeout)

        self.compute = oci.core.ComputeClient(
            self.oci_config, retry_strategy=no_retry, timeout=timeout
        )
        self.identity = oci.identity.IdentityClient(
            self.oci_config, retry_strategy=no_retry, timeout=timeout
        )
        self.network = oci.core.VirtualNetworkClient(
            self.oci_config, retry_strategy=no_retry, timeout=timeout
        )
        self.storage = oci.core.BlockstorageClient(
            self.oci_config, retry_strategy=no_retry, timeout=timeout
        )

    @staticmethod
    def _build_sdk_config(cfg: TargetProfileConfig) -> Dict[str, Any]:
        """Support both `~/.oci/config` profiles and pure inline/env credentials (with passphrase)."""
        if cfg.tenancy_ocid and cfg.user_ocid and cfg.fingerprint and (cfg.key_file or cfg.key_content) and cfg.region:
            sdk_cfg: Dict[str, Any] = {
                "tenancy": cfg.tenancy_ocid,
                "user": cfg.user_ocid,
                "fingerprint": cfg.fingerprint,
                "region": cfg.region,
            }
            if cfg.key_content:
                # Support literal \n in single-line env vars (e.g. Docker / PaaS)
                sdk_cfg["key_content"] = cfg.key_content.replace("\\n", "\n")
            elif cfg.key_file:
                sdk_cfg["key_file"] = str(expand_path(cfg.key_file))
            if cfg.pass_phrase:
                sdk_cfg["pass_phrase"] = cfg.pass_phrase
            oci.config.validate_config(sdk_cfg)
            return sdk_cfg

        config_path = expand_path(cfg.oci_config_file)
        if not config_path.is_file():
            raise ConfigError(
                f"[{cfg.name}] Không tìm thấy file cấu hình OCI tại '{config_path}'. "
                "Hãy tạo ~/.oci/config hoặc điền trực tiếp OCI_TENANCY_OCID, OCI_USER_OCID, "
                "OCI_FINGERPRINT, OCI_KEY_FILE/OCI_KEY_CONTENT, OCI_REGION vào .env / config.yaml."
            )
        sdk_cfg = oci.config.from_file(file_location=str(config_path), profile_name=cfg.oci_profile)
        # Allow selectively overriding region or passphrase from profile config
        if cfg.region:
            sdk_cfg["region"] = cfg.region
        if cfg.pass_phrase:
            sdk_cfg["pass_phrase"] = cfg.pass_phrase
        if cfg.key_file:
            sdk_cfg["key_file"] = str(expand_path(cfg.key_file))
        elif "key_file" in sdk_cfg:
            sdk_cfg["key_file"] = str(expand_path(sdk_cfg["key_file"]))
        oci.config.validate_config(sdk_cfg)
        return sdk_cfg

    def get_home_region(self) -> Optional[str]:
        """Return tenancy home region name if permitted by IAM policy."""
        try:
            subs = self.identity.list_region_subscriptions(self.tenancy_id).data
            for sub in subs:
                if getattr(sub, "is_home_region", False):
                    return sub.region_name
        except Exception as exc:
            logger.debug("[%s] Không đọc được regionSubscriptions (bỏ qua): %s", self.cfg.name, exc)
        return None

    def get_tenancy_name(self) -> str:
        try:
            return self.identity.get_tenancy(self.tenancy_id).data.name or self.tenancy_id[-12:]
        except Exception:
            return self.tenancy_id[-12:]

    def list_availability_domains(self) -> List[str]:
        ads = self.identity.list_availability_domains(self.tenancy_id).data
        return [ad.name for ad in ads if getattr(ad, "name", None)]

    def audit_tenancy_resources(
        self, compartment_id: str, availability_domains: Optional[List[str]] = None
    ) -> TenancySnapshot:
        """Audit active compute instances, OCPUs, RAM, and total Boot + Block storage."""
        tenancy_name = self.get_tenancy_name()
        home_region = self.get_home_region()
        ads = availability_domains or self.list_availability_domains()

        snap = TenancySnapshot(
            tenancy_name=tenancy_name,
            region=self.region,
            home_region=home_region,
            availability_domains=ads,
        )

        # 1. Active instances in target compartment
        instances = oci.pagination.list_call_get_all_results(
            self.compute.list_instances, compartment_id=compartment_id
        ).data
        for inst in instances:
            state = (getattr(inst, "lifecycle_state", "") or "").upper()
            if state in ("TERMINATING", "TERMINATED"):
                continue
            dname = getattr(inst, "display_name", "") or ""
            if dname:
                snap.existing_display_names.append(dname)
                snap.existing_instance_ids[dname] = inst.id

            shape = getattr(inst, "shape", "") or ""
            sc = getattr(inst, "shape_config", None)
            if shape == "VM.Standard.A1.Flex":
                snap.active_a1_ocpus += float(getattr(sc, "ocpus", 0.0) or 0.0)
                snap.active_a1_memory_gb += float(getattr(sc, "memory_in_gbs", 0.0) or 0.0)
            elif shape == "VM.Standard.E2.1.Micro":
                snap.active_e2_micro_count += 1

        # 2. Active Block Volumes + Boot Volumes across ADs
        total_storage = 0
        try:
            block_vols = oci.pagination.list_call_get_all_results(
                self.storage.list_volumes, compartment_id=compartment_id
            ).data
            for vol in block_vols:
                if (getattr(vol, "lifecycle_state", "") or "").upper() not in ("TERMINATING", "TERMINATED"):
                    total_storage += int(getattr(vol, "size_in_gbs", 0) or 0)

            for ad in ads:
                boot_vols = oci.pagination.list_call_get_all_results(
                    self.storage.list_boot_volumes,
                    availability_domain=ad,
                    compartment_id=compartment_id,
                ).data
                for bvol in boot_vols:
                    if (getattr(bvol, "lifecycle_state", "") or "").upper() not in ("TERMINATING", "TERMINATED"):
                        total_storage += int(getattr(bvol, "size_in_gbs", 0) or 0)
        except Exception as exc:
            logger.warning("[%s] Không thể kiểm tra đầy đủ dung lượng Volume (IAM giới hạn?): %s", self.cfg.name, exc)

        snap.used_storage_gb = total_storage
        return snap

    def discover_subnet(self, compartment_id: str, want_public: bool = True) -> Tuple[str, str]:
        """Auto-discover a suitable Subnet OCID in the compartment."""
        subnets = oci.pagination.list_call_get_all_results(
            self.network.list_subnets, compartment_id=compartment_id
        ).data
        active = [
            s for s in subnets
            if (getattr(s, "lifecycle_state", "AVAILABLE") or "").upper() == "AVAILABLE"
        ]
        if want_public:
            public_subnets = [
                s for s in active if not getattr(s, "prohibit_public_ip_on_vnic", False)
            ]
            if not public_subnets:
                raise ConfigError(
                    f"[{self.cfg.name}] Không tìm thấy Public Subnet nào trong compartment {compartment_id}. "
                    "Hãy vào OCI Console -> Networking -> Virtual Cloud Networks -> 'Start VCN Wizard' "
                    "(Create VCN with Internet Connectivity) tạo 1 mạng VCN trước, rồi chạy lại tool."
                )
            chosen = public_subnets[0]
        else:
            if not active:
                raise ConfigError(f"[{self.cfg.name}] Không tìm thấy Subnet nào trong compartment {compartment_id}.")
            chosen = active[0]

        name = getattr(chosen, "display_name", None) or chosen.id[-12:]
        cidr = getattr(chosen, "cidr_block", "")
        return chosen.id, f"{name} ({cidr})".strip()

    def discover_image(
        self, compartment_id: str, shape: str, os_name: str, os_version: Optional[str] = None
    ) -> Tuple[str, str]:
        """Auto-discover the newest compatible OS image for the requested shape (ARM or AMD)."""
        kwargs: Dict[str, Any] = {
            "compartment_id": compartment_id,
            "operating_system": os_name,
            "shape": shape,
            "sort_by": "TIMECREATED",
            "sort_order": "DESC",
        }
        if os_version:
            kwargs["operating_system_version"] = os_version

        images = self.compute.list_images(**kwargs).data
        # Filter out GPU / specialized images when hunting general compute
        standard_images = [
            img for img in images
            if "GPU" not in (getattr(img, "display_name", "") or "").upper()
        ] or images

        if not standard_images:
            raise ConfigError(
                f"[{self.cfg.name}] Không tìm thấy OS Image nào cho hệ điều hành '{os_name}' "
                f"(version={os_version or 'any'}) tương thích với shape '{shape}'. "
                "Thử đặt OPERATING_SYSTEM='Canonical Ubuntu' hoặc 'Oracle Linux'."
            )
        top = standard_images[0]
        return top.id, getattr(top, "display_name", None) or top.id[-12:]

    def validate_quota_guard(
        self, snapshot: TenancySnapshot, shape_spec: ShapeSpec, boot_volume_gb: Optional[int], boot_volume_id: Optional[str]
    ) -> None:
        """Enforce Zero-Bill & Free-Tier Quota Guardrails before launching."""
        if self.cfg.require_home_region and not snapshot.is_home_region:
            raise ConfigError(
                f"[{self.cfg.name}] CẢNH BÁO TRỪ TIỀN / SAI REGION: Profile đang trỏ tới '{snapshot.region}', "
                f"nhưng Home Region của tài khoản là '{snapshot.home_region}'. "
                "Tài nguyên Always Free CHỈ miễn phí tại Home Region! "
                "(Đặt REQUIRE_HOME_REGION=false nếu bạn cố ý tạo máy trả phí ở region phụ)."
            )

        # Duplicate display_name guard (prevents accidental double launch across restarts)
        if self.cfg.display_name in snapshot.existing_display_names:
            existing_id = snapshot.existing_instance_ids.get(self.cfg.display_name, "unknown")
            raise ConfigError(
                f"[{self.cfg.name}] Đã tồn tại instance trùng tên '{self.cfg.display_name}' ({existing_id}) đang hoạt động! "
                "Dừng lại để bảo vệ tài khoản không tạo trùng máy thứ 2. Hãy đổi DISPLAY_NAME nếu muốn săn thêm máy mới."
            )

        if self.cfg.account_tier == AccountTier.UNLIMITED:
            return

        limits = QuotaLimits.for_tier(self.cfg.account_tier)

        # Storage guard (only when creating a new boot volume from an image)
        if not boot_volume_id:
            needed_gb = boot_volume_gb or 47
            remaining_gb = limits.max_total_storage_gb - snapshot.used_storage_gb
            if remaining_gb < needed_gb:
                raise ConfigError(
                    f"[{self.cfg.name}] QUOTA GUARD (Ổ cứng): Tài khoản đã dùng {snapshot.used_storage_gb}/{limits.max_total_storage_gb} GB "
                    f"(còn trống {remaining_gb} GB), không đủ {needed_gb} GB cho máy mới. "
                    "Hãy xóa các Boot Volume mồ côi trên OCI Console trước khi săn để tránh phát sinh phí lưu trữ!"
                )

        # Compute shape quota guard
        if shape_spec.is_a1:
            req_ocpu = shape_spec.ocpus or 1.0
            req_mem = shape_spec.memory_gb or 6.0
            if snapshot.active_a1_ocpus + req_ocpu > limits.max_a1_ocpus or snapshot.active_a1_memory_gb + req_mem > limits.max_a1_memory_gb:
                raise ConfigError(
                    f"[{self.cfg.name}] QUOTA GUARD (Ampere A1 - gói '{self.cfg.account_tier.value}'): "
                    f"Đang dùng {snapshot.active_a1_ocpus:g} OCPU / {snapshot.active_a1_memory_gb:g} GB, "
                    f"yêu cầu thêm {req_ocpu:g} OCPU / {req_mem:g} GB sẽ vượt trần miễn phí "
                    f"({limits.max_a1_ocpus:g} OCPU / {limits.max_a1_memory_gb:g} GB). "
                    "Nếu tài khoản của bạn là bản cũ / PAYG có hạn mức 4 OCPU / 24 GB, hãy đặt ACCOUNT_TIER=payg_free_guard hoặc free_legacy."
                )
        elif shape_spec.is_e2_micro:
            if snapshot.active_e2_micro_count + 1 > limits.max_e2_micro_instances:
                raise ConfigError(
                    f"[{self.cfg.name}] QUOTA GUARD (AMD Micro): Đã có {snapshot.active_e2_micro_count}/{limits.max_e2_micro_instances} "
                    "máy VM.Standard.E2.1.Micro đang chạy. Không thể tạo thêm trong gói Free."
                )

    def prepare_launch_plan(self) -> ResolvedLaunchPlan:
        """Run full pre-flight check, auto-discovery, and quota validation."""
        self.cfg.validate()
        compartment_id = self.cfg.compartment_id or self.tenancy_id

        ads = self.cfg.availability_domains or self.list_availability_domains()
        if not ads:
            raise ConfigError(f"[{self.cfg.name}] Không lấy được danh sách Availability Domains từ OCI.")

        snapshot = self.audit_tenancy_resources(compartment_id=compartment_id, availability_domains=ads)

        # Resolve subnet
        if self.cfg.subnet_id:
            subnet_id = self.cfg.subnet_id
            subnet_name = subnet_id[-14:]
        else:
            subnet_id, subnet_name = self.discover_subnet(compartment_id, want_public=self.cfg.assign_public_ip)

        # Resolve image vs existing boot volume
        image_id: Optional[str] = None
        image_name: Optional[str] = None
        boot_volume_id: Optional[str] = self.cfg.boot_volume_id

        if not boot_volume_id:
            if self.cfg.image_id:
                image_id = self.cfg.image_id
                image_name = image_id[-14:]
            else:
                image_id, image_name = self.discover_image(
                    compartment_id=compartment_id,
                    shape=self.cfg.shape,
                    os_name=self.cfg.operating_system,
                    os_version=self.cfg.operating_system_version,
                )

        # Validate every configured shape (primary + fallbacks) against Quota Guard
        for spec in self.cfg.all_shape_specs():
            self.validate_quota_guard(
                snapshot=snapshot,
                shape_spec=spec,
                boot_volume_gb=self.cfg.boot_volume_gb,
                boot_volume_id=boot_volume_id,
            )

        ssh_keys = self.cfg.resolve_ssh_authorized_keys()
        user_data_b64: Optional[str] = None
        if self.cfg.cloud_init_file:
            ci_path = expand_path(self.cfg.cloud_init_file)
            if not ci_path.is_file():
                raise ConfigError(f"[{self.cfg.name}] Không tìm thấy file cloud-init: {ci_path}")
            user_data_b64 = base64.b64encode(ci_path.read_bytes()).decode("ascii")

        return ResolvedLaunchPlan(
            compartment_id=compartment_id,
            availability_domains=ads,
            subnet_id=subnet_id,
            subnet_name=subnet_name,
            image_id=image_id,
            image_name=image_name,
            boot_volume_id=boot_volume_id,
            boot_volume_gb=self.cfg.boot_volume_gb,
            assign_public_ip=self.cfg.assign_public_ip,
            ssh_authorized_keys=ssh_keys,
            user_data_b64=user_data_b64,
            snapshot=snapshot,
        )

    def launch_once(
        self,
        plan: ResolvedLaunchPlan,
        availability_domain: str,
        shape_spec: ShapeSpec,
        opc_retry_token: str,
    ) -> Any:
        """Execute a single idempotent LaunchInstance API call with `opc-retry-token`.

        Notice `fault_domain` is intentionally omitted so OCI's hypervisor scheduler
        can pick ANY available physical rack inside the Availability Domain.
        """
        if plan.boot_volume_id:
            source_details = oci.core.models.InstanceSourceViaBootVolumeDetails(
                source_type="bootVolume",
                boot_volume_id=plan.boot_volume_id,
            )
        else:
            img_kwargs: Dict[str, Any] = {
                "source_type": "image",
                "image_id": plan.image_id,
            }
            if plan.boot_volume_gb is not None:
                img_kwargs["boot_volume_size_in_gbs"] = int(plan.boot_volume_gb)
            source_details = oci.core.models.InstanceSourceViaImageDetails(**img_kwargs)

        metadata: Dict[str, str] = {}
        if plan.ssh_authorized_keys:
            metadata["ssh_authorized_keys"] = plan.ssh_authorized_keys
        if plan.user_data_b64:
            metadata["user_data"] = plan.user_data_b64

        launch_kwargs: Dict[str, Any] = {
            "availability_domain": availability_domain,
            "compartment_id": plan.compartment_id,
            "display_name": self.cfg.display_name,
            "shape": shape_spec.shape,
            "source_details": source_details,
            "create_vnic_details": oci.core.models.CreateVnicDetails(
                subnet_id=plan.subnet_id,
                assign_public_ip=plan.assign_public_ip,
            ),
            "metadata": metadata,
            "is_pv_encryption_in_transit_enabled": True,
        }

        if shape_spec.is_flex and shape_spec.ocpus is not None and shape_spec.memory_gb is not None:
            launch_kwargs["shape_config"] = oci.core.models.LaunchInstanceShapeConfigDetails(
                ocpus=float(shape_spec.ocpus),
                memory_in_gbs=float(shape_spec.memory_gb),
            )

        details = oci.core.models.LaunchInstanceDetails(**launch_kwargs)
        response = self.compute.launch_instance(
            launch_instance_details=details,
            opc_retry_token=opc_retry_token,
        )
        return response.data

    def wait_for_instance_ips(
        self, compartment_id: str, instance_id: str, max_wait_seconds: int = 90
    ) -> Tuple[Optional[str], Optional[str], str]:
        """Smart polling to resolve Public & Private IP once VNIC attaches (replaces blind `sleep 60`)."""
        deadline = time.monotonic() + max_wait_seconds
        lifecycle_state = "PROVISIONING"
        public_ip: Optional[str] = None
        private_ip: Optional[str] = None

        while time.monotonic() < deadline:
            try:
                inst = self.compute.get_instance(instance_id).data
                lifecycle_state = getattr(inst, "lifecycle_state", lifecycle_state) or lifecycle_state

                attachments = self.compute.list_vnic_attachments(
                    compartment_id=compartment_id,
                    instance_id=instance_id,
                ).data
                for att in attachments:
                    if getattr(att, "lifecycle_state", "") == "ATTACHED" and getattr(att, "vnic_id", None):
                        vnic = self.network.get_vnic(att.vnic_id).data
                        private_ip = getattr(vnic, "private_ip", None) or private_ip
                        public_ip = getattr(vnic, "public_ip", None) or public_ip
                        if public_ip or not self.cfg.assign_public_ip:
                            return public_ip, private_ip, lifecycle_state
            except Exception as exc:
                logger.debug("[%s] Đang chờ gắn VNIC/IP cho %s: %s", self.cfg.name, instance_id[-10:], exc)

            time.sleep(5)

        return public_ip, private_ip, lifecycle_state
