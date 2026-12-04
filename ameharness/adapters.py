"""Adapter configuration, stream events, CLI capabilities and quota observations."""

from contextlib import closing, suppress
import glob
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat as _stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

from . import store
from .config import ROOT, atomic_write, dflt, hub, native_path, read_json
from .contracts import BoardError, now_iso

IS_WIN = os.name == "nt"


def load_adapters(hub_dir=None) -> dict:
    base = read_json(ROOT / 'kit' / 'adapters.json', {}) or {}
    over = read_json(hub(hub_dir) / 'adapters.json', {}) or {}
    out = {k: dict(v) for k, v in base.items() if not k.startswith('_') and isinstance(v, dict)}
    for k, v in over.items():
        if k.startswith('_') or not isinstance(v, dict):
            continue
        out[k] = {**out.get(k, {}), **v}
        for key, value in v.items():
            if value is None:
                out[k].pop(key, None)
    return out


_MODEL_DISCOVER_TTL = 60.0
_CLI_MODEL_DISCOVER_TTL = 600.0
_CLI_MODEL_DISCOVER_KINDS = ('cli-json', 'cli-tsv', 'cli-lines')
_MODEL_DISCOVER_CACHE: dict = {}
_MODEL_DISCOVER_LOCK = threading.Lock()
_MODEL_DISCOVER_READY = threading.Condition(_MODEL_DISCOVER_LOCK)
_MODEL_DISCOVER_INFLIGHT: set = set()
_MODEL_DISK_CACHE_LOCK = threading.Lock()


def _model_cache_key(name: str, ad: dict, spec: dict, hub_dir=None) -> tuple:
    source = str(hub(hub_dir)) if spec.get('hub_scoped') else name
    return (source, json.dumps({'exe': ad.get('exe'), 'spec': spec}, sort_keys=True),
            tuple(sorted(ad.get('clear_env') or [])))


def _disk_cache_path(hub_dir) -> Path | None:
    try:
        return hub(hub_dir) / 'adapter_models_cache.json'
    except (OSError, RuntimeError, ValueError):
        return None


def _read_disk_model_cache(hub_dir, key_str) -> tuple[float, list] | None:
    path = _disk_cache_path(hub_dir)
    if path is None:
        return None
    try:
        data = read_json(native_path(path))
    except (OSError, ValueError):
        return None
    entry = data.get(key_str) if isinstance(data, dict) else None
    if isinstance(entry, dict):
        saved, items = entry.get('saved'), entry.get('items')
        if (type(saved) in (float, int) and 0 < saved < math.inf and isinstance(items, list) and items
                and all(isinstance(m, dict) and isinstance(m.get('id'), str) and m['id'] for m in items)):
            return float(saved), items
    return None


def _write_disk_model_cache(hub_dir, key_str, items):
    path = _disk_cache_path(hub_dir)
    if path is None:
        return
    with _MODEL_DISK_CACHE_LOCK:
        try:
            data = read_json(native_path(path))
        except ValueError:
            data = None
        except OSError:
            return
        if not isinstance(data, dict):
            data = {}
        data[key_str] = {'saved': time.time(), 'items': items}
        try:
            atomic_write(path, json.dumps(data).encode('utf-8'))
        except (OSError, ValueError):
            pass


def invalidate_model_cache(name: str | None = None, hub_dir=None):
    with _MODEL_DISCOVER_LOCK:
        if name is None:
            _MODEL_DISCOVER_CACHE.clear()
        else:
            for key in [k for k in _MODEL_DISCOVER_CACHE if k[0] == name]:
                _MODEL_DISCOVER_CACHE.pop(key, None)
    path = _disk_cache_path(hub_dir)
    if path is None:
        return
    with _MODEL_DISK_CACHE_LOCK:
        if name is None:
            with suppress(OSError):
                native_path(path).unlink(missing_ok=True)
            return
        try:
            data = read_json(native_path(path))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        ad = load_adapters(hub_dir).get(name) or {}
        spec = ad.get('model_discovery')
        if isinstance(spec, dict):
            key_str = hashlib.sha256(json.dumps(_model_cache_key(name, ad, spec, hub_dir)).encode('utf-8')).hexdigest()
            if data.pop(key_str, None) is not None:
                try:
                    atomic_write(path, json.dumps(data).encode('utf-8'))
                except (OSError, ValueError):
                    pass


def set_discovered_models(name: str, ad: dict, items: list, hub_dir=None):
    spec = (ad or {}).get('model_discovery')
    if not isinstance(spec, dict) or not isinstance(items, list) or not items:
        return
    clean = [dict(m) for m in items if isinstance(m, dict) and isinstance(m.get('id'), str) and m['id']]
    if not clean:
        return
    cache_key = _model_cache_key(name, ad, spec, hub_dir)
    with _MODEL_DISCOVER_LOCK:
        _MODEL_DISCOVER_CACHE[cache_key] = (time.monotonic(), clean)
    kind = str(spec.get('kind') or '').strip()
    if kind in _CLI_MODEL_DISCOVER_KINDS:
        key_str = hashlib.sha256(json.dumps(cache_key).encode('utf-8')).hexdigest()
        _write_disk_model_cache(hub_dir, key_str, clean)


def _dot_get(obj, path: str):
    cur = obj
    for part in str(path or '').split('.'):
        if not part:
            continue
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _extract_catalog_items(raw_items, spec: dict) -> list:
    if not isinstance(raw_items, list):
        return []
    exclude = spec.get('exclude') or {}
    fields = spec.get('fields') or {}
    id_key = fields.get('id', 'id')
    eff_item_key = fields.get('efforts_item_key')
    out, seen = [], set()
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        if any((_dot_get(raw, ek) in ev if isinstance(ev, list) else _dot_get(raw, ek) == ev)
               for ek, ev in exclude.items()):
            continue
        mid = _dot_get(raw, id_key)
        if not mid:
            continue
        mid = str(mid).strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        item: dict = {'id': mid}
        for target_key in ('label', 'desc', 'default_effort'):
            src_key = fields.get(target_key)
            if src_key:
                val = _dot_get(raw, src_key)
                if val not in (None, ''):
                    item[target_key] = str(val).strip()
        for target_key in ('ctx_window', 'max_output'):
            if source_key := fields.get(target_key):
                value = _dot_get(raw, source_key)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < math.inf:
                    item[target_key] = int(value)
        if 'efforts' in fields:
            eff_raw = _dot_get(raw, fields['efforts']) if fields['efforts'] else None
            effs = []
            if isinstance(eff_raw, list):
                for x in eff_raw:
                    v = _dot_get(x, eff_item_key) if (eff_item_key and isinstance(x, dict)) else x
                    if v not in (None, ''):
                        s = str(v).strip()
                        if s and s not in effs:
                            effs.append(s)
            item['efforts'] = effs
        out.append(item)
    return out


def _run_discover_cli(name: str, ad: dict, spec: dict, *, hub_dir=None) -> str:
    argv = resolve_exe(name, ad) + [str(x) for x in (spec.get('args') or [])]
    env = os.environ.copy()
    for k in ad.get('clear_env') or []:
        env.pop(k, None)
    if hub_dir is not None or spec.get('hub_scoped'):
        env['HARNESS_HUB_DIR'] = str(hub(hub_dir))
    kw = {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)} if IS_WIN else {}
    res = subprocess.run(argv, capture_output=True, text=True, encoding='utf-8', errors='replace',
                         timeout=float(spec.get('timeout_sec') or 10), env=env, **kw)
    return res.stdout if res.returncode == 0 else ''


def _group_by_effort_suffix(items: list, spec: dict) -> list:
    pat = spec.get('effort_suffix_regex')
    if not pat:
        return items
    eff_re = re.compile(str(pat), re.I)
    lbl_pat = spec.get('label_suffix_regex')
    lbl_re = re.compile(str(lbl_pat), re.I) if lbl_pat else None
    out, groups = [], {}
    for item in items:
        mid = item['id']
        m = eff_re.search(mid)
        if not m:
            standalone = dict(item)
            standalone['efforts'] = []
            out.append(standalone)
            continue
        tier = m.group(1).lower()
        base_id = mid[:m.start()]
        raw_lbl = item.get('label') or ''
        base_lbl = lbl_re.sub('', raw_lbl).strip() if (raw_lbl and lbl_re) else (raw_lbl or base_id)
        grp = groups.get(base_id)
        if grp is None:
            grp = {'id': mid, 'base_id': base_id, 'label': base_lbl, 'efforts': [],
                   'effort_models': {}, 'default_effort': tier}
            for k in ('desc', 'ctx_window'):
                if item.get(k):
                    grp[k] = item[k]
            groups[base_id] = grp
            out.append(grp)
        grp['effort_models'][tier] = mid
        if tier not in grp['efforts']:
            grp['efforts'].append(tier)
    rank = {tier: i for i, tier in enumerate(spec.get('tier_order') or [])}
    for grp in groups.values():
        grp['efforts'].sort(key=lambda tier: (rank.get(tier, len(rank)), tier))
    return out


