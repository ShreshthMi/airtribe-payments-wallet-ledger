// Records demo.html (served by server.py on :8100) with Playwright's recordVideo.
const { chromium } = require('playwright');
const fs = require('fs');
const path = require('path');

const OUT = __dirname;
const VID = path.join(OUT, 'raw_video');

(async () => {
  fs.rmSync(VID, { recursive: true, force: true });
  const browser = await chromium.launch({ args: ['--font-render-hinting=none'] });
  const context = await browser.newContext({
    viewport: { width: 1280, height: 720 },
    deviceScaleFactor: 1,
    recordVideo: { dir: VID, size: { width: 1280, height: 720 } },
  });
  const t0 = Date.now();
  const page = await context.newPage();
  page.on('console', m => console.log('[page]', m.type(), m.text()));
  page.on('pageerror', e => console.log('[pageerror]', e.message));
  await page.goto('http://127.0.0.1:8100/', { waitUntil: 'load' });
  await page.waitForFunction(() => window.__done === true, null, { timeout: 600000, polling: 500 });
  const log = await page.evaluate(() => window.__log);
  const err = await page.evaluate(() => window.__error || null);
  const video = page.video();
  await context.close();
  const vpath = await video.path();
  await browser.close();
  for (const l of log) l.offsetSec = l.startedAt ? (l.startedAt - t0) / 1000 : null;
  fs.writeFileSync(path.join(OUT, 'run_log.json'), JSON.stringify({ t0, videoPath: vpath, error: err, log }, null, 2));
  console.log('video:', vpath, 'error:', err);
  for (const l of log) console.log(String(l.step).padStart(2), (l.offsetSec ?? 0).toFixed(1).padStart(6), l.status ?? '', l.expect ?? '', l.replayed ?? '', l.title);
})().catch(e => { console.error(e); process.exit(1); });
