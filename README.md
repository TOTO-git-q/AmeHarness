# AmeHarness

> 内核的行为以 [KERNEL_SPEC.md](KERNEL_SPEC.md) 为准，代码地图见 [README_KERNEL.md](README_KERNEL.md)。

多 Harness 协作黑板 + 插件化实时舞台。一个 Meta-Harness：顶层会话（对话、Pins、Worklog、产物快照史）归它所有，
`claude` / `codex` / `agy` 的原生会话只是挂在席位名下、可生可灭的租约句柄。契约见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 启动

| 想做什么 | 命令 |
|---|---|
| 打开工作台（便携版） | 解压后双击 `AmeHarness.exe`。所用 CLI 须已安装并登录。数据目录默认为 `<home>/.gemini/harness_hub`，可在应用内修改。 |
| 先看演示（独立的 `.demo_hub`，首次自动播种编排总台） | `.\start.ps1 -Demo [-Scene docx]` |
| 只起内核，用浏览器看 | `python board.py serve`，打开它打印的 URL |
| 命令行操作黑板 | `python board.py init|say|run|stop|carry-on|order|standing|seat|step|restore|preview|watch …`（见 [README_KERNEL.md](README_KERNEL.md)） |

演示会话由脚本演员 `demo/actor.py` 驱动（不调用模型），但走的是真实内核管线：真实回合、真实文件改动、真实快照与插件渲染。

打包：`python tools/build_release.py`

## 目录

| 路径 | 内容 |
|---|---|
| `board.py` · `hub_server.py` | 内核 + CLI；HTTP/SSE 薄门面（纯标准库） |
| `kit/` | 可编辑的文本与数据：`harnesses.md` 全员特征档案、`convention.md` 协作约定、`adapters.json` harness 适配表 |
| `ui/` · `app/` | 工作台：沟通 → 编排拓扑 → 舞台 一张流向图（纯静态）；Electron 壳、`--shot`、自测（见 [README_UI.md](README_UI.md)） |
| `lenses/` | 舞台插件：六个内置 + `fallback`；`_sdk` 协议封装；`_dev` 独立调试宿主与验收（见 [lenses/README.md](lenses/README.md)） |
| `samples/` | 真实样本（docx / xlsx / pptx / 3D / 网页 / 图表 / PDF）及确定性生成脚本 |
| `demo/` | 演示播种（只走公开接口）：`seed.py` + 脚本演员 `actor.py` |
| `tests/` | 内核与接口的 pytest（假 harness，不调真 CLI） |

## 验证

```
python -m pytest tests -q -p no:cacheprovider                 # 内核 + HTTP/SSE
C:\dev\electron33\electron.exe lenses/_dev/verify.js          # 六个插件：真文件渲染、热刷新、差异、真实点击批注、截图
node app/shots.mjs                                            # 工作台全部验收截图（真内核 + 播种 + 离屏 Electron）
C:\dev\electron33\electron.exe . -- --selftest              # 工作台 × 真内核：发话/流式/决策/排队/分叉/插件热加载/归档/销毁
C:\dev\electron33\electron.exe . -- --shot <orchestra|web|docx|xlsx|pptx|three|media> <out.png> [--drive <name>]   # 端到端真截图
```

所有测试与截图都用临时 `HARNESS_HUB_DIR`，不碰真实数据目录。清理进程一律按精确 PID。

## 新增一个舞台插件

在 `lenses/<id>/`（或运行中的 `HUB/lenses/<id>/`）放 `lens.json` + `view.html`，工作台无需刷新即热加载。写法见 [lenses/README.md](lenses/README.md)。

## 新增一种 harness

在 `kit/adapters.json`（或 `HUB/adapters.json`）加一条 JSON。输出是纯文本或已有流方言时不用写代码。
