# AmeHarness 内核速查

内核的行为以 [KERNEL_SPEC.md](KERNEL_SPEC.md) 为准（工单的状态和每一步怎么走、消息何时算被读到、检查结论怎么记、收单怎么并进主分支、巡检做什么）。这一页只讲代码在哪、怎么用。纯标准库；数据根 `HUB`：`$HARNESS_HUB_DIR` → `hub_location.json` → 缺省 `~/.gemini/harness_hub`。

## 三样东西

人和席位之间只有三样东西：**消息**（发给某个席位，它下一回合取走）、**工单**（目标、正文、必过的检查命令、交给谁；有状态）、**黑板作业**（黑板自己跑的命令：工单的检查、席位要跑的东西）。

- 席位只通过 MCP 读写黑板：黑板服务的 `/api/mcp/<回合令牌>`，能用哪些工具按角色定（kit `mcp.roles`）。回合的回复就是它的输出，不再从回复文字里找指令行。
- 工单在自己的检出里做（git 工作区每张单一个 worktree，普通文件夹同一时间只让一张单写）；每个回合结束都把检出拍成一个候选提交；检查按（命令, 候选的树）记一次结论。
- 收单：把主分支并进工单分支 → 检查全过 → 做一个发布提交 → 主分支快进到它。中途断了从头再跑也安全。
- 每个回合、每个黑板作业、每次收单都是自己的进程；内核服务重启不打断它们，起来后的巡检（sweep）接着收拾。

## 代码（`ameharness/`）

| 模块 | 管什么 |
|---|---|
| `store.py` | SQLite（`HUB/harness.db`）：表结构与迁移 `_MIGRATIONS`、事务、条目、给界面的状态投影 |
| `mail.py` | 消息的送达（去重）、取走、直播送入（读到才算）、退回、扣住 |
| `admission.py` | 唯一的开工入口：哪个席位现在开哪个回合（工单优先、同类席位池、文件夹占用、额度） |
| `orders.py` | 工单状态机（`MOVES` 表）：派单、追加、交回、退回、收单、作废，以及告诉主人的事件 |
| `jobs.py` | 黑板作业与检查结论；`settle` 判一张单的检查过没过 |
| `checkouts.py` | git 层：建检出、候选提交、并入主分支、发布提交、快进 |
| `work.py` | 进程层：开回合、跑作业、收单、巡检 |
| `runner.py` | 一个回合：拼提示词、起 CLI、读流、收尾（先记回复，再结束：租约、候选、工单状态、开下一回合） |
| `mcp_bridge.py` | MCP 服务：工具、按角色授权、给各家 CLI 接黑板的参数（`kit/adapters.json` 各家的 `mcp`） |
| `prompt.py` | 提示词 = 模板 + 这一回合取走的消息 + 工单卡 |
| `facade.py` | 命令行和 HTTP 共用的门面；给人看的现状 `standing`、统一的工单摘要在这里 |
| 其余 | `inbox.py` 收件箱文件 · `engine.py` 心跳与元席位 · `files.py` / `workspace.py` / `rail.py` 文件历史、扫描、文件栏规则 · `evidence.py` 引用核对 · `browser.py` 浏览器席位 · `providers.py` 直连 API · `adapters.py` 适配器与流解析 · `config.py` 配置 |

## 可改的数据与文本（`kit/`；`HUB/` 下同名文件覆盖）

| 文件 | 内容 |
|---|---|
| `defaults.json` | 各节开头的 `_doc` 说明每个键；工单（`orders`）、同类席位池（`pool`）、黑板作业（`jobs`）、MCP 角色（`mcp`）、闹钟（`wake`）、界面上的字（`words`）都在这里 |
| `adapters.json` | 各家命令行怎么起、怎么接黑板、权限档；开头 `_doc` |
| `convention.md` · `lead.md` · `worker.md` · `harnesses.md` | 给席位的说明书：所有席位 / 主控 / 工单回合 / 各家特点 |
| `prompt.fresh.md` · `prompt.resume.md` · `prompt.inject.md` | 提示词模板。`{{x}}` 是槽，`{{#x}}…{{/x}}` 在 x 为空时整段省略；第一个会变的槽之前是可缓存的前缀 |
| `prompt.curator.md` · `prompt.critic.md` | 元席位（整理、审视）的提示词 |

## 命令行（`python board.py …`，全部输出 JSON；`-s` 指定会话）

```
init  sessions  state  standing [--after N]  topology  watch  recover
post  mark  say  run --seat S [--text …] [--wait|--detach] [--full]  stop  carry-on --seat S
seat …  fork …  wake …  order list|show|close|send-back|drop  step  restore  preview
archive  unarchive  delete  upload  hub  serve [--port 0]  quota  heartbeat  session  health-hooks
```

席位开回合要连得上黑板服务（`serve` 起的那个，地址在 `HUB/server.json`），所以命令行跑回合前先有服务在跑（工作台会自己起）。

## HTTP

- 会话下：`/state` `/standing` `/log` `/say` `/mark` `/seats/<id>/run|stop|carry-on|preview|fork|queue` `/orders` `/orders/<名>` `/orders/<名>/close|send-back|drop` `/wakes` `/steps` `/fs/<步骤|live>/<路径>` `/events`（SSE：`entry turn session order step seats lenses subtask browser ping`）。
- `/api/mcp/<回合令牌>`：席位的 MCP 入口（streamable HTTP）。
- 写请求的来源校验、请求体上限、换数据根互斥都在 `hub_server.py` 开头；对外合同的完整清单由 `tools/contract_dump.py` 生成到 [CONTRACT.md](CONTRACT.md)。

## 测试

`python -m pytest tests/v2/<文件> -q -p no:cacheprovider`，假 CLI（`tests/fake_harness.py`），临时数据目录，不碰真实数据。进程一律按精确 PID 处理。
