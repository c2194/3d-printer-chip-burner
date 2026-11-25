/* ============================================================
   烧录器用户手册 · 脚本
   —— 主题切换 / 移动端侧栏 / 页内目录 / 复制代码
   无依赖；任何异常都不影响正文阅读
   ============================================================ */
(function () {
  "use strict";

  var doc = document;
  var root = doc.documentElement;

  /* ---------- 主题 ---------- */
  function applyTheme(t) {
    if (t === "light" || t === "dark") {
      root.dataset.theme = t;
    } else {
      // 跟随系统
      var dark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
      root.dataset.theme = dark ? "dark" : "light";
      t = "auto";
    }
    var btn = doc.getElementById("themeBtn");
    if (btn) {
      btn.textContent = t === "dark" ? "☀" : (t === "light" ? "☾" : "◐");
      btn.title = "主题：" + (t === "auto" ? "跟随系统" : (t === "dark" ? "深色" : "浅色"));
    }
  }

  var saved = null;
  try { saved = localStorage.getItem("manual-theme"); } catch (e) {}
  applyTheme(saved || "auto");

  doc.addEventListener("DOMContentLoaded", function () {
    /* ---------- 移动端侧栏 ---------- */
    var hamb = doc.getElementById("hamb");
    if (hamb) {
      hamb.addEventListener("click", function () {
        doc.body.classList.toggle("nav-open");
      });
      // 点击遮罩或链接后关闭
      doc.addEventListener("click", function (ev) {
        if (!doc.body.classList.contains("nav-open")) return;
        var t = ev.target;
        if (t && (t.closest && t.closest(".side-nav a"))) {
          doc.body.classList.remove("nav-open");
        } else if (t === doc.body) {
          doc.body.classList.remove("nav-open");
        }
      });
    }

    /* ---------- 主题按钮 ---------- */
    var themeBtn = doc.getElementById("themeBtn");
    if (themeBtn) {
      themeBtn.addEventListener("click", function () {
        var cur = root.dataset.theme === "dark" ? "dark" : "light";
        var next = cur === "dark" ? "light" : "dark";
        applyTheme(next);
        try { localStorage.setItem("manual-theme", next); } catch (e) {}
      });
    }

    /* ---------- 把按键文字换成机身轮廓图标 ---------- */
    var KEYS = {
      left:   { src: "assets/key-left.svg",   title: "左键 / 左眼（屏幕 <）" },
      right:  { src: "assets/key-right.svg",  title: "右键 / 右眼（屏幕 >）" },
      center: { src: "assets/key-center.svg", title: "中键 / 鼻子（屏幕 ^）" }
    };
    Array.prototype.forEach.call(doc.querySelectorAll("kbd"), function (k) {
      var t = (k.textContent || "").replace(/\s+/g, "");
      var type = null;
      if (t === "左" || t === "左键" || t === "上" || t === "上键") type = "left";
      else if (t === "右" || t === "右键" || t === "下" || t === "下键") type = "right";
      else if (t === "中" || t === "中键" || /^boot$/i.test(t)) type = "center";
      if (!type) return;
      var meta = KEYS[type];
      var img = doc.createElement("img");
      img.className = "keycap";
      img.src = meta.src;
      img.alt = "";
      img.width = 20;
      img.height = 20;
      k.classList.add("key");
      k.setAttribute("title", meta.title);
      k.insertBefore(img, k.firstChild);
    });

    /* ---------- 视频：控制栏放在视频外底部 ---------- */
    Array.prototype.forEach.call(doc.querySelectorAll(".video.ctl video"), function (v) {
      v.removeAttribute("controls");
      v.muted = false;
      var bar = doc.createElement("div");
      bar.className = "vbar";
      bar.innerHTML =
        '<button type="button" class="vp" title="播放/暂停">▶</button>' +
        '<input class="vs" type="range" min="0" max="1000" value="0" step="1" aria-label="进度">' +
        '<span class="vt">0:00 / 0:00</span>' +
        '<button type="button" class="vm" title="静音/取消静音">🔊</button>';
      v.parentNode.insertBefore(bar, v.nextSibling);
      var bp = bar.querySelector(".vp"), bs = bar.querySelector(".vs"),
          bt = bar.querySelector(".vt"), bm = bar.querySelector(".vm");
      function fmt(s) {
        s = Math.max(0, Math.floor(s || 0));
        return Math.floor(s / 60) + ":" + ("0" + (s % 60)).slice(-2);
      }
      function upd() {
        var d = v.duration || 0;
        if (!bs.dataset.drag) bs.value = d ? Math.round(v.currentTime / d * 1000) : 0;
        bt.textContent = fmt(v.currentTime) + " / " + fmt(d);
      }
      bp.addEventListener("click", function () { if (v.paused) v.play(); else v.pause(); });
      v.addEventListener("click", function () { bp.click(); });
      v.addEventListener("play", function () { bp.textContent = "❚❚"; });
      v.addEventListener("pause", function () { bp.textContent = "▶"; });
      v.addEventListener("timeupdate", upd);
      v.addEventListener("loadedmetadata", upd);
      bs.addEventListener("input", function () {
        bs.dataset.drag = "1";
        if (v.duration) v.currentTime = bs.value / 1000 * v.duration;
      });
      bs.addEventListener("change", function () { delete bs.dataset.drag; });
      bm.addEventListener("click", function () {
        v.muted = !v.muted;
        bm.textContent = v.muted ? "🔇" : "🔊";
      });
      upd();
    });

    /* ---------- 页内目录 ---------- */
    var toc = doc.getElementById("pageToc");
    var article = doc.querySelector("article");
    if (toc && article) {
      var heads = article.querySelectorAll("h2, h3");
      if (heads.length) {
        var frag = doc.createDocumentFragment();
        var title = doc.createElement("p");
        title.className = "toc-t";
        title.textContent = "本页目录";
        frag.appendChild(title);

        var links = [];
        Array.prototype.forEach.call(heads, function (h, i) {
          if (!h.id) h.id = "sec-" + (i + 1);
          var a = doc.createElement("a");
          a.href = "#" + h.id;
          a.textContent = h.textContent.replace(/\s+/g, " ").trim();
          if (h.tagName === "H3") a.className = "h3";
          a.dataset.target = h.id;
          frag.appendChild(a);
          links.push(a);
        });
        toc.appendChild(frag);

        // 滚动高亮
        var ticking = false;
        function spy() {
          ticking = false;
          var best = null;
          var bestTop = -1e9;
          Array.prototype.forEach.call(heads, function (h) {
            var top = h.getBoundingClientRect().top;
            if (top <= 120 && top > bestTop) { bestTop = top; best = h; }
          });
          if (!best) best = heads[0];
          links.forEach(function (a) {
            a.classList.toggle("on", a.dataset.target === best.id);
          });
        }
        window.addEventListener("scroll", function () {
          if (!ticking) { ticking = true; window.requestAnimationFrame(spy); }
        }, { passive: true });
        spy();
      }
    }

    /* ---------- 复制代码 ---------- */
    Array.prototype.forEach.call(doc.querySelectorAll("pre > code"), function (code) {
      var pre = code.parentNode;
      if (!pre || pre.querySelector(".copy")) return;
      var btn = doc.createElement("button");
      btn.className = "copy";
      btn.type = "button";
      btn.textContent = "复制";
      btn.addEventListener("click", function () {
        var text = code.innerText;
        function done(ok) {
          btn.textContent = ok ? "已复制" : "复制失败";
          setTimeout(function () { btn.textContent = "复制"; }, 1400);
        }
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).then(function () { done(true); }, function () { done(false); });
        } else {
          try {
            var ta = doc.createElement("textarea");
            ta.value = text;
            ta.style.position = "fixed";
            ta.style.opacity = "0";
            doc.body.appendChild(ta);
            ta.select();
            var ok = doc.execCommand("copy");
            doc.body.removeChild(ta);
            done(ok);
          } catch (e) { done(false); }
        }
      });
      pre.appendChild(btn);
    });
  });
})();
