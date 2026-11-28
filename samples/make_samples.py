"""Generate the real sample artefacts used by the Stage Lenses (and their automated verification).

    python samples/make_samples.py            # rewrites everything under samples/

Deterministic: fixed seeds, fixed timestamps in document metadata, so re-running produces the same content.
Every family has 2-4 progressive versions, so a lens can be shown "being edited step by step":
  web/v1..v3     retro desktop "export wizard" page (index.html + style.css + app.js)
  docx/          statistical analysis manuscript, 3 versions
  xlsx/          subgroup workbook (raw data >= 240 rows + summary with real formulas), 3 versions + a CSV
  pptx/          6-7 slide project report, 3 versions
  three/         room_v1..v4.scene.js (the room grows), chair.glb (hand-written glTF binary), vase.obj
  media/         forest plot PNG x2, KM curve SVG, 2-page PDF x2, analysis script .py x2
A manifest.json lists the version chains per lens (used by lenses/_dev/host.html and verify.js).
"""
from __future__ import annotations

import io
import json
import math
import re
import struct
import zipfile
import datetime as dt
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent
FIXED_TIME = dt.datetime(2026, 11, 20, 9, 0, 0)

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False
plt.rcParams["svg.hashsalt"] = "harness-board"
plt.rcParams["svg.fonttype"] = "none"


def write(path: Path, data, mode="w"):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, (bytes, bytearray)):
        path.write_bytes(data)
    else:
        path.write_text(data, encoding="utf-8", newline="\n")


# ---------------------------------------------------------------------------------------------
# Shared study data (one fictional but plausible trial, reused across all artefacts)
# ---------------------------------------------------------------------------------------------
SUBGROUPS_V1 = [
    ("全部受试者 Overall", 0.78, 0.66, 0.92, 2400),
    ("年龄 < 65 岁", 0.74, 0.58, 0.95, 1130),
    ("年龄 ≥ 65 岁", 0.82, 0.66, 1.02, 1270),
    ("男性 Male", 0.76, 0.61, 0.94, 1390),
    ("女性 Female", 0.81, 0.62, 1.06, 1010),
    ("合并糖尿病", 0.71, 0.55, 0.91, 1050),
    ("无糖尿病", 0.84, 0.67, 1.05, 1350),
    ("eGFR < 60", 0.69, 0.52, 0.92, 820),
    ("eGFR ≥ 60", 0.83, 0.68, 1.01, 1580),
]
SUBGROUPS_V2 = [
    ("全部受试者 Overall", 0.76, 0.65, 0.89, 2400),
    ("年龄 < 65 岁", 0.72, 0.57, 0.91, 1130),
    ("年龄 ≥ 65 岁", 0.80, 0.65, 0.99, 1270),
    ("男性 Male", 0.75, 0.60, 0.93, 1390),
    ("女性 Female", 0.79, 0.61, 1.03, 1010),
    ("合并糖尿病", 0.68, 0.53, 0.87, 1050),
    ("无糖尿病", 0.83, 0.66, 1.04, 1350),
    ("eGFR < 60", 0.66, 0.50, 0.88, 820),
    ("eGFR ≥ 60", 0.84, 0.69, 1.02, 1580),
    ("NT-proBNP ≥ 1000", 0.70, 0.55, 0.89, 1210),
]


def forest_png(rows, palette, title, dpi=110) -> bytes:
    fig, ax = plt.subplots(figsize=(7.2, 0.42 * len(rows) + 1.3), dpi=dpi)
    y = np.arange(len(rows))[::-1]
    for yi, (name, hr, lo, hi, n) in zip(y, rows):
        overall = name.startswith("全部")
        ax.plot([lo, hi], [yi, yi], color=palette["ci"], lw=1.6)
        ax.plot(hr, yi, marker="D" if overall else "s", ms=9 if overall else 6.5,
                color=palette["overall" if overall else "pt"], zorder=3)
        ax.text(1.62, yi, f"{hr:.2f} ({lo:.2f}–{hi:.2f})", va="center", fontsize=8.5)
        ax.text(0.33, yi, f"n={n}", va="center", fontsize=8, color="#555")
    ax.axvline(1.0, color="#888", ls="--", lw=1)
    ax.set_yticks(y)
    ax.set_yticklabels([r[0] for r in rows], fontsize=9)
    ax.set_xscale("log")
    ax.set_xlim(0.3, 2.4)
    ax.set_xticks([0.4, 0.6, 0.8, 1.0, 1.25, 1.6])
    ax.set_xticklabels(["0.4", "0.6", "0.8", "1.0", "1.25", "1.6"])
    ax.minorticks_off()
    ax.set_xlabel("风险比 Hazard ratio (95% CI)   ← 利于 SGLT2i | 利于安慰剂 →", fontsize=9)
    ax.set_title(title, fontsize=11, loc="left")
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    ax.set_facecolor(palette.get("bg", "white"))
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", metadata={"Software": None})
    plt.close(fig)
    return buf.getvalue()


def km_svg() -> str:
    rng = np.random.default_rng(7)
    t = np.linspace(0, 24, 97)
    fig, ax = plt.subplots(figsize=(6.4, 4.0))
    for name, lam, col in (("SGLT2i", 0.0095, "#1f77b4"), ("安慰剂 Placebo", 0.0128, "#d62728")):
        s = np.exp(-lam * t) - np.cumsum(rng.normal(0, 0.0006, t.size)).clip(-0.01, 0.01)
        ax.step(t, np.clip(s, 0, 1), where="post", color=col, lw=1.8, label=name)
    ax.set_xlabel("随访时间（月）")
    ax.set_ylabel("无心衰住院生存率")
    ax.set_ylim(0.7, 1.0)
    ax.set_title("Kaplan–Meier：心衰住院或心血管死亡")
    ax.legend(frameon=False)
    ax.grid(alpha=0.3)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    fig.tight_layout()
    buf = io.StringIO()
    fig.savefig(buf, format="svg", metadata={"Date": None, "Creator": None})
    plt.close(fig)
    svg = buf.getvalue()
    return re.sub(r"<dc:date>.*?</dc:date>", "", svg)


def bar_png(values, labels, color, title) -> bytes:
    fig, ax = plt.subplots(figsize=(6, 3.2), dpi=110)
    ax.bar(labels, values, color=color)
    for i, v in enumerate(values):
        ax.text(i, v + 0.3, f"{v:.1f}%", ha="center", fontsize=9)
    ax.set_ylabel("事件率 (%)")
    ax.set_title(title, fontsize=11, loc="left")
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", metadata={"Software": None})
    plt.close(fig)
    return buf.getvalue()


