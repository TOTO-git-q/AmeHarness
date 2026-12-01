# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
def load_adapters() -> dict:
    base = read_json(ROOT / 'kit' / 'adapters.json', {}) or {}
    over = read_json(hub() / 'adapters.json', {}) or {}
    out = {k: dict(v) for k, v in base.items() if not k.startswith('_') and isinstance(v, dict)}
    for k, v in over.items():
        if k.startswith('_') or not isinstance(v, dict):
            continue
        merged = {**out.get(k, {}), **v}
        out[k] = {mk: mv for mk, mv in merged.items() if mv is not None}
    return out


_MODEL_DISCOVER_TTL = 60.0
_MODEL_DISCOVER_CACHE: dict = {}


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
        if fields.get('ctx_window'):
            ctx = _dot_get(raw, fields['ctx_window'])
            if isinstance(ctx, (int, float)) and ctx > 0:
                item['ctx_window'] = int(ctx)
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


def _run_discover_cli(name: str, ad: dict, spec: dict) -> str:
    argv = resolve_exe(name, ad) + [str(x) for x in (spec.get('args') or [])]
    env = os.environ.copy()
    for k in ad.get('clear_env') or []:
        env.pop(k, None)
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


def discover_models(name: str, ad: dict, refresh: bool = False) -> list:
    spec = ad.get('model_discovery')
    if not isinstance(spec, dict):
        return []
    cache_key = (name, json.dumps({'exe': ad.get('exe'), 'spec': spec}, sort_keys=True),
                 tuple(sorted(ad.get('clear_env') or [])))
    now = time.monotonic()
    hit = _MODEL_DISCOVER_CACHE.get(cache_key)
    if not refresh and hit and now - hit[0] < _MODEL_DISCOVER_TTL:
        return [dict(m) for m in hit[1]]
    kind = str(spec.get('kind') or '').strip()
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
                except (OSError, ValueError, BoardError):
                    continue
                if items:
                    break
        elif kind == 'cli-json':
            raw = _run_discover_cli(name, ad, spec)
            data = json.loads(raw) if raw.strip() else None
            if data is not None:
                raw_items = _dot_get(data, spec['items_path']) if spec.get('items_path') else data
                items = _extract_catalog_items(raw_items, spec)
        elif kind in ('cli-tsv', 'cli-lines'):
            raw = _run_discover_cli(name, ad, spec)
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
    except Exception:
        items = []
    if not items:
        cached = _MODEL_DISCOVER_CACHE.get(cache_key)
        if cached:
            return [dict(m) for m in cached[1]]
    _MODEL_DISCOVER_CACHE[cache_key] = (now, items)
    return [dict(m) for m in items]


def adapters_public(refresh: bool = False) -> dict:
    """What a UI may know about each harness: enough to label seats and offer (never enforce) input hints."""
    fields = ('vendor', 'label', 'parser', 'handle', 'cache_ttl_sec', 'models', 'model_catalog', 'efforts',
              'ctx_window', 'default_access', 'access_meta', 'dispatch', 'seat_presets')
    out = {}
    for k, v in load_adapters().items():
        entry = {**{f: v.get(f) for f in fields if v.get(f) is not None}, 'access': sorted((v.get('access') or {}))}
        # whether this machine has the CLI at all (the picker greys out the missing ones); its path stays private
        try:
            entry['available'] = bool(resolve_exe(k, v))
        except BoardError:
            entry['available'] = False
        if isinstance(v.get('model_discovery'), dict):
            found = discover_models(k, v, refresh=refresh)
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


def dispatch_history(turns, rows, seats):
    """Evidence from finished turns and their own board receipts, scoped to the current seat incarnation."""
    created = {s['id']: s.get('created') or '' for s in seats}
    entries = {e['seq']: e for e in rows}
    history = {}
    for turn in turns:
        if turn.get('exit_code') is None or (turn.get('started') or '') < created.get(turn.get('seat'), ''):
            continue
        key = turn.get('seat'), turn.get('harness')
        item = history.setdefault(key, {'observed': {}})
        reply = entries.get(turn.get('reply_seq')) or {}
        data = reply.get('data') or {}
        receipt = data.get('receipt') if data.get('turn') == turn['id'] and reply.get('from') == key[0] else None
        item['last'] = {'turn': turn['id'], 'status': turn.get('status'),
                        'receipt': receipt.get('status') if isinstance(receipt, dict) else None}
        if turn.get('status') == 'done':
            if turn.get('mode') in ('resume', 'fork'):
                item['observed'][turn['mode']] = turn['id']
            if turn.get('injected'):
                item['observed']['live_input'] = turn['id']
    return history


def dispatch_info(ad, seat, history=None):
    spec = ad.get('dispatch') or {}
    try:
        access = seat_access(ad, seat.get('access'), legacy=True)
    except BoardError as ex:
        return {'access': seat.get('access'), 'capabilities': [], 'presets': [], 'error': str(ex)}
    flags = seat_args(ad, seat)
    capabilities = list((spec.get('access') or {}).get(access, []))
    for flag, capability in (spec.get('flags') or {}).items():
        if flag in flags:
            capabilities.append(capability)
    for flag, capability in (spec.get('disable_flags') or {}).items():
        if flag in flags and capability in capabilities:
            capabilities.remove(capability)
    lease = seat.get('lease') or {}
    evidence = (history or {}).get((seat.get('id'), seat.get('harness')), {})
    return {'access': access, 'capabilities': capabilities, 'native_fork': bool(ad.get('fork')),
            'fork_ready': bool(ad.get('fork') and lease.get('turns') and lease.get('handle')),
            **evidence,
            'resume': bool(ad.get('resume')), 'live_input': bool(ad.get('live_input') and ad.get('stdin_json')),
            'presets': list(ad.get('seat_presets') or {})}


def needs_ws_lock(ad, seat) -> bool:
    try:
        return access_spec(ad, seat).get('lock') != 'shared'
    except BoardError:
        return True  # old invalid seats stay inspectable; starting one reports the configuration error


def get_adapter(name) -> dict:
    ad = load_adapters().get(name)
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


def read_session_log(ad, path, offset=0) -> dict:
    """What that record says from byte `offset` on: the last context size and window it reports, and whether the
    CLI compacted the conversation (`session_log.ctx` / `.window` are key paths, `.compacted` key path -> value)."""
    spec = (ad or {}).get('session_log') or {}
    out = {'ctx': None, 'window': None, 'compacted': False}
    try:
        rows, _ = read_jsonl_from(path, offset)
    except OSError:
        return out
    marks = list((spec.get('compacted') or {}).items())
    for r in rows:
        v, w = _dig(r, spec.get('ctx')), _dig(r, spec.get('window'))
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out['ctx'] = int(v)
        if isinstance(w, (int, float)) and not isinstance(w, bool):
            out['window'] = int(w)
        if marks and all(_dig(r, k.split('.')) == val for k, val in marks):
            out['compacted'] = True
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


