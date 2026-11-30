"""drivers/tool_proxy.py: read-only local tools for a text-only model, over a plain-text protocol.

The person (2026-11-30): 在驱动里加一层本地只读工具代理循环，约定纯文本协议让网页版 Gemini 可以在一轮里批量发起列目录、搜代码、
按行读文件等只读请求 … 沿用现有的工作目录白名单和 deny_ext 过滤规则，并加上最大轮次与返回长度上限防止频繁刷页触发风控."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'drivers'))
import tool_proxy as T  # noqa: E402

DENY = ['.csv', '.env']


@pytest.fixture
def tree(tmp_path):
    work, outside = tmp_path / 'work', tmp_path / 'outside'
    (work / 'src').mkdir(parents=True)
    (work / 'docs').mkdir()
    (work / 'node_modules' / 'lib').mkdir(parents=True)
    outside.mkdir()
    (work / 'src' / 'app.py').write_text('import os\n\ndef main():\n    return 1\n', encoding='utf-8')
    (work / 'docs' / 'plan.md').write_text('\n'.join(f'第 {i} 行' for i in range(1, 501)), encoding='utf-8')
    (work / 'docs' / 'my notes.md').write_text('def main in a note', encoding='utf-8')
    (work / 'rows.csv').write_text('def main,1', encoding='utf-8')
    (work / 'blob.dat').write_bytes(b'def main\x00\x01')
    (work / 'node_modules' / 'lib' / 'x.js').write_text('def main', encoding='utf-8')
    (outside / 'secret.txt').write_text('top secret', encoding='utf-8')
    return work, outside


def proxy(work, **limits):
    return T.ToolProxy([str(work)], deny_ext=DENY, limits=limits)


def test_parse_reads_the_block_in_both_shapes_and_nothing_else():
    assert T.parse('就这样吧，最终答复。') is None
    fenced = '先看看\n```hb-tools\nls src 2\n# 注释不算\nread "docs/my notes.md" 1 5\nrm -rf /\n```'
    assert T.parse(fenced) == [['ls', 'src', '2'], ['read', 'docs/my notes.md', '1', '5'], ['?', 'rm -rf /']]
    labelled = '说明\n\nhb-tools\n\n```\ngrep "def main" . *.py\n```\n'  # how the web page's markdown shows it
    assert T.parse(labelled) == [['grep', 'def main', '.', '*.py']]
    assert T.strip(fenced) == '先看看' and T.strip(labelled) == '说明'
    assert T.parse('```python\nprint(1)\n```') is None  # an ordinary code block is not a request
    # what the real page gives (2026-11-30): the name is gone ("Code snippet"), a bare last block of tool lines counts
    bare = '先在 src 里找。\n\n```\nfind *.py src\ngrep # src *.py\n```'
    assert T.parse(bare) == [['find', '*.py', 'src'], ['grep', '#', 'src', '*.py']] and T.strip(bare) == '先在 src 里找。'
    assert T.parse('结论如上。示例：\n\n```\nls -la\n```') is None  # a shell example with flags is an answer
    assert T.parse('```\nread a.py\n```\n后面还有话') is None  # only a block that ends the reply
    two = '```python\nprint(1)\n```\n然后\n```\nread a.py 1 5\n```'
    assert T.parse(two) == [['read', 'a.py', '1', '5']] and T.strip(two) == '```python\nprint(1)\n```\n然后'


def test_the_four_tools(tree):
    work, _ = tree
    p = proxy(work)
    listing = p.ls('.', '2')
    assert 'src/' in listing and 'src/app.py' in listing and 'rows.csv' in listing and '（不读）' in listing
    assert 'node_modules' not in listing  # tool and cache folders are not entered
    assert p.find('*.py') == 'src/app.py'
    assert p.grep('def main') == 'docs/my notes.md:1: def main in a note\nsrc/app.py:3: def main():'  # no csv, no binary
    assert p.grep('def main', 'src', '*.py') == 'src/app.py:3: def main():'
    out = p.read('docs/plan.md', '2', '3')
    assert out.startswith('（第 2–3 行，共 500 行）') and '2| 第 2 行' in out and '3| 第 3 行' in out
    assert p.read('docs/plan.md', '600') == '（文件只有 500 行）'
    assert '（第 1–300 行' in p.read('docs/plan.md')  # one read is capped


def test_nothing_outside_the_allowed_folders_and_no_denied_or_binary_file(tree):
    work, outside = tree
    p = proxy(work)
    for raw in ('../outside/secret.txt', str(outside / 'secret.txt')):
        with pytest.raises(T.Refused, match='不在这个席位能看的文件夹里'):
            p.read(raw)
    with pytest.raises(T.Refused, match='数据表和密钥类文件不读'):
        p.read('rows.csv')
    with pytest.raises(T.Refused, match='二进制文件'):
        p.read('blob.dat')
    both = T.ToolProxy([str(work), str(outside)], deny_ext=DENY)  # an added folder is visible, by its full path
    assert '1| top secret' in both.read(str(outside / 'secret.txt'))


def test_a_round_is_capped_and_bad_lines_answered(tree):
    work, _ = tree
    p = proxy(work, max_requests=3, max_chars_per_result=80, max_chars_per_round=150)
    res = p.run([['read', 'docs/plan.md'], ['read', 'rows.csv'], ['?', 'cat x'], ['ls', '.']])
    assert len(res) == 4 and res[-1][1] == '（这一轮最多 3 个请求，其余的没执行）'
    assert res[0][1].endswith('…（这一项结果太长，只给了前 80 个字）')
    assert res[1][1] == '（没执行：数据表和密钥类文件不读）'
    assert res[2][1].startswith('看不懂这一行')
    assert sum(len(r) for _, r in res[:3]) <= 150 + 80  # the round's budget holds
    assert p.run([['read']])[0][1] == '（参数不对）'


def test_the_loop_runs_until_a_final_answer_and_keeps_its_pace(tree):
    work, _ = tree
    sent, slept, now = [], [], [0.0]

    def ask(text):
        sent.append(text)
        now[0] += 1.0  # each answer takes a second
        return replies.pop(0)
    replies = ['```hb-tools\nread src/app.py 3 3\n```', '```hb-tools\nfind *.md docs\n```', '最终答复']
    rounds = []
    out = T.run_loop(ask, '问题', proxy(work, min_gap_sec=5), on_round=lambda n, r: rounds.append((n, r)),
                     sleep=lambda s: (slept.append(s), now.__setitem__(0, now[0] + s)), clock=lambda: now[0])
    assert out == '最终答复'
    assert sent[0] == '问题' and sent[1].startswith('【本地工具结果 第 1/6 轮】') and '3| def main():' in sent[1]
    assert 'docs/my notes.md' in sent[2] and [n for n, _ in rounds] == [1, 2]
    assert slept == [4.0, 4.0]  # at least five seconds between messages, counting the answer time


def test_when_rounds_run_out_the_answer_is_what_is_left(tree):
    work, _ = tree
    sent = []

    def ask(text):
        sent.append(text)
        return '还差一点\n```hb-tools\nls .\n```'
    out = T.run_loop(ask, '问题', proxy(work, max_rounds=2, min_gap_sec=0), sleep=lambda s: None)
    assert len(sent) == 3 and '工具轮数已经用完' in sent[-1]
    assert out == '还差一点\n\n（工具轮数用完了，以上是根据已经看到的内容给出的答复）'
