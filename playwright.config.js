// Local-only smoke coverage for the homepage, public pages and server-rendered console.
const { defineConfig, devices } = require("@playwright/test");

module.exports = defineConfig({
  testDir: "tests/browser",
  // Both only so that a real hang ends a test; they cost nothing when the test
  // passes, and no test sets its own. At 30 seconds a test and 5 an expect(),
  // tests that load the whole catalog a few times (13 to 30 seconds on a good
  // day) and pages that Chromium was slow to draw failed on a busy runner for no
  // other reason. A test about how soon something happens asks the page's clock.
  timeout: 240_000,
  expect: { timeout: 60_000 },
  use: {
    baseURL: "http://127.0.0.1:18081",
    trace: "retain-on-failure",
  },
  webServer: {
    // Every browser worker and subresource shares 127.0.0.1. Leaving source
    // admission enabled makes the suite race its 240-request/minute production
    // bucket; dedicated Python tests cover that middleware deterministically.
    command: "TR_ENVIRONMENT=test TR_STORAGE_BACKEND=memory TR_RATE_LIMIT_ENABLED=false TR_SENTRY_DSN= TR_STRIPE_SECRET_KEY= TR_STRIPE_WEBHOOK_SECRET= TR_GOOGLE_CLIENT_ID=browser-test-client TR_GOOGLE_CLIENT_SECRET=not-a-real-secret TR_GITHUB_CLIENT_ID=browser-test-client TR_GITHUB_CLIENT_SECRET=not-a-real-secret uv run uvicorn trusted_router.main:app --host 127.0.0.1 --port 18081",
    url: "http://127.0.0.1:18081/health",
    reuseExistingServer: true,
    timeout: 120_000,
  },
  projects: [
    { name: "chromium", use: { ...devices["Desktop Chrome"] } },
  ],
});
