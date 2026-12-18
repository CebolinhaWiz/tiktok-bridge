'use strict';
// Executado dentro da página viva do TikTok. Marca botões/inputs do
// diálogo atual para press/submit_code clicarem no alvo certo, sem
// navegar nem reabrir a tela de login.
function dialogSnapshot() {
  const seen = el => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none' && +s.opacity !== 0;
  };
  const dialogs = [...document.querySelectorAll('[role="dialog"], [aria-modal="true"], [class*="modal" i], [class*="Modal"], [class*="captcha" i], [id*="captcha" i]')].filter(seen);
  let root = dialogs.sort((a, b) => {
    const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
    return (rb.width * rb.height) - (ra.width * ra.height);
  })[0] || document.body;
  const buttons = [];
  root.querySelectorAll('button, [role="button"], a[href]').forEach(el => {
    const label = (el.innerText || el.getAttribute('aria-label') || '').trim().replace(/\s+/g, ' ');
    if (!label || label.length > 60 || !seen(el)) return;
    el.setAttribute('data-ea-btn', String(buttons.length));
    buttons.push({ i: buttons.length, label, disabled: !!(el.disabled || el.getAttribute('aria-disabled') === 'true'),
      primary: /primary|confirm|verify|submit/i.test(String(el.className)) });
  });
  const inputs = [];
  root.querySelectorAll('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]), textarea').forEach(el => {
    if (!seen(el)) return;
    el.setAttribute('data-ea-input', String(inputs.length));
    inputs.push({ i: inputs.length, placeholder: el.placeholder || '', size: +el.maxLength > 0 ? +el.maxLength : 0, kind: el.type || 'text' });
  });
  const head = root.querySelector('h1, h2, h3, [class*="title" i]');
  const title = head ? head.innerText.trim().slice(0, 140) : '';
  const skip = new Set(buttons.map(b => b.label));
  const lines = [...new Set((root.innerText || '').split('\n').map(t => t.trim())
    .filter(t => t && t !== title && !skip.has(t)))].slice(0, 8).map(t => t.slice(0, 240));
  const html = root.outerHTML.toLowerCase();
  const captcha = /captcha|secsdk|verify-bar|slide/.test(html) && !!root.querySelector('img, canvas');
  return { title: title || lines[0] || '', lines: title ? lines : lines.slice(1), buttons: buttons.slice(0, 8),
    inputs: inputs.slice(0, 8), captcha, needs_code: inputs.length > 0 };
}
function coveredSnapshot() {
  const c = document.querySelector('canvas');
  if (!c) return document.body.innerText.trim().length > 0;
  const r = c.getBoundingClientRect();
  if (!r.width || !r.height) return true;
  return [[0.12,0.12],[0.88,0.12],[0.12,0.88]].some(([x,y]) => {
    const el = document.elementFromPoint(r.left + r.width * x, r.top + r.height * y);
    return !(el === c || (el && el.contains(c)));
  });
}
module.exports = { dialogSnapshot, coveredSnapshot };
