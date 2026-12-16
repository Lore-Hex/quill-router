// A directory view must never trigger a provider lookup, even for visible rows.
document.querySelector(".fl-directory")?.addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-price]");
    if (!button || button.disabled) return;
    const name = button.dataset.price;
    button.disabled = true;
    button.textContent = "Checking...";
    try {
        const query = new URLSearchParams({ featherless: name });
        const response = await fetch("/v1/models?" + query, {
            credentials: "omit", cache: "no-store", signal: AbortSignal.timeout(6000),
        });
        if (!response.ok) throw new Error("Unavailable");
        const { data } = await response.json();
        if (!data.length) {
            button.parentElement.textContent = "Unavailable";
            return;
        }
        const [row] = data;
        if (data.length !== 1 || row.id !== "featherless/" + name || !row.trustedrouter?.on_demand) {
            throw new Error("Unexpected model");
        }
        const perMillion = value => {
            const amount = Number(value) * 1e6;
            if (!Number.isFinite(amount) || amount <= 0) throw new Error("Invalid rate");
            return "$" + amount.toFixed(6).replace(/0+$/, "").replace(/\.$/, "");
        };
        button.parentElement.textContent =
            perMillion(row.pricing.prompt) + " in / " + perMillion(row.pricing.completion) + " out per 1M tokens";
    } catch {
        button.textContent = "Retry price check";
        button.disabled = false;
    }
});
