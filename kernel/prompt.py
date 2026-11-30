# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
def _rel_display(path, cwd) -> str:
    p = str(path)
    if cwd and os.path.isabs(p) and under(p, cwd):
        return os.path.relpath(p, cwd).replace('\\', '/')
    return p.replace('\\', '/')


def is_image(path) -> bool:
    return (mimetypes.guess_type(str(path))[0] or '').startswith('image/')


def ref_images(e) -> list:
    out = []
    for r in e.get('refs') or []:
        if not isinstance(r, dict):
            continue
        cands = [r.get('image')] + ([r.get('path')] if r.get('path') and is_image(r['path']) else [])
        for p in cands:
            if p and os.path.isabs(str(p)) and os.path.isfile(str(p)):
                out.append(norm_path(p))
    return out


# Render formats come from session.prompt.formats (copied from kit/defaults.json); the shell below is punctuation
# only, used for any key the data does not define.
FORMAT_SHELL = {'entry': '#{seq} {from} -> {to}{re}{meta}: {tag}{text}', 're': ' (#{re})', 'meta': ' [{turn} {signals}]',
                'tag': '[{kind}] ',
                'ref': '  {target}{locator}{step}{excerpt}{note}{images}', 'locator': ' @ {locator}',
                'step': ' #{step}', 'excerpt': ' "{excerpt}"', 'note': ' - {note}', 'image': ' ({image})',
                'pin_added': '+ {entry}', 'pin_removed': '- {entry}', 'seat': '- {fields}', 'seat_sep': ' / ',
                'clipped': '{text}', 'receipt': '{body}'}


class _Blank(dict):
    def __missing__(self, key):
        return ''


def formats_of(sess) -> dict:
    p = (sess or {}).get('prompt') or {}
    kit = dflt('prompt', 'formats', {}) or {}  # keys added to the kit after the session copied its formats
    f = p.get('formats') if isinstance(p.get('formats'), dict) else {}
    return {**FORMAT_SHELL, **kit, **f, '_excerpt_chars': int(p.get('excerpt_chars') or 0)}


def _f(F, key, **kw) -> str:
    try:
        return str(F.get(key, FORMAT_SHELL.get(key, ''))).format_map(_Blank(kw))
    except (ValueError, IndexError, AttributeError, KeyError):  # malformed format string in the data
        return FORMAT_SHELL.get(key, '').format_map(_Blank(kw))


def render_ref(r, cwd, F=None) -> str:
    F = F or formats_of(None)
    if not isinstance(r, dict):
        return _f(F, 'ref', target=r)
    lim = F.get('_excerpt_chars') or 0
    ex = str(r.get('excerpt') or '')
    if lim and len(ex) > lim:  # the cut mark is data (formats.clipped), not code
        ex = _f(F, 'clipped', text=ex[:max(0, lim - 1)])
    imgs =[norm_path(p) for p in (r.get('image'), r.get('path') if r.get('path') and is_image(r['path']) else None)
            if p and os.path.isabs(str(p))]
    return _f(F, 'ref', target=_rel_display(r.get('path') or r.get('url') or r.get('image') or '?', cwd),
              locator=_f(F, 'locator', locator=r['locator']) if r.get('locator') else '',
              step=_f(F, 'step', step=r['step']) if r.get('step') is not None else '',
              excerpt=_f(F, 'excerpt', excerpt=ex) if ex else '',
              note=_f(F, 'note', note=r['note']) if r.get('note') else '',
              images=''.join(_f(F, 'image', image=p) for p in dict.fromkeys(imgs)))


def render_entry(e, cwd=None, F=None) -> str:
    F = F or formats_of(None)
    kind = e.get('kind') or 'msg'
    data = e.get('data') if isinstance(e.get('data'), dict) else {}
    tag = ''
    if kind == 'mark':
        tag = _f(F, 'tag', kind=data.get('op') or 'mark')
    elif kind != 'msg':
        tag = _f(F, 'tag', kind=kind)
    sigs = [str(x) for x in (data.get('signals') or []) if x and not str(x).startswith('relay')]
    turn_id = str(data.get('turn') or '')
    sig_str = ', '.join(sigs)
    meta = _f(F, 'meta', turn=turn_id, signals=sig_str) if sigs else ''
    text = e.get('text') or ''
    if data.get('receipt') is not None or data.get('untrusted'):  # 8.20: a tool seat's output, read as untrusted
        body = (json.dumps(data['receipt'], ensure_ascii=False, separators=(',', ':'))
                if data.get('receipt') is not None else text)
        text = _f(F, 'receipt', body=body, source=data.get('harness') or '', seat=e.get('from') or '',
                  mode=data.get('receipt_mode') or '')
    head = _f(F, 'entry', seq=e.get('seq'), to=', '.join(e.get('to') or []) or '*', tag=tag, text=text,
              re=_f(F, 're', re=e['re']) if e.get('re') else '', meta=meta, turn=turn_id, signals=sig_str,
              kind=kind, ts=e.get('ts') or '', **{'from': e.get('from')})
    return '\n'.join([head] + [render_ref(r, cwd, F) for r in e.get('refs') or []])


