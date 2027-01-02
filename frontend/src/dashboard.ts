/* TrustedRouter marketing page — sign-in modal + MetaMask SIWE flow.
 *
 * No Alpine. Plain DOM. The dashboard is now thin marketing only; the
 * console lives at /console/* as server-rendered pages.
 *
 * Responsibilities:
 *   1. Open/close the <dialog id="signinModal"> on Sign-in clicks.
 *   2. Auto-open the modal when the URL carries `?reason=signin` (set by
 *      the console redirect when there's no session cookie).
 *   3. Drive the MetaMask SIWE handshake against /v1/auth/wallet/*.
 */

interface HumanCheck {
  sitekey: string;
  action: string;
}

interface ChallengeResponse {
  // human_check: present when the wallet sign-up check is on, for every address.
  data: { message: string; nonce: string; expires_at: string; human_check?: HumanCheck };
}

interface VerifyResponse {
  data: { redirect: string; state: string };
}

function requestedSigninTarget(): string | null {
  const value = new URLSearchParams(location.search).get("next");
  if (!value || value.length > 2048 || !value.startsWith("/") || value.startsWith("//") ||
      value.includes("\\") || Array.from(value).some(c => c.charCodeAt(0) < 32 || c.charCodeAt(0) === 127)) {
    return null;
  }
  const path = value.split(/[?#]/, 1)[0]!;
  if (/%(?:25|2f|5c|0[0-9a-f]|1[0-9a-f]|7f)/i.test(path) ||
      path.replace(/%2e/gi, ".").split("/").some(part => part === "." || part === "..")) {
    return null;
  }
  const target = new URL(value, location.origin);
  if (target.origin !== location.origin || target.pathname.startsWith("//")) return null;
  return `${target.pathname}${target.search}${target.hash}`;
}

function applySigninTarget(): void {
  const target = requestedSigninTarget();
  if (!target) return;
  document.querySelectorAll<HTMLAnchorElement>("#signinModal a[data-provider]").forEach((link) => {
    const url = new URL(link.href, location.origin);
    url.searchParams.set("next", target);
    link.href = `${url.pathname}${url.search}`;
  });
  if (target.startsWith("/auth?") || target.startsWith("/v1/auth?")) {
    const creditNote = document.getElementById("signinCreditNote");
    if (creditNote) {
      creditNote.textContent =
        "Accounts created for this app start at $0. After sign in, add credits and choose the maximum this app may spend.";
      // setSigninMode() must leave the app-flow note alone.
      creditNote.dataset.locked = "1";
    }
    // People arriving from another app's "Sign in with TrustedRouter" button
    // are signing in, so the header button says so and opens sign-in mode.
    // The separate header "Sign in" controls would repeat it, so they go.
    removeHeaderSigninControls();
    const headerButton = document.querySelector<HTMLElement>('.trnav .signin[data-action="open-signin"]');
    if (headerButton) {
      headerButton.textContent = "Sign in";
      headerButton.dataset.signinMode = "signin";
    }
  }
}

function moneyFromMicrodollars(value: unknown): string {
  if (value === null || value === undefined || value === "") return "$0.00";
  const raw = typeof value === "number" ? String(Math.trunc(value)) : String(value);
  let micros = BigInt(raw);
  const negative = micros < 0n;
  if (negative) micros = -micros;
  const whole = micros / 1000000n;
  const fraction = micros % 1000000n;
  if (fraction === 0n) return (negative ? "-$" : "$") + whole.toString() + ".00";
  const frac = fraction.toString().padStart(6, "0").replace(/0+$/, "");
  return (negative ? "-$" : "$") + whole.toString() + "." + frac;
}

function openSigninModal(): void {
  const dialog = document.getElementById("signinModal") as HTMLDialogElement | null;
  if (!dialog) return;
  if (typeof dialog.showModal === "function" && !dialog.open) {
    dialog.showModal();
  }
}

// The sign-in dialog is shared by every page and has two modes. The header
// "Sign in" button opens it in sign-in mode; an opener that carries
// data-signin-mode="signup" (the homepage API-key buttons) opens it in
// sign-up mode. The link under the providers switches between the two.
type SigninMode = "signin" | "signup";

interface SigninModeCopy {
  kicker: string;
  title: string;
  sub: string;
  ask: string;
  action: string;
  to: SigninMode;
}

const SIGNIN_MODES: Record<SigninMode, SigninModeCopy> = {
  signup: {
    kicker: "Create your account",
    title: "Get your API key",
    // Fallback only: the page sets data-starter-credit with the shared phrase (no amount, per #435).
    sub: "No card required. Start with free starter credit.",
    ask: "Already have an account?",
    action: "Sign in",
    to: "signin",
  },
  signin: {
    kicker: "Workspace access",
    title: "Sign in",
    sub: "Choose a sign in method to access your TrustedRouter workspace.",
    ask: "New to TrustedRouter?",
    action: "Create an account",
    to: "signup",
  },
};

function signinModeFrom(value: string | undefined): SigninMode {
  return value === "signup" ? "signup" : "signin";
}

function setSigninMode(mode: SigninMode): void {
  const dialog = document.getElementById("signinModal");
  if (!dialog) return;
  const copy = SIGNIN_MODES[mode];
  dialog.dataset.mode = mode;
  const kicker = document.getElementById("signinKicker");
  if (kicker) kicker.textContent = copy.kicker;
  const title = document.getElementById("signinTitle");
  if (title) title.textContent = copy.title;
  const note = document.getElementById("signinCreditNote");
  if (note && !note.dataset.locked) {
    // The phrase arrives as a data attribute rather than the whole sentence so the
    // server-rendered HTML holds no "No card" wording (the /vibe-coders funnel
    // keeps its markup free of negations).
    const credit = note.dataset.starterCredit;
    note.textContent = mode === "signup" && credit ? `No card required. Start with ${credit}.` : copy.sub;
  }
  const ask = document.getElementById("signinSwitchAsk");
  if (ask) ask.textContent = copy.ask;
  const switcher = dialog.querySelector<HTMLElement>("[data-switch-mode]");
  if (switcher) {
    switcher.textContent = copy.action;
    switcher.dataset.switchMode = copy.to;
  }
}

type MarketingFunnelEvent =
  | "landing_viewed"
  | "landing_engaged"
  | "sign_in_opened"
  | "signin_mode_switched"
  | "signup_mode_switched";

function trackFunnelEvent(event: MarketingFunnelEvent): void {
  void fetch("/analytics/events", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ event }),
    credentials: "same-origin",
    keepalive: true,
  }).catch(() => {
    /* measurement is best-effort and must never interrupt sign-in */
  });
}

