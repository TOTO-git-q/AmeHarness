# harness-board · 架构规范（唯一契约）

> **2026-12-05 起内核部分以 [KERNEL_SPEC.md](KERNEL_SPEC.md) 为准，代码地图见 [README_KERNEL.md](README_KERNEL.md)。** 本文写于 11-30，其中席位怎么接黑板（命令行 `hb`、回复里的指令行和标记行、回执）、回合的锁与排队、独立分支、项目、审批、自动接力的描述已经作废；工作台、舞台与预览插件、浏览器、数据目录布局的部分仍然有效。

**定位**：一个 Meta-Harness / Session Host。顶层 Session（对话、Pins、Worklog、产物快照史）归本系统所有；
`claude` / `codex` / `agy` 的原生会话只是挂在席位（Seat）名下、可生可灭的**租约句柄（Lease）**。
**原则：Mechanism, not policy。** 代码里只有机制（日志、锁、进程、探针、快照、透传、插件容器）；
角色、分工、话术、格式、阈值全部是数据或文本（`kit/`、`session.json`、`lens.json`），随时可改，不进代码。
本系统与 `xianliao-envelope`（superame / JINE）互相独立，后者下一阶段只通过 §7 的接口接入。

> **先读 [PRODUCT_RULES.md](PRODUCT_RULES.md)。** 那是作者用过之后定下的产品规矩；本文第 6 节（工作台）里与它冲突的描述（常驻「决策账本」、单独的共识板、开局就摆满席位、舞台常驻右半屏等）已经作废，以那一页为准。

## 1. 目录与归属

```
board.py          内核 + CLI（日志/席位/租约/回合/探针/快照）            ← Opus A
hub_server.py     HTTP + SSE 薄门面（只转调 board.py，不含业务）          ← Opus A
kit/              可编辑文本与数据：harnesses.md  convention.md（Fable）  adapters.json（A）
tests/            pytest（内核 + 接口；用假 harness，不调真 CLI）          ← Opus A
ui/               工作台（纯静态 web，由 hub_server 在 / 提供；§6）；ui/ngo/ = ngo-style-kit 样式包拷贝 ← Opus B
app/              Electron 壳（main.js，--shot）；根目录 start.ps1 / start.vbs ← Opus B
lenses/<id>/      舞台插件：lens.json + view.html                         ← Opus C（fallback 归 B）
lenses/_sdk/      插件侧协议封装 lens.js + 主题变量 lens.css（Fable 定，改动需回报）
lenses/_vendor/   three / jszip / docx-preview / xlsx / pdfjs（tools/vendor.mjs 生成）
lenses/_dev/      插件独立调试宿主 + 自动化验收                           ← Opus C
hb.cmd / hb       黑板 CLI 的直调包装（cmd·PowerShell / bash；回合子进程的 PATH 里有本目录，见 §2）
hub_location.json 数据根位置（界面「换盘」写它；见下）
samples/          真实样本文件及其生成脚本                                ← Opus C
demo/             演示会话播种（脚本演员走真实内核管线）                  ← Opus B（第二阶段）
```

数据根 `HUB`，按序取第一个成立的：环境变量 `HARNESS_HUB_DIR` → 仓库根 `hub_location.json` 的 `hub_dir`（**仅当它所在的盘符 / 卷在本机存在**；
换了一台没有那个盘的机器就不认它）→ 缺省 `~/.gemini/harness_hub`。Electron 壳用同一条规则找 `server.json`。**测试与截图一律设 `HARNESS_HUB_DIR` 到临时目录。**

```
HUB/server.json                 {port,pid,pid_ctime,url,started}   运行中的门面，供外部发现
HUB/adapters.json               可选，按 harness 名覆盖/新增 kit/adapters.json 的条目
HUB/lenses/<id>/                用户/主控现场新建的插件（同 id 覆盖内置）
HUB/sessions/<sid>/
  session.json                  {id,title,cwd,roots[],lead,created,trust:["you"],probe:{ignore[],max_file_bytes,baseline_budget_bytes},targets[]}
  log.jsonl                     唯一事实来源：追加式条目日志（对话栏、黑板栏只是它的两种过滤视图）
  seats.json                    席位与租约
  state.json                    log 的归约快照（每次变更后原子重写，供不走 HTTP 的外部轮询）
  steps.jsonl + blobs/ab/<sha>  产物快照历史（内容寻址）
  turns/<tid>/                  prompt.md  events.jsonl(原始流)  live.jsonl(归一事件)  stderr.log  turn.json  out/(本回合产物目录)
  inbox/                        外部投递动作的文件接口（§7）
```

## 2. 数据信封

**Entry**（日志的唯一行格式；`kind` 是自由字符串，内核只对下面四种有确定性动作）

```json
{"seq":57,"ts":"2026-11-28T20:00:00+09:00","from":"sol","to":["you"],"re":41,"kind":"msg",
 "text":"……","refs":[{"path":"E:/p/a.docx","step":7,"lens":"docx-page","locator":"p[14]","anchor":{"para":14},"excerpt":"……"}],"data":{}}
```

| kind | 内核动作 | 归约状态 |
|---|---|---|
| `pin` | 进入共识栏；`from ∈ session.trust` 直接生效，其余为提议，待 `mark accept` | `active / proposed / removed` |
| `ask` | 挂起待决；被提问者对它的回复（`re` 指向它）或 `mark resolve` 即解决 | `open / resolved` |
| `worklog` | 进入自主决策账本 | `open / pinned / vetoed` |
| `mark` | 对 `re` 指向的条目施加 `data.op`：`pin`（把 worklog 升格：追加一条 pin，记 `data.source`）`veto` `accept` `unpin` `resolve` `done` `dismiss` | — |

其余皆自由消息（`msg` 对话、`note` 舞台批注……）。任何条目可带 `data.propose = {label, action:{method,path,body}}`
（`path` 相对本会话 API 根，如 `/seats/astra/run`）：前端渲染成一键按钮，人点了才执行，执行后 `mark done`。**没有规则引擎。**
人的身份固定为 `you`；`to:["*"]` 表示全场。

**回复里的轻量标记**（纯文本即可，**一个都没有也不算失败**；内核按行提取成独立条目，`re` 指向该回复）：

```
[worklog] 关闭键没指定，我绑了 Esc          → worklog
[ask] 缺失随访的 2 例要不要剔除？           → ask（to = 触发本回合的人）
[pin] P 值统一三位有效数字                  → pin 提议
[propose] 让 Astra 复核 => @astra: 请只读复核 cox.py 的分层逻辑   → data.propose（run 该席位）
```

席位也可直接调黑板工具。回合子进程带环境变量 `HARNESS_BOARD_SESSION / _SEAT / _TURN / _OUT / _HUB`，以及 CLI 的三种拿法（哪种 shell 都至少有一种能直接跑）：
`HARNESS_BOARD_PY` + `HARNESS_BOARD_SCRIPT`（解释器与脚本，各是一个不带引号的路径）、仓库根目录进了 `PATH`（其中的 `hb.cmd` / `hb` 是同一条命令的包装）、
`HARNESS_BOARD_CLI`（前两者拼成的一行，留给会自己拆词的调用方）。

```
bash        "$HARNESS_BOARD_PY" "$HARNESS_BOARD_SCRIPT" post --kind worklog --text "…"
PowerShell  & $env:HARNESS_BOARD_PY $env:HARNESS_BOARD_SCRIPT run --seat sol --text "…"
任意 shell  hb post --kind worklog --text "…"
```

主控派活就靠 `run` 或 `[propose]`。回合内调用时 `from` 自动是该席位。`kit/convention.md` / `kit/lead.md` 里教的就是上面这几行（测试逐行在真 shell 里跑过）。

**Seat**（完全平权；`session.lead` 只是「左栏输入框默认指向谁」，随时可换）

```json
{"id":"sol","label":"Sol","harness":"codex","model":"gpt-6.2-sol","effort":"high","cwd":"E:/p","access":"write",
 "add_dirs":[],"mounts":["kit/harnesses.md"],"scope":"addressed","extra_args":[],"env":{},"lease_policy":null,
 "lease":{"handle":"thread_abc","born":"ts","turns":6,"cursor":57},
 "metrics":{"ctx_tokens":84210,"input":4098,"cache_read":80112,"cache_write":0,"output":1200,"last_active":"ts","compacted":false},
 "past_leases":[{"handle":"…","born":"…","ended":"…","turns":3,"reason":"manual"}]}
```

