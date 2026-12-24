"""Interactive Step-by-Step Setup Wizard for OCI Catcher Pro (No `nano` / manual file editing needed!)."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
import sys
from typing import Dict, List, Optional, Tuple

import yaml

from oci_catcher.config import expand_path, load_config
from oci_catcher.oci_service import OciServiceWrapper


# ANSI colors for clean terminal prompts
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
        val = input(f"  👉 {prompt}{suffix}: ").strip()
        if not val and default is not None:
            return default
        if val:
            return val
        if not required:
            return ""
        print(_red("     ⚠️ Trường này là bắt buộc, vui lòng không để trống!"))


def _ask_yes_no(prompt: str, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        val = input(f"  👉 {prompt} [{_cyan(hint)}]: ").strip().lower()
        if not val:
            return default
        if val in ("y", "yes", "c", "co", "1"):
            return True
        if val in ("n", "no", "k", "khong", "0"):
            return False
        print(_yellow("     Vui lòng nhập y (có) hoặc n (không)."))


def _ask_choice(prompt: str, options: List[Tuple[str, str]], default_idx: int = 1) -> str:
    print(f"\n  {_bold(prompt)}")
    for idx, (_val, label) in enumerate(options, start=1):
        marker = _green(" (Mặc định)") if idx == default_idx else ""
        print(f"    {_cyan(str(idx))}) {label}{marker}")
    while True:
        raw = input(f"  👉 Chọn số [1-{len(options)}] [{_cyan(str(default_idx))}]: ").strip()
        if not raw:
            return options[default_idx - 1][0]
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1][0]
        print(_red(f"     ⚠️ Vui lòng nhập số từ 1 đến {len(options)}."))


def _read_multiline_paste(header_hint: str, end_keyword: str = "END") -> str:
    """Read pasted multi-line content (like .pem private key or OCI config preview) cleanly."""
    print(_yellow(f"\n  📋 {header_hint}"))
    print(_dim(f"     (Sau khi dán xong, nhấn Enter xuống dòng mới rồi gõ '{end_keyword}' và nhấn Enter — hoặc để dòng cuối tự kết thúc nếu là file .pem)"))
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
        # Auto-finish as soon as PEM footer is pasted!
        if "-----END " in stripped and stripped.endswith("-----"):
            break
    return "\n".join(lines).strip()


def _parse_oci_preview_block(block: str) -> Dict[str, str]:
    """Parse pasted OCI Console `[DEFAULT]` Configuration File Preview block."""
    parsed: Dict[str, str] = {}
    for line in block.splitlines():
        line = line.strip()
        if not line or line.startswith("[") or line.startswith("#"):
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            parsed[k.strip().lower()] = v.strip()
    return parsed


def _secure_write_file(path: Path, content: str, chmod_600: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content.rstrip() + "\n", encoding="utf-8")
    if chmod_600 and os.name != "nt":
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)  # chmod 600
        except OSError:
            pass


def _ensure_ssh_public_key(profile_slug: str = "default") -> Tuple[str, str]:
    """Find existing ~/.ssh/*.pub, auto-generate with ssh-keygen, or accept pasted public key."""
    existing_candidates = [
        p for p in (expand_path("~/.ssh/id_ed25519.pub"), expand_path("~/.ssh/id_rsa.pub"), expand_path(f"~/.ssh/oci_{profile_slug}.pub"))
        if p.is_file()
    ]

    options: List[Tuple[str, str]] = []
    if existing_candidates:
        first = existing_candidates[0]
        options.append(("existing", f"Dùng luôn SSH Public Key có sẵn trên máy ({first})"))
    options.append(("generate", f"Tự động tạo cặp khóa SSH Ed25519 mới (~/.ssh/oci_{profile_slug} & .pub)"))
    options.append(("paste", "Dán trực tiếp chuỗi SSH Public Key từ máy tính cá nhân của bạn (ssh-ed25519 / ssh-rsa ...)"))
    options.append(("path", "Nhập đường dẫn tới file .pub khác trên VPS"))

    choice = _ask_choice("🔑 Cấu hình SSH Public Key (để đăng nhập vào VPS Oracle sau khi săn được):", options, default_idx=1)

    if choice == "existing":
        chosen = existing_candidates[0]
        return str(chosen), ""

    if choice == "generate":
        priv_path = expand_path(f"~/.ssh/oci_{profile_slug}")
        pub_path = Path(str(priv_path) + ".pub")
        priv_path.parent.mkdir(parents=True, exist_ok=True)
        if not pub_path.is_file():
            print(_dim(f"     Đang tạo khóa SSH mới tại {priv_path}..."))
            subprocess.run(
                ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(priv_path), "-C", f"oci-{profile_slug}"],
                check=True,
            )
        print(_green(f"     ✅ Đã sẵn sàng khóa SSH! (Private key đăng nhập nằm tại: {priv_path})"))
        return str(pub_path), ""

    if choice == "paste":
        while True:
            pasted = _ask("Dán chuỗi SSH Public Key (bắt đầu bằng ssh-ed25519 hoặc ssh-rsa)", required=True)
            if "PRIVATE KEY" in pasted:
                print(_red("     ❌ ĐÂY LÀ PRIVATE KEY! Chỉ được dán PUBLIC KEY (file .pub)."))
                continue
            return "", pasted

    while True:
        custom = _ask("Nhập đường dẫn file .pub", default="~/.ssh/id_ed25519.pub", required=True)
        p = expand_path(custom)
        if not p.is_file():
            print(_red(f"     ❌ Không tìm thấy file: {p}"))
            continue
        if "PRIVATE KEY" in p.read_text(encoding="utf-8", errors="ignore"):
            print(_red("     ❌ File này là PRIVATE KEY! Vui lòng trỏ tới file .pub."))
            continue
        return custom, ""


def _collect_oci_credentials_interactive(profile_slug: str, oci_profile_name: str) -> Dict[str, str]:
    """Guide user to input or paste OCI credentials and automatically write ~/.oci/config + .pem."""
    oci_dir = expand_path("~/.oci")
    default_cfg_path = oci_dir / "config"

    auth_options: List[Tuple[str, str]] = []
    if default_cfg_path.is_file():
        auth_options.append(("existing", f"Dùng file ~/.oci/config đã có sẵn trên VPS ({default_cfg_path})"))
    auth_options.append(("paste_preview", "Dán nguyên đoạn 'Configuration file preview' từ web Oracle + Dán nội dung file .pem (Nhanh nhất!)"))
    auth_options.append(("step_by_step", "Nhập lần lượt từng dòng: Tenancy OCID -> User OCID -> Fingerprint -> Region -> Dán Private Key (.pem)"))

    mode = _ask_choice(f"☁️ Kết nối tài khoản Oracle Cloud ({profile_slug}):", auth_options, default_idx=1)

    if mode == "existing":
        prof = _ask("Tên profile bên trong ~/.oci/config", default=oci_profile_name, required=True)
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
            "Dán đoạn 'Configuration file preview' trên web Oracle vào đây (gồm user=..., fingerprint=..., tenancy=..., region=...), xong gõ END:",
            end_keyword="END",
        )
        parsed = _parse_oci_preview_block(raw_block)
        tenancy = parsed.get("tenancy", "")
        user = parsed.get("user", "")
        fingerprint = parsed.get("fingerprint", "")
        region = parsed.get("region", "")
        if tenancy and user and fingerprint and region:
            print(_green(f"     ✅ Đã nhận diện tự động: Region={region} | Fingerprint={fingerprint}"))
        else:
            print(_yellow("     ℹ️ Một vài trường chưa có trong đoạn dán, vui lòng nhập bổ sung bên dưới:"))

    if not tenancy:
        tenancy = _ask("Nhập Tenancy OCID (ocid1.tenancy.oc1..xxx)", required=True)
    if not user:
        user = _ask("Nhập User OCID (ocid1.user.oc1..xxx)", required=True)
    if not fingerprint:
        fingerprint = _ask("Nhập Fingerprint (vd: 12:34:56:78:...)", required=True)
    if not region:
        region = _ask("Nhập Home Region (vd: ap-singapore-1, ap-tokyo-1, ap-chuncheon-1, us-ashburn-1)", required=True)

    # Private key (.pem): either paste directly or point to existing file!
    pem_choice = _ask_choice(
        "🔐 Cung cấp khóa bí mật OCI API Private Key (.pem):",
        [
            ("paste_pem", "Mở file .pem trên máy bạn bằng Notepad, Copy toàn bộ rồi DÁN thẳng vào đây (Tự lưu & chmod 600 chuẩn xác)"),
            ("existing_pem", "File .pem đã được upload sẵn lên VPS (chỉ cần nhập đường dẫn)"),
        ],
        default_idx=1,
    )

    if pem_choice == "paste_pem":
        while True:
            pem_text = _read_multiline_paste(
                "Dán toàn bộ nội dung file .pem (từ -----BEGIN PRIVATE KEY----- đến -----END PRIVATE KEY-----):"
            )
            if "-----BEGIN " in pem_text and "PRIVATE KEY-----" in pem_text:
                break
            print(_red("     ❌ Nội dung dán chưa đúng định dạng PEM Private Key (phải có -----BEGIN ... PRIVATE KEY-----). Hãy thử lại!"))

        pem_target = oci_dir / f"oci_api_key_{profile_slug}.pem"
        _secure_write_file(pem_target, pem_text, chmod_600=True)
        key_file_str = str(pem_target)
        print(_green(f"     ✅ Đã lưu và khóa quyền bảo mật (chmod 600) tại: {pem_target}"))
    else:
        while True:
            kf = _ask("Đường dẫn tới file .pem trên VPS", default="~/.oci/oci_api_key.pem", required=True)
            kp = expand_path(kf)
            if kp.is_file():
                if os.name != "nt":
                    try:
                        os.chmod(kp, stat.S_IRUSR | stat.S_IWUSR)
                    except OSError:
                        pass
                key_file_str = str(kp)
                break
            print(_red(f"     ❌ Không tìm thấy file: {kp}"))

    pass_phrase = _ask("Mật khẩu bảo vệ file .pem (Passphrase - nhấn Enter bỏ qua nếu key không đặt mật khẩu)", default="")

    # Write or append clean profile block into ~/.oci/config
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
            # Backup before replacing or write standalone config file inside ~/.oci/
            alt_cfg = oci_dir / f"config_{profile_slug}"
            _secure_write_file(alt_cfg, new_section, chmod_600=True)
            print(_green(f"     ✅ Đã lưu cấu hình OCI riêng tại: {alt_cfg}"))
            return {
                "oci_config_file": str(alt_cfg),
                "oci_profile": oci_profile_name,
            }
        _secure_write_file(default_cfg_path, existing_text.rstrip() + "\n\n" + new_section, chmod_600=True)
    else:
        _secure_write_file(default_cfg_path, new_section, chmod_600=True)

    print(_green(f"     ✅ Đã tạo tự động file cấu hình chuẩn Oracle tại: {default_cfg_path} ({section_header})"))
    return {
        "oci_config_file": "~/.oci/config",
        "oci_profile": oci_profile_name,
    }


def _collect_single_profile_wizard(idx: int, total: int) -> Dict[str, object]:
    default_slug = "default" if total == 1 else f"acc{idx}"
    default_oci_prof = "DEFAULT" if idx == 1 else f"ACC{idx}"

    print("\n" + _cyan("═" * 66))
    print(_bold(f" 🛠️  THIẾT LẬP TÀI KHOẢN / MỤC TIÊU SĂN #{idx}/{total}"))
    print(_cyan("═" * 66))

    name = default_slug if total == 1 else _ask("Đặt tên gợi nhớ cho profile này (không dấu, không khoảng trắng)", default=default_slug, required=True)
    oci_auth = _collect_oci_credentials_interactive(profile_slug=name, oci_profile_name=default_oci_prof)

    tier = _ask_choice(
        "🛡️ Chọn loại tài khoản Oracle Cloud (để kích hoạt Quota Guard khóa trần miễn phí):",
        [
            ("free_new", "Always Free mới (Đăng ký sau 06/2026 — khóa trần 2 OCPU / 12 GB ARM, 2 AMD Micro, 200 GB ổ cứng)"),
            ("payg_free_guard", "Pay-As-You-Go (PAYG) hoặc Free cũ (Khóa cứng trần miễn phí 4 OCPU / 24 GB ARM + 200 GB — Cam kết 0đ hóa đơn)"),
            ("unlimited", "Trả phí không giới hạn (Tắt khóa trần Free Tier)"),
        ],
        default_idx=1,
    )

    shape = _ask_choice(
        "🖥️ Chọn dòng máy VPS muốn săn:",
        [
            ("VM.Standard.A1.Flex", "Ampere ARM (VM.Standard.A1.Flex) — Mạnh nhất, 1–4 OCPU, 6–24 GB RAM"),
            ("VM.Standard.E2.1.Micro", "AMD Micro (VM.Standard.E2.1.Micro) — 1 OCPU (1/8 core), 1 GB RAM"),
        ],
        default_idx=1,
    )

    fallback_str = ""
    if shape == "VM.Standard.A1.Flex":
        rec_ocpu = "4" if tier in ("payg_free_guard", "unlimited") else "2"
        rec_mem = "24" if tier in ("payg_free_guard", "unlimited") else "12"
        ocpus = float(_ask("Số OCPU muốn săn", default=rec_ocpu, required=True))
        memory_gb = float(_ask("Dung lượng RAM (GB) muốn săn", default=rec_mem, required=True))

        if ocpus > 1 and _ask_yes_no(
            f"Bật chế độ Fallback Shape tự động (nếu cụm {ocpus:g} OCPU/{memory_gb:g} GB kín chỗ, vòng kế tự thử cấu hình nhỏ hơn để dễ dính hơn)?",
            default=False,
        ):
            fb_default = "2:12" if ocpus >= 4 else "1:6"
            fallback_str = _ask("Nhập cấu hình dự phòng dạng OCPU:RAM_GB (vd: 2:12 hoặc 2:12,1:6)", default=fb_default)
    else:
        ocpus = 1.0
        memory_gb = 1.0

    default_disp = f"oci-arm-{idx}" if shape == "VM.Standard.A1.Flex" else f"oci-amd-{idx}"
    display_name = _ask("Đặt tên máy hiển thị trên OCI Console (DISPLAY_NAME)", default=default_disp, required=True)

    os_name = _ask_choice(
        "💿 Chọn Hệ điều hành (Tool sẽ tự động tìm bản Image mới nhất chuẩn kiến trúc CPU):",
        [
            ("Canonical Ubuntu", "Canonical Ubuntu (24.04 / 22.04 LTS mới nhất)"),
            ("Oracle Linux", "Oracle Linux (9 / 8 mới nhất)"),
        ],
        default_idx=1,
    )

    boot_gb_raw = _ask("Dung lượng ổ cứng Boot Volume (GB, từ 50 đến 200 — nhấn Enter để dùng mặc định ~50GB)", default="")
    boot_volume_gb = int(boot_gb_raw) if boot_gb_raw.strip() else None

    ssh_file, ssh_inline = _ensure_ssh_public_key(profile_slug=name)

    print(f"\n  {_bold('⏲️ Chu kỳ săn thông minh (Random Jitter):')}")
    retry_min = float(_ask("Thời gian chờ tối thiểu giữa mỗi lần thử (giây)", default="60", required=True))
    retry_max = float(_ask("Thời gian chờ tối đa giữa mỗi lần thử (giây)", default="120", required=True))

    # Advanced manual overrides optional
    compartment_id = ""
    subnet_id = ""
    image_id = ""
    if not _ask_yes_no("Để tool TỰ ĐỘNG DÒ TÌM toàn bộ Compartment, Availability Domains, Public Subnet & OS Image?", default=True):
        compartment_id = _ask("Nhập COMPARTMENT_ID (Enter để lấy Tenancy gốc)", default="")
        subnet_id = _ask("Nhập SUBNET_ID (Enter để tự tìm)", default="")
        image_id = _ask("Nhập IMAGE_ID (Enter để tự tìm)", default="")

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
        "ssh_key_file": ssh_file,
        "ssh_public_key": ssh_inline,
        "retry_min_seconds": retry_min,
        "retry_max_seconds": retry_max,
        "compartment_id": compartment_id,
        "subnet_id": subnet_id,
        "image_id": image_id,
    }


def _write_env_file(env_path: Path, tg_token: str, tg_chat_id: str, prof: Dict[str, object]) -> None:
    lines = [
        "# Generated automatically by OCI Catcher Pro Interactive Setup Wizard",
        f'OCI_CONFIG_FILE="{prof["oci_config_file"]}"',
        f'OCI_PROFILE="{prof["oci_profile"]}"',
        f'COMPARTMENT_ID="{prof["compartment_id"]}"',
        'AVAILABILITY_DOMAINS=""',
        f'SUBNET_ID="{prof["subnet_id"]}"',
        f'IMAGE_ID="{prof["image_id"]}"',
        f'OPERATING_SYSTEM="{prof["operating_system"]}"',
        f'DISPLAY_NAME="{prof["display_name"]}"',
        f'SHAPE="{prof["shape"]}"',
        f'OCPUS={prof["ocpus"]:g}',
        f'MEMORY_GB={prof["memory_gb"]:g}',
        f'FALLBACK_SHAPES="{prof["fallback_shapes"]}"',
        f'BOOT_VOLUME_GB="{prof["boot_volume_gb"] or ""}"',
        f'SSH_KEY_FILE="{prof["ssh_key_file"]}"',
        f'SSH_PUBLIC_KEY="{prof["ssh_public_key"]}"',
        f'ACCOUNT_TIER="{prof["account_tier"]}"',
        'REQUIRE_HOME_REGION="true"',
        f'RETRY_MIN={prof["retry_min_seconds"]:g}',
        f'RETRY_MAX={prof["retry_max_seconds"]:g}',
        f'TELEGRAM_BOT_TOKEN="{tg_token}"',
        f'TELEGRAM_CHAT_ID="{tg_chat_id}"',
        "TELEGRAM_UPDATE_SECONDS=30",
        'TELEGRAM_INTERACTIVE="true"',
    ]
    _secure_write_file(env_path, "\n".join(lines), chmod_600=True)


def _write_yaml_file(yaml_path: Path, tg_token: str, tg_chat_id: str, profiles: List[Dict[str, object]]) -> None:
    cleaned_profiles = []
    for p in profiles:
        entry: Dict[str, object] = {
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
            "retry_min_seconds": p["retry_min_seconds"],
            "retry_max_seconds": p["retry_max_seconds"],
        }
        if p.get("fallback_shapes"):
            entry["fallback_shapes"] = p["fallback_shapes"]
        if p.get("boot_volume_gb"):
            entry["boot_volume_gb"] = p["boot_volume_gb"]
        if p.get("ssh_key_file"):
            entry["ssh_key_file"] = p["ssh_key_file"]
        if p.get("ssh_public_key"):
            entry["ssh_public_key"] = p["ssh_public_key"]
        if p.get("compartment_id"):
            entry["compartment_id"] = p["compartment_id"]
        if p.get("subnet_id"):
            entry["subnet_id"] = p["subnet_id"]
        if p.get("image_id"):
            entry["image_id"] = p["image_id"]
        cleaned_profiles.append(entry)

    doc = {
        "telegram": {
            "bot_token": tg_token,
            "chat_id": tg_chat_id,
            "dashboard_update_seconds": 30,
            "interactive_commands": True,
        },
        "state_dir": "./state",
        "log_dir": "./logs",
        "log_level": "INFO",
        "profiles": cleaned_profiles,
    }
    content = "# Generated automatically by OCI Catcher Pro Interactive Setup Wizard\n" + yaml.safe_dump(
        doc, sort_keys=False, allow_unicode=True
    )
    _secure_write_file(yaml_path, content, chmod_600=True)


def run_interactive_wizard(project_dir: Optional[Path] = None) -> int:
    """Interactive wizard entrypoint (`python main.py setup` or `python setup_wizard.py`)."""
    base_dir = project_dir or Path.cwd()

    print("\n" + _green("╔══════════════════════════════════════════════════════════════════╗"))
    print(_green("║   🛰️  OCI CATCHER PRO — TRÌNH CÀI ĐẶT TỰ ĐỘNG TỪNG BƯỚC          ║"))
    print(_green("║   (Không cần dùng nano sửa file — Tự động lưu & khóa bảo mật!)   ║"))
    print(_green("╚══════════════════════════════════════════════════════════════════╝"))

    try:
        # Step 1: Telegram Bot setup
        print(f"\n{_bold('📲 BƯỚC 1: CẤU HÌNH BOT TELEGRAM (Báo tin & Điều khiển từ điện thoại)')}")
        print(_dim("   (Lấy Bot Token từ @BotFather và lấy Chat ID số của bạn từ @userinfobot)"))
        if _ask_yes_no("Bạn có muốn kết nối Bot Telegram ngay bây giờ không?", default=True):
            tg_token = _ask("Nhập TELEGRAM_BOT_TOKEN (vd: 123456789:ABCdef...)", required=True)
            tg_chat_id = _ask("Nhập TELEGRAM_CHAT_ID của bạn (vd: 987654321)", required=True)
        else:
            tg_token = ""
            tg_chat_id = ""

        # Step 2: Single vs Multi-Account
        mode = _ask_choice(
            "📦 BƯỚC 2: BẠN MUỐN TREO SĂN BAO NHIÊU TÀI KHOẢN / MỤC TIÊU?",
            [
                ("single", "1 tài khoản OCI (Lưu gọn vào file .env)"),
                ("multi", "Nhiều tài khoản OCI / Nhiều máy cùng lúc trên 1 VPS (Lưu vào config.yaml)"),
            ],
            default_idx=1,
        )

        if mode == "single":
            prof = _collect_single_profile_wizard(1, 1)
            env_out = base_dir / ".env"
            yaml_existing = base_dir / "config.yaml"
            if yaml_existing.is_file():
                # Avoid shadowing .env if an old config.yaml existed
                bak = base_dir / "config.yaml.bak"
                yaml_existing.replace(bak)
                print(_yellow(f"  ℹ️ Đã đổi tên file config.yaml cũ thành {bak.name} để ưu tiên dùng .env mới."))
            _write_env_file(env_out, tg_token, tg_chat_id, prof)
            saved_path = env_out
        else:
            count_raw = _ask("Bạn muốn cấu hình bao nhiêu profile săn cùng lúc?", default="2", required=True)
            total = max(1, int(count_raw))
            profiles = [_collect_single_profile_wizard(i, total) for i in range(1, total + 1)]
            yaml_out = base_dir / "config.yaml"
            _write_yaml_file(yaml_out, tg_token, tg_chat_id, profiles)
            saved_path = yaml_out

        print("\n" + _green("═" * 66))
        print(_green(f" ✅ ĐÃ LƯU CẤU HÌNH THÀNH CÔNG TẠI: {saved_path}"))
        print(_green("═" * 66))

        # Step 3: Live Verification against OCI API right away!
        if _ask_yes_no("🔍 Bạn có muốn kiểm tra kết nối API Oracle & hạn mức Quota Guard ngay lập tức không?", default=True):
            from oci_catcher.cli import cmd_check
            app_cfg = load_config(
                config_path=saved_path if saved_path.suffix in (".yaml", ".yml") else None,
                env_path=saved_path if saved_path.suffix not in (".yaml", ".yml") else None,
            )
            rc = cmd_check(app_cfg)
            if rc != 0:
                print(_yellow("\n⚠️ Kiểm tra phát hiện lỗi ở trên. Bạn có thể chạy lại `python main.py setup` bất cứ lúc nào để nhập lại!"))
                return rc

        # Step 4: Offer 1-click Systemd background service startup on Linux VPS!
        if os.name != "nt" and Path("/etc/systemd/system/oci-catcher-pro.service").is_file():
            if _ask_yes_no("🚀 Mọi thứ đã sẵn sàng! Bạn có muốn BẬT CHẠY NGẦM 24/7 (Systemd) ngay bây giờ luôn không?", default=True):
                subprocess.run(["sudo", "systemctl", "enable", "--now", "oci-catcher-pro"], check=False)
                subprocess.run(["sudo", "systemctl", "restart", "oci-catcher-pro"], check=False)
                print(_green("\n🎉 ĐÃ KÍCH HOẠT SĂN NGẦM 24/7! Kiểm tra tin nhắn ghim trên Telegram của bạn nhé!"))
                print(_dim("   Xem log trực tiếp: tail -f logs/oci-catcher.log"))
                return 0

        print(_cyan("\n🚀 Để bắt đầu chạy săn ngay, gõ lệnh:"))
        print(f"   python main.py run")
        return 0

    except KeyboardInterrupt:
        print(_yellow("\n\n👋 Đã hủy trình cài đặt theo yêu cầu (Ctrl+C)."))
        return 130
