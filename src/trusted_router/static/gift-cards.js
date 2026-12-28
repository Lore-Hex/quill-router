"use strict";

for (const form of document.querySelectorAll("[data-gift-action]")) {
  const submit = form.querySelector("[type=submit]");
  if (!submit) continue;
  const status = form.querySelector("[role=status]");
  const code = form.querySelector("code");
  const copy = form.querySelector("[data-copy-secret]");
  function conceal() {
    code.textContent = "";
    code.hidden = copy.hidden = true;
    submit.textContent = "Show code";
    status.textContent = "";
  }
  if (code) window.addEventListener("pagehide", conceal);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (submit.disabled) return;
    if (code && !code.hidden) {
      conceal();
      return;
    }
    status.textContent = "";
    status.classList.remove("error");
    submit.disabled = true;
    try {
      const response = await fetch(form.action, {
        method: "POST", body: new FormData(form), mode: "same-origin",
        cache: "no-store", redirect: "error",
      });
      const result = await response.json();
      if (!response.ok) {
        status.classList.add("error");
        status.textContent = result.error || (response.status === 429
          ? "Too many attempts. Try again later." : "Refresh this page and check the selected workspace.");
      } else if (code && result.code) {
        code.textContent = result.code;
        code.hidden = copy.hidden = false;
        submit.textContent = "Hide code";
      } else if (result.redeemed_usd) {
        form.reset();
        status.textContent = "$" + result.redeemed_usd + " in credits added.";
        const balance = document.querySelector(".console-balance");
        if (balance && result.credits_available) {
          balance.querySelector("span").textContent = result.credits_available;
          balance.classList.toggle("is-empty", result.credits_empty);
          balance.title = "API credit " + result.credits_available;
          balance.setAttribute("aria-label", balance.title + ". Add credits");
        } else if (balance) {
          balance.remove();
        }
      }
    } catch {
      status.classList.add("error");
      status.textContent = "Could not confirm the result. Check your balance and sign in again if needed.";
    } finally {
      submit.disabled = false;
    }
  });
}
