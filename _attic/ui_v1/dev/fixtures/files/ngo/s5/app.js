// NGO_Dialog — button wiring
const dlg = document.querySelector('.dlg');

function close(result) {
  dlg.hidden = true;
  console.log('dialog result:', result);
}

document.getElementById('ok').addEventListener('click', () => close('switch'));
document.getElementById('later').addEventListener('click', () => close('later'));

// No shortcut was specified for dismissing; Esc = "later" (worklog #6)
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') close('later');
});
