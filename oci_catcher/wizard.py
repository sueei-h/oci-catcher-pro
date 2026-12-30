"""Clean, zero-icon step-by-step Interactive Setup Wizard for OCI Catcher Pro v2.

Features:
- Step-by-step guided prompts in clear Vietnamese (no manual `nano` editing needed).
- Auto-verifies Telegram Bot Token via `getMe`, auto-detects user Chat ID when user sends
  `/start` to the bot, and sends a confirmation message.
- Supports existing `~/.oci/config`, pasting OCI Console preview + `.pem` key, or entering
  each OCI credential field one by one.
- Connects live to OCI during setup to verify Home Region, display current Free Tier Quota,
  and let the user select discovered Public Subnets, OS Images, or unattached Boot Volumes.
- Supports adding new accounts to existing configuration, updating Telegram only, or fresh setup.
"""

from __future__ import annotations

import configparser
import os
from pathlib import Path
import stat
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import requests
import yaml

from oci_catcher import timeutil
from oci_catcher.config import TargetProfileConfig, expand_path, load_config, parse_tier
from oci_catcher.models import QuotaLimits, SpeedMode
from oci_catcher.oci_service import OciServiceWrapper


def _c(code: str, text: str) -> str:
    if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
        return text
    return f"\033[{code}m{text}\033[0m"


def _bold(t: str) -> str:
    return _c("1", t)


def _green(t: str) -> str:
    return _c("1;32", t)


def _cyan(t: str) -> str:
    return _c("1;36", t)


def _yellow(t: str) -> str:
    return _c("1;33", t)


def _red(t: str) -> str:
    return _c("1;31", t)


def _dim(t: str) -> str:
    return _c("2", t)


def _ask(prompt: str, default: Optional[str] = None, required: bool = False) -> str:
    suffix = f" [{_cyan(default)}]" if default not in (None, "") else ""
    while True:
        val = input(f"  > {prompt}{suffix}: ").strip()
        if not val and default is not None:
            return default
        if val:
            return val
        if not required:
            return ""
        print(_red("    Truong nay la bat buoc, vui long nhap gia tri."))


def _ask_yes_no(prompt: str, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        val = input(f"  > {prompt} [{_cyan(hint)}]: ").strip().lower()
        if not val:
            return default
        if val in ("y", "yes", "c", "co", "1"):
            return True
        if val in ("n", "no", "k", "khong", "0"):
            return False
        print(_yellow("    Nhap y (co) hoac n (khong)."))


def _ask_choice(prompt: str, options: List[Tuple[str, str]], default_idx: int = 1) -> str:
    print(f"\n  {_bold(prompt)}")
    for idx, (_val, label) in enumerate(options, start=1):
        marker = _green(" (mac dinh)") if idx == default_idx else ""
        print(f"    {_cyan(str(idx))}. {label}{marker}")
    while True:
        raw = input(f"  > Chon [1-{len(options)}] [{_cyan(str(default_idx))}]: ").strip()
        if not raw:
            return options[default_idx - 1][0]
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1][0]
        print(_red(f"    Vui long nhap so tu 1 den {len(options)}."))


def _read_multiline_paste(header_hint: str, end_keyword: str = "END") -> str:
    print(_yellow(f"\n  {header_hint}"))
    print(
        _dim(
            f"  (Dan xong nhan Enter xuong dong moi, go '{end_keyword}' va nhan Enter "
            "- hoac tu dong ket thuc khi gap dong -----END ...-----)"
        )
    )
    lines: List[str] = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        stripped = line.strip()
        if stripped.upper() == end_keyword.upper():
            break
        lines.append(line)
        if "-----END " in stripped and stripped.endswith("-----"):
            break
    return "\n".join(lines).strip()


def _parse_oci_preview_block(block: str) -> Dict[str, str]:
    parsed: Dict[str, str] = {}
    for line in block.splitlines():
        line = line.strip()
        if not line or line.startswith("[") or line.startswith("#"):
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            val = v.split("#", 1)[0].strip()
            parsed[k.strip().lower()] = val
    return parsed


def _secure_write_file(path: Path, content: str, chmod_600: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content.rstrip() + "\n", encoding="utf-8")
    if chmod_600 and os.name != "nt":
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass


def _list_oci_config_profiles(cfg_path: Path) -> List[str]:
    if not cfg_path.is_file():
        return []
    cp = configparser.ConfigParser(default_section="__NONE__")
    try:
        cp.read(cfg_path, encoding="utf-8")
        return list(cp.sections())
    except Exception:
        return ["DEFAULT"]


def _ask_timezone_interactive(default_tz: str = timeutil.DEFAULT_TIMEZONE) -> str:
    choice = _ask_choice(
        "Chon mui gio hien thi dong ho tren Telegram va Log:",
        [
            ("Asia/Ho_Chi_Minh", "Viet Nam - Asia/Ho_Chi_Minh (UTC+7)"),
            ("Asia/Singapore", "Singapore - Asia/Singapore (UTC+8)"),
            ("Asia/Tokyo", "Tokyo / Seoul (UTC+9)"),
            ("UTC", "Gio quoc te UTC (UTC+0)"),
            ("custom", "Nhap mui gio hoac offset khac (vd: +7, -5, Europe/London)"),
        ],
        default_idx=1,
    )
    if choice == "custom":
        while True:
            raw = _ask("Nhap mui gio (vd: Asia/Ho_Chi_Minh, +7, UTC+8)", default=default_tz, required=True)
            try:
                norm, _ = timeutil.parse_timezone(raw)
                return norm
            except ValueError as exc:
                print(_red(f"    {exc}"))
    return choice


