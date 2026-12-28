"use strict";

// Guide pages: the live catalog table. Under 900px each model is a stacked
// row plus a detail row, as on the model page's Providers table. Without
// script every detail shows and the toggles stay hidden; the script adds
// .seo-js, folds the details and lets the toggle (or a tap anywhere on the
// row) open one. Links inside a row work on their own.
(() => {
  const table = document.querySelector("[data-seo-rows]");
  if (!table) return;
  const rows = Array.from(table.tBodies[0].querySelectorAll(":scope > tr.seo-row"));
  const stacked = window.matchMedia("(max-width: 899px)");

  const setOpen = (row, open) => {
    const button = row.querySelector(".seo-toggle");
    row.classList.toggle("is-open", open);
    if (button) button.setAttribute("aria-expanded", open ? "true" : "false");
  };

  rows.forEach((row) => {
    setOpen(row, false);
    row.addEventListener("click", (event) => {
      if (!stacked.matches || event.target.closest("a")) return;
      const selection = window.getSelection && window.getSelection();
      if (selection && !selection.isCollapsed && row.contains(selection.anchorNode)) return;
      setOpen(row, !row.classList.contains("is-open"));
    });
  });
  table.classList.add("seo-js");
})();