- `harness / model / effort / extra_args` **原样透传，无白名单**。回合级可临时覆盖 `model / effort`，不掐断租约。
- `scope`：`addressed`（只收到发给它或它参与过的讨论串的条目）或 `all`（看全板，主控席位用）。
- 派生指标（只读，随 state 返回）：`idle_sec`、`cache`（`none` 无租约 / `hot` 闲置 < 适配器 `cache_ttl_sec` / `cold`）、
  `cache_hit = cache_read /(input+cache_read+cache_write)`、`running`。**内核只亮指标，不替人做主**；
  回合前按席位的 `lease_policy:{rotate_on_compact?,max_ctx_tokens?,max_ctx_ratio?,max_idle_sec?}` 自动换租约；席位没写就用 kit `defaults.json` 的 `seat.lease_policy`，写 `{}` 表示从不自动换（8.18）。
- **租约语义**：有 `lease.handle` 就续跑，只喂游标之后的增量；没有（新席位 / `release` / 续跑失败）就起新句柄并喂当前黑板状态。
  句柄一出现立即落盘；`lease.cursor` 只在回合有效完成时推进，取**组装 prompt 那一刻**的 seq。顶层 Session 不因换句柄断代。

**黑板即 Prompt**（内核只做拼接，不加任何八股；产物是可读 Markdown，落在 `turns/<tid>/prompt.md`）

- 新租约：`kit/convention.md`（几行协作约定 + 自动生成的在场席位一行表）＋ 席位 `mounts` 原文 ＋ 生效 Pins ＋ 相关讨论串近况 ＋ 待它回应的条目。
- 续租约：仅 Pins 的增删 ＋ 游标之后发给它的条目（含 `refs` 的定位、摘录、批注）。
- 条目渲染成 `#57 you → sol（回 #41）：正文`，引用渲染成 `  ↳ a.docx @ p[14] 「摘录」`。

**Turn**：`turn.json = {id,seat,harness,model,effort,trigger,lease_before,lease_after,pid,pid_ctime,started,ended,status,exit_code,usage,reply_seq,steps[],signals[]}`，
`status ∈ running/done/failed/stopped/timeout`。回复全文成为一条 `msg`（`data.turn/usage/signals`）。
`signals` 是客观旁路信号（`no_reply` `nonzero_exit` `timeout` `stopped` `ctx_dropped` `files_changed:N` …），**只提示不拦截**。

**Step**（产物快照；舞台时间轴的一格）：`{"n":7,"ts":"…","turn":"t-12","seat":"sol","cause":"tool|turn_end|manual|external|restore","label":"…","files":[{"path":"E:/p/a.docx","change":"A|M|D","sha":"…","size":123}]}`

- 探针对 `session.roots` 做文件清单对比（路径/大小/mtime，命中再算 sha），忽略 `session.probe.ignore`（数据，可改）；Git 与非 Git 目录同一套逻辑。
  目录是 Git 仓库时，回合前后另用临时索引拍树，把真实 `diff.patch` 存进回合目录。
- 基线步骤的文件记录另带 `mtime_ns`（拍基线那一刻的修改时间；它与 `size` 一起是这条记录的不可变凭据，见 8.7）。
- 建会话时拍基线 step 0（`cause:"manual", label:"baseline"`）；探针范围 = `session.roots` + 各回合的 `out/`；回合中每当流里出现「命令结束 / 文件写入」事件就探一次（有变化才成 step，带防抖），回合结束再探一次。
- 路径一律绝对路径、正斜杠。

## 3. Harness 适配（`kit/adapters.json`，纯数据）

每个 harness 一条（完整字段说明见 `README_KERNEL.md`）：可执行文件定位、`new` / `resume` 参数模板（占位符 `{model} {effort} {cwd} {handle} {new_handle} {add_dirs…}`）、
按 `access`（`read/write/full`）追加的参数组、需清除的环境变量（如 `CLAUDECODE`）、句柄来源（预生成 uuid / 从流里抓）、
流方言 `parser ∈ claude-stream | codex-jsonl | agy-stream | text`、`cache_ttl_sec`。Prompt 一律 UTF-8 走 stdin。
可选 `models / efforts` 是席位表单里的输入提示（经 `GET /api/adapters` 下发；**只是提示，不是白名单**）。
新增一种 harness = 加一条 JSON（输出是纯文本或已有方言时无需写代码）。进程一律 PID + 创建时间探活，超时/停止按精确 PID 整树击杀，**绝不按映像名**。
探活与击杀是两个判断：探活（`pid_alive`，用于锁与 runner 记账）在创建时间未知时保守地答「还活着」；击杀（`kill_tree`）**必须**拿到创建时间并与现场一致，
缺失、查不到或不一致一律不杀。子进程的创建时间在 `Popen` 返回、还握着句柄时就记下；Electron 壳只在还没收到子进程 `exit` 时才动它的 PID，收到即除名。

## 4. HTTP / SSE 接口（`python board.py serve [--port 47800|0]`，仅绑 127.0.0.1）

启动后 stdout 第一行：`{"ok":true,"port":N,"url":"http://127.0.0.1:N","pid":P}`。写操作拒绝带异源 `Origin` 的请求；带 `Origin` 的写请求还须带握手令牌（8.13）。
来者是谁只看请求头（Host → Origin → 令牌），判完才读请求体。请求体上限：JSON 4 MB、`/uploads` 128 MB；`Transfer-Encoding: chunked` → 411，`Content-Length` 不合法或互相矛盾 → 400，
超限 → 413，没在时限内送完 → 408，比声明的短 → 400；这些请求一律不进路由（不会被当成 `{}` 执行），并关闭连接。
下表路径省略前缀 `/api/sessions/<sid>`；JSON 进 JSON 出，错误 `{"ok":false,"error":"…"}` + 4xx/5xx。

| 方法 路径 | 作用 |
|---|---|
| `GET /api/health` · `GET /api/sessions` · `POST /api/sessions {title,cwd,roots?}` | 全局 |
| `GET /state` | 归约状态：`{session,seq,seats[],pins[],asks[],worklog[],proposals[],notes[],turns[],steps_head,lenses_rev,markers[]}`（各列表项 = 条目 + `state`；`markers` = 本会话生效的回复标记名，前端据此决定气泡里折叠哪些行） |
| `GET /log?after=<seq>&limit=` | 条目（带归约出的 `state`） |
| `GET /events?after=<seq>` | **SSE**：`entry`（条目）`turn`（回合实时归一事件 `{turn,seat,ev:start/thinking/text/tool/tool_end/file/usage/end,text,data}`）`step` `seats` `lenses` `ping`；`id:` 为 seq，支持 `Last-Event-ID` |
| `POST /entries {kind,text,to?,re?,refs?,data?,from?}` | 追加任意条目（`from` 缺省 `you`） |
| `POST /say {to:[seat],text,refs?,run?=true,model?,effort?}` | 发言并（默认）唤起这些席位各跑一回合 → `{entry,turns[]}` |
| `POST /mark {re,op,text?,run?}` | 见 §2；`veto` 带 `run:true` 时把否决意见发给原席位并立即让它重做 |
| `GET/POST /seats` · `PATCH/DELETE /seats/<id>` | 席位增改删；`PATCH /session {lead,title,roots,…}` 改会话。`DELETE`：席位在跑或在排队 → 409 `{running:[tid]}`（先停）；它名下的独立 worktree 与临时分支一并清掉（8.8），返回 `{deleted, worktree_removed}` |
| `POST /seats/<id>/run {text?,model?,effort?,fresh?}` · `/stop` · `/release {reason?}` | 跑一回合 / 停 / 弃当前租约（下回合换新句柄） |
| `GET /seats/<id>/preview?text=` | `{mode:"resume"|"fresh",prompt_chars,est_tokens,lease_ctx_tokens,cache,idle_sec}`（发话前的「预计带入」） |
| `GET /steps?after=` · `POST /steps {label?}` · `POST /steps/<n>/restore {paths?}` | 时间轴 / 手动快照 / 把文件回退到第 n 步（回退本身记成新 step）。不给 `paths` = 历史里出现过的全部路径；给了（哪怕是 `[]`）= 只动这些，`[]` 什么都不动。回退**只碰会话当前的 `roots`**：显式路径有一条在根外 → 整批 403，一个字节都不写；全量回退里属于已移出根目录的历史路径跳过并列进返回的 `skipped` |
| `GET /targets` | 舞台可看对象：历次 step 出现过的文件（按最近变动排序）+ `session.targets` 里登记的 URL（**§8.12 勘误**：缺省不含基线文件，另有 `?all=1&q=&limit=`） |
| `GET /resolve?path=&step=<live|n>` | `{url,version_step,exists,size,sha,prev:{url,step}|null}`：某路径在某步的内容地址与上一个不同版本 |
| `GET /turns/<tid>` · `GET /turns/<tid>/live?after=` | 回合详情 / 归一事件回放 |
| `GET /fs/<sid>/<live|n>/<绝对路径>` | 文件字节。`n` = 该路径在第 n 步时的内容（**§8.12 勘误**：不再回落磁盘现状；拿不出那一步的真实字节 → 404 `not stored`；已删则 404）。**路径式 URL，相对资源可解析**；仅限 `session.roots` 与会话目录内 |
| `GET /api/lenses` | `{rev,lenses:[lens.json + {base:"/lenses/<id>/",origin:"builtin|hub",rev}]}`（每项的 `rev` = 该插件自己那个目录里文件的修订号，宿主据此重挂已挂载的插件）；`/lenses/<id>/…` 静态（`HUB/lenses` 覆盖内置），目录变动经 SSE `lenses` 通知 → **现场新建即热加载** |
| `GET/PUT /api/kit/<name>` · `GET /api/kit` | 读写 `kit/` 文本（左栏编辑《全员 Harness 特征档案》）；索引 `{files[], lead_mounts[], lead_seat{}}`（后两项 = 新建会话表单给主控席位用的预设，数据在 `kit/defaults.json`） |
| `GET /api/adapters` | 各 harness 的名字与输入提示（`parser, handle, cache_ttl_sec, models?, efforts?`） |
| `GET/POST /api/hub` | 数据根：`{hub, source: env|config|default, locked_by_env, configured, config_unavailable, free_bytes, total_bytes, drives[]}`；`POST {hub_dir, migrate?}` 换盘（8.13） |
| `GET /` `/ui/…` | 工作台静态页。`/` 在**顶层文档导航**时写入握手令牌，其余取法（脚本 fetch、iframe）拿到的是不带令牌的同一页（8.13） |