def _collect_models(name, ad, spec, kind, *, hub_dir=None) -> list:
    items: list = []
    try:
        if kind == 'json-file':
            candidates = []
            for pat in spec.get('paths') or []:
                expanded = os.path.expandvars(os.path.expanduser(str(pat)))
                for match in glob.glob(expanded):
                    p = Path(match)
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    if _stat.S_ISREG(st.st_mode):
                        candidates.append((st.st_mtime, p))
            candidates.sort(key=lambda candidate: candidate[0], reverse=True)
            for _, p in candidates:
                try:
                    data = read_json(p)
                    raw_items = _dot_get(data, spec['items_path']) if spec.get('items_path') else data
                    items = _extract_catalog_items(raw_items, spec)
                    if spec.get('aliases_path'):
                        aliases = _object(_dot_get(data, spec['aliases_path']))
                        for item in items:
                            names = [alias for alias, target in aliases.items()
                                     if _object(target).get('default') == item['id']]
                            if names:
                                item['aliases'] = names
                except (OSError, ValueError, BoardError):
                    continue
                if items:
                    break
        elif kind == 'cli-json':
            raw = _run_discover_cli(name, ad, spec, hub_dir=hub_dir)
            data = json.loads(raw) if raw.strip() else None
            if data is not None:
                raw_items = _dot_get(data, spec['items_path']) if spec.get('items_path') else data
                items = _extract_catalog_items(raw_items, spec)
        elif kind in ('cli-tsv', 'cli-lines'):
            raw = _run_discover_cli(name, ad, spec, hub_dir=hub_dir)
            skip_re = re.compile(spec['skip_regex']) if spec.get('skip_regex') else None
            seen = set()
            for line in raw.splitlines():
                s = line.strip()
                if not s or (skip_re and skip_re.search(s)):
                    continue
                if kind == 'cli-tsv' and '\t' in s:
                    parts = line.split('\t', 2)
                    mid = parts[0].strip()
                    lbl = parts[1].strip() if len(parts) > 1 else ''
                    desc = parts[2].strip() if len(parts) > 2 else ''
                else:
                    mid, lbl, desc = s.split()[0] if kind == 'cli-tsv' else s, '', ''
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                entry: dict = {'id': mid}
                if lbl:
                    entry['label'] = lbl
                if desc:
                    entry['desc'] = desc
                items.append(entry)
        if items and spec.get('effort_suffix_regex'):
            items = _group_by_effort_suffix(items, spec)
        if spec.get('inherit_efforts'):
            for item in items:
                item.setdefault('efforts', list(ad.get('efforts') or []))
    except (OSError, ValueError, subprocess.SubprocessError, BoardError):
        items = []
    return items


def _refresh_model_cache(name, ad, spec, kind, cache_key, key_str=None, hub_dir=None) -> list:
    try:
        items = _collect_models(name, ad, spec, kind, hub_dir=hub_dir)
        with _MODEL_DISCOVER_LOCK:
            cached = _MODEL_DISCOVER_CACHE.get(cache_key)
            if not items and cached:
                return [dict(m) for m in cached[1]]
            _MODEL_DISCOVER_CACHE[cache_key] = (time.monotonic(), items)
        if key_str is not None and items:
            _write_disk_model_cache(hub_dir, key_str, items)
        return [dict(m) for m in items]
    finally:
        if key_str is not None:
            with _MODEL_DISCOVER_READY:
                _MODEL_DISCOVER_INFLIGHT.remove(cache_key)
                _MODEL_DISCOVER_READY.notify_all()


def _discover_cli_non_blocking(name, ad, spec, kind, cache_key, key_str, hub_dir) -> list:
    with _MODEL_DISCOVER_LOCK:
        hit = _MODEL_DISCOVER_CACHE.get(cache_key)
        if hit and time.monotonic() - hit[0] < _CLI_MODEL_DISCOVER_TTL:
            return [dict(m) for m in hit[1]]
    disk_hit = _read_disk_model_cache(hub_dir, key_str) if hit is None else None
    with _MODEL_DISCOVER_LOCK:
        hit = _MODEL_DISCOVER_CACHE.get(cache_key)
        now = time.monotonic()
        if hit is None and disk_hit:
            saved, items = disk_hit
            age = max(0.0, time.time() - saved)
            hit = _MODEL_DISCOVER_CACHE[cache_key] = (now - age, items)
        if (hit is None or now - hit[0] >= _CLI_MODEL_DISCOVER_TTL) and cache_key not in _MODEL_DISCOVER_INFLIGHT:
            _MODEL_DISCOVER_INFLIGHT.add(cache_key)
            worker = threading.Thread(target=_refresh_model_cache,
                                      args=(name, ad, spec, kind, cache_key, key_str, hub_dir), daemon=True)
            try:
                worker.start()
            except RuntimeError:
                _MODEL_DISCOVER_INFLIGHT.remove(cache_key)
        return [dict(m) for m in hit[1]] if hit else []


def discover_models(name: str, ad: dict, refresh: bool = False, *, non_blocking: bool = False, hub_dir=None) -> list:
    spec = ad.get('model_discovery')
    if not isinstance(spec, dict):
        return []
    cache_key = _model_cache_key(name, ad, spec, hub_dir)
    kind = str(spec.get('kind') or '').strip()
    if kind not in _CLI_MODEL_DISCOVER_KINDS:
        with _MODEL_DISCOVER_LOCK:
            hit = _MODEL_DISCOVER_CACHE.get(cache_key)
            if not refresh and hit and time.monotonic() - hit[0] < _MODEL_DISCOVER_TTL:
                return [dict(m) for m in hit[1]]
        return _refresh_model_cache(name, ad, spec, kind, cache_key)

    key_str = hashlib.sha256(json.dumps(cache_key).encode('utf-8')).hexdigest()
    if non_blocking and not refresh:
        return _discover_cli_non_blocking(name, ad, spec, kind, cache_key, key_str, hub_dir)
    with _MODEL_DISCOVER_READY:
        while True:
            hit = _MODEL_DISCOVER_CACHE.get(cache_key)
            if not refresh and hit and time.monotonic() - hit[0] < _CLI_MODEL_DISCOVER_TTL:
                return [dict(m) for m in hit[1]]
            if cache_key not in _MODEL_DISCOVER_INFLIGHT:
                _MODEL_DISCOVER_INFLIGHT.add(cache_key)
                break
            _MODEL_DISCOVER_READY.wait()
    return _refresh_model_cache(name, ad, spec, kind, cache_key, key_str, hub_dir)


def is_discovering(name: str, ad: dict, *, hub_dir=None) -> bool:
    spec = ad.get('model_discovery')
    if not isinstance(spec, dict):
        return False
    cache_key = _model_cache_key(name, ad, spec, hub_dir)
    with _MODEL_DISCOVER_LOCK:
        return cache_key in _MODEL_DISCOVER_INFLIGHT


def _positive_int(value):
    return value if type(value) is int and value > 0 else None


def effective_ctx_window(ad, model=None, observed=None) -> int | None:
    """Resolve the context window from runtime telemetry, the selected model, or the adapter default."""
    if window := _positive_int(observed):
        return window
    ad = ad or {}
    model = model or ad.get('default_model')
    if model:
        name = ad.get('parser') or ad.get('label') or ''
        spec = ad.get('model_discovery') or {}
        if spec.get('hub_scoped'):
            # A context-size lookup must not open the browser. Use the picker cache if populated.
            key = _model_cache_key(name, ad, spec)
            with _MODEL_DISCOVER_LOCK:
                cached = _MODEL_DISCOVER_CACHE.get(key)
            if not cached:
                key_str = hashlib.sha256(json.dumps(key).encode('utf-8')).hexdigest()
                cached = _read_disk_model_cache(None, key_str)
            items = cached[1] if cached else []
        else:
            items = discover_models(name, ad)
        for catalog in (items, ad.get('model_catalog') or []):
            for item in catalog:
                if (model in (item.get('id'), item.get('base_id'))
                        or model in (item.get('aliases') or [])
                        or model in (item.get('effort_models') or {}).values()):
                    if window := _positive_int(item.get('ctx_window')):
                        return window
    return _positive_int(ad.get('ctx_window'))