def _setup_telegram_interactive(
    default_token: str = "", default_chat_id: str = ""
) -> Tuple[str, str]:
    print(f"\n{_bold('[BUOC 1] CAU HINH TELEGRAM BOT')}")
    print(_dim("  Tao bot tai @BotFather de lay Token. Chat ID co the nhap tay hoac tu dong nhan dien."))

    if not _ask_yes_no("Bat quan ly va thong bao qua Telegram Bot?", default=True):
        return "", ""

    while True:
        token = _ask("Nhap TELEGRAM_BOT_TOKEN", default=default_token or None, required=True)
        bot_username = ""
        try:
            resp = requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=10).json()
            if resp.get("ok"):
                bot_username = resp.get("result", {}).get("username", "")
                print(_green(f"    Ket noi Bot hop le: @{bot_username}"))
                break
            print(_red(f"    Token khong hop le: {resp.get('description', 'Unknown error')}"))
            if not _ask_yes_no("Nhap lai Bot Token?", default=True):
                break
        except Exception as exc:
            print(_yellow(f"    Khong the kiem tra online ngay ({exc}), tam giu Token nay."))
            break

    chat_id = _ask(
        "Nhap TELEGRAM_CHAT_ID (hoac nhan Enter de tu dong lay khi ban nhan /start cho Bot)",
        default=default_chat_id or "",
        required=False,
    )

    if not chat_id and bot_username:
        print(
            _cyan(
                f"    Hay mo Telegram va gui tin nhan '/start' toi @{bot_username} ngay bay gio (cho toi da 45s)..."
            )
        )
        offset = 0
        try:
            init = requests.get(
                f"https://api.telegram.org/bot{token}/getUpdates",
                params={"offset": -1, "timeout": 1},
                timeout=8,
            ).json()
            if init.get("ok") and init.get("result"):
                offset = int(init["result"][-1]["update_id"]) + 1
        except Exception:
            pass

        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            try:
                poll = requests.get(
                    f"https://api.telegram.org/bot{token}/getUpdates",
                    params={"offset": offset, "timeout": 8},
                    timeout=14,
                ).json()
                for upd in poll.get("result") or []:
                    offset = int(upd["update_id"]) + 1
                    msg = upd.get("message") or {}
                    c_obj = msg.get("chat") or {}
                    cid = str(c_obj.get("id", "")).strip()
                    uname = c_obj.get("username") or c_obj.get("first_name") or cid
                    if cid:
                        print(_green(f"    Da nhan dien Chat ID: {cid} ({uname})"))
                        if _ask_yes_no(f"Xac nhan dung tai khoan Telegram '{uname}' ({cid})?", default=True):
                            chat_id = cid
                            break
                if chat_id:
                    break
            except Exception:
                time.sleep(2)

    if not chat_id:
        chat_id = _ask("Nhap TELEGRAM_CHAT_ID thu cong (lay tu @userinfobot)", required=True)

    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": "OCI Catcher: Ket noi Telegram thanh cong."},
            timeout=10,
        )
        print(_green("    Da gui tin nhan kiem tra toi Telegram cua ban."))
    except Exception:
        pass

    return token, chat_id


def _ensure_ssh_public_key(profile_slug: str = "default") -> Tuple[str, str]:
    existing_candidates = [
        p
        for p in (
            expand_path("~/.ssh/id_ed25519.pub"),
            expand_path("~/.ssh/id_rsa.pub"),
            expand_path(f"~/.ssh/oci_{profile_slug}.pub"),
        )
        if p.is_file()
    ]

    options: List[Tuple[str, str]] = []
    if existing_candidates:
        options.append(("existing", f"Dung SSH Public Key co san ({existing_candidates[0]})"))
    options.append(("generate", f"Tu dong tao cap khoa SSH Ed25519 moi (~/.ssh/oci_{profile_slug})"))
    options.append(("paste", "Dan truc tiep chuoi SSH Public Key (ssh-ed25519 / ssh-rsa ...)"))
    options.append(("path", "Nhap duong dan toi file .pub khac"))

    choice = _ask_choice("Cau hinh SSH Public Key cho VPS moi:", options, default_idx=1)

    if choice == "existing":
        return str(existing_candidates[0]), ""

    if choice == "generate":
        priv_path = expand_path(f"~/.ssh/oci_{profile_slug}")
        pub_path = Path(str(priv_path) + ".pub")
        priv_path.parent.mkdir(parents=True, exist_ok=True)
        if not pub_path.is_file():
            subprocess.run(
                ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(priv_path), "-C", f"oci-{profile_slug}"],
                check=True,
            )
        print(_green(f"    Da tao khoa SSH. Private key dang nhap: {priv_path}"))
        return str(pub_path), ""

    if choice == "paste":
        while True:
            pasted = _ask("Dan chuoi SSH Public Key (ssh-ed25519 hoac ssh-rsa)", required=True)
            if "PRIVATE KEY" in pasted:
                print(_red("    Day la PRIVATE KEY. Chi duoc dan PUBLIC KEY (.pub)."))
                continue
            return "", pasted

    while True:
        custom = _ask("Nhap duong dan file .pub", default="~/.ssh/id_ed25519.pub", required=True)
        p = expand_path(custom)
        if not p.is_file():
            print(_red(f"    Khong tim thay file: {p}"))
            continue
        if "PRIVATE KEY" in p.read_text(encoding="utf-8", errors="ignore"):
            print(_red("    File nay la PRIVATE KEY. Vui long tro toi file .pub."))
            continue
        return custom, ""


