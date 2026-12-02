// Rend les SVG de app/static/brand/ en PNG aux tailles utiles, puis assemble favicon.ico.
//   node tools/logo/rendre_icones.js            (Playwright + Chromium requis ; Pillow pour le .ico)
const { chromium } = require('playwright');
const { execFileSync } = require('child_process');
const path = require('path');

const dir = path.resolve(__dirname, '../../app/static/brand');
const jobs = [
  ['favicon.svg', 'favicon-16.png', 16, 16], ['favicon.svg', 'favicon-32.png', 32, 32], ['favicon.svg', 'favicon-48.png', 48, 48],
  ['app-icon.svg', 'apple-touch-icon.png', 180, 180], ['app-icon.svg', 'icon-192.png', 192, 192], ['app-icon.svg', 'icon-512.png', 512, 512],
  ['logo-mark.svg', 'logo-mark-1024.png', 1024, 1024], ['logo.svg', 'logo-1200.png', 1200, 256],
];
(async () => {
  const browser = await chromium.launch();
  for (const [src, out, width, height] of jobs) {
    const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 1 });
    await page.goto('file://' + path.join(dir, src));  // le SVG remplit la fenêtre (viewBox sans dimensions fixes)
    await page.screenshot({ path: path.join(dir, out), omitBackground: true });
    await page.close();
    console.log('rendu', out);
  }
  await browser.close();
  const python = process.env.PYTHON || 'python3';
  execFileSync(python, ['-c', `
from PIL import Image
d = ${JSON.stringify(dir + '/')}
imgs = [Image.open(d + f"favicon-{s}.png").convert("RGBA") for s in (16, 32, 48)]
imgs[2].save(d + "favicon.ico", sizes=[(16, 16), (32, 32), (48, 48)], append_images=imgs[:2])
print("assemblé favicon.ico")`], { stdio: 'inherit' });
})();