# ---------------------------------------------------------------------------------------------
# web
# ---------------------------------------------------------------------------------------------
def make_web():
    base_css = """
:root { --face:#c0c0c0; --hi:#ffffff; --lo:#808080; --dark:#000; --title1:#000080; --title2:#1084d0; }
* { box-sizing: border-box; }
html, body { margin: 0; min-height: 100%; }
body { background: #008080; font: 13px/1.4 "Microsoft YaHei UI", "Segoe UI", Tahoma, sans-serif; color: #000; }
.desk { min-height: 100vh; padding: 48px 16px 40px; display: flex; flex-direction: column; align-items: center; gap: 28px; }
.icons { position: fixed; left: 14px; top: 14px; display: grid; gap: 18px; }
.icon { width: 72px; text-align: center; color: #fff; font-size: 12px; text-shadow: 1px 1px 0 #000; }
.icon i { display: block; width: 34px; height: 30px; margin: 0 auto 4px; background: #ffe58a; border: 1px solid #806000; border-radius: 2px 6px 2px 2px; }
.icon.pc i { background: linear-gradient(#d8e4f8, #8aa6d6); border-color: #22406e; border-radius: 2px; }
.win { width: min(520px, 100%); background: var(--face); border: 2px solid; border-color: var(--hi) var(--dark) var(--dark) var(--hi); box-shadow: inset -1px -1px 0 var(--lo), inset 1px 1px 0 #dfdfdf; padding: 3px; }
.title { display: flex; align-items: center; gap: 6px; height: 24px; padding: 0 3px 0 6px; color: #fff; font-weight: 700; background: linear-gradient(90deg, var(--title1), var(--title2)); }
.title span { flex: 1; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.title b { width: 18px; height: 16px; background: var(--face); color: #000; font: 700 11px/14px Tahoma, sans-serif; text-align: center; border: 1px solid; border-color: var(--hi) var(--dark) var(--dark) var(--hi); }
.body { display: flex; gap: 14px; padding: 16px 14px 10px; }
.body .glyph { width: 40px; height: 40px; flex: none; border-radius: 50%; background: radial-gradient(circle at 35% 35%, #fff 0 8%, #2f6fd8 9% 100%); color: #fff; font: 700 24px/40px Georgia, serif; text-align: center; }
.body > div:last-child { flex: 1; min-width: 0; }
.body h1 { font-size: 15px; margin: 0 0 6px; }
.body p { margin: 0 0 8px; }
.field { display: grid; grid-template-columns: 92px 1fr; gap: 6px 8px; align-items: center; margin: 8px 0; }
.field > * { min-width: 0; }
.field input, .field select { max-width: 100%; font: inherit; padding: 2px 4px; border: 2px solid; border-color: var(--lo) var(--hi) var(--hi) var(--lo); background: #fff; }
.buttons { display: flex; justify-content: flex-end; gap: 8px; padding: 8px 14px 12px; }
button { min-width: 84px; height: 26px; font: inherit; background: var(--face); border: 2px solid; border-color: var(--hi) var(--dark) var(--dark) var(--hi); box-shadow: inset -1px -1px 0 var(--lo); }
button:active { border-color: var(--dark) var(--hi) var(--hi) var(--dark); }
button:disabled { color: var(--lo); text-shadow: 1px 1px 0 var(--hi); }
.panel { width: min(520px, 100%); background: #fff; border: 2px solid; border-color: var(--lo) var(--hi) var(--hi) var(--lo); padding: 10px 12px; }
.panel h2 { font-size: 13px; margin: 0 0 6px; }
.panel table { width: 100%; border-collapse: collapse; font-size: 12px; }
.panel td, .panel th { padding: 3px 6px; border-bottom: 1px solid #ddd; text-align: left; }
@media (max-width: 600px) { .icons { display: none; } .desk { padding-top: 20px; } .field { grid-template-columns: 1fr; } }
"""
    v2_css = """
.progress { height: 22px; margin: 10px 0 4px; border: 2px solid; border-color: var(--lo) var(--hi) var(--hi) var(--lo); background: #fff; padding: 2px; display: flex; gap: 2px; }
.progress i { width: 12px; background: #000080; }
.status { font-size: 12px; color: #333; min-height: 18px; }
"""
    v3_css = """
.progress i { background: linear-gradient(#2a62d8, #0b2f8a); }
.check { display: flex; align-items: center; gap: 6px; margin-top: 6px; }
.log { height: 86px; overflow: auto; margin-top: 6px; padding: 4px 6px; font: 12px/1.45 Consolas, "Microsoft YaHei UI", monospace; background: #fff; border: 2px solid; border-color: var(--lo) var(--hi) var(--hi) var(--lo); }
.log div::before { content: "› "; color: #008000; }
button.primary { font-weight: 700; outline: 1px dotted #000; outline-offset: -5px; }
"""
    fields = """
        <div class="field"><label for="src">数据来源</label><select id="src"><option>原始数据.xlsx · Sheet「原始数据」</option></select>
        <label for="fmt">导出格式</label><select id="fmt"><option>SAS Transport (.xpt)</option><option>CSV UTF-8</option></select>
        <label for="dest">目标文件夹</label><input id="dest" value="E:\\\\study\\\\export\\\\2026-11"></div>"""
    pages = {}
    # v1: a plain dialog, finish disabled, no progress
    pages["v1"] = dict(
        css=base_css,
        body=f"""
      <div class="win" id="wizard" role="dialog" aria-labelledby="wiz-title">
        <div class="title"><span id="wiz-title">数据导出向导 — 第 2 步，共 3 步</span><b>_</b><b>□</b><b>×</b></div>
        <div class="body"><div class="glyph">i</div><div>
          <h1>准备导出分析数据集</h1>
          <p>向导将把 240 名受试者的基线与随访数据导出为提交用的数据集，并附上变量说明（define.xml）。</p>{fields}
        </div></div>
        <div class="buttons"><button id="back-btn">&lt; 上一步</button><button id="next-btn">下一步 &gt;</button><button id="cancel-btn">取消</button></div>
      </div>""",
        js="""// v1: wire the buttons only
document.getElementById('cancel-btn').addEventListener('click', () => alert('已取消导出'));
""",
    )
    # v2: progress bar + status line, next turns into "export"
    pages["v2"] = dict(
        css=base_css + v2_css,
        body=f"""
      <div class="win" id="wizard" role="dialog" aria-labelledby="wiz-title">
        <div class="title"><span id="wiz-title">数据导出向导 — 第 3 步，共 3 步</span><b>_</b><b>□</b><b>×</b></div>
        <div class="body"><div class="glyph">i</div><div>
          <h1>正在导出分析数据集</h1>
          <p>向导正在把 240 名受试者的基线与随访数据导出为提交用的数据集，并生成变量说明（define.xml）。</p>{fields}
          <div class="progress" id="progress" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0"></div>
          <div class="status" id="status">等待开始…</div>
        </div></div>
        <div class="buttons"><button id="back-btn">&lt; 上一步</button><button id="export-btn">开始导出</button><button id="cancel-btn">取消</button></div>
      </div>""",
        js="""// v2: fake but deterministic progress (12 blocks)
const bar = document.getElementById('progress');
const status = document.getElementById('status');
const STAGES = ['读取 原始数据.xlsx', '校验变量标签', '写出 ADSL.xpt', '写出 ADTTE.xpt', '生成 define.xml'];
function render(pct) {
  bar.innerHTML = '<i></i>'.repeat(Math.round(pct / 100 * 26));
  bar.setAttribute('aria-valuenow', pct);
  status.textContent = pct >= 100 ? '完成。' : STAGES[Math.min(STAGES.length - 1, Math.floor(pct / 20))] + ` … ${pct}%`;
}
render(45);
document.getElementById('export-btn').addEventListener('click', () => render(100));
document.getElementById('cancel-btn').addEventListener('click', () => alert('已取消导出'));
""",
    )
    # v3: finished state, finish button enabled, checkbox, log, summary table
    pages["v3"] = dict(
        css=base_css + v2_css + v3_css,
        body=f"""
      <div class="win" id="wizard" role="dialog" aria-labelledby="wiz-title">
        <div class="title"><span id="wiz-title">数据导出向导 — 完成</span><b>_</b><b>□</b><b>×</b></div>
        <div class="body"><div class="glyph">i</div><div>
          <h1>分析数据集已导出</h1>
          <p>已把 241 名受试者的基线与随访数据导出为提交用的数据集，并生成变量说明（define.xml）。</p>{fields}
          <div class="progress" id="progress" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="100"></div>
          <div class="status" id="status">完成：4 个文件，共 1.8 MB。</div>
          <label class="check"><input type="checkbox" id="open-folder" checked> 完成后打开目标文件夹</label>
          <div class="log" id="log"></div>
        </div></div>
        <div class="buttons"><button id="back-btn" disabled>&lt; 上一步</button><button id="finish-btn" class="primary">完成</button><button id="cancel-btn" disabled>取消</button></div>
      </div>
      <div class="panel" id="summary">
        <h2>导出清单</h2>
        <table><tr><th>文件</th><th>记录数</th><th>大小</th></tr>
        <tr><td>ADSL.xpt</td><td>241</td><td>212 KB</td></tr>
        <tr><td>ADTTE.xpt</td><td>964</td><td>1.3 MB</td></tr>
        <tr><td>define.xml</td><td>—</td><td>188 KB</td></tr>
        <tr><td>export.log</td><td>—</td><td>9 KB</td></tr></table>
      </div>""",
        js="""// v3: finished state with log
const bar = document.getElementById('progress');
bar.innerHTML = '<i></i>'.repeat(26);
const LOG = ['读取 原始数据.xlsx（241 行）', '校验变量标签：0 个警告', '写出 ADSL.xpt', '写出 ADTTE.xpt', '生成 define.xml', '完成，用时 6.2 秒'];
document.getElementById('log').innerHTML = LOG.map((s) => `<div>${s}</div>`).join('');
document.getElementById('finish-btn').addEventListener('click', () => {
  document.getElementById('status').textContent = document.getElementById('open-folder').checked ? '正在打开目标文件夹…' : '已关闭向导。';
});
""",
    )
    for v, p in pages.items():
        html = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>数据导出向导</title>
  <link rel="icon" href="data:,">
  <link rel="stylesheet" href="style.css">
</head>
<body>
  <div class="desk">
    <div class="icons"><div class="icon pc"><i></i>我的电脑</div><div class="icon"><i></i>study</div><div class="icon"><i></i>export</div></div>
{p['body']}
  </div>
  <script src="app.js"></script>