def _update_oci_config_region(cfg_file: str, profile_name: str, new_region: str) -> None:
    p = expand_path(cfg_file)
    if not p.is_file():
        return
    lines = p.read_text(encoding="utf-8").splitlines()
    in_sec = False
    target_header = f"[{profile_name}]"
    out = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_sec = stripped == target_header
        if in_sec and stripped.lower().startswith("region") and "=" in stripped:
            out.append(f"region={new_region}")
        else:
            out.append(line)
    _secure_write_file(p, "\n".join(out), chmod_600=True)


def _collect_oci_credentials_interactive(profile_slug: str, oci_profile_name: str) -> Dict[str, str]:
    oci_dir = expand_path("~/.oci")
    default_cfg_path = oci_dir / "config"
    existing_profiles = _list_oci_config_profiles(default_cfg_path)

    auth_options: List[Tuple[str, str]] = []
    if existing_profiles:
        prof_list = ", ".join(existing_profiles[:5])
        auth_options.append(
            ("existing", f"Dung file ~/.oci/config co san (profiles: {prof_list})")
        )
    auth_options.append(
        ("paste_preview", "Dan doan 'Configuration file preview' tu web Oracle + Dan file .pem (Nhanh nhat)")
    )
    auth_options.append(
        ("step_by_step", "Nhap lan luot: Tenancy OCID -> User OCID -> Fingerprint -> Region -> Private Key (.pem)")
    )

    mode = _ask_choice(f"Ket noi tai khoan Oracle Cloud ({profile_slug}):", auth_options, default_idx=1)

    if mode == "existing":
        default_p = oci_profile_name if oci_profile_name in existing_profiles else existing_profiles[0]
        prof = _ask("Chon ten profile trong ~/.oci/config", default=default_p, required=True)
        return {
            "oci_config_file": "~/.oci/config",
            "oci_profile": prof,
        }

    tenancy = ""
    user = ""
    fingerprint = ""
    region = ""

    if mode == "paste_preview":
        raw_block = _read_multiline_paste(
            "Dan doan 'Configuration file preview' tren web Oracle (user=..., fingerprint=..., tenancy=..., region=...), xong go END:",
            end_keyword="END",
        )
        parsed = _parse_oci_preview_block(raw_block)
        tenancy = parsed.get("tenancy", "")
        user = parsed.get("user", "")
        fingerprint = parsed.get("fingerprint", "")
        region = parsed.get("region", "")
        if tenancy and user and fingerprint and region:
            print(_green(f"    Da nhan dien: Region={region} | Fingerprint={fingerprint}"))

    if not tenancy:
        tenancy = _ask("Nhap Tenancy OCID (ocid1.tenancy.oc1..xxx)", required=True)
    if not user:
        user = _ask("Nhap User OCID (ocid1.user.oc1..xxx)", required=True)
    if not fingerprint:
        fingerprint = _ask("Nhap Fingerprint (vd: 12:34:56:78:...)", required=True)
    if not region:
        region = _ask("Nhap Home Region (vd: ap-singapore-1, ap-tokyo-1, ap-chuncheon-1)", required=True)

    pem_choice = _ask_choice(
        "Cung cap OCI API Private Key (.pem):",
        [
            ("paste_pem", "Dan toan bo noi dung file .pem vao terminal (tu luu & chmod 600)"),
            ("existing_pem", "Nhap duong dan toi file .pem da co san tren may"),
        ],
        default_idx=1,
    )

    if pem_choice == "paste_pem":
        while True:
            pem_text = _read_multiline_paste(
                "Dan noi dung file .pem (tu -----BEGIN ... PRIVATE KEY----- den -----END ... PRIVATE KEY-----):"
            )
            if "-----BEGIN " in pem_text and "PRIVATE KEY-----" in pem_text:
                break
            print(_red("    Dinh dang PEM khong hop le. Vui long dan lai."))

        pem_target = oci_dir / f"oci_api_key_{profile_slug}.pem"
        _secure_write_file(pem_target, pem_text, chmod_600=True)
        key_file_str = str(pem_target)
        print(_green(f"    Da luu khoa bao mat tai: {pem_target}"))
    else:
        while True:
            kf = _ask("Duong dan file .pem", default="~/.oci/oci_api_key.pem", required=True)
            kp = expand_path(kf)
            if kp.is_file():
                if os.name != "nt":
                    try:
                        os.chmod(kp, stat.S_IRUSR | stat.S_IWUSR)
                    except OSError:
                        pass
                key_file_str = str(kp)
                break
            print(_red(f"    Khong tim thay file: {kp}"))

    pass_phrase = _ask("Passphrase cua file .pem (nhan Enter neu khong dat mat khau)", default="")

    section_header = f"[{oci_profile_name}]"
    block_lines = [
        section_header,
        f"user={user}",
        f"fingerprint={fingerprint}",
        f"tenancy={tenancy}",
        f"region={region}",
        f"key_file={key_file_str}",
    ]
    if pass_phrase:
        block_lines.append(f"pass_phrase={pass_phrase}")
    new_section = "\n".join(block_lines) + "\n"

    if default_cfg_path.is_file():
        existing_text = default_cfg_path.read_text(encoding="utf-8")
        if section_header in existing_text:
            alt_cfg = oci_dir / f"config_{profile_slug}"
            _secure_write_file(alt_cfg, new_section, chmod_600=True)
            return {
                "oci_config_file": str(alt_cfg),
                "oci_profile": oci_profile_name,
            }
        _secure_write_file(default_cfg_path, existing_text.rstrip() + "\n\n" + new_section, chmod_600=True)
    else:
        _secure_write_file(default_cfg_path, new_section, chmod_600=True)

    return {
        "oci_config_file": "~/.oci/config",
        "oci_profile": oci_profile_name,
    }


