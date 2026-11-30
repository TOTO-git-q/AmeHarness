"""Read-only local tools for a text-only model (a web chat that cannot open files itself), over plain text.

The model asks in its reply with one fenced block whose info string is `hb-tools`, one request per line:

    ```hb-tools
    ls docs 2
    find *.py src
    grep "def main" . *.py
    read docs/plan.md 1 120
    ```

The caller runs the requests here, on this machine, and sends the results back into the same conversation; a reply
without such a block is the final answer. Only folders the caller allows (the seat's working folder and its added
folders) are visible, through their real paths (no link leads out); files with a denied extension (data tables, keys)
are never read or searched; binary files are skipped; results, rounds and their number can be capped (null in the data
= no cap; the web seat runs without caps since 2026-11-30, only the minimum gap between messages stays).
Nothing is ever written, run or fetched. Standard library only, so any driver can use it (drivers/gemini_web.py does).

    proxy = ToolProxy(roots, deny_ext=..., limits=...)
    final = run_loop(ask, first_message, proxy)   # ask(text) -> the model's reply (markdown)
"""
import fnmatch
import os
import re
import shlex
import time
from pathlib import Path

BLOCK_RX = re.compile(r'(?:^|\n)[ \t]*(?:```|~~~)[ \t]*hb-tools[ \t]*\n(.*?)\n[ \t]*(?:```|~~~)[ \t]*(?=\n|$)', re.S | re.I)
# a web chat's own markdown may show the block's name as a line of its own above a bare fence
LABELLED_RX = re.compile(r'(?:^|\n)[ \t]*hb-tools[ \t]*\n(?:[ \t]*\n)*[ \t]*```[ \t]*\n(.*?)\n[ \t]*```[ \t]*(?=\n|$)',
                         re.S | re.I)
FENCE_LINE_RX = re.compile(r'^[ \t]{0,3}(`{3,}|~{3,})(.*)$')
NO_LIMIT = 10 ** 12
DEFAULTS = {'max_rounds': 6, 'max_requests': 8, 'max_chars_per_result': 6000, 'max_chars_per_round': 24000,
            'max_read_lines': 300, 'max_grep_hits': 60, 'max_list_entries': 200, 'max_find_hits': 100,
            'max_depth': 3, 'max_file_mb': 2, 'min_gap_sec': 6}
SKIP_DIRS = ('.git', 'node_modules', '__pycache__', '.venv', 'venv', '.mypy_cache', '.pytest_cache', '.ruff_cache')
TOOLS = ('ls', 'find', 'grep', 'read')


class Refused(Exception):
    pass


def _tool_line(line):
    try:
        parts = shlex.split(line, posix=True)
    except ValueError:
        return None
    if not parts or parts[0].lower() not in TOOLS or any(p.startswith('-') for p in parts[1:]):
        return None
    return parts


def _bare_block(reply):
    """A web chat may drop the block's name altogether (Gemini shows an unknown language as "Code snippet", 2026-11-30):
    then the reply's last code block, with nothing after it, counts when every line in it is a tool request. A shell
    example in an answer (`ls -la`, flags) never does: the tools take no flags."""
    lines = (reply or '').rstrip().split('\n')
    close = len(lines) - 1
    m = FENCE_LINE_RX.match(lines[close]) if lines else None
    if not m or m.group(2).strip():  # the reply must end on a bare closing fence
        return None
    opening = next((i for i in range(close - 1, -1, -1) if FENCE_LINE_RX.match(lines[i])
                    and FENCE_LINE_RX.match(lines[i]).group(1)[0] == m.group(1)[0]), None)
    if opening is None:
        return None
    body = lines[opening + 1:close]
    wanted = [x.strip() for x in body if x.strip() and not x.strip().startswith('#')]
    if not wanted or not all(_tool_line(x) for x in wanted):
        return None
    return '\n'.join(lines[:opening]), '\n'.join(body)


def parse(reply):
    """The requests in a reply: [[tool, arg, ...], ...] (malformed lines come back as ['?', line]); None = no block,
    which means the reply is a final answer."""
    m = list(BLOCK_RX.finditer(reply or '')) or list(LABELLED_RX.finditer(reply or ''))
    if m:
        body = m[-1].group(1)
    else:
        bare = _bare_block(reply)
        if not bare:
            return None
        body = bare[1]
    out = []
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        try:
            parts = shlex.split(line, posix=True)
        except ValueError:
            parts = None
        out.append(parts if parts and parts[0].lower() in TOOLS else ['?', line])
    return out


def strip(reply):
    """The reply without its request block (what is left to show when the rounds ran out)."""
    left = LABELLED_RX.sub('', BLOCK_RX.sub('', reply or ''))
    bare = _bare_block(left)
    return (bare[0] if bare else left).strip()