</body>
</html>
"""
        write(ROOT / "web" / v / "index.html", html)
        write(ROOT / "web" / v / "style.css", p["css"].lstrip())
        write(ROOT / "web" / v / "app.js", p["js"])


# ---------------------------------------------------------------------------------------------
# docx
# ---------------------------------------------------------------------------------------------
def make_docx():
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt, RGBColor

    def set_cell_border(cell, **kw):
        tcPr = cell._tc.get_or_add_tcPr()
        borders = tcPr.find(qn("w:tcBorders"))
        if borders is None:
            borders = OxmlElement("w:tcBorders")
            tcPr.append(borders)
        for edge in ("top", "left", "bottom", "right"):
            spec = kw.get(edge)
            el = OxmlElement(f"w:{edge}")
            if spec:
                el.set(qn("w:val"), "single")
                el.set(qn("w:sz"), str(spec))
                el.set(qn("w:color"), "000000")
            else:
                el.set(qn("w:val"), "nil")
            borders.append(el)

    def add_field(par, instr):
        fld = OxmlElement("w:fldSimple")
        fld.set(qn("w:instr"), instr)
        r = OxmlElement("w:r")
        t = OxmlElement("w:t")
        t.text = "1"
        r.append(t)
        fld.append(r)
        par._p.append(fld)

    fig_v1 = forest_png(SUBGROUPS_V1, {"ci": "#1f3b73", "pt": "#1f3b73", "overall": "#c0392b"}, "图1  主要终点的亚组分析", dpi=120)

    for ver in (1, 2, 3):
        doc = Document()
        doc.core_properties.author = "统计组"
        doc.core_properties.title = "SGLT2 抑制剂心衰亚组分析"
        doc.core_properties.created = FIXED_TIME
        doc.core_properties.modified = FIXED_TIME
        doc.core_properties.revision = ver
        st = doc.styles["Normal"]
        st.font.name = "Calibri"
        st.font.size = Pt(10.5)
        st.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")
        st.paragraph_format.space_after = Pt(6)
        st.paragraph_format.line_spacing = 1.25
        for hn, size in (("Heading 1", 15), ("Heading 2", 12.5)):
            hs = doc.styles[hn]
            hs.font.size = Pt(size)
            hs.font.color.rgb = RGBColor(0x1F, 0x3B, 0x73)
            hs.element.rPr.rFonts.set(qn("w:eastAsia"), "黑体")
        sec = doc.sections[0]
        sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
        sec.left_margin = sec.right_margin = Cm(2.5)
        sec.top_margin = sec.bottom_margin = Cm(2.4)
        hp = sec.header.paragraphs[0]
        hp.text = "SGLT2i-HF 研究 · 统计分析报告（内部稿）"
        hp.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        hp.runs[0].font.size = Pt(8.5)
        hp.runs[0].font.color.rgb = RGBColor(0x66, 0x66, 0x66)
        fp = sec.footer.paragraphs[0]
        fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
        fp.add_run("第 ").font.size = Pt(9)
        add_field(fp, "PAGE")
        fp.add_run(" 页").font.size = Pt(9)

        doc.add_heading("SGLT2 抑制剂降低射血分数保留心衰患者住院风险：预设亚组分析", level=0)
        p = doc.add_paragraph()
        r = p.add_run("统计分析组  ·  数据截止 2026-10-31  ·  版本 " + {1: "0.1", 2: "0.2", 3: "0.3"}[ver])
        r.italic = True
        r.font.color.rgb = RGBColor(0x55, 0x55, 0x55)

        doc.add_heading("摘要 Abstract", level=1)
        hr_overall = "0.78（95% CI 0.66–0.92，P = 0.003）" if ver == 1 else "0.76（95% CI 0.65–0.89，P < 0.001）"
        doc.add_paragraph(
            "背景：射血分数保留的心力衰竭（HFpEF）缺乏能够改善硬终点的治疗。本研究在一项多中心随机对照试验中，"
            "评估 SGLT2 抑制剂（SGLT2i）对心衰住院或心血管死亡复合终点的影响，并检验疗效在预设亚组间是否一致。")
        doc.add_paragraph(
            f"结果：共纳入 2,400 例患者，中位随访 {'18.4' if ver == 1 else '19.1'} 个月。与安慰剂相比，SGLT2i 使主要终点风险降低，"
            f"HR = {hr_overall}。在糖尿病与 eGFR < 60 mL/min/1.73m² 的患者中获益更为明显，交互作用检验均未达显著。")
        if ver >= 2:
            doc.add_paragraph(
                "敏感性分析：剔除随访不足 30 天的 37 例患者、或将非心血管死亡作为竞争风险（Fine–Gray 模型）后，"
                "结论保持不变（HR 0.77 与 0.78）。")

        doc.add_heading("1  方法 Methods", level=1)
        doc.add_heading("1.1  研究人群", level=2)
        doc.add_paragraph("纳入标准如下，所有条件须同时满足：")
        crit = ["年龄 ≥ 40 岁，NYHA 心功能 II–IV 级；", "左室射血分数（LVEF）≥ 50%；",
                "NT-proBNP ≥ 300 pg/mL（房颤患者 ≥ 600 pg/mL）；", "签署书面知情同意书。"]
        for c in crit:
            doc.add_paragraph(c, style="List Bullet")
        doc.add_heading("1.2  统计方法", level=2)
        doc.add_paragraph(
            "主要分析采用按中心分层的 Cox 比例风险模型，以随机分组为唯一协变量；比例风险假设通过 Schoenfeld 残差检验。"
            "亚组分析在模型中加入分组 × 亚组交互项，报告各亚组 HR 及其 95% 置信区间。")
        steps = ["对缺失的基线 eGFR（2.1%）采用多重插补（m = 20）；", "所有检验为双侧，α = 0.05，未对亚组检验做多重性校正；",
                 "分析使用 R 4.4（survival 3.7）与 Python 3.12（lifelines 0.29）交叉核对。"]
        for s in steps:
            doc.add_paragraph(s, style="List Number")
        if ver != 3:
            doc.add_paragraph(
                "期中分析由独立数据监查委员会（IDMC）在 50% 信息量时进行，采用 O'Brien–Fleming 型 α 消耗函数，"
                "期中分析未达到提前终止的界值。")

        doc.add_heading("2  结果 Results", level=1)
        doc.add_paragraph(
            f"两组基线特征均衡（表 1）。随访期间治疗组发生主要终点事件 {'214' if ver == 1 else '209'} 例（17.8%），"
            f"对照组 {'268' if ver == 1 else '271'} 例（22.4%）。Kaplan–Meier 曲线在随机化后约 3 个月开始分离。")

        cap = doc.add_paragraph()
        cr = cap.add_run("表 1  两组患者的基线特征")
        cr.bold = True
        rows = [
            ("年龄，岁，均值 ± SD", "71.8 ± 9.2", "72.1 ± 9.0", "0.48"),
            ("女性，n (%)", "498 (41.5)", "512 (42.7)", "0.56"),
            ("BMI，kg/m²", "28.9 ± 5.1", "29.2 ± 5.3", "0.21"),
            ("eGFR，mL/min/1.73m²", "62.4 ± 18.7", "61.9 ± 19.1", "0.52"),
            ("合并症", None, None, None),
            ("  2 型糖尿病，n (%)", "528 (44.0)", "522 (43.5)", "0.80"),
            ("  房颤，n (%)", "640 (53.3)", "655 (54.6)", "0.53"),
            ("  高血压，n (%)", "1,054 (87.8)", "1,061 (88.4)", "0.65"),
        ]
        if ver == 3:  # reorder: comorbidities first, then demographics; lab values last
            rows = [rows[4], rows[5], rows[6], rows[7], rows[0], rows[1], rows[2], rows[3]]
        table = doc.add_table(rows=1, cols=4)
        table.alignment = WD_TABLE_ALIGNMENT.CENTER
        hdr = ["特征", "SGLT2i（n = 1,200）", "安慰剂（n = 1,200）", "P 值"]
        for i, h in enumerate(hdr):
            c = table.rows[0].cells[i]
            c.text = h
            c.paragraphs[0].runs[0].bold = True
            set_cell_border(c, top=12, bottom=6)
        for ri, row in enumerate(rows):
            cells = table.add_row().cells
            last = ri == len(rows) - 1
            if row[1] is None:
                m = cells[0].merge(cells[3])
                m.text = row[0]
                m.paragraphs[0].runs[0].italic = True
                set_cell_border(m, bottom=12 if last else None)
                continue
            for i, v in enumerate(row):
                cells[i].text = v
                if i:
                    cells[i].paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
                set_cell_border(cells[i], bottom=12 if last else None)
        for row in table.rows:
            for i, w in enumerate((Cm(6.2), Cm(3.4), Cm(3.4), Cm(1.8))):
                row.cells[i].width = w
        note = doc.add_paragraph()
        nr = note.add_run("注：连续变量以均值 ± 标准差表示，组间比较用 t 检验；分类变量用 χ² 检验。")
        nr.font.size = Pt(8.5)

        doc.add_paragraph(
            "亚组分析结果见图 1。各预设亚组的点估计方向一致，均位于 1 的左侧；年龄、性别、糖尿病状态与基线 eGFR "
            f"的交互作用 P 值分别为 {'0.41、0.66、0.18 与 0.27' if ver == 1 else '0.44、0.71、0.15 与 0.22'}。")
        doc.add_picture(io.BytesIO(fig_v1), width=Cm(14.5))
        doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
        fc = doc.add_paragraph("图 1  主要终点的亚组森林图（方块大小与样本量无关；虚线为 HR = 1）")
        fc.alignment = WD_ALIGN_PARAGRAPH.CENTER
        fc.runs[0].font.size = Pt(9)

        doc.add_heading("3  讨论 Discussion", level=1)
        doc.add_paragraph(
            "本研究提示 SGLT2i 在 HFpEF 患者中的获益在主要临床亚组间基本一致。糖尿病与肾功能受损患者的点估计更低，"
            "与既往 EMPEROR-Preserved、DELIVER 研究的趋势相符，但交互检验的统计效能有限，应谨慎解读。")
        doc.add_paragraph(
            "局限性：第一，亚组分析未做多重性校正；第二，NT-proBNP 的测定在各中心间未完全标准化；"
            "第三，随访时间相对较短，长期安全性仍需真实世界数据补充。")
        if ver >= 2:
            doc.add_paragraph(
                "下一步：统计组将在数据库锁定后补充按 NT-proBNP 四分位的剂量-反应分析，并提交给指导委员会审阅。")
        (ROOT / "docx").mkdir(parents=True, exist_ok=True)
        doc.save(ROOT / "docx" / f"manuscript_v{ver}.docx")
    # python-docx stamps no volatile times beyond core props, but zip entries carry the current time:
    for ver in (1, 2, 3):
        _normalise_zip(ROOT / "docx" / f"manuscript_v{ver}.docx")


def _normalise_zip(path: Path, patch=None):
    """Rewrite an OOXML zip with fixed timestamps (deterministic bytes). `patch(name, data)->data` optional."""
    src = zipfile.ZipFile(path)
    items = [(i.filename, src.read(i.filename)) for i in src.infolist()]
    src.close()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in items:
            if patch:
                data = patch(name, data)
            if name == "docProps/core.xml":  # some writers stamp "now" on save
                data = re.sub(rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*", rb"\g<1>2026-11-20T09:00:00Z", data)
            zi = zipfile.ZipInfo(name, date_time=(2026, 11, 20, 9, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(zi, data)


# ---------------------------------------------------------------------------------------------
# xlsx
# ---------------------------------------------------------------------------------------------
def make_xlsx():
    import pandas as pd
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    rng = np.random.default_rng(2026)
    n = 240
    centers = ["北京协和", "上海瑞金", "广州中山", "成都华西", "武汉同济", "Seoul NUH"]
    base = pd.DataFrame({
        "受试者ID": [f"HF-{1000 + i}" for i in range(n)],
        "中心": rng.choice(centers, n),
        "组别": np.where(np.arange(n) % 2 == 0, "SGLT2i", "安慰剂"),
        "年龄": rng.normal(71.5, 9, n).round().clip(42, 93).astype(int),
        "性别": rng.choice(["男", "女"], n, p=[0.58, 0.42]),
        "BMI": rng.normal(29, 5, n).round(1).clip(17, 45),
        "eGFR": rng.normal(62, 18, n).round().clip(18, 120).astype(int),
        "糖尿病": rng.choice(["是", "否"], n, p=[0.44, 0.56]),
        "随访天数": rng.integers(60, 820, n),
        "NT-proBNP": (np.exp(rng.normal(6.9, 0.7, n))).round().astype(int),
    })
    p_evt = np.where(base["组别"] == "SGLT2i", 0.18, 0.23) + np.where(base["eGFR"] < 60, 0.05, 0)
    base["事件"] = (rng.random(n) < p_evt).astype(int)

    thin = Side(style="thin", color="B7C0CF")
    head_fill = PatternFill("solid", fgColor="1F3B73")
    sub_fill = PatternFill("solid", fgColor="DCE6F4")
    cols = list(base.columns)

    def versions():
        v1 = base.copy()
        v2 = base.copy()
        # data cleaning between v1 and v2: 4 corrected cells + one late-enrolled subject
        v2.loc[17, "年龄"] = 68
        v2.loc[52, "eGFR"] = 44
        v2.loc[103, "事件"] = 1 - v2.loc[103, "事件"]
        v2.loc[188, "BMI"] = 31.4
        v2.loc[60, "NT-proBNP"] = None  # value withdrawn (lab error) -> cleared cell
        extra = pd.DataFrame([{"受试者ID": "HF-1240", "中心": "成都华西", "组别": "安慰剂", "年龄": 77, "性别": "女", "BMI": 26.8,
                               "eGFR": 51, "糖尿病": "是", "随访天数": 412, "NT-proBNP": 1840, "事件": 1}])
        v2 = pd.concat([v2, extra], ignore_index=True)
        v3 = v2.copy()
        v3.loc[230, "随访天数"] = 455
        return {1: v1, 2: v2, 3: v3}

    for ver, df in versions().items():
        wb = Workbook()
        ws = wb.active
        ws.title = "原始数据"
        ws.append(cols)
        for row in df.itertuples(index=False):
            ws.append([None if (isinstance(v, float) and math.isnan(v)) else (v.item() if hasattr(v, "item") else v) for v in row])
        last = len(df) + 1
        for c in ws[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = head_fill
            c.alignment = Alignment(horizontal="center", vertical="center")
        widths = [11, 10, 9, 7, 6, 7, 7, 8, 10, 11, 6]
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        for r in range(2, last + 1):
            ws.cell(r, 6).number_format = "0.0"
            ws.cell(r, 10).number_format = "#,##0"
            ws.cell(r, 9).number_format = "0"
        ws.freeze_panes = "B2"
        ws.auto_filter.ref = f"A1:K{last}"

        S = "'原始数据'!"
        rng_ = lambda col: f"{S}${col}$2:${col}${last}"  # noqa: E731
        sm = wb.create_sheet("亚组汇总")
        sm.merge_cells("A1:H1")
        sm["A1"] = f"SGLT2i-HF 亚组汇总（截至 2026-10-31，n = {len(df)}）"
        sm["A1"].font = Font(bold=True, size=13, color="1F3B73")
        sm["A1"].alignment = Alignment(horizontal="center")
        sm.merge_cells("A2:B2")
        sm["A2"] = "亚组"
        sm.merge_cells("C2:E2")
        sm["C2"] = "SGLT2i 组"
        sm.merge_cells("F2:H2")
        sm["F2"] = "安慰剂组"
        heads = ["维度", "分层", "n", "平均年龄", "事件率", "n", "平均年龄", "事件率"]
        for i, h in enumerate(heads, 1):
            sm.cell(3, i, h)
        for r in (2, 3):
            for c in range(1, 9):
                cell = sm.cell(r, c)
                cell.font = Font(bold=True)
                cell.fill = sub_fill
                cell.alignment = Alignment(horizontal="center")
                cell.border = Border(bottom=thin, top=thin)
        strata = [("性别", "男", "E", '"男"'), ("性别", "女", "E", '"女"'), ("糖尿病", "是", "H", '"是"'), ("糖尿病", "否", "H", '"否"'),
                  ("eGFR", "< 60", "G", '"<60"'), ("eGFR", "≥ 60", "G", '">=60"')]
        values = {}
        row = 4
        for dim, label, col, crit in strata:
            sm.cell(row, 1, dim)
            sm.cell(row, 2, label)
            for gi, (grp, c0) in enumerate((("SGLT2i", 3), ("安慰剂", 6))):
                g = f'"{grp}"'
                f_n = f"=COUNTIFS({rng_('C')},{g},{rng_(col)},{crit})"
                f_age = f"=AVERAGEIFS({rng_('D')},{rng_('C')},{g},{rng_(col)},{crit})"
                f_rate = f"=SUMIFS({rng_('K')},{rng_('C')},{g},{rng_(col)},{crit})/{get_column_letter(c0)}{row}"
                sm.cell(row, c0, f_n)
                sm.cell(row, c0 + 1, f_age).number_format = "0.0"
                sm.cell(row, c0 + 2, f_rate).number_format = "0.0%"
                sel = df["组别"] == grp
                colname = cols[ord(col) - 65]
                if crit == '"<60"':
                    sel &= df[colname] < 60
                elif crit == '">=60"':
                    sel &= df[colname] >= 60
                else:
                    sel &= df[colname] == crit.strip('"')
                cnt = int(sel.sum())
                values[f"{get_column_letter(c0)}{row}"] = cnt
                values[f"{get_column_letter(c0 + 1)}{row}"] = float(df.loc[sel, "年龄"].mean())
                values[f"{get_column_letter(c0 + 2)}{row}"] = float(df.loc[sel, "事件"].sum() / cnt)
            row += 1
        sm.cell(row, 1, "合计")
        sm.cell(row, 1).font = Font(bold=True)
        for gi, (grp, c0) in enumerate((("SGLT2i", 3), ("安慰剂", 6))):
            L = get_column_letter(c0)
            sm.cell(row, c0, f"=COUNTIF({rng_('C')},\"{grp}\")")
            sm.cell(row, c0 + 1, f"=AVERAGEIF({rng_('C')},\"{grp}\",{rng_('D')})").number_format = "0.0"
            sm.cell(row, c0 + 2, f"=SUMIF({rng_('C')},\"{grp}\",{rng_('K')})/{L}{row}").number_format = "0.0%"
            sel = df["组别"] == grp
            values[f"{L}{row}"] = int(sel.sum())
            values[f"{get_column_letter(c0 + 1)}{row}"] = float(df.loc[sel, "年龄"].mean())
            values[f"{get_column_letter(c0 + 2)}{row}"] = float(df.loc[sel, "事件"].sum() / sel.sum())
            for c in range(1, 9):
                sm.cell(row, c).border = Border(top=thin, bottom=Side(style="medium", color="1F3B73"))
        row += 2
        sm.cell(row, 1, "总体事件率差（安慰剂 − SGLT2i）")
        sm.cell(row, 5, f"=H{row - 2}-E{row - 2}").number_format = "0.0%"
        values[f"E{row}"] = values[f"H{row - 2}"] - values[f"E{row - 2}"]
        row += 1
        sm.cell(row, 1, "平均随访天数")
        sm.cell(row, 5, f"=AVERAGE({rng_('I')})").number_format = "0"
        values[f"E{row}"] = float(df["随访天数"].mean())
        row += 1
        sm.cell(row, 1, "NT-proBNP 中位数")
        sm.cell(row, 5, f"=MEDIAN({rng_('J')})").number_format = "#,##0"
        values[f"E{row}"] = float(df["NT-proBNP"].median())
        for c, w in zip("ABCDEFGH", (12, 8, 8, 10, 10, 8, 10, 10)):
            sm.column_dimensions[c].width = w
        sm.freeze_panes = "A4"

        if ver >= 3:
            sa = wb.create_sheet("敏感性分析")
            sa.append(["分析", "HR", "95% CI 下限", "95% CI 上限", "P 值", "说明"])
            for c in sa[1]:
                c.font = Font(bold=True, color="FFFFFF")
                c.fill = head_fill
            data = [("主要分析（Cox，按中心分层）", 0.76, 0.65, 0.89, 0.0007, "ITT"),
                    ("剔除随访 < 30 天", 0.77, 0.66, 0.91, 0.0019, "n = 2,363"),
                    ("Fine–Gray 竞争风险", 0.78, 0.66, 0.92, 0.0031, "非心血管死亡为竞争事件"),
                    ("Per-protocol", 0.74, 0.62, 0.88, 0.0006, "依从性 ≥ 80%")]
            for i, d in enumerate(data, 2):
                sa.append(list(d))
                sa.cell(i, 2).number_format = "0.00"
                sa.cell(i, 3).number_format = "0.00"
                sa.cell(i, 4).number_format = "0.00"
                sa.cell(i, 5).number_format = "0.0000"
            sa.cell(7, 1, "HR 范围（最大 − 最小）")
            sa.cell(7, 2, "=MAX(B2:B5)-MIN(B2:B5)").number_format = "0.00"
            values_sa = {"B7": 0.78 - 0.74}
            for c, w in zip("ABCDEF", (26, 8, 11, 11, 9, 24)):
                sa.column_dimensions[c].width = w
        else:
            values_sa = {}

        out = ROOT / "xlsx" / f"subgroup_v{ver}.xlsx"
        out.parent.mkdir(parents=True, exist_ok=True)
        wb.properties.created = FIXED_TIME
        wb.properties.modified = FIXED_TIME
        wb.save(out)
        sheet_files = {"xl/worksheets/sheet2.xml": values, "xl/worksheets/sheet3.xml": values_sa}
        _normalise_zip(out, lambda name, data: _cache_formula_values(data, sheet_files[name]) if name in sheet_files else data)

    # A CSV export of the follow-up visits (UTF-8 with BOM, as Excel writes it)
    vis = []
    vr = np.random.default_rng(11)
    for i in range(60):
        sid = f"HF-{1000 + i}"
        for v in range(1, 4):
            vis.append([sid, f"V{v}", (dt.date(2025, 3, 1) + dt.timedelta(days=int(30 * v + vr.integers(-4, 5)))).isoformat(),
                        int(vr.normal(128, 14)), int(vr.normal(76, 9)), round(float(vr.normal(1.6, 0.4)), 2), vr.choice(["已完成", "已完成", "延期"])])
    csv = "受试者ID,访视,日期,收缩压,舒张压,KCCQ变化,状态\n" + "\n".join(",".join(str(x) for x in r) for r in vis) + "\n"
    (ROOT / "xlsx" / "visits.csv").write_bytes(b"\xef\xbb\xbf" + csv.encode("utf-8"))


def _cache_formula_values(xml: bytes, values: dict) -> bytes:
    """openpyxl writes formulas without cached results; put the values we computed with pandas into <v>."""
    s = xml.decode("utf-8")

    def rep(m):
        ref = m.group(1)
        if ref not in values:
            return m.group(0)
        v = values[ref]
        return f'{m.group(0)[:m.start(3) - m.start(0)]}<v>{repr(float(v)) if isinstance(v, float) else v}</v>{m.group(0)[m.end(3) - m.start(0):]}'

    s = re.sub(r'<c r="([A-Z]+\d+)"[^>]*>(<f>.*?</f>)(<v\s*/>|<v></v>|)', rep, s)
    return s.encode("utf-8")


# ---------------------------------------------------------------------------------------------
# pptx
# ---------------------------------------------------------------------------------------------
def make_pptx():
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Emu, Inches, Pt

    forest = {1: forest_png(SUBGROUPS_V1, {"ci": "#1f3b73", "pt": "#1f3b73", "overall": "#c0392b"}, "主要终点亚组分析"),
              2: forest_png(SUBGROUPS_V2, {"ci": "#0f766e", "pt": "#0f766e", "overall": "#b45309"}, "主要终点亚组分析（更新）")}
    bars = bar_png([17.8, 22.4, 12.1, 15.9], ["SGLT2i\n主要终点", "安慰剂\n主要终点", "SGLT2i\n心衰住院", "安慰剂\n心衰住院"],
                   ["#1f3b73", "#9aa7bd", "#1f3b73", "#9aa7bd"], "事件率")

    for ver in (1, 2, 3):
        prs = Presentation()
        prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
        prs.core_properties.created = FIXED_TIME
        prs.core_properties.modified = FIXED_TIME
        prs.core_properties.revision = ver
        title_color = RGBColor(0x1F, 0x3B, 0x73) if ver < 3 else RGBColor(0x0F, 0x76, 0x6E)

        # python-pptx's default template is 4:3; stretch placeholder geometry onto the 16:9 slide
        _sx = prs.slide_width / Inches(10)
        _add_slide = prs.slides.add_slide

        def add_slide(layout):
            sl = _add_slide(layout)
            for ph in sl.placeholders:
                ph.left, ph.top, ph.width, ph.height = int(ph.left * _sx), ph.top, int(ph.width * _sx), ph.height
            return sl

        def notes(slide, text):
            slide.notes_slide.notes_text_frame.text = text

        def style_title(shape):
            for p in shape.text_frame.paragraphs:
                for r in p.runs:
                    r.font.color.rgb = title_color
                    r.font.bold = True

        # 1 title
        s = add_slide(prs.slide_layouts[0])
        s.shapes.title.text = "SGLT2i 心衰亚组分析 · 中期汇报"
        s.placeholders[1].text = "统计分析组  |  指导委员会会议  2026-11-28"
        style_title(s.shapes.title)
        band = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, prs.slide_height - Inches(0.35), prs.slide_width, Inches(0.35))
        band.fill.solid()
        band.fill.fore_color.rgb = title_color
        band.line.fill.background()
        band.name = "Footer band"
        notes(s, "开场 30 秒：说明这是数据库锁定前的中期结果，数字仍可能变动。")

        # 2 bullets
        s = add_slide(prs.slide_layouts[1])
        s.shapes.title.text = "要点 Key findings"
        style_title(s.shapes.title)
        tf = s.placeholders[1].text_frame
        pts = [("主要终点 HR " + ("0.78（0.66–0.92）" if ver == 1 else "0.76（0.65–0.89）"), 0),
               ("相当于每治疗 22 名患者 2 年可避免 1 次事件", 1),
               ("亚组间疗效方向一致，未见显著交互作用", 0),
               ("糖尿病、eGFR < 60 亚组点估计更低", 1),
               ("安全性：生殖道感染 4.1% vs 1.3%，酮症酸中毒 2 例", 0)]
        if ver >= 2:
            pts.append(("敏感性分析（竞争风险 / per-protocol）结论稳健", 0))
        for i, (t, lvl) in enumerate(pts):
            p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            p.text = t
            p.level = lvl
        notes(s, "强调 NNT 的计算口径：2 年绝对风险差 4.6%。")

        # 3 table
        s = add_slide(prs.slide_layouts[5])
        s.shapes.title.text = "亚组结果 Subgroup HRs"
        style_title(s.shapes.title)
        rows = SUBGROUPS_V1 if ver == 1 else SUBGROUPS_V2
        rows = rows[:8]
        gt = s.shapes.add_table(len(rows) + 1, 4, Inches(0.8), Inches(1.6), Inches(11.7), Inches(0.42) * (len(rows) + 1))
        gt.name = "Subgroup table"
        tbl = gt.table
        for i, h in enumerate(["亚组", "n", "HR", "95% CI"]):
            tbl.cell(0, i).text = h
        for r, (name, hr, lo, hi, n) in enumerate(rows, 1):
            for c, v in enumerate([name, f"{n:,}", f"{hr:.2f}", f"{lo:.2f}–{hi:.2f}"]):
                tbl.cell(r, c).text = v
                para = tbl.cell(r, c).text_frame.paragraphs[0]
                para.font.size = Pt(14)
                if c:
                    para.alignment = PP_ALIGN.CENTER
        tbl.columns[0].width = Inches(5.1)
        for c in (1, 2, 3):
            tbl.columns[c].width = Inches(2.2)
        notes(s, "只读前三行；其余留给提问。")

        # 4 figure
        s = add_slide(prs.slide_layouts[5])
        s.shapes.title.text = "森林图 Forest plot"
        style_title(s.shapes.title)
        pic = s.shapes.add_picture(io.BytesIO(forest[1 if ver == 1 else 2]), Inches(0.9), Inches(1.45), height=Inches(5.2))
        pic.name = "Forest plot"
        tb = s.shapes.add_textbox(Inches(9.6), Inches(2.2), Inches(3.2), Inches(2.5))
        tb.name = "Callout"
        tf = tb.text_frame
        tf.word_wrap = True
        tf.text = "读图提示"
        tf.paragraphs[0].runs[0].font.bold = True
        tf.paragraphs[0].runs[0].font.size = Pt(16)
        for t in ("方块 = 点估计", "横线 = 95% CI", "虚线左侧 = 利于 SGLT2i"):
            p = tf.add_paragraph()
            p.text = t
            p.font.size = Pt(14)
        notes(s, "v2 起换成更新后的数据与配色。")

        # 5 process shapes
        s = add_slide(prs.slide_layouts[5])
        s.shapes.title.text = "分析流程 Analysis pipeline"
        style_title(s.shapes.title)
        steps = ["数据清洗", "多重插补", "Cox 模型", "亚组交互", "报告生成"]
        if ver >= 2:
            steps.insert(4, "敏感性分析")
        w = Inches(1.85)
        gap = (prs.slide_width - Inches(1.2) - w * len(steps)) / (len(steps) - 1)
        for i, t in enumerate(steps):
            x = Inches(0.6) + int(i * (w + gap))
            box = s.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, x, Inches(3.0), w, Inches(1.2))
            box.name = f"Step {i + 1}"
            box.text_frame.text = t
            box.text_frame.paragraphs[0].font.size = Pt(18)
            box.text_frame.paragraphs[0].font.bold = True
            box.text_frame.paragraphs[0].alignment = PP_ALIGN.CENTER
            if t == "敏感性分析":
                box.fill.solid()
                box.fill.fore_color.rgb = RGBColor(0xB4, 0x53, 0x09)
            if i < len(steps) - 1:
                ar = s.shapes.add_shape(MSO_SHAPE.RIGHT_ARROW, x + w + int(gap * 0.18), Inches(3.4), int(gap * 0.64), Inches(0.4))
                ar.name = f"Arrow {i + 1}"
                ar.fill.solid()
                ar.fill.fore_color.rgb = RGBColor(0x9A, 0xA7, 0xBD)
                ar.line.fill.background()
        cap = s.shapes.add_textbox(Inches(0.6), Inches(4.8), Inches(12), Inches(1.0))
        cap.name = "Pipeline note"
        cap.text_frame.text = "每一步的脚本与输出都纳入版本控制；R 与 Python 结果交叉核对，差异 < 0.005 视为一致。"
        cap.text_frame.paragraphs[0].font.size = Pt(14)
        cap.text_frame.paragraphs[0].font.color.rgb = RGBColor(0x55, 0x55, 0x55)
        notes(s, "流程图：从左到右。")

        if ver >= 3:
            s = add_slide(prs.slide_layouts[5])
            s.shapes.title.text = "事件率 Event rates"
            style_title(s.shapes.title)
            p = s.shapes.add_picture(io.BytesIO(bars), Inches(1.2), Inches(1.5), height=Inches(5.0))
            p.name = "Event rate chart"
            notes(s, "新增：按终点拆开的事件率。")

        # 6 conclusion
        s = add_slide(prs.slide_layouts[1])
        s.shapes.title.text = "结论与下一步"
        style_title(s.shapes.title)
        tf = s.placeholders[1].text_frame
        items = [("SGLT2i 降低 HFpEF 患者主要终点风险约 " + ("22%" if ver == 1 else "24%"), 0),
                 ("获益在预设亚组间一致", 0),
                 ("下一步", 0), ("数据库锁定（12 月中旬）", 1), ("NT-proBNP 四分位剂量-反应分析", 1), ("提交指导委员会审阅", 1)]
        for i, (t, lvl) in enumerate(items):
            p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            p.text = t
            p.level = lvl
        notes(s, "结束后留 10 分钟讨论。")

        out = ROOT / "pptx" / f"deck_v{ver}.pptx"
        out.parent.mkdir(parents=True, exist_ok=True)
        prs.save(out)
        _normalise_zip(out)


# ---------------------------------------------------------------------------------------------
# three
# ---------------------------------------------------------------------------------------------
ROOM_HEAD = """// room.scene.js — Stage Lens "three-stage" scene module (version {v} of 4).
// Contract: export default function build({{THREE, scene, camera, renderer, controls, step}}) -> {{update?(dt), dispose?()}}
export default function build({{ THREE, scene, camera, step }}) {{
  const box = (name, w, h, d, color, x, y, z, parent = scene, opts = {{}}) => {{
    const m = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), new THREE.MeshStandardMaterial({{ color, roughness: 0.8, ...opts }}));
    m.name = name;
    m.position.set(x, y, z);
    m.castShadow = m.receiveShadow = true;
    parent.add(m);
    return m;
  }};
  const group = (name, x = 0, y = 0, z = 0, parent = scene) => {{
    const g = new THREE.Group();
    g.name = name;
    g.position.set(x, y, z);
    parent.add(g);
    return g;
  }};
  const updates = [];
