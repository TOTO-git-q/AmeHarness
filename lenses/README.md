# Stage Lens 插件 · 一页速查

舞台插件 = `lenses/<id>/` 下的 `lens.json` + `view.html`（可再拆 js/css）。宿主只给 URL 和步号，**解析、渲染、求差异、命中测试全在插件里用浏览器端 JS 完成**。唯一契约是 `ARCHITECTURE.md` §5。用户/主控也可以把插件放进 `HUB/lenses/<id>/`（同 id 覆盖内置）。

## 写一个新插件（5 分钟）

```jsonc
// lenses/my-lens/lens.json
{"id":"my-lens","name":"我的插件","icon":"🔎","version":"1.0.0","entry":"view.html","priority":50,
 "match":{"ext":[".foo"],"glob":[],"url":[],"mime":[]},"capabilities":["diff","annotate"]}
```

```html
<!-- lenses/my-lens/view.html -->
<link rel="stylesheet" href="../_sdk/lens.css"><script src="../_sdk/lens.js"></script>
<div id="out"></div>
<script>
HBLens.onLoad(async (msg) => {                       // 挂载后与每次目标变化都会调用：原地热刷新，保住视角
  const url = msg.target.url + '?hbstep=' + msg.step.n; // 带步号防缓存；按 target.name / ext 判类型，不要解析 URL 结构
  const cur = await HBLens.fetchText(url);
  const prev = msg.prev ? await HBLens.fetchText(msg.prev.url) : null;
  render(cur, prev, msg.state);                       // msg.state = 上次 HBLens.setState 存的视图状态
  drawPins(HBLens.annotations);
  return { changes: { added: 1, changed: 0, removed: 0 } }; // -> stage:rendered.info（宿主与验收会读）
});
HBLens.onAnnotations(drawPins);                       // 批注列表变了：重画带编号的 .hb-pin
HBLens.onFocus(({ locator, anchor }) => { /* 滚到锚点并闪烁（.hb-flash） */ });
document.addEventListener('click', (e) => HBLens.point({ locator: 'item[3]', anchor: { i: 3 }, excerpt: '…' }));
// point(): 批注模式开 -> stage:annotate；关 -> stage:select。视图变化时 HBLens.setState({...})。
</script>
```

调试：`node lenses/_dev/serve.mjs` → 打开 `http://127.0.0.1:47900/lenses/_dev/host.html?lens=my-lens&url=/path/v2.foo&prev=/path/v1.foo`
（无参数时从 `samples/manifest.json` 选样本链；「下一版」在同一 iframe 上重发 `stage:load` 验证热刷新；右侧是批注篮与消息日志；
`window.HB` 可脚本化）。截图：`electron lenses/_dev/shot.js <lens> out.png <url1>,<url2> [--eval "<js>"] [--theme light] [--lens-only]`。

## 协议速查（§5，消息均为 `{hb:1,type,…}`，`lens.js` 已封装）

| 方向 | type | 要点 |
|---|---|---|
| 宿主→插件 | `stage:load` | `target{kind,path,name,ext,url,size,mtime}` `step{n,label,ts,live}` `prev{url,step}\|null` `annotations` `state` `mode{annotate}` `theme` `tokens` |
| | `stage:annotations` / `stage:mode` / `stage:focus` | 重画图钉 / 批注模式开关（SDK 同步 `<html data-annotate>`）/ 滚动并闪烁到 `{locator,anchor}` |
| 插件→宿主 | `stage:ready` `stage:rendered{ok,step,info?,error?}` | SDK 自动发；`onLoad` 返回值即 `info`，抛错即 `ok:false` |
| | `stage:select` / `stage:annotate` / `stage:state` | `HBLens.select / annotate / point / setState` |

外壳只用 `lens.css` 变量着色（`--hb-bg/surface/border/text/muted/accent`，变动色 `--hb-added* / --hb-changed* / --hb-removed*`，图钉 `--hb-pin`），
深浅主题都要看；作品本身保持真实颜色。解析不了的部分降级显示并说明，不要白屏；不要 `console.error` 正常情况（验收把它当失败）。
内置六个插件的顶栏共用同一段 `.lt-*` CSS（各自 `view.css` 开头），新插件照抄即可得到一致外观。