CLI 与 HTTP 同构：`init sessions state post mark seat run stop release step restore preview watch serve`，全部输出 JSON；`watch` 把日志增量持续打到 stdout。

## 5. Stage Lens 插件协议（宿主内核不认识任何文件格式）

`lenses/<id>/lens.json`：

```json
{"id":"xlsx-grid","name":"Excel 表格","icon":"📊","version":"1.0.0","entry":"view.html","priority":50,
 "match":{"ext":[".xlsx",".csv"],"glob":[],"url":[],"mime":[]},"capabilities":["diff","annotate"]}
```

匹配（宿主通用逻辑）：`ext` 按文件名后缀（`.scene.js` 这类复合后缀可用）、`glob` 按路径、`url` 按 URL 通配、`mime` 按推断类型，任一命中即候选；
`priority` 高者默认挂载，用户可在舞台顶栏手动换。`icon` 可以是一个字符，也可以是相对插件目录的图片路径（如 `icon.png`，宿主按整数倍像素化显示）。`view.html` 在同源 iframe 里运行（插件是受信任的本地代码），解析渲染全在插件内完成。
插件预览的**作品**（本地网页、游戏、3D 场景脚本）不是受信任代码，但为了让它们的 `localStorage`、Canvas、音频与点击定位照常工作，它们同样跑在同源里；工作台的写接口因此另由握手令牌把关（8.13）。
SDK 只认来自 `window.parent`（挂载它的宿主）的 `stage:*` 消息。
消息均为 `postMessage({hb:1,type,…})`，插件侧用 `lenses/_sdk/lens.js`（`window.HBLens`）即可，不必手写。

宿主 → 插件

| type | 载荷 |
|---|---|
| `stage:load` | `{target:{kind:"file"|"url",path,name,ext,url,size,mtime}, step:{n,label,ts,live}, prev:{url,step}|null, annotations:[…], state, mode:{annotate}, theme, tokens}` —— 挂载后及**每次目标变化（新 step / 时间轴回看）**都会发；插件必须原地热刷新并保住视角。`prev` 是该文件上一个不同版本，用于高亮变动 |
| （`stage:load` 的 `chrome` 字段） | `"full"`（缺省，独立调试时）或 `"compact"`：宿主已经显示了作品名、步号、变动计数，插件外壳只保留自己独有的操作控件，其余说明性文字收进悬停提示。SDK 把它同步成 `<html data-chrome>`，共用的 `.lt-*` 外壳据此收敛：`.lt-title / .lt-muted / .lt-chg` 与任何标了 `.lt-info` 的读数在 compact 下隐藏，其实时文字并入顶栏的悬停提示 |
| （`stage:load` 的 `tokens` 约定） | 除 `--hb-*` 颜色外，宿主可下发 `--hb-chrome-font`（外壳字体族）与 `--hb-chrome-font-src`（CSS `src`，SDK 用它注册该字体；作品自身字体不受影响）、`--hb-bevel-hi / --hb-bevel-lo`（外壳控件的立体边） |
| `stage:annotations` | `{annotations:[{id,locator,anchor,note,from,state}]}` 批注列表变了，重画图钉 |
| `stage:mode` | `{annotate:bool}` 批注模式开关（开：点击/框选即批注；关：正常交互，点选只发 `stage:select`） |
| `stage:focus` | `{locator,anchor}` 请滚动并闪烁到该锚点 |

插件 → 宿主

| type | 载荷 |
|---|---|
| `stage:ready` | 已就绪，可以接收 `stage:load` |
| `stage:rendered` | `{ok,step,info?,error?}` 本次渲染完成（宿主据此撤加载态、截图） |
| `stage:select` | `{target,step,locator,anchor,excerpt?}` 用户点选了某处（宿主显示定位条，可一键转批注） |
| `stage:annotate` | `{lens,target,step,locator,anchor,excerpt?,note?}` 批注请求；宿主收进批注篮，「打回给席位」时成为一条带 `refs` 的 `note` 条目 |
| `stage:state` | `{state}` 不透明的视图状态（相机、当前 Sheet、分辨率…），宿主按目标保存并在下次 `load` 原样带回 |

`locator` 是给人和模型读的唯一定位串（`Sheet1!D12`、`p[14]`、`slide[3]/shape[2]`、`css:#save`、`xy:0.42,0.18`、`L120`）；
`anchor` 是插件自定的结构化坐标，宿主原样存取、不解释。

## 6. 工作台（ui/，第二阶段全新设计；第一阶段三栏页已移入 `_attic/ui_v1`，不再沿用）

UI 只经 §4 / §8 接口读写，自身不持有业务状态；**不认识任何具体的插件 id、harness 名、模型名、角色名、kind 名单**（未知一律按通用样式渲染）。
视觉基因取自 `ui/ngo/`（ngo-style-kit 的拷贝）。硬约束：窗口内不画假桌面壁纸、不画底部任务栏（真机已有系统 Dock）。

**一级主视野 = 一张从左到右读的流向图**（三块之间用真实连线接起来，而不是三个互不相干的栏）：

- **沟通**（左）：人 ↔ 当前沟通 Session（`session.lead` 席位，整棵编排树的树根）的对话。任何席位发给 `you` 的未决 `ask` 落进底部回复托盘。输入框与最新消息永不被遮挡。
  树根节点下方是一枚分段开关 **「沟通 | 黑板」**，同一栏的两种读法：`沟通`（缺省）只留与 `you` 有关的对话；`黑板` 是**日志本体**——按 `seq` 顺序的整块 `log.jsonl`（只滤掉记账用的 `mark`）：
  `you ↔ 主控`、主控 → 下游的委派、下游 → 主控的回报、途中冒出的 `worklog`（带当前 未决 / 已钉 / 已否 状态，未决的可就地 📌 钉 / ✕ 否）、`pin`、`ask`。
  每条标 `#seq`、发送方头像与名字 → 接收方色标；带 `refs` 的点开舞台锚点，带 `data.turn` 的点开回合检查器，`↩ #n` 跳到它回应的那条。开关上的数字 = 黑板条目数，小方点 = 上次看过之后黑板上有了「沟通」里看不到的新动静。
  人自己发的话在两种读法里都**原样显示**；只有席位的回复才折叠掉已经单独成条的标记行（按 `/state.markers` 的名单、跳过代码围栏，与内核的提取逐行一致；别的方括号词如 `[INFO]` 是普通文字）。
