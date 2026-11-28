// v3: finished state with log
const bar = document.getElementById('progress');
bar.innerHTML = '<i></i>'.repeat(26);
const LOG = ['读取 原始数据.xlsx（241 行）', '校验变量标签：0 个警告', '写出 ADSL.xpt', '写出 ADTTE.xpt', '生成 define.xml', '完成，用时 6.2 秒'];
document.getElementById('log').innerHTML = LOG.map((s) => `<div>${s}</div>`).join('');
document.getElementById('finish-btn').addEventListener('click', () => {
  document.getElementById('status').textContent = document.getElementById('open-folder').checked ? '正在打开目标文件夹…' : '已关闭向导。';
});
