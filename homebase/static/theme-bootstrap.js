// Apply the saved theme before styles load, including when storage is unavailable.
(() => {
  let theme = "light";
  try { if (localStorage.getItem("homebase.theme") === "dark") theme = "dark"; } catch { /* Private storage. */ }
  document.documentElement.dataset.theme = theme;
})();
