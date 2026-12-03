(function () {
  // 性能优先：.table-wrap 覆盖整张对比表且是 sticky，指针移动时改写它的
  // --lg-mx/--lg-my 会强制大面积背景重绘（实测 40fps → 去掉后 60fps）。
  var selector = ".topbar,.panel,.logincard,.news-body,.source-item,.empty-state,.popover";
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