def _collect_single_profile_wizard(idx: int, total: int) -> Dict[str, Any]:
    default_slug = "default" if total == 1 else f"acc{idx}"
    default_oci_prof = "DEFAULT" if idx == 1 else f"ACC{idx}"

    print("\n" + _cyan("-" * 66))
    print(_bold(f"  THIET LAP PROFILE SAN #{idx}/{total}"))
    print(_cyan("-" * 66))

    name = (
        default_slug
        if total == 1
        else _ask("Ten profile (khong dau, khong khoang trang)", default=default_slug, required=True)
    )
    oci_auth = _collect_oci_credentials_interactive(profile_slug=name, oci_profile_name=default_oci_prof)

    # Live OCI connection probe right away to verify credentials & discover real resources!
    live_svc: Optional[OciServiceWrapper] = None
    live_snap = None
    print(_dim("\n  Dang kiem tra ket noi API Oracle Cloud va doc thong tin tai khoan..."))
    try:
        probe_cfg = TargetProfileConfig(
            name=name,
            oci_config_file=oci_auth["oci_config_file"],
            oci_profile=oci_auth["oci_profile"],
            ssh_public_key="ssh-ed25519 AAAA probe",
        )
        live_svc = OciServiceWrapper(probe_cfg)
        live_snap = live_svc.audit_tenancy_resources(compartment_id=live_svc.tenancy_id)

        print(_green(f"  Xac thuc OCI thanh cong: {live_snap.tenancy_name}"))
        if live_snap.account_email:
            print(f"    Email         : {live_snap.account_email}")
        print(f"    Region        : {live_snap.region} (Home: {live_snap.home_region or 'unknown'})")
        print(f"    ADs ({len(live_snap.availability_domains)})       : {', '.join(live_snap.availability_domains)}")
        print(
            f"    Dang su dung  : ARM {live_snap.active_a1_ocpus:g} OCPU / {live_snap.active_a1_memory_gb:g} GB | "
            f"AMD Micro {live_snap.active_e2_micro_count} may | Storage {live_snap.used_storage_gb}/200 GB"
        )

        if live_snap.home_region and not live_snap.is_home_region:
            print(
                _yellow(
                    f"    Chu y: Region hien tai ({live_snap.region}) KHAC Home Region ({live_snap.home_region})."
                )
            )
            if _ask_yes_no(f"Tu dong chuyen sang dung Home Region '{live_snap.home_region}'?", default=True):
                _update_oci_config_region(
                    oci_auth["oci_config_file"], oci_auth["oci_profile"], live_snap.home_region
                )
                live_svc = OciServiceWrapper(probe_cfg)
                live_snap = live_svc.audit_tenancy_resources(compartment_id=live_svc.tenancy_id)
                print(_green(f"    Da chuyen sang Home Region: {live_snap.region}"))
    except Exception as exc:
        print(_yellow(f"  Chua the truy van truc tiep OCI ngay luc nay ({exc}). Tiep tuc nhap cau hinh."))

    tier = _ask_choice(
        "Chon goi bao ve Quota Guard (chong phat sinh phi):",
        [
            ("free_new", "Always Free moi (sau 06/2026: khoa tran 2 OCPU / 12 GB ARM, 2 AMD Micro, 200 GB)"),
            ("payg_free_guard", "PAYG hoac Free cu (khoa cung tran mien phi 4 OCPU / 24 GB ARM + 200 GB)"),
            ("unlimited", "Tra phi khong gioi han (tat Quota Guard)"),
        ],
        default_idx=1,
    )

    shape = _ask_choice(
        "Chon dong may VPS can san:",
        [
            ("VM.Standard.A1.Flex", "Ampere ARM (VM.Standard.A1.Flex - 1 den 4 OCPU, 6 den 24 GB RAM)"),
            ("VM.Standard.E2.1.Micro", "AMD Micro (VM.Standard.E2.1.Micro - 1 OCPU, 1 GB RAM)"),
        ],
        default_idx=1,
    )

    limits = QuotaLimits.for_tier(parse_tier(tier))
    fallback_str = ""
    if shape == "VM.Standard.A1.Flex":
        used_c = live_snap.active_a1_ocpus if live_snap else 0.0
        used_m = live_snap.active_a1_memory_gb if live_snap else 0.0
        avail_c = max(1.0, min(4.0, limits.max_a1_ocpus - used_c)) if tier != "unlimited" else 4.0
        avail_m = max(6.0, min(24.0, limits.max_a1_memory_gb - used_m)) if tier != "unlimited" else 24.0

        ocpus = float(_ask("So OCPU muon san", default=f"{avail_c:g}", required=True))
        memory_gb = float(_ask("Dung luong RAM (GB) muon san", default=f"{avail_m:g}", required=True))

        if ocpus > 1 and _ask_yes_no(
            f"Bat Fallback Cascade (neu {ocpus:g}C/{memory_gb:g}G het cho, thu ngay cau hinh nho hon trong cung chu ky)?",
            default=True,
        ):
            fb_default = "2:12,1:6" if ocpus >= 4 else "1:6"
            fallback_str = _ask("Cau hinh du phong OCPU:RAM_GB (vd: 2:12 hoac 2:12,1:6)", default=fb_default)
    else:
        ocpus = 1.0
        memory_gb = 1.0

    default_disp = f"oci-arm-{idx}" if shape == "VM.Standard.A1.Flex" else f"oci-amd-{idx}"
    if live_snap and default_disp in live_snap.existing_display_names:
        default_disp = f"{default_disp}-new"
    display_name = _ask("Ten may hien thi tren OCI Console (DISPLAY_NAME)", default=default_disp, required=True)

    # Subnet selection (auto or pick from live discovered public subnets)
    subnet_id = ""
    if live_svc:
        try:
            public_subnets = [s for s in live_svc.list_subnets_info(live_svc.tenancy_id) if s.is_public]
            if len(public_subnets) > 1:
                sub_opts = [("", f"Tu dong chon ({public_subnets[0].label()})")] + [
                    (s.id, f"{s.label()} [{s.id[-12:]}]") for s in public_subnets
                ]
                subnet_id = _ask_choice("Phat hien nhieu Public Subnet, chon Subnet:", sub_opts, default_idx=1)
            elif len(public_subnets) == 1:
                print(_green(f"  Public Subnet tu dong: {public_subnets[0].label()}"))
            else:
                print(_yellow("  Chua tim thay Public Subnet nao tren VCN! Nho tao VCN truoc khi chay."))
        except Exception:
            pass

    # Boot source: New OS Image vs Existing Unattached Boot Volume
    boot_volume_id = ""
    image_id = ""
    os_name = "Canonical Ubuntu"
    boot_volume_gb: Optional[int] = None

    unattached_bvols = []
    if live_svc and live_snap:
        try:
            unattached_bvols = live_svc.list_unattached_boot_volumes(
                live_svc.tenancy_id, live_snap.availability_domains
            )
        except Exception:
            pass

    source_mode = "image"
    if unattached_bvols:
        source_mode = _ask_choice(
            "Nguon khoi dong may:",
            [
                ("image", "Cai he dieu hanh moi tu OS Image (Ubuntu / Oracle Linux)"),
                ("boot_vol", f"Khoi phuc tu Boot Volume cu dang roi ({len(unattached_bvols)} volume co san)"),
            ],
            default_idx=1,
        )

    if source_mode == "boot_vol" and unattached_bvols:
        bv_opts = [
            (bv.id, f"{bv.display_name} ({bv.size_gb} GB - {bv.availability_domain})")
            for bv in unattached_bvols
        ]
        boot_volume_id = _ask_choice("Chon Boot Volume can khoi phuc:", bv_opts, default_idx=1)
    else:
        os_name = _ask_choice(
            "Chon He dieu hanh (tu dong lay Image moi nhat dung kien truc CPU):",
            [
                ("Canonical Ubuntu", "Canonical Ubuntu (24.04 / 22.04 LTS)"),
                ("Oracle Linux", "Oracle Linux (9 / 8)"),
            ],
            default_idx=1,
        )
        boot_gb_raw = _ask("Dung luong Boot Volume (GB, 50-200 - Enter de dung mac dinh ~50GB)", default="")
        boot_volume_gb = int(boot_gb_raw) if boot_gb_raw.strip() else None

    ssh_file, ssh_inline = _ensure_ssh_public_key(profile_slug=name)

    speed_mode = _ask_choice(
        "Chon che do toc do san (Adaptive Pacing + Full AD Sweep):",
        [
            ("adaptive", "Adaptive [Khuyen dung] (12s-35s, tu dong tang toc & giam nhip thong minh khi gap 429)"),
            ("turbo", "Turbo (5s-12s, tan cong nhanh khung gio cao diem)"),
            ("balanced", "Balanced (25s-50s, treo nhieu tai khoan on dinh 24/7)"),
            ("safe", "Safe (60s-120s, cham va an toan tuyet doi)"),
            ("custom", "Custom (tu nhap khoang giay)"),
        ],
        default_idx=1,
    )

    if speed_mode == "custom":
        retry_min = float(_ask("Thoi gian cho toi thieu (giay, >= 2)", default="15", required=True))
        retry_max = float(_ask("Thoi gian cho toi da (giay)", default="40", required=True))
        ad_step = float(_ask("Do tre giua cac AD trong cung chu ky (giay)", default="1.5", required=True))
    else:
        retry_min, retry_max, ad_step = SpeedMode(speed_mode).preset_bounds()

    fd_mode = _ask_choice(
        "Chien luoc Fault Domain:",
        [
            ("auto", "Auto (Mac dinh - de OCI tu chon rack vat ly bat ky)"),
            ("hybrid", "Hybrid (Xen ke Auto va xoay vong FAULT-DOMAIN-1..3 de vuot cache)"),
        ],
        default_idx=1,
    )

    return {
        "name": name,
        **oci_auth,
        "account_tier": tier,
        "shape": shape,
        "ocpus": ocpus,
        "memory_gb": memory_gb,
        "fallback_shapes": fallback_str,
        "display_name": display_name,
        "operating_system": os_name,
        "boot_volume_gb": boot_volume_gb,
        "boot_volume_id": boot_volume_id,
        "ssh_key_file": ssh_file,
        "ssh_public_key": ssh_inline,
        "speed_mode": speed_mode,
        "retry_min_seconds": retry_min,
        "retry_max_seconds": retry_max,
        "ad_step_seconds": ad_step,
        "fault_domain_mode": fd_mode,
        "compartment_id": "",
        "subnet_id": subnet_id,
        "image_id": image_id,
    }


