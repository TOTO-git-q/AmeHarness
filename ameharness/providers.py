"""API provider credentials, base URLs, and connection testing (data-driven from adapter specs)."""

from contextlib import suppress
import json
import os
from pathlib import Path
import subprocess

from . import config
from .contracts import BoardError

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_WIRE_MODES = {"", "auto", "responses", "chat"}


def store_path(hub_dir=None) -> Path:
    return config.hub(hub_dir) / "api_keys.json"


def _read_store(hub_dir=None) -> dict:
    path = config.native_path(store_path(hub_dir))
    try:
        data = config.read_json(path, {})
    except (OSError, ValueError):
        data = {}
    providers = data.get("providers") if isinstance(data, dict) else {}
    if not isinstance(providers, dict):
        providers = {}
    return {"providers": {str(k): dict(v) for k, v in providers.items() if isinstance(v, dict)}}


def _write_store(hub_dir, data: dict) -> None:
    path = store_path(hub_dir)
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    config.atomic_write(path, payload)
    if os.name != "nt":
        with suppress(OSError):
            os.chmod(config.native_path(path), 0o600)


def mask_key(raw: str) -> str:
    val = str(raw or "").strip()
    if not val:
        return ""
    if len(val) <= 8:
        return "****"
    return f"{val[:4]}…{val[-4:]}"


def _redact(text, *secrets: str) -> str:
    s = str(text or "")
    for secret in secrets:
        sec = str(secret or "").strip()
        if sec and len(sec) >= 4:
            s = s.replace(sec, mask_key(sec))
    return s


def resolve_runtime(adapter_id: str, ad: dict, hub_dir=None, env=None) -> dict:
    spec = (ad or {}).get("api_provider") or {}
    stored = (_read_store(hub_dir).get("providers") or {}).get(adapter_id) or {}
    environ = os.environ if env is None else env
    env_keys = [str(k) for k in (spec.get("env_keys") or []) if str(k)]
    env_val = next((str(environ.get(k) or "").strip() for k in env_keys if str(environ.get(k) or "").strip()), "")
    stored_key = str(stored.get("api_key") or "").strip()
    if stored_key:
        api_key, source = stored_key, "store"
    elif env_val:
        api_key, source = env_val, "env"
    else:
        api_key, source = "", "none"

    default_base_url = str(spec.get("default_base_url") or "").strip().rstrip("/")
    base_url_env = str(spec.get("base_url_env") or "").strip()
    env_base = str(environ.get(base_url_env) or "").strip() if base_url_env else ""
    stored_base = str(stored.get("base_url") or "").strip()
    base_url = (stored_base or env_base or default_base_url).rstrip("/")
    wire_mode = str(stored.get("wire_mode") or spec.get("default_wire_mode") or "auto").strip() or "auto"
    return {
        "api_key": api_key,
        "base_url": base_url,
        "default_base_url": default_base_url,
        "wire_mode": wire_mode,
        "protocol": str(spec.get("protocol") or ""),
        "source": source,
        "has_stored_key": bool(stored_key),
        "env_present": bool(env_val),
    }


def is_configured(adapter_id: str, ad: dict, hub_dir=None) -> bool:
    return bool(resolve_runtime(adapter_id, ad, hub_dir=hub_dir)["api_key"])


def provider_public(adapter_id: str, ad: dict, hub_dir=None) -> dict:
    spec = (ad or {}).get("api_provider") or {}
    rt = resolve_runtime(adapter_id, ad, hub_dir=hub_dir)
    return {
        "id": adapter_id,
        "vendor": str(ad.get("vendor") or adapter_id),
        "label": str(ad.get("label") or adapter_id),
        "protocol": rt["protocol"],
        "configured": bool(rt["api_key"]),
        "source": rt["source"],
        "masked_key": mask_key(rt["api_key"]),
        "has_stored_key": rt["has_stored_key"],
        "env_present": rt["env_present"],
        "base_url": rt["base_url"],
        "default_base_url": rt["default_base_url"],
        "wire_mode": rt["wire_mode"],
        "supports_wire_mode": bool(spec.get("supports_wire_mode")),
        "env_keys": [str(k) for k in (spec.get("env_keys") or [])],
        "key_placeholder": str(spec.get("key_placeholder") or ""),
        "docs_hint": str(spec.get("docs_hint") or ""),
    }


def _require_api_adapter(hub_dir, adapter_id: str):
    from . import adapters

    ad = adapters.load_adapters(hub_dir).get(adapter_id)
    if not ad or not isinstance(ad.get("api_provider"), dict):
        raise BoardError(f"unknown API provider {adapter_id!r}", 404)
    return adapters, ad


def list_providers(hub_dir=None) -> list[dict]:
    from . import adapters

    out = []
    for key, ad in adapters.load_adapters(hub_dir).items():
        if isinstance(ad.get("api_provider"), dict):
            out.append(provider_public(key, ad, hub_dir=hub_dir))
    return out


