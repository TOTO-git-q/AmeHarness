"""Render the SQLite board into a fresh or incremental seat prompt."""

from hashlib import sha256
import mimetypes
import os
from pathlib import Path
import re

from . import adapters, config, jobs, orders, store, workspace

_SLOT = re.compile(r"\{\{(\w+)\}\}")
_SECTION = re.compile(r"\{\{#(\w+)\}\}(.*?)\{\{/\1\}\}", re.S)
_FORMATS = {
    "entry": "#{seq} {from} -> {to}{re}{meta}: {tag}{text}", "re": " (#{re})", "meta": " [{turn} {signals}]",
    "tag": "[{kind}] ", "ref": "  {target}{locator}{step}{excerpt}{note}{images}", "locator": " @ {locator}",
    "step": " #{step}", "excerpt": ' "{excerpt}"', "note": " - {note}", "image": " ({image})",
    "pin_added": "+ {entry}", "pin_removed": "- {entry}", "seat": "- {fields}", "seat_sep": " / ",
    "seat_quota": "{percent}% of its vendor's quota used", "clipped": "{text}…",
    "proof": "  [board] citations looked up in the files: {held} of {cited} hold{missing}", "proof_missing": "; not found: {items}",
}
_FRESH = ("convention", "mounts", "access_note", "pins", "seats", "order", "open_items", "pending")
_RESUME = ("convention", "mounts", "dispatch", "pin_changes", "order", "open_items", "new")
_PREFIX_SLOTS = {"convention", "mounts", "access_note", "pins", "me"}
_TEMPLATE_SLOT = re.compile(r"\{\{#?(\w+)\}\}")


def kit_text(hub_dir, name):
    name = config.path_component(name)
    for path in (config.hub(hub_dir) / name, config.KIT / name):
        try:
            return config.native_path(path).read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            continue
    return ""


def render_template(template, values, order):
    def val(key):
        return str(values.get(key) or "").strip("\n")

    if not template.strip():
        return "\n\n".join(val(key) for key in order if val(key).strip())
    skeleton = _SECTION.sub(lambda m: m[2] if val(m[1]).strip() else "", template)
    skeleton = re.sub(r"(?m)^[ \t]*\{\{(\w+)\}\}[ \t]*$\n?",
                      lambda m: m[0] if val(m[1]).strip() else "", skeleton)
    return _SLOT.sub(lambda m: val(m[1]), re.sub(r"\n{3,}", "\n\n", skeleton)).strip()


def _render_prompt(template, values, order):
    if not template.strip():
        template = "\n\n".join("{{" + key + "}}" for key in order)
    dynamic = next((slot.start() for slot in _TEMPLATE_SLOT.finditer(template)
                    if slot[1] not in _PREFIX_SLOTS), len(template))
    prefix = render_template(template[:dynamic], values, ())
    suffix = template[dynamic:]
    return prefix + "\n\n" if prefix else "", render_template(suffix, values, ())


class _Blank(dict):
    def __missing__(self, key):
        return ""


def formats_of(session, hub_dir=None):
    cfg = session.get("prompt_cfg") or session.get("prompt") or {}
    defaults = config.dflt("prompt", fallback={}, hub_dir=hub_dir)
    return {**_FORMATS, **(defaults.get("formats") or {}), **(cfg.get("formats") or {}),
            "_excerpt_chars": int(cfg.get("excerpt_chars", defaults.get("excerpt_chars", 0)))}


def _fmt(formats, key, **values):
    try:
        return formats[key].format_map(_Blank(values))
    except (ValueError, IndexError, AttributeError, KeyError):
        return _FORMATS[key].format_map(_Blank(values))


def _is_image(path):
    return (mimetypes.guess_type(str(path))[0] or "").startswith("image/")


def ref_images(entry):
    for ref in entry.get("refs") or []:
        if not isinstance(ref, dict):
            continue
        for path in (ref.get("image"), ref.get("path") if _is_image(ref.get("path")) else None):
            if isinstance(path, str) and os.path.isabs(path) and config.native_path(path).is_file():
                yield str(Path(path))


