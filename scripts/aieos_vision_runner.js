/* AIEOS Vision screenshot runner (fixed script; args passed as JSON). */
const { chromium } = require("playwright");

(async () => {
  const args = JSON.parse(process.argv[2] || "{}");
  let browser = null;
  try {
    browser = await chromium.launch({ channel: "chrome", headless: true });
    const page = await browser.newPage({
      viewport: {
        width: Math.max(320, Math.min(2400, Number(args.width) || 1280)),
        height: Math.max(240, Math.min(2000, Number(args.height) || 800)),
      },
      deviceScaleFactor: 1,
    });
    await page.goto(String(args.url), {
      waitUntil: "load",
      timeout: 30000,
    });
    const waitMs = Math.max(0, Math.min(10000, Number(args.wait_ms) || 300));
    if (waitMs > 0) await page.waitForTimeout(waitMs);
    await page.screenshot({
      path: String(args.out),
      fullPage: Boolean(args.full_page),
    });
    await browser.close();
    process.stdout.write(JSON.stringify({ ok: true }));
  } catch (error) {
    try { if (browser) await browser.close(); } catch (_e) { /* ignore */ }
    process.stdout.write(JSON.stringify({
      ok: false,
      error: String((error && error.message) || error),
    }));
    process.exit(1);
  }
})();
