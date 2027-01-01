// fetch-threads.js — 從 Threads API 拉取所有貼文 + 互動指標
// 用法：node fetch-threads.js

require('dotenv').config();
const https = require('https');
const fs = require('fs');
const path = require('path');

const TOKEN = process.env.THREADS_ACCESS_TOKEN;
const BASE = 'https://graph.threads.net/v1.0';

if (!TOKEN) {
  console.error('❌ 請在 .env 檔案中設定 THREADS_ACCESS_TOKEN');
  process.exit(1);
}

function get(url, timeoutMs = 15000) {
  return new Promise((resolve, reject) => {
    const req = https.get(url, { headers: { 'User-Agent': 'ThreadsDashboard/1.0' } }, res => {
      let data = '';
      res.on('data', chunk => data += chunk);
      res.on('end', () => {
        try { resolve(JSON.parse(data)); }
        catch (e) { reject(new Error(`JSON parse error (HTTP ${res.statusCode}): ${data.substring(0, 200)}`)); }
      });
    });
    req.on('error', reject);
    // 每請求 timeout：hung socket 是最常見 transient，無 timeout 會卡到 job 逾時
    req.setTimeout(timeoutMs, () => req.destroy(new Error(`request timeout after ${timeoutMs}ms`)));
  });
}

function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }

// Threads/Graph API 錯誤分類：'auth'=token 過期/失效/權限（需重生或刷新，應失敗告警）；'transient'=rate limit/暫時性（可重試）
// 依 Meta 慣例：190=token 過期/失效、102/2500=session、10 及 200-299=權限；4/17/32/613=rate limit、1/2=暫時性
// 不硬信通用訊息（昨日「Token 無效或已過期」對任何錯誤都印＝誤導根因）→ 以 error.code 為準
const AUTH_ERROR_CODES = new Set([190, 102, 2500, 10]);
function classifyApiError(err) {
  if (!err) return 'transient';
  const code = err.code;
  if (AUTH_ERROR_CODES.has(code)) return 'auth';
  if (typeof code === 'number' && code >= 200 && code <= 299) return 'auth'; // 權限類
  return 'transient'; // rate limit / 未知 code → 視為 transient（重試後仍失敗才 exit，且不誤標 token）
}

// 只用於關鍵單發呼叫（profile / 分頁 / followers）：reject（網路/timeout/parse）與 transient API 錯誤 → 指數退避重試
// auth 錯誤不重試（重試無意義）→ 原樣回傳交 caller 判定。getPostInsights 不用本函式（已有 core-5 fallback，避免 706×retry 拖慢）
async function getWithRetry(url, label = '', maxRetries = 3) {
  let lastErr;
  for (let attempt = 0; attempt <= maxRetries; attempt++) {
    if (attempt > 0) {
      const backoff = 1000 * Math.pow(2, attempt - 1); // 1s / 2s / 4s
      console.warn(`   ⏳ ${label} 第 ${attempt} 次重試（退避 ${backoff}ms）：${lastErr ? lastErr.message : ''}`);
      await sleep(backoff);
    }
    try {
      const res = await get(url);
      if (res.error) {
        if (classifyApiError(res.error) === 'auth') return res; // auth → 不重試
        lastErr = new Error(`API transient (code ${res.error.code}): ${res.error.message}`);
        continue;
      }
      return res;
    } catch (e) {
      lastErr = e; // 網路 / timeout / JSON parse → 重試
    }
  }
  // 重試耗盡：回帶 transient 標記的錯誤物件（非 auth）→ caller 不誤標 token 過期
  return { error: { code: -1, type: 'TransientExhausted', message: lastErr ? lastErr.message : 'unknown', _transient: true } };
}

async function getUserProfile() {
  const url = `${BASE}/me?fields=id,username,name,threads_profile_picture_url,threads_biography&access_token=${TOKEN}`;
  return getWithRetry(url, 'profile');
}

