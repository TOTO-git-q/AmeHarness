"""JSON + legacy `hb-tools` multi-round local tool proxy for web playground drivers.

Stdlib only; reuses `LocalToolset` (from `drivers/llm_api.py`) for read/write/shell
access enforcement and workspace confinement, and `tool_proxy` for legacy fallback.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import time

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from llm_api import LocalToolset  # noqa: E402
from tool_proxy import BLOCK_RX, LABELLED_RX, parse as parse_legacy, strip as strip_legacy  # noqa: E402

_WRITE_ACCESS = {"write", "full", "max"}
_LEGACY_TO_TOOL = {
    "ls": ("list_dir", ("path", "depth")),
    "find": ("find_files", ("glob", "path")),
    "grep": ("grep_files", ("pattern", "path", "glob")),
    "read": ("read_file", ("path", "start_line", "end_line")),
}


def _last_hb_tools_body(reply: str) -> str | None:
    text = reply or ""
    matches = list(BLOCK_RX.finditer(text)) or list(LABELLED_RX.finditer(text))
    if not matches:
        return None
    return matches[-1].group(1)


def _norm_json_item(item) -> tuple[str, dict] | None:
    if not isinstance(item, dict):
        return None
    name = item.get("tool") or item.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    name = name.strip()
    if isinstance(item.get("args"), dict):
        args = dict(item["args"])
    elif isinstance(item.get("arguments"), dict):
        args = dict(item["arguments"])
    else:
        args = {k: v for k, v in item.items() if k not in ("tool", "name")}
    return name, args


def parse_web_tools(reply: str) -> list[tuple[str, dict]] | None:
    """Extract tool invocations from the trailing `hb-tools` block (JSON preferred, legacy fallback)."""
    body = _last_hb_tools_body(reply)
    if body is not None:
        stripped = body.strip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
            except (ValueError, TypeError):
                return None
            raw_items = parsed if isinstance(parsed, list) else [parsed]
            calls = []
            for item in raw_items:
                norm = _norm_json_item(item)
                if norm is not None:
                    calls.append(norm)
            return calls or None

    legacy = parse_legacy(reply)
    if not legacy:
        return None
    calls = []
    for parts in legacy:
        cmd = (parts[0] or "").lower()
        mapping = _LEGACY_TO_TOOL.get(cmd)
        if not mapping:
            continue
        tool_name, keys = mapping
        args = {}
        for idx, val in enumerate(parts[1:]):
            if idx < len(keys):
                if keys[idx] in ("depth", "start_line", "end_line"):
                    try:
                        args[keys[idx]] = int(val)
                    except ValueError:
                        args[keys[idx]] = val
                else:
                    args[keys[idx]] = val
        calls.append((tool_name, args))
    return calls or None


def strip_tool_block(reply: str) -> str:
    return strip_legacy(reply)


def load_tool_prompt(access: str) -> str:
    fname = "aistudio_tools_write.prompt.md" if (access or "").lower() in _WRITE_ACCESS else "aistudio_tools_read.prompt.md"
    return Path(__file__).with_name(fname).read_text(encoding="utf-8").strip()


def run_web_tool_loop(
    ask_fn,
    first_message: str,
    toolset: LocalToolset,
    *,
    access: str,
    on_tool_start=None,
    on_tool_end=None,
    max_rounds: int = 24,
    min_gap_sec: float = 3.0,
    sleep_fn=time.sleep,
) -> str:
    """Send prompt and iterate web model `hb-tools` blocks through LocalToolset until final answer."""
    header = load_tool_prompt(access)
    outbound = f"{header}\n\n{first_message}" if first_message else header
    last_reply = ""
    for round_idx in range(1, max(1, int(max_rounds)) + 1):
        reply = ask_fn(outbound)
        last_reply = reply or ""
        calls = parse_web_tools(last_reply)
        if not calls:
            return last_reply

        blocks = []
        for name, args in calls:
            if on_tool_start:
                on_tool_start(name, args)
            out_str, meta = toolset.execute(name, args)
            if on_tool_end:
                on_tool_end(name, meta)
            if len(out_str) > 24000:
                out_str = out_str[:24000] + "\n…（结果已截断）"
            blocks.append(f"### {name}\n```\n{out_str}\n```")

        outbound = (
            f"[hb-tools 执行结果 · 第 {round_idx} 轮]\n\n"
            + "\n\n".join(blocks)
            + "\n\n请基于以上结果继续；如需再调工具，末尾附新的 hb-tools 代码块，否则直接给出最终答复。"
        )
        if min_gap_sec and min_gap_sec > 0:
            sleep_fn(float(min_gap_sec))

    return strip_tool_block(last_reply)