// Shared click tracker for every page that loads this script. It sends fixed
// labels only: where on the page (section), what kind of control, and for a
// link the destination path (same site) or host (elsewhere). Never link text,
// queries, fragments or anything typed. The Axiom export maps paths to page names.
type ClickSection = "site_menu" | "header" | "body" | "footer";
type ClickElement = "hero" | "quickstart" | "closing" | "provider_sort" | "provider_details" | "code_tab" | "model_bar";
type ClickKind = "sign_in" | "sign_in_returning" | "link" | "outside_link" | "same_page" | "copy" | "expand" | "button";
interface ClickDetails {
  section: ClickSection;
  kind: ClickKind;
  element?: ClickElement;
  destination_path?: string;
  destination_host?: string;
}
// Template markup names a control with data-track-element. A named container
// that opens on click, such as a provider row, counts as a control too.
const CLICKABLE = "a[href], button, summary, [role='button'], [data-track-element]";
const CLICK_ELEMENTS: readonly ClickElement[] = ["hero", "quickstart", "closing", "provider_sort", "provider_details", "code_tab", "model_bar"];
// Caps one page view's events, so repeated copy or tab clicks cannot flood the feed.
const MAX_TRACKED_CLICKS = 30;
let trackedClicks = 0;

function clickSection(element: Element): ClickSection | null {
  // Pop-ups (the sign-in dialog) report through their own events.
  if (element.closest("dialog")) return null;
  if (element.closest(".trnav")) return "site_menu";
  if (element.closest(".site-footer")) return "footer";
  if (element.closest(".public-hero, .compare-hero, main > section:first-of-type")) return "header";
  // The guides' signup bar sits after <main>.
  if (element.closest("main, [data-md-bar]")) return "body";
  return null;
}