"""

ROOM_PARTS = {
    1: """
  // --- v1: the empty room -------------------------------------------------------------------
  const room = group('Room');
  box('Floor', 6, 0.1, 5, {floor}, 0, -0.05, 0, room);
  box('Wall_Back', 6, 2.8, 0.1, {wall}, 0, 1.4, -2.5, room);
  box('Wall_Left', 0.1, 2.8, 5, {wall}, -3, 1.4, 0, room);
  const win = box('Window', 1.6, 1.1, 0.04, 0xbfd9f2, -0.6, 1.6, -2.44, room, {{ roughness: 0.1, metalness: 0.1 }});
  box('Window_Sill', 1.8, 0.06, 0.18, 0xf0f0f0, -0.6, 1.02, -2.4, room);
""",
    2: """
  // --- v2: furniture ------------------------------------------------------------------------
  const sofa = group('Sofa', -0.9, 0, 0.9);
  box('Sofa_Base', 2.2, 0.42, 0.9, {fabric}, 0, 0.21, 0, sofa);
  box('Sofa_Back', 2.2, 0.55, 0.2, {fabric}, 0, 0.62, -0.35, sofa);
  box('Sofa_Arm_L', 0.2, 0.3, 0.9, {fabric}, -1.0, 0.55, 0, sofa);
  box('Sofa_Arm_R', 0.2, 0.3, 0.9, {fabric}, 1.0, 0.55, 0, sofa);
  for (let i = 0; i < 2; i++) box('Cushion_' + (i + 1), 0.95, 0.12, 0.7, {cushion}, -0.5 + i, 0.48, 0.05, sofa);
  const table = group('CoffeeTable', -0.9, 0, -0.45);
  box('Table_Top', 1.1, 0.05, 0.6, {wood}, 0, 0.42, 0, table);
  for (const [i, [x, z]] of [[-0.5, -0.25], [0.5, -0.25], [-0.5, 0.25], [0.5, 0.25]].entries())
    box('Table_Leg_' + (i + 1), 0.05, 0.4, 0.05, {wood}, x, 0.2, z, table);
  const shelf = group('Bookshelf', 2.0, 0, -2.25);
  box('Shelf_Frame_L', 0.04, 2.0, 0.35, {wood}, -0.5, 1.0, 0, shelf);
  box('Shelf_Frame_R', 0.04, 2.0, 0.35, {wood}, 0.5, 1.0, 0, shelf);
  for (let i = 0; i < 5; i++) box('Shelf_Board_' + (i + 1), 1.0, 0.04, 0.35, {wood}, 0, 0.02 + i * 0.49, 0, shelf);
