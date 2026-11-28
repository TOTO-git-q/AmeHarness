# harness-board 内核速查（board.py / hub_server.py）

契约见 `ARCHITECTURE.md`（§8 优先）。数据根 `HUB`：`$HARNESS_HUB_DIR` → `hub_location.json`（其盘符在本机存在才算）→ 缺省 `~/.gemini/harness_hub`。纯标准库。
代码里只有机制；一切策略在 `kit/`（`HUB/` 下同名文件覆盖）与 `session.json` / `seats.json`。

## 可改的数据与文本

| 文件 | 内容 |
|---|---|
| `kit/defaults.json`（`HUB/defaults.json` 深合并覆盖，`null` 删键） | `trust probe prompt auto` 建会话时拷入 `session.json`；`seat` 建席位时拷入；`turn{timeout_sec,probe_debounce_sec,lock_poll_sec,live_text_chars,live_tool_chars,step_label_chars}`（后三项只截 live 事件与步骤标签的显示，`0` = 不截；日志与 prompt 从不截）、`targets{page}` 与 `markers` 实时读（会话可带自己的 `markers`）。`probe{ignore,max_file_bytes,inline_bytes,inline_budget_bytes}`；`prompt{recent,excerpt_chars,formats}`（条目/引用/席位行的渲染格式；摘录超长时的截断记号也是格式 `clipped`；会话缺的格式键回落到 kit） |
| `kit/prompt.fresh.md` / `prompt.resume.md` | 占位 `{{convention}} {{seats}} {{mounts}} {{pins}} {{discussion}} {{pending}} {{me}}` / `{{pin_changes}} {{new}} {{me}}`；`{{#x}}…{{/x}}` 在 x 为空时整段省略。缺失时各段空行相接。内核不往 prompt 里加模板之外的字 |
| `kit/convention.md` | 协作约定原文（`{{convention}}`） |
| `kit/adapters.json`（`HUB/adapters.json` 按名浅合并） | 见下 |

## 适配器字段

`exe` 候选 argv 前缀 · `new` / `resume` / `fork` 参数模板 · `access.<名>{args,vars,lock?}`（`lock:"shared"` = 不占工作区写锁）·
`handle: uuid|stream` · `parser: claude-stream|codex-jsonl|agy-stream|text` · `file_tools` · `clear_env` · `resume_fail`（正则）·
`resume_handle_check` · `stdin_json` · `cache_ttl_sec` · `timeout_sec` · `models` / `efforts` / `ctx_window`（仅提示）。
模板：字符串或分组；分组里标量占位为空则整组丢弃；用到**列表变量**（`{add_dir}` `{image}` `{image_dir}` `{access_args}` `{extra_args}`）的分组按元素逐个重复。
标量：`model effort cwd handle new_handle add_dirs_json out turn session seat hub access` + `access.<名>.vars`。claude 的三个模板都带 `--safe-mode`。

## CLI（全部输出 JSON；`-s` 缺省取 `$HARNESS_BOARD_SESSION`；在席位回合里调用时 `from` / `created_by` / `hop` 自动来自该回合）

```
init --title T --cwd P [--roots …]      sessions        state        topology       watch [--after N]
post --kind K --text … [--to …] [--re N] [--refs JSON|@f] [--data JSON|@f]        mark --re N --op OP [--run]
seat [<id> --harness H --model M --effort E --access A --scope S --label L --json {…}] [--delete] [--clear-queue]
fork --seat <src> --id <new> [--label … 等字段] [--json {…}]      run --seat S [--text …] [--model] [--effort] [--fresh] [--detach|--wait]
stop --seat S | --turn T    release --seat S    step [--label]    restore N [--paths …]    preview --seat S [--show]
archive [--stop]    unarchive    delete --confirm <sid>    upload FILE [--name N]    serve [--port 47800|0]    hub [--set DIR [--migrate]]
```

`fork` 是顶层命令；旧写法 `seat fork --seat <src> --id <new>` 仍可用（只在带 `--seat` 时当分叉），所以名叫 `fork` 的席位照常用 `seat fork --harness …` 建与改。

## HTTP 补充

- 先看请求头再读请求体：Host → Origin → 握手令牌（带 `Origin` 的写请求须带 `X-HB-Token`；不带 `Origin` 的本地调用免）。请求体上限 JSON 4 MB / `uploads` 128 MB；
  chunked → 411、长度不合法 → 400、超限 → 413、超时 → 408、截短 → 400，都不进路由。
