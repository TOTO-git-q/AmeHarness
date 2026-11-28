#!/usr/bin/env bash
# Dispatch one Opus worker on this repo. Usage: tools/dispatch_opus.sh <name>
# Reads the UTF-8 prompt from .dispatch/<name>.prompt.md (stdin), writes the raw stream to
# .dispatch/<name>.events.jsonl and the final answer to .dispatch/<name>.result.md.
set -u
name="$1"
root="$(cd "$(dirname "$0")/.." && pwd)"
claude="${APPDATA//\\//}/npm/node_modules/@anthropic-ai/claude-code/bin/claude.exe"
unset CLAUDECODE CLAUDE_CODE_ENTRYPOINT CLAUDE_CODE_CHILD_SESSION CLAUDE_CODE_SESSION_ID CLAUDE_PID CLAUDE_EFFORT CLAUDE_CODE_MESSAGING_SOCKET CLAUDE_CODE_MESSAGING_TOKEN CLAUDE_CODE_CHILD_NOTES_DIR CLAUDE_CODE_SESSION_ATTENDED CLAUDE_CODE_SAFE_MODE CLAUDE_CODE_DISABLE_CLAUDE_MDS
cd "$root" || exit 2
# OPUS_ADD_DIRS="C:\a;E:\b" adds extra readable directories. OPUS_MODEL / OPUS_EFFORT override the defaults.
extra=()
IFS=';' read -ra _dirs <<< "${OPUS_ADD_DIRS:-}"
for d in "${_dirs[@]}"; do [ -n "$d" ] && extra+=(--add-dir "$d"); done
"$claude" -p --model "${OPUS_MODEL:-opus}" --effort "${OPUS_EFFORT:-high}" --safe-mode --no-session-persistence \
  --permission-mode acceptEdits --permission-prompts none \
  --allowedTools Read,Write,Edit,Glob,Grep,Bash \
  --add-dir "$(cygpath -w "$root")" "${extra[@]}" \
  --output-format stream-json --verbose \
  < ".dispatch/$name.prompt.md" > ".dispatch/$name.events.jsonl" 2> ".dispatch/$name.stderr.log"
rc=$?
python - "$root/.dispatch/$name.events.jsonl" "$root/.dispatch/$name.result.md" <<'PY'
import json, sys
src, dst = sys.argv[1], sys.argv[2]
result, last_text = None, ''
for line in open(src, encoding='utf-8', errors='replace'):
    try:
        ev = json.loads(line)
    except Exception:
        continue
    if ev.get('type') == 'result':
        result = ev
    elif ev.get('type') == 'assistant':
        for b in (ev.get('message') or {}).get('content') or []:
            if b.get('type') == 'text':
                last_text = b.get('text', '')
text = (result or {}).get('result') or last_text
open(dst, 'w', encoding='utf-8').write(text or '(no result)')
u = (result or {}).get('usage') or {}
print('turns=%s cost=%s is_error=%s' % ((result or {}).get('num_turns'), (result or {}).get('total_cost_usd'), (result or {}).get('is_error')))
PY
echo "dispatch $name exit=$rc"
exit $rc