class ToolProxy:
    def __init__(self, roots, deny_ext=(), limits=None, skip_dirs=SKIP_DIRS):
        self.roots = [os.path.realpath(r) for r in roots if r and os.path.isdir(r)]
        self.deny = {str(x).lower() for x in deny_ext or []}
        self.lim = {**DEFAULTS, **(limits or {})}
        # a limit set to null in the data means no limit (2026-11-30: the owner wants the web model to read freely)
        self.lim = {k: (NO_LIMIT if v is None and k != 'min_gap_sec' else v) for k, v in self.lim.items()}
        self.skip = set(skip_dirs or ())
        self.base = self.roots[0] if self.roots else os.getcwd()

    # ------------------------------------------------------------------ paths
    def _inside(self, real):
        for r in self.roots:
            try:
                if os.path.commonpath([os.path.normcase(real), os.path.normcase(r)]) == os.path.normcase(r):
                    return True
            except ValueError:  # another drive
                continue
        return False

    def resolve(self, raw, want=None):
        raw = (raw or '.').strip()
        real = os.path.realpath(raw if os.path.isabs(raw) else os.path.join(self.base, raw))
        if not self._inside(real):
            raise Refused('不在这个席位能看的文件夹里')
        if want == 'file' and not os.path.isfile(real):
            raise Refused('没有这个文件')
        if want == 'dir' and not os.path.isdir(real):
            raise Refused('没有这个文件夹')
        return real

    def show(self, real):
        """A path as the model should write it back: relative to the working folder when inside it."""
        try:
            rel = os.path.relpath(real, self.base)
        except ValueError:
            return real.replace('\\', '/')
        return real.replace('\\', '/') if rel.startswith('..') else rel.replace('\\', '/')

    def readable(self, real):
        if os.path.splitext(real)[1].lower() in self.deny:
            raise Refused('数据表和密钥类文件不读')
        if os.path.getsize(real) > float(self.lim['max_file_mb']) * 2 ** 20:
            raise Refused(f'文件超过 {self.lim["max_file_mb"]} MB，不读')
        with open(real, 'rb') as f:
            head = f.read(4096)
        if b'\0' in head:
            raise Refused('二进制文件，不读')

    def text(self, real):
        self.readable(real)
        data = Path(real).read_bytes()
        for enc in ('utf-8-sig', 'gb18030'):
            try:
                return data.decode(enc)
            except UnicodeDecodeError:
                continue
        return data.decode('utf-8', 'replace')

    def walk(self, top, depth=None):
        """Files and folders under top (folders in SKIP_DIRS are not entered), never leaving the allowed roots."""
        top_depth = top.rstrip('\\/').count(os.sep)
        for here, dirs, files in os.walk(top):
            dirs[:] = sorted(d for d in dirs if d not in self.skip and self._inside(os.path.realpath(os.path.join(here, d))))
            level = here.rstrip('\\/').count(os.sep) - top_depth
            if depth is not None and level >= depth:
                dirs[:] = []
            yield here, dirs, sorted(files), level

    # ------------------------------------------------------------------ tools
    def ls(self, path='.', depth='1'):
        top = self.resolve(path, 'dir')
        depth = max(1, min(int(depth), int(self.lim['max_depth'])))
        lines, n = [], 0
        for here, dirs, files, level in self.walk(top, depth):
            pad = '  ' * level
            for d in dirs:
                lines.append(f'{pad}{self.show(os.path.join(here, d))}/')
                n += 1
            for f in files:
                p = os.path.join(here, f)
                mark = '  （不读）' if os.path.splitext(f)[1].lower() in self.deny else ''
                lines.append(f'{pad}{self.show(p)}  {os.path.getsize(p)} B{mark}')
                n += 1
            if n >= int(self.lim['max_list_entries']):
                lines.append(f'…（只列了前 {self.lim["max_list_entries"]} 项）')
                break
        return '\n'.join(lines[: int(self.lim['max_list_entries']) + 1]) or '（空文件夹）'

    def find(self, pattern, path='.'):
        top = self.resolve(path, 'dir')
        hits = []
        for here, _, files, _ in self.walk(top):
            for f in files:
                p = os.path.join(here, f)
                if fnmatch.fnmatch(f.lower(), pattern.lower()) or fnmatch.fnmatch(self.show(p).lower(), pattern.lower()):
                    hits.append(self.show(p))
                    if len(hits) >= int(self.lim['max_find_hits']):
                        return '\n'.join(hits) + f'\n…（只列了前 {len(hits)} 个）'
        return '\n'.join(hits) or '（没找到）'

    def grep(self, pattern, path='.', glob='*'):
        try:
            rx = re.compile(pattern)
        except re.error as ex:
            raise Refused(f'正则写错了：{ex}') from None
        top = self.resolve(path)
        targets = [top] if os.path.isfile(top) else (os.path.join(h, f) for h, _, fs, _ in self.walk(top) for f in fs
                                                     if fnmatch.fnmatch(f.lower(), glob.lower()))
        hits, cap = [], int(self.lim['max_grep_hits'])
        for p in targets:
            try:
                body = self.text(p)
            except (Refused, OSError):
                continue
            for i, line in enumerate(body.splitlines(), 1):
                if rx.search(line):
                    hits.append(f'{self.show(p)}:{i}: {line.strip()[:200]}')
                    if len(hits) >= cap:
                        return '\n'.join(hits) + f'\n…（只列了前 {cap} 处）'
        return '\n'.join(hits) or '（没搜到）'

    def read(self, path, start='1', end=None):
        real = self.resolve(path, 'file')
        lines = self.text(real).splitlines()
        a = max(1, int(start))
        b = min(len(lines), int(end) if end is not None else a + int(self.lim['max_read_lines']) - 1)
        b = min(b, a + int(self.lim['max_read_lines']) - 1)
        if a > len(lines):
            return f'（文件只有 {len(lines)} 行）'
        width = len(str(b))
        body = '\n'.join(f'{str(i).rjust(width)}| {lines[i - 1]}' for i in range(a, b + 1))
        return f'（第 {a}–{b} 行，共 {len(lines)} 行）\n{body}'

    # ------------------------------------------------------------------ one round
    def run(self, requests):
        """Every request of one round -> [(request line, result text)], each result and the round capped."""
        out, budget = [], int(self.lim['max_chars_per_round'])
        cap = int(self.lim['max_chars_per_result'])
        for req in requests[: int(self.lim['max_requests'])]:
            line = ' '.join(shlex.quote(x) for x in req) if req[0] != '?' else req[1]
            if req[0] == '?':
                res = '看不懂这一行。能用的只有：ls 路径 [层数]、find 通配符 [路径]、grep 正则 [路径] [通配符]、read 路径 [起始行] [结束行]'
            else:
                try:
                    res = getattr(self, req[0].lower())(*req[1:])
                except Refused as ex:
                    res = f'（没执行：{ex}）'
                except (TypeError, ValueError):
                    res = '（参数不对）'
                except OSError as ex:
                    res = f'（读不了：{ex.strerror or ex}）'
            if len(res) > cap:
                res = res[:cap] + f'\n…（这一项结果太长，只给了前 {cap} 个字）'
            if budget <= 0:
                res = '（这一轮的结果已经太多，这一项没给，下一轮再要）'
            elif len(res) > budget:
                res = res[:budget] + '\n…（这一轮的结果到上限了）'
            budget -= len(res)
            out.append((line, res))
        if len(requests) > int(self.lim['max_requests']):
            out.append(('…', f'（这一轮最多 {self.lim["max_requests"]} 个请求，其余的没执行）'))
        return out