""",
    3: """
  // --- v3: lighting and materials ------------------------------------------------------------
  scene.background = new THREE.Color(0x20242c);
  const lamp = group('FloorLamp', -2.5, 0, -2.0);
  box('Lamp_Base', 0.3, 0.04, 0.3, 0x2b2b2b, 0, 0.02, 0, lamp, { metalness: 0.8, roughness: 0.3 });
  const pole = new THREE.Mesh(new THREE.CylinderGeometry(0.02, 0.02, 1.6, 12), new THREE.MeshStandardMaterial({ color: 0x2b2b2b, metalness: 0.8, roughness: 0.3 }));
  pole.name = 'Lamp_Pole'; pole.position.y = 0.82; lamp.add(pole);
  const shade = new THREE.Mesh(new THREE.ConeGeometry(0.26, 0.32, 24, 1, true), new THREE.MeshStandardMaterial({ color: 0xffe2b0, emissive: 0xffb347, emissiveIntensity: 0.6, side: THREE.DoubleSide }));
  shade.name = 'Lamp_Shade'; shade.position.y = 1.72; lamp.add(shade);
  const bulb = new THREE.PointLight(0xffc27a, 6, 6, 1.6);
  bulb.name = 'Lamp_Light'; bulb.position.y = 1.65; bulb.castShadow = true; lamp.add(bulb);
  const sun = new THREE.DirectionalLight(0xdfe9ff, 1.2);
  sun.name = 'Window_Sun'; sun.position.set(-1.5, 3.5, -5); sun.target.position.set(0, 0, 0.5);
  sun.castShadow = true; scene.add(sun, sun.target);
  // glossier wood and a fabric sheen on the sofa
  scene.traverse((o) => {
    if (o.isMesh && /^(Table_|Shelf_)/.test(o.name)) { o.material.color.set(0x8a5a35); o.material.roughness = 0.45; }
    if (o.isMesh && /^Sofa_/.test(o.name)) { o.material.color.set(0x3f6f8f); o.material.roughness = 0.95; }
  });