def _write_env_file(
    env_path: Path,
    tg_token: str,
    tg_chat_id: str,
    prof: Dict[str, Any],
    timezone: str = timeutil.DEFAULT_TIMEZONE,
) -> None:
    lines = [
        "# Generated by OCI Catcher Pro v2 Setup Wizard",
        f'TIMEZONE="{timezone}"',
        f'OCI_CONFIG_FILE="{prof["oci_config_file"]}"',
        f'OCI_PROFILE="{prof["oci_profile"]}"',
        f'COMPARTMENT_ID="{prof.get("compartment_id", "")}"',
        'AVAILABILITY_DOMAINS=""',
        f'SUBNET_ID="{prof.get("subnet_id", "")}"',
        f'IMAGE_ID="{prof.get("image_id", "")}"',
        f'BOOT_VOLUME_ID="{prof.get("boot_volume_id", "")}"',
        f'OPERATING_SYSTEM="{prof["operating_system"]}"',
        f'DISPLAY_NAME="{prof["display_name"]}"',
        f'SHAPE="{prof["shape"]}"',
        f'OCPUS={prof["ocpus"]:g}',
        f'MEMORY_GB={prof["memory_gb"]:g}',
        f'FALLBACK_SHAPES="{prof.get("fallback_shapes", "")}"',
        f'BOOT_VOLUME_GB="{prof.get("boot_volume_gb") or ""}"',
        f'SSH_KEY_FILE="{prof.get("ssh_key_file", "")}"',
        f'SSH_PUBLIC_KEY="{prof.get("ssh_public_key", "")}"',
        f'ACCOUNT_TIER="{prof["account_tier"]}"',
        'REQUIRE_HOME_REGION="true"',
        f'SPEED_MODE="{prof.get("speed_mode", "adaptive")}"',
        'SWEEP_ALL_ADS="true"',
        f'AD_STEP_SECONDS={prof.get("ad_step_seconds", 1.5):g}',
        f'FAULT_DOMAIN_MODE="{prof.get("fault_domain_mode", "auto")}"',
        f'RETRY_MIN={prof["retry_min_seconds"]:g}',
        f'RETRY_MAX={prof["retry_max_seconds"]:g}',
        f'TELEGRAM_BOT_TOKEN="{tg_token}"',
        f'TELEGRAM_CHAT_ID="{tg_chat_id}"',
        "TELEGRAM_UPDATE_SECONDS=25",
        'TELEGRAM_INTERACTIVE="true"',
        'KEEP_BOT_ALIVE="true"',
    ]
    _secure_write_file(env_path, "\n".join(lines), chmod_600=True)