def render(results, round_no, rounds, words):
    """The message that carries one round's results back to the model."""
    head = words['results_head_open'] if rounds >= NO_LIMIT else words['results_head']
    parts = [head.format(round=round_no, rounds=rounds)]
    for i, (line, res) in enumerate(results, 1):
        parts.append(f'### {i}. {line}\n{res}')
    parts.append(words['last_round'] if round_no >= rounds else words['next'])
    return '\n\n'.join(parts)


WORDS = {'results_head': '【本地工具结果 第 {round}/{rounds} 轮】',
         'results_head_open': '【本地工具结果 第 {round} 轮】',
         'next': '还要看别的就再写一个 hb-tools 代码块；看够了就直接给最终答复，最终答复里不要再写 hb-tools 块。',
         'last_round': '工具轮数已经用完。请根据已有的信息直接给出最终答复，不要再写 hb-tools 块。',
         'ran_out': '（工具轮数用完了，以上是根据已经看到的内容给出的答复）'}


def run_loop(ask, first, proxy, words=None, on_round=None, sleep=time.sleep, clock=time.monotonic):
    """Talk to a text-only model until it gives a final answer. ask(text) -> its reply; on_round(n, requests) is told
    before each round runs; a minimum gap is kept between messages so the page is not hammered."""
    w = {**WORDS, **(words or {})}
    rounds, gap = int(proxy.lim['max_rounds']), float(proxy.lim['min_gap_sec'] or 0)
    last = clock()  # when the last message went out: the gap counts from send to send
    reply = ask(first)
    n = 0
    while n < rounds:
        n += 1
        requests = parse(reply)
        if requests is None:
            return reply
        if on_round:
            on_round(n, requests)
        message = render(proxy.run(requests), n, rounds, w)
        wait = gap - (clock() - last)
        if wait > 0:
            sleep(wait)
        last = clock()
        reply = ask(message)
    if parse(reply) is None:
        return reply
    left = strip(reply)
    return (left + '\n\n' + w['ran_out']).strip() if left else w['ran_out']
