from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from niksnaks_hosting.shared.remote.paths import is_remote

DEFAULT_PLAYIT_CONFIG = {
    "secret": "",
    "enabled": False,
    "setup_complete": False,
    "auto_start": True,
    "auto_install": True,
    "java_endpoint": "",
    "bedrock_endpoint": "",
    "voicechat_endpoint": "",
    "bedrock_port": 19132,
    "voicechat_port": 24454,
}

def playit_config_path(server_dir: Any) -> Path | None:
    """Where a server's tunnel settings are stored, or None for a server that cannot have any.

    The playit agent runs on this computer and forwards a port here, so it cannot reach a
    server on another machine. None also keeps a folder name on the host from being used as a
    path on this disk.
    """
    if is_remote(server_dir):
        return None
    return Path(server_dir) / ".niksnaks-hosting-playit.json"

# The runtime poll asks for this config every second for every running server, but the file
# only changes when its dialog saves it. Parsed configs are cached per path until the mtime
# changes, so most calls cost one stat.
_cache_lock = threading.Lock()
_config_cache: dict[str, tuple[int, dict]] = {}

def _normalized(data: dict) -> dict:
    cfg = dict(DEFAULT_PLAYIT_CONFIG)
    cfg.update(data)
    cfg["secret"] = str(cfg.get("secret", ""))
    cfg["enabled"] = bool(cfg.get("enabled", False))
    cfg["setup_complete"] = bool(cfg.get("setup_complete", False))
    cfg["auto_start"] = bool(cfg.get("auto_start", True))
    cfg["auto_install"] = bool(cfg.get("auto_install", True))
    cfg["java_endpoint"] = str(cfg.get("java_endpoint", "")).strip()
    cfg["bedrock_endpoint"] = str(cfg.get("bedrock_endpoint", "")).strip()
    cfg["voicechat_endpoint"] = str(cfg.get("voicechat_endpoint", "")).strip()
    try:
        cfg["bedrock_port"] = int(cfg.get("bedrock_port", 19132))
    except Exception:
        cfg["bedrock_port"] = 19132
    try:
        cfg["voicechat_port"] = int(cfg.get("voicechat_port", 24454))
    except Exception:
        cfg["voicechat_port"] = 24454
    return cfg

def load_playit_config(server_dir: Any) -> dict:
    path = playit_config_path(server_dir)
    if path is None:
        return dict(DEFAULT_PLAYIT_CONFIG)
    key = os.path.normcase(os.fspath(path))

    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        with _cache_lock:
            _config_cache.pop(key, None)
        return dict(DEFAULT_PLAYIT_CONFIG)

    with _cache_lock:
        cached = _config_cache.get(key)
        if cached and cached[0] == mtime_ns:
            # Callers may change what they get, so return a copy.
            return dict(cached[1])

    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return dict(DEFAULT_PLAYIT_CONFIG)

    if not isinstance(data, dict):
        return dict(DEFAULT_PLAYIT_CONFIG)

    cfg = _normalized(data)
    with _cache_lock:
        _config_cache[key] = (mtime_ns, dict(cfg))
    return cfg

def save_playit_config(server_dir: Any, config: dict) -> bool:
    path = playit_config_path(server_dir)
    if path is None:
        return False
    payload = _normalized(config or {})
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        # Removed from the cache and not updated, so the next load reads and checks the file
        # again. On a filesystem with a coarse mtime, a second write in the same moment could
        # otherwise return old data.
        with _cache_lock:
            _config_cache.pop(os.path.normcase(os.fspath(path)), None)
        return True
    except Exception:
        return False
