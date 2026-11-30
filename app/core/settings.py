"""User settings and data locations. Nothing here is machine specific.

Portable mode: when a file named ``portable.flag`` sits next to the executable, all user
data lives in ``<app folder>/data`` so the folder can be carried to another computer.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from app import APP_NAME
from app.utilities.tools import app_root

DEFAULTS: dict[str, Any] = {
    "theme": "dark",
    "output_mode": "alongside",          # alongside | directory
    "output_dir": "",
    "preserve_structure": True,
    "suffix": "_clean",
    "prefix": "",
    "overwrite_original": False,
    "backup_on_overwrite": True,
    "preserve_fs_times": False,
    "custom_fs_time": "",
    "ffmpeg_dir": "",                    # "" = automatic (bundled default); otherwise a folder with ffmpeg + ffprobe
    "allow_remux": False,
    "full_decode_check": True,
    "compact_tracks": True,
    "decode_check_limit_mb": 300,
    "keep_failed_output": False,
    "workers": 2,
    "scan_subfolders": True,
    "default_preset": "Full Deep Clean",
    "history_store_paths": True,
    "recent_files": [],
}


def data_dir() -> Path:
    env = os.environ.get("METAFORGE_DATA")
    if env:
        p = Path(env)
    elif (app_root() / "portable.flag").exists():
        p = app_root() / "data"
    else:
        base = os.environ.get("APPDATA") or str(Path.home() / ".config")
        p = Path(base) / APP_NAME
    p.mkdir(parents=True, exist_ok=True)
    return p


class Settings:
    def __init__(self):
        self.path = data_dir() / "settings.json"
        self.values = dict(DEFAULTS)
        self.load()

    def load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.values.update({k: v for k, v in data.items() if k in DEFAULTS})
        except (OSError, json.JSONDecodeError):
            pass

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.values, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def get(self, key: str) -> Any:
        return self.values.get(key, DEFAULTS.get(key))

    def set(self, key: str, value: Any) -> None:
        self.values[key] = value
        self.save()

    def add_recent(self, path: str) -> None:
        rec = [p for p in self.values.get("recent_files", []) if p != path]
        rec.insert(0, path)
        self.values["recent_files"] = rec[:20]
        self.save()