def _profile_to_yaml_dict(p: Dict[str, Any]) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "name": p["name"],
        "enabled": True,
        "oci_config_file": p["oci_config_file"],
        "oci_profile": p["oci_profile"],
        "display_name": p["display_name"],
        "shape": p["shape"],
        "ocpus": p["ocpus"],
        "memory_gb": p["memory_gb"],
        "operating_system": p["operating_system"],
        "account_tier": p["account_tier"],
        "require_home_region": True,
        "speed_mode": p.get("speed_mode", "adaptive"),
        "sweep_all_ads": True,
        "ad_step_seconds": p.get("ad_step_seconds", 1.5),
        "fault_domain_mode": p.get("fault_domain_mode", "auto"),
        "retry_min_seconds": p["retry_min_seconds"],
        "retry_max_seconds": p["retry_max_seconds"],
    }
    for opt_key in (
        "fallback_shapes",
        "boot_volume_gb",
        "boot_volume_id",
        "ssh_key_file",
        "ssh_public_key",
        "compartment_id",
        "subnet_id",
        "image_id",
    ):
        if p.get(opt_key):
            entry[opt_key] = p[opt_key]
    return entry


def _write_yaml_file(
    yaml_path: Path,
    tg_token: str,
    tg_chat_id: str,
    profiles: List[Dict[str, Any]],
    timezone: str = timeutil.DEFAULT_TIMEZONE,
) -> None:
    doc = {
        "timezone": timezone,
        "telegram": {
            "bot_token": tg_token,
            "chat_id": tg_chat_id,
            "dashboard_update_seconds": 25,
            "interactive_commands": True,
            "keep_bot_alive": True,
        },
        "state_dir": "./state",
        "log_dir": "./logs",
        "log_level": "INFO",
        "profiles": [_profile_to_yaml_dict(p) for p in profiles],
    }
    content = "# Generated by OCI Catcher Pro v2 Setup Wizard\n" + yaml.safe_dump(
        doc, sort_keys=False, allow_unicode=True
    )
    _secure_write_file(yaml_path, content, chmod_600=True)


def _profile_cfg_to_dict(existing_p: TargetProfileConfig) -> Dict[str, Any]:
    fb_str = ",".join(
        f"{s.ocpus:g}:{s.memory_gb:g}"
        for s in existing_p.fallback_shapes
        if s.ocpus is not None and s.memory_gb is not None
    )
    return {
        "name": existing_p.name,
        "oci_config_file": existing_p.oci_config_file,
        "oci_profile": existing_p.oci_profile,
        "display_name": existing_p.display_name,
        "shape": existing_p.shape,
        "ocpus": existing_p.ocpus,
        "memory_gb": existing_p.memory_gb,
        "fallback_shapes": fb_str,
        "operating_system": existing_p.operating_system,
        "boot_volume_gb": existing_p.boot_volume_gb,
        "boot_volume_id": existing_p.boot_volume_id,
        "ssh_key_file": existing_p.ssh_key_file,
        "ssh_public_key": existing_p.ssh_public_key,
        "account_tier": existing_p.account_tier.value,
        "speed_mode": existing_p.speed_mode.value,
        "ad_step_seconds": existing_p.ad_step_seconds,
        "fault_domain_mode": existing_p.fault_domain_mode.value,
        "retry_min_seconds": existing_p.retry_min_seconds,
        "retry_max_seconds": existing_p.retry_max_seconds,
        "compartment_id": existing_p.compartment_id,
        "subnet_id": existing_p.subnet_id,
        "image_id": existing_p.image_id,
    }


