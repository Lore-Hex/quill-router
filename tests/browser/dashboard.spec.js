const { expect, test } = require("@playwright/test");

test("homepage opens sign-in modal and handles missing MetaMask", async ({ page }) => {
  await page.goto("/");

  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Encrypt all your AI chats");
  await expect(page.locator("#top .hero-promises li")).toHaveCount(4);
  await expect(page.locator("#top .hero .sub")).toHaveText(
    /^Browse \d[\d,]*00\+ (models|model and routing IDs) with one OpenAI-compatible API\. Choose an end-to-end encrypted route to run confidentially\.$/,
  );
  await expect(page.locator("#top .hero .button-primary")).toHaveText("Start building");
  await expect(page.locator("#top .cta-note")).toContainText("No card required");
  await expect(page.locator("body")).toHaveCSS("font-size", "16px");

  // The faintest running text (the no-card note under the hero CTA) must still
  // meet AA contrast against the surface it sits on.
  const faintTextContrast = await page.evaluate(() => {
    const luminance = (color) => {
      const [red, green, blue] = color.match(/[\d.]+/g).slice(0, 3).map(Number).map((channel) => {
        const value = channel / 255;
        return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
      });
      return 0.2126 * red + 0.7152 * green + 0.0722 * blue;
    };
    const ratio = (foreground, background) => {
      const lighter = Math.max(luminance(foreground), luminance(background));
      const darker = Math.min(luminance(foreground), luminance(background));
      return (lighter + 0.05) / (darker + 0.05);
    };
    const surface = (element) => {
      for (let node = element; node; node = node.parentElement) {
        const color = getComputedStyle(node).backgroundColor;
        if (color && !/rgba\(\d+, \d+, \d+, 0\)/.test(color) && color !== "transparent") return color;
      }
      return getComputedStyle(document.body).backgroundColor;
    };
    const note = document.querySelector("#top .cta-note");
    const press = document.querySelector("#press .press-q");
    return {
      note: ratio(getComputedStyle(note).color, surface(note)),
      press: ratio(getComputedStyle(press).color, surface(press)),
    };
  });
  expect(faintTextContrast.note).toBeGreaterThanOrEqual(4.5);
  expect(faintTextContrast.press).toBeGreaterThanOrEqual(4.5);

  await page.getByRole("button", { name: "Sign up", exact: true }).click();
  await expect(page.locator("#signinModal")).toBeVisible();
  await expect(page.getByRole("heading", { name: "Get your API key" })).toBeVisible();
  await page.locator("#signinModal [data-switch-mode]").click();
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();

  await page.getByRole("button", { name: /MetaMask/ }).click();
  await expect(page.locator("#signinError")).toContainText("MetaMask is not installed");
});

test("app sign-in flow keeps the header on Sign in", async ({ page }) => {
  // Visitors sent by another app's "Sign in with TrustedRouter" button are signing in.
  await page.goto("/pricing?next=%2Fauth%3Fclient_id%3Dexample");
  // One header button: the separate "Sign in" button and menu item are removed.
  const headerButton = page.locator(".trnav [data-action='open-signin']");
  await expect(headerButton).toHaveCount(1);
  await expect(headerButton).toHaveText("Sign in");
  await headerButton.click();
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
});

test("paid search quickstart copies runnable code and opens key creation", async ({
  context,
  page,
}) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await page.goto("/openai-compatible-llm-api");

  const sample = page.locator("#openai-first-call");
  await expect(sample).toContainText("import os");
  await expect(sample).toContainText('model="trustedrouter/cheap"');

  await page.getByRole("button", { name: "Copy OpenAI SDK", exact: true }).click();
  await expect(page.getByRole("button", { name: "Copied", exact: true })).toBeVisible();
  const copied = await page.evaluate(() => navigator.clipboard.readText());
  expect(copied).toContain("import os");
  expect(copied).toContain('model="trustedrouter/cheap"');

  await page.getByRole("button", { name: "Start building" }).first().click();
  await expect(page.locator("#signinModal")).toBeVisible();
});

test("wallet sign-in completes without email gate", async ({ page }) => {
  const address = "0x1111111111111111111111111111111111111111";
  let emailRequests = 0;

  await page.addInitScript((walletAddress) => {
    window.ethereum = {
      request: async ({ method }) => {
        if (method === "eth_requestAccounts") return [walletAddress];
        if (method === "personal_sign") return "0xsigned";
        throw new Error(`unexpected ethereum method ${method}`);
      },
    };
  }, address);

  await page.route("**/auth/wallet/email", async (route) => {
    emailRequests += 1;
    await route.fulfill({ status: 500, body: "email gate should not be reached" });
  });
  // No human_check in the challenge (Turnstile off): Cloudflare is never contacted.
  let cloudflareRequests = 0;
  await page.route("https://challenges.cloudflare.com/**", async (route) => {
    cloudflareRequests += 1;
    await route.abort();
  });
  await page.route("**/v1/auth/wallet/challenge", async (route) => {
    const body = route.request().postDataJSON();
    expect(body.address).toBe(address);
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          message: "trustedrouter.com wants you to sign in",
          nonce: "wallet-nonce",
          expires_at: "2026-05-04T00:00:00Z",
        },
      }),
    });
  });
  await page.route("**/v1/auth/wallet/verify", async (route) => {
    const body = route.request().postDataJSON();
    expect(body).toEqual({
      address,
      signature: "0xsigned",
      nonce: "wallet-nonce",
    });
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          redirect: "/console/api-keys",
          state: "active",
          email_required: false,
          workspace_id: "ws_wallet",
        },
      }),
    });
  });
  await page.route("**/provider", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "text/html",
      body: "<main><h1>Provider operations</h1></main>",
    });
  });

  await page.goto("/?reason=signin&next=%2Fprovider");
  await expect(page.locator('a[data-provider="google"]')).toHaveAttribute(
    "href",
    "/auth/google/login?next=%2Fprovider",
  );
  await page.getByRole("button", { name: /MetaMask/ }).click();

  await expect(page).toHaveURL(/\/provider$/);
  await expect(page.getByRole("heading", { name: "Provider operations" })).toBeVisible();
  expect(emailRequests).toBe(0);
  expect(cloudflareRequests).toBe(0);
});

// The local server runs with Turnstile off, so these tests stub the wallet
// challenge with the human check the control service sends under "enforce",
// and stub Cloudflare's script: nothing reaches Cloudflare. A turnstileScript
// of null blocks the script; "stall" never answers.
async function walletWithHumanCheck(page, address, turnstileScript) {
  await page.addInitScript((walletAddress) => {
    window.ethereum = {
      request: async ({ method }) => {
        if (method === "eth_requestAccounts") return [walletAddress];
        if (method === "personal_sign") {
          // When, on the page's own clock. It outlives the page, which leaves for /signed-in.
          sessionStorage.setItem("signature asked at", new Date().toISOString());
          return "0xsigned";
        }
        throw new Error(`unexpected ethereum method ${method}`);
      },
    };
  }, address);
  const scriptLoads = [];
  await page.route("https://challenges.cloudflare.com/**", async (route) => {
    scriptLoads.push(route.request().url());
    if (turnstileScript === null) await route.abort();
    else if (turnstileScript === "stall") return;
    else await route.fulfill({ status: 200, contentType: "text/javascript", body: turnstileScript });
  });
  const challengeBodies = [];
  await page.route("**/v1/auth/wallet/challenge", async (route) => {
    challengeBodies.push(route.request().postDataJSON());
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        data: {
          message: "trustedrouter.com wants you to sign in",
          nonce: "wallet-nonce",
          expires_at: "2099-01-01T00:00:00Z",
          human_check: { sitekey: "test-site-key", action: "wallet-signup" },
        },
      }),
    });
  });
  const verifyBodies = [];
  await page.route("**/v1/auth/wallet/verify", async (route) => {
    verifyBodies.push(route.request().postDataJSON());
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ data: { redirect: "/signed-in", state: "active", email_required: false, workspace_id: "ws_wallet" } }),
    });
  });
  await page.route("**/signed-in", async (route) => {
    await route.fulfill({ status: 200, contentType: "text/html", body: "<main><h1>Signed in</h1></main>" });
  });
  await page.goto("/?reason=signin");
  return { scriptLoads, challengeBodies, verifyBodies };
}