async function getAllThreads() {
  let all = [];
  let url = `${BASE}/me/threads?fields=id,text,username,permalink,timestamp,media_type,media_url,shortcode,is_quote_post&limit=50&access_token=${TOKEN}`;

  while (url) {
    const res = await getWithRetry(url, `分頁(已 ${all.length} 篇)`);
    if (res.error) {
      // ⛔ 分頁中途出錯 → throw（不回傳部分資料）→ main 不會用殘缺清單覆蓋既有好檔
      const e = new Error(`貼文分頁中斷（已載入 ${all.length} 篇）：${res.error.message}`);
      e.kind = res.error._transient ? 'transient' : classifyApiError(res.error);
      throw e;
    }
    all = all.concat(res.data || []);
    console.log(`  已載入 ${all.length} 篇貼文...`);
    url = res.paging?.next || null;
    if (url) await sleep(500);
  }
  return all;
}

function parseInsights(res) {
  const m = {};
  for (const item of (res.data || [])) {
    m[item.name] = item.values?.[0]?.value || 0;
  }
  return m;
}

async function getPostInsights(postId) {
  // 正常路徑：combined 6-metric 一個 call（含真‧shares 北極星指標）
  // shares 對舊貼文可能不可得 → 失敗時 retry core-5，確保 views/likes 等不歸零
  // 2026-10-18（HQ 批次:B38，寫入失敗 ①）：兩次都失敗回 null，不再回全 0——
  // 原本回 0 會被當成真數字 commit，KPI 觀看數靜默歸零。呼叫端改沿用上一份的數值並計數。
  try {
    const res = await get(`${BASE}/${postId}/insights?metric=views,likes,replies,reposts,quotes,shares&access_token=${TOKEN}`);
    if (!res.error) return parseInsights(res);
    const core = await get(`${BASE}/${postId}/insights?metric=views,likes,replies,reposts,quotes&access_token=${TOKEN}`);
    if (!core.error) return parseInsights(core);
    return null;
  } catch {
    return null;
  }
}

// 同時讀幾篇的數據（2027-01，HQ tasks「Threads 抓取減少舊文更新」）：原本一篇讀完才讀下一篇，約 1,000 篇要 4～10 分鐘。
//   總呼叫次數不變，只是不排隊；單篇失敗照樣回 null，由主迴圈沿用上一份。要退回一篇一篇讀：改成 1。
const INSIGHT_CONCURRENCY = 5;
async function getAllInsights(threads) {
  const out = new Array(threads.length);
  let next = 0, done = 0;
  const worker = async () => {
    while (next < threads.length) {
      const i = next++;
      out[i] = await getPostInsights(threads[i].id);
      if (++done % 50 === 0) console.log(`   ${done}/${threads.length} 篇已處理...`);
    }
  };
  await Promise.all(Array.from({ length: INSIGHT_CONCURRENCY }, worker));
  return out;
}

// 上一份 threads-data.json（HQ fetch-threads.yml checkout 本 repo master，檔案就在這裡）
function loadPreviousPosts() {
  try {
    const prev = JSON.parse(fs.readFileSync(path.join(__dirname, 'threads-data.json'), 'utf-8'));
    return new Map((prev.posts || []).map(p => [p.id, p]));
  } catch {
    return new Map();
  }
}

// ── 串文全格（2026-10-18 HQ 批次:B38，tasks L831）
// ⛔ 存在獨立檔 thread-parts.json，不放進 threads-data.json：實測 2,138 格約 2.7MB，放進去會讓
//    /api/threads-data 回應約 4.2MB，逼近 Vercel 函式 4.5MB 上限（超過回 413、看板整頁沒資料）。
//    獨立檔另一個好處：內容沒變就不重寫 ⇒ 不會每班都多一份幾 MB 的 commit（Tim 2026-10-18 選 A）。
// 檔案格式：{ updatedAt, status, count, posts: { <頂層貼文 id>: [ {id,text,timestamp,permalink,media_type}, … ] } }
//   posts 只放有第 2 格以後的貼文；第 1 格仍在 threads-data.json 的 fullText。
//   status＝ok／partial（頁數達上限）／failed（本次沒抓到，posts 沿用上一份）；lastAttemptAt＝最後一次嘗試──────────────────────────
// /me/threads 只回頂層貼文 ⇒ 自串第 2 格以後要另抓 GET /me/replies（官方 reference/user：
// 「擷取用戶建立之所有 Threads 回覆」，欄位含 root_post、replied_to，limit 最大 100）。
// 只收「接在自己這串後面」的格：回覆對象（replied_to）必須是串首或這串已收的格。
// ⛔ 這條判準同時把「在自己貼文底下回覆讀者」排除掉——那種回覆的 replied_to 是讀者的留言。
//    本 repo 是 public，讀者的內容不能因此被寫進公開資料檔。
const MAX_REPLY_PAGES = 200; // 防呆：超過就停（約 2 萬則），狀態記 partial

