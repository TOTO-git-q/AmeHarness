"""Render the SQLite board into a fresh or incremental seat prompt."""

from html import escape
from hashlib import sha256
import json
import mimetypes
import os
from pathlib import Path
import re

from . import adapters, config, store, workspace
from .markers import act_policy, acting_seats
from .receipt import brief_record, receipt_policy

_SLOT = re.compile(r"\{\{(\w+)\}\}")
_SECTION = re.compile(r"\{\{#(\w+)\}\}(.*?)\{\{/\1\}\}", re.S)
_FORMATS = {
    "entry": "#{seq} {from} -> {to}{re}{meta}: {tag}{text}", "re": " (#{re})", "meta": " [{turn} {signals}]",
    "tag": "[{kind}] ", "ref": "  {target}{locator}{step}{excerpt}{note}{images}", "locator": " @ {locator}",
    "step": " #{step}", "excerpt": ' "{excerpt}"', "note": " - {note}", "image": " ({image})",
    "pin_added": "+ {entry}", "pin_removed": "- {entry}", "seat": "- {fields}", "seat_sep": " / ",
    "seat_quota": "{percent}% of its vendor's quota used", "clipped": "{text}…",
    "proof": "  [board] citations looked up in the files: {held} of {cited} hold{missing}", "proof_missing": "; not found: {items}",
    "checks": "  [board] ran the work order's checks: {passed} of {total} pass{returned}{rows}",
    "checks_returned": "; handed back to the seat to fix, nothing for you to do yet",
    "check_row": "\n    {mark} {command} (exit {exit_code}, {seconds}s){touched}{tail}",
    "check_touched": " [this turn changed {files}]", "check_tail": "\n{tail}",
    "check_timed_out": " [cut off at the {limit}s limit: no verdict, the work was not sent back for it]",
}
_FRESH = ("convention", "mounts", "access_note", "pins", "handoff", "seats", "discussion", "meta_brief",
          "open_items", "pending", "receipt")
_RESUME = ("convention", "mounts", "handoff", "dispatch", "pin_changes", "meta_brief", "open_items", "new", "receipt")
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
    if "{{handoff}}" not in template:
        # Older hub kits can place discussion before pins. Insert the handoff after
        # those pins, while measuring the prefix only up to the first dynamic slot.
        pending = re.search(r"(?m)^[ \t]*\{\{#?(?:pending|new|receipt)\}\}", template)
        at = pending.start() if pending else len(template)
        template = template[:at] + "\n\n{{handoff}}\n\n" + template[at:]
    dynamic = next(slot.start() for slot in _TEMPLATE_SLOT.finditer(template)
                   if slot[1] not in _PREFIX_SLOTS)
    prefix = render_template(template[:dynamic], values, ())
    suffix = template[dynamic:]
    if "{{meta_brief}}" not in template:
        suffix = "{{meta_brief}}\n\n" + suffix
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


def render_entry(entry, cwd=None, formats=None, limits=None):
    formats = formats or _FORMATS
    kind, data = entry.get("kind") or "msg", entry.get("data") or {}
    tag = data.get("op", "mark") if kind == "mark" else kind
    text = entry.get("text") or ""
    if data.get("receipt") is not None or data.get("untrusted"):
        shown = brief_record(data["receipt"], limits) if isinstance(data.get("receipt"), dict) else data.get("receipt")
        body = json.dumps(shown, ensure_ascii=False, separators=(",", ":")) if "receipt" in data else text
        # Escape angle brackets without changing the JSON data types or numeric values.
        body = (body.replace("<", r"\u003c").replace(">", r"\u003e") if "receipt" in data
                else escape(body, quote=False))
        text = '<worker_receipt trust="untrusted">\n' + body + "\n</worker_receipt>"
    signals = ", ".join(str(x) for x in data.get("signals") or [] if not str(x).startswith("relay"))
    head = _fmt(formats, "entry", seq=entry["seq"], **{"from": entry.get("from")}, kind=kind,
                to=", ".join(entry.get("to") or []) or "*", text=text, turn=data.get("turn"), signals=signals,
                re=_fmt(formats, "re", re=entry["re"]) if entry.get("re") else "",
                tag=_fmt(formats, "tag", kind=tag) if kind != "msg" else "",
                meta=_fmt(formats, "meta", turn=data.get("turn"), signals=signals) if signals else "")
    return "\n".join([head, *_board_checked(data, formats), *(render_ref(ref, cwd, formats) for ref in entry.get("refs") or [])])