// Only the MetaMask route may touch Cloudflare. With the wallet check on (every
// challenge asks for one), a visitor who browses, opens sign-in from the header
// and from a sign-up call to action, switches modes both ways, hovers, tabs to
// or focuses the MetaMask button, and picks Google or GitHub loads no Turnstile
// script, renders no widget, gets no element
// pointing at Cloudflare and sends nothing there, even after each page's timers
// have run for a minute. Clicking MetaMask is the one thing that loads it, which
// also proves the counter below would have seen a load.
test("only choosing MetaMask contacts Cloudflare, even with the wallet check on", async ({ page }) => {
  const address = "0x7777777777777777777777777777777777777777";
  const fakeTurnstile = `
    window.turnstile = {
      render(container, options) { setTimeout(() => options.callback("test-turnstile-token"), 0); return "widget-7"; },
      remove() {},
    };`;
  // Real time keeps flowing; runFor() below also jumps each page's timers ahead.
  await page.clock.install();
  const seen = await walletWithHumanCheck(page, address, fakeTurnstile);
  for (const provider of ["google", "github"]) {
    await page.route(`**/auth/${provider}/login**`, async (route) => {
      await route.fulfill({ status: 200, contentType: "text/html", body: `<main><h1>${provider} sign-in</h1></main>` });
    });
  }
  const metamask = page.getByRole("button", { name: /MetaMask/ });
  const untouched = async (where) => {
    await page.clock.runFor(60_000);
    await page.waitForTimeout(250);
    const state = await page.evaluate(() => ({
      turnstile: typeof window.turnstile,
      elements: document.querySelectorAll('[src*="challenges.cloudflare.com"], [href*="challenges.cloudflare.com"]').length,
    }));
    expect(state, where).toEqual({ turnstile: "undefined", elements: 0 });
    expect(seen.scriptLoads, where).toEqual([]);
    expect(seen.challengeBodies, where).toEqual([]);
  };

  await expect(metamask).toBeVisible();
  await untouched("/?reason=signin");
  for (const path of ["/models", "/trust", "/docs"]) {
    await page.goto(path);
    await untouched(path);
  }
  await page.goto("/");
  await page.getByRole("banner").getByRole("button", { name: "Sign up" }).click();
  await expect(metamask).toBeVisible();
  await page.locator('[data-switch-mode="signin"]').click();
  await page.getByRole("button", { name: "Create an account" }).click();
  await metamask.hover();
  await metamask.focus();
  await page.keyboard.press("Tab");
  await page.keyboard.press("Shift+Tab");
  await expect(page.locator("#signinHumanCheck")).toBeHidden();
  await untouched("header sign-up, mode switches, MetaMask hover, focus and Tab");
  // The sign-up calls to action ("Start building") open the dialog in sign-up mode.
  await page.goto("/");
  await page.locator('#top [data-action="open-signin"][data-signin-mode="signup"]').first().click();
  await expect(metamask).toBeVisible();
  await untouched("sign-up call to action");
  for (const provider of ["google", "github"]) {
    await page.goto("/?reason=signin");
    await page.locator(`a[data-provider="${provider}"]`).click();
    await expect(page.getByRole("heading", { name: `${provider} sign-in` })).toBeVisible();
    await untouched(`${provider} sign-in`);
  }

  await page.goto("/?reason=signin");
  await metamask.click();
  await expect.poll(() => seen.scriptLoads.length).toBe(1);
  await page.clock.runFor(1_000);
  await expect(page).toHaveURL(/\/signed-in$/);
  expect(seen.scriptLoads).toEqual(["https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"]);
  expect(seen.challengeBodies).toEqual([{ address }]);
});

test("wallet sign-in sends a Turnstile token when the button asks for one", async ({ page }) => {
  const address = "0x3333333333333333333333333333333333333333";
  const fakeTurnstile = `
    window.turnstile = {
      render(box, options) {
        if (options.sitekey !== "test-site-key" || options.action !== "wallet-signup") {
          throw new Error("rendered with the wrong site key or action");
        }
        setTimeout(() => options.callback("test-turnstile-token"), 0);
        return "widget-1";
      },
      remove(id) { window.__turnstileRemoved = id; },
    };`;
  const seen = await walletWithHumanCheck(page, address, fakeTurnstile);
  expect(seen.scriptLoads).toEqual([]);
  await page.getByRole("button", { name: /MetaMask/ }).click();

  await expect(page).toHaveURL(/\/signed-in$/);
  expect(seen.scriptLoads).toEqual(["https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"]);
  // The challenge carries only the address; the token goes with the signed verify.
  expect(seen.challengeBodies).toEqual([{ address }]);
  expect(seen.verifyBodies).toEqual([
    { address, signature: "0xsigned", nonce: "wallet-nonce", turnstile_token: "test-turnstile-token" },
  ]);
});

test("a blocked Turnstile script never stops a wallet sign-in", async ({ page }) => {
  // The server checks the token only when a sign-in would create an
  // account; an existing one signs in without it.
  const address = "0x4444444444444444444444444444444444444444";
  const seen = await walletWithHumanCheck(page, address, null);
  await page.getByRole("button", { name: /MetaMask/ }).click();

  await expect(page).toHaveURL(/\/signed-in$/);
  expect(seen.scriptLoads).toHaveLength(1);
  expect(seen.verifyBodies).toEqual([{ address, signature: "0xsigned", nonce: "wallet-nonce" }]);
});

test("a failed Turnstile check sends no token", async ({ page }) => {
  const address = "0x5555555555555555555555555555555555555555";
  const failingTurnstile = `
    window.turnstile = {
      render(box, options) { setTimeout(() => options["error-callback"](), 0); return "widget-2"; },
      remove() {},
    };`;
  const seen = await walletWithHumanCheck(page, address, failingTurnstile);
  await page.getByRole("button", { name: /MetaMask/ }).click();

  await expect(page).toHaveURL(/\/signed-in$/);
  expect(seen.verifyBodies).toEqual([{ address, signature: "0xsigned", nonce: "wallet-nonce" }]);
});

test("a stalled Turnstile script holds a sign-in for at most ten seconds", async ({ page }) => {
  const address = "0x6666666666666666666666666666666666666666";
  await page.clock.install({ time: new Date("2026-01-01T00:00:00Z") });
  const seen = await walletWithHumanCheck(page, address, "stall");
  const metamask = page.getByRole("button", { name: /MetaMask/ });
  await expect(metamask).toBeVisible();
  await page.clock.pauseAt(new Date("2026-01-01T01:00:00Z"));
  await metamask.click();
  // Its wait starts with the script's request; from here only this test moves the clock.
  await expect.poll(() => seen.scriptLoads.length).toBe(1);
  // Ten seconds, and no more after them: what is left of the sign-in waits for nothing.
  await page.clock.runFor(10_000);

  await expect(page).toHaveURL(/\/signed-in$/);
  expect(await page.evaluate(() => sessionStorage.getItem("signature asked at"))).toBe("2026-01-01T01:00:10.000Z");
  expect(seen.verifyBodies).toEqual([{ address, signature: "0xsigned", nonce: "wallet-nonce" }]);
});

test("a first-time wallet is told why it cannot create an account", async ({ page }) => {
  // No route is stubbed: the local server runs with wallet sign-up closed
  // (the default) and answers the challenge itself.
  const address = "0x2222222222222222222222222222222222222222";

  await page.addInitScript((walletAddress) => {
    window.ethereum = {
      request: async ({ method }) => {
        if (method === "eth_requestAccounts") return [walletAddress];
        throw new Error(`unexpected ethereum method ${method}`);
      },
    };
  }, address);

  await page.goto("/?reason=signin");
  await page.getByRole("button", { name: /MetaMask/ }).click();

  await expect(page.locator("#signinError")).toContainText(
    "New accounts cannot be created with a wallet. Sign in with Google or GitHub.",
  );
});

test("console redirects unauthenticated users and auto-opens sign-in", async ({ page }) => {
  await page.goto("/console/api-keys");

  await expect(page).toHaveURL(/reason=signin/);
  await expect(page.locator("#signinModal")).toBeVisible();
});

test("delegated sign-in explains zero-credit onboarding", async ({ page }) => {
  const target = encodeURIComponent(
    "/auth?callback_url=https%3A%2F%2Fslopnazi.com%2Feditor&key_label=SlopNazi&limit=5&usage_limit_type=monthly&code_challenge=l9qsDumZjfytbJwJcNpcpBHIYjOpRMJbR1ZvanvB3dU&code_challenge_method=S256",
  );
  await page.goto(`/?reason=signin&next=${target}`);

  await expect(page.locator("#signinModal")).toBeVisible();
  await expect(page.locator("#signinCreditNote")).toContainText(
    "Accounts created for this app start at $0",
  );
  await expect(page.locator('a[data-provider="google"]')).toHaveAttribute(
    "href",
    /auth\/google\/login\?next=/,
  );
});

test("delegated consent exposes funding and an editable app cap", async ({ page }) => {
  await page.setExtraHTTPHeaders({ "x-trustedrouter-user": "oauth-browser@example.com" });
  await page.goto(
    "/auth?callback_url=https%3A%2F%2Fslopnazi.com%2Feditor&key_label=SlopNazi&limit=5&usage_limit_type=monthly&code_challenge=l9qsDumZjfytbJwJcNpcpBHIYjOpRMJbR1ZvanvB3dU&code_challenge_method=S256",
  );

  await expect(page.getByRole("heading", { name: "Authorize SlopNazi" })).toBeVisible();
  await expect(page.getByText("$0.00 available")).toBeVisible();
  await expect(page.getByText("This account starts at $0")).toBeVisible();
  await expect(page.getByRole("radio", { name: "$20" })).toBeChecked();
  await expect(page.getByLabel("Maximum spend (USD)")).toHaveValue("5");
  await expect(page.getByLabel("Limit resets")).toHaveValue("monthly");
  await expect(page.getByRole("button", { name: "Authorize SlopNazi" })).toBeVisible();
  await expect(page.getByText("card is saved", { exact: false })).toBeVisible();
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(2);
});

