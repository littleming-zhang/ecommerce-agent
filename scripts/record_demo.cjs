// Actual browser recording of an isolated app; no API mocking in the browser.
const { chromium } = require('../.cache/demo-tools/node_modules/playwright');
const fs = require('node:fs');
const path = require('node:path');
const frames = path.resolve('docs/media/frames');
fs.mkdirSync(frames, { recursive: true });
const base = 'http://127.0.0.1:18005';

(async () => {
  const browser = await chromium.launch({ headless: true });
  const contexts = await Promise.all([browser.newContext({ viewport: { width: 1060, height: 800 } }), browser.newContext({ viewport: { width: 1060, height: 800 } })]);
  const [buyer, merchant] = await Promise.all(contexts.map(c => c.newPage()));
  for (const [page, username] of [[buyer, 'U001'], [merchant, 'merchant']]) {
    await page.goto(base + '/login');
    await page.locator('#username').fill(username);
    await page.locator('#password').fill('Demo-only-2026');
    await page.locator('#login-button').click();
    await page.waitForURL(username === 'merchant' ? '**/merchant' : '**/chat');
  }
  const metadata = [];
  async function capture(title, count = 3) {
    for (let index = 0; index < count; index++) {
      await buyer.waitForTimeout(350);
      const n = metadata.length;
      await buyer.screenshot({ path: path.join(frames, `${n}-buyer.png`) });
      await merchant.screenshot({ path: path.join(frames, `${n}-merchant.png`) });
      metadata.push({ title, duration_ms: 1000 });
    }
  }
  async function say(message) {
    const input = buyer.locator('textarea').first();
    await input.fill(message);
    await input.press('Enter');
    await buyer.waitForTimeout(1200);
  }
  await capture('01  买家与商家独立登录 · 默认零资金放权');
  await say('帮我下单一条 ThunderBolt 数据线');
  await capture('02  生成订单草稿 · 买家确认后才创建订单');
  await buyer.getByRole('button', { name: /确认下单/ }).click();
  await capture('03  下单成功 · 库存与订单事务提交');
  await say('帮我退 ORD-1003 中的 1 个扩展坞');
  await merchant.waitForTimeout(2200);
  await capture('04  满减拆单精算 ¥299 · 进入人工审批');
  await merchant.locator('.approve-btn').filter({ hasText: '批准' }).first().click();
  await buyer.waitForTimeout(2500);
  await capture('05  商家批准 · 买家实时收到退款回执');
  await merchant.locator('[data-tab="onboarding"]').click();
  await merchant.locator('#catalog-file').setInputFiles({ name: 'products.csv', mimeType: 'text/csv', buffer: Buffer.from('product_id,name,category,price,stock,supports_7day_no_reason,activation_voids_return,warranty_days,specs\nSKU-DEMO,Nova 100W 旅行充电器,充电器,239,18,1,0,365,USB-C 轻巧旅行快充\n') });
  await merchant.locator('#catalog-preview').click();
  await merchant.locator('#catalog-publish').waitFor({ state: 'visible' });
  await capture('06  商家上传 CSV · 校验商品后预览');
  await merchant.locator('#catalog-publish').click();
  await merchant.locator('#pdf-title').fill('Nova 充电器公开使用说明');
  await merchant.locator('#pdf-category').selectOption('manual');
  const manifest = JSON.parse(fs.readFileSync('knowledge_base/index/manifest.json', 'utf8'));
  const manual = manifest.documents.find(d => d.doc_id === 'MAN-P002');
  await merchant.locator('#pdf-file').setInputFiles(path.resolve('knowledge_base', manual.path));
  await merchant.locator('#pdf-preview').click();
  await capture('07  上传公开 PDF · 预览提取页面');
  await merchant.locator('#pdf-publish').click();
  await say('帮我查 Nova 商品');
  await capture('08  自有商品立即进入买家检索');
  await say('看看充电器说明书');
  await capture('09  自定义 PDF 可按商品查询并返回页码引用');
  await capture('10  交易、审批与自带数据 · 同一条可恢复业务链');
  fs.writeFileSync(path.join(frames, 'manifest.json'), JSON.stringify(metadata, null, 2));
  await browser.close();
  console.log(`Recorded ${metadata.length} dual-view frames`);
})().catch(error => { console.error(error); process.exit(1); });