def adapters_public(refresh: bool = False, *, hub_dir=None, non_blocking: bool = False) -> dict:
    """What a UI may know about each harness: enough to label seats and offer (never enforce) input hints."""
    fields = ('vendor', 'label', 'parser', 'handle', 'models', 'model_catalog', 'efforts',
              'ctx_window', 'default_access', 'access_meta', 'dispatch', 'seat_presets', 'capabilities')
    out = {}
    channels = dflt('picker', 'channels', [], hub_dir=hub_dir)
    for k, v in load_adapters(hub_dir).items():
        entry = {**{f: v.get(f) for f in fields if v.get(f) is not None}, 'access': sorted((v.get('access') or {}))}
        # which row of the picker it sits under (kit: picker.channels), decided by what the harness is
        is_a = {'browser': bool((v.get('capabilities') or {}).get('browser')), 'api': isinstance(v.get('api_provider'), dict)}
        channel = next((c for c in channels if is_a.get(c.get('when'))), None) or next((c for c in channels if not c.get('when')), None)
        if channel:
            entry['channel'] = {key: channel[key] for key in ('id', 'label', 'group', 'hidden') if key in channel}
        if 'cache_ttl_sec' in v:
            entry['cache_ttl_sec'] = v['cache_ttl_sec']
        # whether this machine has the CLI at all (the picker greys out the missing ones); its path stays private
        try:
            entry['available'] = bool(resolve_exe(k, v))
        except BoardError:
            entry['available'] = False
        api_spec = v.get('api_provider')
        api_configured = True
        if isinstance(api_spec, dict):
            from . import providers
            api_auth = providers.provider_public(k, v, hub_dir=hub_dir)
            entry['api_auth'] = api_auth
            api_configured = bool(api_auth.get('configured'))
        if isinstance(v.get('model_discovery'), dict) and (not isinstance(api_spec, dict) or api_configured):
            found = discover_models(k, v, refresh=refresh, non_blocking=non_blocking, hub_dir=hub_dir)
            if non_blocking and is_discovering(k, v, hub_dir=hub_dir):
                entry['discovering'] = True
            if found:
                entry['model_catalog'] = found
                entry['models'] = [m['id'] for m in found]
                if 'efforts' not in entry:
                    seen_eff = []
                    for m in found:
                        for ef in m.get('efforts') or []:
                            if ef not in seen_eff:
                                seen_eff.append(ef)
                    entry['efforts'] = seen_eff
        out[k] = entry
    return out


def seat_access(ad, requested=None, *, legacy=False):
    levels = ad.get('access') or {}
    if requested in levels or not levels:
        return requested
    if requested is not None:
        # Old seats inherited the global writer default even on read-only adapters.
        if not (legacy and requested == 'write' and all(x.get('lock') == 'shared' for x in levels.values())):
            raise BoardError(f'unsupported access {requested!r}; available: {", ".join(levels)}')
    return next(k for k in (ad.get('default_access'), dflt('seat', 'access'), *levels) if k in levels)


def access_spec(ad, seat) -> dict:
    return (ad.get('access') or {}).get(seat_access(ad, seat.get('access'), legacy=True)) or {}


def seat_args(ad, seat):
    profile = (ad.get('seat_presets') or {}).get(seat.get('preset')) or {}
    return [*(profile.get('args') or []), *(seat.get('extra_args') or [])]


def needs_ws_lock(ad, seat) -> bool:
    try:
        access = seat_access(ad, seat.get('access'), legacy=True)
        capabilities = ((ad.get('dispatch') or {}).get('access') or {}).get(access) or ()
        return bool({'local-write', 'local-shell'}.intersection(capabilities)) or access_spec(ad, seat).get('lock') != 'shared'
    except BoardError:
        return True  # old invalid seats stay inspectable; starting one reports the configuration error


def get_adapter(name, hub_dir=None) -> dict:
    ad = load_adapters(hub_dir).get(name)
    if not ad:
        raise BoardError(f'no adapter for harness {name!r} (kit/adapters.json or HUB/adapters.json)')
    return ad


def resolve_exe(name, ad) -> list:
    """{python} = the interpreter running this kernel, {root} = the folder it was installed in: what an adapter whose
    "CLI" is a driver shipped with Harness (drivers/) needs, also on a machine with no Python of its own."""
    own = {'python': sys.executable, 'root': str(ROOT)}
    for cand in ad.get('exe') or []:
        argv = [os.path.expandvars(os.path.expanduser(_PH.sub(lambda m: own.get(m.group(1), m.group(0)), x)))
                for x in ([cand] if isinstance(cand, str) else cand)]
        if not argv:
            continue
        first = argv[0] if os.path.isfile(argv[0]) else shutil.which(argv[0])
        if not first:
            continue
        if any(('/' in x or '\\' in x) and not os.path.exists(x) for x in argv[1:]):
            continue
        return [first] + argv[1:]
    raise BoardError(f'executable for harness {name!r} not found (adapter "exe")', 500)


_PH = re.compile(r'\{(\w+)\}')


def expand_args(tpl, vars_: dict) -> list:
    """Template items are strings or groups (lists); a bare string is a group of one.  A group that references a
    list-valued variable repeats once per element (an empty list drops it): that is how {add_dir} {image}
    {image_dir} work, and why a bare "{access_args}" / "{extra_args}" splices its list.  A group whose scalar
    placeholder is empty is dropped.  Unknown names stay literal.  access_args/extra_args not placed by the
    template are appended at the end."""
    def fill(s, v):
        return _PH.sub(lambda m: str(v[m.group(1)]) if m.group(1) in v and v[m.group(1)] is not None
                       else m.group(0), s)

    out = []
    for item in tpl or []:
        group = [str(x) for x in (item if isinstance(item, list) else [item])]
        names = [n for x in group for n in _PH.findall(x) if n in vars_]
        lists = list(dict.fromkeys(n for n in names if isinstance(vars_[n], (list, tuple))))
        scalars = [n for n in names if n not in lists]
        if any(vars_[n] in (None, '') for n in scalars):
            continue
        if not lists:
            out += [fill(x, vars_) for x in group]
            continue
        for i in range(min(len(vars_[n]) for n in lists)):  # several list names in one group advance together
            v = {**vars_, **{n: vars_[n][i] for n in lists}}
            out += [fill(x, v) for x in group]
    for splice in ('access_args', 'extra_args'):  # not placed by the template: append
        if not any('{' + splice + '}' in json.dumps(i) for i in tpl or []):
            out += [str(x) for x in vars_.get(splice) or []]
    return out


def session_log_path(ad, handle):
    """The CLI's own record of a conversation (adapter `session_log.glob`, `{handle}` filled in), newest match."""
    spec = (ad or {}).get('session_log') or {}
    if not spec or not handle:
        return None
    for pat in spec.get('glob') or []:
        pat = os.path.expanduser(os.path.expandvars(str(pat).replace('{handle}', str(handle))))
        hits = glob.glob(pat, recursive=True)
        if hits:
            return max(hits, key=lambda p: os.path.getmtime(p))
    return None


def _dig(obj, path):
    for k in path or []:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(k)
    return obj


def read_session_log(ad, handle) -> dict:
    """Summarize the native session log for a lease handle."""
    spec = (ad or {}).get('session_log') or {}
    out = {'ctx': None, 'window': None, 'compacted': False,
           'last_call_ts': None, 'first_call_hit_ratio': None}
    records, counts = {}, []
    marks = (spec.get('compacted') or {}).items()
    try:
        path = handle if isinstance(handle, os.PathLike) else session_log_path(ad, handle)
        if path is None:
            return out
        for row in _session_log_rows(path):
            body = _object(row.get('payload')) or row
            info = _object(body.get('info')) or body
            kind = body.get('type') if row.get('type') == 'event_msg' else row.get('type')
            if kind in ('compacted', 'context_compacted') or (
                    marks and all(_dig(row, key.split('.')) == val for key, val in marks)):
                out['compacted'] = True
            window = _dig(row, spec.get('window')) or info.get('model_context_window') or body.get('model_context_window')
            if window := _positive_int(window):
                out['window'] = window
            ts = row.get('timestamp')
            if kind == 'token_usage_record':
                usage = _object(body.get('usage'))
                if usage:
                    response_id = body.get('response_id') or row.get('response_id')
                    records.setdefault(response_id or object(), (ts, usage))
            elif kind == 'token_count':
                usage = _object(info.get('last_token_usage'))
                if usage:
                    counts.append((ts, usage))
            ctx = _dig(row, spec.get('ctx'))
            if type(ctx) is int and ctx >= 0:
                out['ctx'] = ctx
            # the CLI's own account of how much of its allowance is used, where its record carries one
            quota = _dig(row, (spec.get('quota') or {}).get('path'))
            if spec.get('quota') and isinstance(quota, dict):
                out['quota'] = quota
    except OSError:
        return out
    # token_count also carries the context window but repeats token_usage_record on modern Codex rollouts.
    calls = list(records.values()) if records else counts
    if calls:
        for ts, usage in calls:
            ctx = usage.get('input_tokens')
            if type(ctx) is int and ctx >= 0:
                out['ctx'] = ctx
            if isinstance(ts, str) and ts:
                out['last_call_ts'] = ts
        first = calls[0][1]
        total, cached = _positive_int(first.get('input_tokens')), first.get('cached_input_tokens')
        if total and type(cached) is int and 0 <= cached <= total:
            out['first_call_hit_ratio'] = cached / total
    return out


