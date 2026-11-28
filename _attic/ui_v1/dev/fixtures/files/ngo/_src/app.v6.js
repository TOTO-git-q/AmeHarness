// NGO_Dialog — button wiring + countdown
const dlg = document.querySelector('.dlg');
const fill = document.getElementById('fill');
const secs = document.getElementById('secs');
const TOTAL = 30;
let left = TOTAL;
let timer = null;

function close(result) {
  clearInterval(timer);
  dlg.hidden = true;
  console.log('dialog result:', result);
}

function tick() {
  left -= 1;
  secs.textContent = left;
  fill.style.width = (left / TOTAL) * 100 + '%';
  fill.parentElement.setAttribute('aria-valuenow', left);
  if (left <= 0) close('switch'); // ask #13: auto-switch or only remind?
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

timer = setInterval(tick, 1000);
