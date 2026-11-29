import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('import_claude_session', ROOT / 'tools' / 'import_claude_session.py')
imp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(imp)


def test_turns_keep_the_persons_words_and_the_last_reply_of_each_turn(tmp_path):
    shot = tmp_path / 'shot.webp'
    shot.write_bytes(b'img')
    rows = [
        {'type': 'user', 'timestamp': 't1', 'message': {'content': 'what is this?'}},
        {'type': 'user', 'isMeta': True, 'message': {'content': [{'type': 'text', 'text': f'[Image: source: {shot}]'}]}},
        {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'let me look'},
                                                      {'type': 'tool_use', 'name': 'Read', 'input': {}}]}},
        {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'content': 'file body'}]}},
        {'type': 'assistant', 'timestamp': 't2', 'message': {'content': [{'type': 'text', 'text': 'It is X.'}]}},
        {'type': 'user', 'message': {'content': [{'type': 'text', 'text': '<system-reminder>noise</system-reminder>'}]}},
        {'type': 'user', 'isSidechain': True, 'message': {'content': 'subagent prompt'}},
        {'type': 'user', 'timestamp': 't3', 'message': {'content': [
            {'type': 'text', 'text': '<pasted_content id="a1">\nlog line\n</pasted_content>\nwhat now?'}]}},
        {'type': 'assistant', 'timestamp': 't4', 'message': {'content': [{'type': 'text', 'text': 'Do Y.'}]}},
    ]
    f = tmp_path / 's.jsonl'
    f.write_text('\n'.join(json.dumps(r) for r in rows) + '\nnot json\n', encoding='utf-8')
    got = imp.turns(f)
    assert [(r[0], r[1]) for r in got] == [('you', 'what is this?'), ('them', 'It is X.'),
                                          ('you', 'log line\n\nwhat now?'), ('them', 'Do Y.')]
    assert got[0][2] == [str(shot)] and got[0][3] == 't1'