function buildThreadParts(replies, rootIds) {
  // 依時間由舊到新處理，確保上一格先進集合；回傳 Map(rootId → parts[])
  const byRoot = new Map();
  for (const r of replies) {
    const root = r.root_post && r.root_post.id;
    if (!root || !rootIds.has(root)) continue;
    if (!byRoot.has(root)) byRoot.set(root, []);
    byRoot.get(root).push(r);
  }
  const out = new Map();
  for (const [root, list] of byRoot) {
    list.sort((a, b) => String(a.timestamp).localeCompare(String(b.timestamp)));
    const chain = new Set([root]);
    const parts = [];
    for (const r of list) {
      const parent = r.replied_to && r.replied_to.id;
      if (!parent || !chain.has(parent)) continue;
      chain.add(r.id);
      parts.push({
        id: r.id,
        text: r.text || '',
        timestamp: r.timestamp || '',
        permalink: r.permalink || '',
        media_type: r.media_type || '',
      });
    }
    if (parts.length) out.set(root, parts);
  }
  return out;
}

async function getAllReplies() {
  let all = [];
  let pages = 0;
  let url = `${BASE}/me/replies?fields=id,text,timestamp,permalink,media_type,root_post,replied_to,is_reply&limit=100&access_token=${TOKEN}`;
  while (url) {
    if (pages >= MAX_REPLY_PAGES) return { replies: all, pages, status: 'partial' };
    const res = await getWithRetry(url, `回覆分頁(已 ${all.length} 則)`);
    if (res.error) {
      const e = new Error(`回覆分頁中斷（已載入 ${all.length} 則）：code ${res.error.code} ${res.error.message}`);
      throw e;
    }
    all = all.concat(res.data || []);
    pages++;
    url = res.paging?.next || null;
    if (url) await sleep(500);
  }
  return { replies: all, pages, status: 'ok' };
}

const THREAD_PARTS_FILE = 'thread-parts.json';

// 2026-12-21（HQ tasks「看板留言數把自己的串文續格也算進去」，1C）：
//   API 的 replies 含自己接在後面的續格與自己回覆讀者的留言（12-18 實測 28 篇 109 則，自己的續格 98）。
//   讀者留言＝replies 減掉 /me/replies 裡 root_post 是這篇的自己回覆（續格＋回覆讀者都算）。
//   只存數字，不存任何回覆內文（本 repo 是 public）。`comments` 原值保留不動（HQ 試行與 AK 仍用原值）。
//   /me/replies 抓失敗或只抓到一部分（partial）→ 兩欄都寫 null，不得拿原值填，避免把多算的數當讀者留言。
function applyReaderCounts(posts, replies, status) {
  const ok = status === 'ok' && Array.isArray(replies);
  const own = new Map();
  if (ok) {
    const ids = new Set(posts.map(p => p.id));
    for (const r of replies) {
      const root = r.root_post && r.root_post.id;
      if (root && ids.has(root)) own.set(root, (own.get(root) || 0) + 1);
    }
  }
  for (const p of posts) {
    if (!ok) { p.own_replies = null; p.reader_comments = null; continue; }
    const n = own.get(p.id) || 0;
    p.own_replies = n;
    p.reader_comments = Math.max(0, (p.comments || 0) - n);
  }
  return { ok, postsWithOwn: own.size };
}

async function loadReplies() {
  try {
    return await getAllReplies();
  } catch (e) {
    return { replies: null, pages: 0, status: 'failed', error: e };
  }
}