test("homepage and console redirect are usable on mobile width", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");

  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Encrypt all your AI chats");
  let overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(2);

  await page.goto("/docs/video");
  await expect(page.getByRole("heading", { name: "Video Generation API" })).toBeVisible();
  overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(2);
});

test("prompt caching guide and public 404 remain useful on mobile", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/docs/prompt-caching");

  await expect(page.getByRole("heading", { name: "Prompt Caching For Lower LLM Costs" })).toBeVisible();
  await expect(page.getByText("Reuse long prompt prefixes.")).toBeVisible();
  let overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(2);

  const response = await page.goto("/missing-public-page");
  expect(response.status()).toBe(404);
  await expect(page.getByRole("heading", { name: "Page Not Found" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Open documentation" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Browse models" })).toBeVisible();
  await expect(page.getByRole("link", { name: "View status" })).toBeVisible();
  await expect(page.locator('meta[name="robots"]')).toHaveAttribute("content", "noindex,follow");
  overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(2);
});

test("Charter design remains shared and responsive across public surfaces", async ({ page }) => {
  for (const path of ["/", "/models", "/security", "/status", "/blog"]) {
    await page.goto(path);
    await expect(page.locator(".trnav .brand-link").first()).toBeVisible();
    const theme = await page.evaluate(() => {
      const body = getComputedStyle(document.body);
      const heading = document.querySelector("h1");
      return {
        bodyFont: body.fontFamily,
        background: body.backgroundColor,
        headingFont: heading ? getComputedStyle(heading).fontFamily : "",
        overflow: document.documentElement.scrollWidth - window.innerWidth,
      };
    });
    expect(theme.bodyFont).toContain("ABC Pelikan");
    expect(theme.headingFont).toContain("ABC Pelikan");
    expect(theme.background).toBe("rgb(250, 248, 244)");
    expect(theme.overflow).toBeLessThanOrEqual(2);
  }
});

test("homepage exposes confidentiality, free-start, migration and open-source claims", async ({ page }) => {
  await page.goto("/");

  await expect(page.locator("#top .hero .sub")).toContainText("confidentially");
  await expect(page.locator("#top .cta-note")).toContainText("No card required");
  await expect(page.locator("#verify")).toContainText("Three clouds, visible fallback");
  const migrate = page.locator("#migrate");
  await expect(migrate.getByRole("heading", { level: 2 })).toContainText("base_url");
  await expect(migrate).toContainText('base_url="https://api.openai.com/v1"');
  await expect(migrate).toContainText('base_url="https://api.trustedrouter.com/v1"');
  await expect(
    page.locator('a[href="https://github.com/Lore-Hex/trusted-router-py"]').first(),
  ).toBeVisible();
  await expect(
    page.locator('a[href="https://github.com/Lore-Hex/trusted-router-js"]').first(),
  ).toBeVisible();
});

test("homepage press section leads with VentureBeat and links every story", async ({ page }) => {
  await page.goto("/");

  const press = page.locator("#press");
  await expect(press).not.toContainText("Our catalog:");
  await expect(press).toBeVisible();
  await expect(press.getByRole("heading", { name: "In the press" })).toBeVisible();
  await expect(press.getByRole("link", { name: "Read the story" })).toHaveAttribute(
    "href",
    /^https:\/\/venturebeat\.com\//,
  );
  for (const href of [
    "https://www.bloomberg.com/news/newsletters/2026-11-26/trustedrouter-aims-to-give-companies-greater-privacy-with-ai",
    "https://semafor.com/article/10/16/2026/openrouter-challenger-closes-seed-round",
    "https://www.theinformation.com/newsletters/the-briefing/anthropic-miss-peak-ipo-moment/",
  ]) {
    await expect(press.locator(`a[href="${href}"]`)).toBeVisible();
  }
  for (const link of await press.locator("a").all()) {
    await expect(link).toHaveAttribute("target", "_blank");
    await expect(link).toHaveAttribute("rel", "noopener");
  }
  await expect(page.locator("#customers .press")).toHaveCount(0);
});

test("local trust page links the public source repositories and release files", async ({ page }) => {
  await page.goto("/trust");

  await expect(page.getByRole("paragraph").filter({ hasText: "api.trustedrouter.com is the prompt path" })).toBeVisible();
  for (const repo of [
    "Lore-Hex/quill-router",
    "Lore-Hex/quill-cloud-proxy",
    "Lore-Hex/quill-cloud-infra",
    "Lore-Hex/trusted-router-py",
    "Lore-Hex/trusted-router-js",
  ]) {
    await expect(page.getByRole("link", { name: repo }).first()).toBeVisible();
  }
  // Lore-Hex/quill is private, so a link to it is a 404 for every visitor.
  // The two links this page had to it are gone.
  for (const name of ["Quill repo", "Lore-Hex/quill"]) {
    await expect(page.getByRole("link", { name, exact: true })).toHaveCount(0);
  }
  await expect(page.getByRole("link", { name: "gcp-release.json" }).first()).toBeVisible();
  await expect(page.getByRole("link", { name: "image-digest-gcp.txt" })).toBeVisible();
});

test("synth local demo streams raw thinking and completes", async ({ page }) => {
  await page.goto("/synth?demo=1");

  await expect(page.locator("[data-fusion-synthesis-prompt]")).toBeHidden();
  await page.getByText("Advanced settings").click();
  await expect(page.locator("[data-fusion-synthesis-prompt]")).toBeVisible();
  await page.locator("[data-fusion-prompt]").fill("Compare two router designs.");
  await page.locator("[data-fusion-synthesis-prompt]").fill("Return a crisp recommendation.");
  await expect(page.locator("[data-fusion-code]")).toContainText('"synthesis_prompt": "Return a crisp recommendation."');
  await page.getByRole("button", { name: "Run Synth" }).click();

  await expect(page.locator("[data-result-title]")).toContainText("Completed");
  await expect(page.locator("[data-fusion-answer]")).toContainText("Demo Synth answer.");
  await expect(page.locator("[data-fusion-details]")).toBeVisible();
  await expect(page.locator("[data-fusion-details]")).toContainText("Panel raw thinking and output");
  await expect(page.locator("[data-fusion-details]")).toContainText("Judge raw thinking and output");
  await expect(page.locator("[data-fusion-details]")).toContainText("Final synthesizer raw thinking and output");
  await expect(page.locator("[data-fusion-details]")).toContainText("Demo raw thinking from");
});

test("synth preserves streamed thinking when final visible answer is empty", async ({ page }) => {
  await page.goto("/synth?demo=1&demo_empty=1");

  await page.locator("[data-fusion-prompt]").fill("Run a regression that returns no final visible content.");
  await page.getByRole("button", { name: "Run Synth" }).click();

  await expect(page.locator("[data-result-title]")).toContainText("Needs review");
  await expect(page.locator("[data-fusion-error]")).toContainText("Synth returned an empty final answer.");
  await expect(page.locator("[data-fusion-answer]")).toContainText("Raw panel, judge, and synthesizer traces are preserved below.");
  await expect(page.locator("[data-fusion-details]")).toBeVisible();
  await expect(page.locator("[data-fusion-details]")).toContainText("Panel raw thinking and output");
  await expect(page.locator("[data-fusion-details]")).toContainText("Judge raw thinking and output");
  await expect(page.locator("[data-fusion-details]")).toContainText("Final synthesizer raw thinking and output");
  await expect(page.locator("[data-fusion-details]")).toContainText("Final synthesizer demo thinking.");
});

