import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { startServer } from "./server.mjs";

const require = createRequire(import.meta.url);
const fallbackPlaywright = fileURLToPath(
  new URL("../../../astrbot_plugin_livingemotion/tests/ui/node_modules/playwright", import.meta.url),
);
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || fallbackPlaywright);
const { server, url } = await startServer();
const evidence = fileURLToPath(new URL("./evidence/", import.meta.url));
await mkdir(evidence, { recursive: true });
const browser = await chromium.launch({
  headless: true,
  ...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE
    ? { executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE } : {}),
});

async function open(query, viewport) {
  const context = await browser.newContext({ viewport, colorScheme: "light", reducedMotion: "reduce" });
  const page = await context.newPage();
  await page.goto(`${url}${query}`);
  await page.locator("#ver").filter({ hasText: "fixture-task9" }).waitFor();
  await page.getByRole("dialog", { name: "新手引导" }).waitFor();
  return { context, page };
}

async function goAdminStep(page) {
  while ((await page.locator("#onboardingStepTitle").textContent()) !== "填写管理员告警 QQ") {
    await page.locator("#onboardingNext").click();
  }
}

try {
  for (const [name, viewport] of [
    ["onboarding-admin-1440.png", { width: 1440, height: 900 }],
    ["onboarding-admin-700.png", { width: 700, height: 900 }],
    ["onboarding-admin-390.png", { width: 390, height: 844 }],
  ]) {
    const { context, page } = await open("?onboarding=pending", viewport);
    await goAdminStep(page);
    await page.locator(".onboarding-warning").waitFor();
    assert.equal(await page.getByRole("button", { name: "去填写" }).count(), 1);
    assert.equal(await page.locator("#onboardingNext").isEnabled(), true);
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    assert.ok(overflow <= 1, `${name} horizontal overflow=${overflow}`);
    await page.screenshot({ path: path.join(evidence, name), fullPage: false });
    await context.close();
  }

  {
    const { context, page } = await open("?onboarding=pending", { width: 390, height: 844 });
    await goAdminStep(page);
    await page.getByRole("button", { name: "去填写" }).click();
    await page.locator("#onboardingModal").waitFor({ state: "hidden" });
    await page.waitForTimeout(500);
    const info = await page.evaluate(() => ({
      id: document.activeElement?.id,
      highlight: document.querySelector("#field-outage_notify_admin_qq")?.classList.contains("field-highlight"),
      visible: !!document.querySelector("#outageRecoveryFields")?.checkVisibility?.(),
    }));
    assert.equal(info.id, "field-outage_notify_admin_qq");
    assert.equal(info.highlight, true);
    assert.equal(info.visible, true);
    await page.screenshot({ path: path.join(evidence, "onboarding-admin-jump.png"), fullPage: false });
    await context.close();
  }

  {
    const { context, page } = await open("?onboarding=pending&admin=9001", { width: 1280, height: 900 });
    await goAdminStep(page);
    assert.equal(await page.locator(".onboarding-warning").count(), 0);
    assert.equal(await page.locator("#onboardingNext").isEnabled(), true);
    await context.close();
  }

  console.log("onboarding-admin UI PASS");
} finally {
  await browser.close();
  server.close();
}
