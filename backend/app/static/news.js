// 市场消息 · 单列动态信息流（Muse 式：头像 + 标题 + 相对时间 + 正文 + 配图 + 轻操作）。
//
// 版式取舍：
// - 服务端首屏已经按时间倒序平铺 .feed-item，无 JS 也能完整阅读；
// - 这里只做渐进增强：无限滚动把更早的动态续到流末尾、按浏览器时钟刷新相对时间、
//   用 localStorage 切换收藏、移除加载失败的配图容器；
// - 筛选是常驻的普通 GET 表单，不需要脚本；也不再做任何分组、建列或重排。
(function () {
  "use strict";

  var wall = document.getElementById("newsWall");
  if (!wall) return;

  var more = document.getElementById("newsMore");
  var moreBtn = document.getElementById("newsMoreBtn");
  var cursor = wall.getAttribute("data-cursor") || "";
  var entity = wall.getAttribute("data-entity") || "";
  var source = wall.getAttribute("data-source") || "";
  var keyword = wall.getAttribute("data-q") || "";
  var loading = false;
  var observer = null;
  var FAVORITE_PREFIX = "cib.feed.favorite.";
  var memoryFavorites = {};

  // ---------- 相对时间 ----------
  // 与服务端 timeutil.relative_time 保持同一套分档，按浏览器本地时区判断日历上的「昨天」。
  function pad2(n) {
    return (n < 10 ? "0" : "") + n;
  }

  function formatRelative(iso, fallback) {
    var published = new Date(iso);
    if (isNaN(published.getTime())) return fallback || "";
    var now = new Date();
    var seconds = Math.max(0, Math.floor((now.getTime() - published.getTime()) / 1000));
    if (seconds < 60) return "刚刚";
    if (seconds < 3600) return Math.floor(seconds / 60) + "分钟前";
    if (seconds < 86400) return Math.floor(seconds / 3600) + "小时前";
    var yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
    var publishedDay = new Date(published.getFullYear(), published.getMonth(), published.getDate());
    if (publishedDay.getTime() === yesterday.getTime()) {
      return "昨天 " + pad2(published.getHours()) + ":" + pad2(published.getMinutes());
    }
    if (published.getFullYear() === now.getFullYear()) {
      return (published.getMonth() + 1) + "月" + published.getDate() + "日";
    }
    return published.getFullYear() + "年" + (published.getMonth() + 1) + "月" + published.getDate() + "日";
  }

  function refreshRelativeTimes(root) {
    var scope = root || wall;
    var nodes = scope.querySelectorAll ? scope.querySelectorAll("time.feed-time") : [];
    for (var i = 0; i < nodes.length; i += 1) {
      nodes[i].textContent = formatRelative(nodes[i].getAttribute("datetime"), nodes[i].textContent);
    }
  }

  // ---------- 收藏（仅本机浏览器，不上传） ----------
  function favoriteKey(id) {
    return FAVORITE_PREFIX + id;
  }

  function isFavorite(id) {
    try {
      return window.localStorage.getItem(favoriteKey(id)) === "1";
    } catch (error) {
      return memoryFavorites[id] === true;
    }
  }

  function storeFavorite(id, on) {
    memoryFavorites[id] = on;
    try {
      if (on) window.localStorage.setItem(favoriteKey(id), "1");
      else window.localStorage.removeItem(favoriteKey(id));
    } catch (error) {
      // 隐私模式或禁用存储时降级为仅当前页面有效，不影响信息流使用。
    }
  }

  function paintFavorite(button) {
    var id = button.getAttribute("data-fav");
    if (!id) return;
    var on = isFavorite(id);
    button.setAttribute("aria-pressed", on ? "true" : "false");
    button.classList.toggle("is-favorited", on);
    button.textContent = on ? "♥ 已收藏" : "♡ 收藏";
  }

  function syncFavorites(root) {
    var scope = root || wall;
    var buttons = scope.querySelectorAll ? scope.querySelectorAll(".feed-act[data-fav]") : [];
    for (var i = 0; i < buttons.length; i += 1) paintFavorite(buttons[i]);
  }

  wall.addEventListener("click", function (event) {
    var target = event.target;
    var button = target && target.closest ? target.closest(".feed-act[data-fav]") : null;
    if (!button || !wall.contains(button)) return;
    var id = button.getAttribute("data-fav");
    if (!id) return;
    storeFavorite(id, button.getAttribute("aria-pressed") !== "true");
    paintFavorite(button);
  });

  // ---------- 配图 / 头像失败兜底 ----------
  // error 不冒泡，用捕获阶段在信息流容器上统一接住（含无限滚动追加的新图）。
  // 正文配图失败：移掉整个 .feed-img，不留破图和空位。
  // 头像图失败：只移掉 img，容器里预置的 avatar_icon / avatar_text 兜底立即露出。
  function hideBrokenImage(img) {
    if (!img || !img.closest) return;
    var holder = img.closest(".feed-img");
    if (holder && holder.parentNode) {
      holder.parentNode.removeChild(holder);
      return;
    }
    var avatar = img.closest(".feed-avatar-image");
    if (avatar) {
      avatar.classList.add("is-fallback");
      if (img.parentNode) img.parentNode.removeChild(img);
    }
  }

  function pruneBrokenImages(root) {
    var scope = root || wall;
    var images = scope.querySelectorAll
      ? scope.querySelectorAll(".feed-img img, .feed-avatar-image img")
      : [];
    for (var i = 0; i < images.length; i += 1) {
      if (images[i].complete && images[i].naturalWidth === 0) hideBrokenImage(images[i]);
    }
  }

  wall.addEventListener("error", function (event) {
    var target = event.target;
    if (target && target.tagName === "IMG" && target.closest &&
        target.closest(".feed-img, .feed-avatar-image")) {
      hideBrokenImage(target);
    }
  }, true);

  // ---------- 无限滚动 ----------
  // 分片只含 .feed-item：按服务端时间倒序直接续到当前信息流末尾，顺序即 DOM 顺序。
  function appendCards(html) {
    var holder = document.createElement("div");
    holder.innerHTML = html;
    var cards = holder.querySelectorAll(".feed-item");
    var fragment = document.createDocumentFragment();
    for (var i = 0; i < cards.length; i += 1) {
      fragment.appendChild(cards[i]);
    }
    wall.appendChild(fragment);
    refreshRelativeTimes(wall);
    syncFavorites(wall);
    pruneBrokenImages(wall);
    wall.setAttribute("data-count", String(wall.querySelectorAll(".feed-item").length));
  }

  function finish(message) {
    if (observer) {
      observer.disconnect();
      observer = null;
    }
    if (more) {
      more.textContent = message;
      more.classList.add("is-done");
    }
  }

  function loadMore() {
    if (loading || !cursor) return;
    loading = true;
    if (moreBtn) {
      moreBtn.disabled = true;
      moreBtn.textContent = "加载中…";
    }
    var params = ["cursor=" + encodeURIComponent(cursor), "limit=24"];
    if (entity) params.push("entity=" + encodeURIComponent(entity));
    if (source) params.push("source=" + encodeURIComponent(source));
    if (keyword) params.push("q=" + encodeURIComponent(keyword));

    fetch("/news/items?" + params.join("&"), {
      headers: { Accept: "application/json" },
      credentials: "same-origin"
    })
      .then(function (response) {
        if (!response.ok) throw new Error("HTTP " + response.status);
        return response.json();
      })
      .then(function (data) {
        if (data.html) appendCards(data.html);
        cursor = data.next_cursor || "";
        wall.setAttribute("data-cursor", cursor);
        if (!cursor) {
          finish("没有更多了");
        } else if (moreBtn) {
          moreBtn.disabled = false;
          moreBtn.textContent = "加载更多";
        }
      })
      .catch(function (error) {
        // 常见原因：登录过期被重定向到登录页（返回的不是 JSON）
        finish("加载失败，请刷新页面重试（" + error.message + "）");
      })
      .then(function () {
        loading = false;
      });
  }

  function watch() {
    if (!more || !cursor) return;
    if (!("IntersectionObserver" in window)) return; // 老浏览器退回手动点「加载更多」
    observer = new IntersectionObserver(function (entries) {
      if (entries[0].isIntersecting) loadMore();
    }, { rootMargin: "600px 0px" });
    observer.observe(more);
  }

  refreshRelativeTimes(wall);
  window.setInterval(function () { refreshRelativeTimes(wall); }, 60000);
  syncFavorites(wall);
  pruneBrokenImages(wall);
  if (moreBtn) moreBtn.addEventListener("click", loadMore);
  watch();
})();
