// Theme switch. Runs in <head> so the chosen theme applies before the first paint.
// The only stored value is the choice itself, under the same key and values the
// Python reference (Furo) uses, so one choice holds across the whole site.
(function () {
  var KEY = "theme";
  var ORDER = ["auto", "light", "dark"];
  var LABEL = { auto: "Theme: system", light: "Theme: light", dark: "Theme: dark" };
  function read() {
    try { var v = localStorage.getItem(KEY); return ORDER.indexOf(v) >= 0 ? v : "auto"; } catch (e) { return "auto"; }
  }
  function apply(choice) {
    if (choice === "auto") { document.documentElement.removeAttribute("data-theme"); }
    else { document.documentElement.setAttribute("data-theme", choice); }
  }
  apply(read());
  document.addEventListener("DOMContentLoaded", function () {
    var button = document.querySelector("button.theme");
    if (!button) { return; }
    var current = read();
    button.textContent = LABEL[current];
    button.hidden = false;
    button.addEventListener("click", function () {
      current = ORDER[(ORDER.indexOf(current) + 1) % ORDER.length];
      try { localStorage.setItem(KEY, current); } catch (e) { /* the choice lasts this page only */ }
      apply(current);
      button.textContent = LABEL[current];
    });
  });
})();