def render_ref(ref, cwd, formats):
    if not isinstance(ref, dict):
        return _fmt(formats, "ref", target=ref)
    path = str(ref.get("path") or ref.get("url") or ref.get("image") or "?")
    if cwd and os.path.isabs(path) and workspace.under(path, cwd):
        path = os.path.relpath(path, cwd)
    excerpt = str(ref.get("excerpt") or "")
    limit = formats.get("_excerpt_chars")
    if limit and len(excerpt) > limit:
        excerpt = _fmt(formats, "clipped", text=excerpt[:max(0, limit - 1)])
    fields = {key: _fmt(formats, key, **{key: value}) if value not in ("", None) else ""
              for key, value in (("locator", ref.get("locator")), ("step", ref.get("step")),
                                 ("excerpt", excerpt), ("note", ref.get("note")))}
    return _fmt(formats, "ref", target=path.replace("\\", "/"), **fields,
                images="".join(_fmt(formats, "image", image=image)
                               for image in dict.fromkeys(ref_images({"refs": [ref]}))))


def render_entry(entry, cwd=None, formats=None):
    formats = formats or _FORMATS
    kind, data = entry.get("kind") or "msg", entry.get("data") or {}
    tag = data.get("op", "mark") if kind == "mark" else kind
    text = entry.get("text") or ""
    signals = ", ".join(str(value) for value in data.get("signals") or [])
    head = _fmt(formats, "entry", seq=entry["seq"], **{"from": entry.get("from")}, kind=kind,
                to=", ".join(entry.get("to") or []) or "*", text=text, turn=data.get("turn"), signals=signals,
                re=_fmt(formats, "re", re=entry["re"]) if entry.get("re") else "",
                tag=_fmt(formats, "tag", kind=tag) if kind != "msg" else "",
                meta=_fmt(formats, "meta", turn=data.get("turn"), signals=signals) if signals else "")
    return "\n".join([head, *_board_checked(data, formats), *(render_ref(ref, cwd, formats) for ref in entry.get("refs") or [])])


def _board_checked(data, formats):
    lines = []
    if proof := data.get("evidence"):
        missing = proof.get("missing") or []
        lines.append(_fmt(formats, "proof", cited=proof.get("cited"), held=proof.get("held"),
                          missing=_fmt(formats, "proof_missing", items="; ".join(
                              f"{row.get('at')} ({row.get('why')})" for row in missing)) if missing else ""))
    return lines


def _pin_changes(rows, since, session):
    was = set()
    for row in rows:
        if row["seq"] > since:
            break
        if row["kind"] == "pin" and row.get("from") in (session.get("trust") or ["you"]):
            was.add(row["seq"])
        if row["kind"] == "mark":
            op = (row.get("data") or {}).get("op")
            if op == "accept":
                was.add(row.get("re"))
            elif op in ("unpin", "veto", "dismiss"):
                was.discard(row.get("re"))
    pins = {row["seq"]: row for row in rows if row["kind"] == "pin"}
    now = {seq for seq, row in pins.items() if row.get("state") == "active"}
    return [(key, pins[seq]) for key, seqs in (("pin_added", now - was), ("pin_removed", was - now))
            for seq in sorted(s for s in seqs if s in pins)]


def _mount(path, cwd):
    options = [Path(path)] if Path(path).is_absolute() else [config.ROOT / path, Path(cwd) / path]
    for option in options:
        try:
            return config.native_path(option).read_text(encoding="utf-8-sig").strip()
        except (OSError, UnicodeError):
            continue
    return None


def _order_card(db, sid, name, formats):
    order = orders._get(db, sid, name)
    rows = []
    for command in order["checks"]:
        kept = jobs.verdict(db, sid, command=command, tree=order["candidate_tree"])
        if kept:
            verdict = "passed" if kept["passed"] else "failed"
        else:
            last = store._select_one(db, "SELECT result FROM jobs WHERE session_id=? AND kind='check' AND command=? "
                                     "AND key=? AND status='done' ORDER BY id DESC LIMIT 1",
                                     sid, command, order["candidate_tree"])
            verdict = last["result"] if last else "missing"
        rows.append((command, verdict))
    checks = _fmt(formats, "order_checks", rows="\n".join(
        _fmt(formats, "order_check_row", command=command) for command, _ in rows)) if rows else ""
    marks = formats["verdict_marks"]
    verdicts = _fmt(formats, "order_verdicts", rows="\n".join(
        _fmt(formats, "order_verdict_row", mark=marks[verdict], command=command) for command, verdict in rows
    )) if any(verdict != "missing" for _, verdict in rows) else ""
    hand_back = order["hand_back"]
    return _fmt(formats, "order", name=name, goal=order["goal"], body=order["body"] or "", checks=checks,
                verdicts=verdicts, returns=_fmt(formats, "order_returns", returns_left=order["returns_left"]),
                hand_back=_fmt(formats, "order_hand_back", **hand_back) if hand_back else "")


