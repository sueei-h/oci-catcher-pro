"""High-performance OCI SDK wrapper with Auto-Discovery, Quota Guard, and Live Reconciliation."""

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
    BootVolumeInfo,
    ImageInfo,
    InstanceSummary,
    QuotaLimits,
    ShapeSpec,
    SubnetInfo,
    TenancySnapshot,
)

logger = logging.getLogger("oci_catcher.oci")


@dataclass
class ResolvedLaunchPlan:
    """Validated OCI resource identifiers and pre-built launch components."""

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
    """Encapsulates OCI Compute, Identity, VirtualNetwork, and Blockstorage calls.

    Uses `NoneRetryStrategy()` so hidden SDK retries never stall AD sweeps or mask HTTP 429s.
    """

    def __init__(self, profile_cfg: TargetProfileConfig) -> None:
        self.cfg = profile_cfg
        self.oci_config = self._build_sdk_config(profile_cfg)
        self.tenancy_id: str = self.oci_config["tenancy"]
        self.user_id: Optional[str] = self.oci_config.get("user")
        self.region: str = self.oci_config["region"]
        self._init_clients()

    def _init_clients(self) -> None:
        no_retry = oci.retry.NoneRetryStrategy()
        timeout = (15.0, 45.0)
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

    def reset_clients(self) -> None:
        """Refresh underlying HTTP connection pools after repeated socket resets."""
        try:
            self._init_clients()
        except Exception as exc:
            logger.debug("[%s] Khong the reset OCI client pool: %s", self.cfg.name, exc)

    @staticmethod
    def _build_sdk_config(cfg: TargetProfileConfig) -> Dict[str, Any]:
        if (
            cfg.tenancy_ocid
            and cfg.user_ocid
            and cfg.fingerprint
            and (cfg.key_file or cfg.key_content)
            and cfg.region
        ):
            sdk_cfg: Dict[str, Any] = {
                "tenancy": cfg.tenancy_ocid,
                "user": cfg.user_ocid,
                "fingerprint": cfg.fingerprint,
                "region": cfg.region,
            }
            if cfg.key_content:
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
                f"[{cfg.name}] Khong tim thay file cau hinh OCI tai '{config_path}'. "
                "Chay `python main.py setup` (hoac ./setup.sh / setup.bat) de nhap thong tin tu dong."
            )
        sdk_cfg = oci.config.from_file(file_location=str(config_path), profile_name=cfg.oci_profile)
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
        try:
            subs = self.identity.list_region_subscriptions(self.tenancy_id).data
            for sub in subs:
                if getattr(sub, "is_home_region", False):
                    return sub.region_name
        except Exception as exc:
            logger.debug("[%s] Bo qua list_region_subscriptions: %s", self.cfg.name, exc)
        return None

    def get_tenancy_name(self) -> str:
        try:
            return self.identity.get_tenancy(self.tenancy_id).data.name or self.tenancy_id[-12:]
        except Exception:
            return self.tenancy_id[-12:]

    def get_account_email(self) -> Optional[str]:
        try:
            if self.user_id:
                u = self.identity.get_user(self.user_id).data
                email = getattr(u, "email", None)
                if email:
                    return str(email)
            users = self.identity.list_users(compartment_id=self.tenancy_id).data
            if users:
                return getattr(users[0], "email", None)
        except Exception:
            pass
        return None

    def list_availability_domains(self) -> List[str]:
        ads = self.identity.list_availability_domains(self.tenancy_id).data
        return [ad.name for ad in ads if getattr(ad, "name", None)]

    def _resolve_instance_ips_quick(self, compartment_id: str, instance_id: str) -> Tuple[Optional[str], Optional[str]]:
        public_ip: Optional[str] = None
        private_ip: Optional[str] = None
        try:
            attachments = self.compute.list_vnic_attachments(
                compartment_id=compartment_id,
                instance_id=instance_id,
            ).data
            for att in attachments:
                if getattr(att, "lifecycle_state", "") == "ATTACHED" and getattr(att, "vnic_id", None):
                    vnic = self.network.get_vnic(att.vnic_id).data
                    private_ip = getattr(vnic, "private_ip", None) or private_ip
                    public_ip = getattr(vnic, "public_ip", None) or public_ip
                    if public_ip or private_ip:
                        break
        except Exception:
            pass
        return public_ip, private_ip

    def audit_tenancy_resources(
        self,
        compartment_id: str,
        availability_domains: Optional[List[str]] = None,
        include_ips: bool = False,
    ) -> TenancySnapshot:
        """Audit active instances, OCPUs, RAM, and total Boot + Block storage across tenancy & compartment."""
        tenancy_name = self.get_tenancy_name()
        account_email = self.get_account_email()
        home_region = self.get_home_region()
        ads = availability_domains or self.list_availability_domains()

        snap = TenancySnapshot(
            tenancy_name=tenancy_name,
            account_email=account_email,
            region=self.region,
            home_region=home_region,
            availability_domains=ads,
        )

        # Audit both target compartment and root tenancy (deduplicated by OCID) for accurate free-tier usage
        compartments_to_scan = [compartment_id]
        if self.tenancy_id and self.tenancy_id not in compartments_to_scan:
            compartments_to_scan.append(self.tenancy_id)

        seen_instances = set()
        for comp in compartments_to_scan:
            try:
                instances = oci.pagination.list_call_get_all_results(
                    self.compute.list_instances, compartment_id=comp
                ).data
            except Exception as exc:
                if comp == compartment_id:
                    raise
                logger.debug("[%s] Bo qua quet instance root tenancy: %s", self.cfg.name, exc)
                continue

            for inst in instances:
                inst_id = getattr(inst, "id", "")
                if not inst_id or inst_id in seen_instances:
                    continue
                seen_instances.add(inst_id)

                state = (getattr(inst, "lifecycle_state", "") or "").upper()
                if state in ("TERMINATING", "TERMINATED"):
                    continue

                dname = getattr(inst, "display_name", "") or ""
                if dname and comp == compartment_id:
                    snap.existing_display_names.append(dname)
                    snap.existing_instance_ids[dname] = inst_id

                shape = getattr(inst, "shape", "") or ""
                sc = getattr(inst, "shape_config", None)
                ocpus = float(getattr(sc, "ocpus", 0.0) or (1.0 if shape == "VM.Standard.E2.1.Micro" else 0.0))
                mem_gb = float(getattr(sc, "memory_in_gbs", 0.0) or (1.0 if shape == "VM.Standard.E2.1.Micro" else 0.0))

                if shape == "VM.Standard.A1.Flex":
                    snap.active_a1_ocpus += ocpus
                    snap.active_a1_memory_gb += mem_gb
                elif shape == "VM.Standard.E2.1.Micro":
                    snap.active_e2_micro_count += 1

                pub_ip, priv_ip = (None, None)
                if include_ips and state == "RUNNING":
                    pub_ip, priv_ip = self._resolve_instance_ips_quick(comp, inst_id)

                snap.instances.append(
                    InstanceSummary(
                        id=inst_id,
                        display_name=dname or inst_id[-10:],
                        shape=shape,
                        ocpus=ocpus,
                        memory_gb=mem_gb,
                        lifecycle_state=state,
                        availability_domain=getattr(inst, "availability_domain", "") or "",
                        public_ip=pub_ip,
                        private_ip=priv_ip,
                    )
                )

        # Active Block Volumes + Boot Volumes
        total_storage = 0
        seen_vols = set()
        for comp in compartments_to_scan:
            try:
                block_vols = oci.pagination.list_call_get_all_results(
                    self.storage.list_volumes, compartment_id=comp
                ).data
                for vol in block_vols:
                    vid = getattr(vol, "id", "")
                    if vid and vid not in seen_vols:
                        seen_vols.add(vid)
                        if (getattr(vol, "lifecycle_state", "") or "").upper() not in ("TERMINATING", "TERMINATED"):
                            total_storage += int(getattr(vol, "size_in_gbs", 0) or 0)

                for ad in ads:
                    boot_vols = oci.pagination.list_call_get_all_results(
                        self.storage.list_boot_volumes,
                        availability_domain=ad,
                        compartment_id=comp,
                    ).data
                    for bvol in boot_vols:
                        bvid = getattr(bvol, "id", "")
                        if bvid and bvid not in seen_vols:
                            seen_vols.add(bvid)
                            if (getattr(bvol, "lifecycle_state", "") or "").upper() not in ("TERMINATING", "TERMINATED"):
                                total_storage += int(getattr(bvol, "size_in_gbs", 0) or 0)
            except Exception as exc:
                logger.debug("[%s] Khong doc day du volume o %s: %s", self.cfg.name, comp[-10:], exc)

        snap.used_storage_gb = total_storage
        return snap

    def find_instance_by_name(self, compartment_id: str, display_name: str) -> Optional[Any]:
        """Check if an active instance with `display_name` exists (reconciles dropped responses)."""
        try:
            instances = self.compute.list_instances(
                compartment_id=compartment_id,
                display_name=display_name,
            ).data
            for inst in instances:
                state = (getattr(inst, "lifecycle_state", "") or "").upper()
                if state not in ("TERMINATING", "TERMINATED"):
                    return inst
        except Exception as exc:
            logger.debug("[%s] Bo qua find_instance_by_name: %s", self.cfg.name, exc)
        return None

    def list_subnets_info(self, compartment_id: str) -> List[SubnetInfo]:
        subnets = oci.pagination.list_call_get_all_results(
            self.network.list_subnets, compartment_id=compartment_id
        ).data
        out: List[SubnetInfo] = []
        for s in subnets:
            if (getattr(s, "lifecycle_state", "AVAILABLE") or "").upper() != "AVAILABLE":
                continue
            out.append(
                SubnetInfo(
                    id=s.id,
                    display_name=getattr(s, "display_name", None) or s.id[-12:],
                    cidr_block=getattr(s, "cidr_block", "") or "",
                    is_public=not bool(getattr(s, "prohibit_public_ip_on_vnic", False)),
                )
            )
        return out

    def discover_subnet(self, compartment_id: str, want_public: bool = True) -> Tuple[str, str]:
        subnets = self.list_subnets_info(compartment_id)
        if want_public:
            candidates = [s for s in subnets if s.is_public]
            if not candidates:
                raise ConfigError(
                    f"[{self.cfg.name}] Khong tim thay Public Subnet nao trong compartment {compartment_id}. "
                    "Vao OCI Console -> Networking -> Virtual Cloud Networks -> Start VCN Wizard "
                    "(Create VCN with Internet Connectivity) de tao VCN truoc."
                )
            chosen = candidates[0]
        else:
            if not subnets:
                raise ConfigError(f"[{self.cfg.name}] Khong tim thay Subnet nao trong compartment {compartment_id}.")
            chosen = subnets[0]
        return chosen.id, chosen.label()

    def list_images_info(
        self,
        compartment_id: str,
        shape: str,
        os_name: Optional[str] = None,
        os_version: Optional[str] = None,
        limit: int = 12,
    ) -> List[ImageInfo]:
        kwargs: Dict[str, Any] = {
            "compartment_id": compartment_id,
            "shape": shape,
            "sort_by": "TIMECREATED",
            "sort_order": "DESC",
            "limit": limit,
        }
        if os_name:
            kwargs["operating_system"] = os_name
        if os_version:
            kwargs["operating_system_version"] = os_version

        images = self.compute.list_images(**kwargs).data
        standard = [
            img for img in images
            if "GPU" not in (getattr(img, "display_name", "") or "").upper()
        ] or images
        return [
            ImageInfo(
                id=img.id,
                display_name=getattr(img, "display_name", None) or img.id[-12:],
                operating_system=getattr(img, "operating_system", "") or "",
                operating_system_version=getattr(img, "operating_system_version", "") or "",
            )
            for img in standard
        ]

    def discover_image(
        self,
        compartment_id: str,
        shape: str,
        os_name: str,
        os_version: Optional[str] = None,
    ) -> Tuple[str, str]:
        images = self.list_images_info(
            compartment_id=compartment_id,
            shape=shape,
            os_name=os_name,
            os_version=os_version,
        )
        if not images:
            raise ConfigError(
                f"[{self.cfg.name}] Khong tim thay OS Image cho '{os_name}' "
                f"(version={os_version or 'any'}) tuong thich shape '{shape}'."
            )
        return images[0].id, images[0].display_name

    def list_unattached_boot_volumes(
        self, compartment_id: str, availability_domains: Optional[List[str]] = None
    ) -> List[BootVolumeInfo]:
        ads = availability_domains or self.list_availability_domains()
        attached_ids = set()
        for ad in ads:
            try:
                atts = oci.pagination.list_call_get_all_results(
                    self.compute.list_boot_volume_attachments,
                    availability_domain=ad,
                    compartment_id=compartment_id,
                ).data
                for a in atts:
                    if (getattr(a, "lifecycle_state", "") or "").upper() not in ("DETACHED", "DETACHING"):
                        attached_ids.add(getattr(a, "boot_volume_id", ""))
            except Exception:
                pass

        result: List[BootVolumeInfo] = []
        for ad in ads:
            try:
                bvols = oci.pagination.list_call_get_all_results(
                    self.storage.list_boot_volumes,
                    availability_domain=ad,
                    compartment_id=compartment_id,
                ).data
                for bv in bvols:
                    state = (getattr(bv, "lifecycle_state", "") or "").upper()
                    if state == "AVAILABLE" and bv.id not in attached_ids:
                        result.append(
                            BootVolumeInfo(
                                id=bv.id,
                                display_name=getattr(bv, "display_name", None) or bv.id[-12:],
                                availability_domain=ad,
                                size_gb=int(getattr(bv, "size_in_gbs", 50) or 50),
                            )
                        )
            except Exception:
                pass
        return result

    def validate_quota_guard(
        self,
        snapshot: TenancySnapshot,
        shape_spec: ShapeSpec,
        boot_volume_gb: Optional[int],
        boot_volume_id: Optional[str],
    ) -> None:
        """Enforce Zero-Bill and Free-Tier Quota Guardrails."""
        if self.cfg.require_home_region and not snapshot.is_home_region:
            raise ConfigError(
                f"[{self.cfg.name}] SAI HOME REGION: Profile dang tro toi '{snapshot.region}', "
                f"nhung Home Region cua tai khoan la '{snapshot.home_region}'. "
                "Always Free chi mien phi tai Home Region."
            )

        if self.cfg.display_name in snapshot.existing_display_names:
            existing_id = snapshot.existing_instance_ids.get(self.cfg.display_name, "unknown")
            raise ConfigError(
                f"[{self.cfg.name}] Da ton tai instance trung ten '{self.cfg.display_name}' ({existing_id}). "
                "Hay doi DISPLAY_NAME (/name <ten_moi>) neu muon san them may khac."
            )

        if self.cfg.account_tier == AccountTier.UNLIMITED:
            return

        limits = QuotaLimits.for_tier(self.cfg.account_tier)

        if not boot_volume_id:
            needed_gb = boot_volume_gb or 47
            remaining_gb = limits.max_total_storage_gb - snapshot.used_storage_gb
            if remaining_gb < needed_gb:
                raise ConfigError(
                    f"[{self.cfg.name}] QUOTA GUARD (Storage): Da dung {snapshot.used_storage_gb}/{limits.max_total_storage_gb} GB "
                    f"(con trong {remaining_gb} GB), khong du {needed_gb} GB cho may moi."
                )

        if shape_spec.is_a1:
            req_ocpu = shape_spec.ocpus or 1.0
            req_mem = shape_spec.memory_gb or 6.0
            if (
                snapshot.active_a1_ocpus + req_ocpu > limits.max_a1_ocpus
                or snapshot.active_a1_memory_gb + req_mem > limits.max_a1_memory_gb
            ):
                raise ConfigError(
                    f"[{self.cfg.name}] QUOTA GUARD (Ampere A1 - tier '{self.cfg.account_tier.value}'): "
                    f"Dang dung {snapshot.active_a1_ocpus:g} OCPU / {snapshot.active_a1_memory_gb:g} GB, "
                    f"yeu cau them {req_ocpu:g} OCPU / {req_mem:g} GB vuot tran "
                    f"{limits.max_a1_ocpus:g} OCPU / {limits.max_a1_memory_gb:g} GB."
                )
        elif shape_spec.is_e2_micro:
            if snapshot.active_e2_micro_count + 1 > limits.max_e2_micro_instances:
                raise ConfigError(
                    f"[{self.cfg.name}] QUOTA GUARD (AMD Micro): Da co "
                    f"{snapshot.active_e2_micro_count}/{limits.max_e2_micro_instances} may E2.1.Micro."
                )

    def prepare_launch_plan(self) -> ResolvedLaunchPlan:
        """Execute pre-flight check, resource auto-discovery, and quota guard validation."""
        self.cfg.validate()
        compartment_id = self.cfg.compartment_id or self.tenancy_id

        ads = self.cfg.availability_domains or self.list_availability_domains()
        if not ads:
            raise ConfigError(f"[{self.cfg.name}] Khong lay duoc danh sach Availability Domains tu OCI.")

        snapshot = self.audit_tenancy_resources(compartment_id=compartment_id, availability_domains=ads)

        if self.cfg.subnet_id:
            subnet_id = self.cfg.subnet_id
            subnet_name = subnet_id[-14:]
        else:
            subnet_id, subnet_name = self.discover_subnet(
                compartment_id, want_public=self.cfg.assign_public_ip
            )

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
                raise ConfigError(f"[{self.cfg.name}] Khong tim thay file cloud-init: {ci_path}")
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
        fault_domain: Optional[str] = None,
    ) -> Any:
        """Execute a single idempotent LaunchInstance call."""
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
        if fault_domain:
            launch_kwargs["fault_domain"] = fault_domain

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
        self, compartment_id: str, instance_id: str, max_wait_seconds: int = 75
    ) -> Tuple[Optional[str], Optional[str], str]:
        """Fast 3-second polling to retrieve Public and Private IP once VNIC attaches."""
        deadline = time.monotonic() + max_wait_seconds
        lifecycle_state = "PROVISIONING"
        public_ip: Optional[str] = None
        private_ip: Optional[str] = None

        while time.monotonic() < deadline:
            try:
                inst = self.compute.get_instance(instance_id).data
                lifecycle_state = getattr(inst, "lifecycle_state", lifecycle_state) or lifecycle_state
                pub, priv = self._resolve_instance_ips_quick(compartment_id, instance_id)
                public_ip = pub or public_ip
                private_ip = priv or private_ip
                if public_ip or not self.cfg.assign_public_ip:
                    return public_ip, private_ip, lifecycle_state
            except Exception as exc:
                logger.debug("[%s] Dang cho VNIC IP cho %s: %s", self.cfg.name, instance_id[-10:], exc)
            time.sleep(3)

        return public_ip, private_ip, lifecycle_state
