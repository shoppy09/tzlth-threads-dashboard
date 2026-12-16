#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
看板排程發文的控制測試（HQ RCF-278，2026-10-28；HQ routine-automation-sop.md 第五節 g）
假 GitHub（佇列檔、空跑紀錄、執行紀錄、觸發）＋假 Threads（容器、發布、讀回、自己的貼文與回覆）。
⛔ 之後每次出錯：走 HQ 改善追溯，並在這裡加一條能重現該錯的情境。

用法：python -X utf8 tests/test_publish_scheduled.py
"""
import json
import os
import sys
import urllib.parse
from base64 import b64decode, b64encode
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'scripts'))
os.environ.setdefault('GITHUB_TOKEN', 'x')
os.environ.setdefault('THREADS_ACCESS_TOKEN', 'y')

import publish_controls as pc  # noqa: E402
import publish_scheduled as ps  # noqa: E402
import notify_line as nl  # noqa: E402

# install() 會把 pc.threads_get 換成假的，第 15 段要測真的那支 ⇒ 先留一份
REAL_THREADS_GET = pc.threads_get
REAL_LINE_QUOTA = nl.line_quota_used
REAL_LINE_PUSH = nl.line_push

FAILS = 0


def ck(name, cond, info=''):
    global FAILS
    FAILS += not cond
    print(f"{'PASS' if cond else 'FAIL'}｜{name}{'｜' + str(info) if info and not cond else ''}")


class World:
    def __init__(self, queue, now, own_posts=(), replies=(), runs=None, publish_fail_at=None, readback_text=None):
        self.files = {ps.FILE_PATH: json.loads(json.dumps(queue)), ps.DRY_LOG_PATH: []}
        self.sha = {k: 1 for k in self.files}
        self.now = now
        self.own_posts = list(own_posts)
        self.replies = list(replies)
        self.runs = runs if runs is not None else {}
        self.runs_status = 200
        self.publish_fail_at = publish_fail_at
        self.readback_text = readback_text or {}
        self.containers = []      # (text, reply_to)
        self.published = []       # 發布順序的編號
        self.puts = []            # 寫入了哪些檔
        self.dispatches = []
        self.pushes = []
        self.tim_cancels_during_wait = False
        self.cstatus = {}         # 容器編號 → 依序回的 status（最後一個重複）；沒設就回 {}（＝讀不到狀態）
        self.status_checks = []
        # 真實回應形狀（10-28 probe log）：有回覆權限時 data[0] 帶 reply_config
        self.publishing_limit = {'data': [{'quota_usage': 0, 'reply_quota_usage': 0,
                                           'reply_config': {'quota_total': 1000, 'quota_duration': 86400}}]}

    def gh_api(self, method, path, body=None):
        if '/contents/' in path:
            fp = path.split('/contents/')[1]
            if method == 'GET':
                if fp not in self.files:
                    return 404, {}
                raw = json.dumps(self.files[fp], ensure_ascii=False).encode('utf-8')
                return 200, {'content': b64encode(raw).decode(), 'sha': str(self.sha[fp])}
            self.puts.append(fp)
            self.files[fp] = json.loads(b64decode(body['content']))
            self.sha[fp] = self.sha.get(fp, 0) + 1
            return 200, {}
        if path.endswith('/dispatches'):
            self.dispatches.append((path, body))
            return 204, {}
        if '/runs?' in path:
            # 2026-12-03（HQ 巡看誤報修正）：照真的 API 套 created／event 篩選，舊程式「只看今天有沒有」的行為才測得出來
            if self.runs_status != 200:
                return self.runs_status, {}
            wf = path.split('/workflows/')[1].split('/')[0]
            qs = dict(p.split('=', 1) for p in path.split('?', 1)[1].split('&') if '=' in p)
            got = self.runs.get(wf, [])
            created = urllib.parse.unquote(qs.get('created', ''))
            if created.startswith('>='):
                got = [r for r in got if r.get('created_at', '') >= created[2:]]
            if qs.get('event'):
                got = [r for r in got if r.get('event') == qs['event']]
            return 200, {'workflow_runs': got, 'total_count': len(got)}
        return 404, {}

    def threads_post(self, endpoint, params):
        if endpoint.endswith('/threads'):
            n = len(self.containers) + 1
            self.containers.append((params['text'], params.get('reply_to_id')))
            if self.publish_fail_at and len(self.published) + 1 == self.publish_fail_at and params.get('reply_to_id'):
                return {'error': {'message': 'boom'}}
            return {'id': f'c{n}'}
        if endpoint.endswith('/threads_publish'):
            pid = f'p{len(self.published) + 1}'
            self.published.append(pid)
            return {'id': pid}
        return {}

    def threads_get(self, path, token=None, opener=None):
        if path.startswith('/me?'):
            return {'id': 'U', 'username': 'tim'}
        if path.startswith('/me/threads_publishing_limit'):
            return self.publishing_limit
        if path.startswith('/me/threads?'):
            return {'data': self.own_posts}
        if path.startswith('/me/replies'):
            return {'data': self.replies}
        pid = path[1:].split('?')[0]
        if 'fields=status' in path:
            self.status_checks.append(pid)
            seq = self.cstatus.get(pid) or self.cstatus.get('*')
            if not seq:
                return {}
            return {'status': seq.pop(0) if len(seq) > 1 else seq[0], 'error_message': 'x' if 'ERROR' in seq[0] else None}
        if pid in self.published:
            i = self.published.index(pid)
            text = self.readback_text.get(i, self.published_texts()[i])
            return {'id': pid, 'text': text, 'permalink': f'https://threads/{pid}'}
        return {}

    def published_texts(self):
        # 第 i 個發布對應第 i 個成功建立的容器（測試裡容器建立與發布一一對應）
        return [t for t, _ in self.containers]


NET_ATTEMPTS = []


def _no_network(*a, **k):
    NET_ATTEMPTS.append(getattr(a[0], 'full_url', a[0]) if a else '?')
    raise RuntimeError('測試不得連網（有呼叫漏接到假的 Threads／GitHub）')


def install(w):
    pc.urllib.request.urlopen = _no_network      # 2026-10-28 實例：預設參數綁死真函式，測試真的打到 Threads
    ps.gh_api = w.gh_api
    ps.threads_post = w.threads_post
    pc.threads_get = w.threads_get
    ps.threads_get = lambda path: w.threads_get(path)
    ps._USER_ID_CACHE = None
    ps.CONTAINER_WAIT_S = 0
    ps.NOTES.clear()
    ps.SUMMARY.clear()
    ps.WRITE_FAILURES.clear()
    ps.now_tw = lambda: w.now
    ps.time.sleep = lambda s: None
    real_acquire = ps.acquire_lease.__wrapped__ if hasattr(ps.acquire_lease, '__wrapped__') else ps.acquire_lease

    def acquire(eid):
        if w.tim_cancels_during_wait:
            for e in w.files[ps.FILE_PATH]:
                if e['id'] == eid:
                    e['status'] = 'cancelled'
        return real_acquire(eid)
    acquire.__wrapped__ = real_acquire
    ps.acquire_lease = acquire
    ps.notify_line.send = lambda msgs, *a, **k: (w.pushes.append(list(msgs)) or 0)


CELLS = ['標題行\n\n第一格內容', '第二格內容', '第三格內容']


def entry(eid='e1', when='2026-10-29T11:00:00+08:00', cells=CELLS, approved=True, status='pending', source=None):
    e = {'id': eid, 'type': 'thread', 'title': '標題行', 'status': status, 'scheduled_at': when,
         'posts': [{'seq': i + 1, 'content': c} for i, c in enumerate(cells)],
         'approved_hash': pc.content_hash(cells) if approved else None}
    if source:
        e['source'] = source
    return e


T1057 = datetime(2026, 10, 29, 10, 57, tzinfo=pc.TW)
T1230 = datetime(2026, 10, 29, 12, 30, tzinfo=pc.TW)


def run(w, mode, task, cross='dry'):
    install(w)
    ps.MODE, ps.CROSS_MODE, ps.TASK = mode, cross, task
    {'publish': ps.run_publish, 'compare': ps.run_compare, 'watch': ps.run_watch,
     'preflight': ps.run_preflight}[task]()


# 1 空跑：不寫佇列、不發布、逐格建容器、寫空跑紀錄
w = World([entry()], T1057)
run(w, 'dry', 'publish')
ck('空跑不寫佇列', ps.FILE_PATH not in w.puts, w.puts)
ck('空跑不呼叫發布', not w.published, w.published)
ck('空跑逐格建立不發布的容器', len(w.containers) == 3 and all(r is None for _, r in w.containers))
ck('空跑寫入空跑紀錄', w.files[ps.DRY_LOG_PATH] and w.files[ps.DRY_LOG_PATH][-1]['task'] == 'publish')
ck('空跑一切正常不推 LINE', not ps.NOTES, ps.NOTES)
ck('空跑記錄回覆權限有', w.files[ps.DRY_LOG_PATH][-1].get('reply_permission') is True, w.files[ps.DRY_LOG_PATH][-1])

# 1b 回應有 data 但沒有 reply_config（沒有回覆權限）→ 判沒有、推通知（2026-10-29：原本只看 data 會判成有）
w = World([entry()], T1057)
w.publishing_limit = {'data': [{'quota_usage': 0}]}
run(w, 'dry', 'publish')
ck('缺 reply_config：判沒有回覆權限', w.files[ps.DRY_LOG_PATH][-1].get('reply_permission') is False, w.files[ps.DRY_LOG_PATH][-1])
ck('缺 reply_config：推通知', any('回覆的權限' in n for n in ps.NOTES), ps.NOTES)

# 2 空跑：內容被改 → 不建容器、推通知
bad = entry()
bad['posts'][1]['content'] = '被偷改'
w = World([bad], T1057)
run(w, 'dry', 'publish')
ck('雜湊不符：空跑也擋', not w.containers and any('核准' in n for n in ps.NOTES), ps.NOTES)

# 3 正式：完整發出、串成一串、讀回一致
w = World([entry()], T1057)
run(w, 'live', 'publish')
q = w.files[ps.FILE_PATH][0]
ck('正式：狀態 published', q['status'] == 'published', q['status'])
ck('正式：存下每格編號', q.get('post_ids') == ['p1', 'p2', 'p3'], q.get('post_ids'))
ck('正式：第 2 格回覆第 1 格、第 3 格回覆第 2 格', [r for _, r in w.containers] == [None, 'p1', 'p2'], w.containers)
ck('正式：讀回一致', q.get('readback', {}).get('ok') is True, q.get('readback'))
ck('正式：正常不推 LINE', not ps.NOTES, ps.NOTES)

# 4 正式：沒有核准 → failed、不發
w = World([entry(approved=False)], T1057)
run(w, 'live', 'publish')
ck('沒核准不發', not w.published and w.files[ps.FILE_PATH][0]['status'] == 'failed')

# 5 正式：近 48 小時已手發過 → cancelled、不重發
w = World([entry()], T1057, own_posts=[{'id': 'm1', 'text': '標題行\n\n手發', 'timestamp': '2026-10-29T02:30:00+0000', 'permalink': 'x'}])
run(w, 'live', 'publish')
ck('已手發不重發', not w.published and w.files[ps.FILE_PATH][0]['status'] == 'cancelled')

# 6 正式：第 3 格失敗 → partially_published、不重試、推通知
w = World([entry()], T1057, publish_fail_at=3)
run(w, 'live', 'publish')
q = w.files[ps.FILE_PATH][0]
ck('發到一半：partially_published', q['status'] == 'partially_published' and q.get('published_count') == 2, q)
ck('發到一半：推通知', any('2/3' in n for n in ps.NOTES), ps.NOTES)

# 7 正式：晚超過 2 小時 → failed、不發
w = World([entry(when='2026-10-29T08:00:00+08:00')], T1057)
run(w, 'live', 'publish')
ck('晚超過 2 小時不發', not w.published and w.files[ps.FILE_PATH][0]['status'] == 'failed')

# 8 正式：等待期間 Tim 在看板取消 → 拿不到租約 → 不發
w = World([entry()], T1057)
w.tim_cancels_during_wait = True
run(w, 'live', 'publish')
ck('等待期間取消就不發', not w.published, w.published)

# 9 正式：讀回不一致 → 推通知
w = World([entry()], T1057, readback_text={1: '被平台改過的字'})
run(w, 'live', 'publish')
ck('讀回不一致要推', any('讀回' in n for n in ps.NOTES), ps.NOTES)

# 10 殭屍租約 → failed、不自動重發
z = entry(status='in_progress')
z['lease_acquired_at'] = '2026-10-29T09:00:00+08:00'
w = World([z], T1057)
run(w, 'live', 'publish')
ck('殭屍租約標 failed、不重發', w.files[ps.FILE_PATH][0]['status'] == 'failed' and not w.published)

# 11 空跑比對：手發版本一致 / 不同
own = [{'id': 'R', 'text': CELLS[0], 'timestamp': '2026-10-29T03:00:00+0000', 'permalink': 'x'}]
rep = [{'id': 'a', 'text': CELLS[1], 'timestamp': '1', 'root_post': {'id': 'R'}, 'replied_to': {'id': 'R'}},
       {'id': 'b', 'text': CELLS[2], 'timestamp': '2', 'root_post': {'id': 'R'}, 'replied_to': {'id': 'a'}}]
w = World([entry()], T1230, own_posts=own, replies=rep)
run(w, 'dry', 'compare')
ck('比對一致：記 same、不推', w.files[ps.DRY_LOG_PATH][-1].get('result') == 'same' and not ps.NOTES)
rep2 = [dict(rep[0]), dict(rep[1], text='第三格改過')]
w = World([entry()], T1230, own_posts=own, replies=rep2)
run(w, 'dry', 'compare')
ck('比對不同：記 diff、推一則', w.files[ps.DRY_LOG_PATH][-1].get('result') == 'diff' and len(ps.NOTES) == 1)
ck('比對不寫佇列', ps.FILE_PATH not in w.puts)

# 12 正式比對：還沒發 → 觸發 publish 補發（本身不發）
w = World([entry()], T1230)
run(w, 'live', 'compare')
ck('補發＝觸發 publish-scheduled.yml', w.dispatches and 'publish-scheduled.yml' in w.dispatches[0][0] and not w.published)

# 13 巡看：四個 QStash 觸發時段有沒有跑（2026-12-03 HQ 巡看誤報修正）
#    真實樣本 A：12-03 GitHub 排程巡看在台灣 12:07 才跑（比 12:30 比對還早），舊程式只看「今天有沒有比對紀錄」→ 誤報 12:30 沒跑
#    真實樣本 B：10-28 12:30 QStash 還沒建（16:07 才建），但 11:07 有一次手動比對，舊程式把它當成有跑 → 漏報
#    規則：時段＋15 分落在（上一次成功的排程巡看, 現在］才檢查；有跑＝那支 workflow 在時段前 5 分～後 60 分有一次 workflow_dispatch
def R(event, tw, conclusion='success'):
    t = datetime.fromisoformat(tw + '+08:00').astimezone(timezone.utc)
    return {'event': event, 'created_at': t.strftime('%Y-%m-%dT%H:%M:%SZ'), 'conclusion': conclusion}


def D(tw):
    return R('workflow_dispatch', tw)


def S(tw, conclusion='success'):
    return R('schedule', tw, conclusion)


def TWT(s):
    return datetime.fromisoformat(s + '+08:00')


def day_q(*days):
    q = []
    for d in days:
        q += [entry(f'm{d}', f'{d}T11:00:00+08:00', status='published'),
              entry(f'x{d}', f'{d}T19:00:00+08:00', cells=CROSS0, source=ps.CROSS_SOURCE, status='published')]
    return q


CROSS0 = ['跨發標題\n​\n第一格', '第二格']
PUB, FOL = 'publish-scheduled.yml', 'publish-followup.yml'


def watch(now, pub, fol, queue=None, status=200):
    w = World(queue if queue is not None else day_q('2026-12-02', '2026-12-03'), TWT(now), runs={PUB: pub, FOL: fol})
    w.runs_status = status
    run(w, 'live', 'watch', cross='live')
    return w


PUB_1202 = [D('2026-12-02T10:57:01'), D('2026-12-02T18:57:01'), D('2026-12-02T22:15:31')]   # 22:15＝手動預跑
FOL_1202 = [S('2026-12-02T06:57:08'), D('2026-12-02T12:30:03'), D('2026-12-02T20:30:04')]

# A 真實樣本：12-03 12:07，10:57 有跑、12:30 還沒到 → 不推
watch('2026-12-03T12:07:02', PUB_1202 + [D('2026-12-03T10:57:01')], FOL_1202)
ck('巡看〔真實樣本 12-03〕：12:07 跑、12:30 還沒到 → 不報 12:30', not ps.NOTES, ps.NOTES)

# 10:57 正例／負例
watch('2026-12-03T12:07:02', PUB_1202, FOL_1202)
ck('巡看：今天 10:57 沒跑 → 報，寫日期', len(ps.NOTES) == 1 and '12/03 10:57' in ps.NOTES[0], ps.NOTES)

# 12:30 正例／負例
watch('2026-12-03T13:30:00', PUB_1202 + [D('2026-12-03T10:57:01')], FOL_1202)
ck('巡看：13:30 還沒有 12:30 比對 → 報', len(ps.NOTES) == 1 and '12/03 12:30' in ps.NOTES[0], ps.NOTES)
watch('2026-12-03T13:30:00', PUB_1202 + [D('2026-12-03T10:57:01')], FOL_1202 + [D('2026-12-03T12:30:03')])
ck('巡看：13:30、10:57 和 12:30 都有跑 → 不報', not ps.NOTES, ps.NOTES)

# 18:57 正例／負例
watch('2026-12-03T19:30:00', PUB_1202 + [D('2026-12-03T10:57:01')], FOL_1202 + [D('2026-12-03T12:30:03')])
ck('巡看：19:30 只有早上的發文紀錄 → 報 18:57', len(ps.NOTES) == 1 and '12/03 18:57' in ps.NOTES[0], ps.NOTES)
watch('2026-12-03T19:30:00', PUB_1202 + [D('2026-12-03T10:57:01'), D('2026-12-03T18:57:03')], FOL_1202 + [D('2026-12-03T12:30:03')])
ck('巡看：19:30、18:57 有跑、20:30 還沒到 → 不報', not ps.NOTES, ps.NOTES)

# 20:30 正例／負例：隔天早上巡看回頭查前一晚
PUB_1203 = PUB_1202 + [D('2026-12-03T10:57:01'), D('2026-12-03T18:57:03')]
FOL_1203 = FOL_1202 + [S('2026-12-03T12:07:02'), D('2026-12-03T12:30:03')]
watch('2026-12-04T06:57:00', PUB_1203, FOL_1203, queue=day_q('2026-12-02', '2026-12-03', '2026-12-04'))
ck('巡看：隔天 06:57、前一晚 20:30 沒跑 → 報', len(ps.NOTES) == 1 and '12/03 20:30' in ps.NOTES[0], ps.NOTES)
watch('2026-12-04T06:57:00', PUB_1203, FOL_1203 + [D('2026-12-03T20:30:02')], queue=day_q('2026-12-02', '2026-12-03', '2026-12-04'))
ck('巡看：隔天 06:57、前一晚都有跑、今天還沒到 → 不報', not ps.NOTES, ps.NOTES)

# B 真實樣本：10-28 12:30 沒觸發，只有 11:07 的手動比對 → 要報（舊程式漏報）
watch('2026-10-28T18:43:56', [D('2026-10-28T11:05:42')], [D('2026-10-28T11:07:24')],
      queue=[entry('m', '2026-10-28T11:00:00+08:00', status='published')])
ck('巡看〔真實樣本 10-28〕：只有 11:07 手動比對，不算 12:30 有跑 → 報', any('10/28 12:30' in n for n in ps.NOTES), ps.NOTES)
# ⚠️ 已知殘餘：10-28 10:57 其實也沒有 QStash 觸發，但 11:05 有一次手動執行落在時段內，分不出來（兩者觸發者都是同一個帳號）→ 不報。
#    鎖住現況，改判斷時要知道這一條的取捨（HQ 2026-12-03 查照第 7 版 B 維）
ck('巡看〔真實樣本 10-28，已知殘餘〕：時段內有手動執行 → 當成有跑、不報 10:57', not any('10:57' in n for n in ps.NOTES), ps.NOTES)

# 手動預跑不算 18:57（時段範圍外）
watch('2026-12-03T19:30:00', PUB_1202 + [D('2026-12-03T10:57:01'), D('2026-12-03T14:15:00')], FOL_1202 + [D('2026-12-03T12:30:03')])
ck('巡看：14:15 手動預跑不算 18:57 有跑 → 報', any('12/03 18:57' in n for n in ps.NOTES), ps.NOTES)

# 上一次巡看：只算成功跑完的
_P = [D('2026-12-02T10:57:01'), D('2026-12-02T18:57:01'), D('2026-12-03T10:57:01')]
_F = [S('2026-12-01T20:00:00'), D('2026-12-02T20:30:04')]           # 12-02 12:30 沒跑
watch('2026-12-03T12:07:02', _P, _F + [S('2026-12-02T13:00:00', 'failure')])
ck('巡看：上一次巡看失敗不算，往前找 → 抓到 12-02 12:30 沒跑', [n for n in ps.NOTES if '12/02 12:30' in n] and len(ps.NOTES) == 1, ps.NOTES)
watch('2026-12-03T12:07:02', _P, _F + [S('2026-12-02T13:00:00')])
ck('巡看：上一次成功在 12-02 13:00 → 12:30 那個時段歸它管，不重報', not ps.NOTES, ps.NOTES)

# 中間停太久
watch('2026-12-03T12:07:02', [D('2026-12-03T10:57:01')], [S('2026-12-01T10:00:00')], queue=day_q('2026-12-03'))
ck('巡看：上一次巡看在 50 小時前 → 報「中間沒有巡看」', len(ps.NOTES) == 1 and '沒有巡看' in ps.NOTES[0], ps.NOTES)
watch('2026-12-03T12:07:02', [D('2026-12-03T10:57:01')], [S('2026-12-02T06:57:00')], queue=day_q('2026-12-03'))
ck('巡看：上一次巡看在 29 小時前 → 不報「中間沒有巡看」', not ps.NOTES, ps.NOTES)

# 讀不到執行紀錄、那天沒有文
watch('2026-12-03T13:30:00', [], [], status=500)
ck('巡看：讀不到執行紀錄 → 不推（只寫摘要）', not ps.NOTES and any('讀不到' in s for s in ps.SUMMARY), (ps.NOTES, ps.SUMMARY))
watch('2026-12-03T13:30:00', [], [S('2026-12-02T20:00:00')], queue=[])
ck('巡看：那天沒有排程的文 → 不檢查、不推', not ps.NOTES, ps.NOTES)

# 排程巡看用自己的併發群組（GitHub：同群組新排進來的會取消原本在等的那一個，不能讓巡看擠掉補發）
_fol_yml = open(os.path.join(HERE, '..', '.github', 'workflows', 'publish-followup.yml'), encoding='utf-8').read()
ck('workflow：排程巡看不跟發文同一個併發群組',
   "github.event_name == 'schedule' && 'threads-watch' || 'threads-publish'" in _fol_yml, 'publish-followup.yml concurrency')

# 13b 空跑：昨天的 pending 不再報「晚了」（空跑不寫佇列，昨天那筆永遠是 pending）
w = World([entry(when='2026-10-28T11:00:00+08:00')], T1057)
run(w, 'dry', 'publish')
ck('空跑只看今天：昨天的不報晚', not ps.NOTES, ps.NOTES)

# 14 空跑模式下任何寫佇列的呼叫都會被擋
ps.MODE, ps.CROSS_MODE = 'dry', 'dry'
try:
    ps.write_scheduled_file([], None, 'x')
    ck('空跑寫佇列會丟錯', False)
except RuntimeError:
    ck('空跑寫佇列會丟錯', True)

# 16 19:00 跨發（RCF-295）：11:00 空跑、19:00 正式同時存在
CROSS = ['跨發標題\n\u200b\n第一格', '第二格']
A1100 = '2026-11-08T11:00:00+08:00'
A1900 = '2026-11-08T19:00:00+08:00'
T1857 = datetime(2026, 11, 8, 18, 57, tzinfo=pc.TW)
T1057B = datetime(2026, 11, 8, 10, 57, tzinfo=pc.TW)
T2030 = datetime(2026, 11, 8, 20, 30, tzinfo=pc.TW)


def two(status19='pending'):
    return [entry('m', A1100), entry('x', A1900, cells=CROSS, source=ps.CROSS_SOURCE, status=status19)]


w = World(two(), T1857)
run(w, 'dry', 'publish', cross='live')
q = {e['id']: e for e in w.files[ps.FILE_PATH]}
ck('18:57：不把 11:00 那筆報成晚了（每天假警報）', not ps.NOTES, ps.NOTES)
ck('18:57：跨發真的發出', q['x']['status'] == 'published' and q['x'].get('readback', {}).get('ok') is True, q['x'])
ck('18:57：11:00 空跑那筆不被動到', q['m']['status'] == 'pending' and 'error' not in q['m'], q['m'])
ck('18:57：串成一串', [r for _, r in w.containers] == [None, 'p1'], w.containers)

w = World(two(), T1857)
run(w, 'dry', 'publish', cross='dry')
ck('兩邊都空跑：18:57 不報晚、不寫佇列', not ps.NOTES and ps.FILE_PATH not in w.puts, (ps.NOTES, w.puts))
ck('兩邊都空跑：18:57 只處理跨發', [r['entry'] for r in w.files[ps.DRY_LOG_PATH]] == ['x'], w.files[ps.DRY_LOG_PATH])

w = World(two(), T1057B)
run(w, 'dry', 'publish', cross='live')
ck('10:57：跨發還沒到時間不碰', {e['id']: e['status'] for e in w.files[ps.FILE_PATH]} == {'m': 'pending', 'x': 'pending'} and not w.published)
ck('10:57：11:00 照舊空跑', [r['entry'] for r in w.files[ps.DRY_LOG_PATH]] == ['m'], w.files[ps.DRY_LOG_PATH])

own1100 = [{'id': 'R', 'text': CELLS[0], 'timestamp': '2026-11-08T03:00:00+0000', 'permalink': 'x'}]
rep1100 = [{'id': 'a', 'text': CELLS[1], 'timestamp': '1', 'root_post': {'id': 'R'}, 'replied_to': {'id': 'R'}},
           {'id': 'b', 'text': CELLS[2], 'timestamp': '2', 'root_post': {'id': 'R'}, 'replied_to': {'id': 'a'}}]
w = World(two(), T2030, own_posts=own1100, replies=rep1100)
run(w, 'dry', 'compare', cross='live')
ck('20:30：跨發沒發 → 觸發補發', w.dispatches and 'publish-scheduled.yml' in w.dispatches[0][0] and any('19:00' in n for n in ps.NOTES), (w.dispatches, ps.NOTES))
ck('20:30：不再比一次 11:00', not w.files[ps.DRY_LOG_PATH], w.files[ps.DRY_LOG_PATH])

w = World(two('published'), T2030)
run(w, 'dry', 'compare', cross='live')
ck('20:30：跨發已發 → 不補、不推', not w.dispatches and not ps.NOTES, (w.dispatches, ps.NOTES))

w = World([entry('x', '2026-11-07T19:00:00+08:00', cells=CROSS, source=ps.CROSS_SOURCE)], T1057B)
run(w, 'dry', 'publish', cross='live')
ck('昨天的跨發沒發：標 failed 並推', w.files[ps.FILE_PATH][0]['status'] == 'failed' and any('晚超過' in n for n in ps.NOTES), ps.NOTES)

w = World(two(), T1857, own_posts=[{'id': 'h', 'text': '跨發標題\n\u200b\n手發', 'timestamp': '2026-11-08T10:50:00+0000', 'permalink': 'x'}])
run(w, 'dry', 'publish', cross='live')
ck('您已手發那篇：跨發取消、不重發', not w.published and {e['id']: e['status'] for e in w.files[ps.FILE_PATH]}['x'] == 'cancelled')

w = World(two(), T1057B)
run(w, 'dry', 'preflight', cross='live')
ck('預跑：只建容器、不發布、不寫佇列', len(w.containers) == 5 and not w.published and ps.FILE_PATH not in w.puts, (w.containers, w.puts))
ck('預跑：11:00 原創也預跑（2026-11-06，切正式前）', sum(t.startswith('標題行') for t, _ in w.containers) == 1
   and sum(t.startswith('跨發') for t, _ in w.containers) == 1, w.containers)
ck('預跑：正常不推', not ps.NOTES, ps.NOTES)

w = World([entry('m', A1100, status='cancelled'), entry('far', '2026-11-19T11:00:00+08:00'),
           entry('x', A1900, cells=CROSS, source=ps.CROSS_SOURCE)], T1057B)
run(w, 'dry', 'preflight', cross='live')
ck('預跑：已取消的不挑、超過 10 天的不挑', len(w.containers) == 2 and all(not t.startswith('標題行') for t, _ in w.containers),
   w.containers)

bad = entry('x', A1900, cells=CROSS, source=ps.CROSS_SOURCE)
bad['posts'][1]['content'] = '被偷改'
w = World([bad], T1857)
run(w, 'dry', 'publish', cross='live')
ck('跨發雜湊不符：不發、標 failed', not w.published and w.files[ps.FILE_PATH][0]['status'] == 'failed' and any('核准' in n for n in ps.NOTES), ps.NOTES)

w = World(two(), T1857)
run(w, 'live', 'publish', cross='dry')
ck('反向（11:00 正式、跨發空跑）：跨發不發', not w.published and w.files[ps.FILE_PATH][1]['status'] == 'pending')

# 17 發布前查容器狀態（HQ 2026-11-06 Threads 排程評估 L2）
w = World([entry()], T1057)
w.cstatus = {'*': ['FINISHED']}
run(w, 'live', 'publish')
ck('L2：每格發布前都查了狀態', w.status_checks == ['c1', 'c2', 'c3'], w.status_checks)
ck('L2：全 FINISHED 照常發完', w.files[ps.FILE_PATH][0]['status'] == 'published' and len(w.published) == 3)

w = World([entry()], T1057)
w.cstatus = {'c1': ['IN_PROGRESS', 'IN_PROGRESS', 'FINISHED'], '*': ['FINISHED']}
run(w, 'live', 'publish')
ck('L2：IN_PROGRESS 會再查，好了才發', w.status_checks.count('c1') == 3 and len(w.published) == 3, w.status_checks)

w = World([entry()], T1057)
w.cstatus = {'c2': ['ERROR'], '*': ['FINISHED']}
run(w, 'live', 'publish')
q = w.files[ps.FILE_PATH][0]
ck('L2：第 2 格容器 ERROR → 不發這格、停在 1 格', len(w.published) == 1 and q['status'] == 'partially_published'
   and q.get('published_count') == 1, (w.published, q.get('status'), q.get('error')))
ck('L2：錯誤訊息寫出容器狀態', 'container ERROR' in (q.get('error') or ''), q.get('error'))

w = World([entry()], T1057)
w.cstatus = {'c1': ['ERROR'], '*': ['FINISHED']}
run(w, 'live', 'publish')
q = w.files[ps.FILE_PATH][0]
ck('L2：第 1 格就 ERROR → 一格都不發、標 failed', not w.published and q['status'] == 'failed', (q.get('status'), q.get('error')))

w = World([entry()], T1057)
w.cstatus = {'c1': ['IN_PROGRESS'], '*': ['FINISHED']}
run(w, 'live', 'publish')
ck('L2：一直 IN_PROGRESS 到上限 → 不發', not w.published and
   w.status_checks.count('c1') == 1 + (ps.CONTAINER_MAX_WAIT_S - ps.CONTAINER_WAIT_S) // ps.CONTAINER_POLL_S, w.status_checks)

w = World([entry()], T1057)
run(w, 'live', 'publish')
ck('L2：讀不到狀態 → 照舊發（不新增失敗點）', len(w.published) == 3 and w.files[ps.FILE_PATH][0]['status'] == 'published')

w = World(two(), T1857)
w.cstatus = {'*': ['FINISHED']}
run(w, 'dry', 'preflight', cross='live')
ck('L2 預跑：建完逐格查狀態、不發布', len(w.status_checks) == 2 and not w.published, w.status_checks)
ck('L2 預跑：摘要有狀態合計', any('FINISHED 2' in s for s in ps.SUMMARY), ps.SUMMARY)
w = World(two(), T1857)
w.cstatus = {'*': ['ERROR']}
run(w, 'dry', 'preflight', cross='live')
ck('L2 預跑：狀態 ERROR 算有問題並推', any('預跑' in n for n in ps.NOTES) and not w.published, ps.NOTES)

# 18 送出出錯≠沒發出（HQ tasks L125，2026-12-16 6C 查照差異版第 4 版，Tim「按照你的建議，執行」）
#    官方 troubleshooting 頁：容器 PUBLISHED＝已發出；對 PUBLISHED 的容器再送 threads_publish 只回原編號、不重發。
#    舊版：第 1 格送出逾時一律寫「沒有發出任何內容」、第 N 格就停；這一段在舊版會失敗。
import socket  # noqa: E402
import urllib.error  # noqa: E402


def http_err(code):
    return urllib.error.HTTPError('https://graph.threads.net/x', code, 'err', {}, None)


class World2(World):
    """發布動作照劇本走：'ok'／('posted', 例外)＝其實發出了但回錯／('lost', 例外)＝沒發出且回錯。
    容器狀態依實況：已發出 PUBLISHED，否則 FINISHED；unreadable 裡的容器一律讀不到。"""
    def __init__(self, *a, publish_script=(), create_raise=(), unreadable=(), **k):
        super().__init__(*a, **k)
        self.publish_script = list(publish_script)
        self.create_raise = list(create_raise)
        self.unreadable = set(unreadable)
        self.pub_by_cid, self.text_of, self.ctext = {}, {}, {}
        self.publish_calls = 0

    def threads_post(self, endpoint, params):
        if endpoint.endswith('/threads'):
            if self.create_raise:
                e = self.create_raise.pop(0)
                if e:
                    raise e
            cid = f'c{len(self.containers) + 1}'
            self.containers.append((params['text'], params.get('reply_to_id')))
            self.ctext[cid] = params['text']
            return {'id': cid}
        if endpoint.endswith('/threads_publish'):
            self.publish_calls += 1
            cid = params['creation_id']
            if cid in self.pub_by_cid:                # 官方：同一個容器再送只回原編號
                return {'id': self.pub_by_cid[cid]}
            act = self.publish_script.pop(0) if self.publish_script else 'ok'
            if act == 'ok' or act[0] == 'posted':
                pid = f'p{len(self.published) + 1}'
                self.published.append(pid)
                self.pub_by_cid[cid] = pid
                self.text_of[pid] = self.ctext[cid]
                if act != 'ok':
                    raise act[1]
                return {'id': pid}
            raise act[1]
        return {}

    def threads_get(self, path, token=None, opener=None):
        pid = path[1:].split('?')[0]
        if 'fields=status' in path and not path.startswith('/me'):
            self.status_checks.append(pid)
            if pid in self.unreadable:
                return {}
            return {'status': 'PUBLISHED' if pid in self.pub_by_cid else 'FINISHED'}
        if pid in self.text_of:
            return {'id': pid, 'text': self.text_of[pid], 'permalink': f'https://threads/{pid}'}
        return super().threads_get(path, token, opener)


def run2(w, mode, task, budget_over=False):
    run_args = (w, mode, task)
    real = getattr(ps, 'over_budget', None)      # getattr：舊版沒有這支，讓舊版對照也跑得完（逐項失敗而不是整支中斷）
    ps.over_budget = (lambda: True) if budget_over else (lambda: False)
    try:
        run(*run_args)
    except Exception as e:  # noqa: BLE001
        ck('6C 執行不中斷', False, repr(e)[:120])
    finally:
        ps.over_budget = real


def q0(w):
    return w.files[ps.FILE_PATH][0]


TO = socket.timeout('timed out')

# 18a 建容器 503 一次 → 重試後發完
w = World2([entry()], T1057, create_raise=[http_err(503)])
run2(w, 'live', 'publish')
ck('6C 建容器 503 → 重試後發完', q0(w)['status'] == 'published' and len(w.published) == 3, (q0(w)['status'], w.published))

# 18b 建容器 400 → 不重試、確定沒發出
w = World2([entry()], T1057, create_raise=[http_err(400)])
run2(w, 'live', 'publish')
ck('6C 建容器 400 → 不重試、標 failed', q0(w)['status'] == 'failed' and not w.containers and not w.published, q0(w))

# 18c 第 2 格送出逾時、其實已發出 → 查到 PUBLISHED → 再送拿回原編號 → 接著發完、不重複
w = World2([entry()], T1057, publish_script=['ok', ('posted', TO)])
run2(w, 'live', 'publish')
ck('6C 第 2 格逾時但已發出 → 接著發完、不重複', q0(w)['status'] == 'published' and len(w.published) == 3
   and q0(w).get('post_ids') == ['p1', 'p2', 'p3'] and q0(w).get('readback', {}).get('ok') is True, (q0(w), w.published))
ck('6C 第 2 格逾時但已發出 → 不推「沒發出」', not any('沒有發出' in n for n in ps.NOTES), ps.NOTES)

# 18d 第 1 格送出 503、其實沒發出 → FINISHED → 再送一次發出
w = World2([entry()], T1057, publish_script=[('lost', http_err(503))])
run2(w, 'live', 'publish')
ck('6C 第 1 格 503 沒發出 → 再送一次、發完', q0(w)['status'] == 'published' and len(w.published) == 3, (q0(w), w.published))

# 18e 第 1 格送出 400 兩次、容器仍 FINISHED → 確定沒發出、標 failed
w = World2([entry()], T1057, publish_script=[('lost', http_err(400)), ('lost', http_err(400))])
run2(w, 'live', 'publish')
ck('6C 送出 400 兩次 → failed、通知寫已確認沒發出', q0(w)['status'] == 'failed' and not w.published
   and any('已確認沒有發出' in n for n in ps.NOTES), (q0(w), ps.NOTES))

# 18f 第 2 格送出逾時、容器狀態一直讀不到 → 改回 pending＋resume、通知「先不要手動發」
w = World2([entry()], T1057, publish_script=['ok', ('posted', TO)], unreadable={'c2'})
run2(w, 'live', 'publish')
q = q0(w)
ck('6C 查不出 → pending＋resume', q['status'] == 'pending' and q.get('resume') == {'cell': 2, 'cid': 'c2'}
   and q.get('post_ids') == ['p1'], q)
ck('6C 查不出 → 發布前 1 次＋送出後 5 次', w.status_checks.count('c2') == 1 + getattr(ps, 'CONFIRM_MAX_CHECKS', 5), w.status_checks)
ck('6C 查不出 → 通知「先不要手動發」', any('先不要手動發' in n for n in ps.NOTES), ps.NOTES)

# 18g 接著 12:30 補發：c2 讀得到了、是 PUBLISHED → 拿回 p2、接著發第 3 格、清掉 resume
w.now, w.unreadable = T1230, set()
before = len(w.published)
run2(w, 'live', 'publish')
q = q0(w)
ck('6C 補發接手：PUBLISHED → 只發剩下 1 格', q['status'] == 'published' and len(w.published) == before + 1
   and q.get('post_ids') == ['p1', 'p2', 'p3'] and q.get('resume') is None, (q, w.published))
ck('6C 補發接手：第 3 格接在第 2 格後面', w.containers[-1][1] == 'p2', w.containers)
ck('6C 補發接手：讀回一致', q.get('readback', {}).get('ok') is True, q.get('readback'))

# 18h 接手時那一格其實沒發出（FINISHED）→ 這次才發出、接著發完
e = entry(status='pending')
e.update(post_ids=['p1'], resume={'cell': 2, 'cid': 'c2'})
w = World2([e], T1230)
w.containers = [(CELLS[0], None), (CELLS[1], 'p1')]
w.ctext = {'c1': CELLS[0], 'c2': CELLS[1]}
w.published, w.pub_by_cid, w.text_of = ['p1'], {'c1': 'p1'}, {'p1': CELLS[0]}
run2(w, 'live', 'publish')
q = q0(w)
ck('6C 接手 FINISHED → 那一格這次發出、發完', q['status'] == 'published' and q.get('post_ids') == ['p1', 'p2', 'p3'], (q, w.published))

# 18i 超過整次預算 → 第 1 格前就停、pending＋resume（cid 空）；接手時從第 1 格發
w = World2([entry()], T1057)
run2(w, 'live', 'publish', budget_over=True)
q = q0(w)
ck('6C 超過預算 → 不開始、pending＋resume', q['status'] == 'pending' and not w.published
   and q.get('resume') == {'cell': 1, 'cid': None}, q)
w.now = T1230
run2(w, 'live', 'publish')
ck('6C 預算停下後接手 → 從第 1 格發完', q0(w)['status'] == 'published' and len(w.published) == 3, q0(w))

# 18j 帶 resume、到 18:57 已晚超過 2 小時 → partially_published、通知「不確定、不要直接重發」
e = entry(status='pending')
e.update(post_ids=['p1'], resume={'cell': 2, 'cid': 'c2'})
w = World2([e], datetime(2026, 10, 29, 18, 57, tzinfo=pc.TW))
run2(w, 'live', 'publish')
ck('6C 帶 resume 晚了 → partially_published、不寫「不發」', q0(w)['status'] == 'partially_published'
   and any('不要直接重發' in n for n in ps.NOTES) and not any('，不發（' in n for n in ps.NOTES), (q0(w), ps.NOTES))

# 18k 發前查近 48 小時出錯 → 不發、保持 pending、推通知（舊版會直接中斷整次執行）
w = World2([entry()], T1057)
_g = w.threads_get
w.threads_get = lambda path, token=None, opener=None: (_ for _ in ()).throw(http_err(500)) if path.startswith('/me/threads?') else _g(path, token, opener)
run2(w, 'live', 'publish')
ck('6C 發前查重出錯 → 不發、保持 pending', not w.published and q0(w)['status'] == 'pending'
   and any('查不了' in n for n in ps.NOTES), (q0(w), ps.NOTES))

# 18l 正式比對：帶 resume 的那則 → 觸發補發、通知寫「先確認再接著發」
e = entry(status='pending')
e.update(post_ids=['p1'], resume={'cell': 2, 'cid': 'c2'})
w = World2([e], T1230)
run2(w, 'live', 'compare')
ck('6C 比對：帶 resume → 觸發補發、通知寫先確認', w.dispatches and any('先確認再接著發' in n for n in ps.NOTES), (w.dispatches, ps.NOTES))

# 15 預設參數不可綁死連網函式（HQ tasks「看板禁止連網守衛擋不到 threads_get」，2026-10-30）：
#    `opener=urllib.request.urlopen` 在定義時就綁死真函式，守衛換的是模組屬性，換不到它
ck('前面所有情境都沒有嘗試連網', not NET_ATTEMPTS, NET_ATTEMPTS)
import inspect  # noqa: E402
REAL = (('publish_controls.threads_get', REAL_THREADS_GET, ('/me', 't')),
        ('notify_line.line_quota_used', REAL_LINE_QUOTA, ('t',)),
        ('notify_line.line_push', REAL_LINE_PUSH, ('t', 'u', 'x')))
for name, fn, _ in REAL:
    ck(f'{name} 的 opener 預設值是 None（呼叫時才取連網函式）',
       inspect.signature(fn).parameters['opener'].default is None)
pc.urllib.request.urlopen = _no_network
for name, fn, args in REAL:
    if inspect.signature(fn).parameters['opener'].default is not None:
        ck(f'{name} 不帶 opener 會被守衛擋下', False, '預設值綁死，略過實呼叫以免真的連網')
        continue
    before = len(NET_ATTEMPTS)
    try:
        fn(*args)
        blocked = False
    except RuntimeError:
        blocked = True
    ck(f'{name} 不帶 opener 會被守衛擋下', blocked and len(NET_ATTEMPTS) == before + 1, NET_ATTEMPTS[before:])

# 2026-12-01（HQ reports/line-push-review-2026-12.md 第 2 步）：週日空跑週彙總——這週沒有空跑紀錄就不送（不分 MODE）；
#   舊版 MODE=live 時沒有紀錄也送「空跑 0 次」，這一段在舊版會失敗
_real_read, _real_mode = ps.read_json_file, ps.MODE
_sun = datetime.fromisoformat('2026-11-29T05:00:00+08:00')
try:
    for mode in ('live', 'dry'):
        ps.MODE = mode
        ps.read_json_file = lambda p: ([], None)
        ps.NOTES.clear()
        ps.weekly_digest(_sun)
        ck(f'週彙總：{mode} 模式、這週沒有空跑紀錄 → 不送', ps.NOTES == [], ps.NOTES)
    ps.MODE = 'live'
    ps.read_json_file = lambda p: ([{'date': '2026-11-28', 'task': 'publish'}], None)
    ps.NOTES.clear()
    ps.weekly_digest(_sun)
    ck('週彙總：這週有空跑紀錄（例：19:00 跨發還在空跑）→ 照送', len(ps.NOTES) == 1 and '空跑 1 次' in ps.NOTES[0], ps.NOTES)
finally:
    ps.read_json_file, ps.MODE = _real_read, _real_mode
    ps.NOTES.clear()

print('合計：' + ('全部通過' if not FAILS else f'{FAILS} 項失敗'))
sys.exit(1 if FAILS else 0)