// Copy buttons come from several components: each has a data-*copy* attribute, the
// copy-code action, or a label starting "Copy". The label is read here, never sent.
function isCopyControl(element: HTMLElement): boolean {
  if (element.closest('[data-action="copy-code"]')) return true;
  if (element.getAttributeNames().some((name) => name.startsWith("data-") && name.includes("copy"))) return true;
  return /^copy\b/i.test((element.getAttribute("aria-label") || element.textContent || "").trim());
}

function clickDetails(element: HTMLElement): Omit<ClickDetails, "section"> {
  // The header's own "Sign in" controls report apart from the sign-up openers.
  if (element.closest("[data-header-signin]")) return { kind: "sign_in_returning" };
  if (element.closest('[data-action="open-signin"]')) return { kind: "sign_in" };
  if (isCopyControl(element)) return { kind: "copy" };
  if (element.tagName === "SUMMARY") return { kind: "expand" };
  if (!(element instanceof HTMLAnchorElement)) return { kind: "button" };
  let url: URL;
  try {
    url = new URL(element.href, location.href);
  } catch {
    return { kind: "link" };
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return { kind: "outside_link" };
  if (url.origin !== location.origin) return { kind: "outside_link", destination_host: url.hostname };
  if (url.pathname === location.pathname && url.hash) return { kind: "same_page" };
  return { kind: "link", destination_path: url.pathname };
}

// A name from the fixed list, never whatever text the attribute holds.
function clickElement(element: HTMLElement): ClickElement | undefined {
  if (element instanceof HTMLAnchorElement) return undefined;
  const name = element.closest("[data-track-element]")?.getAttribute("data-track-element");
  return CLICK_ELEMENTS.find((known) => known === name);
}

function trackPageClick(target: HTMLElement): void {
  const element = target.closest(CLICKABLE) as HTMLElement | null;
  if (!element || trackedClicks >= MAX_TRACKED_CLICKS) return;
  const section = clickSection(element);
  if (!section) return;
  trackedClicks += 1;
  const click: ClickDetails = { section, ...clickDetails(element) };
  const name = clickElement(element);
  if (name) click.element = name;
  void fetch("/analytics/events", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ event: "page.clicked", click }),
    credentials: "same-origin",
    keepalive: true,
  }).catch(() => {
    /* measurement is best-effort and must never interrupt navigation */
  });
}

function trackEngagedLanding(): void {
  // Every page load counts once as "viewed"; "engaged" follows after 1.5 s on
  // a visible page. Bounce rate = 1 - engaged / viewed.
  trackFunnelEvent("landing_viewed");
  let sent = false;
  const sendWhenVisible = (): void => {
    if (sent || document.visibilityState !== "visible") return;
    sent = true;
    document.removeEventListener("visibilitychange", sendWhenVisible);
    trackFunnelEvent("landing_engaged");
  };
  window.setTimeout(() => {
    sendWhenVisible();
    if (!sent) {
      document.addEventListener("visibilitychange", sendWhenVisible);
    }
  }, 1500);
}