def resume_switches_handle(ad) -> bool:
    return '{new_handle}' in json.dumps(ad.get('resume') or [])


def stdin_payload(ad, prompt: str) -> bytes:
    wrap = ad.get('stdin_json')
    if wrap is None:
        return prompt.encode('utf-8')

    def sub(o):
        if isinstance(o, str):
            return prompt if o == '{prompt}' else o
        if isinstance(o, list):
            return [sub(x) for x in o]
        if isinstance(o, dict):
            return {k: sub(v) for k, v in o.items()}
        return o
    return (json.dumps(sub(wrap), ensure_ascii=False) + '\n').encode('utf-8')


# ----------------------------------------------------------------------------------------------------------------------
# stream dialect parsers -> normalized events (ev, text, data).
# Kernel-internal evs: handle, final, error, compact.  Public evs: thinking text tool tool_end file usage.
# A parser is constructed with the adapter (dict) so dialect details that are policy (file_tools) stay data.


def _u(input_=0, cache_read=0, cache_write=0, output=0, scope='turn', **extra):
    d = {'input': int(input_ or 0), 'cache_read': int(cache_read or 0), 'cache_write': int(cache_write or 0),
         'output': int(output or 0), 'scope': scope}
    d.update(extra)
    return d


class TextParser:
    json_lines = False

    def __init__(self, ad=None):
        self.lines = []

    def feed_line(self, line):
        self.lines.append(line)
        return [('text', line, {'line': True})]

    def finish(self):
        return [('final', '\n'.join(self.lines).strip('\n'), {})]


class _JsonParser:
    json_lines = True

    def feed_line(self, line):
        if not line.strip():
            return []
        try:
            ev = json.loads(line)
        except ValueError:
            return [('text', line, {'raw': True})]
        return self.feed(ev) if isinstance(ev, dict) else []

    def finish(self):
        return []


class MessageStream(_JsonParser):
    def __init__(self, ad=None):
        self.tools = {}
        self.file_tools = set((ad or {}).get('file_tools') or [])
        self._streamed = {}   # (stream index, kind) -> text streamed so far for that block of the current message
        # Background work the CLI still has open: the tasks it started in the background and has not reported over,
        # and the count its own list last gave. A result that arrives while either is non-zero ends one loop of the
        # main agent, not the turn: the CLI runs the agent again when that work reports back.
        self.background, self.listed, self.spoke = set(), 0, False

    def _take_streamed(self, kind, text):
        """True when this block of an assistant payload was already shown as deltas. Matched by kind and text, not
        by index: the CLI sends each finished block as its own payload numbered from 0, while the stream numbers the
        blocks within the whole message (a thinking block first puts the text at 1), so index matching repeated the
        whole reply in the live view."""
        for k in [k for k in self._streamed if k[1] == kind]:
            if self._streamed[k].strip() == (text or '').strip():
                del self._streamed[k]
                return True
        return False

    def feed(self, ev):
        t, out = ev.get('type'), []
        parent = ev.get('parent_tool_use_id')
        if t == 'system':
            if ev.get('subtype') == 'init' and ev.get('session_id'):
                out.append(('handle', ev['session_id'], {}))
            elif ev.get('subtype') == 'compact_boundary':
                out.append(('compact', '', ev.get('compact_metadata') or {}))
            elif ev.get('subtype') == 'task_started' and ev.get('is_backgrounded'):
                self.background.add(ev.get('task_id'))
            elif ev.get('subtype') in ('task_notification', 'task_updated'):
                if (ev.get('status') or (ev.get('patch') or {}).get('status')) in ('completed', 'failed', 'stopped', 'killed'):
                    self.background.discard(ev.get('task_id'))
            elif ev.get('subtype') == 'background_tasks_changed':
                self.listed = len(ev.get('tasks') or [])
        elif t == 'stream_event':
            body = ev.get('event') or {}
            event = body.get('type')
            block, kind = {}, None
            if event == 'message_start':
                self._streamed.clear()
            elif event == 'content_block_start':
                block = body.get('content_block') or {}
                kind = block.get('type')
            elif event == 'content_block_delta':
                delta = body.get('delta') or {}
                if delta.get('type') in ('text_delta', 'thinking_delta'):
                    block, kind = delta, delta['type'].removesuffix('_delta')
            # A block stop leaves the streamed text recorded until the assistant payload for it arrives.
            if kind in ('text', 'thinking') and block.get(kind):
                out.append((kind, block[kind], {'delta': True}))
                key = (body.get('index'), kind)
                self._streamed[key] = self._streamed.get(key, '') + block[kind]
        elif t == 'assistant':
            msg = ev.get('message') or {}
            self.spoke |= not parent
            for b in msg.get('content') or []:
                bt = b.get('type')
                if bt in ('text', 'thinking'):
                    if not self._take_streamed(bt, b.get(bt, '')):
                        out.append((bt, b.get(bt, ''), {}))
                elif bt == 'tool_use':
                    name, inp = b.get('name', ''), b.get('input') or {}
                    target = inp.get('file_path') or inp.get('notebook_path') or ''
                    detail = target or inp.get('command') or inp.get('pattern') or inp.get('path') or ''
                    tool_id = b.get('id')
                    self.tools[tool_id] = (name, target)
                    out.append(('tool', f'{name} {detail}'.strip(), {'tool': name, 'id': tool_id}))
                    if tool_id and name in ('Agent', 'Task'):
                        out.append(self._subagent(ev, tool_id, 'start', inp.get('description') or name))
                    if name in ('TodoWrite', 'TaskCreate', 'TaskUpdate'):
                        steps = inp.get('todos') if name == 'TodoWrite' else [inp]
                        if isinstance(steps, list):
                            out.append(('plan_update', '', {'steps': steps, 'tool': name}))
            self._streamed.clear()
            u = msg.get('usage')
            if isinstance(u, dict):
                # A sub-agent has its own conversation. Only main message IDs represent calls on this turn.
                call = self._usage(u, 'call', side=True if parent else None)
                if u and not parent and msg.get('id'):
                    creation = u.get('cache_creation') or {}
                    call['record'] = {
                        'response_id': msg['id'], 'model': msg.get('model'),
                        'input_tokens': call['input'], 'cache_read_tokens': call['cache_read'],
                        'cache_write_5m_tokens': int(creation.get('ephemeral_5m_input_tokens') or 0),
                        'cache_write_1h_tokens': int(creation.get('ephemeral_1h_input_tokens') or 0),
                        'output_tokens': call['output'],
                    }
                out.append(('usage', '', call))
        elif t == 'user':
            content = (ev.get('message') or {}).get('content')
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get('type') == 'tool_result':
                    tool_id = b.get('tool_use_id')
                    name, target = self.tools.pop(tool_id, ('', ''))
                    err = bool(b.get('is_error'))
                    out.append(('tool_end', name + (' error' if err else ' ok'),
                                {'tool': name, 'id': tool_id, 'is_error': err}))
                    if name in self.file_tools and target and not err:
                        out.append(('file', target, {'tool': name}))
                    if name in ('Agent', 'Task'):
                        status = 'failed' if err else 'completed'
                        summary = b.get('content') if isinstance(b.get('content'), str) else name
                        out.append(self._subagent(ev, tool_id, status, summary))
        elif t == 'rate_limit_event':
            info = ev.get('rate_limit_info') or {}
            out.append(('quota', '', {'format': 'claude', 'value': info}))
            details = _object(info)
            status = details.get('status')
            resets_at = details.get('resetsAt') or details.get('resets_at')
            state = re.sub(r'[-\s]+', '_', str(status or '').casefold())
            if (any(word in state for word in ('throttl', 'wait', 'reject', 'rate_limit', 'backoff'))
                    or (resets_at is not None and not state.startswith('allowed'))):
                out.append(('rate_limit_backoff', '', {'resets_at': resets_at, 'status': status, 'info': info}))
        elif t == 'result':
            self._streamed.clear()
            if ev.get('subtype') == 'success':
                # opening: a resumed CLI's empty result before the agent has said anything, nothing was answered.
                # background: how much background work is still open, so this is not yet the turn's answer.
                state = {'opening': not self.spoke and not ev.get('result'),
                         'background': max(len(self.background), self.listed)}
                out.append(('final', ev.get('result') or '', {key: value for key, value in state.items() if value}))
            if ev.get('is_error') or ev.get('subtype') != 'success':
                out.append(('error', str(ev.get('result') or ev.get('subtype') or 'error'), {'terminal': True}))
            if isinstance(ev.get('usage'), dict) or ev.get('total_cost_usd') is not None:
                out.append(('usage', '', self._usage(ev.get('usage') or {}, 'turn', cost_usd=ev.get('total_cost_usd'))))
            if ev.get('session_id'):
                out.append(('handle', ev['session_id'], {}))
        if parent:
            status = {'completed': 'completed', 'failed': 'failed', 'stopped': 'failed'}.get(ev.get('status'), 'progress')
            summary = ev.get('summary') or ev.get('description') or ev.get('text') or ''
            out.append(self._subagent(ev, parent, status, summary))
        return out

    @staticmethod
    def _subagent(ev, task_id, status, summary):
        summary = str(summary or '')[:400]
        return ('subagent', summary, {'task_id': task_id, 'event_id': ev.get('uuid') or ev.get('event_id') or task_id,
                                     'status': status, 'summary': summary,
                                     'parent_tool_use_id': ev.get('parent_tool_use_id')})

    @staticmethod
    def _usage(u, scope, **extra):
        return _u(u.get('input_tokens'), u.get('cache_read_input_tokens'), u.get('cache_creation_input_tokens'),
                  u.get('output_tokens'), scope, **{k: v for k, v in extra.items() if v is not None})