def _thread_roots(rows):
    by = {e['seq']: e for e in rows}
    roots = {}
    for e in rows:
        cur, hops = e, 0
        while cur.get('re') in by and hops < 200:
            if cur['re'] in roots:
                cur = by[roots[cur['re']]]
                break
            cur = by[cur['re']]
            hops += 1
        roots[e['seq']] = cur['seq']
    return roots


def relevant(rows, seat_id, scope) -> list:
    def shown(e):  # free text a tool seat was let to write (8.20) reaches only its addressees, never the rest
        return not (e.get('data') or {}).get('untrusted') or e.get('from') == seat_id or seat_id in (e.get('to') or [])
    if scope == 'all':
        return [e for e in rows if shown(e)]
    roots = _thread_roots(rows)
    mine = {roots[e['seq']] for e in rows if e.get('from') == seat_id or seat_id in (e.get('to') or [])}
    return [e for e in rows if shown(e) and (e.get('from') == seat_id or seat_id in (e.get('to') or [])
                                             or '*' in (e.get('to') or []) or roots[e['seq']] in mine)]


def roster(seats, F=None) -> str:
    """Plain lines, no header: id, harness, model, effort, access (empty fields left out)."""
    F = F or formats_of(None)
    sep = str(F.get('seat_sep', FORMAT_SHELL['seat_sep']))
    return '\n'.join(_f(F, 'seat', fields=sep.join(str(x) for x in (s.get('id'), s.get('harness'), s.get('model'),
                                                                     s.get('effort'), s.get('access')) if x),
                         **{k: s.get(k) or '' for k in ('id', 'harness', 'model', 'effort', 'access', 'label')})
                     for s in seats)


def _mount_text(path, sess):
    for base in ([''] if os.path.isabs(path) else [str(ROOT), sess.get('cwd') or '']):
        p = Path(base) / path if base else Path(path)
        try:
            return p.read_text(encoding='utf-8-sig')
        except OSError:
            continue
    return None


FRESH_VARS = ('convention', 'seats', 'access_note', 'mounts', 'pins', 'discussion', 'pending', 'open_items', 'receipt')
RESUME_VARS = ('pin_changes', 'new', 'open_items', 'receipt')
OPEN_ITEMS_MAX = 40


def open_items(rows, st, me, sess, cwd, F) -> str:
    """For a seat that may act (it can mark entries): what is still waiting to be tidied — its own questions to the
    person still open, pin proposals not yet accepted, decisions nobody has pinned, vetoed or acknowledged. Newest
    last, at most OPEN_ITEMS_MAX. Empty for every other seat."""
    if me not in acting_seats(sess):
        return ''
    keep = [e for e in rows if (e.get('kind') == 'ask' and e.get('from') == me and st.get(e['seq']) == 'open')
            or (e.get('kind') == 'pin' and st.get(e['seq']) == 'proposed')
            or (e.get('kind') == 'worklog' and st.get(e['seq']) == 'open')]
    return '\n'.join(render_entry(e, cwd, F) for e in keep[-OPEN_ITEMS_MAX:])