// Swap a click-to-load video facade for the real player.
//
// The facade exists so the homepage makes NO third-party request until the
// visitor asks for one. A page whose claim is "we cannot read your requests"
// should not hand Google a pageview to render. We therefore load the
// privacy-enhanced host (youtube-nocookie.com), and only on an explicit press.
function loadVideoEmbed(facade: HTMLElement): void {
  const videoId = facade.dataset.videoId;
  if (!videoId || facade.classList.contains("is-loaded")) {
    return;
  }
  const start = Number.parseInt(facade.dataset.videoStart ?? "", 10);
  const params = new URLSearchParams({ autoplay: "1", rel: "0" });
  if (Number.isFinite(start) && start > 0) {
    params.set("start", String(start));
  }
  const iframe = document.createElement("iframe");
  iframe.src = `https://www.youtube-nocookie.com/embed/${encodeURIComponent(videoId)}?${params}`;
  iframe.title = facade.dataset.videoTitle || "TrustedRouter explainer video";
  iframe.allow = "accelerometer; autoplay; encrypted-media; picture-in-picture";
  iframe.referrerPolicy = "strict-origin-when-cross-origin";
  iframe.setAttribute("allowfullscreen", "");
  facade.classList.add("is-loaded");
  facade.replaceChildren(iframe);
  facade.removeAttribute("role");
  facade.removeAttribute("tabindex");
  facade.removeAttribute("aria-label");
}

async function copyCode(button: HTMLElement): Promise<void> {
  const targetId = button.dataset.copyTarget;
  const target = targetId ? document.getElementById(targetId) : null;
  const text = target?.textContent?.trim();
  if (!text || !navigator.clipboard || !window.isSecureContext) return;

  const original = button.textContent || "Copy";
  try {
    await navigator.clipboard.writeText(text);
    button.textContent = "Copied";
    button.setAttribute("aria-live", "polite");
  } catch {
    button.textContent = "Copy failed";
  }
  window.setTimeout(() => {
    button.textContent = original;
  }, 1600);
}

function setSigninError(message: string): void {
  const el = document.getElementById("signinError");
  if (!el) return;
  if (message) {
    el.textContent = message;
    el.removeAttribute("hidden");
  } else {
    el.textContent = "";
    el.setAttribute("hidden", "");
  }
}

// Turnstile loads only when a wallet challenge asks for a human check (the
// control service's wallet sign-up check is on). The page cannot know that in
// advance: it is often rendered by the public service.
const TURNSTILE_SCRIPT = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
// How long a sign-in waits on Cloudflare before going on without a token:
// briefly for the script and a silent check, longer once the widget asks the
// visitor to click.
const HUMAN_CHECK_WAIT_MS = 10_000;
const HUMAN_CHECK_INTERACTIVE_WAIT_MS = 120_000;
let turnstileLoad: Promise<TurnstileApi | null> | null = null;
let pendingHumanCheck: Promise<string> | null = null;

function loadTurnstile(): Promise<TurnstileApi | null> {
  if (window.turnstile) return Promise.resolve(window.turnstile);
  if (!turnstileLoad) {
    turnstileLoad = new Promise((resolve) => {
      const script = document.createElement("script");
      script.src = TURNSTILE_SCRIPT;
      script.async = true;
      const nonce = document.querySelector<HTMLScriptElement>("script[nonce]")?.nonce;
      if (nonce) script.nonce = nonce;
      script.onload = () => resolve(window.turnstile ?? null);
      script.onerror = () => {
        // Blocked or offline: a later click tries again.
        turnstileLoad = null;
        resolve(null);
      };
      document.head.appendChild(script);
    });
  }
  return turnstileLoad;
}

function withTimeout<T>(promise: Promise<T>, ms: number, fallback: T): Promise<T> {
  return new Promise((resolve) => {
    const timer = window.setTimeout(() => resolve(fallback), ms);
    promise.then(
      (value) => {
        window.clearTimeout(timer);
        resolve(value);
      },
      () => {
        window.clearTimeout(timer);
        resolve(fallback);
      },
    );
  });
}

