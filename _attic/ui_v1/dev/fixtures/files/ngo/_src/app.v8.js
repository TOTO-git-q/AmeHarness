// NGO_Dialog — button wiring + segmented countdown
const dlg = document.querySelector('.dlg');
const fill = document.getElementById('fill');
const secs = document.getElementById('secs');
const clock = document.getElementById('clock');
const TOTAL = 30;
const SEGMENTS = 15; // one block per 2s, matches the 9px+2px stripe in style.css
let left = TOTAL;
let timer = null;

function close(result) {
  clearInterval(timer);
  dlg.hidden = true;
  console.log('dialog result:', result);
}

function render() {
  const blocks = Math.ceil((left / TOTAL) * SEGMENTS);
  secs.textContent = left;
  fill.style.width = (blocks / SEGMENTS) * 100 + '%';
  fill.parentElement.setAttribute('aria-valuenow', left);
}

function tick() {
  left -= 1;
  render();
  // ask #13 still open: only remind at 0, do not auto-switch until decided
  if (left <= 0) { clearInterval(timer); secs.parentElement.textContent = '时间到，请选择'; }
}

function updateClock() {
  const d = new Date();
  clock.textContent = String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
}

document.getElementById('ok').addEventListener('click', () => close('switch'));
document.getElementById('later').addEventListener('click', () => close('later'));
document.getElementById('close').addEventListener('click', () => close('later'));

// No shortcut was specified for dismissing; Esc = "later" (worklog #6)
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') close('later');
  if (e.key === 'y' || e.key === 'Y') close('switch');
  if (e.key === 'l' || e.key === 'L') close('later');
});

render();
updateClock();
timer = setInterval(tick, 1000);
