(function () {
  var root = document.documentElement;

  // ---- 主题 ----
  function store(k, v) { try { v === undefined ? localStorage.removeItem(k) : localStorage.setItem(k, v); } catch (e) {} }
  function load(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  var saved = load("theme");
  if (saved) root.setAttribute("data-theme", saved);
  else if (window.matchMedia && matchMedia("(prefers-color-scheme: dark)").matches) root.setAttribute("data-theme", "dark");

  document.addEventListener("click", function (e) {
    var t = e.target.closest("[data-theme-toggle]");
    if (t) {
      var next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
      root.setAttribute("data-theme", next);
      store("theme", next);
      return;
    }

    // ---- 复制 ----
    var c = e.target.closest("[data-copy]");
    if (c) {
      e.preventDefault();
      var text = c.getAttribute("data-copy");
      var done = function () {
        c.classList.add("done");
        setTimeout(function () { c.classList.remove("done"); }, 1200);
      };
      if (navigator.clipboard) navigator.clipboard.writeText(text).then(done, function () {});
      else {
        var ta = document.createElement("textarea");
        ta.value = text; document.body.appendChild(ta); ta.select();
        try { document.execCommand("copy"); done(); } catch (err) {}
        ta.remove();
      }
      return;
    }

    // ---- 移动端菜单 ----
    if (e.target.closest("[data-nav-toggle]") || e.target.classList.contains("scrim")) {
      document.querySelector(".app").classList.toggle("nav-open");
      return;
    }

    // ---- 关闭吐司 ----
    var x = e.target.closest(".toast .x");
    if (x) { x.parentElement.remove(); return; }

    // 点击外部关闭弹出面板
    document.querySelectorAll("details.pop[open]").forEach(function (d) {
      if (!d.contains(e.target)) d.removeAttribute("open");
    });
  });

  // ---- 二次确认 ----
  document.addEventListener("submit", function (e) {
    var msg = e.target.getAttribute("data-confirm");
    if (msg && !confirm(msg)) { e.preventDefault(); return; }
    var btn = e.target.querySelector("button[type=submit], button:not([type])");
    if (btn) { setTimeout(function () { btn.disabled = true; btn.style.opacity = .6; }, 0); }
  });

  // ---- 吐司自动消失 ----
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll(".toast:not(.bad)").forEach(function (t) {
      setTimeout(function () { t.classList.add("hide"); setTimeout(function () { t.remove(); }, 300); }, 4000);
    });
  });
})();