test("model picker copies the edited agent prompt and has a local clipboard fallback", async ({ page }) => {
  await page.addInitScript(() => Object.defineProperty(navigator, "clipboard", {
    value: { writeText: async (value) => {
      if (window.denyCopy) throw new Error("denied");
      window.copied = value;
    } },
  }));
  await page.goto("/choose");
  const field = page.getByRole("textbox", { name: "Agent prompt" });
  const copy = page.locator("#picker-copy");
  await expect(page.getByRole("link", { name: /Browse all models/ }).first()).toHaveAttribute("href", "/models");
  await expect(copy).toBeVisible();
  const original = await field.inputValue();
  expect(original).toContain("trustedrouter.com/choose");
  expect(original).toContain("50% more");
  expect(original).toContain("30% slower");
  expect(original).toContain("representative tests using non-sensitive examples");
  expect(original).toContain("Include Confidential and Trusted options");
  expect(original).toContain("DeepSeek V4.1 Flash 1214");
  expect(original).toContain("trustedrouter.com/leaderboard");
  expect(original).not.toMatch(/peanut|walnut/i);
  expect(original.split("\n\n").at(-1)).toContain("Make a PDF report I can share with my boss and coworkers");
  await expect(page.getByRole("link", { name: "View sample recommendations (PDF)" }))
    .toHaveAttribute("href", "/static/NYTE-TrustedRouter-Model-Review.pdf");
  await field.fill("  ");
  await expect(copy).toBeDisabled();
  const edited = original.replace("50%", "10%") + "\nFocus on summarization.";
  await field.fill(edited);
  await copy.click();
  await expect(page.locator("#picker-copy-status")).toHaveText("Copied.");
  expect(await page.evaluate(() => window.copied)).toBe(edited);
  await page.evaluate(() => { window.denyCopy = true; });
  await page.setViewportSize({ width: 360, height: 840 });
  await field.fill("My own prompt");
  await copy.click();
  await expect(page.locator("#picker-copy-status")).toContainText("Prompt selected");
  await expect(field).toBeFocused();
  expect(await field.evaluate((el) => el.value.slice(el.selectionStart, el.selectionEnd))).toBe("My own prompt");
  expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1);
});

test("model picker plots client tests at the bottom without inventing speed or recommending them", async ({ page }) => {
  await page.route("**/choose/catalog.json", async (route) => {
    const payload = await (await route.fetch()).json();
    const baseline = payload.models[0];
    const tests = ["peanut", "walnut"].map((name, i) => ({
      ...baseline, id: "hixtube/" + name, name: "Hixtube " + name, client_test_only: true, quality: null,
      endpoints: [{
        ...baseline.endpoints[0], provider: "hixtube", provider_name: "Hixtube",
        performance: { p50_ttft_ms: 100 + i, estimated_ttlt_ms: null },
      }],
    }));
    payload.models = [baseline, ...tests];
    for (const model of tests) payload.picker_grades[model.id] = 1;
    await route.fulfill({ json: payload });
  });
  await page.goto("/static/choose-app.html");
  const points = page.locator('#triangle [data-model-id^="hixtube/"]');
  await expect(page.locator("#loadState")).toContainText("comparable models");
  await expect(points).toHaveCount(2);
  expect((await points.locator(".model-caption").allTextContents()).sort()).toEqual(["peanut", "walnut"]);
  await expect(page.locator('#triangle [data-model-id^="hixtube/"][data-value]')).toHaveCount(0);
  await expect(page.locator('#routeRows button[title^="hixtube/"]')).toHaveCount(0);
  for (const point of await points.all()) {
    expect(await point.evaluate((el) => el.transform.baseVal[0].matrix.f)).toBeGreaterThan(720);
    await expect(point).toHaveAttribute("aria-label", /lowest assumed.*Task time unavailable/);
  }
  await page.locator('#triangle [data-model-id="hixtube/peanut"] circle').last().click();
  await expect(page.locator(".model-id").first()).toHaveText("hixtube/peanut");
  await expect(points).toHaveCount(2);
  await page.getByRole("button", { name: /Quick/ }).click();
  await expect(points).toHaveCount(0);
  await page.getByRole("button", { name: /Any/ }).click();
  await page.getByRole("button", { name: /First token/ }).click();
  await expect(points).toHaveCount(2);
  await expect(page.locator(".model-id")).toHaveCount(1);
  await expect(page.locator(".model-id")).not.toContainText("hixtube/");
  await page.locator('#routeRows button[title="hixtube/walnut"]').click();
  await expect(page.locator(".model-id").first()).toHaveText("hixtube/walnut");
  await expect(page.locator(".tier-label").first()).toContainText("Client test only");
  await page.getByRole("button", { name: /Balanced/ }).click();
  await expect(points).toHaveCount(0);
  await expect(page.locator(".model-id")).not.toContainText("hixtube/");
});

test("model picker applies privacy to exact provider routes", async ({ page }) => {
  await page.goto("/choose");
  const picker = page.frameLocator("#tr-choose-frame");

  await expect(picker.locator("#loadState")).toContainText("comparable models");
  await expect(picker.locator("#providerCount")).not.toHaveText("...");
  await expect(picker.locator(".route-recommendation")).toContainText("Confidential or Trusted");
  await picker.getByRole("button", { name: /All tiers/ }).click();
  await picker.getByRole("button", { name: /Any/ }).click();
  await picker.locator("#privacy").selectOption("3");

  await expect(picker.locator(".model-card").first()).toBeVisible();
  await expect(picker.locator(".route-recommendation code").first()).toHaveText(
    "trustedrouter/confidential",
  );
  await expect(picker.locator(".model-card", { hasText: "DeepSeek V4 Pro" })).toHaveCount(0);
  const routeLabels = await picker.locator(".provider-route").allTextContents();
  expect(routeLabels.length).toBeGreaterThan(0);
  expect(routeLabels.every((label) => /· (Confidential|Trusted)$/.test(label))).toBe(true);

  await picker.locator("#privacy").selectOption("4");
  await expect(picker.locator(".route-recommendation code").first()).toHaveText(
    "trustedrouter/trusted",
  );
  const trustedRouteLabels = await picker.locator(".provider-route").allTextContents();
  expect(trustedRouteLabels.length).toBeGreaterThan(0);
  expect(trustedRouteLabels.every((label) =>
    /^(Tinfoil|Privatemode|Maple) · Trusted$/.test(label),
  )).toBe(true);

  await picker.locator("#privacy").selectOption("2");
  await expect(picker.locator(".route-recommendation code")).toHaveText([
    "trustedrouter/confidential", "trustedrouter/trusted",
  ]);
  await expect(picker.locator("#privacyNote")).toContainText("Provider policy filter");
  const zdrRouteLabels = await picker.locator(".provider-route").allTextContents();
  expect(zdrRouteLabels.every((label) => !label.endsWith("· Open"))).toBe(true);
});

test("model picker shows each provider once with the quoted offer's privacy, not the sibling offer's", async ({ page }) => {
  await page.route("**/choose/catalog.json", async (route) => {
    const payload = await (await route.fetch()).json();
    const model = payload.models[0];
    const base = model.endpoints[0];
    const offer = (usage, tier, time) => ({
      ...base, provider: "example", provider_name: "Example", usage_type: usage,
      privacy_tier: tier, confidential_compute: tier >= 3, e2ee: tier >= 3, zero_data_retention: tier >= 2,
      performance: { p50_ttft_ms: time, estimated_ttlt_ms: time * 10 },
    });
    model.endpoints = [offer("Credits", 3, 500), offer("BYOK", 0, 100)];
    payload.models = [model];
    await route.fulfill({ json: payload });
  });
  await page.goto("/static/choose-app.html");
  const providers = page.locator(".provider-route");
  await expect(providers).toHaveText(["Example · Open"]);
  await expect(page.locator(".privacy-badge")).toHaveCount(0);
  await page.locator("#routeRows button").click();
  await expect(page.locator("#tooltip")).toContainText("Open");
  await expect(page.locator("body")).not.toContainText(/\b(BYOK|Credits)\b/);
  await page.locator("#privacy").selectOption("3");
  await expect(providers).toHaveText(["Example · Confidential"]);
  await expect(page.locator(".route-latency")).toContainText("500 ms TTFT");
  await expect(page.locator(".privacy-badge")).toHaveText("Confidential");
  await expect(page.locator("body")).not.toContainText(/\b(BYOK|Credits)\b/);
});

test("model picker separates first token from task time and respects route filters", async ({ page }) => {
  await page.route("**/choose/catalog.json", async (route) => {
    const payload = await (await route.fetch()).json();
    const model = payload.models[0];
    const base = model.endpoints[0];
    const endpoint = (provider, first, full, zdr = true) => ({
      ...base, provider, provider_name: provider, zero_data_retention: zdr,
      privacy_tier: zdr ? 2 : 0,
      performance: { p50_ttft_ms: first, estimated_ttlt_ms: full },
    });
    model.endpoints = [
      endpoint("FastStart", 100, 25000),
      endpoint("FastFinish", 1200, 8000),
      endpoint("NoData", null, null),
      endpoint("Ineligible", 50, 3000, false),
    ];
    payload.models = [model];
    await route.fulfill({ json: payload });
  });
  await page.goto("/static/choose-app.html");
  await page.locator("#privacy").selectOption("2");
  await page.getByRole("button", { name: /Quick/ }).click();
  const metric = page.locator(".model-card .route-latency").first();
  await expect(metric).toHaveText("~8.0 s TTLT (1K) · 1200 ms TTFT via FastFinish");
  await expect(page.locator(".model-card .provider-route")).toHaveCount(1);
  await page.getByRole("button", { name: /First token/ }).click();
  await expect(metric).toHaveText("100 ms TTFT · ~25.0 s TTLT (1K) via FastStart");
  await expect(page.locator(".model-card .provider-route")).toHaveCount(1);
  await page.getByRole("button", { name: /Any/ }).click();
  await expect(page.locator(".model-card .provider-route")).toHaveCount(3);
  await expect(page.locator(".model-card")).not.toContainText("Ineligible");
  await expect(page.locator('a[href*="aiiq.org"]')).toHaveCount(0);
});

