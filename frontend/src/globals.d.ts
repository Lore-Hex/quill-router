// Globals injected by the template / Alpine CDN. Lives in a separate
// `.d.ts` so dashboard.ts can stay a plain script (no `export {}`),
// which lets tsc emit script-style JS for `<script src=…>`.

interface TrustedRouterConfig {
  environment?: string;
  defaultDevUser?: string;
  apiBaseUrl?: string;
  stablecoinCheckoutEnabled?: boolean;
  googleEnabled?: boolean;
  githubEnabled?: boolean;
}

interface EthereumProvider {
  request: (args: { method: string; params?: unknown[] | object }) => Promise<unknown>;
}

// The subset of Cloudflare Turnstile's explicit-render API the sign-in uses.
interface TurnstileRenderOptions {
  sitekey: string;
  action: string;
  appearance?: "always" | "execute" | "interaction-only";
  retry?: "auto" | "never";
  callback?: (token: string) => void;
  "before-interactive-callback"?: () => void;
  "error-callback"?: () => boolean | void;
  "timeout-callback"?: () => void;
  "unsupported-callback"?: () => void;
}

interface TurnstileApi {
  render: (container: HTMLElement, options: TurnstileRenderOptions) => string | undefined;
  remove: (widgetId: string) => void;
}

interface Window {
  __TR__?: TrustedRouterConfig;
  turnstile?: TurnstileApi;
  moneyFromMicrodollars?: (value: unknown) => string;
  ethereum?: EthereumProvider;
}
