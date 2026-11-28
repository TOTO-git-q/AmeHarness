// v2: fake but deterministic progress (12 blocks)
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
