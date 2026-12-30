"""Persistent state lockfile & caught history store preventing duplicate launches."""

from __future__ import annotations

from dataclasses import asdict
import datetime
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional

from oci_catcher import timeutil
from oci_catcher.models import CaughtInstance


def _safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name.strip()) or "default"


class StateLockStore:
    """Manages atomic `.caught.lock` files and an append-only `caught_history.jsonl` log."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.history_file = self.state_dir / "caught_history.jsonl"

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

    def write_caught(self, caught: CaughtInstance, record_history: bool = False) -> Path:
        path = self.lock_path(caught.profile_name, caught.display_name)
        now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        payload = {
            **asdict(caught),
            "console_url": caught.console_url,
            "caught_at_utc": now_utc,
            "caught_at_local": timeutil.fmt_full(caught.caught_at or None),
        }
        tmp_path = path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp_path.replace(path)

        if record_history:
            try:
                with self.history_file.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return path

    def clear_lock(self, profile_name: str, display_name: str) -> bool:
        path = self.lock_path(profile_name, display_name)
        if path.is_file():
            path.unlink()
            return True
        return False

    def list_locks(self) -> List[Path]:
        return sorted(self.state_dir.glob("*.caught.lock"))