def build_prompt(hub_dir, session_id, seat, mode, *, turn=None, session=None, adapter=None, metadata=None):
    """Return the seat prompt, its board cursor, signals and referenced images."""
    me = seat["id"]
    with store._read_snapshot(hub_dir) as db:
        if session is None:
            session = store._select_one(db, "SELECT * FROM sessions WHERE id=?", session_id)
        rows = store.get_log(hub_dir, session_id, conn=db)
        seats = store._select_all(db, "SELECT * FROM seats WHERE session_id=? ORDER BY id", session_id)
        formats = formats_of(session, hub_dir)
        name = (turn or {}).get("order_name")
        order = _order_card(db, session_id, name, formats) if name else ""
    indexed = {row["seq"]: row for row in rows}
    feed = [indexed[seq] for seq in (turn or {}).get("drained") or [] if seq in indexed]
    cwd = seat.get("cwd") or session["cwd"]

    def render(entries):
        return "\n\n".join(render_entry(row, cwd, formats) for row in entries)

    definitions = adapters.load_adapters(hub_dir)
    used = {quota["vendor"]: quota["used_ratio"] for quota in adapters.quota_snapshot(hub_dir)}

    def quota(s):
        ratio = used.get((definitions.get(s.get("harness"), {}).get("vendor") or "").casefold())
        return [] if ratio is None else [_fmt(formats, "seat_quota", percent=round(ratio * 100))]

    roster = "\n".join(_fmt(formats, "seat", fields=formats["seat_sep"].join(
        [*(str(s[key]) for key in ("id", "harness", "model", "effort", "access") if s.get(key)), *quota(s)]))
        for s in seats)
    open_rows = [row for row in rows if row["kind"] == "ask" and row.get("state") == "open"
                 and (row["from"] == me or me in row["to"]) or row["kind"] == "pin" and row.get("state") == "proposed"]
    notes, mounts = [], []
    for path in seat.get("mounts") or []:
        text = _mount(path, session["cwd"])
        if text is None:
            notes.append(f"mount_missing:{path}")
        else:
            mounts.append(text)
    convention = kit_text(hub_dir, "convention.md")
    if name:
        worker = config.dflt("prompt", "order_text", hub_dir=hub_dir)
        convention = "\n\n".join([convention.rstrip(), kit_text(hub_dir, worker)])
    values = {"me": me, "seats": roster, "convention": convention, "mounts": "\n\n".join(mounts),
              "open_items": render(open_rows), "order": order}
    if mode in ("fresh", "new"):
        adapter = adapter if adapter is not None else definitions.get(seat.get("harness"), {})
        access = (adapter.get("access_meta") or {}).get(seat.get("access")) or {}
        values.update(access_note=access.get("prompt"), pending=render(feed),
                      pins=render(row for row in rows if row["kind"] == "pin" and row.get("state") == "active"))
        template, slots = "prompt.fresh.md", _FRESH
    else:
        lease = (seat.get("forked_from") if mode == "fork" else seat.get("lease")) or {}
        since = int((lease.get("seq", lease.get("cursor")) if mode == "fork" else lease.get("cursor")) or 0)
        changes = "\n".join(_fmt(formats, key, entry=render_entry(row, cwd, formats))
                            for key, row in _pin_changes(rows, since, session))
        values.update(new=render(feed), pin_changes=changes, dispatch=roster if me == session.get("lead_seat") else "")
        template, slots = "prompt.resume.md", _RESUME
    images = list(dict.fromkeys(path for row in feed for path in ref_images(row)))
    prefix, suffix = _render_prompt(kit_text(hub_dir, template), values, slots)
    if metadata is not None:
        metadata["prefix_hash"] = sha256(prefix.encode("utf-8")).hexdigest()
    return prefix + suffix + "\n", rows[-1]["seq"] if rows else 0, notes, images