- **编排拓扑**（中）：`GET /topology` 的图形化。节点 = 席位（子 Session）；连线 = `spawn / fork / dispatch / reply`；历史班次（`past_leases`）是叠在节点后的承接链；
  运行中、排队、等工作区锁、等人拍板、缓存冷热、上下文负荷全部用图形语言（脉冲、状态色、水位格、色温、角标）表达，精确数字只进悬停气泡。
  席位自主决策（`worklog`）在所属节点下实时冒出成徽章卡，一键 📌 钉为共识 / ✕ 推翻重做；带锚点的与舞台高亮联动。
- **舞台**（右）：作品栏（`/targets`，图标取匹配到的 `lens.json.icon`）＋ Lens 容器 ＋ 分步时间轴（回看、前后对比、回退）。拓扑节点到它正在产出的作品之间有连线。
  在舞台上点选位置 → 一键把锚点（Electron 壳内附带舞台截图）带回沟通输入框。

**顶栏**：会话名（开会话柜）· 自动接力开关 · **决策账本**（常驻；右上小方点 = 还有未决 `worklog`，悬停给 未决 / 已钉 / 已否 三个数）· 共识板。

**二级窗口**（浮在主视野上的可拖动窗，同一时刻只有一个处于激活态；窗口内容订阅的东西随窗口一起了结——关闭键、Esc、被同 id 的新内容替换都走同一条清理路径）：席位窗（轨迹 / 班次 / 操作：临时换模型与档位、换班、暂停、分叉、回退、编辑）、
接力时间线、会话柜（**进行中 / 归档柜 / 永久销毁** 三区视觉上完全分开；销毁需输入会话名确认）、共识板、决策账本、步骤详情、席位表单、`kit/` 文本编辑。
**三级检查器**（从二级窗口里的具体条目再下钻）：回合检查器（`prompt.md` 原文、argv、用量明细、原始事件流、`diff.patch`、stderr）、租约/条目原始数据。

深链参数：`session` `open=<路径或URL>` `step=<n>` `lens=<id>` `focus=<定位串>` `seat=<id>`（打开该席位窗）`win=<窗口名>` `inspect=<turn id>` `annotate=1` `follow=0` `view=board`（左栏直接开在「黑板」）。
舞台的「看哪一版」只有两种且互不折算：**实时**（读 `/fs/<sid>/live/…`）与**显式某一步**（时间轴点选、`step=`、带 `step` 的引用、悬停决策对应的步——哪怕 n 就是最新一步，也读快照 `/fs/<sid>/<n>/…`）；回到实时只有「回到实时」键。
在舞台上点选 / 批注时，当场冻结 `{target, step, locator, anchor}`；之后切了作品或步再确认批注，记下的仍是点的那一版。
`electron.exe . -- --shot <scene> <out.png> [--query …] [--drive <name>]` 离屏出真截图（`<scene>` 交给 `demo/seed.py` 在临时 HUB 里播种）。

## 7. 外部桥接（superame 等下一阶段接入点，本期只留接口不改对方）

- **订阅**：SSE `GET /events`；或直接 tail `log.jsonl`、轮询 `state.json`（`asks` 里 `to` 含 `you` 的未决项 = 「等你拍板」）。
- **动作**：§4 的 HTTP；或往 `sessions/<sid>/inbox/` 丢一个 JSON 文件（`{"action":"entry|say|mark|run|stop|release|step", …同名接口的 body}`），
  门面摄入后移入 `inbox/done/`，结果写 `<name>.result.json`；或直接调 CLI。
- **发现**：读 `HUB/server.json`。

## 8. 第二阶段增补（与前文冲突处以本节为准）

### 8.0 机制，不写死策略

代码里不许出现：模型名 / 角色名 / 流水线阶段 / 业务模式的名单，具体舞台插件 id，暗塞进 prompt 的固定话术或强制输出格式。凡是「可能想改的字」都是数据或文本：

| 原先写在代码里 | 现在在哪 |
|---|---|
| 探针忽略表、文件上限、`prompt.recent`、席位缺省值、自动接力上限 | `kit/defaults.json`（`HUB/defaults.json` 同名键覆盖）→ 建会话/建席位时拷入，之后以 `session.json` / `seats.json` 为准 |
| 回复标记名单 `[worklog] [ask] [pin] [propose]` | `kit/defaults.json` 的 `markers`：`{"worklog":{"kind":"worklog"},"ask":{"kind":"ask"},"pin":{"kind":"pin","to":["*"]},"propose":{"propose":true}}`，加一条即多一种标记 |
| prompt 里的小节标题、席位表表头 | `kit/prompt.fresh.md` / `kit/prompt.resume.md` 模板。占位：`{{convention}} {{seats}} {{mounts}} {{pins}} {{discussion}} {{pending}}` / `{{pin_changes}} {{new}}`，两者都另有 `{{me}}`（本席位 id）；`{{#x}}…{{/x}}` 包住的段落在 `x` 为空时整段省略。内核只做替换 |
| 条目 / 引用 / 席位行 / Pin 增删的渲染格式（`#57 you → sol（回 #41）：…`、`↳ … 「摘录」`） | `kit/defaults.json` 的 `prompt.formats`（`entry re tag ref locator step excerpt note image pin_added pin_removed seat seat_sep`）与 `prompt.excerpt_chars`；代码里只剩纯标点的兜底 |
| claude 方言里「哪些工具算写文件」 | 适配器字段 `file_tools` |
| 「哪种 access 算写」 | 适配器 `access.<名>.lock`：`"shared"` = 不占工作区写锁；缺省 = 独占（见 8.8）。`access` 的取值本身仍是适配器里的自由键名 |
| 上下文窗口大小（仅供前端画负荷水位） | 适配器可选 `ctx_window`（数字提示；没有就不给） |

`harness / model / effort / extra_args / env` 一律原样透传。`HUB/defaults.json` 对 `kit/defaults.json` 做深合并（对象逐键合并，`null` 删键）；
`HUB/<名>` 覆盖同名的 `kit/prompt.*.md`、`kit/convention.md`。

### 8.1 忙时发话：席位待办排队与自动接续

席位在跑（`running` 或等锁的 `queued`）时对它 `say` / `run`：条目照写，**不再 409**；该触发记入 `seat.queue = [{seq, from, ts, hop, parent_turn, model?, effort?, fresh?, relay?, reply_to?}]`，
接口返回 `{queued:true, seat, trigger}`（`say` 放在 `turns[]` 对应项；`POST /seats/<id>/run` 平铺并带 `turn:null`）。席位视图另带 `status: running|queued|idle` 与 `waiting_on`。
回合收工（`done / failed / timeout`，**不含人工 `stop`**）释放席位时若 `queue` 非空：清空队列并自动起下一回合（`trigger` = 队列里最后一个带 `seq` 的项，覆盖项取队列里最后出现的；`turn.drained = [seq…]`）。
触发条目与它的因果字段（`from / parent_turn / hop / relay / reply_to`）**取自同一条队列记录**：排在后面的无文本手动续跑项（没有 `seq`）不会把自己的来源借给前面那条消息。
runner 崩溃留下的孤儿回合经 `recover()` 记为 `failed`（信号 `orphaned`）后走同一条收尾：席位释放、队列照常自动接续。
因为续租约本来就喂游标之后的全部增量，排队的多条消息在同一回合里一次消化。人工 `stop` 后队列保留但不自动接续：`POST /seats/<id>/run`（不带 text）手动接续，`DELETE /seats/<id>/queue` 清空。

### 8.2 派活回调闭环（自动接力）

回合新增 `parent_turn`、`hop`：人触发的回合 `hop = 0`；席位 X 在回合 T 里调黑板 CLI（`run` / `say`）让 Y 开跑 → Y 的回合 `trigger_from = X, parent_turn = T, hop = T.hop + 1`。
回合另带 `reply_to`（回复发给谁；缺省 `[trigger_from]`）。Y 的回合收工（`done / failed / timeout`）且 `reply_to` 里有另一个席位 X 时：

- `session.auto.relay` 为真且 `hop + 1 <= session.auto.max_hops`（缺省来自 `kit/defaults.json`，8）→ 自动让 X 跑一个 `relay:true` 回合（`trigger` = Y 的回复 seq，`parent_turn` = Y 的回合，`hop + 1`；它在忙则走 8.1 排队）。回复带信号 `relay:<seat>`。
  relay 回合的 `reply_to` = 派活回合（Y 的 `parent_turn`）的 `reply_to`：X 消化完结果是回给当初找 X 的人，而不是再弹回 Y（否则 X↔Y 会一直互相接力到 `max_hops`）。
