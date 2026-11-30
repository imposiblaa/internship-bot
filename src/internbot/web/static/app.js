// Live character/word counter for textareas with data-counter (and optional data-limit).
(function () {
  function update(ta) {
    var out = document.getElementById(ta.dataset.counter);
    if (!out) return;
    var n = ta.value.length;
    var words = ta.value.trim() ? ta.value.trim().split(/\s+/).length : 0;
    var limit = parseInt(ta.dataset.limit || "", 10);
    out.textContent = n + (limit ? " / " + limit : "") + " characters · " + words + " words";
    out.classList.toggle("err", !!limit && n > limit);
  }
  function init(root) {
    root.querySelectorAll("textarea[data-counter]").forEach(update);
  }
  document.addEventListener("input", function (e) {
    if (e.target.matches && e.target.matches("textarea[data-counter]")) update(e.target);
  });
  document.addEventListener("DOMContentLoaded", function () { init(document); });
  document.addEventListener("htmx:load", function (e) { init(e.target); });
})();