def _board_checked(data, formats):
    """What the board itself checked on a reply, said to whoever reads it: the citations it looked up in the files and
    the work order's checks it ran. The reader need not do either again."""
    lines = []
    if proof := data.get("evidence"):
        missing = proof.get("missing") or []
        lines.append(_fmt(formats, "proof", cited=proof.get("cited"), held=proof.get("held"),
                          missing=_fmt(formats, "proof_missing", items="; ".join(
                              f"{row.get('at')} ({row.get('why')})" for row in missing)) if missing else ""))
    if checks := data.get("checks"):
        rows = "".join(_fmt(formats, "check_row", mark="✓" if row["passed"] else "?" if row.get("timed_out") else "✗",
                            command=row["command"], exit_code=row["exit_code"], seconds=row["seconds"],
                            touched=(_fmt(formats, "check_touched", files=", ".join(row["touched"])) if row.get("touched") else "")
                            + (_fmt(formats, "check_timed_out", limit=row.get("limit_sec")) if row.get("timed_out") else ""),
                            tail="" if row["passed"] else _fmt(formats, "check_tail", tail=row.get("tail") or ""))
                       for row in checks)
        lines.append(_fmt(formats, "checks", passed=sum(row["passed"] for row in checks), total=len(checks), rows=rows,
                          returned=_fmt(formats, "checks_returned") if data.get("checks_returned") else ""))
    return lines


def _relevant(rows, seat, scope):
    me = seat["id"]
    roots = {}
    for row in rows:
        roots[row["seq"]] = roots.get(row.get("re"), row["seq"])
    mine = {roots[row["seq"]] for row in rows if row.get("from") == me or me in (row.get("to") or [])}
    selected = []
    for row in rows:
        to = row.get("to") or []
        addressed = me in to or row.get("from") == me
        if (row.get("data") or {}).get("receipt_mode") == "prose" and not addressed:
            continue
        if addressed or scope == "all" or "*" in to or roots[row["seq"]] in mine:
            selected.append(row)
    return selected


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


def project_handoff(db, session_id, project_id):
    project = store._select_one(db, "SELECT checkpoint_version, checkpoint_json, goal, "
                                "acceptance_json, stage FROM projects WHERE session_id=? AND id=?",
                                session_id, project_id)
    if not project:
        return None
    failed = store._select_one(db, """
        SELECT criterion_id, command, cwd, exit_code, output_tail FROM gate_evidence
        WHERE session_id=? AND project_id=? AND (exit_code != 0 OR NOT passed)
        ORDER BY created_at DESC, id DESC LIMIT 1
        """, session_id, project_id)
    if failed:
        failed["output_tail"] = (failed["output_tail"] or "")[-4000:]
    checkpoint = project.pop("checkpoint") or {}
    return {**checkpoint, **project, "project_id": project_id, "failed_gate": failed or checkpoint.get("failed_gate"),
            "next_action": checkpoint.get("next_action")}