// A Turnstile token for the wallet verify, or "" when the challenge asks for
// none or the check could not run. The server checks the token only when the
// sign-in would create an account, so "" never stops an existing account
// signing in; a new one is told to complete the check.
function humanCheckToken(check: HumanCheck | undefined): Promise<string> {
  const box = document.getElementById("signinHumanCheck");
  if (!check?.sitekey || !check.action || !box) return Promise.resolve("");
  if (!pendingHumanCheck) {
    pendingHumanCheck = runHumanCheck(check.sitekey, check.action, box).finally(() => {
      pendingHumanCheck = null;
    });
  }
  return pendingHumanCheck;
}

async function runHumanCheck(sitekey: string, action: string, box: HTMLElement): Promise<string> {
  // A stalled script (a blackholed connection, not an error) must not hold
  // up an existing account's sign-in.
  const api = await withTimeout(loadTurnstile(), HUMAN_CHECK_WAIT_MS, null);
  if (!api) return "";
  box.replaceChildren();
  box.removeAttribute("hidden");
  return new Promise<string>((resolve) => {
    let done = false;
    let widget: string | undefined;
    // finish runs no earlier than this timer fires, after it is defined below.
    let timer = window.setTimeout(() => finish(""), HUMAN_CHECK_WAIT_MS);
    const finish = (token: string): void => {
      if (done) return;
      done = true;
      window.clearTimeout(timer);
      // Removed after the widget's own callback has returned.
      window.setTimeout(() => {
        if (widget !== undefined) api.remove(widget);
        box.replaceChildren();
        box.setAttribute("hidden", "");
      }, 0);
      resolve(token);
    };
    try {
      widget = api.render(box, {
        sitekey,
        action,
        // Shown only if Cloudflare needs the visitor to click.
        appearance: "interaction-only",
        retry: "never",
        callback: (token) => finish(token),
        // The visitor has a checkbox to click: give them longer.
        "before-interactive-callback": () => {
          window.clearTimeout(timer);
          timer = window.setTimeout(() => finish(""), HUMAN_CHECK_INTERACTIVE_WAIT_MS);
        },
        "error-callback": () => {
          finish("");
          return true;
        },
        "timeout-callback": () => finish(""),
        "unsupported-callback": () => finish(""),
      });
    } catch {
      finish("");
    }
  });
}

async function startMetaMaskSignin(): Promise<void> {
  setSigninError("");
  const ethereum = window.ethereum;
  if (!ethereum) {
    setSigninError("MetaMask is not installed in this browser. Try Google or GitHub.");
    return;
  }
  let address: string;
  try {
    const accounts = (await ethereum.request({ method: "eth_requestAccounts" })) as string[];
    if (!Array.isArray(accounts) || !accounts[0]) {
      setSigninError("No wallet account was returned. Try again.");
      return;
    }
    address = accounts[0];
  } catch {
    setSigninError("Wallet connection was rejected.");
    return;
  }

  // A 403 carries the reason (for example, new accounts cannot be created
  // with a wallet). Show it instead of asking the visitor to retry.
  let refusal = "";
  const noteRefusal = (message: string): void => {
    refusal = message;
  };
  const challenge = await postJSON<ChallengeResponse>(
    "/v1/auth/wallet/challenge",
    { address },
    noteRefusal,
  );
  if (!challenge?.data?.message) {
    setSigninError(refusal || "Unable to start sign-in. Please try again.");
    return;
  }
  // Before the signature, so any click the check needs comes first. The
  // server reads the token only if this sign-in creates an account.
  // (The server reuses an unexpired challenge, so a check that outlasts it
  // fails verify; the next click then gets a fresh challenge.)
  const turnstileToken = await humanCheckToken(challenge.data.human_check);

  let signature: string;
  try {
    signature = (await ethereum.request({
      method: "personal_sign",
      params: [challenge.data.message, address],
    })) as string;
  } catch {
    setSigninError("Sign-in was cancelled.");
    return;
  }

  const signed = { address, signature, nonce: challenge.data.nonce };
  const verify = await postJSON<VerifyResponse>(
    "/v1/auth/wallet/verify",
    turnstileToken ? { ...signed, turnstile_token: turnstileToken } : signed,
    noteRefusal,
  );
  if (!verify?.data?.redirect) {
    setSigninError(refusal || "Verification failed. The nonce may have expired.");
    return;
  }
  location.href = requestedSigninTarget() ?? verify.data.redirect;
}

