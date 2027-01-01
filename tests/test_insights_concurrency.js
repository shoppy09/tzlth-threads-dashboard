// 同時讀幾篇數據的離線測試（2027-01-01，HQ 待辦分組第 8 份）：不連外、不讀密鑰。
// 用法：node --test tests/test_insights_concurrency.js
process.env.THREADS_ACCESS_TOKEN = process.env.THREADS_ACCESS_TOKEN || 'fake';
const test = require('node:test'), assert = require('node:assert'), https = require('https'), { EventEmitter } = require('events');
let live = 0, peak = 0, fail = () => false;
https.get = (url, _o, cb) => {
  const q = new EventEmitter(); q.setTimeout = () => {}; q.destroy = () => {};
  const n = Number(new URL(url).pathname.match(/p(\d+)\/insights/)[1]);
  peak = Math.max(peak, ++live);
  setTimeout(() => { live--; const r = new EventEmitter(); r.statusCode = 200; cb(r);
    r.emit('data', JSON.stringify(fail(n) ? { error: { code: 4, message: 'x' } } : { data: [{ name: 'views', values: [{ value: n }] }] })); r.emit('end'); },
    n % 2 ? 1 : 12); // 後面的先回來，驗順序
  return q;
};
const { getAllInsights } = require('../fetch-threads');
const mk = n => Array.from({ length: n }, (_, i) => ({ id: 'p' + i }));
test('數字對到自己的貼文、最多同時 5 篇', async () => {
  peak = 0; const r = await getAllInsights(mk(43));
  assert.equal(r.length, 43); r.forEach((x, i) => assert.equal(x.views, i)); assert.ok(peak > 1 && peak <= 5, `peak ${peak}`);
});
test('單篇失敗回 null，不影響別篇', async () => {
  fail = n => n % 4 === 0; const r = await getAllInsights(mk(20)); fail = () => false;
  r.forEach((x, i) => i % 4 === 0 ? assert.equal(x, null) : assert.equal(x.views, i));
});
test('沒有貼文、只有 1 篇也正常', async () => {
  assert.deepEqual(await getAllInsights([]), []); assert.equal((await getAllInsights(mk(1)))[0].views, 0);
});