def build_prompt(sid, seat, mode, rows=None, seats=None, receipt=None, trigger_seqs=None, drained=()) -> tuple:
    """Returns (markdown, cursor, notes, images).  cursor = last seq visible at assembly time.
    mode fresh: whole relevant board; resume: increments after lease.cursor; fork: increments after forked_from.seq."""
    d = sdir(sid)
    sess = load_session(sid)
    rows = load_entries(d) if rows is None else rows
    seats = load_seats(d) if seats is None else seats
    cursor = rows[-1]['seq'] if rows else 0
    me, cwd = seat['id'], seat.get('cwd') or sess.get('cwd')
    trust = sess.get('trust') or [HUMAN]
    rtext = kit_text(receipt_policy().get('prompt') or 'prompt.receipt.md').strip() if receipt == 'json' else ''
    st, _ = reduce_entries(rows, trust)
    F = formats_of(sess)
    rel = relevant(rows, me, seat.get('scope') or 'addressed')
    ff = seat.get('forked_from') or {}
    if ff.get('seat'):  # a fork inherits what its source could see up to the fork point
        upto = ff.get('seq')
        src = next((s for s in seats if s.get('id') == ff['seat']), {})
        inherited = {e['seq'] for e in relevant(rows, ff['seat'], src.get('scope') or 'addressed')
                     if upto is None or e['seq'] <= int(upto)}
        mine = {e['seq'] for e in rel}
        rel = [e for e in rows if e['seq'] in mine or e['seq'] in inherited]
    notes = []
    if mode == 'fresh':
        mounts = []
        for mnt in seat.get('mounts') or []:
            txt = _mount_text(mnt, sess)
            if txt is None:
                notes.append(f'mount_missing:{mnt}')
            else:
                mounts.append(txt.strip())
        pins = [e for e in rows if e.get('kind') == 'pin' and st.get(e['seq']) == 'active']
        last_own = max([e['seq'] for e in rows if e.get('from') == me] or [0])
        must = {int(x) for x in (trigger_seqs or ()) if x is not None}
        pending = [e for e in rel if e.get('from') != me and (
            e['seq'] in must or
            (me in (e.get('to') or []) and e['seq'] > last_own) or
            (e.get('kind') == 'ask' and me in (e.get('to') or []) and st.get(e['seq']) == 'open'))]
        pend_seqs = {e['seq'] for e in pending}
        recent = int((sess.get('prompt') or {}).get('recent') or 0)
        disc = [e for e in rel if e['seq'] not in pend_seqs and e.get('kind') != 'pin']
        disc = disc[-recent:] if recent else disc
        ad = load_adapters().get(seat.get('harness')) or {}
        access_meta = (ad.get('access_meta') or {}).get(seat.get('access')) or {}
        v = {'me': me, 'convention': kit_text('convention.md').strip(), 'seats': roster(seats, F),
             'access_note': access_meta.get('prompt'),
             'mounts': '\n\n'.join(mounts), 'pins': '\n'.join(render_entry(e, cwd, F) for e in pins),
             'discussion': '\n\n'.join(render_entry(e, cwd, F) for e in disc),
             'pending': '\n\n'.join(render_entry(e, cwd, F) for e in pending),
             'open_items': open_items(rows, st, me, sess, cwd, F), 'receipt': rtext}
        text = render_template(kit_text('prompt.fresh.md'), v, FRESH_VARS)
        feed = pending
    else:
        if mode == 'fork':
            since = int((seat.get('forked_from') or {}).get('seq') or 0)
        else:
            since = int((seat.get('lease') or {}).get('cursor') or 0)
        st0, _ = reduce_entries([e for e in rows if e['seq'] <= since], trust)
        was = {s for s, v in st0.items() if v == 'active'}
        now = {e['seq'] for e in rows if e.get('kind') == 'pin' and st.get(e['seq']) == 'active'}
        by = {e['seq']: e for e in rows}
        delta = [_f(F, 'pin_added', entry=render_entry(by[s], cwd, F)) for s in sorted(now - was)]
        delta += [_f(F, 'pin_removed', entry=render_entry(by[s], cwd, F)) for s in sorted(was - now)]
        seen = set((seat.get('lease') or {}).get('seen') or []) if mode == 'resume' else set()
        required = set(drained)
        new = [e for e in rel if (e['seq'] > since or e['seq'] in required) and e.get('from') != me and e.get('kind') != 'pin'
               and e['seq'] not in seen]
        v = {'me': me, 'pin_changes': '\n'.join(delta), 'new': '\n\n'.join(render_entry(e, cwd, F) for e in new),
             'open_items': open_items(rows, st, me, sess, cwd, F), 'receipt': rtext}
        text = render_template(kit_text('prompt.resume.md'), v, RESUME_VARS)
        feed = new
    images = list(dict.fromkeys(p for e in feed for p in ref_images(e)))
    return text.strip() + '\n', cursor, notes, images


def preview(sid, seat_id, text=None, fresh=False) -> dict:
    d = sdir(sid)
    seat = get_seat(sid, seat_id)
    adapters = load_adapters()
    mode, reason = plan_mode(seat, fresh, adapters.get(seat.get('harness')))
    rows = list(load_entries(d))
    if text:
        rows.append({'seq': (rows[-1]['seq'] if rows else 0) + 1, 'ts': now_iso(), 'from': HUMAN, 'to': [seat_id],
                     're': None, 'kind': 'msg', 'text': text, 'refs': [], 'data': {}})
    prompt, _, _, images = build_prompt(sid, seat, mode, rows=rows)
    v = seat_view(d, seat, adapters)
    return {'mode': mode, 'reason': reason, 'prompt_chars': len(prompt), 'est_tokens': est_tokens(prompt),
            'lease_ctx_tokens': int((seat.get('metrics') or {}).get('ctx_tokens') or 0) if mode == 'resume' else 0,
            'cache': v['cache'], 'idle_sec': v['idle_sec'], 'images': images, 'prompt': prompt}


# ----------------------------------------------------------------------------------------------------------------------
# probes and content-addressed snapshots