async function writeThreadParts(ownIds, preloaded) {
  console.log('\n🧵 取得自串文第 2 格以後...');
  const file = path.join(__dirname, THREAD_PARTS_FILE);
  let prev = null;
  try { prev = JSON.parse(fs.readFileSync(file, 'utf-8')); } catch {}
  const now = new Date().toISOString();
  try {
    const loaded = preloaded || await getAllReplies();
    if (loaded.error) throw loaded.error;
    const { replies, pages, status } = loaded;
    const byRoot = buildThreadParts(replies, ownIds);
    const postsObj = {};
    let count = 0;
    for (const id of ownIds) {
      const parts = byRoot.get(id);
      if (parts) { postsObj[id] = parts; count += parts.length; }
    }
    const same = prev && prev.status === status && JSON.stringify(prev.posts) === JSON.stringify(postsObj);
    console.log(`   ✅ 回覆 ${replies.length} 則（${pages} 頁），接進串文 ${count} 格、${Object.keys(postsObj).length} 篇${status === 'partial' ? '（⚠️ 頁數達上限，舊貼文可能不完整）' : ''}`);
    if (status === 'partial') console.log('::warning::串文全格頁數達上限，舊貼文可能不完整');
    if (same) {
      console.log('   內容沒變，不重寫 thread-parts.json');
      return;
    }
    fs.writeFileSync(file, JSON.stringify({ updatedAt: now, lastAttemptAt: now, status, count, posts: postsObj }, null, 2), 'utf-8');
    console.log(`   💾 已寫入 ${THREAD_PARTS_FILE}`);
  } catch (e) {
    // 沿用上一份內容、只更新狀態；第一次就失敗也要建檔（HQ workflow 的 git add 清單有這個檔）
    const keep = prev && prev.posts ? prev : { updatedAt: null, count: 0, posts: {} };
    fs.writeFileSync(file, JSON.stringify({ ...keep, status: 'failed', lastAttemptAt: now }, null, 2), 'utf-8');
    console.log(`::warning::串文全格抓取失敗，沿用上一份（${keep.count || 0} 格）：${e.message.replace(/access_token=[^&\s]+/g, 'access_token=***')}`);
  }
}