- 超上限 → 不再自动起跑，回复带信号 `relay_paused:max_hops`；`session.auto.relay` 为假 → 信号 `relay_held`。两种情况前端都在那条连线上给一个「继续」（就是 `POST /seats/<trigger_from>/run`）。

`PATCH /session {"auto":{"relay":false}}` = 一键暂停自动接力。

### 8.3 流式浮现标记

回合进行中每收到一个完整文本块就增量提取标记行并立即落成条目（`re` = 触发条目，`data.turn`，`data.live = true`；增量方言按行拼接，围栏状态在同一块内有效）；收工时对整篇回复再提取一遍，
**已在途中落过的同一行不重复追加**（按「标记名 + 正文」计数，同一句真说两遍就是两条），只在最终回复里出现的照旧（`re` = 回复条目）。席位也可随时调 CLI `post --kind worklog --text "…"`（各 shell 的写法见 §2，`kit/convention.md` 写明）。

### 8.4 顶层 Session 生命周期

`session.status ∈ active | archived`（缺省 `active`）＋ `archived_at`。

| 方法 路径 | 作用 |
|---|---|
| `GET /api/sessions` | 每项 `{id,title,cwd,roots,lead,created,status,archived_at,last_ts,seats,running,open_asks,steps}`（后四个是计数） |
| `POST /api/sessions/<sid>/archive {stop?}` | 归档。还有运行中 / 排队的回合：不带 `stop:true` → 409 `{error,running:[tid…]}`；带则先按精确 PID 停掉再归档。数据原样保留（席位队列、各席位的 worktree 与临时分支都留着，不会自动接续）。「查忙」与「落 `archived`」在会话锁内一步完成，而回合只在同一把锁下诞生（`_new_turn`，见到 `archived` 即 409）：并发的 `start_turn`、队列接续、自动接力都不可能在已归档的会话里冒出新回合 |
| `POST /api/sessions/<sid>/unarchive` | 恢复为 `active` |
| `DELETE /api/sessions/<sid>?confirm=<sid>` | 永久销毁。`confirm` 必须等于会话 id。先 `kill_tree` 该会话所有运行中回合的 `pid / runner_pid`（精确 PID + 创建时间），释放它持有的工作区锁，把它建的东西从用户仓库里清干净——各席位的 `worktrees/<seat>/`（含其中未提交的改动）与临时分支 `hb/<sid>/<seat>` 一并删除，不留孤儿；往 `HUB/trash.jsonl` 追加一行墓碑 `{id,title,cwd,created,deleted,seats:[{id,harness,handles:[…]}]}`，再删目录 |

归档态下所有会改动会话的接口返回 409 `archived`（`unarchive` 与 `DELETE` 除外）；读接口照常。CLI：`archive [--stop]` `unarchive` `delete --confirm <sid>`。
**想留数据点「归档」，「永久销毁」就是彻底清干净**（销毁前要手输会话名）。只清本会话目录里的 worktree：记录里指向别处的路径（例如从另一个数据根带过来的）不碰。

### 8.5 血缘与热分叉

席位新增只读事实字段：`created`、`created_by`（在某席位回合里调用则是该席位，否则 `you`）、`spawned_by_seq`（创建它的那个回合的触发条目 seq）、
`parent_seat`（缺省 = `created_by` 若它是席位，否则 `null`；创建时可显式给）、`forked_from: {seat, handle, seq} | null`。

`POST /seats/<src>/fork {id, label?, model?, effort?, …任意席位字段覆盖}`：复制 src 的配置建新席位，`forked_from = {seat: src, handle: src 当前租约句柄, seq: src 游标}`
（src 还没有完成过回合的租约时二者为 `null`）。`label` 不复制（缺省 = 新 id）。
新席位首回合：适配器有 `fork` 模板且句柄存在 → 用它（占位 `{handle}` = 源句柄、`{new_handle}`），prompt 只喂 `forked_from.seq` 之后的增量；
没有模板或句柄已失效 → 自动退回「用当前黑板上下文起新句柄」，回合带信号 `fork_fresh`。分叉席位的「相关条目」= 自己的 ∪ 源席位在 `forked_from.seq` 及之前能看到的，所以退回新句柄时上下文不丢。
分叉回合因别的原因失败（句柄仍在）则租约清空，下一回合再试分叉。CLI：`fork --seat <src> --id <new>`（§8.12；`seat fork …` 为兼容写法）。

### 8.6 图片随条目透传

`refs[i].image`（本地图片绝对路径，如舞台批注截图）或 `refs[i].path` 本身是图片（按 mime 推断）→ 本回合待回应条目里的这些图片收集为模板变量：
`{image}`（所在参数组按图片逐个重复，如 codex 的 `["-i","{image}"]`）、`{image_dir}`（按去重后的所在目录重复，如 `["--add-dir","{image_dir}"]`）；
引用行渲染时附上绝对路径（格式 `prompt.formats.image`）。`turn.images = […]`，`preview` 也返回 `images`。只收存在的文件。
上传口：`POST /api/sessions/<sid>/uploads?name=<文件名>`（原始字节）→ `{path,url,sha,size}`，落在会话目录 `uploads/<sha12>-<名>`（同内容重传不另存）。CLI：`upload FILE [--name]`。

### 8.7 基线不拷贝

建会话立即返回；基线在后台扫：**只 stat，不读大文件**。清单项 `[size, mtime_ns, sha|null]`。只有不超过 `probe.inline_bytes` 的小文件才算 sha 并落盘（总量受 `probe.inline_budget_bytes` 限制，按最近修改优先），
用作日后的「改动前版本」；大文件永不在基线阶段拷贝。`session.baseline = {state: scanning|ready|error, files, bytes, stored_bytes, inline: pending|running|done, inline_step}`。
实现分两段：stat 一遍即追加 step 0（`baseline:true`，记录 `sha:null, stored:false`）并置 `ready`；随后存小文件（serve 用后台线程，CLI `init` 用独立进程），
存下的内容记进 `fills.jsonl {n,path,sha}`，读 steps 时合入对应记录；只有读前读后 size + mtime 都与基线一致的文件才算数。负责的进程死了由 `recover()` 接着做。
「基线」指基线步骤自己记下的那份 `size + mtime_ns`：独立进程 / 恢复任务补录时按它核对，**不**从当前的 `probe.json` 重建候选（那里可能已是后来的版本）。
文件在第 0 步之后变过、旧内容证实不了的，如实留在 `not stored`，绝不把新版字节登记到第 0 步名下。
之后的探针只对**实际变了**的文件落盘新版本（仍受 `max_file_bytes` 限制）；舞台 `resolve` 某个尚未存过内容的小文件时顺手落盘（同样记成 fill）。
git 仓库里，回合改了一个没存过旧内容的文件时，从回合前的临时索引树 `git cat-file --filters <tree>:<path>` 取回旧版本（大小与记录不符就不认）。没有旧内容可比的文件，`prev` 如实为 `null`。

### 8.8 工作区写锁（单写多读）与独立 worktree

按规范化 `cwd` 一把写锁，跨会话生效（`HUB/locks/<hash>.json = {cwd, holder, waiters[]}`，持有者 / 等待者 `{session,turn,seat,pid,pid_ctime,cwd,ts}`，pid 是该回合的 runner；进程不在即视为失效可回收）。
`access` 条目标了 `lock:"shared"` 的回合不取锁，任意并行（**只有 harness 自己就改不了工程文件的档位才许标 `shared`**：只读工具 / 只读沙盒。主控用的 `coord` 档 = 只读源码 + 能跑命令调黑板 CLI、没有写文件工具；做不到这一点的 harness 就没有 `coord`，它的主控用 `read` 或占锁的 `write`）；其余回合开跑前取锁，取不到则 `turn.status = "queued"`、`turn.waiting_on = {cwd,session,turn,seat}`，
按先来后到在前一个写回合落地后自动开跑（排队时间不计入超时；`stop` 可取消排队）。
席位 `worktree: true` 且 `cwd` 在 git 仓库里：首次开跑前 `git worktree add` 到会话目录 `worktrees/<seat>/`（分支 `hb/<sid>/<seat>`；记在只读字段 `seat.worktree_dir`），之后该席位的有效 cwd 是它（cwd 是仓库子目录时取对应子目录），自成一把锁，并入 `session.roots`；
不是 git 仓库则带信号 `worktree_unavailable` 退回排队。探针只把落在本回合有效 cwd / `out/` / `add_dirs`（`turn.probe_scope`）之内的改动记到本回合名下，其余记 `cause:"external"`；
落在**另一个正在运行的回合**范围内的改动不记，留给那个回合自己的探针。
worktree 的去留跟着会话生命周期：**归档**原样保留；**永久销毁**与**删除该席位**时连同目录、git 登记与临时分支 `hb/<sid>/<seat>` 一起清掉（8.4）。记录的 `worktree_dir` 不在本会话目录内的，既不复用也不清理。
回合里同步等子回合（CLI `run --wait`）时，若子回合要的写锁正被发起它的那个回合握着，两边都动不了——内核直接 409 拒绝这次调用（提示去掉 `--wait`，走缺省的异步派活 + 8.2 自动接力）。

