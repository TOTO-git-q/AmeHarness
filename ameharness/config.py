"""Kit configuration and paths for the selected hub."""

import json
import os
import re
import tempfile
import time
from pathlib import Path

from .contracts import BoardError

ROOT = Path(__file__).resolve().parent.parent
KIT = ROOT / "kit"


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return default


def hub(hub_dir=None) -> Path:
    selected = hub_dir if hub_dir is not None else os.environ.get("HARNESS_HUB_DIR")
    if selected:
        return Path(selected).expanduser().resolve()
    pointer = os.environ.get("HARNESS_HUB_POINTER")
    if not pointer and os.name == "nt" and os.environ.get("APPDATA"):
        ame = Path(os.environ["APPDATA"]) / "AmeHarness" / "hub.json"
        legacy = Path(os.environ["APPDATA"]) / "HarnessBoard" / "hub.json"
        pointer = ame if ame.is_file() or not legacy.is_file() else legacy
    if pointer:
        try:
            value = read_json(pointer)
        except (OSError, ValueError):
            value = None
        selected = (value.get("hub_dir") or value.get("hubDir")) if isinstance(value, dict) else value
        if isinstance(selected, str) and selected.strip():
            path = Path(selected).expanduser()
            if path.is_absolute() and Path(path.anchor).exists():
                return path.resolve()
    location = Path(os.environ.get("HARNESS_HUB_LOCATION") or ROOT / "hub_location.json")
    selected = (read_json(location, {}) or {}).get("hub_dir")
    if selected and Path(Path(selected).absolute().anchor).exists():
        return Path(selected).expanduser().resolve()
    default = read_json(KIT / "adapters.json")["_kernel"]["default_hub"]
    return (Path.home() / default).resolve()


def path_component(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", value):
        raise BoardError("invalid path component")
    if value.endswith("."):
        raise BoardError("invalid path component")
    # Python 3.12 has no os.path.isreserved; enforce Windows device names on all platforms.
    stem = value.split(".", 1)[0].upper()
    if stem in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(r"(COM|LPT)[1-9]", stem):
        raise BoardError("invalid path component")
    return value


def session_dir(hub_dir, session_id) -> Path:
    return hub(hub_dir) / "sessions" / path_component(session_id)


def turn_dir(hub_dir, session_id, turn_id) -> Path:
    return session_dir(hub_dir, session_id) / "turns" / path_component(turn_id)


def merge_defaults(base, overrides):
    merged = dict(base)
    for key, value in overrides.items():
        if value is None:
            merged.pop(key, None)
        elif isinstance(value, dict):
            previous = merged.get(key)
            merged[key] = merge_defaults(previous if isinstance(previous, dict) else {}, value)
        else:
            merged[key] = value
    return merged


def load_defaults(hub_dir=None) -> dict:
    defaults = read_json(KIT / "defaults.json")
    overrides = read_json(hub(hub_dir) / "defaults.json", {}) or {}
    auto = overrides.get("auto")
    # Existing hub-level auto settings can omit the new confirmation opt-in.
    if isinstance(auto, dict) and "confirm_dispatch" not in auto and defaults.get("auto", {}).get("confirm_dispatch") is False:
        defaults["auto"].pop("confirm_dispatch")
    return merge_defaults(defaults, overrides)


def dflt(section, key=None, fallback=None, *, hub_dir=None):
    value = load_defaults(hub_dir).get(section, fallback)
    return value if key is None else value.get(key, fallback) if isinstance(value, dict) else fallback


def native_path(path, *, force=False) -> Path:
    """Give Windows file APIs an extended path when a hub path exceeds MAX_PATH."""
    path = Path(path)
    if os.name != "nt":
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith(("\\\\?\\", "\\\\.\\")) or not force and len(absolute) < 248:
        return path
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def atomic_write(path, data: bytes):
    """Stage bytes in the destination directory and publish with a single rename."""
    path = native_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = tempfile.NamedTemporaryFile(dir=path.parent, prefix=".harness-", suffix=".tmp", delete=False)
    try:
        with staging:
            staging.write(data)
        try:
            os.replace(staging.name, path)
        except PermissionError:
            policy = dflt("server")
            deadline = time.monotonic() + float(policy["hub_wait_sec"])
            interval = float(policy["hub_replace_retry_sec"])
            while (remaining := deadline - time.monotonic()) > 0:
                time.sleep(min(interval, remaining))
                if time.monotonic() >= deadline:
                    break
                try:
                    os.replace(staging.name, path)
                    return
                except PermissionError:
                    continue
            raise
    finally:
        Path(staging.name).unlink(missing_ok=True)