""",
    4: """
  // --- v4: details ---------------------------------------------------------------------------
  const rug = new THREE.Mesh(new THREE.CylinderGeometry(1.3, 1.3, 0.015, 48), new THREE.MeshStandardMaterial({ color: 0xc9b38a, roughness: 1 }));
  rug.name = 'Rug'; rug.position.set(-0.9, 0.008, 0.1); rug.scale.z = 0.7; rug.receiveShadow = true; scene.add(rug);
  const plant = group('Plant', 2.3, 0, 1.6);
  const pot = new THREE.Mesh(new THREE.CylinderGeometry(0.22, 0.16, 0.4, 20), new THREE.MeshStandardMaterial({ color: 0xb5651d, roughness: 0.7 }));
  pot.name = 'Plant_Pot'; pot.position.y = 0.2; plant.add(pot);
  for (let i = 0; i < 7; i++) {
    const leaf = new THREE.Mesh(new THREE.SphereGeometry(0.17 + (i % 3) * 0.03, 16, 12), new THREE.MeshStandardMaterial({ color: 0x2f7d32, roughness: 0.6 }));
    leaf.name = 'Plant_Leaf_' + (i + 1);
    const a = i * 0.9;
    leaf.position.set(Math.cos(a) * 0.16, 0.55 + (i % 4) * 0.12, Math.sin(a) * 0.16);
    plant.add(leaf);
  }
  const books = scene.getObjectByName('Bookshelf');
  const palette = [0xb03a2e, 0x1f618d, 0xd4ac0d, 0x117a65, 0x6c3483, 0xca6f1e];
  for (let s = 1; s < 4; s++) for (let i = 0; i < 9; i++) {
    const h = 0.26 + ((i * 7 + s * 3) % 5) * 0.03;
    box('Book_' + s + '_' + (i + 1), 0.08, h, 0.24, palette[(i + s) % palette.length], -0.4 + i * 0.1, 0.04 + s * 0.49 + h / 2, 0, books, { roughness: 0.6 });
  }
  const frame = group('Picture', -0.9, 1.75, -2.43);
  box('Picture_Frame', 1.2, 0.8, 0.04, 0x222222, 0, 0, 0, frame);
  box('Picture_Canvas', 1.08, 0.68, 0.02, 0x6fa8dc, 0, 0, 0.02, frame, { emissive: 0x0b2a4a, emissiveIntensity: 0.3 });
  const fan = group('CeilingFan', -0.6, 2.55, 0.2);
  for (let i = 0; i < 4; i++) {
    const blade = box('Fan_Blade_' + (i + 1), 0.7, 0.02, 0.14, 0xe8e2d6, 0, 0, 0, fan);
    blade.rotation.y = (i * Math.PI) / 2; blade.position.set(Math.cos((i * Math.PI) / 2) * 0.4, 0, -Math.sin((i * Math.PI) / 2) * 0.4);
  }
  updates.push((dt) => { fan.rotation.y += dt * 1.6; });