test("model picker leaves ungraded models out without inventing tiers", async ({ page }) => {
  await page.route("**/choose/catalog.json", async (route) => {
    const payload = await (await route.fetch()).json();
    const base = payload.models[0];
    const measured = (name, first, full) => ({
      ...base, id: name, name, quality: null,
      endpoints: [{
        ...base.endpoints[0],
        prompt_price_microdollars_per_million_tokens: 1_000_000,
        completion_price_microdollars_per_million_tokens: 1_000_000,
        performance: { p50_ttft_ms: first, estimated_ttlt_ms: full },
      }],
    });
    payload.models = [measured("Starts first", 100, 40000), measured("Ends first", 700, 6000)];
    payload.models[0].endpoints.push({ ...payload.models[0].endpoints[0], usage_type: "BYOK" });
    payload.decisions = [{ id: "unknown", decision_ms: 80, usd_per_1k_decisions: 0.1, timing_scope: "client" }];
    await route.fulfill({ json: payload });
  });
  await page.goto("/static/choose-app.html");
  await expect(page.locator("#resultsTitle")).toHaveText("No comparable model meets every requirement");
  await expect(page.locator("#catalogCoverage")).toHaveText("Catalog: 2 timed routes across 2 chat models");
  await expect(page.locator("#triangle [data-model-id], #triangle [data-decision-id]")).toHaveCount(0);
  await expect(page.locator("#modelResults")).toContainText("No route is silently substituted");
  const rows = page.locator("#routeRows tr");
  await expect(rows).toHaveCount(0);
  await page.getByRole("button", { name: /First token/ }).click();
  await expect(page.locator("#triangle [data-model-id]")).toHaveCount(0);
  await page.getByRole("button", { name: /SOTA only/ }).click();
  await expect(page.locator(".model-card")).toHaveCount(0);
  await expect(page.locator("#routeComparison")).toBeHidden();
  await expect(page.locator("#compareLink")).toBeHidden();
  await expect(rows).toHaveCount(0);
});

test("model picker compares every timed model and only highlights same-route value", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route("**/choose/catalog.json", async (route) => {
    const payload = await (await route.fetch()).json();
    const base = payload.models[0];
    const endpoint = (provider, price, full, extra = {}) => ({
      ...base.endpoints[0], provider, provider_name: provider, privacy_tier: 2,
      usage_type: "Credits", zero_data_retention: true,
      prompt_price_microdollars_per_million_tokens: price,
      completion_price_microdollars_per_million_tokens: price,
      performance: { p50_ttft_ms: 650, estimated_ttlt_ms: full },
      ...extra,
    });
    const model = (id, ...endpoints) => ({ ...base, id, name: id, quality: { tier: "professional", score: 2 }, endpoints });
    payload.models = [
      ...Array.from({ length: 11 }, (_, i) => model(`quick-${i}`, endpoint("Quick", 50_000, 3000 + i * 300))),
      model("exact-limit", endpoint("Quick", 300_000, 10000)),
      model("split", endpoint("Slow", 10_000, 25000), endpoint("Expensive", 1_000_000, 2000)),
      model("boundary", endpoint("Premium", 2_000_000, 1000),
        endpoint("Value", 150_000, 10000, { completion_price_microdollars_per_million_tokens: 350_000 })),
      model("byok", endpoint("Own key", 0, 1000, { usage_type: "BYOK" })),
      model("limited", endpoint("Open", 100_000, 1500, { privacy_tier: 0, zero_data_retention: false })),
      model("first-only", endpoint("Start", 10_000, null, { performance: { p50_ttft_ms: 500 } })),
    ];
    await route.fulfill({ json: payload });
  });
  await page.goto("/static/choose-app.html");
  const dots = page.locator("#triangle [data-model-id]");
  const diamonds = page.locator("#triangle [data-value]");
  await expect(page.locator("#compareLink")).toContainText("16 timed models");
  await page.locator("#compareLink").click();
  await expect(dots).toHaveCount(16);
  await expect(page.locator("#routeRows tr")).toHaveCount(16);
  await expect(diamonds).toHaveCount(13);
  await expect(page.locator('#triangle [data-model-id="exact-limit"]')).toHaveAttribute("data-value");
  await expect(page.locator('#triangle [data-model-id="boundary"]')).not.toHaveAttribute("data-value");
  await expect(diamonds.first()).toHaveAttribute("aria-label", /B: Professional/);
  const split = page.locator('#triangle [data-model-id="split"]');
  await expect(split).not.toHaveAttribute("data-value");
  await expect(page.locator('#triangle [data-model-id="byok"]')).not.toHaveAttribute("data-value");
  await split.locator("circle").last().click();
  const tooltip = page.locator("#tooltip");
  await expect(tooltip).toHaveClass(/visible/);
  await expect(tooltip).toContainText("~2.0 s TTLT (1K) · 650 ms TTFT via Expensive");
  await expect(tooltip).toContainText("$1/M blended");
  await expect(page.locator(".model-card.top .privacy-badge")).toHaveCount(0);
  await page.locator('#routeRows button[title="boundary"]').press("Enter");
  await expect(page.locator("#routeRows tr.active")).toContainText("boundary");
  await expect(tooltip).toContainText("~1.0 s TTLT (1K) · 650 ms TTFT via Premium");
  await expect(tooltip).toContainText("$2/M blended");
  await page.locator("#privacy").selectOption("2");
  await expect(dots).toHaveCount(15);
  await expect(page.locator("#routeRows")).not.toContainText("limited");
  await expect(page.locator('#triangle [data-model-id="limited"]')).toHaveCount(0);
  await page.getByRole("button", { name: /First token/ }).click();
  await expect(dots).toHaveCount(16);
  await expect(diamonds).toHaveCount(1);
  await expect(diamonds).toHaveAttribute("data-model-id", "first-only");
  await page.locator("#speedSegments").getByRole("button", { name: /Quick/ }).click();
  await expect(dots).toHaveCount(1);
  await expect(page.locator("#routeRows tr")).toHaveCount(1);
});

test("model picker spreads real tiers across the triangle and keeps unknown tiers separate", async ({ page }) => {
  await page.route("**/choose/catalog.json", async (route) => {
    const payload = await (await route.fetch()).json();
    // Freeze the whole chart: live overlays and ranks also compete for label space.
    payload.decisions = [];
    payload.fusion_task = null;
    payload.picker_highlights = [];
    payload.picker_eci = {};
    payload.picker_grades = { "openai/gpt-6.1-sol": 3 };
    const base = payload.models[0];
    payload.models = ["efficient", "professional", "advanced", "frontier", "other", "openai/gpt-6.1-sol", "openai/gpt-6.1-sol-finetune"].map((id, i) => ({
      ...base, id, name: id, quality: i >= 4 ? null : { tier: id, score: i + 1 },
      endpoints: [{
        ...base.endpoints[0], zero_data_retention: i !== 4,
        prompt_price_microdollars_per_million_tokens: 1_000_000,
        completion_price_microdollars_per_million_tokens: 1_000_000,
        performance: { p50_ttft_ms: 280, estimated_ttlt_ms: 5000 },
      }],
    }));
    await route.fulfill({ json: payload });
  });
  await page.goto("/static/choose-app.html");
  const dots = page.locator('#triangle [data-class="tier"]');
  await expect(dots).toHaveCount(5);
  await expect(page.locator('#triangle [data-model-id="openai/gpt-6.1-sol"]')).toHaveAttribute("aria-label", /gpt-6.1-sol, A: Advanced/);
  await expect(page.locator(".legend")).not.toContainText("Estimate");
  await expect(page.locator('#triangle [data-class="unknown"]')).toHaveCount(0);
  const heights = await dots.evaluateAll((nodes) => Object.fromEntries(nodes.map((el) =>
    [el.dataset.modelId, el.transform.baseVal.getItem(0).matrix.f])));
  expect(heights.frontier).toBeLessThan(heights.advanced);
  expect(heights.advanced).toBeLessThan(heights.professional);
  expect(heights.professional).toBeLessThan(heights.efficient);
  expect(heights.efficient - heights.frontier).toBeGreaterThan(400);
  await expect(dots.locator(".model-caption")).toHaveCount(5);
  const rows = page.locator("#routeRows tr");
  await expect(rows).toHaveCount(5);
  await expect(rows.filter({ hasText: "C: Efficient" })).toHaveCount(1);
  await expect(rows.filter({ hasText: "Unranked" })).toHaveCount(0);
  await page.locator("#privacy").selectOption("2");
  await expect(rows).toHaveCount(5);
  await expect(rows.filter({ hasText: "finetune" })).toHaveCount(0);
  await expect(dots).toHaveCount(5);
  await page.locator("#qualitySegments").getByRole("button", { name: /Advanced/ }).click();
  await expect(rows).toHaveCount(3);
  await expect(rows.filter({ hasText: "A: Advanced" })).toHaveCount(2);
  await expect(rows.filter({ hasText: "AAA: SOTA" })).toHaveCount(1);
  await expect(page.locator('#triangle [data-class="estimated"]')).toHaveCount(0);
  await expect(page.locator('#triangle [data-class="unknown"]')).toHaveCount(0);
});

