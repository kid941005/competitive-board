/* 液态玻璃：指针高光 + 流畅模式。
 *
 * 玻璃层的主要开销来自 backdrop-filter。软件渲染（SwiftShader / llvmpipe /
 * WARP）下 /news 滚动实测 12fps，关掉后 59fps；有 GPU 时两者都是 59-60fps。
 * 所以这里做两级降级，而不是一刀切删掉玻璃：
 *   1) 检测到软件渲染器，或 WebGL 不可用 -> 直接 data-glass="lite"；
 *   2) 有 GPU 但首次滚动持续低于阈值 -> 自动切 lite（本次标签页记住）。
 * 手动开关写 localStorage 的 cib-glass=auto|lite|full，优先于自动判断。
 * base.html 的内联脚本会先按已存选择设一次 data-glass，避免闪一帧完整玻璃。
 */
(function () {
  "use strict";

  var KEY = "cib-glass";
  var AUTO_KEY = "cib-glass-auto";
  var root = document.documentElement;
  var button = null;
  var idleMs = 0;
  var sampling = false;
  var sampled = false;

  function readPref() {
    try {
      var v = localStorage.getItem(KEY);
      return v === "lite" || v === "full" ? v : "auto";
    } catch (e) {
      return "auto";
    }
  }

  function writePref(v) {
    try { localStorage.setItem(KEY, v); } catch (e) { /* 隐私模式：只生效不记忆 */ }
  }

  function readAuto() {
    try { return sessionStorage.getItem(AUTO_KEY) === "lite" ? "lite" : ""; }
    catch (e) { return ""; }
  }

  function writeAuto(mode) {
    try {
      if (mode === "lite") sessionStorage.setItem(AUTO_KEY, "lite");
      else sessionStorage.removeItem(AUTO_KEY);
    } catch (e) { /* 同上 */ }
  }

  function isLite() {
    return root.getAttribute("data-glass") === "lite";
  }

  function syncButton() {
    if (!button) return;
    var lite = isLite();
    button.setAttribute("aria-pressed", lite ? "true" : "false");
    button.classList.toggle("on", lite);
    button.title = lite
      ? "流畅模式已开启：玻璃模糊已关闭；点击恢复完整玻璃效果"
      : "流畅模式：关闭玻璃模糊，提升低端/无 GPU 设备滚动帧率";
  }

  function apply(mode, auto) {
    root.setAttribute("data-glass", mode === "lite" ? "lite" : "full");
    if (auto) writeAuto(mode === "lite" ? "lite" : "");
    syncButton();
  }

  // 软件渲染器没有硬件合成，大面积 backdrop-filter 会把滚动打到十几帧。
  function softwareRenderer() {
    try {
      var c = document.createElement("canvas");
      var gl = c.getContext("webgl") || c.getContext("experimental-webgl");
      if (!gl) return true; // 连 WebGL 都拿不到，按最弱设备处理
      var ext = gl.getExtension("WEBGL_debug_renderer_info");
      var name = ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
      return /swiftshader|llvmpipe|software|basic render|warp/i.test(String(name || ""));
    } catch (e) {
      return false;
    }
  }

  function measureFrames(count, done) {
    var frames = [], last = performance.now();
    function tick(now) {
      frames.push(now - last);
      last = now;
      if (frames.length < count) { requestAnimationFrame(tick); return; }
      done(frames);
    }
    requestAnimationFrame(tick);
  }

  function percentile(frames, p) {
    var a = frames.slice().sort(function (x, y) { return x - y; });
    return a[Math.min(a.length - 1, Math.floor(a.length * p))];
  }

  // 先量空闲帧间隔作为该屏幕/设备的基准，避免把 30Hz 屏误判成卡顿。
  function measureIdle() {
    if (document.visibilityState !== "visible") return;
    measureFrames(12, function (frames) { idleMs = percentile(frames, 0.25); });
  }

  function sampleScroll() {
    if (sampled || sampling) return;
    if (readPref() !== "auto" || isLite()) return;
    sampling = true;
    measureFrames(40, function (frames) {
      sampling = false;
      if (document.visibilityState !== "visible") return; // 切走再回来重新采样
      sampled = true;
      var scrollMs = percentile(frames, 0.6);
      var base = idleMs > 0 ? idleMs : 16.7;
      if (scrollMs > Math.max(base * 1.7, 24) || scrollMs > 45) apply("lite", true);
    });
  }

  function init() {
    button = document.getElementById("glassToggle");
    if (button) {
      button.addEventListener("click", function () {
        var next = isLite() ? "full" : "lite";
        writePref(next);
        apply(next, false);
      });
    }

    var pref = readPref();
    if (pref === "lite" || pref === "full") {
      apply(pref, false);
    } else if (readAuto() === "lite" || softwareRenderer()) {
      apply("lite", true);
    } else {
      apply("full", false);
      if (document.readyState === "complete") setTimeout(measureIdle, 600);
      else window.addEventListener("load", function () { setTimeout(measureIdle, 600); }, { once: true });
      document.addEventListener("scroll", sampleScroll, { passive: true });
    }
  }

  // ── 指针高光：lite 模式跳过，避免为了几像素高光触发大面积重绘 ──
  var selector = ".topbar,.panel,.logincard,.news-body,.source-item,.empty-state,.popover";
  var pending = null, frame = 0;

  function flush() {
    frame = 0;
    if (!pending) return;
    var el = pending.el, x = pending.x, y = pending.y;
    pending = null;
    var r = el.getBoundingClientRect();
    if (!r.width || !r.height) return;
    el.style.setProperty("--lg-mx", ((x - r.left) / r.width * 100).toFixed(1) + "%");
    el.style.setProperty("--lg-my", ((y - r.top) / r.height * 100).toFixed(1) + "%");
  }

  document.addEventListener("pointermove", function (e) {
    if (isLite()) return;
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

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