async function postJSON<T>(
  path: string,
  body: unknown,
  onForbidden?: (message: string) => void,
): Promise<T | null> {
  try {
    const res = await fetch(path, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
      credentials: "same-origin",
    });
    if (!res.ok) {
      // 403 and 503 carry a reason worth showing (a refusal, or a human
      // check that could not run).
      if ((res.status === 403 || res.status === 503) && onForbidden) {
        const refused = (await res.json()) as { error?: { message?: string } };
        if (refused?.error?.message) onForbidden(refused.error.message);
      }
      return null;
    }
    return (await res.json()) as T;
  } catch {
    return null;
  }
}

// Read the `tr_signed_in=1` companion cookie set alongside the HttpOnly
// session cookie. The marketing chrome (static/dashboard.js + the
// _base.html "Sign in" / "Get an API key" buttons) uses this to know
// whether to render the auth-aware version of the nav. Returning `true`
// when the cookie is present is a UI hint only — actual auth happens via
// the HttpOnly `tr_session` cookie, which is sent automatically on every
// request to /console/*. So a stale `tr_signed_in=1` cookie can only
// cause a wasted click ("Open console" → 302 to /?reason=signin) not an
// auth bypass.
function hasSignedInHint(): boolean {
  return document.cookie
    .split(";")
    .map((c) => c.trim())
    .some((c) => c === "tr_signed_in=1");
}

// The header's outlined "Sign in" button and its menu item. Signed-in visitors
// and the app sign-in flow show one header button, so these are removed.
function removeHeaderSigninControls(): void {
  document.querySelectorAll(".trnav [data-header-signin]").forEach((el) => el.remove());
}
// Swap the marketing-chrome "Sign in" + "Get an API key" buttons for an
// "Open console" link when the user is signed in. Fixes the 2026-05-23
// Gabriella bug where a logged-in user clicked Models → saw "Sign in"
// → assumed they were signed out → OAuth'd a second time.
function applyAuthAwareChrome(): void {
  if (!hasSignedInHint()) return;
  removeHeaderSigninControls();
  // Pages with the signup bar keep "Start building" on the bar and on their
  // other page buttons, so every one of them reads the same.
  const keepLabel = document.querySelectorAll("[data-md-bar]").length > 0;
  document.querySelectorAll('[data-action="open-signin"]').forEach((el) => {
    // The marketing chrome has two of these:
    //   header nav: <button>Sign up</button>
    //   hero CTA:   <button>Start building</button>
    // For a signed-in user, the header says "Console" and page buttons
    // "Open console", or keep their label beside a signup bar; all link to the
    // console.
    const replacement = document.createElement("a");
    replacement.href = "/console/api-keys";
    replacement.className = (el as HTMLElement).className;
    // The homepage's three API-key buttons (data-homepage-cta) read
    // "Get my API key" and keep their marker so click tracking survives. The
    // header button stays the short "Console" so it fits on phones.
    if (el.hasAttribute("data-homepage-cta")) {
      replacement.textContent = "Get my API key";
      replacement.setAttribute("data-homepage-cta", "");
    } else {
      const pageSignup = !el.closest(".trnav")
        && (el.getAttribute("data-signin-mode") === "signup" || (el.textContent || "").trim().toLowerCase().includes("api key"));
      replacement.textContent = !pageSignup ? "Console" : keepLabel ? el.textContent : "Open console";
    }
    el.replaceWith(replacement);
  });
  // Sign-up notes ("No card required...", free tokens, starter credit) are for
  // visitors. Hide them for signed-in people, keeping their space so the
  // page does not shift.
  const signupNote = /no card required|free tokens|starter credit/i;
  document.querySelectorAll<HTMLElement>(".cta-note, .md-no-card, .compare-cta-note, .hero-free-note, .microcopy, [data-signup-note]").forEach((note) => {
    if (note.matches(".cta-note, [data-signup-note]") || signupNote.test(note.textContent || "")) {
      note.style.visibility = "hidden";
    }
  });
}