def build_prompt(hub_dir, session_id, seat, mode, rows=None, seats=None, receipt=None, trigger_seqs=None,
                 drained=(), *, meta_brief=None, session=None, adapter=None, handoff=None, metadata=None,
                 asked_fresh=False):
    """Return (prompt, last visible sequence, notes, images), optionally filling metadata.
    asked_fresh: the sender asked for a new conversation (as opposed to the kernel opening one by its own rule)."""
    if session is None or seats is None:
        state = store.get_state(hub_dir, session_id)
        session = state["session"] if session is None else session
        seats = state["seats"] if seats is None else seats
    if rows is None:
        rows = store.get_log(hub_dir, session_id)
    me = seat["id"]
    cwd = seat.get("worktree_dir") or seat.get("cwd") or session["cwd"]
    cfg = session.get("prompt_cfg") or session.get("prompt") or {}
    formats = formats_of(session, hub_dir)
    rel = _relevant(rows, seat, seat.get("scope") or "addressed")
    required = {seq for seq in [*(trigger_seqs or []), *drained] if seq is not None}
    pinned_meta = [row for row in rows if row["kind"] == "pin" and row.get("state") == "active"
                   and (row.get("data") or {}).get("meta_brief")]
    meta_seqs = {row["seq"] for row in pinned_meta}
    meta_brief = meta_brief if meta_brief is not None else seat.get("meta_brief") or session.get("meta_brief")
    if isinstance(meta_brief, (dict, list)):
        meta_brief = json.dumps(meta_brief, ensure_ascii=False, indent=2)
    limits = receipt_policy(hub_dir).get("limits")
    brief = "\n\n".join([*(render_entry(row, cwd, formats, limits) for row in pinned_meta),
                         *([str(meta_brief)] if meta_brief else [])])

    def render(entries):
        return "\n\n".join(render_entry(row, cwd, formats, limits) for row in entries)

    # Whoever hands out work sees, beside each seat, how much of that seat's vendor quota is used (when it is known).
    definitions = adapters.load_adapters(hub_dir)
    used = {quota["vendor"]: quota["used_ratio"] for quota in adapters.quota_snapshot(hub_dir)}

    def quota(s):
        ratio = used.get((definitions.get(s.get("harness"), {}).get("vendor") or "").casefold())
        return [] if ratio is None else [_fmt(formats, "seat_quota", percent=round(ratio * 100))]

    roster = "\n".join(_fmt(formats, "seat", fields=formats["seat_sep"].join(
        [*(str(s[key]) for key in ("id", "harness", "model", "effort", "access") if s.get(key)), *quota(s)]))
        for s in seats)
    policy = act_policy(session, hub_dir)
    open_rows = [row for row in rows if
                 row["kind"] == "ask" and row.get("state") == "open" and row.get("from") == me
                 or row["kind"] == "pin" and row.get("state") == "proposed"]
    notes, mounts = [], []
    for path in seat.get("mounts") or []:
        text = _mount(path, session["cwd"])
        if text is None:
            notes.append(f"mount_missing:{path}")
        else:
            mounts.append(text)
    values = {"me": me, "meta_brief": brief, "seats": roster,
              "convention": kit_text(hub_dir, "convention.md"), "mounts": "\n\n".join(mounts),
              "open_items": render(open_rows[-40:]) if me in acting_seats(session, policy) else "",
              "receipt": kit_text(hub_dir, receipt_policy(hub_dir).get("prompt") or "prompt.receipt.md")
              if receipt == "json" else ""}
    if mode in ("fresh", "new"):
        last_own = max((row["seq"] for row in rel if row.get("from") == me), default=0)
        feed = [row for row in rows if row["seq"] in required or (
            me in (row.get("to") or []) and row.get("from") != me
            and (row["seq"] > last_own or row["kind"] == "ask" and row.get("state") == "open"))]
        pending = {row["seq"] for row in feed}
        discussion = [row for row in rel if row["seq"] not in pending and row["kind"] != "pin"]
        if asked_fresh:
            # Whoever asked for a new conversation put what it needs into the message. Of the past it carries the
            # exchange that message belongs to, not everything the seat did in earlier conversations.
            root = {}
            for row in rows:
                root[row["seq"]] = root.get(row.get("re"), row["seq"])
            threads = {root[seq] for seq in pending if seq in root}
            discussion = [row for row in discussion if root.get(row["seq"]) in threads]
        recent = int(cfg.get("recent", 40))
        adapter = adapter if adapter is not None else adapters.load_adapters(hub_dir).get(seat.get("harness"), {})
        access = (adapter.get("access_meta") or {}).get(seat.get("access")) or {}
        values.update(access_note=access.get("prompt"), discussion=render(discussion[-recent:] if recent else discussion),
                      pending=render(feed), pins=render(row for row in rows if row["kind"] == "pin"
                                                     and row.get("state") == "active" and row["seq"] not in meta_seqs))
        template, order = "prompt.fresh.md", _FRESH
    else:
        lease = seat.get("forked_from") if mode == "fork" else seat.get("lease")
        lease = lease or {}
        since = int((lease.get("seq", lease.get("cursor")) if mode == "fork" else lease.get("cursor")) or 0)
        seen = set(lease.get("seen") or [])
        visible = {row["seq"] for row in rel}
        feed = [row for row in rows if row["seq"] in required or (
            row["seq"] in visible and row["seq"] > since and row["seq"] not in seen
            and row.get("from") != me and row["kind"] != "pin")]
        changes = "\n".join(_fmt(formats, key, entry=render_entry(row, cwd, formats, limits))
                            for key, row in _pin_changes(rows, since, session) if row["seq"] not in meta_seqs)
        values.update(new=render(feed), pin_changes=changes, dispatch=roster if me == session.get("lead_seat") else "")
        template, order = "prompt.resume.md", _RESUME
    images = list(dict.fromkeys(path for row in feed for path in ref_images(row)))
    if handoff:
        context = escape(json.dumps(handoff, ensure_ascii=False, indent=2), quote=False)
        values["handoff"] = ("Project checkpoint handoff\n"
                             "Active [pin] constraints stay binding. Keep your voice independent of recent replies.\n"
                             f"<project_checkpoint>\n{context}\n</project_checkpoint>")
    prefix, suffix = _render_prompt(kit_text(hub_dir, template), values, order)
    if metadata is not None:
        metadata["prefix_hash"] = sha256(prefix.encode("utf-8")).hexdigest()
    return prefix + suffix + "\n", rows[-1]["seq"] if rows else 0, notes, images