test("model picker follows the closest rendered dot, including after collision spacing", async ({ page }) => {
  await page.route("**/choose/catalog.json", async (route) => {
    const payload = await (await route.fetch()).json();
    payload.decisions = [];
    payload.fusion_task = null;
    const base = payload.models[0];
    // Same price and timing: a weighted score would always recommend the frontier model.
    payload.models = ["frontier", "one", "two", "three"].map((id, i) => ({
      ...base, id, name: id,
      quality: i ? { tier: "professional", score: 2 } : { tier: "frontier", score: 4 },
      endpoints: [{
        ...base.endpoints[0], zero_data_retention: id !== "two",
        performance: { p50_ttft_ms: 100, estimated_ttlt_ms: 2000 },
      }],
    }));
    await route.fulfill({ json: payload });
  });
  await page.goto("/static/choose-app.html");
  const chart = page.locator("#triangle");
  const top = page.locator(".model-card.top .model-id");
  await expect(top).toHaveText("frontier");
  await chart.scrollIntoViewIfNeeded();
  const positions = () => chart.locator("[data-model-id]").evaluateAll((nodes) =>
    Object.fromEntries(nodes.map((node) => {
      const { e, f } = node.getScreenCTM();
      return [node.dataset.modelId, { x: e, y: f }];
    })));
  const dots = await positions();
  const scale = await chart.evaluate((svg) => svg.getScreenCTM().a);
  // Outside the hit targets, on the blank side of the lowest dot.
  const [nearest, point] = Object.entries(dots).sort((a, b) => b[1].y - a[1].y)[0];
  await page.mouse.click(point.x, point.y + 32 * scale);
  await expect(top).toHaveText(nearest);
  await expect(page.locator("#timingList .timing-name").first()).toHaveText(nearest);
  await expect(page.locator(".model-card.top .tier-label")).toHaveText("B: Professional");
  await page.mouse.move(dots.one.x, dots.one.y);
  await page.mouse.down();
  await expect(top).toHaveText("one");
  await page.mouse.move(dots.two.x, dots.two.y, { steps: 4 });
  await page.mouse.up();
  await expect(top).toHaveText("two");
  expect(await positions()).toEqual(dots);
  await chart.press("ArrowUp");
  const closest = await chart.evaluate((svg) => {
    const { e: x, f: y } = svg.lastElementChild.firstElementChild.getScreenCTM();
    const distance = (node) => Math.hypot(node.getScreenCTM().e - x, node.getScreenCTM().f - y);
    return [...svg.querySelectorAll("[data-model-id]")].sort((a, b) => distance(a) - distance(b))[0].dataset.modelId;
  });
  await expect(top).toHaveText(closest);
  await page.locator("#privacy").selectOption("2");
  await expect(chart.locator('[data-model-id="two"]')).toHaveCount(0);
  await expect(top).not.toHaveText("two");
});

test("model picker shortlists graded highlights, searches the full list and follows curved edges", async ({ page }) => {
  await page.route("**/choose/catalog.json", async (route) => {
    const payload = await (await route.fetch()).json();
    const base = payload.models[0];
    payload.decisions = [];
    payload.picker_highlights = ["model-38", "model-42"];
    payload.picker_eci = { "model-42": 160 };
    payload.models = Array.from({ length: 150 }, (_, i) => ({
      ...base, id: "model-" + i, name: "Example " + i,
      quality: i < 90 ? { tier: "professional", score: 2 } : null,
      endpoints: [{
        ...base.endpoints[0],
        prompt_price_microdollars_per_million_tokens: 500000 + i,
        completion_price_microdollars_per_million_tokens: 500000 + i,
        performance: { p50_ttft_ms: 100, estimated_ttlt_ms: 1000 + 100 * i },
      }],
    }));
    await route.fulfill({ json: payload });
  });
  await page.goto("/static/choose-app.html");
  const chart = page.locator("#triangle");
  await expect(page.locator("#routeRows tr")).toHaveCount(90);
  await expect(chart.locator("[data-model-id]")).toHaveCount(3);
  await expect(chart.locator('[data-model-id="model-38"]')).toHaveCount(1);
  const point = chart.locator('[data-model-id="model-42"]');
  await point.locator("circle").last().hover();
  await expect(page.locator("#tooltip")).toContainText("Epoch ECI 160");
  await page.locator("#routeSearch").fill("model-67");
  await expect(page.locator("#routeRows tr:visible")).toHaveCount(1);
  await page.locator("#routeRows tr:visible button").click();
  await expect(chart.locator('[data-model-id="model-67"]')).toHaveCount(1);
  await expect(page.locator("#tooltip")).toContainText("model-67");
  await expect(page.locator(".model-card.top .model-id")).toHaveText("model-67");
  await page.locator("#routeSearch").fill("model-120");
  await expect(page.locator("#routeEmpty")).toBeVisible();
  await chart.scrollIntoViewIfNeeded();
  const rect = await chart.boundingBox();
  // Midpoint of the curved bottom edge is below the original straight baseline.
  await page.mouse.click(rect.x + rect.width / 2, rect.y + rect.height * 839 / 940);
  await expect(page.locator("#qualityWeight")).toHaveText("0");
  await expect(page.locator("#costWeight")).toHaveText("50");
  await expect(page.locator("#speedWeight")).toHaveText("50");
  await chart.press("ArrowDown");
  await expect(page.locator("#qualityWeight")).toHaveText("33");
});

test("model picker plots full-answer time without collapsing unknowns into low cost", async ({ page }) => {
  await page.route("**/choose/catalog.json", async (route) => {
    const payload = await (await route.fetch()).json();
    const base = payload.models[0];
    const model = (id, first, full) => ({
      ...base, id, name: id, quality: { tier: "professional", score: 2 },
      endpoints: [{
        ...base.endpoints[0],
        performance: { p50_ttft_ms: first, estimated_ttlt_ms: full },
      }],
    });
    payload.models = [
      model("slow-finish", 50, 20000),
      model("fast-finish", 1100, 5000),
      ...Array.from({ length: 30 }, (_, i) => model(`untimed-${i}`, 100 + i, null)),
    ];
    await route.fulfill({ json: payload });
  });
  await page.goto("/static/choose-app.html");
  const points = page.locator("#triangle [data-model-id]");
  await expect(points).toHaveCount(2);
  await expect(page.locator("#chartSummary")).toHaveText("2 graded chat models plotted");
  await expect(page.locator("#chartSummary")).toHaveAttribute("title", "30 without TTLT");
  await expect(page.locator("#catalogCoverage")).toContainText("2 timed routes across 2 chat models");
  const vertices = page.locator("#triangle > text");
  await expect(vertices).toHaveText(["Intelligence", "Low cost", "Speed"]);
  await expect(page.locator("#chartTitle")).toHaveText("Intelligence, cost & speed");
  const x = (id) => page.locator(`[data-model-id="${id}"]`).evaluate((node) =>
    node.transform.baseVal.getItem(0).matrix.e);
  expect(await x("fast-finish")).toBeGreaterThan(await x("slow-finish"));
  await expect(page.locator(".timing-value")).toHaveText(["~5.0 s", "~20.0 s", "Unknown"]);
  await expect(page.locator(".timing-bar").first()).toHaveAttribute("style", /width: 25%/);
  await page.getByRole("button", { name: /interactive support chat/ }).click();
  await expect(page.getByRole("button", { name: /Full answer/ })).toHaveAttribute("aria-pressed", "true");
  await expect(points).toHaveCount(1);
  await expect(points).toHaveAttribute("data-model-id", "fast-finish");
  await page.getByRole("button", { name: /First token/ }).click();
  await expect(vertices).toHaveText(["Intelligence", "Low cost", "First token"]);
  await expect(page.locator("#chartTitle")).toHaveText("Intelligence, cost & speed");
  await expect(page.locator("#catalogCoverage")).toContainText("32 timed routes across 32 chat models");
  await expect(points).toHaveCount(31);
  await expect(page.locator(".timing-value").first()).toHaveText("50 ms");
  await page.getByRole("button", { name: /Full answer/ }).click();
  await expect(vertices.last()).toHaveText("Speed");
  await expect(points).toHaveAttribute("data-model-id", "fast-finish");
});

