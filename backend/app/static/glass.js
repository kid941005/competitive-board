(function () {
  var selector = ".topbar,.panel,.table-wrap,.logincard,.news-body,.source-item,.empty-state,.popover";
  var pending = null, frame = 0;
  function flush() {
    frame = 0;
    if (!pending) return;
    var el = pending.el, x = pending.x, y = pending.y; pending = null;
    var r = el.getBoundingClientRect();
    if (!r.width || !r.height) return;
    el.style.setProperty("--lg-mx", ((x - r.left) / r.width * 100).toFixed(1) + "%");
    el.style.setProperty("--lg-my", ((y - r.top) / r.height * 100).toFixed(1) + "%");
  }
  document.addEventListener("pointermove", function (e) {
    if (e.pointerType === "touch" || !e.target || !e.target.closest) return;
    var el = e.target.closest(selector);
    if (!el) return;
    pending = { el: el, x: e.clientX, y: e.clientY };
    if (!frame) frame = requestAnimationFrame(flush);
  }, { passive: true });
  document.addEventListener("pointerout", function (e) {
    if (!e.target || !e.target.closest) return;
    var el = e.target.closest(selector);
    if (!el || (e.relatedTarget && el.contains(e.relatedTarget))) return;
    el.style.removeProperty("--lg-mx");
    el.style.removeProperty("--lg-my");
  }, { passive: true });
})();
