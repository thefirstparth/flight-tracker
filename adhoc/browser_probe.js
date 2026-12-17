// Can a real (headless) browser still read Google Flights results?
// Loads the search page, lets Google's own code run, and reads what it fetched.
const { chromium } = require('playwright');
(async () => {
  const url = process.argv[2];
  const b = await chromium.launch();
  const ctx = await b.newContext({locale: 'en-IN', timezoneId: 'Asia/Kolkata',
    userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'});
  const p = await ctx.newPage();
  const rpc = [];
  p.on('response', async r => {
    const u = r.url();
    if (u.includes('GetShoppingResults') || u.includes('FlightsFrontendService')) {
      try { rpc.push([u.split('?')[0].split('/').pop(), r.status(), (await r.text()).length]); } catch (e) {}
    }
  });
  const t0 = Date.now();
  await p.goto(url, {waitUntil: 'domcontentloaded', timeout: 45000});
  await p.waitForLoadState('networkidle', {timeout: 20000}).catch(() => {});
  try {  // accept a consent wall if one appears
    for (const label of ['Accept all', 'I agree']) {
      const btn = await p.$(`button:has-text("${label}")`);
      if (btn) { await btn.click(); break; }
    }
  } catch (e) {}
  await p.waitForTimeout(8000);
  const text = await p.evaluate(() => document.body.innerText);
  const prices = [...new Set((text.match(/₹\s?[\d,]{4,}/g) || []))].slice(0, 12);
  const flights = [...new Set((text.match(/\b(6E|IX|QP|AI|TG|SQ)\s?\d{2,4}\b/g) || []))].slice(0, 12);
  console.log(JSON.stringify({secs: Math.round((Date.now() - t0) / 1000), title: await p.title(), rpc, prices, flights,
    sample: text.replace(/\s+/g, ' ').slice(0, 600)}, null, 1));
  await b.close();
})();
