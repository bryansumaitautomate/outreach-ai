/* Match the legal pages to the app's saved theme before the stylesheet paints.
   Falls back to the system preference in CSS when nothing is saved. */
(function () {
  try {
    var saved = localStorage.getItem("outreach.ui.lasttheme");
    if (saved === "light" || saved === "dark" || saved === "system") {
      document.documentElement.setAttribute("data-theme", saved);
    }
  } catch (e) { /* storage blocked: CSS still follows prefers-color-scheme */ }
})();