""",
}

ROOM_TAIL = """
  if (step === undefined) console.log('room.scene.js built without a step number');
  return {
    update(dt) { for (const u of updates) u(dt); },
    dispose() { updates.length = 0; },
  };
}
"""


def make_three():
    colors = dict(floor="0xd8cbb3", wall="0xece7df", fabric="0x6b8fa8", cushion="0xe9dcc5", wood="0xa87b51")
    for v in range(1, 5):
        body = ROOM_HEAD.format(v=v)
        for k in range(1, v + 1):
            part = ROOM_PARTS[k]
            for key, val in colors.items():
                part = part.replace("{" + key + "}", val)
            if k == 1:
                part = part.replace("{{", "{").replace("}}", "}")
            body += part
        body += ROOM_TAIL
        write(ROOT / "three" / f"room_v{v}.scene.js", body)
    write(ROOT / "three" / "chair.glb", make_chair_glb())
    write(ROOT / "three" / "vase.obj", make_vase_obj())


def _box_mesh(w, h, d):
    """24-vertex box with flat normals, centred on origin."""
    hx, hy, hz = w / 2, h / 2, d / 2
    faces = [((1, 0, 0), [(hx, -hy, hz), (hx, -hy, -hz), (hx, hy, -hz), (hx, hy, hz)]),
             ((-1, 0, 0), [(-hx, -hy, -hz), (-hx, -hy, hz), (-hx, hy, hz), (-hx, hy, -hz)]),
             ((0, 1, 0), [(-hx, hy, hz), (hx, hy, hz), (hx, hy, -hz), (-hx, hy, -hz)]),
             ((0, -1, 0), [(-hx, -hy, -hz), (hx, -hy, -hz), (hx, -hy, hz), (-hx, -hy, hz)]),
             ((0, 0, 1), [(-hx, -hy, hz), (hx, -hy, hz), (hx, hy, hz), (-hx, hy, hz)]),
             ((0, 0, -1), [(hx, -hy, -hz), (-hx, -hy, -hz), (-hx, hy, -hz), (hx, hy, -hz)])]
    pos, nrm, idx = [], [], []
    for n, quad in faces:
        b = len(pos)
        pos += quad
        nrm += [n] * 4
        idx += [b, b + 1, b + 2, b, b + 2, b + 3]
    return np.array(pos, np.float32), np.array(nrm, np.float32), np.array(idx, np.uint16)


def make_chair_glb() -> bytes:
    parts = [("Seat", (0.46, 0.05, 0.44), (0, 0.45, 0), 0), ("Backrest", (0.46, 0.42, 0.04), (0, 0.685, -0.2), 0)]
    for i, (x, z) in enumerate([(-0.2, -0.19), (0.2, -0.19), (-0.2, 0.19), (0.2, 0.19)], 1):
        parts.append((f"Leg_{i}", (0.04, 0.43, 0.04), (x, 0.215, z), 1))
    parts.append(("Stretcher", (0.4, 0.03, 0.03), (0, 0.12, 0.19), 1))
    blob = bytearray()
    views, accessors, meshes, nodes = [], [], [], []

    def add_view(arr: np.ndarray, target):
        while len(blob) % 4:
            blob.append(0)
        views.append({"buffer": 0, "byteOffset": len(blob), "byteLength": arr.nbytes, "target": target})
        blob.extend(arr.tobytes())
        return len(views) - 1

    for name, size, tr, mat in parts:
        p, n, i = _box_mesh(*size)
        vp = add_view(p, 34962)
        accessors.append({"bufferView": vp, "componentType": 5126, "count": len(p), "type": "VEC3",
                          "min": p.min(0).tolist(), "max": p.max(0).tolist()})
        vn = add_view(n, 34962)
        accessors.append({"bufferView": vn, "componentType": 5126, "count": len(n), "type": "VEC3"})
        vi = add_view(i, 34963)
        accessors.append({"bufferView": vi, "componentType": 5123, "count": len(i), "type": "SCALAR"})
        a = len(accessors)
        meshes.append({"name": name, "primitives": [{"attributes": {"POSITION": a - 3, "NORMAL": a - 2}, "indices": a - 1, "material": mat}]})
        nodes.append({"name": name, "mesh": len(meshes) - 1, "translation": list(tr)})
    while len(blob) % 4:
        blob.append(0)
    nodes.append({"name": "Chair", "children": list(range(len(parts)))})
    gltf = {
        "asset": {"version": "2.0", "generator": "harness-board make_samples.py"},
        "scene": 0, "scenes": [{"name": "Scene", "nodes": [len(nodes) - 1]}],
        "nodes": nodes, "meshes": meshes, "accessors": accessors, "bufferViews": views,
        "buffers": [{"byteLength": len(blob)}],
        "materials": [
            {"name": "Oak", "pbrMetallicRoughness": {"baseColorFactor": [0.66, 0.46, 0.28, 1], "metallicFactor": 0, "roughnessFactor": 0.55}},
            {"name": "Steel", "pbrMetallicRoughness": {"baseColorFactor": [0.25, 0.26, 0.28, 1], "metallicFactor": 0.9, "roughnessFactor": 0.35}},
        ],
    }
    js = json.dumps(gltf, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    js += b" " * ((4 - len(js) % 4) % 4)
    total = 12 + 8 + len(js) + 8 + len(blob)
    out = struct.pack("<III", 0x46546C67, 2, total)
    out += struct.pack("<II", len(js), 0x4E4F534A) + js
    out += struct.pack("<II", len(blob), 0x004E4942) + bytes(blob)
    return out


def make_vase_obj() -> str:
    prof = [(0.0, 0.0), (0.32, 0.0), (0.36, 0.08), (0.42, 0.35), (0.40, 0.62), (0.26, 0.92), (0.18, 1.12), (0.21, 1.3), (0.24, 1.34)]
    seg = 40
    lines = ["# vase.obj — lathe-generated vase with a separate base ring (harness-board sample)", "mtllib none", "o Vase"]
    vid = 0
    for (r, y) in prof:
        for s in range(seg):
            a = 2 * math.pi * s / seg
            lines.append(f"v {r * math.cos(a):.5f} {y:.5f} {r * math.sin(a):.5f}")
    for k in range(len(prof) - 1):
        for s in range(seg):
            a = k * seg + s + 1
            b = k * seg + (s + 1) % seg + 1
            c = (k + 1) * seg + (s + 1) % seg + 1
            d = (k + 1) * seg + s + 1
            lines.append(f"f {a} {d} {c} {b}")
    vid = len(prof) * seg
    lines.append("o Base")
    for (r, y) in [(0.45, -0.06), (0.45, 0.0), (0.0, 0.0), (0.0, -0.06)]:
        for s in range(seg):
            a = 2 * math.pi * s / seg
            lines.append(f"v {r * math.cos(a):.5f} {y:.5f} {r * math.sin(a):.5f}")
    for k in range(3):
        for s in range(seg):
            a = vid + k * seg + s + 1
            b = vid + k * seg + (s + 1) % seg + 1
            c = vid + (k + 1) * seg + (s + 1) % seg + 1
            d = vid + (k + 1) * seg + s + 1
            lines.append(f"f {a} {b} {c} {d}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------------------------
# media
# ---------------------------------------------------------------------------------------------
def make_media():
    write(ROOT / "media" / "forest_v1.png", forest_png(SUBGROUPS_V1, {"ci": "#1f3b73", "pt": "#1f3b73", "overall": "#c0392b"}, "图 1  主要终点亚组分析（中期）"))
    write(ROOT / "media" / "forest_v2.png", forest_png(SUBGROUPS_V2, {"ci": "#0f766e", "pt": "#0f766e", "overall": "#b45309"}, "图 1  主要终点亚组分析（中期）"))
    write(ROOT / "media" / "km_curve.svg", km_svg())
    import fitz

    # Embed (a subset of) Microsoft YaHei when available so Latin text is proportional; fall back to the built-in CJK font.
    yahei = Path("C:/Windows/Fonts/msyh.ttc")
    FONT = {"fontname": "yh", "fontfile": str(yahei)} if yahei.exists() else {"fontname": "china-s"}
    F = {"fontname": FONT["fontname"]}
    for ver in (1, 2):
        rows = SUBGROUPS_V1 if ver == 1 else SUBGROUPS_V2
        doc = fitz.open()
        doc.set_metadata({"title": "SGLT2i-HF interim tables", "author": "统计分析组", "creationDate": "D:20261120090000",
                          "modDate": "D:20261120090000", "producer": "harness-board", "creator": "make_samples.py"})
        pg = doc.new_page(width=595, height=842)
        pg.insert_font(**FONT)
        pg.insert_text((56, 70), "SGLT2i-HF 中期统计表 Interim tables", **F, fontsize=17, color=(0.12, 0.23, 0.45))
        pg.insert_text((56, 92), f"数据截止 2026-10-31 · 版本 {ver}", **F, fontsize=10, color=(0.4, 0.4, 0.4))
        pg.draw_line((56, 104), (539, 104), color=(0.12, 0.23, 0.45), width=1.2)
        txt = ("表 2 列出主要终点在各预设亚组中的风险比。模型为按中心分层的 Cox 比例风险模型；"
               "交互作用 P 值来自加入分组×亚组交互项后的似然比检验。" +
               ("本版新增 NT-proBNP ≥ 1000 亚组。" if ver == 2 else ""))
        pg.insert_textbox(fitz.Rect(56, 116, 539, 176), txt, **F, fontsize=10.5, lineheight=1.5)
        y = 196
        pg.draw_line((56, y), (539, y), width=1.2)
        for x, h in zip((60, 300, 370, 440), ("亚组 Subgroup", "n", "HR", "95% CI")):
            pg.insert_text((x, y + 15), h, **F, fontsize=10)
        y += 22
        pg.draw_line((56, y), (539, y), width=0.6)
        for name, hr, lo, hi, n in rows:
            y += 19
            for x, v in zip((60, 300, 370, 440), (name, f"{n:,}", f"{hr:.2f}", f"{lo:.2f} – {hi:.2f}")):
                pg.insert_text((x, y), v, **F, fontsize=10)
        y += 8
        pg.draw_line((56, y), (539, y), width=1.2)
        pg.insert_text((56, 820), "— 1 —", **F, fontsize=9, color=(0.5, 0.5, 0.5))
        p2 = doc.new_page(width=595, height=842)
        p2.insert_font(**FONT)
        p2.insert_text((56, 70), "图 1  亚组森林图 Forest plot", **F, fontsize=15, color=(0.12, 0.23, 0.45))
        png = forest_png(rows, {"ci": "#1f3b73", "pt": "#1f3b73", "overall": "#c0392b"} if ver == 1 else
                         {"ci": "#0f766e", "pt": "#0f766e", "overall": "#b45309"}, "", dpi=150)
        p2.insert_image(fitz.Rect(56, 90, 539, 470), stream=png)
        p2.insert_textbox(fitz.Rect(56, 490, 539, 600),
                          "解读：所有亚组的点估计均小于 1，置信区间多数不跨 1。" +
                          ("合并糖尿病与 eGFR < 60 亚组的获益幅度更大。" if ver == 1 else "更新后 eGFR < 60 亚组的 HR 降至 0.66，获益更明显。"),
                          **F, fontsize=10.5, lineheight=1.5)
        p2.insert_text((56, 820), "— 2 —", **F, fontsize=9, color=(0.5, 0.5, 0.5))
        doc.subset_fonts()
        doc.save(ROOT / "media" / f"interim_tables_v{ver}.pdf", garbage=4, deflate=True, no_new_id=True)

    write(ROOT / "media" / "cox_subgroups_v1.py", COX_V1)
    write(ROOT / "media" / "cox_subgroups_v2.py", COX_V2)


COX_V1 = '''"""Subgroup Cox models for the SGLT2i-HF interim analysis."""
import pandas as pd
from lifelines import CoxPHFitter

SUBGROUPS = {
    "age": lambda d: d["年龄"] >= 65,
    "sex": lambda d: d["性别"] == "女",
    "diabetes": lambda d: d["糖尿病"] == "是",
    "egfr": lambda d: d["eGFR"] < 60,
}


def load(path="原始数据.xlsx"):
    df = pd.read_excel(path, sheet_name="原始数据")
    df["treat"] = (df["组别"] == "SGLT2i").astype(int)
    return df


def fit_hr(df):
    cph = CoxPHFitter()
    cph.fit(df[["随访天数", "事件", "treat"]], duration_col="随访天数", event_col="事件")
    s = cph.summary.loc["treat"]
    return s["exp(coef)"], s["exp(coef) lower 95%"], s["exp(coef) upper 95%"]


def main():
    df = load()
    rows = [("Overall", *fit_hr(df), len(df))]
    for name, rule in SUBGROUPS.items():
        for flag in (True, False):
            sub = df[rule(df) == flag]
            rows.append((f"{name}={flag}", *fit_hr(sub), len(sub)))
    out = pd.DataFrame(rows, columns=["subgroup", "hr", "lo", "hi", "n"])
    out.to_csv("subgroup_hr.csv", index=False)
    print(out.round(3).to_string(index=False))


if __name__ == "__main__":
    main()
'''

COX_V2 = '''"""Subgroup Cox models for the SGLT2i-HF interim analysis.

