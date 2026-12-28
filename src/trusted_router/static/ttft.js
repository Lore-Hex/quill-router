(() => {
  const table = document.querySelector(".ttft table");
  if (!table) return;
  const compact = matchMedia("(max-width: 899px)");
  table.classList.add("interactive");
  for (const row of table.tBodies[0].rows) {
    const button = row.querySelector("button");
    button.hidden = false;
    row.addEventListener("click", event => {
      if (!compact.matches || event.target.closest("a")) return;
      button.setAttribute("aria-expanded", String(row.classList.toggle("expanded")));
    });
  }
})();
