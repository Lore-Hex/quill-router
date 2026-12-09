/**
 * Export to JSON / Markdown.
 *
 *  - export-json triggers a download with .json contents containing
 *    the chat object
 *  - export-md triggers a download with .md contents
 */
import { test, expect } from "@playwright/test";
import { mockExternalApis } from "../fixtures/api-mock";
import { plantSignedInHint } from "../fixtures/sign-in";
import {
    setLocalStorageState,
    chatStateWithModels,
    sendMessage,
    waitForStreamToFinish,
} from "../fixtures/helpers";

test.beforeEach(async ({ context, page, baseURL }) => {
    await mockExternalApis(page);
    await plantSignedInHint(context, baseURL!);
    await page.route("**/auth/session", route => route.fulfill({
        json: { data: { user: { id: "export-user" }, workspace: { id: "export-workspace" } } },
    }));
});

async function seedConvo(page: any): Promise<void> {
    await page.goto("/chat");
    await setLocalStorageState(
        page,
        chatStateWithModels(
            ["anthropic/claude-sonnet-4.6"],
            "Roundtrip-Test-Chat",
        ),
    );
    await page.reload();
    await sendMessage(page, "Question for export");
    await expect(page.locator(".chat-msg-md").last()).toContainText("Hello world!");
    await waitForStreamToFinish(page);
}

test("local libraries render and sanitize a saved chat without any CDN request", async ({ page }) => {
    const cdnRequests: string[] = [];
    await page.route("https://cdn.jsdelivr.net/**", route => {
        cdnRequests.push(route.request().url());
        return route.abort();
    });
    const state = chatStateWithModels(["test/model"], "Décembre 東京");
    const chat = state.chats[state.activeChatId];
    chat.messages.push({
        id: "example", role: "assistant", responses: [{
            model_id: "test/model",
            content: "**Résumé**\n\n```javascript\nconst answer = 42;\n```\n\n<iframe title='omitted'></iframe>",
        }],
    });
    await page.goto("/chat");
    await setLocalStorageState(page, state);
    await page.reload();
    const markdown = page.locator(".chat-msg-md");
    await expect(markdown.locator("strong")).toHaveText("Résumé");
    await expect(markdown.locator(".hljs-keyword")).toHaveText("const");
    await expect(markdown.locator("iframe")).toHaveCount(0);
    expect(cdnRequests).toEqual([]);
});

test("export-json downloads a .json file with chat contents", async ({
    page,
}) => {
    await seedConvo(page);
    const downloadPromise = page.waitForEvent("download");
    await page.keyboard.press("Control+e");
    const download = await downloadPromise;
    expect(download.suggestedFilename()).toMatch(/\.json$/);
    const stream = await download.createReadStream();
    let body = "";
    await new Promise<void>((resolve) => {
        stream!.on("data", (b) => (body += b.toString()));
        stream!.on("end", () => resolve());
    });
    const parsed = JSON.parse(body);
    expect(parsed.title).toBe("Roundtrip-Test-Chat");
    expect(Array.isArray(parsed.messages)).toBe(true);
});

test("export-md downloads a .md file with the rendered chat", async ({
    page,
}) => {
    await seedConvo(page);
    const downloadPromise = page.waitForEvent("download");
    await page.locator('[data-action="export-md"]').first().click();
    const download = await downloadPromise;
    expect(download.suggestedFilename()).toMatch(/\.md$/);
    const stream = await download.createReadStream();
    let body = "";
    await new Promise<void>((resolve) => {
        stream!.on("data", (b) => (body += b.toString()));
        stream!.on("end", () => resolve());
    });
    expect(body).toContain("Roundtrip-Test-Chat");
    expect(body).toContain("Question for export");
});