class ThreadJsonl(_JsonParser):
    def __init__(self, ad=None):
        self.last = None

    def feed(self, ev):
        t, item, out = ev.get('type', ''), ev.get('item') or {}, []
        it = item.get('type', '')
        payload = _object(ev.get('payload'))
        limits = ev.get('rate_limits') or payload.get('rate_limits')
        if isinstance(limits, dict):
            out.append(('quota', '', {'format': 'codex', 'value': limits}))
        if t == 'compacted' or (t == 'event_msg' and payload.get('type') == 'context_compacted'):
            out.append(('compact', '', _object(ev.get('compact_metadata') or payload.get('compact_metadata'))))
        for plan in (ev, payload, item):
            if any(plan.get(key) in ('update_plan', 'plan_update', 'todo_list') for key in ('type', 'name', 'tool')):
                args = _object(plan.get('arguments') or plan.get('input')) or plan
                steps = _plan_steps(args, ('plan', 'steps', 'items'))
                if steps is not None:
                    out.append(('plan_update', '', {'steps': steps, 'explanation': args.get('explanation')}))
                    break
        if t == 'thread.started' and ev.get('thread_id'):
            out.append(('handle', ev['thread_id'], {}))
        elif t == 'item.started' and it not in ('agent_message', 'reasoning'):
            out.append(('tool', item.get('command') or it, {'tool': it, 'id': item.get('id')}))
        elif t == 'item.completed':
            if it == 'agent_message':
                self.last = item.get('text', '')
                out.append(('text', self.last, {}))
            elif it == 'reasoning':
                out.append(('thinking', item.get('text', ''), {}))
            elif it == 'error':
                out.append(('error', str(item.get('message', '')), {}))
            else:
                data = {'tool': it, 'id': item.get('id')}
                if 'exit_code' in item:
                    data['exit_code'] = item.get('exit_code')
                out.append(('tool_end', item.get('command') or it, data))
                if it == 'file_change' and item.get('status') in (None, 'completed'):
                    for c in item.get('changes') or []:
                        if isinstance(c, dict) and c.get('path'):
                            metadata = {'kind': c.get('kind')}
                            if digest := c.get('sha256') or c.get('digest'):
                                metadata['sha256'] = digest
                            out.append(('file', c['path'], metadata))
        elif t == 'turn.completed' and isinstance(ev.get('usage'), dict):
            u = ev['usage']
            cached, wrote = int(u.get('cached_input_tokens') or 0), int(u.get('cache_write_input_tokens') or 0)
            # OpenAI counts cached (and cache-write) tokens inside input_tokens; split them so nothing double counts
            out.append(('usage', '', _u(max(0, int(u.get('input_tokens') or 0) - cached - wrote), cached, wrote,
                                        u.get('output_tokens'), 'turn',
                                        reasoning=int(u.get('reasoning_output_tokens') or 0))))
        elif t in ('turn.failed', 'error'):
            err = ev.get('error')
            message = err.get('message') if isinstance(err, dict) else err
            out.append(('error', str(message or ev.get('message') or t), {'terminal': True}))
        return out

    def finish(self):
        return [('final', self.last, {})] if self.last is not None else []


class StepStream(_JsonParser):
    def __init__(self, ad=None):
        self.started = set()
        self.completed = set()
        self.file_steps = {}
        self.file_tools = {_tool_key(name) for name in (ad or {}).get('file_tools', _STEP_FILE_TOOLS)}
        self._cumulative_result = (ad or {}).get('result_usage_cumulative', True)
        self._seen_step_usage = set()
        self._step_usage_sum = dict.fromkeys(('input', 'cache_read', 'cache_write', 'output', 'thinking'), 0)

    def feed(self, ev):
        name, out = ev.get('event'), []
        body = ev.get(name) if isinstance(ev.get(name), dict) else {}
        if name == 'init' and ev.get('conversation_id'):
            out.append(('handle', ev['conversation_id'], {}))
        elif name == 'step_update':
            stype, state, idx = body.get('step_type', ''), str(body.get('state', '')).upper(), body.get('step_index')
            if body.get('thinking_delta'):
                out.append(('thinking', body['thinking_delta'], {}))
            if stype == 'agent_response':
                if body.get('text_delta'):
                    out.append(('text', body['text_delta'], {'delta': True}))
            elif stype and stype != 'user_input':
                tool = _step_tool(body, stype)
                key = (body.get('conversation_id'), idx) if idx is not None else None
                if key is None or key not in self.started:
                    if key is not None:
                        self.started.add(key)
                    out.append(('tool', tool, {'tool': tool, 'id': idx}))
                if key is not None and key not in self.completed and (
                        _tool_key(tool) in self.file_tools or key in self.file_steps):
                    previous, updates = self.file_steps.get(key, (tool, []))
                    self.file_steps[key] = (tool if _tool_key(tool) in self.file_tools else previous, updates)
                    updates.append(body)
                if state in _STEP_TERMINAL and (key is None or key not in self.completed):
                    if key is not None:
                        self.completed.add(key)
                    tool, updates = self.file_steps.pop(key, (tool, [body]))
                    failed = state not in ('DONE', 'SUCCESS', 'COMPLETED') or any(_failed_step(b) for b in updates)
                    out.append(('tool_end', tool, {'tool': tool, 'id': idx, 'is_error': failed,
                                                   'exit_code': body.get('exit_code')}))
                    if not failed and _tool_key(tool) in self.file_tools:
                        out.extend(_step_file_events(tool, updates))
                if _tool_key(tool) == 'updatesteps':
                    wrapper = _object(body.get('tool_call') or body.get('tool_use') or body.get(stype))
                    args = _object(body.get('arguments') or body.get('input')
                                   or wrapper.get('arguments') or wrapper.get('input'))
                    if (steps := _plan_steps(args or body, ('steps', 'Steps'))) is not None:
                        out.append(('plan_update', '', {'steps': steps}))
            usage = body.get('usage')
            if isinstance(usage, dict):
                call = self._usage(usage, 'call')
                if not self._cumulative_result:
                    out.append(('usage', '', call))
                elif state in _STEP_TERMINAL and idx not in self._seen_step_usage:
                    if idx is not None and usage:
                        self._seen_step_usage.add(idx)
                        for key in self._step_usage_sum:
                            self._step_usage_sum[key] += call[key]
                    out.append(('usage', '', call))
        elif name == 'update_steps':
            if (steps := _plan_steps(body or ev, ('steps', 'Steps'))) is not None:
                out.append(('plan_update', '', {'steps': steps}))
        elif name == 'result':
            denied = body.get('denied_actions')
            if isinstance(denied, list) and denied:
                names = '、'.join(str(item.get('display_name') or item.get('action') or '')
                                 for item in denied if isinstance(item, dict))
                out.append(('error', _KIT_KERNEL['step_denial_error'].format(names=names), {'terminal': True, 'signal': 'denied'}))
                if body.get('response'):
                    out.append(('final', body['response'], {}))
            elif body.get('status') == 'SUCCESS':
                out.append(('final', body.get('response') or '', {}))
            else:
                out.append(('error', str(body.get('error') or body.get('status') or name), {'terminal': True}))
            usage = body.get('usage')
            if not self._cumulative_result:
                if isinstance(usage, dict):
                    out.append(('usage', '', self._usage(usage, 'turn')))
            else:
                if isinstance(usage, dict):
                    session_usage = {**self._usage(usage, 'session'), 'cumulative': True}
                    out.append(('usage', '', session_usage))
                if self._seen_step_usage:
                    out.append(('usage', '', {**self._step_usage_sum, 'scope': 'turn'}))
                elif isinstance(usage, dict):
                    out.append(('usage', '', {**session_usage, 'scope': 'turn'}))
        return out

    @staticmethod
    def _usage(u, scope):
        return _u(u.get('input_tokens'), u.get('cache_read_tokens'), u.get('cache_write_tokens'),
                  u.get('output_tokens'), scope, thinking=int(u.get('thinking_tokens') or 0))