`turn.status ∈ queued | running | done | failed | stopped | timeout`。SSE `turn` 事件新增 `ev:"wait"`（开始排队）。

### 8.9 拓扑（给前端画统属关系的只读归约）

`GET /api/sessions/<sid>/topology` →

```json
{"root":"lead","auto":{"relay":true,"max_hops":8},
 "seats":[{"id":"sol","label":"Sol","parent_seat":"lead","created_by":"lead","spawned_by_seq":12,"forked_from":null,
           "status":"running|queued|idle","running_turn":"t-9","waiting_on":null,"queue":[41,44],
           "leases":[{"handle":"…","born":"…","ended":"…","turns":3,"reason":"manual","current":false},{"handle":"…","born":"…","turns":2,"current":true}],
           "open_asks":[57],"worklog_open":[58,61]}],
 "edges":[{"kind":"spawn|fork|dispatch|reply","from":"lead","to":"sol","count":3,"seq":40,"turn":"t-9","last_ts":"…","live":true,"held":false}],
 "artifacts":[{"path":"E:/p/a.docx","name":"a.docx","last_step":7,"last_ts":"…","seats":[{"seat":"sol","steps":4,"last_step":7}],"live_turn":"t-9"}]}
```

`edges` 按 `(kind, from, to)` 聚合；`dispatch` = from 的条目触发了 to 的回合（`from` 可为 `you`；relay 回合不算 dispatch；席位队列里还没开跑的触发也算一条 `live` 的 dispatch），`reply` = 回合回复（`to` = 回合的 `reply_to`）；
`spawn` = `parent_seat → 席位`；`live` = 对应回合正在跑或排队；`held` = 8.2 的接力被暂停在这条边上（最近一次；接收方在这条回复之后又跑过或排上了回合，即视为已接手，`held` 归零）。节点另带 `label harness model`。
`artifacts` 只统计非基线步骤（`step.baseline` 为真的不算），按 `last_step` 倒序。
`artifacts[].live_turn` = 正在改它的那个回合。全部由日志、回合、步骤归约得到，内核不解释「复核」「对比」等业务含义，图上的形状（扇出、互指、分叉）自己会说话。
前端在 SSE `seats` / `turn`（start、wait、end）/ `step` 事件后重取。

### 8.10 会话私有插件

舞台插件三级来源，同 id 后者覆盖前者：内置 `lenses/<id>/` → `HUB/lenses/<id>/` → `HUB/sessions/<sid>/lenses/<id>/`。
`GET /api/lenses?session=<sid>` 返回合并后的注册表（`origin: builtin|hub|session`）；会话私有插件的 `base` 是 `/lenses/~<sid>/<id>/`，
该前缀下找不到的文件（`../_sdk/…`、`../_vendor/…`）逐级回落到 HUB 与内置。三处目录任一变动都经 SSE `lenses` 通知；`/state.lenses_rev` 也按会话算。**新增插件 = 丢一个文件夹，宿主零改动。**

### 8.11 实现补充（第二阶段内核落地时加的，均为附加字段 / 接口）

- `GET /api/sessions` 每项的计数来自 `state.json`（不读回合文件）；`/state` 新增 `last_ts`。错误体可带附加字段（如归档 409 的 `running`）。
- `turn.json` 新增：`parent_turn hop relay reply_to drained images waiting_on probe_scope cwd`。`DELETE /seats/<id>/queue` → `{seat, cleared:[seq…]}`；CLI `seat <id> --clear-queue`。
- `GET /api/adapters` 每项另带 `access`（该 harness 的 access 名**数组**，给席位表单作提示）与 `ctx_window`。
- CLI 新增 `topology archive unarchive delete upload`，`fork`（§8.12）。从席位回合里拉起的 runner / 后台进程不继承该回合的 `HARNESS_BOARD_*` 身份。
- 新会话/席位的策略缺省全部来自 `kit/defaults.json`；没有该文件时内核以空壳运行（无标记、无忽略表、无上限、无超时）。

### 8.12 第三阶段收尾勘误（接口形状不变，只有附加字段与更严格的语义）

- **keep-alive 请求体**：HTTP 外壳在路由前整段读掉请求体。此前忽略请求体的路由（`POST /unarchive` 带 `{}`）会把残留字节留在连接上，紧接着的请求行变成 `{}GET …` 得到 501——这就是「unarchive 之后 `GET /api/sessions` 瞬时失败」的根因。读侧另行加固：Windows 原子替换期间短暂打不开的文件按截止时间重试，不再当作「没有」。
- **`/fs/<sid>/<n>/…` 不给错字节**：有 blob 给 blob；没有时，只有该版本是此路径的最新记录、磁盘 `[size, mtime_ns]` 与探针清单一致（有 sha 再核 sha）才给磁盘文件；否则 404 `{"ok":false,"error":"not stored"}`。路径在第 n 步之前没有任何记录同样 404（会话 `uploads/` 按内容寻址，例外）。git 能取回的旧版本仍由回合收尾时补进 `fills.jsonl`。`resolve` 新增 `stored: bool`。
- **`GET /targets`** → `{targets, total}`。缺省：非基线步骤里出现过的文件（最近变动在前）＋ 各回合 `out/` 产物 ＋ `session.targets` 的 URL。`?all=1&q=<子串>&limit=<n>`：在全部已知文件（步骤 ∪ 清单）里按路径子串（不分大小写）浏览/搜索，`limit` 缺省取 `defaults.targets.page`；`total` = 过滤后截断前的文件数。
- **忙回合索引**：`HUB/sessions/<sid>/busy.json = {turns:[tid…]}`，忙状态写入前登记、终态写入后除名；`recover()`（每次 `start_turn` 都调）与归档 / 销毁只看它与各席位的 `running_turn`，不再扫全部 `turn.json`。
- **CLI**：顶层 `fork --seat <src> --id <new> [字段] [--json …]`；`seat fork --seat …` 保留为兼容写法，名叫 `fork` 的席位不再被误当分叉。
- **`defaults.turn`** 新增 `live_text_chars / live_tool_chars / step_label_chars`（live 事件与步骤标签的显示截断，`0` = 不截；日志与 prompt 从不截）；新增 `defaults.targets.page`；`prompt.formats.clipped`（摘录超长时的截断记号，缺省 `{text}…`），会话缺的格式键回落到 kit。
- **销毁会话**先按精确 PID 杀 runner / harness 树，再放 `stop` 标记（反过来会让 runner 先自行收工退出，与击杀竞速）。

### 8.13 第四阶段：交叉审计收口（与前文冲突处以本节为准）

**握手令牌（工作台写接口的归属）。** 一个高熵随机令牌，每个数据目录一份，存在 `HUB/.hb_token`，门面重启沿用同一份（2026-11-29 起；此前每次启动都换，重启服务会让开着的窗口发不出消息）。页面若仍拿着对不上的令牌，写请求被拒时页面自己重新载入、把没发出的字放回输入框。它只在一个地方发出：`GET /`（或 `/index.html`）且是顶层文档导航（`Sec-Fetch-Dest: document`，或不带该头的非浏览器客户端）时，
写进页面的 `<meta name="hb-token">`；脚本 fetch、iframe 加载同一地址拿到的页面不带它，`/fs/`、`/lenses/`、`/ui/` 下任何响应都不带。
凡带 `Origin` 头的写请求（`POST / PUT / PATCH / DELETE`，即浏览器页面发出的）必须带 `X-HB-Token` 且相符，否则 403；**不带 `Origin` 的本地调用（CLI、Python 脚本、`seed.py`、inbox）不需要令牌**，零配置照旧。
`ui/api.js` 载入时把令牌读进模块闭包并立刻把 `<meta>` 从 DOM 删掉。Electron 壳的 `hb:capture` / `hb:pickDir` 首行校验调用来自主框架。测试钩子 `window.__HB` 只在壳自己的自动化运行（`--shot` / `--selftest`）里挂出。
这是「给写接口加一道归属校验」，不是沙盒：作品与工作台仍然同源（为了保住本地网页 / 游戏的完整运行与点击定位），它够不到令牌、直接调不动写接口，但同源脚本原则上仍能触碰顶层页面的 DOM。要预览完全不可信的内容，请先在别处看。

