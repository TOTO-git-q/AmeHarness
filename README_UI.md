# harness-board · 工作台与 Electron 壳（ui/ · app/ · demo/）

> 这份说明写于第二阶段，之后作者又定了一批界面规矩（共识和决策合进一个便签窗、没有单独的决策账本、开局只有主控、舞台默认收起、不写说明文字等），见 [PRODUCT_RULES.md](PRODUCT_RULES.md)；冲突处以那一页为准。

第二阶段重做的工作台：一张从左到右读的流向图 —— **沟通 → 编排拓扑 → 舞台**，三块之间用真实连线接起来。
纯静态（原生 ES modules + CSS，无框架、无构建、无 CDN）；所有内核调用收口在 `ui/api.js`，只走 ARCHITECTURE.md §4 / §8。
视觉基因来自 `ui/ngo/`（ngo-style-kit 拷贝，只读）；工作台自己的样式全在 `ui/app.css`，只用 `ngo.css` 的变量。

## 启动

| 方式 | 命令 |
|---|---|
| 双击 | `start.vbs`（无黑窗） |
| PowerShell | `.\start.ps1 [-Session <sid>] [-Port 47800]` |
| 演示（独立的 `.demo_hub`，首次自动播种） | `.\start.ps1 -Demo [-Scene orchestra\|web\|docx\|xlsx\|pptx\|three\|media]` |
| 直接 | `C:\dev\electron33\electron.exe .`（`npm run ui`） |
| 浏览器 | `python board.py serve` 后打开它打印的 URL（`/?session=<sid>`）；没有原生窗口键和舞台截图，其余一样 |

Electron 先读 `HUB/server.json` 并请求 `/api/health`：活着就直接连；否则 `spawn python board.py serve --port 0`，退出时只按**精确 PID**
`taskkill /PID <pid> /T /F` 结束自己起的那个。每个进程独立 `userData`（`.tmp/B/…`）。窗口用 `titleBarStyle:'hidden'` +
`titleBarOverlay`（标题条 `#f0d1f1`，符号 `#4d23cf`）：我们自绘的标题条就是唯一一层窗框，原生三键由系统画。
`preload.js` 只暴露一个能力：`window.hbShell.capture(rect)` → PNG 字节（舞台锚点附图用）。

## 一级主视野

- **沟通**：头部就是树根（`session.lead` 席位）：头像块、负荷水位格、缓存色温、运行态。JINE 气泡（人右绿、席位左冰蓝，长回复用阅读字体）；
  发给 `you` 的未决 `ask` 落在底部托盘、可就地作答；收件人小签默认树根（拓扑节点悬停出现「对它说」键、席位窗里也有）；舞台锚点以引用小签带回。
  回合进行中的流在气泡里实时长出来：文本增量 + 气泡底部一条进度轨（一格一个工具调用：实心 = 做完，闪 = 在跑）+ 打字点。
  多张未决提问是一摞：只展开最上面一张（带作答框），其余只露一条边和提问席位的色块，答完一张下一张顶上来。只有人自己的滚动能让视图离开底部。
- **编排拓扑**：`/topology`（缺失时 `api.js` 由 `state + turns + steps` 归约出同形状）。缩进树，规则只有一条：图上每个记号不看图例就得能读懂。
  树线 = 统属（父 trunk → 子 stub）；一根枝上有往来时画成两条道：上道派活（▶ 进子节点）、下道回执（◀ 回到父 trunk），箭头前 1–3 个小点 = 来往过几次；
  只有 `live` 的道上有脉冲（席位色小箭头，随线转向）；祖先越级派活走自己的道，穿过中间的 trunk 处断开一格；分叉 = 源 trunk 上的大菱形 + 台阶斜线落到分叉节点顶边；
  你直接对工人说 = 从沟通栏边缘来的绿色道（绿 = 你的气泡）；被挂起的接力（`relay_held` / `relay_paused`）= 回执道上停住的方块，方块本身就是「继续」键；
  兄弟/非亲属往来走右侧槽的直角括线；等工作区锁 = 沙漏 + 指向持锁节点的琥珀虚线；历史班次 = 卡后一摞旧卡；正在产出的作品 = 节点 → 作品栏的连线 + 箭头。
  负荷 = 一排水位格；缓存 = 温度计（柱高 = 距变冷还剩多少，颜色 = 冷热；无租约 = 虚线空管）。
  决策：每个节点只展开**最新一张未决**卡（回合中途刚冒出来的带亮黄角标），其余未决收成一排迷你卡（悬停 = 那句话，点击 = 全部展开）；已钉、已否不占位。
  生效 Pins 是顶上一排不带字的冰蓝小便签（悬停看字、点开共识板），只有提议中的展开成虚线便签（点一下接受）。悬停/选中节点：无关的退后，相关连线加粗，作品栏与时间轴同步高亮。