function init(): void {
  applyAuthAwareChrome();
  applySigninTarget();
  trackEngagedLanding();

  document.addEventListener("click", (event) => {
    const target = event.target as HTMLElement | null;
    if (!target) return;
    trackPageClick(target);
    const opener = target.closest('[data-action="open-signin"]') as HTMLElement | null;
    if (opener) {
      event.preventDefault();
      setSigninMode(signinModeFrom(opener.dataset.signinMode));
      trackFunnelEvent("sign_in_opened");
      // The menu closes on this click and hides its "Sign in" item, so focus
      // moves to the menu button first: the dialog returns focus there on close.
      if (opener.closest("#homepage-nav")) document.querySelector<HTMLElement>(".trnav .menu")?.focus();
      openSigninModal();
      return;
    }
    const switcher = target.closest("[data-switch-mode]") as HTMLElement | null;
    if (switcher) {
      event.preventDefault();
      const mode = signinModeFrom(switcher.dataset.switchMode);
      setSigninMode(mode);
      if (mode === "signin") trackFunnelEvent("signin_mode_switched");
      else trackFunnelEvent("signup_mode_switched");
      return;
    }
    const copyButton = target.closest('[data-action="copy-code"]') as HTMLElement | null;
    if (copyButton) {
      event.preventDefault();
      void copyCode(copyButton);
      return;
    }
    const metamask = target.closest('[data-action="metamask-signin"]') as HTMLElement | null;
    if (metamask) {
      event.preventDefault();
      void startMetaMaskSignin();
    }
    const videoFacade = target.closest('[data-action="load-video"]') as HTMLElement | null;
    if (videoFacade) {
      event.preventDefault();
      loadVideoEmbed(videoFacade);
      return;
    }
    const regionLi = target.closest(".region-list li[data-region-id]") as HTMLElement | null;
    if (regionLi && regionLi.dataset.regionId) {
      selectRegion(regionLi.dataset.regionId);
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    const target = event.target as HTMLElement | null;
    const regionLi = target && target.closest
      ? (target.closest(".region-list li[data-region-id]") as HTMLElement | null)
      : null;
    if (regionLi && regionLi.dataset.regionId) {
      event.preventDefault();
      selectRegion(regionLi.dataset.regionId);
      return;
    }
    // The video facade is a role="button", so it must answer Enter/Space too.
    const videoFacade = target && target.closest
      ? (target.closest('[data-action="load-video"]') as HTMLElement | null)
      : null;
    if (videoFacade) {
      event.preventDefault();
      loadVideoEmbed(videoFacade);
    }
  });

  // Don't auto-pop the sign-in modal on `?reason=signin` if the user is
  // already signed in — that'd be the same kind of "you're signed out"
  // false-alarm that triggered Gabriella's second OAuth roundtrip.
  if (location.search.includes("reason=signin") && !hasSignedInHint()) {
    openSigninModal();
  }
}

// Highlight a region: clears any previous selection on both list +
// SVG markers, then sets `is-selected` on the matching pair. Clicking
// the same region a second time toggles it off so the list returns to
// neutral.
function selectRegion(id: string): void {
  const stage = document.querySelector("[data-regions-stage]");
  if (!stage) return;
  const li = stage.querySelector(`.region-list li[data-region-id="${id}"]`);
  const marker = stage.querySelector(`.region-marker[data-region-id="${id}"]`);
  if (!li || !marker) return;
  const wasSelected = li.classList.contains("is-selected");
  stage.querySelectorAll(".region-list li.is-selected, .region-marker.is-selected").forEach(
    (el) => el.classList.remove("is-selected"),
  );
  if (!wasSelected) {
    li.classList.add("is-selected");
    marker.classList.add("is-selected");
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}

window.moneyFromMicrodollars = moneyFromMicrodollars;
