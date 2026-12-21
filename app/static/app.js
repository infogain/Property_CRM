// Copy buttons and print buttons. No inline scripts are used anywhere, so a strict Content Security Policy can stay on.
document.addEventListener('click', function (e) {
  var b = e.target.closest('[data-copy]');
  if (b) {
    var el = document.getElementById(b.getAttribute('data-copy'));
    if (!el) return;
    var text = el.value !== undefined ? el.value : el.textContent;
    var done = function () { var t = b.textContent; b.textContent = 'Copied'; setTimeout(function () { b.textContent = t; }, 1500); };
    if (navigator.clipboard && navigator.clipboard.writeText) { navigator.clipboard.writeText(text).then(done); }
    else { el.select && el.select(); document.execCommand('copy'); done(); }
  }
  if (e.target.closest('[data-print]')) { window.print(); }
});
