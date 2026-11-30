// Tectum Pulse: the only script. Everything works without it; it adds a theme
// switch, a confirmation before deleting, a copy button and a live count of picked models.
(function () {
  "use strict";
  var root = document.documentElement;
  var KEY = "tectum-pulse-theme";

  function stored() {
    try { return window.localStorage.getItem(KEY); } catch (e) { return null; }
  }
  function apply(theme) {
    if (theme === "light" || theme === "dark") { root.setAttribute("data-theme", theme); }
    else { root.removeAttribute("data-theme"); }
  }
  apply(stored());

  document.addEventListener("DOMContentLoaded", function () {
    var toggle = document.getElementById("theme-toggle");
    if (toggle) {
      toggle.addEventListener("click", function () {
        var dark = root.getAttribute("data-theme")
          ? root.getAttribute("data-theme") === "dark"
          : window.matchMedia("(prefers-color-scheme: dark)").matches;
        var next = dark ? "light" : "dark";
        apply(next);
        try { window.localStorage.setItem(KEY, next); } catch (e) { /* private mode */ }
      });
    }
    document.querySelectorAll("form[data-confirm]").forEach(function (form) {
      form.addEventListener("submit", function (event) {
        if (!window.confirm(form.getAttribute("data-confirm"))) { event.preventDefault(); }
      });
    });
    document.querySelectorAll("fieldset.picker").forEach(function (picker) {
      var allowed = (picker.getAttribute("data-counts") || "").split(",");
      var out = picker.querySelector(".pick-count");
      function update() {
        var n = 0;
        picker.querySelectorAll("label.pick").forEach(function (label) {
          var box = label.querySelector("input");
          label.classList.toggle("off", !box.checked);
          if (box.checked) { n += 1; }
        });
        if (out) {
          var ok = allowed.indexOf(String(n)) >= 0;
          out.textContent = n + " picked" + (ok ? "." : ": pick " + allowed.join(", ") + ".");
          out.classList.toggle("bad", !ok);
        }
      }
      picker.addEventListener("change", update);
      update();
    });
    document.querySelectorAll("button[data-copy]").forEach(function (button) {
      button.addEventListener("click", function () {
        var source = document.getElementById(button.getAttribute("data-copy"));
        if (!source || !navigator.clipboard) { return; }
        navigator.clipboard.writeText(source.textContent).then(function () {
          var label = button.textContent;
          button.textContent = "Copied";
          window.setTimeout(function () { button.textContent = label; }, 1500);
        });
      });
    });
  });
})();