- 请求体在路由前整段读掉：忽略请求体的路由（如 `POST /unarchive` 带 `{}`）不会把残留字节留在 keep-alive 连接上。
- 每个请求 / 每轮 inbox / 每条 SSE 固定在开始时的那个数据根上（`hub_pinned`）；`POST /api/hub` 换盘与其它写请求互斥（`HUB_GATE`），换完 `hub_epoch` 加一、旧 SSE 结束。
- `GET /api/sessions/<sid>/targets[?all=1&q=<子串>&limit=<n>]` → `{targets,total}`。缺省：非基线步骤里出现过的文件（最近变动在前）+ 各回合 `out/` 产物 + `session.targets` 的 URL；`all=1`：全部已知文件（步骤 ∪ 清单），按路径子串（不分大小写）过滤，取前 `limit`（缺省 `targets.page`），`total` = 过滤后、截断前的文件数（不含 URL）。
- `/fs/<sid>/<n>/<路径>`：有 blob 给 blob；否则只有该版本就是此路径的最新记录、磁盘 `[size, mtime_ns]` 与清单一致（有 sha 时再核 sha）才给磁盘文件；都不满足 → 404 `{"ok":false,"error":"not stored"}`；该步已删 → 404 `deleted at that step`。`uploads/` 按内容寻址，任何一步都可给。`resolve` 返回 `stored: bool`（`url` 能否给出那一步的真实字节）。

## 锁、队列与回合

- 锁序：`seats → log`、`seats → session → busy`；`save_state` 只拿 log 锁；探针独占 probe 锁；工作区锁只用 `HUB/locks/.guard.lock`，不与其它锁嵌套。
  回合只在 session 锁下诞生（`_new_turn`：见 `archived` 即 409，目录、忙索引、`turn.json` 都在锁内写完）；归档在同一把锁内查忙并落状态。
- 进程身份：`pid_alive`（记账用，创建时间未知时答「活着」）与 `pid_is` / `kill_tree`（创建时间必须已知且相符，否则不杀）是两回事。
- 席位一次一个回合。忙时 `say` / `run` 照写条目并入 `seat.queue`，返回 `{queued:true,seat,trigger}`（`run` 另带 `turn:null`）。
  收工（done/failed/timeout）的 runner 在退出前把整个队列并成一个回合拉起（`trigger` 与因果字段取自最后一个带 `seq` 的队列项，`drained`）。人工 `stop` 不接续；不带 text 的 `run` 手动接续。
  runner 崩溃的孤儿回合由 `recover()` 记 `failed` 后同样接续队列。回合内 `run --wait` 若要等发起方自己握着的写锁 → 409。
- 回调：回合带 `parent_turn / hop / relay / reply_to`。回复发给 `reply_to`；它若是别的席位且 `session.auto.relay`、`hop+1 ≤ max_hops`，就让它跑一个 `relay` 回合（信号 `relay:<seat>`，否则 `relay_held` / `relay_paused:max_hops`）。relay 回合的 `reply_to` 继承派活回合的 `reply_to`，所以不会来回弹。
- 工作区写锁：键 = 有效 cwd 的真实路径；`HUB/locks/<hash>.json = {cwd,holder,waiters[]}`，FIFO，持有者 = runner（PID + 创建时间，死了即回收）。拿不到锁时回合 `status:"queued"` + `waiting_on`，live 发 `wait`；`stop` 取消；排队不计超时。
  `worktree:true` 且在 git 里：`HUB/sessions/<sid>/worktrees/<seat>/`（分支 `hb/<sid>/<seat>`），自成一把锁、并入 roots。
  归档保留它；永久销毁会话 / 删除该席位时连目录、git 登记和这条临时分支一起清掉。
- 探针归属：回合的 `probe_scope = [有效 cwd, out/, add_dirs]`；其外的改动记 `cause:"external"`；落在**别的运行中回合**范围内的改动留给那个回合。
- 基线两段：先只 stat（`state: ready` + step 0），再把 ≤ `inline_bytes` 的小文件按最近修改优先存进 `blobs/`（`inline: pending|running|done`，serve 用线程、CLI `init` 用独立进程）。
  后补的内容写 `fills.jsonl {n,path,sha}`，`load_steps` 读时合入。git 仓库里回合改了没存过的旧版本，从回合前的树 `git cat-file --filters` 取回（大小不符就不认）。`resolve` 碰到没存过内容的小文件顺手存；拿不到旧内容时 `prev` 为 `null`。
- 运行中/排队回合的小索引 `HUB/sessions/<sid>/busy.json {turns:[tid…]}`：写入忙状态前先登记、写入终态后再除名（只会多不会漏），读时与各席位 `running_turn` 合并并以 `turn.json` 核实、顺手剪掉陈旧项。`recover()`、归档、销毁只看它，不再扫全部 `turn.json`；旧会话第一次用时全扫一遍建索引。
- 读 JSON：Windows 上原子替换进行中目标可能短暂打不开（`PermissionError`），`read_json` 按截止时间重试（5 s），解析失败也短暂重试；只有真不存在或一直读不出才回缺省值。
- 基线入库期间只在每批（500 个）落盘时短暂拿 `.fills.lock` 与 `.probe.lock`，读文件与算哈希都不持锁，不挡回合开跑与探针。
- 进程只按精确 PID + 创建时间探活与整树击杀，绝不按映像名；销毁会话时先杀精确 PID 树，再放 `stop` 标记。从席位回合里拉起的 runner 会剥掉 `HARNESS_BOARD_SESSION/_SEAT/_TURN/_OUT/_CLI`。