test("model picker blends measured speed without silently joining filtered routes", async ({ page }) => {
  await page.route("**/choose/catalog.json", async (route) => {
    const payload = await (await route.fetch()).json();
    const base = payload.models[0];
    const offer = (provider, first, full, zdr = true) => ({
      ...base.endpoints[0], provider, provider_name: provider, zero_data_retention: zdr,
      privacy_tier: zdr ? 2 : 0, performance: { p50_ttft_ms: first, estimated_ttlt_ms: full },
      prompt_price_microdollars_per_million_tokens: 1_000_000,
      completion_price_microdollars_per_million_tokens: 1_000_000,
    });
    const model = (id, ...endpoints) => ({ ...base, id, name: id, quality: { tier: "professional", score: 2 }, endpoints });
    payload.models = [
      model("two", offer("Instant", 50, null), offer("Steady", 1600, 5000), offer("Filtered", 5, 200, false)),
      model("early", offer("Fast", 80, 32000)),
      model("finish-only", offer("Late", null, 24000)),
    ];
    await route.fulfill({ json: payload });
  });
  await page.goto("/static/choose-app.html");
  await page.locator("#privacy").selectOption("2");
  const top = page.locator(".model-card.top .model-id");
  const rows = page.locator("#routeRows");
  const slider = page.locator("#weight");
  await expect(slider).toHaveValue("60");
  await expect(top).toHaveText("two");
  await expect(slider).toBeHidden();
  await expect(page.locator("#same")).toHaveCount(0);
  await expect(rows).not.toContainText("Filtered");
  await expect(rows).toContainText("TTLT only");
  await expect(rows).not.toContainText("Instant");
  await expect(rows).toContainText("1600 ms TTFT");
  await expect(page.locator(".model-card.top .route-latency")).toHaveText("~5.0 s TTLT (1K) · 1600 ms TTFT via Steady");
  await expect(page.locator(".model-card.top .model-metrics")).toContainText("in via Steady");
  await page.getByText("Advanced", { exact: true }).click();
  await expect(slider).toBeVisible();
  await slider.fill("10");
  await expect(top).toHaveText("early");
  await slider.fill("100");
  await expect(top).toHaveText("two");
  await expect(rows).toContainText("finish-only");
  await slider.fill("0");
  await expect(page.locator("#triangle > text").last()).toHaveText("First token");
  await expect(rows).toContainText("Instant");
  await expect(rows).not.toContainText("finish-only");
});

test("model picker keeps latest Fusion task samples separate from chat and filters", async ({ page }) => {
  await page.goto("/static/choose-app.html");
  const markers = page.locator("#triangle [data-fusion-id]");
  await expect(markers).toHaveCount(3);
  expect(await markers.evaluateAll((nodes) => nodes.map((n) => n.dataset.fusionId).sort())).toEqual([
    "trustedrouter/liberty-4.1", "trustedrouter/prometheus-4.0", "trustedrouter/zeus-3.0",
  ]);
  const rows = page.locator("#fusionRows");
  await expect(rows).toContainText("2/2 hit limit");
  await expect(rows).toContainText("1 timeout");
  await expect(page.locator("#routeRows")).not.toContainText("Liberty 4.1");
  await rows.getByRole("button", { name: /Liberty 4.1/ }).press("Enter");
  await expect(page.locator("#tooltip")).toContainText("$0.045 per task");
  const top = page.locator(".model-card.top .model-id");
  const before = await top.innerText();
  await page.locator("#includeFusion").uncheck();
  await expect(markers).toHaveCount(0);
  await expect(top).toHaveText(before);
  await page.locator("#includeFusion").check();
  await expect(markers).toHaveCount(3);
  await page.locator("#privacy").selectOption("2");
  await expect(markers).toHaveCount(0);
  await expect(rows).toBeEmpty();
  await page.locator("#privacy").selectOption("0");
  await expect(markers).toHaveCount(3);
  await page.getByRole("button", { name: /First token/ }).click();
  await expect(markers).toHaveCount(0);
  await page.getByRole("button", { name: /Full answer/ }).click();
  await expect(markers).toHaveCount(3);
  await page.getByRole("button", { name: /SOTA only/ }).click();
  await expect(markers).toHaveCount(0);
});

