"""Persistent state lockfile guard to ensure strictly ZERO duplicate instance launches."""

from __future__ import annotations

from dataclasses import asdict
import datetime
import json
from pathlib import Path
import re
from typing import Any, Dict, Optional

from oci_catcher.models import CaughtInstance


def _safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name.strip()) or "default"


class StateLockStore:
    """Manages `.caught.lock` JSON files per profile/display_name.

    Even if Docker (`--restart unless-stopped`), Systemd, or a VPS reboot restarts the process
    after a successful catch, the lockfile immediately halts duplicate launches.
    """

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def lock_path(self, profile_name: str, display_name: str) -> Path:
        slug = f"{_safe_filename(profile_name)}__{_safe_filename(display_name)}.caught.lock"
        return self.state_dir / slug

    def read_caught(self, profile_name: str, display_name: str) -> Optional[Dict[str, Any]]:
        path = self.lock_path(profile_name, display_name)
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {"instance_id": "unknown (corrupted lockfile)", "lock_file": str(path)}

    def write_caught(self, caught: CaughtInstance) -> Path:
        path = self.lock_path(caught.profile_name, caught.display_name)
        payload = {
            **asdict(caught),
            "console_url": caught.console_url,
            "caught_at_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        }
        tmp_path = path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp_path.replace(path)
        return path

    def clear_lock(self, profile_name: str, display_name: str) -> bool:
        path = self.lock_path(profile_name, display_name)
        if path.is_file():
            path.unlink()
            return True
        return False