## 六个内置插件的锚点格式

| 插件 | 匹配 | `locator` | `anchor` |
|---|---|---|---|
| `desktop-web` 网页/应用模拟器 | `.html .htm`、`http(s)://*` | `css:#save-btn`（同源 + 取到元素）；`xy:0.42,0.18`（跨域/空白）；框选 `rect:x0,y0,x1,y1` | `{x,y,selector,device,shell,scrollX,scrollY,docX,docY,ox,oy}`；框选 `{rect,docRect,device,…}`。x/y 归一化到设备视口（1440×900 / 820×1180 / 390×844），`ox/oy` 为点在元素框内的比例 |
| `docx-page` Word | `.docx` | `p[14]`（正文第 14 段，1 起，含空段，文档顺序）；表格单元格 `tbl[2]/r[3]/c[2]`（第 2 张表第 3 行第 2 个单元格元素）；页面空白 `page[2]@xy:0.40,0.60` | `{block:'p'\|'cell'\|'page', index?, table?, row?, col?, page, ox, oy, quote?, diff?}`；拖选文字时 `quote` = 选中文本 |
| `xlsx-grid` Excel/CSV | `.xlsx .xlsm .csv .tsv` | `Sheet1!D12`；区域 `Sheet1!B2:D9`；整列 `Sheet1!C:C`；整行 `Sheet1!5:5`。表名含空格/标点才加引号 `'My Sheet'!A1`，中文名不加 | 单元格 `{sheet,cell,row,col}`；区域 `{sheet,range,r0,c0,r1,c1,kind}`（行列均 1 起；合并格报左上角） |
| `pptx-deck` PPT | `.pptx` | `slide[3]/shape[2]`（第 3 页 spTree 第 2 个顶层形状）；空白 `slide[3]@xy:0.40,0.60`；框选 `slide[3]@rect:x0,y0,x1,y1` | `{slide,shape,name,x,y}`（x/y 归一化到幻灯片）；框选 `{slide,rect,x,y}` |
| `three-stage` 3D | `.glb .gltf .obj .stl .scene.js .scene.json` | `obj:Room/Sofa/Cushion_1`（名字路径；无名 `Mesh[2]`，同名兄弟 `#2`）；未命中 `xy:0.42,0.18` | `{object, point:[x,y,z], normal:[x,y,z], camera:{position,target}, x, y}` |
| `media-diff` 图像/PDF/代码 | 图片 `.png .jpg .gif .webp .svg …`、`.pdf`、常见代码/文本（优先级最低） | 图像 `xy:0.42,0.18`，PDF `page[2]@xy:…`，框选 `rect:…` / `page[2]@rect:…`；文本 `L120`、区间 `L120-L134`、已删除行 `old:L45` | 图像 `{x,y,page?,px:[x,y]}`（归一化到图像/页面自身，`px` 为原图像素或 PDF pt）；文本 `{line,end,side:'new'\|'old'}` |

`.scene.js` 约定（three-stage）：ES module，`export default function build({THREE, scene, camera, renderer, controls, step}) { …; return {update?(dt), dispose?()} }`；
`three` 与 `three/addons/` 由插件页的 importmap 指到 `_vendor`。每步一个全新 scene，旧场景先 `dispose()` 再释放几何/材质/纹理；相机跨步保持。

## 验收

`C:\dev\electron33\electron.exe lenses/_dev/verify.js [lens…]`：对每个插件用 `samples/` 真文件跑 v1 → 同 iframe 热刷 v2（断言 `info.changes` 非零）→
批注模式真实鼠标点击（断言 `locator/anchor` 形状）→ 回传批注断言 `.hb-pin` → 截图非纯色（three-stage 单独截 WebGL 画布）→ 渲染进程零 console error。
截图在 `.tmp/C/shots/`，汇总 JSON 在 `.tmp/C/verify-summary*.json`，退出码 0 = 全过。样本由 `python samples/make_samples.py` 确定性生成。
