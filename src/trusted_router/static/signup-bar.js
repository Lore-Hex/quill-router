"use strict";

// The signup bar (templates/public/_signup_bar.html), on model pages and the
// uncensored-model guides. It shows once the last visible element matching
// data-md-bar-after has scrolled away, and hides while anything matching
// data-md-bar-hide-on (the page's other "Start building" buttons and the footer)
// is on screen. Signed-in visitors get it too; its button opens the console.
(() => {
  const bar = document.querySelector("[data-md-bar]");
  if (!bar) return;
  const after = Array.from(document.querySelectorAll(bar.dataset.mdBarAfter))
    .reverse().find((element) => element.getClientRects().length > 0);
  const others = document.querySelectorAll(bar.dataset.mdBarHideOn);
  if (!after || !("IntersectionObserver" in window)) return;
  // Everything counts as on screen until its observer reports, so the bar never
  // flashes on a page that loads part-way down.
  const blocking = new Set([after, ...others]);
  const render = () => {
    const show = blocking.size === 0;
    bar.hidden = !show;
    document.documentElement.classList.toggle("md-bar-open", show);
  };
  const update = (entries) => {
    for (const entry of entries) {
      if (entry.isIntersecting) blocking.add(entry.target);
      else blocking.delete(entry.target);
    }
    // Hiding the button under a keyboard user would drop their focus. The bar
    // hides when they leave it instead.
    if (blocking.size > 0 && bar.querySelector(":focus-visible")) return;
    render();
  };
  bar.addEventListener("focusout", () => render());
  // The area reaches far below the screen, so the first element stops counting
  // only once it is above the screen, including after a jump to an anchor.
  new IntersectionObserver(update, { rootMargin: "0px 0px 100000px 0px" }).observe(after);
  const observer = new IntersectionObserver(update);
  others.forEach((element) => observer.observe(element));
})();