_KIT_KERNEL = read_json(ROOT / 'kit' / 'adapters.json')['_kernel']
_STREAM_PARSERS = {parser.__name__: parser for parser in (MessageStream, ThreadJsonl, StepStream)}
PARSERS = {'text': TextParser, **{name: _STREAM_PARSERS[parser] for name, parser in _KIT_KERNEL['stream_parsers'].items()}}


def __getattr__(name):
    parser = _KIT_KERNEL['parser_exports'].get(name)
    if parser is not None:
        return _STREAM_PARSERS[parser]
    raise AttributeError(name)


def make_parser(ad):
    return PARSERS.get(ad.get('parser') or 'text', TextParser)(ad)


def _session_log_rows(path, offset=0):
    with open(path, "rb") as file:
        file.seek(offset)
        for line in file:
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(row, dict):
                yield row


def _run_cli(argv, ad, timeout, *, env_update=None):
    env = os.environ.copy()
    for key in ad.get("clear_env") or ():
        env.pop(key, None)
    env.update(env_update or {})
    return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout, env=env,
                          creationflags=subprocess.CREATE_NO_WINDOW if IS_WIN else 0)


def _argv_identity(argv):
    paths = [Path(argv[0]).resolve()]
    paths.extend(Path(arg).resolve() for arg in argv[1:] if Path(arg).is_file())
    stats = []
    for path in paths:
        info = path.stat()
        stats.append((str(path), info.st_mtime_ns, info.st_size))
    fingerprint = hashlib.sha256(store.dumps([argv, stats]).encode()).hexdigest()
    primary, mtime, size = stats[-1]
    return {"argv_fingerprint": fingerprint, "exe_path": stats[0][0],
            "script_path": primary if len(stats) > 1 else None, "mtime_ns": mtime, "size": size}


def _help_facts(help_text):
    flags, commands = set(), set()
    in_commands = False
    for line in help_text.splitlines():
        line = line.strip()
        if line.lower() in ("commands:", "subcommands:"):
            in_commands = True
            continue
        if line.endswith(":") and not line.startswith("-"):
            in_commands = False
        if line.startswith("-"):
            signature = re.split(r"\s{2,}", line, maxsplit=1)[0]
            flags.update(re.findall(r"(?<![\w-])(?:--[\w][\w-]*|-[A-Za-z0-9])(?![\w-])", signature))
        if in_commands and (match := re.match(r"([\w-]+)(?:\s{2,}|$)", line)):
            commands.add(match[1])
    return flags, commands


def _command_path(template):
    command = []
    for token in template or ():
        if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z][\w-]*", token):
            break
        command.append(token)
    return tuple(command)


def _policy_flags(value):
    """Accept flag names or a mapping from capability name to flag."""
    if isinstance(value, str):
        value = [value]
    if isinstance(value, dict):
        return dict(value)
    return {flag: flag for flag in value or ()}


_SECURITY_FLAGS = {
    "--safe-mode", "--sandbox", "-s", "--ignore-user-config", "--permission-mode",
    "--permission-prompts", "--tools", "--allowedTools", "--dangerously-skip-permissions",
    "--mode", "-c", "--config",
}


def _mode_policy(ad, key, mode):
    value = ad.get(key)
    if isinstance(value, dict) and any(k in value for k in ("all", "new", "resume", "fork")):
        return {**_policy_flags(value.get("all")), **_policy_flags(value.get(mode))}
    return _policy_flags(value)


def _template_flags(template):
    for group in template or ():
        for token in group if isinstance(group, list) else [group]:
            if isinstance(token, str) and token.startswith("-") and token != "-":
                yield token.split("=", 1)[0]


def _place_parent_options(template, parent_flags):
    """Move configured value options before the innermost subcommand."""
    command = _command_path(template)
    if not parent_flags or len(command) < 2:
        return template
    parent, local = [], []
    remaining = iter(template[len(command):])
    for part in remaining:
        if parent_flags.intersection(_template_flags([part])):
            parent.append(part)
            if isinstance(part, str) and "=" not in part:
                parent.append(next(remaining))
        else:
            local.append(part)
    return [*command[:-1], *parent, command[-1], *local]


def _security_flags(ad, mode, access):
    required = _mode_policy(ad, "hard_security", mode)
    flags = set(_template_flags(ad.get(mode)))
    if access is not None:
        flags.update(_template_flags(access_spec(ad, {"access": access}).get("args")))
    return {**{flag: flag for flag in flags & _SECURITY_FLAGS}, **required}


def cli_probe(hub_dir, harness, *, adapter=None, mode=None, access=None, refresh=False, timeout=5.0):
    """Inspect version and help for the resolved executable, including its used subcommands."""
    root = hub(hub_dir)
    ad = adapter if adapter is not None else get_adapter(harness, root)
    argv = resolve_exe(harness, ad)
    identity = _argv_identity(argv)
    modes = [action for action in ("new", "resume", "fork") if ad.get(action)]
    paths = {action: _command_path(ad[action]) for action in modes}
    wanted_paths = {" ".join(path) for path in paths.values()} | {""}
    with closing(store.connect(root)) as db:
        cached = store._select_one(db, "SELECT * FROM cli_caps WHERE harness=?", harness)
    caps = None
    if cached and not refresh and cached["argv_fingerprint"] == identity["argv_fingerprint"]:
        recorded = cached["flags"]
        if isinstance(recorded, dict) and wanted_paths <= recorded.keys():
            caps = cached
    if caps is None:
        try:
            version_result = _run_cli([*argv, "--version"], ad, timeout)
            output = (version_result.stdout or version_result.stderr).strip()
            version = output.splitlines()[0] if version_result.returncode == 0 and output else None
        except (OSError, subprocess.SubprocessError):
            version = None
        help_paths = {path for cmd in paths.values() for i in range(len(cmd) + 1) for path in (cmd[:i],)} | {()}
        flags, subcommands = {}, {}
        for path in sorted(help_paths):
            key = " ".join(path)
            try:
                result = _run_cli([*argv, *path, "--help"], ad, timeout)
            except (OSError, subprocess.SubprocessError):
                continue
            if result.returncode == 0:
                found, commands = _help_facts(result.stdout + "\n" + result.stderr)
                flags[key] = sorted(found)
                subcommands[key] = sorted(commands)
        caps = {"harness": harness, **identity, "version": version, "flags": flags,
                "subcommands": subcommands, "updated_at": now_iso()}
        try:
            unchanged = _argv_identity(argv) == identity
        except OSError:
            unchanged = False
        if not unchanged:
            raise BoardError("CLI executable changed during capability probe", 409, harness=harness)
        if wanted_paths <= flags.keys():
            columns = {**caps, "flags_json": store.dumps(flags), "subcommands_json": store.dumps(subcommands)}
            del columns["flags"], columns["subcommands"]
            names = ", ".join(columns)
            args = ", ".join("?" for _ in columns)
            updates = ", ".join(f"{name}=excluded.{name}" for name in columns if name != "harness")
            with store.write_transaction(root) as db:
                db.execute(f"INSERT INTO cli_caps ({names}) VALUES ({args}) ON CONFLICT(harness) DO UPDATE SET {updates}",
                           tuple(columns.values()))

    flags = caps["flags"]
    commands = caps["subcommands"]
    observed = {}
    missing = set()
    optional = {}
    for action in ([mode] if mode is not None else modes or ["new"]):
        path = paths.get(action, ())
        available = set(flags.get(" ".join(path), ()))
        parent_flags = set(_mode_policy(ad, "parent_flags", action).values())
        if parent_flags and len(path) > 1:
            available -= parent_flags
            available.update(parent_flags.intersection(flags.get(" ".join(path[:-1]), ())))
        observed[action] = sorted(available)
        missing.update(name for name, flag in _security_flags(ad, action, access).items() if flag not in available)
        optional[action] = {name: flag for name, flag in _mode_policy(ad, "optional_flags", action).items()
                            if flag not in available}
    if missing:
        raise BoardError("required CLI security flags unavailable", 409, harness=harness,
                         missing=sorted(missing), signals=[f"cap_unavailable:{name}" for name in sorted(missing)])
    signals = sorted({f"cap_unavailable:{name}" for flags in optional.values() for name in flags})
    return {**caps, "argv": argv, "flags": sorted({f for flags_for_path in flags.values() for f in flags_for_path}),
            "flags_by_command": flags, "flags_by_mode": observed, "subcommands_by_command": commands,
            "subcommands": sorted({cmd for cmds in commands.values() for cmd in cmds}),
            "optional_unavailable": optional, "signals": signals}