**在线换盘（`POST /api/hub {hub_dir, migrate?}`）。** 一次操作只落在一个数据根上：每个 HTTP 请求、每轮 inbox 扫描、每条 SSE 在开始时把当次的 `HUB` 固定住（线程内 `hub()` 不再随配置变）。
换盘在进程内互斥：先等在途的写请求走完并挡住新的，再严格查忙（`busy.json` ∪ 各席位 `running_turn` 逐个回查 `turn.json`，外加在跑的基线扫描；不看 `state.json` 摘要）→ 有则 409 `{running:[sid…]}`。
`migrate:true` 把会话复制过去并重定位会话自有的东西：指向旧会话目录的绝对路径（上传件、回合产物）改指新目录；worktree 不复制（它的 git 登记属于原处），`worktree_dir` 清空、失效的 worktree 根从 `roots` 摘掉，新副本首次要用时自己再建。
完成后 `server.hub_epoch` 加一，开在旧根上的 SSE 随即结束；前端换盘成功后**无条件重载页面**（两边可能有同名会话）。返回值另带 `previous`、`migrated[]`。

**其余收口。**

- 席位表的读改写事务对 `seats.json` 严格读：文件在但持续读不出或内容损坏 → 事务中止并报错，原文件一字不动（只有文件确实不存在才当作空表）。
- 条目缓存按日志文件的身份（卷 + 文件号 + 创建时间）校验：另一个进程删掉并用同一个 `sid` 重建的会话不会命中上一代的缓存。
- 上传的临时文件名带进程、线程与随机串；同内容并发上传，后到者发现目标已在即视为成功。
- 前端断线重连：条目从手里最后一个 `seq` 起分页取到取完再合并（不是重读前若干条）；仍在跑的回合按各自已有的事件序号补读；内核已记为终态的回合，其实时气泡据回合终态结清。
- `kit/` 编辑器里的正文只属于它读自的那个文件：读请求带序号，过期的应答丢弃；读失败不清空正文，且在重读成功前不能保存；名字指向尚不存在的文件 = 新建。
- 新建会话表单的主控席位预设是数据：`kit/defaults.json` 的 `lead_seat`（任意席位字段 + `access_prefer` / `effort_prefer` 两个有序愿望单，取所选 harness 提供的第一个）与 `lead_mounts`。席位建成之后才设 `session.lead`；没建成则留在表单上给出可重试的提示，已建的会话不重复创建。

### 8.14 第五阶段：主控在回复里派活（与前文冲突处以本节为准）

**为什么。** 主控派活原本只靠在自己的 shell 里跑 `hb`。实测 agy 在后台（`-p`）模式下任何命令都会被自动拒绝，而且一被拒就整轮放弃、回复为空；codex 的只读沙盒写不进数据仓。于是主控换成这两家就派不了活，也违反了 PRODUCT_RULES 第 1 条。agy 的放行规则只认一字不差的整条命令，按前缀放行和钩子都只能写进全局配置，不能只对黑板调用生效，所以不走"给 CLI 开权限"这条路。