def save_provider(hub_dir, adapter_id: str, body: dict) -> dict:
    if not isinstance(body, dict):
        raise BoardError("provider payload must be a JSON object", 400)
    adapters, ad = _require_api_adapter(hub_dir, adapter_id)
    data = _read_store(hub_dir)
    entry = dict((data.get("providers") or {}).get(adapter_id) or {})

    if "api_key" in body:
        key_val = "" if body["api_key"] is None else str(body["api_key"]).strip()
        if key_val:
            entry["api_key"] = key_val
        else:
            entry.pop("api_key", None)

    if "base_url" in body:
        url_val = "" if body["base_url"] is None else str(body["base_url"]).strip().rstrip("/")
        if url_val:
            low = url_val.lower()
            if not (low.startswith("http://") or low.startswith("https://")):
                raise BoardError("base_url must start with http:// or https://", 400)
            entry["base_url"] = url_val
        else:
            entry.pop("base_url", None)

    if "wire_mode" in body:
        mode = "" if body["wire_mode"] is None else str(body["wire_mode"]).strip().lower()
        if mode not in _WIRE_MODES:
            raise BoardError(f"invalid wire_mode {mode!r}", 400)
        if mode:
            entry["wire_mode"] = mode
        else:
            entry.pop("wire_mode", None)

    if entry:
        data["providers"][adapter_id] = entry
    else:
        data["providers"].pop(adapter_id, None)
    _write_store(hub_dir, data)
    adapters.invalidate_model_cache(adapter_id, hub_dir=hub_dir)
    return provider_public(adapter_id, ad, hub_dir=hub_dir)


def clear_provider(hub_dir, adapter_id: str) -> dict:
    adapters, ad = _require_api_adapter(hub_dir, adapter_id)
    data = _read_store(hub_dir)
    if adapter_id in data["providers"]:
        data["providers"].pop(adapter_id, None)
        _write_store(hub_dir, data)
    adapters.invalidate_model_cache(adapter_id, hub_dir=hub_dir)
    return provider_public(adapter_id, ad, hub_dir=hub_dir)


def test_provider(hub_dir, adapter_id: str, body: dict | None = None) -> dict:
    adapters, ad = _require_api_adapter(hub_dir, adapter_id)
    body = body if isinstance(body, dict) else {}

    override_key = str(body.get("api_key") or "").strip() if "api_key" in body else ""
    override_url = str(body.get("base_url") or "").strip().rstrip("/") if "base_url" in body else ""
    override_mode = str(body.get("wire_mode") or "").strip().lower() if "wire_mode" in body else ""
    if override_url and not (override_url.lower().startswith("http://") or override_url.lower().startswith("https://")):
        raise BoardError("base_url must start with http:// or https://", 400)
    if override_mode and override_mode not in _WIRE_MODES:
        raise BoardError(f"invalid wire_mode {override_mode!r}", 400)

    rt = resolve_runtime(adapter_id, ad, hub_dir=hub_dir)
    argv = [*adapters.resolve_exe(adapter_id, ad), "--provider", adapter_id, "--test-connection"]
    env = os.environ.copy()
    for k in ad.get("clear_env") or []:
        env.pop(k, None)
    env["HARNESS_HUB_DIR"] = str(config.hub(hub_dir))
    if override_key:
        env["HARNESS_API_TEST_KEY"] = override_key
    if "base_url" in body and override_url:
        env["HARNESS_API_TEST_BASE_URL"] = override_url
    if override_mode:
        env["HARNESS_API_TEST_WIRE_MODE"] = override_mode

    try:
        res = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            env=env,
            creationflags=_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return {
            "reachable": False,
            "latency_ms": None,
            "models": [],
            "model_count": 0,
            "error": "连接超时（15 秒内未收到响应）",
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "reachable": False,
            "latency_ms": None,
            "models": [],
            "model_count": 0,
            "error": _redact(exc, override_key, rt["api_key"]),
        }

    raw_out = (res.stdout or "").strip()
    parsed = None
    if raw_out:
        with suppress(ValueError, TypeError):
            parsed = json.loads(raw_out)
    if not isinstance(parsed, dict):
        err = _redact(res.stderr or raw_out or f"驱动退出码 {res.returncode}", override_key, rt["api_key"])
        return {
            "reachable": False,
            "latency_ms": None,
            "models": [],
            "model_count": 0,
            "error": err.strip()[:500],
        }

    models = [m for m in (parsed.get("models") or []) if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]]
    reachable = bool(parsed.get("reachable"))
    has_unsaved_override = bool(override_key or (override_url and override_url != rt["base_url"]))
    if reachable and models and (not has_unsaved_override or body.get("save_cache")):
        adapters.set_discovered_models(adapter_id, ad, models, hub_dir=hub_dir)

    return {
        "reachable": reachable,
        "latency_ms": parsed.get("latency_ms"),
        "models": models,
        "model_count": int(parsed.get("model_count") if parsed.get("model_count") is not None else len(models)),
        "message": _redact(parsed.get("message") or "", override_key, rt["api_key"]),
        "error": _redact(parsed.get("error") or "", override_key, rt["api_key"]),
    }
