// 讀者留言數測試（2026-12-21，HQ tasks「看板留言數把自己的串文續格也算進去」，1C）。
// 用法：node --test tests/test_reader_comments.js
process.env.THREADS_ACCESS_TOKEN = process.env.THREADS_ACCESS_TOKEN || 'test-token-not-used';
const test = require('node:test');
const assert = require('node:assert');
const { applyReaderCounts } = require('../fetch-threads');

const posts = () => [
  { id: 'A', comments: 5 },   // 自己續格 3、回覆讀者 1 → 讀者 1
  { id: 'B', comments: 2 },   // 沒有自己的回覆 → 讀者 2
  { id: 'C', comments: 1 },   // 自己的回覆比 API 數多（指標較舊）→ 不得為負，寫 0
];
const replies = [
  { id: 'r1', root_post: { id: 'A' }, replied_to: { id: 'A' } },
  { id: 'r2', root_post: { id: 'A' }, replied_to: { id: 'r1' } },
  { id: 'r3', root_post: { id: 'A' }, replied_to: { id: 'r2' } },
  { id: 'r4', root_post: { id: 'A' }, replied_to: { id: 'reader-x' } },
  { id: 'r5', root_post: { id: 'C' }, replied_to: { id: 'C' } },
  { id: 'r6', root_post: { id: 'C' }, replied_to: { id: 'r5' } },
  { id: 'r7', root_post: { id: 'OTHER' }, replied_to: { id: 'OTHER' } }, // 回別人的貼文，不算
  { id: 'r8' },                                                          // 沒有 root_post，不算
];

test('抓完整：讀者留言＝原值減自己的回覆，原值不動', () => {
  const p = posts();
  const r = applyReaderCounts(p, replies, 'ok');
  assert.strictEqual(r.ok, true);
  assert.deepStrictEqual(p.map(x => [x.id, x.comments, x.own_replies, x.reader_comments]),
    [['A', 5, 4, 1], ['B', 2, 0, 2], ['C', 1, 2, 0]]);
});

for (const status of ['partial', 'failed']) {
  test(`回覆沒抓完整（${status}）：兩欄都是 null，不拿原值填`, () => {
    const p = posts();
    const r = applyReaderCounts(p, status === 'failed' ? null : replies, status);
    assert.strictEqual(r.ok, false);
    for (const x of p) {
      assert.strictEqual(x.reader_comments, null);
      assert.strictEqual(x.own_replies, null);
    }
    assert.deepStrictEqual(p.map(x => x.comments), [5, 2, 1]);
  });
}