test("model picker marks the highest displayed Decision Index, not the fastest chat or decision", async ({ page }) => {
  await page.goto("/static/choose-app.html");
  const leader = page.locator("#triangle [data-decision-leader]");
  await expect(leader).toHaveCount(1);
  await expect(leader).toHaveAttribute("data-decision-id", "decisionmodelsio-eu/s1-pro-5");
  await expect(leader).toHaveAttribute("aria-label", /Mammoth-1.*68\.44.*#34/);
  const rows = page.locator("#decisionRows");
  await expect(rows.locator("tr").first()).toContainText("Highest shown");
  await expect(rows).toContainText("Jev 1.14");
  await expect(rows).toContainText("Clef 2");
  await expect(rows).toContainText("Blink v0.3");
  await expect(rows.getByRole("button", { name: /^decisionmodelsio\/s1-fast(?!-2)/ })).toHaveCount(0);
  await rows.getByRole("button", { name: /cloudflare\/clef-2/ }).press("Enter");
  await expect(page.locator("#tooltip")).toContainText("Decision Index 61.73");
  await page.getByRole("button", { name: /SOTA only/ }).click();
  await expect(page.locator("#triangle [data-decision-id]")).toHaveCount(1);
  await page.locator("#privacy").selectOption("2");
  await expect(leader).toHaveCount(0);
});

test("model picker keeps decisions separate from chat, privacy and tier claims", async ({ page }) => {
  await page.route("**/choose/catalog.json", async (route) => {
    const payload = await (await route.fetch()).json();
    payload.decisions = [
      { id: "example/decision", decision_ms: 240, usd_per_1k_decisions: 0.25, timing_scope: "host", picker_grade: 2 },
      { id: "example/unknown", decision_ms: null, usd_per_1k_decisions: 0.9, timing_scope: "host" },
    ];
    await route.fulfill({ json: payload });
  });
  await page.goto("/static/choose-app.html");
  const decision = page.locator("#triangle [data-decision-id]");
  const rows = page.locator("#decisionRows");
  await expect(decision).toHaveCount(1);
  await expect(decision).toHaveAttribute("data-decision-tier", "graded");
  await expect(decision).toHaveAttribute("aria-label", /B: Professional/);
  const decisionHeight = await decision.evaluate((n) => n.transform.baseVal.getItem(0).matrix.f);
  expect(decisionHeight).toBeGreaterThan(350);
  expect(decisionHeight).toBeLessThan(607);
  await expect(rows).toContainText("Host timing");
  await expect(rows).toContainText("$0.25");
  await expect(page.locator("#routeRows")).not.toContainText("example/decision");
  const top = await page.locator(".model-card.top .model-id").innerText();
  const coordinates = () => page.locator("#triangle [data-model-id]").evaluateAll((points) =>
    points.map((point) => point.getAttribute("transform")));
  const before = await coordinates();
  await rows.getByRole("button").press("Enter");
  await expect(page.locator("#tooltip")).toContainText("240 ms · $0.25 / 1K decisions");
  await page.locator("#includeDecisions").uncheck();
  await expect(decision).toHaveCount(0);
  expect(await coordinates()).toEqual(before);
  await expect(page.locator(".model-card.top .model-id")).toHaveText(top);
  await page.locator("#includeDecisions").check();
  await page.locator("#privacy").selectOption("2");
  await expect(decision).toHaveCount(0);
  await expect(rows).toBeEmpty();
  await page.locator("#privacy").selectOption("0");
  await expect(decision).toHaveCount(1);
  await page.getByRole("button", { name: /First token/ }).click();
  await expect(decision).toHaveCount(0);
  await page.getByRole("button", { name: /Full answer/ }).click();
  await expect(decision).toHaveCount(1);
  await page.getByRole("button", { name: /SOTA only/ }).click();
  await expect(decision).toHaveCount(0);
});

test("model picker triangle is keyboard adjustable", async ({ page }) => {
  await page.goto("/static/choose-app.html");
  await expect(page.locator("#loadState")).toContainText("comparable models");

  const before = Number(await page.locator("#qualityWeight").textContent());
  await page.locator("#triangle").focus();
  await page.keyboard.press("ArrowUp");
  const after = Number(await page.locator("#qualityWeight").textContent());
  expect(after).toBeGreaterThan(before);

  await page.keyboard.press("ArrowDown");
  await expect(page.locator("#qualityWeight")).toHaveText("33");
  await expect(page.locator("#costWeight")).toHaveText("33");
  await expect(page.locator("#speedWeight")).toHaveText("33");
});

test("model picker keeps catalog claims stable and evaluated and matching counts exact", async ({ page }) => {
  let matchingCount;
  await page.route("**/choose/catalog.json", async (route) => {
    const response = await route.fetch();
    const payload = await response.json();
    // Test markers are visible on the chart but are never automatic matches.
    matchingCount = payload.models.filter((m) => !m.client_test_only && (m.quality || payload.picker_grades[m.id])).length;
    Object.assign(payload, {
      catalog_model_count: 466,
      catalog_provider_count: 84,
      catalog_route_count: 1722,
      catalog_breadth_label: "700+ model and routing IDs",
      evaluated_model_count: 37,
    });
    await route.fulfill({ json: payload });
  });
  await page.goto("/static/choose-app.html");
  await expect(page.locator("#liveCount")).toHaveText("700+ model and routing IDs");
  await expect(page.locator("#providerCount")).toHaveText("100+");
  await expect(page.locator("#evaluatedCount")).toHaveText("37");
  await expect(page.locator("#loadText")).toHaveText(
    "37 comparable models matched against 700+ model and routing IDs across 100+ providers.",
  );
  await page.getByRole("button", { name: /All tiers/ }).click();
  await page.getByRole("button", { name: /Any/ }).click();
  await expect(page.locator(".model-card").first()).toBeVisible();
  await expect(page.locator("#resultsTitle")).toHaveText(
    `Matches · ${matchingCount} comparable model${matchingCount === 1 ? "" : "s"}`,
  );
});

test("model picker Confidential requires ZDR even when compute and E2EE are verified", async ({ page }) => {
  await page.route("**/choose/catalog.json", async (route) => {
    const response = await route.fetch();
    const payload = await response.json();
    payload.models.forEach((model, index) => {
      model.endpoints.forEach((endpoint) => {
        endpoint.confidential_compute = true;
        endpoint.e2ee = true;
        endpoint.zero_data_retention = index % 2 === 0 ? null : false;
        endpoint.privacy_tier = index % 2 ? 3 : 4; // Stale tiers must not override the retention facts.
      });
    });
    await route.fulfill({ json: payload });
  });
  await page.goto("/static/choose-app.html");
  await expect(page.locator("#loadState")).toContainText("comparable models");
  await page.getByRole("button", { name: /All tiers/ }).click();
  await page.getByRole("button", { name: /Any/ }).click();
  await expect(page.locator(".model-card").first()).toBeVisible();
  await expect(page.locator(".provider-route.tier-3")).toHaveCount(0);
  await page.locator("#privacy").selectOption("3");
  await expect(page.locator(".model-card")).toHaveCount(0);
  await page.locator("#privacy").selectOption("4");
  await expect(page.locator(".model-card")).toHaveCount(0);
});

test("model picker fails closed when route facts are unavailable", async ({ page }) => {
  await page.route("**/choose/catalog.json", async (route) => {
    await route.fulfill({ status: 503, contentType: "application/json", body: "{}" });
  });
  await page.goto("/static/choose-app.html");

  await expect(page.locator("#loadState")).toContainText("HTTP 503");
  await expect(page.locator("#retry-catalog")).toBeVisible();
  await expect(page.locator(".alias-card")).toHaveCount(0);
  await expect(page.locator(".model-card")).toHaveCount(0);
  await expect(page.locator("#modelResults")).toContainText(
    "Recommendations are unavailable",
  );
});

for (const width of [390, 1110]) {
  test(`decision catalog is visible without expanding at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await page.goto("/docs/decide");
    const directory = page.locator("#decision-catalog");
    for (const id of ["typesafe-ai/jev", "cloudflare/clef-2", "decisionmodelsio-eu/s1-pro-5", "trustedrouter/trev-1.0"]) {
      const link = directory.getByRole("link", { name: id, exact: true });
      await expect(link).toBeVisible();
      await expect(link).toHaveAttribute("href", "/models/" + id);
    }
    expect(await directory.evaluate((node) => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
  });

  test(`model picker keeps Jev labeled in a crowded grade at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await page.route("**/choose/catalog.json", async (route) => {
      const payload = await (await route.fetch()).json();
      const jev = payload.decisions.find((d) => d.id === "typesafe-ai/jev");
      payload.decisions = [jev, ...Array.from({ length: 20 }, (_, i) => ({
        ...jev, id: `example/neighbor-${i}`, decision_index: null,
      }))];
      await route.fulfill({ json: payload });
    });
    await page.goto("/static/choose-app.html");
    const marker = page.locator('#triangle [data-decision-id="typesafe-ai/jev"]');
    await expect(marker).toBeVisible();
    await page.evaluate(() => document.fonts.ready);
    const label = marker.locator(".model-caption");
    await expect(label).toHaveText("Jev");
    await expect(label).toBeVisible();
    expect(await label.evaluate((node) => {
      const chart = node.ownerSVGElement;
      const a = node.getBoundingClientRect();
      const bounds = chart.getBoundingClientRect();
      const obstacles = chart.querySelectorAll(".model-caption, g[role=img] > [fill=transparent]");
      return a.left >= bounds.left && a.right <= bounds.right && a.top >= bounds.top && a.bottom <= bounds.bottom
        && [...obstacles].every((other) => {
          const b = other.getBoundingClientRect();
          return other === node || a.right <= b.left || a.left >= b.right || a.bottom <= b.top || a.top >= b.bottom;
        });
    })).toBe(true);
    await page.locator("#includeDecisions").uncheck();
    await expect(marker).toHaveCount(0);
    await page.locator("#includeDecisions").check();
    await expect(label).toBeVisible();
  });

  test(`model picker has no horizontal overflow at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await page.goto("/static/choose-app.html");
    await expect(page.locator(".alias-price").first()).toBeVisible();
    await expect(page.locator("#triangle [data-fusion-id]")).toHaveCount(3);
    await expect(page.locator("#triangle [data-decision-leader]")).toHaveCount(1);
    await page.evaluate(async () => { await document.fonts.ready; });
    const labels = page.locator("#triangle .model-caption");
    await expect(page.locator('#triangle [data-decision-id="typesafe-ai/jev"] .model-caption')).toBeVisible();
    await expect(labels.first()).toBeVisible();
    const collisions = await labels.evaluateAll((nodes) => {
      const boxes = nodes.map((node) => node.getBoundingClientRect());
      return boxes.flatMap((a, i) => boxes.slice(i + 1).flatMap((b, j) =>
        a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top
          ? [[nodes[i].textContent, nodes[i + j + 1].textContent]] : []));
    });
    expect(collisions).toEqual([]);
    const chart = await page.locator("#triangle").boundingBox();
    const speed = await page.locator(".plot-caption").boundingBox();
    expect(speed.y).toBeGreaterThanOrEqual(chart.y + chart.height - 1);
    expect(speed.y).toBeLessThan(chart.y + chart.height + 12);
    await expect(page.locator("#weight")).toBeHidden();
    await page.locator(".speed-mix summary").click();
    await expect(page.locator("#weight")).toBeVisible();
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - window.innerWidth,
    );
    expect(overflow).toBeLessThanOrEqual(2);
  });
}

test("blog explainer video contacts YouTube only after an explicit press", async ({
  page,
}) => {
  const thirdParty = [];
  page.on("request", (request) => {
    if (/youtube|ytimg|googlevideo/.test(request.url())) {
      thirdParty.push(request.url());
    }
  });

  await page.goto("/blog/axios-tried-trustedrouter");
  await expect(page.getByRole("heading", { name: "Axios tried TrustedRouter in under 30 seconds" })).toBeVisible();

  const facade = page.locator('[data-action="load-video"]');
  await expect(facade).toBeVisible();
  await facade.scrollIntoViewIfNeeded();
  await expect(facade.locator(".video-embed-poster")).toBeVisible();
  await expect(facade).toContainText("Watch the onboarding");
  await expect.poll(() => facade.locator(".video-embed-poster").evaluate(
    (image) => image.complete && image.naturalWidth === 1200 && image.naturalHeight === 630,
  )).toBe(true);

  // The point of the facade: a privacy-first site must not hand Google a
  // pageview to render. Nothing may be requested before the visitor asks.
  await expect(page.locator('[data-action="load-video"] iframe')).toHaveCount(0);
  expect(thirdParty).toEqual([]);

  await facade.click();

  const frame = page.locator('[data-action="load-video"] iframe');
  await expect(frame).toHaveCount(1);
  const src = await frame.getAttribute("src");
  // Privacy-enhanced host, autoplay on the explicit press, no start offset
  // unless the facade carries one.
  expect(src).toContain("youtube-nocookie.com/embed/vfOj_im2A1o");
  expect(src).toContain("autoplay=1");
  expect(src).not.toContain("start=");

  // Once loaded it is a player, not a button.
  await expect(facade).not.toHaveAttribute("role", "button");
  await facade.click();
  await expect(frame).toHaveCount(1);
});

test("blog explainer video is keyboard operable", async ({ page }) => {
  await page.goto("/blog/axios-tried-trustedrouter");
  const facade = page.locator('[data-action="load-video"]');
  await expect(facade).toHaveAttribute("role", "button");
  await facade.focus();
  await page.keyboard.press("Enter");
  await expect(page.locator('[data-action="load-video"] iframe')).toHaveCount(1);
});