def prepare_cli_argv(hub_dir, harness, mode, variables, *, access=None, adapter=None):
    """Return argv and capability signals for a launch using the checked template/profile."""
    ad = adapter if adapter is not None else get_adapter(harness, hub_dir)
    if mode not in ("new", "resume", "fork") or not ad.get(mode):
        raise BoardError(f"unsupported CLI mode {mode!r}")
    access = seat_access(ad, access)
    capabilities = cli_probe(hub_dir, harness, adapter=ad, mode=mode, access=access)
    profile = access_spec(ad, {"access": access})
    required = set(_security_flags(ad, mode, access).values())
    security = required | _SECURITY_FLAGS
    extras = list(variables.get("extra_args") or ())
    short_security = {flag for flag in security if len(flag) == 2 and flag[0] == "-"}
    if ("--" in extras or security & set(_template_flags(extras))
            or any(str(token).startswith(flag) for flag in short_security for token in extras)):
        raise BoardError("extra CLI arguments cannot override security settings", 409)
    skip = set(capabilities["optional_unavailable"][mode].values())
    template = ad[mode]
    # Skip complete template groups, including the value paired with an optional flag.
    filtered = [group for group in template if not skip.intersection(_template_flags([group]))]
    profile_args = profile.get("args") or []
    if skip.intersection(_template_flags(profile_args)):
        raise BoardError("cannot remove an optional flag from an ungrouped access profile", 409)
    settings = {**variables, **(profile.get("vars") or {}), "access_args": profile_args, "extra_args": extras}
    # A security-relevant variable must actually expand into the final command.
    parent_flags = set(_mode_policy(ad, "parent_flags", mode).values())
    args = expand_args(_place_parent_options(filtered, parent_flags), settings)
    present = set(_template_flags(args))
    missing = required - present
    if missing:
        raise BoardError("required CLI security arguments are missing", 409, missing=sorted(missing))
    return {"argv": [*capabilities["argv"], *args], "signals": capabilities["signals"]}



_STEP_FILE_TOOLS = {
    "write_to_file", "replace_file_content", "multi_replace_file_content", "notebook_edit",
    "edit_file", "create_file", "delete_file", "remove_file", "rename_file", "move_file", "sed_file",
}
_STEP_TERMINAL = {"DONE", "SUCCESS", "COMPLETED", "FAILED", "ERROR", "DENIED", "CANCELLED", "CANCELED"}
_SHELL_TOOLS = {"bash", "powershell", "run_command", "command_execution", "shell", "terminal_command"}


def _tool_key(value):
    return re.sub(r"[^a-z0-9]", "", str(value).casefold())


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _plan_steps(body, keys):
    for key in keys:
        if isinstance(body.get(key), list):
            return body[key]
    return None


def _step_tool(body, step_type):
    wrapper = _object(body.get("tool_call")) or _object(body.get("tool_use")) or _object(body.get(step_type))
    return (body.get("tool_name") or wrapper.get("name") or wrapper.get("tool_name")
            or (body.get("tool") if isinstance(body.get("tool"), str) else None) or step_type)


def _failed_step(body):
    for item in (body, _object(body.get("result")), _object(body.get("tool_result")),
                 _object(body.get("output"))):
        if (item.get("is_error") or item.get("error") or item.get("denied")
                or item.get("denied_actions") or item.get("success") is False
                or item.get("exit_code") not in (None, 0, "0")
                or str(item.get("status")).upper() in {"FAILED", "FAILURE", "ERROR", "DENIED",
                                                      "CANCELLED", "CANCELED", "REJECTED"}):
            return True
    return False


def _step_file_events(tool, updates):
    events = {}
    containers = ("tool_call", "tool_use", "tool", "function", "input", "inputs", "args", "arguments",
                  "parameters", "tool_input", "tool_args", "tool_arguments", "result", "tool_result",
                  "output", "details", "payload", "file_changes", "changes", "files")
    path_fields = {"path", "filepath", "targetfile", "targetpath", "notebookpath", "notebookfile",
                   "absolutepath", "absolutefilepath", "file", "paths", "filepaths"}
    kind = ("delete" if _tool_key(tool) in {"deletefile", "removefile"} else
            "add" if _tool_key(tool) == "createfile" else "update")

    def add(path, action, digest=None):
        if isinstance(path, str) and path.strip():
            old = events.get(path, {})
            observed_digest = digest or (old.get("sha256") if old.get("kind") == action else None)
            events[path] = {"tool": tool, "kind": action}
            if observed_digest:
                events[path]["sha256"] = observed_digest

    def walk(item, depth=0):
        if depth > 5:
            return
        if isinstance(item, list):
            for child in item:
                if isinstance(child, str):
                    add(child, kind)
                else:
                    walk(child, depth + 1)
            return
        obj = _object(item)
        digest = obj.get("sha256") or obj.get("digest") or obj.get("sha")
        action = str(obj.get("kind") or obj.get("change") or kind).casefold()
        src = obj.get("old_path") or obj.get("source_path") or obj.get("OldPath")
        dst = obj.get("new_path") or obj.get("destination_path") or obj.get("NewPath")
        if src and dst:
            add(src, "delete")
            add(dst, "add", digest)
        for key, value in obj.items():
            if _tool_key(key) in path_fields:
                if isinstance(value, list):
                    walk(value, depth + 1)
                else:
                    add(value, action, digest)
            elif key in containers or _tool_key(key) == _tool_key(tool):
                walk(value, depth + 1)

    for update in updates:
        walk(update)
    return [("file", path, data) for path, data in events.items()]


def is_write_event(event, adapter=None):
    """A completed write or shell tool can justify observing candidate files."""
    name, _, data = event
    if name == "file":
        return True
    if name != "tool_end" or data.get("is_error") or data.get("exit_code") not in (None, 0, "0"):
        return False
    configured = (adapter or {}).get("file_tools") or ()
    tools = {*_STEP_FILE_TOOLS, *_SHELL_TOOLS, *configured, "file_change", "write", "edit", "multi_edit"}
    return _tool_key(data.get("tool")) in {_tool_key(tool) for tool in tools}


def quota_status(used_ratio):
    if (isinstance(used_ratio, bool) or not isinstance(used_ratio, (int, float))
            or not math.isfinite(used_ratio) or used_ratio < 0):
        return "unknown"
    return "zero" if used_ratio == 0 else "nonzero"


def _reset_time(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value, timezone.utc).isoformat()
        except (ValueError, OSError, OverflowError):
            return None
    return value if isinstance(value, str) and value else None


def _quota_observation(name, window):
    ratio = window.get("used_ratio", window.get("utilization"))
    percent = window.get("used_percent", window.get("usedPercent"))
    if isinstance(percent, (int, float)) and not isinstance(percent, bool):
        ratio = percent / 100
    elif ratio is None:
        remaining = window.get("remaining_percent", window.get("remainingPercent"))
        if isinstance(remaining, (int, float)) and not isinstance(remaining, bool) and 0 <= remaining <= 100:
            ratio = 1 - remaining / 100
    state = quota_status(ratio)
    return {"window_name": str(name), "status_state": state, "used_ratio": ratio if state != "unknown" else None,
            "resets_at": _reset_time(window.get("resets_at", window.get("resetsAt")))}