async function main() {
  console.log('🔄 Threads API 數據抓取開始\n');

  // 1. 個人資料
  console.log('📋 取得使用者資料...');
  const profile = await getUserProfile();
  if (profile.error) {
    if (classifyApiError(profile.error) === 'auth') {
      console.error(`❌ Token 認證失敗 (code ${profile.error.code}): ${profile.error.message}`);
      console.error('   → 需重新產生或刷新 Access Token');
    } else {
      console.error(`❌ 暫時性錯誤，重試後仍失敗: ${profile.error.message}`);
      console.error('   → 非 token 問題，下一班次會自動重試');
    }
    process.exit(1);
  }
  console.log(`   ✅ ${profile.name} (@${profile.username})\n`);

  // 2. 所有貼文（分頁中途出錯 → 不覆蓋既有好檔，exit 1）
  console.log('📄 取得所有貼文...');
  let threads;
  try {
    threads = await getAllThreads();
  } catch (e) {
    if (e.kind === 'auth') {
      console.error(`❌ Token 認證失敗（分頁時）: ${e.message} → 需重生/刷新 token`);
    } else {
      console.error(`❌ 暫時性錯誤（分頁時），重試後仍失敗: ${e.message}`);
      console.error('   → 下班次自動重試，未覆蓋既有 threads-data.json');
    }
    process.exit(1);
  }
  console.log(`   ✅ 共 ${threads.length} 篇\n`);

  // 3. 逐篇取得指標
  console.log('📊 取得每篇貼文的互動指標...');
  const posts = [];
  const prevById = loadPreviousPosts();
  let insightFailed = 0;
  let insightCarried = 0;

  const insightsList = await getAllInsights(threads);

  for (let i = 0; i < threads.length; i++) {
    const t = threads[i];
    let insights = insightsList[i];
    if (insights === null) {
      // API 失敗：沿用上一份的數值（新貼文沒有上一份 → 只能 0，照樣計入失敗數）
      insightFailed++;
      const p = prevById.get(t.id);
      if (p) {
        insightCarried++;
        insights = { views: p.views, likes: p.likes, replies: p.comments, reposts: p.reposts, quotes: p.quotes, shares: p.shares };
      } else {
        insights = {};
      }
    }

    const date = t.timestamp ? t.timestamp.split('T')[0] : '';
    const time = t.timestamp ? t.timestamp.split('T')[1]?.substring(0, 5) : '00:00';
    const textPreview = (t.text || '').substring(0, 50);

    posts.push({
      id: t.id,
      date: date,
      time: time,
      type: t.media_type === 'TEXT_POST' ? '純文字' : t.media_type === 'IMAGE' ? '圖片' : t.media_type === 'VIDEO' ? '影片' : t.media_type === 'CAROUSEL_ALBUM' ? '輪播' : t.media_type || '純文字',
      media: t.media_type === 'TEXT_POST' ? '純文字' : t.media_type === 'IMAGE' ? '圖片' : t.media_type === 'VIDEO' ? '影片' : t.media_type || '純文字',
      title: (t.text || '').substring(0, 80).replace(/\n/g, ' '),
      fullText: t.text || '',
      likes: insights.likes || 0,
      comments: insights.replies || 0,
      reposts: insights.reposts || 0,
      shares: insights.shares || 0,
      quotes: insights.quotes || 0,
      views: insights.views || 0,
      hashtags: '',
      notes: '',
      permalink: t.permalink || '',
      // 2026-10-06 補寫：L80 有向 API 要 is_quote_post，原本沒寫出 ⇒ app.js 的「串文」分類永遠不出現。
      // 官方定義＝這則貼文引用了另一則貼文（不是自己接續的多格串文）。新增欄位，讀取者按欄位名取值，相容。
      isQuotePost: t.is_quote_post === true,
    });

    // 2026-12-05（HQ 6A，tasks「fetch-threads 一次跑約 15 分鐘」）：拿掉每 5 篇固定停 1.5 秒。
    //   原本是 04-12 首版就有的預防，沒有任何速率限制事故紀錄；955 篇停了約 4 分 47 秒，佔整步一半以上，
    //   而總部私有 repo 的 Actions 免費額度 12 月預估會不夠。官方速率規則是「每 24 小時 4800×曝光數」次
    //   （developers.facebook.com/docs/threads/overview，Rate limiting 節，2026-12-05 讀），沒有每秒限制的說法。
    //   失敗處理不變：單篇失敗沿用上一份數值並計數，失敗超過一半不寫檔、結束碼 1（下方 3b）。
    //   要放慢：把 INSIGHT_CONCURRENCY 改小（2027-01 起同時讀 5 篇，總次數不變）。
  }

  // 3b. 指標失敗太多 → 不寫檔、結束碼 1（HQ workflow 的 commit 步驟因此跳過、Actions 變紅燈寄信）
  //     門檻一半：token 中途失效時後段會整片失敗；零星失敗則沿用舊值並在 Actions 摘要留警告
  if (insightFailed > 0) {
    const msg = `單篇指標失敗 ${insightFailed}/${threads.length} 篇（沿用上一份 ${insightCarried} 篇，其餘記 0）`;
    if (insightFailed * 2 > threads.length) {
      console.error(`::error::${msg}——超過一半，本次不寫檔`);
      process.exit(1);
    }
    console.log(`::warning::${msg}`);
  }

  // 4. 輸出摘要
  console.log(`\n✅ 全部完成！共 ${posts.length} 篇貼文\n`);
  // 驗收用：API 是否仍回傳 is_quote_post（欄位不存在時 isQuotePost 一律 false，靠這行分辨）
  const quoteFieldReturned = threads.filter(t => 'is_quote_post' in t).length;
  console.log(`🔁 is_quote_post 欄位回傳 ${quoteFieldReturned}/${threads.length} 篇，其中引用貼文 ${posts.filter(p => p.isQuotePost).length} 篇`);

  // 4a. 自己的回覆（續格＋回覆讀者）→ 讀者留言數（2026-12-21，見 applyReaderCounts 註解）
  console.log('\n💬 取得自己的回覆，算讀者留言...');
  const repliesLoaded = await loadReplies();
  const rc = applyReaderCounts(posts, repliesLoaded.replies, repliesLoaded.status);
  if (rc.ok) {
    console.log(`   ✅ 自己的回覆 ${repliesLoaded.replies.length} 則，落在 ${rc.postsWithOwn} 篇；讀者留言合計 ${posts.reduce((s, p) => s + p.reader_comments, 0)}`);
  } else {
    console.log(`::warning::自己的回覆沒抓完整（${repliesLoaded.status}），本次讀者留言寫 null`);
  }

  const totalViews = posts.reduce((s, p) => s + p.views, 0);
  const totalLikes = posts.reduce((s, p) => s + p.likes, 0);
  const totalComments = posts.reduce((s, p) => s + p.comments, 0);
  const totalReposts = posts.reduce((s, p) => s + p.reposts, 0);

  console.log('📊 互動總計:');
  console.log(`   瀏覽: ${totalViews.toLocaleString()}`);
  console.log(`   愛心: ${totalLikes.toLocaleString()}`);
  console.log(`   留言: ${totalComments.toLocaleString()}`);
  console.log(`   轉發: ${totalReposts.toLocaleString()}`);

  // 5. 存成 JSON（給儀表板用）
  const output = {
    profile: {
      username: profile.username,
      name: profile.name,
      bio: profile.threads_biography || '',
      picture: profile.threads_profile_picture_url || '',
    },
    posts: posts,
    fetchedAt: new Date().toISOString(),
  };

  const outputPath = path.join(__dirname, 'threads-data.json');
  fs.writeFileSync(outputPath, JSON.stringify(output, null, 2), 'utf-8');
  console.log(`\n💾 數據已儲存到: ${outputPath}`);
  console.log('   請在儀表板中點「匯入 API 數據」載入');

  // 5b. 串文全格 → 獨立檔 thread-parts.json（fail-soft：任何錯誤都不影響上面已寫好的主資料）
  await writeThreadParts(new Set(posts.map(p => p.id)), repliesLoaded);

  // 6. 追蹤者數歷史記錄
  console.log('\n👥 取得追蹤者數...');
  try {
    const fcRes = await getWithRetry(`${BASE}/me/threads_insights?metric=followers_count&access_token=${TOKEN}`, 'followers');
    const fcData = (fcRes.data || []).find(d => d.name === 'followers_count');
    const count = fcData?.total_value?.value || fcData?.values?.[0]?.value || 0;

    if (count > 0) {
      const followerLogPath = path.join(__dirname, 'follower-history.json');
      let followerHistory = [];
      try { followerHistory = JSON.parse(fs.readFileSync(followerLogPath, 'utf-8')); } catch {}
      // 台灣日期（UTC+8）：GitHub cron 實跑常延遲 4-10h，落入 UTC 16-24 窗（台灣翌日凌晨）時
      // UTC 日期會把追蹤數寫進前一天（2026-08-24~28 實際發生）。cron 準時時兩者等值。（2026-09-03 L836）
      const todayStr = new Date(Date.now() + 8 * 3600 * 1000).toISOString().split('T')[0];
      const existing = followerHistory.findIndex(h => h.date === todayStr);
      if (existing >= 0) followerHistory[existing].followers = count;
      else followerHistory.push({ date: todayStr, followers: count });
      fs.writeFileSync(followerLogPath, JSON.stringify(followerHistory, null, 2), 'utf-8');
      console.log(`   ✅ 追蹤者數：${count.toLocaleString()}（已寫入 follower-history.json）`);
    } else {
      // ::warning:: 會出現在 Actions 摘要；連續沒更新由 HQ cron-health-check 的 follower-history 列抓（>48h 標紅）
      console.log(`::warning::追蹤者數為 0 或無法取得，跳過寫入${fcRes.error ? `（code ${fcRes.error.code} ${fcRes.error.message}）` : ''}`);
    }
  } catch (err) {
    console.log(`::warning::追蹤者數抓取失敗：${err.message}`);
  }
}

// require.main guard：workflow 直接 `node fetch-threads.js` 時 require.main===module → 照跑；被 require 測試時不自跑
if (require.main === module) {
  main().catch(err => {
    console.error('❌ 發生未預期錯誤:', err.message);
    process.exit(1); // 修假成功：原無 exit → 未捕捉錯誤時 process 回 0＝綠燈無資料（IMP-183）
  });
}

module.exports = { classifyApiError, getWithRetry, get, buildThreadParts, getAllReplies, getPostInsights, getAllInsights, writeThreadParts, applyReaderCounts };