v2: stratify by centre, add the NT-proBNP subgroup and an interaction test per subgroup.
"""
import numpy as np
import pandas as pd
from lifelines import CoxPHFitter
from lifelines.statistics import proportional_hazard_test

SUBGROUPS = {
    "age": lambda d: d["年龄"] >= 65,
    "sex": lambda d: d["性别"] == "女",
    "diabetes": lambda d: d["糖尿病"] == "是",
    "egfr": lambda d: d["eGFR"] < 60,
    "ntprobnp": lambda d: d["NT-proBNP"] >= 1000,
}


def load(path="原始数据.xlsx"):
    df = pd.read_excel(path, sheet_name="原始数据")
    df = df.dropna(subset=["NT-proBNP"])
    df["treat"] = (df["组别"] == "SGLT2i").astype(int)
    return df


def fit_hr(df, strata=("中心",)):
    cph = CoxPHFitter()
    cols = ["随访天数", "事件", "treat", *strata]
    cph.fit(df[cols], duration_col="随访天数", event_col="事件", strata=list(strata))
    s = cph.summary.loc["treat"]
    return s["exp(coef)"], s["exp(coef) lower 95%"], s["exp(coef) upper 95%"]


def interaction_p(df, rule):
    d = df.assign(sub=rule(df).astype(int))
    d["treat_x_sub"] = d["treat"] * d["sub"]
    cph = CoxPHFitter()
    cph.fit(d[["随访天数", "事件", "treat", "sub", "treat_x_sub", "中心"]],
            duration_col="随访天数", event_col="事件", strata=["中心"])
    return cph.summary.loc["treat_x_sub", "p"]


def main():
    df = load()
    rows = [("Overall", *fit_hr(df), len(df), np.nan)]
    for name, rule in SUBGROUPS.items():
        p_int = interaction_p(df, rule)
        for flag in (True, False):
            sub = df[rule(df) == flag]
            rows.append((f"{name}={flag}", *fit_hr(sub), len(sub), p_int))
    out = pd.DataFrame(rows, columns=["subgroup", "hr", "lo", "hi", "n", "p_interaction"])
    out.to_csv("subgroup_hr.csv", index=False)
    print(out.round(3).to_string(index=False))
    ph = proportional_hazard_test(CoxPHFitter().fit(df[["随访天数", "事件", "treat"]], "随访天数", "事件"), df)
    print("Schoenfeld p =", round(float(ph.p_value[0]), 3))


if __name__ == "__main__":
    main()
'''


def make_manifest():
    m = {
        "desktop-web": [{"label": "导出向导网页", "name": "index.html", "versions": [f"samples/web/v{i}/index.html" for i in (1, 2, 3)]}],
        "docx-page": [{"label": "统计分析稿件", "name": "manuscript.docx", "versions": [f"samples/docx/manuscript_v{i}.docx" for i in (1, 2, 3)]}],
        "xlsx-grid": [{"label": "亚组汇总工作簿", "name": "subgroup.xlsx", "versions": [f"samples/xlsx/subgroup_v{i}.xlsx" for i in (1, 2, 3)]},
                      {"label": "访视 CSV", "name": "visits.csv", "versions": ["samples/xlsx/visits.csv"]}],
        "pptx-deck": [{"label": "中期汇报", "name": "deck.pptx", "versions": [f"samples/pptx/deck_v{i}.pptx" for i in (1, 2, 3)]}],
        "three-stage": [{"label": "房间逐步搭建", "name": "room.scene.js", "versions": [f"samples/three/room_v{i}.scene.js" for i in (1, 2, 3, 4)]},
                        {"label": "椅子 GLB", "name": "chair.glb", "versions": ["samples/three/chair.glb"]},
                        {"label": "花瓶 OBJ", "name": "vase.obj", "versions": ["samples/three/vase.obj"]}],
        "media-diff": [{"label": "森林图 PNG", "name": "forest.png", "versions": ["samples/media/forest_v1.png", "samples/media/forest_v2.png"]},
                       {"label": "中期统计表 PDF", "name": "interim_tables.pdf", "versions": ["samples/media/interim_tables_v1.pdf", "samples/media/interim_tables_v2.pdf"]},
                       {"label": "Cox 脚本", "name": "cox_subgroups.py", "versions": ["samples/media/cox_subgroups_v1.py", "samples/media/cox_subgroups_v2.py"]},
                       {"label": "KM 曲线 SVG", "name": "km_curve.svg", "versions": ["samples/media/km_curve.svg"]}],
    }
    write(ROOT / "manifest.json", json.dumps(m, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    make_web()
    make_docx()
    make_xlsx()
    make_pptx()
    make_three()
    make_media()
    make_manifest()
    print("samples written to", ROOT)