def quota_windows(format_name, value):
    """Normalize Claude event, Codex rollout or AGY quota output into quota windows."""
    if format_name == "agy" and isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            windows = []
            for line in value.splitlines():
                columns = [column.strip() for column in line.split("\t")]
                if len(columns) == 4:
                    group, window, amount, resets = columns
                    if not group or not window:
                        continue
                    ratio = None
                    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?%", amount):
                        ratio = float(amount[:-1]) / 100.0
                        if "remaining" in window.casefold():
                            ratio = 1.0 - ratio
                        ratio = round(max(0.0, min(1.0, ratio)), 4)
                    windows.append(_quota_observation(f"{group} {window}",
                                                     {"used_ratio": ratio, "resets_at": resets}))
                    continue
                match = re.fullmatch(r"\s*[|*\- ]*(.+?)\s*(?::|\|)\s*(\d+(?:\.\d+)?)%\s*(used|remaining)"
                                     r"\s*(?:(?:\||[,;])\s*resets?\s*(?:at\s*)?([^|]+))?\s*\|?\s*",
                                     line, flags=re.IGNORECASE)
                if match:
                    name, percent, kind, resets = match.groups()
                    windows.append(_quota_observation(name, {kind.lower() + "_percent": float(percent),
                                                             "resets_at": resets}))
            return windows or [_quota_observation("default", {})]
    value = _object(value)
    if format_name == "claude":
        value = _object(value.get("rate_limit_info", value))
        return [_quota_observation(value.get("rateLimitType") or value.get("rate_limit_type") or "default", value)]
    if format_name == "codex":
        value = _object(value.get("rate_limits", _object(value.get("payload")).get("rate_limits", value)))
        prefix = value.get("limit_id")
        return [_quota_observation(f"{prefix}:{key}" if prefix else key, value[key])
                for key in ("primary", "secondary") if isinstance(value.get(key), dict)] or [
                    _quota_observation("default", {})]
    if format_name == "agy":
        pools = value.get("pools") or value.get("quotas") or value.get("windows") or value
        if isinstance(pools, list):
            return [_quota_observation(pool.get("window_name") or pool.get("name") or str(i), pool)
                    for i, pool in enumerate(pools) if isinstance(pool, dict)] or [_quota_observation("default", {})]
        if isinstance(pools, dict):
            nested = [_quota_observation(key, pool) for key, pool in pools.items() if isinstance(pool, dict)]
            return nested or [_quota_observation(value.get("window_name") or "default", pools)]
    return [_quota_observation("default", {})]


def record_quota(hub_dir, harness, source, value, *, account=None, vendor=None, format_name=None,
                 replace=False, conn=None):
    """Upsert explicit unknown/zero/nonzero measurements for each account and CLI/web pool."""
    format_name = format_name or source
    if vendor is None:
        vendor = load_adapters(hub_dir).get(harness, {}).get("vendor")
    pools = quota_windows(format_name, value)
    stamp = now_iso()
    rows = []
    with store.write_transaction(hub_dir, conn=conn) as db:
        if replace:
            db.execute("DELETE FROM quotas WHERE harness=? AND source=? AND account IS ?", (harness, source, account))
        for obs in pools:
            key = store.dumps([vendor, harness, account, source, obs["window_name"]])
            db.execute("""INSERT INTO quotas
                       (pool_key, vendor, harness, account, source, status_state, used_ratio, resets_at,
                        window_name, pools_json, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(pool_key) DO UPDATE SET status_state=excluded.status_state,
                       used_ratio=excluded.used_ratio, resets_at=excluded.resets_at,
                       pools_json=excluded.pools_json, updated_at=excluded.updated_at""",
                       (key, vendor, harness, account, source, obs["status_state"], obs["used_ratio"],
                        obs["resets_at"], obs["window_name"], store.dumps(pools), stamp))
            rows.append({"pool_key": key, "vendor": vendor, "harness": harness, "account": account,
                         "source": source, **obs, "pools": pools, "updated_at": stamp})
    return rows


def get_quotas(hub_dir, *, harness=None, conn=None):
    with store._read_snapshot(hub_dir, conn) as db:
        if harness is None:
            return store._select_all(db, "SELECT * FROM quotas ORDER BY pool_key")
        return store._select_all(db, "SELECT * FROM quotas WHERE harness=? ORDER BY pool_key", harness)


def _quota_expired(pool, now_ts: float) -> bool:
    resets = pool.get("resets_at")
    if not resets or not isinstance(resets, str):
        return False
    try:
        dt = datetime.fromisoformat(resets.replace("Z", "+00:00"))
        ts = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
        return ts <= now_ts
    except (ValueError, TypeError, OverflowError, OSError):
        return False


def governing(pools, definitions):
    """Of some quota windows, the ones that speak for their harness's own models. A harness whose account reports
    several windows names them (adapter: quota_windows, window-name prefixes): agy also reports the allowance for
    other vendors' models, which says nothing about a Gemini seat. Empty when none is named or matches, and the
    caller then goes by all of them."""
    def named(pool):
        name = (pool.get("window_name") or "").casefold()
        prefixes = definitions.get(pool.get("harness"), {}).get("quota_windows") or ()
        return any(name.startswith(str(prefix).casefold()) for prefix in prefixes)

    return [pool for pool in pools if named(pool)]


def quota_snapshot(root, *, refresh=False, conn=None) -> list[dict]:
    """Return all supported vendors, with each channel's individual observations."""
    definitions = load_adapters(root)
    if refresh and "agy" in definitions:
        collect_agy_quota(root, adapter=definitions["agy"], refresh=True, conn=conn)
    vendors = {name: [] for name in ("anthropic", "openai", "google")}
    for row in get_quotas(root, conn=conn):
        vendor = (row["vendor"] or definitions.get(row["harness"], {}).get("vendor") or "").casefold()
        ratio = 1.0 if row["status_state"] == "exhausted" else row["used_ratio"]
        state = quota_status(ratio)
        pool = {**row, "vendor": vendor, "status_state": state,
                "used_ratio": ratio if state != "unknown" else None,
                "observed_at": row["updated_at"]}
        # for the workbench: whether this window has run out, and whether it is one its harness goes by
        pool.update(expired=_quota_expired(pool, time.time()), governs=bool(governing([pool], definitions)))
        if vendor in vendors:
            vendors[vendor].append(pool)
    now_ts = time.time()
    snapshot = []
    for vendor, pools in vendors.items():
        active = [p for p in pools if not _quota_expired(p, now_ts)]
        pool_set = [p for p in governing(active, definitions) if p["status_state"] != "unknown"] or active
        selected = max(pool_set, key=lambda row: (row["status_state"] != "unknown", row["used_ratio"] or 0,
                                                  row["observed_at"] or ""), default={})
        latest = max(pools, key=lambda row: row["observed_at"] or "", default={}) if pools else {}
        snapshot.append({"vendor": vendor, "status_state": selected.get("status_state", "unknown"),
                         "used_ratio": selected.get("used_ratio"),
                         "source": selected.get("source") or latest.get("source"),
                         "observed_at": selected.get("observed_at") or latest.get("observed_at"),
                         "pools": pools, "windows": pools})
    return snapshot


def record_stream_quota(hub_dir, harness, event, *, account=None, conn=None):
    name, _, data = event
    if name != "quota":
        return []
    return record_quota(hub_dir, harness, data["format"], data["value"], account=account, conn=conn)


def collect_agy_quota(hub_dir, *, harness="agy", account=None, adapter=None, refresh=False, conn=None):
    """Refresh the local CLI quota at most every 15 minutes per account by default."""
    root = hub(hub_dir)
    ad = adapter if adapter is not None else get_adapter(harness, root)

    def collect(db):
        cached = store._select_one(db, "SELECT MAX(updated_at) AS ts FROM quotas "
                                   "WHERE harness=? AND source='agy' AND account IS ?", harness, account)
        if not refresh and cached["ts"] and datetime.now(timezone.utc) - datetime.fromisoformat(cached["ts"]) < timedelta(minutes=15):
            return [row for row in get_quotas(root, harness=harness, conn=db) if row["source"] == "agy"
                    and row["account"] == account and row["updated_at"] == cached["ts"]]
        try:
            argv = resolve_exe(harness, ad)
            result = _run_cli([*argv, "-p", "/quota"], ad, 5, env_update={"MSYS_NO_PATHCONV": "1"})
            value = result.stdout if result.returncode == 0 else {}
        except (BoardError, OSError, subprocess.SubprocessError):
            value = {}
        return record_quota(root, harness, "agy", value, account=account, vendor=ad.get("vendor"),
                            replace=True, conn=conn)

    if conn is not None:
        return collect(conn)
    lock = hashlib.sha256(store.dumps([harness, account]).encode()).hexdigest()
    with store._projection_lock(root / "quota-locks" / (lock + ".lock")), closing(store.connect(root)) as db:
        return collect(db)