**动作标记（act）。** `markers` 里带 `act: true` 的名字（默认 `hb`）是动作标记，两种写法：
- 单独一行 `[hb] <参数>`，参数按 POSIX shell 规则切分，就是一条黑板 CLI 命令（子命令在前）。
- 一个信息串为动作标记名的代码块（```hb）：第一行是命令；命令没带 `--text` 时，后面几行（去掉共同缩进、首尾空行）就是 `--text`。一块一条命令。

只在回合结束时（`_close_turn`，回复条目写入之后）按回复里的顺序执行，流式中途不执行。执行效果与该席位在自己这一回合里跑同一条 `hb` 完全相同：同一个调用者、同一个会话、以这一回合为父回合（`hop`、`reply_to`、§8.2 的回调照旧）；`run` 一律不等待。
谁可以执行、能执行哪些子命令都是数据：`defaults.act = {seats, commands, deny_flags, sender}`（会话可以带自己的 `act` 覆盖）；`seats` 里的 `"$lead"` 指当前 `session.lead`。
执行失败或不允许的，每条记一个 `{kind:"msg", from:<act.sender>, to:[该席位, "you"]}` 条目，正文以「没执行」开头写清原因；回合信号加 `act_failed:<n>`。这个条目本身不触发新回合，主控下一次被叫起来时会读到它。

**协调档（coord）三家都有。** claude：只读工具 + 能跑命令（可以直接跑 `hb`，也可以写动作标记）；codex：只读沙盒；agy：`--mode plan`。三者都 `lock: shared`。档位的 `access_meta.<档>.prompt` 是给这个席位看的一段话，`build_prompt` 把它放在在场席位名单后面（例如告诉 agy 主控"一跑命令整轮作废，派活写在回复里"）。
换 harness 时如果原档位新 harness 不提供：主控席位按 `lead_seat.access_prefer` 重新挑，其它席位用新 harness 的 `default_access`。

**agy 的拒绝要看得见。** agy 的最终事件带非空 `denied_actions` 时，这一回合记为失败，错误信息写明被拒的操作；界面上显示成错误条，而不是一个被藏起来的空回复。发给人的回复如果什么内容都没有，界面显示一行灰字「这一轮没有输出」，点开是回合详情。

### 8.15 状态的叫法和按钮是数据（2026-11-29）

条目能发生什么是机制：`TRANSITIONS`（每种条目、每个操作从哪些状态到哪个状态），经 `/state.transitions` 给界面。状态叫什么、哪些操作做成按钮是策略：`kit/defaults.json` 的 `words`（会话可按条目种类覆盖），经 `/state.words` 给界面。`ui/words.js` 是唯一读这两样的地方：按钮只在 `transitions` 允许、且 `words.<种类>.ops.<操作>` 给了按钮（可再用 `on` 限定状态）时出现；同一个词的几种状态对人是一组。

能直接派活的席位（`acting_seats`，默认主控）写的共识当场生效、写的决策当场记为已阅（同席位补一条 mark，日志可查、人可推翻）；早于这条规则的条目不追溯。worklog 多了 `ack`（open → acked）。

### 8.16 忙着的席位当场收消息（2026-11-29）

作者："我中途给主控发信息他不理我"——主控一轮跑了半个多小时，人的话一直排在队列里。适配器写了 `live_input`（且有 `stdin_json`）的 CLI，一轮进行中 stdin 不关：

- 这时发给该席位的普通消息（没带换模型、新租约、relay、重试这些"要自己一轮"的参数，没带图片，回复去向和这一轮相同）不进 `seat.queue`，而是写进这一轮的 `turns/<id>/inbox.jsonl`；runner 按 `kit/prompt.inject.md` 把它写进 CLI 的 stdin，记进 turn.json 的 `injected`，live 里发一条 `inject`。
- CLI 第一次给出结果（或终止性错误）时 runner 关掉输入；之后到的消息照旧排队。Claude Code 会在下一个工具边界把消息并进当前这一轮（一个结果）；agy 在同一个进程里紧接着再答一轮（多个结果）。回复是所有结果按顺序拼起来。
- 收尾时，这一轮没成功（失败、超时、被停）或没写进去的消息放回队列最前面，不会丢；成功时这些序号记进租约的 `seen`，下一轮 resume 的"新消息"里不再重复。
- 界面：人的消息还在某个席位队列里时气泡下标 `words.msg.states.queued`（排队中），已经送进正在跑的一轮时标 `injected`（已送达）；那一轮结束就不再标。

### 8.17 停掉的一轮不丢记忆（2026-11-29）

作者把跑了 46 分钟的主控停掉，下一轮从那一轮之前的对话记录接着走，那 46 分钟做过什么全忘了。原因：claude 每轮 `--fork-session` 到新 id，只有成功的一轮才把租约挪过去。适配器写了 `resume_partial` 的 CLI（现在只有 claude，实测过被强停的记录能 resume、记得停前做到哪），一轮被停或超时、且已经干过活时，租约照样挪到这一轮的记录、游标挪到这一轮的提示词，信号记 `kept_partial`；下一轮从停下的地方接着走。没干过活就停的、没写这个标记的 CLI，租约不动（和以前一样）。送进这一轮但没答到的消息照旧退回队列。

### 8.18 工人按真实上下文换班（2026-11-29）

作者："施工agent的轮换没生效，一直都是那一个工人在干活"。施工席位从 13:21 起一直续同一个 Codex 线程：席位没有换班规则；Codex 每轮报的是整条线程的累计 token（一轮报 8670 万），界面上下文条恒满，Codex 自己压缩上下文也只记在它自己的会话记录里，黑板看不到。现在：

- 适配器 `usage_cumulative`：内核把累计数换成这一轮的增量（租约上记 `usage_total`）。
- 适配器 `session_log`：回合结束后读 CLI 自己的会话记录（glob 带 `{handle}`，只读本轮新增的部分），取最近一次的上下文大小、窗口和压缩记录；有就以它为准，窗口记进 `metrics.ctx_window`，压缩记成 `compacted`。
- 换班规则默认值是数据：`seat.lease_policy = {rotate_on_compact: true, max_ctx_ratio: 0.6}`，即 CLI 压缩过、或上下文超过窗口六成，下一轮就换新工人（主控模板仍是自己的 `rotate_on_compact`）。

### 8.19 文件栏：只放产物，跟着派活走（2026-11-29）

作者："数据的分发和右边的那些文件是解耦的…全部文件都在这而且找个文件翻半天"。ChroMAI 会话的文件栏挂着 4827 个文件，绝大多数是工人在自己 out/ 里留下的测试临时目录、缓存和代码副本；文件平铺、每个文件各拉一根线，看不出哪次派活做了什么。

- **草稿不上栏（数据）**：`defaults.json` 的 `rail.ignore`（gitignore 风格，只在被监视的文件夹以内匹配，项目自己放在 pytest-of-… 下也不受影响）和 `rail.out_depth`（一轮的 out/ 只取最外层的文件）。`targets` 和 `topology.artifacts` 用同一条规则（`rail_filter`）。
- **按派活分组**：`topology.tasks` 每轮一项：席位、状态、时间、触发它的那条消息第一行（去掉 markdown，作标题）、这一轮改过或产出的文件；没有回合的改动归一张卡（`rail.untracked_title`）。
- **界面**：右栏顶上一个搜索框（先搜栏里的，再搜整个工作区），下面"任务 | 目录"两种看法。任务：每次派活一张卡，点开 / 再点收起，正在干的和最新的一张默认展开；选中拓扑里的席位时只留它的卡；拓扑的线连到卡上，不再每个文件一根。目录：项目文件夹在前、各轮产出在后（新的在上，默认收起），文件夹旁标数量。

### 8.20 工具席位只交 JSON 回执（2026-11-30）

作者："工具模型就该像编译器/构建机一样，干完活只吐一份冷冰冰的机器回执（JSON），不准往主对话里灌散文、私货建议和自我辩护"。执行席位的自由文本、文风和长篇建议进了主控的上下文，会被当成事实或共识继承下去。

- **谁交回执（数据）**：`defaults.json` 的 `receipt.harnesses` 里列出的 harness（缺省 codex）上的席位，主控除外（主控要跟人说话）。席位的 `receipt` 可以写 `"json"`（强制交回执）或 `"prose"`（允许散文，按不可信处理）；`hb run --allow-prose`（HTTP `POST /seats/<id>/run` 带 `allow_prose`）只放行这一轮。是否交回执在回合真正开始时定，记在 `turn.json` 的 `receipt`。
- **Schema**：`kit/receipt.schema.json`（`HUB/` 同名文件覆盖），字段只有 `status`（done / blocked / failed）、`completed`、`artifacts`、`metrics`（`[{name, value}]`）、`commands`（`[{cmd, exit_code}]`）、`blocker`，不收任何观点或建议字段。同一份 schema 既交给 CLI 让模型生成时就受约束（适配器占位 `{receipt_schema}`，codex 的 `--output-schema`，新开和续上都带），也是内核校验的标准。schema 里不写长度限制（会让模型卡住），长度由内核按 `receipt.limits` 硬截断，截过的字段记在 `truncated`。原作者例子里的 `metrics: {key: value}` 改成数组，因为结构化输出不允许自由键名的对象。
- **回合结束时（0 模型）**：原始回复只写进 `turns/<id>/raw_reply.txt`；思考、工具日志本来就只在回合目录里。回执合法：`files_changed` 由内核按这一轮的快照步骤生成，覆盖模型的说法；`artifacts` 逐个查盘，不存在的移到 `missing`；`status` 是 done 时 `blocker` 清空。黑板上的消息是这份回执（一个 json 代码块），`data.receipt` 存同一份。回执不合法（不是 JSON、字段不对、多了字段）：判 `invalid_receipt`，黑板只得到一行（`receipt.words.invalid`），原文不上黑板。回合本身失败、没有回执：照旧显示错误，`data.receipt.status` 是 `no_receipt`。这两种情况另附 `facts`：用 `receipt.fact_lines.patterns` 从原文和 stderr 里只挑带路径、行号、退出码、实测数字的行，逐行截短，不带评价和叙事。
- **标记和动作不读**：回执席位的文本不扫 `[worklog] [pin] [ask] [hb]` 等标记，流式过程中也不扫。它在自己的回合里调 `hb post` 或 `hb run --text` 往黑板写字或给别的席位发话，一律拒绝（403，`receipt.words.refused`）。
- **别的席位怎么读**：提示词里回执和放行的散文都包在 `prompt.formats.receipt` 里（缺省 `<worker_receipt source=… seat=… mode=… trust="untrusted">…</worker_receipt>`），回执用紧凑 JSON。放行的散文（`data.untrusted`）只进收件人和作者自己的上下文，`scope: all` 的席位也看不到，不会广播。
- **演示**：脚本演员只会说散文，`demo/seed.py` 在演示数据目录里把 `receipt.harnesses` 置空。

### 8.21 自带驱动：网页版 Gemini 席位（2026-11-30）

`drivers/gemini_web.py` 通过 BrowserOS 操作网页版 Gemini（人自己的订阅，额度和 agy 分开），对内核来说就是一个 CLI：适配器 `gemini-web`，输出照 agy 流格式，对话 id 当租约 handle。适配器的 `exe` 可以写 `{python}`（内核自己的 Python）和 `{root}`（安装目录），自带驱动因此在没有 Python 的电脑上也能跑。新对话默认切到网页的 Task 模式（Chat 更容易撞额度；`--mode chat` 可改，已有对话保持开头的模式），Task 的回答以底部状态行收尾，驱动据此判断答完。驱动带两样可复用能力：`--file` 指名的文件作为附件上传（只在席位目录、数据表永不上传；从提示词里扫路径默认关，Harness 的提示词带整段讨论，会扫出一堆旧路径把回合卡住），以及纯文本协议的本地只读工具循环（`drivers/tool_proxy.py`：ls / find / grep / read；轮数、请求数、长度都可以在数据里设上限，网页席位全部不设，只保留两条消息之间的最短间隔）。细节和网页上"导入代码"入口的调查结论见 `drivers/README.md`。超过 `paste_max_chars` 的消息改成 `.md` 附件发（输入框一次只收约 13.7 万字）；大附件分块先送进页面再拼起来上传（一次调用带 15 MB 会断开 BrowserOS）。`--bundle`（席位的 `extra_args`）每一轮把工作区打成 zip 带给网页版背后的云端 Linux 机器（git 管的文件 + 未提交改动，去掉 `attach.deny_ext`，带上本机的 pytest 到 `_hb_vendor/`），它在那里跑命令和测试、把改动以 diff 交回，由施工席位在本机落盘。

### 8.22 闹钟：席位到点自己接着干（2026-11-30）

`hb wake --in 30m --text "…"`（或 `--at <ISO 时间>`；回复里写 `[hb] wake …` 也一样，是回复动作之一）给一个席位定闹钟，不写 `--seat` 就是自己（人定的就是主控）。闹钟是一条 `kind: wake` 的黑板条目（只在黑板上，不进对话）加上 `session.json` 里 `wakes` 的一行；服务器后台每 `wake.sweep_sec` 秒扫一次，到点的由黑板的声音（`act.sender`）把 `wake.words.fire` 发给那个席位并起回合（席位忙就进队列），它的回复照常给人看。`hb wake` 列出、`hb wake --cancel <编号>` 取消（记一条 dismiss 标记）。一个席位最多同时挂 `wake.max_pending` 个，最早 `wake.min_sec` 秒后才响；归档的会话闹钟不响、保留到取出。服务器不在跑时闹钟不响，下次服务器起来时补响。
