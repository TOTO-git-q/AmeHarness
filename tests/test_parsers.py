"""Recorded real streams (2026-11-28, this machine): claude 2.1.332 haiku resume turn, codex 0.169.0 gpt-6-luna,
agy gemini-3.8-flash-low.  Parsed through the same parser classes the kernel uses."""
from pathlib import Path

import board as B

FX = Path(__file__).resolve().parent / 'fixtures'


def run(parser, name):
    p = B.PARSERS[parser]()
    evs = []
    for line in (FX / name).read_text(encoding='utf-8').splitlines():
        evs += p.feed_line(line)
    evs += p.finish()
    return evs


def pick(evs, kind):
    return [e for e in evs if e[0] == kind]


def test_claude_stream_fixture():
    evs = run('claude-stream', 'claude-stream.jsonl')
    assert {e[1] for e in pick(evs, 'handle')} == {'0100722e-74ab-41f3-a6f4-aed7fe9b8d10'}
    assert pick(evs, 'final')[0][1].startswith('2+2 等于 4。') and not pick(evs, 'error')
    turn = [e[2] for e in pick(evs, 'usage') if e[2]['scope'] == 'turn'][-1]
    assert (turn['input'], turn['cache_read'], turn['cache_write'], turn['output']) == (2, 5957, 521, 44)
    assert [e[2] for e in pick(evs, 'usage') if e[2]['scope'] == 'call']
    assert B.extract_markers(pick(evs, 'final')[0][1])[0][0] == 'worklog'


def test_codex_jsonl_fixture():
    evs = run('codex-jsonl', 'codex-jsonl.jsonl')
    assert pick(evs, 'handle')[0][1] == '01a22208-8769-70f3-b269-f0c111358b00'
    assert pick(evs, 'final') == [('final', '3 + 3 = 6.', {})]
    u = pick(evs, 'usage')[0][2]
    assert (u['input'], u['cache_read'], u['cache_write'], u['output']) == (15010 - 11648, 11648, 0, 12)


def test_agy_stream_fixture():
    evs = run('agy-stream', 'agy-stream.jsonl')
    assert pick(evs, 'handle')[0][1] == '37fb0cb1-5263-43f9-aa30-9b456adf678d'
    assert pick(evs, 'final')[0][1] == '4 + 4 equals 8.\n'
    assert ''.join(e[1] for e in pick(evs, 'text')) == '4 + 4 equals 8.\n'
    turn = [e[2] for e in pick(evs, 'usage') if e[2]['scope'] == 'turn'][0]
    assert (turn['input'], turn['cache_read'], turn['output']) == (10193, 0, 8)
    assert not pick(evs, 'tool')  # user_input / agent_response steps are not tools


def test_text_parser_and_garbage_lines():
    p = B.TextParser()
    for line in ('a', '', 'b'):
        p.feed_line(line)
    assert p.finish() == [('final', 'a\n\nb', {})]
    p = B.ClaudeStream()
    assert p.feed_line('not json') == [('text', 'not json', {'raw': True})]
    assert p.feed_line('') == [] and p.feed_line('[1,2]') == []