def run_interactive_wizard(project_dir: Optional[Path] = None) -> int:
    """Entrypoint for interactive step-by-step setup (`python main.py setup`)."""
    base_dir = project_dir or Path.cwd()
    env_path = base_dir / ".env"
    yaml_path = base_dir / "config.yaml"

    print("\n" + _green("=" * 66))
    print(_green("  OCI CATCHER PRO v2.0 - TRINH CAI DAT TU DONG TUNG BUOC"))
    print(_green("=" * 66))

    try:
        has_existing = env_path.is_file() or yaml_path.is_file()
        action = "fresh"
        if has_existing:
            action = _ask_choice(
                "Phat hien cau hinh hien co. Chon thao tac:",
                [
                    ("fresh", "Thiet lap moi tu dau (1 tai khoan hoac nhieu tai khoan)"),
                    ("add_profile", "Them tai khoan / muc tieu san moi vao danh sach hien tai"),
                    ("edit_profile", "Chinh sua hoac Xoa profile tai khoan hien co"),
                    ("update_tg", "Cap nhat Telegram Bot Token & Chat ID"),
                    ("check_only", "Kiem tra ket noi OCI & han muc Quota hien tai"),
                ],
                default_idx=2,
            )

        if action == "check_only":
            from oci_catcher.cli import cmd_check
            app_cfg = load_config(
                config_path=yaml_path if yaml_path.is_file() else None,
                env_path=env_path if env_path.is_file() and not yaml_path.is_file() else None,
            )
            return cmd_check(app_cfg)

        if action == "edit_profile":
            app_cfg = load_config(
                config_path=yaml_path if yaml_path.is_file() else None,
                env_path=env_path if env_path.is_file() and not yaml_path.is_file() else None,
            )
            prof_dicts = [_profile_cfg_to_dict(p) for p in app_cfg.profiles]
            p_opts = [
                (str(i), f"{p['name']} -> {p['display_name']} ({p['shape']} {p['ocpus']:g}C/{p['memory_gb']:g}G, {p['speed_mode']})")
                for i, p in enumerate(prof_dicts)
            ]
            chosen_idx = int(_ask_choice("Chon profile can thao tac:", p_opts, default_idx=1))
            target_p = prof_dicts[chosen_idx]

            sub_act = _ask_choice(
                f"Thao tac voi profile '{target_p['name']}':",
                [
                    ("modify", "Chinh sua thong so (Ten may, OCPU/RAM, Fallback, Toc do, Tier)"),
                    ("delete", "Xoa profile nay khoi danh sach"),
                ],
                default_idx=1,
            )
            if sub_act == "delete":
                if len(prof_dicts) <= 1:
                    print(_red("  Khong the xoa profile duy nhat. Hay chon 'Thiet lap moi tu dau'."))
                    return 1
                prof_dicts.pop(chosen_idx)
                _write_yaml_file(
                    yaml_path,
                    app_cfg.telegram.bot_token or "",
                    app_cfg.telegram.chat_id or "",
                    prof_dicts,
                    timezone=app_cfg.timezone,
                )
                print(_green(f"\nDa xoa profile '{target_p['name']}' khoi {yaml_path}."))
                return 0

            target_p["display_name"] = _ask("Ten may DISPLAY_NAME", default=str(target_p["display_name"]), required=True)
            if str(target_p["shape"]).endswith(".Flex"):
                target_p["ocpus"] = float(_ask("So OCPU", default=f"{target_p['ocpus']:g}", required=True))
                target_p["memory_gb"] = float(_ask("RAM (GB)", default=f"{target_p['memory_gb']:g}", required=True))
                target_p["fallback_shapes"] = _ask("Fallback (OCPU:RAM, Enter de bo)", default=str(target_p.get("fallback_shapes") or ""))
            target_p["account_tier"] = _ask_choice(
                "Goi Quota Guard:",
                [
                    ("free_new", "free_new (2 OCPU / 12 GB)"),
                    ("payg_free_guard", "payg_free_guard (4 OCPU / 24 GB)"),
                    ("unlimited", "unlimited"),
                ],
                default_idx=1 if target_p["account_tier"] == "free_new" else 2,
            )
            new_mode = _ask_choice(
                "Che do toc do:",
                [
                    ("adaptive", "adaptive (12-35s)"),
                    ("turbo", "turbo (5-12s)"),
                    ("balanced", "balanced (25-50s)"),
                    ("safe", "safe (60-120s)"),
                ],
                default_idx=1,
            )
            target_p["speed_mode"] = new_mode
            min_b, max_b, step_b = SpeedMode(new_mode).preset_bounds()
            target_p["retry_min_seconds"] = min_b
            target_p["retry_max_seconds"] = max_b
            target_p["ad_step_seconds"] = step_b

            if yaml_path.is_file() or len(prof_dicts) > 1:
                _write_yaml_file(
                    yaml_path,
                    app_cfg.telegram.bot_token or "",
                    app_cfg.telegram.chat_id or "",
                    prof_dicts,
                    timezone=app_cfg.timezone,
                )
                saved_path = yaml_path
            else:
                _write_env_file(
                    env_path,
                    app_cfg.telegram.bot_token or "",
                    app_cfg.telegram.chat_id or "",
                    target_p,
                    timezone=app_cfg.timezone,
                )
                saved_path = env_path
            print(_green(f"\nDa luu thay doi tai: {saved_path}"))
            return 0

        if action == "update_tg":
            app_cfg = load_config(
                config_path=yaml_path if yaml_path.is_file() else None,
                env_path=env_path if env_path.is_file() and not yaml_path.is_file() else None,
            )
            tg_token, tg_chat_id = _setup_telegram_interactive(
                default_token=app_cfg.telegram.bot_token or "",
                default_chat_id=app_cfg.telegram.chat_id or "",
            )
            if yaml_path.is_file():
                raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
                raw.setdefault("telegram", {})["bot_token"] = tg_token
                raw["telegram"]["chat_id"] = tg_chat_id
                _secure_write_file(
                    yaml_path,
                    yaml.safe_dump(raw, sort_keys=False, allow_unicode=True),
                    chmod_600=True,
                )
                print(_green(f"\nDa cap nhat Telegram trong: {yaml_path}"))
            else:
                lines = env_path.read_text(encoding="utf-8").splitlines()
                out = [
                    l for l in lines
                    if not l.strip().startswith(("TELEGRAM_BOT_TOKEN=", "TELEGRAM_CHAT_ID="))
                ]
                out.append(f'TELEGRAM_BOT_TOKEN="{tg_token}"')
                out.append(f'TELEGRAM_CHAT_ID="{tg_chat_id}"')
                _secure_write_file(env_path, "\n".join(out), chmod_600=True)
                print(_green(f"\nDa cap nhat Telegram trong: {env_path}"))
            return 0

        if action == "add_profile":
            app_cfg = load_config(
                config_path=yaml_path if yaml_path.is_file() else None,
                env_path=env_path if env_path.is_file() and not yaml_path.is_file() else None,
            )
            next_idx = len(app_cfg.profiles) + 1
            new_prof = _collect_single_profile_wizard(next_idx, next_idx)
            if new_prof["name"] in {p.name for p in app_cfg.profiles}:
                new_prof["name"] = f"{new_prof['name']}-{next_idx}"

            if yaml_path.is_file():
                raw_doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
                raw_doc.setdefault("profiles", []).append(_profile_to_yaml_dict(new_prof))
                _secure_write_file(
                    yaml_path,
                    yaml.safe_dump(raw_doc, sort_keys=False, allow_unicode=True),
                    chmod_600=True,
                )
            else:
                # Upgrade single .env to multi-profile config.yaml seamlessly
                existing_p = app_cfg.profiles[0]
                first_dict = _profile_cfg_to_dict(existing_p)
                if first_dict["name"] == "default":
                    first_dict["name"] = "acc1"
                _write_yaml_file(
                    yaml_path,
                    app_cfg.telegram.bot_token or "",
                    app_cfg.telegram.chat_id or "",
                    [first_dict, new_prof],
                    timezone=app_cfg.timezone,
                )
            saved_path = yaml_path
        else:
            tg_token, tg_chat_id = _setup_telegram_interactive()
            chosen_tz = _ask_timezone_interactive()
            timeutil.set_timezone(chosen_tz)
            mode = _ask_choice(
                "[BUOC 2] CHON CHE DO TAI KHOAN:",
                [
                    ("single", "1 tai khoan OCI (luu vao .env)"),
                    ("multi", "Nhieu tai khoan OCI / Nhieu muc tieu san cung luc (luu vao config.yaml)"),
                ],
                default_idx=1,
            )

            if mode == "single":
                prof = _collect_single_profile_wizard(1, 1)
                if yaml_path.is_file():
                    bak = base_dir / "config.yaml.bak"
                    yaml_path.replace(bak)
                    print(_yellow(f"  Da doi ten config.yaml cu thanh {bak.name} de uu tien .env moi."))
                _write_env_file(env_path, tg_token, tg_chat_id, prof, timezone=chosen_tz)
                saved_path = env_path
            else:
                count_raw = _ask("So luong profile muon cau hinh", default="2", required=True)
                total = max(1, int(count_raw))
                profiles = [_collect_single_profile_wizard(i, total) for i in range(1, total + 1)]
                _write_yaml_file(yaml_path, tg_token, tg_chat_id, profiles, timezone=chosen_tz)
                saved_path = yaml_path

        print("\n" + _green("=" * 66))
        print(_green(f"  DA LUU CAU HINH TAI: {saved_path}"))
        print(_green("=" * 66))

        if _ask_yes_no("Kiem tra ket noi OCI & Quota Guard ngay bay gio?", default=True):
            from oci_catcher.cli import cmd_check
            app_cfg = load_config(
                config_path=saved_path if saved_path.suffix in (".yaml", ".yml") else None,
                env_path=saved_path if saved_path.suffix not in (".yaml", ".yml") else None,
            )
            rc = cmd_check(app_cfg)
            if rc != 0:
                print(_yellow("\nCo loi trong kiem tra o tren. Chay lai setup de dieu chinh neu can."))
                return rc

        if os.name != "nt":
            has_systemd = (
                Path("/etc/systemd/system/oci-catcher-pro.service").is_file()
                and subprocess.run(["sh", "-c", "command -v systemctl && systemctl list-units"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
            )
            if has_systemd:
                if _ask_yes_no("Bat dich vu chay ngam 24/7 (Systemd) ngay bay gio?", default=True):
                    sudo_prefix = [] if getattr(os, "geteuid", lambda: 1)() == 0 else ["sudo"]
                    subprocess.run(sudo_prefix + ["systemctl", "enable", "--now", "oci-catcher-pro"], check=False)
                    subprocess.run(sudo_prefix + ["systemctl", "restart", "oci-catcher-pro"], check=False)
                    print(_green("\nDa bat dich vu ngam oci-catcher-pro. Xem log: tail -f logs/oci-catcher.log"))
                    return 0
            elif (base_dir / "run.sh").is_file():
                if _ask_yes_no("Bat chay ngam 24/7 (Background Daemon - dong SSH van chay) ngay bay gio?", default=True):
                    subprocess.run(["bash", str(base_dir / "run.sh"), "restart"], check=False)
                    return 0

        if _ask_yes_no("Bat dau chay san ngay trong cua so nay?", default=False):
            from oci_catcher.cli import main as cli_main
            return cli_main(["run"])

        run_hint = "run.bat" if os.name == "nt" else "./run.sh"
        print(_cyan(f"\nDe bat dau san bat cu luc nao, chay: {run_hint} (hoac: python main.py run)"))
        return 0

    except KeyboardInterrupt:
        print(_yellow("\n\nDa huy trinh cai dat (Ctrl+C)."))
        return 130