- **比例**：沟通 22% · 拓扑 24% · 作品栏 + 舞台其余（≥ 52%），1366 宽同样成立。标题条右侧：接力图形 + `.ngo-switch`（开 = 紫底白钮在右）、共识 = 小便签上一格一个点（虚线点 = 待接受的提议）。
- **舞台**：作品栏（图标 = 匹配插件的 `lens.json.icon`，图片按整数倍或整数分之一像素化显示；末尾「打开别的文件」走 `/targets?all=1&q=`，内核不支持时不显示）、
  Lens 容器（§5 宿主侧完整实现；`stage:load` 一律带 `chrome:"compact"` 与 tokens 里的像素字体 `--hb-chrome-font(-src)`、斜角色 `--hb-bevel-hi/lo`）、
  分步时间轴（颜色 = 改它的席位；当前显示的那格立起来带环：实时绿、回看琥珀；实时头始终带一面小绿旗；当前格下三色小点 = 这一版的增/改/删，数字在悬停气泡；
  悬停任一格 = 谁改的、改了哪些作品）。对比 = 卷帘：上一版与这一版两个同插件 iframe 等大叠放，拖动分界线揭开，角上「前 / 后」色块，只露一条插件顶栏，滚动同步。
  回看到内核没有留底的版本（`resolve.stored === false`）时，舞台是一张虚线空页的图，不向插件要不存在的字节。
  普通点选后在点选处冒出图钉键，一点就把锚点带回输入框（Electron 内同时截下舞台画面 → `POST /uploads` → `refs[i].image`；键变成 ✓）。

## 二级窗口 · 三级检查器

浮动 `.ngo-window`（可拖、只有一个激活：薄荷青 + 硬投影，其余变灰；从被点的东西那里 `ngo-open` 弹开；Esc 关最上面的）。窗口尺寸跟内容走（有上限，超了才在里面滚动）。
席位窗开在被点节点的正下方（被点的节点和它的上游始终露着；下方放不下才开到拓扑栏右侧），头部是 TaskManager 式的状态行：上下文（大号数值 + 灰分母 + 逐回合负荷柱）、
缓存（温度计 + 距变冷倒计时条 + 逐回合命中率柱）、待办（信封）、当前班次（第几班 + 一格一回合）；原始字段只在「原始字段 ›」进去的三级检查器里。
班次页是承接链：一班一节、一格一回合（点格 = 该回合检查器），当前班次席位色、旧班次灰，节与节之间的箭头上是换班原因，分叉来源从上方汇入。
接力时间线：像素直角折线（横 → 竖 → 横）+ 箭头，泳道头吸顶，step 菱形可点，悬停一条线高亮它两端的回合。席位窗（轨迹 / 班次 / 操作）、接力时间线（泳道）、会话柜（进行中 / 归档柜 / 永久销毁，销毁须输入会话名）、
共识板、决策账本、步骤详情、席位表单、`kit/` 文本（候选取自席位 `mounts`）。三级检查器从右缘滑出：prompt.md、argv、用量、归一事件流、events.jsonl、diff.patch、stderr、turn.json / 原始 JSON。

## 去硬编码

UI 里没有插件 id / harness / 模型 / 角色名单、没有 `kind` 白名单（只认 §2 的四种内核 kind，其余一律当消息画）、没有固定流水线阶段。
插件由 `GET /api/lenses?session=<sid>` 动态发现，按 `ext / glob / url / mime + priority` 选择，SSE `lenses` 到达即热重载。模型与档位一律自由文本（`/api/adapters` 只做 datalist 提示）。
席位识别色 = id 哈希落到色板槽位（同屏冲突时按哈希顺序顺延），与名字无关。演示文案全在 `demo/seed.py` 的数据段里。

