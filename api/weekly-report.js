const { getPublicJson } = require('../lib/public-raw');

module.exports = async (req, res) => {
  try {
    // 公開檔不帶 token、看狀態碼、不會掛住（2026-10-28，見 lib/public-raw.js）
    const data = await getPublicJson('threads-data.json');

    const now = new Date();
    const weekAgo = new Date(now.getTime() - 7 * 86400000);
    const twoWeeksAgo = new Date(now.getTime() - 14 * 86400000);

    const thisWeek = data.posts.filter(p => new Date(p.date) >= weekAgo);
    const lastWeek = data.posts.filter(p => {
      const d = new Date(p.date);
      return d >= twoWeeksAgo && d < weekAgo;
    });

    // 2026-12-21（HQ 1C）：留言改算讀者留言（reader_comments），沒有這欄（自己的回覆沒抓完整）退回原值
    const rcOf = (p) => (typeof p.reader_comments === 'number' ? p.reader_comments : (p.comments || 0));
    const calcStats = (arr) => ({
      count: arr.length,
      totalLikes: arr.reduce((s, p) => s + (p.likes || 0), 0),
      totalComments: arr.reduce((s, p) => s + rcOf(p), 0),
      totalCommentsInclOwn: arr.reduce((s, p) => s + (p.comments || 0), 0),
      totalReposts: arr.reduce((s, p) => s + (p.reposts || 0), 0),
      totalViews: arr.reduce((s, p) => s + (p.views || 0), 0),
      totalEngagement: arr.reduce((s, p) => s + (p.likes || 0) + rcOf(p) + (p.reposts || 0) + (p.quotes || 0), 0),
      topPost: [...arr].sort((a, b) =>
        ((b.likes || 0) + rcOf(b) + (b.reposts || 0)) -
        ((a.likes || 0) + rcOf(a) + (a.reposts || 0))
      )[0] || null,
    });

    res.json({
      period: { from: weekAgo.toISOString().split('T')[0], to: now.toISOString().split('T')[0] },
      thisWeek: calcStats(thisWeek),
      lastWeek: calcStats(lastWeek),
      profile: data.profile,
    });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
};
