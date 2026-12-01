(function () {
  var root = document.documentElement;
  var key = "opensalon.appearance";
  try {
    if (localStorage.getItem(key) === "rose-gold") root.dataset.finish = "rose-gold";
  } catch (_) { /* Private windows can still switch for this page. */ }
  document.addEventListener("DOMContentLoaded", function () {
    var button = document.getElementById("appearance-toggle");
    function sync() {
      button.setAttribute("aria-pressed", String(root.dataset.finish === "rose-gold"));
    }
    sync();
    button.addEventListener("click", function () {
      if (root.dataset.finish) delete root.dataset.finish;
      else root.dataset.finish = "rose-gold";
      try { localStorage.setItem(key, root.dataset.finish || "standard"); } catch (_) {}
      sync();
    });
  });
})();