## 截图与自测

```
C:\dev\electron33\electron.exe . -- --shot <scene> <out.png> [--size 1680x1000] [--query "a=b"] [--drive <name>] [--keep-hub]
C:\dev\electron33\electron.exe . -- --shot orchestra <outDir> --batch "01-main:-,02-topology-link:hover-node,…"   # 播种一次，每张一个新离屏窗口
node app/shots.mjs [outDir] [filter]        # 全部验收截图：01–12（orchestra）、20–25（六种作品）、30（1366×768）、motion-a/b
C:\dev\electron33\electron.exe . -- --selftest   # 关键交互断言（真实鼠标键盘 × 真内核）
```

**注意 `--`**：Electron 会让「形如 URL 的参数后面还跟着参数」时直接退出，参数一律放在 `--` 之后。
每次都是临时 `HARNESS_HUB_DIR`（`.tmp/B/hub-*`）→ 真内核 → `python demo/seed.py --scene <scene> --url <kernel>` → 加载 → 等 `window.__HB_READY` →
可选驱动（`app/drives.js`：`hover-node hover-badge seat-window seat-shifts seat-actions relay inspector sessions delete-confirm anchor-to-chat compare probe`）→ 截图。
渲染进程 console error、页面异常、横向滚动条都判失败。离屏窗口（`show:false`）不推进合成动画，所以离屏运行给 `<html>` 加 `still`：弹入动画直接停在终态。
动画本身另用 Chromium 离屏渲染（`webPreferences.offscreen`，窗口从不显示、不抢焦点、不进任务栏）真实地走时钟：batch 里的 `motion` 项隔 ~420ms 连拍两帧到 `motion-a.png / motion-b.png`，
并断言连线带区域两帧有像素差、`#wires .pulse` 的位置变了。
结束时先经内核自己的 `stop`（精确 PID + 创建时间）停掉临时 HUB 里仍在跑/排队的回合，再按精确 PID 结束自己起的内核。

## 演示播种 `demo/`

`demo/seed.py` 只走公开接口（HTTP + 回合内的黑板 CLI），`demo/actor.py` 是脚本演员（不调模型，走真实回合 / 文件改动 / 快照；能在回合里调
黑板 CLI（`HARNESS_BOARD_PY` + `HARNESS_BOARD_SCRIPT`，或 `hb`）建席位、分叉、派活、中途 post worklog/ask，能流式吐字、能 `hold` 住回合）。只在临时或 `.demo_hub` 里写 `HUB/adapters.json`，
有非演示会话的 HUB 拒绝播种。某项内核能力缺失时探测后跳过，末行 JSON 报 `skipped:[…]`。

| 场景 | 内容 |
|---|---|
| `orchestra` | 树根 Fable 在自己的回合里用 CLI 建出 Sol 并派活（真血缘）；Astra 从 Sol 分叉；Neon 只读复核；Opus 换过两次班；截图时 Fable 与 Sol 在跑（流式气泡、脉冲、刚冒出的决策），Opus 等 Sol 的工作区锁，Sol 有两封待办；生效/提议 Pins、发给你的 ask、已钉/已否/未决 worklog、被挂起的接力；另播一个进行中会话与一个已归档会话 |
| `web docx xlsx pptx three media` | 六种作品，各挂对应插件，多步历史 |
| `selftest` | 自测用 |

## 文件

`ui/index.html` `app.css` `main.js`（启动/布局/标题条）`api.js`（唯一内核出口 + 拓扑归约）`store.js` `chat.js` `topo.js` `wires.js`（跨区连线层）`stage.js`（§5 宿主）
`windows.js` `wins.js`（二级窗口）`inspector.js` `seatviz.js` `tip.js` `toast.js` `util.js` · `ui/img/`（ngo 素材库图标）· `lenses/fallback/` ·
`app/main.js` `preload.js` `drives.js` `selftest.js` `shots.mjs` · `demo/seed.py` `actor.py` · `start.ps1` `start.vbs`
