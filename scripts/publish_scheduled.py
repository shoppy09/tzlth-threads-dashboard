"""
publish_scheduled.py — Threads 排程發文（看板 A-28）

2026-10-28 改版（HQ RCF-278，tasks「Threads 日更改由看板排程發出」；HQ routine-automation-sop.md 第五、六節）：
  - 模式 PUBLISH_MODE＝dry（空跑：不寫佇列、不發文，只產出「會發什麼」與比對）／live（真的發）。預設 dry。
  - 工作 TASK：
      publish  10:57 由 QStash 觸發（publish-scheduled.yml）；5 分鐘內到期的拿出來，等到排程時間才發（才拿租約，
               等待期間看板「取消」鈕仍有效）
      compare  12:30 由 QStash 觸發（publish-followup.yml）：dry＝讀 Tim 手發的那串逐格比對；
               live＝當天還沒發的觸發 publish 補發一次（晚 2 小時內），⛔ 補發也只在 publish-scheduled.yml 裡發，
               所以「停用 publish-scheduled.yml」（schedule_control.py pause A-28）＝全部停住
      watch    GitHub 自己的排程（publish-followup.yml；cron 04:30 UTC，2026-10-28～11-05 實際在台灣 18:30～20:44 才跑）：
               只看不發——QStash 四個觸發時段有沒有跑（2026-12-03 起逐時段、從上一次成功巡看回看，見 WATCH_SLOTS）、
               到期的文還沒發、週日彙總、token 到期提醒
      probe    手動：驗 token、回覆權限（threads_publishing_limit 需 threads_manage_replies）、建一個不發布的容器
      preflight 手動：未來 10 天的 19:00 跨發逐格建不發布的容器（上線前與每批核准後驗 API 收不收；不發文、不寫佇列）
  - 2026-11-05（HQ RCF-295）19:00 FB 跨發併入同一條路：佇列 source＝hq-fb-cross，模式看 CROSS_PUBLISH_MODE（Tim 裁直接上線，
    不空跑，改預跑＋A-09 每日核對）；11:00 原創仍看 PUBLISH_MODE。QStash 另加 18:57 發文、20:30 補發
  - 控制：a 核准雜湊／b 每次 1 則 ≤10 格、晚 2 小時不發／c 租約＋發前看近 48 小時首行／d 存每格編號讀回／
          e 停用 workflow／f notify_line.py／g tests/test_publish_scheduled.py（見 publish_controls.py 檔頭）

State machine（沿用 2026-10-18 B38）：
  pending → in_progress（租約）→ published／partially_published／failed
  pending → cancelled（Tim 在看板取消；或發前發現已手動發過）
  in_progress 逾時 → failed（不自動重發：可能已發出，交給人確認）
  發到一半失敗 → partially_published，不自動重試（重試會重複發前幾格），推 LINE 附已發格數
  2026-12-16（HQ tasks L125，6C）：送出出錯先查容器狀態（PUBLISHED 再送一次拿回原編號、FINISHED 再送一次）；
    查不出 或 超過整次預算 RUN_BUDGET_S → in_progress → pending＋resume｛cell, cid｝＋post_ids，補發那次先確認那一格再接著發；
    晚超過 2 小時仍帶 resume → partially_published／failed，通知寫「不確定，請確認，不要直接重發」
"""

import json
import os
import sys
import time
import urllib.request
import urllib.error
import urllib.parse
from base64 import b64decode, b64encode
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import publish_controls as pc  # noqa: E402
import notify_line  # noqa: E402

GITHUB_TOKEN = os.environ.get('GITHUB_TOKEN')
THREADS_TOKEN = os.environ.get('THREADS_ACCESS_TOKEN')
MODE = os.environ.get('PUBLISH_MODE', 'dry').strip() or 'dry'
CROSS_MODE = os.environ.get('CROSS_PUBLISH_MODE', 'dry').strip() or 'dry'   # 19:00 FB 跨發（source＝hq-fb-cross，RCF-295）
CROSS_SOURCE = 'hq-fb-cross'
TASK = os.environ.get('TASK', 'publish').strip() or 'publish'
TOKEN_EXPIRES_ON = os.environ.get('THREADS_TOKEN_EXPIRES_ON', '')   # YYYY-MM-DD，換 token 時一起改 workflow
REPO = os.environ.get('GITHUB_REPOSITORY') or 'shoppy09/tzlth-threads-dashboard'
FILE_PATH = 'data/scheduled-posts.json'
DRY_LOG_PATH = 'data/publish-dry-log.json'
PUBLISH_WORKFLOW = 'publish-scheduled.yml'
FOLLOWUP_WORKFLOW = 'publish-followup.yml'
TW_OFFSET = pc.TW
GRAPH_API = pc.GRAPH_API
HISTORY_DAYS = 30
DRY_LOG_KEEP = 60
LEASE_TIMEOUT_MINUTES = 20
WRITE_FAILURES = []
STATUS_UPDATE_RETRIES = 3
GET_TRANSIENT_RETRIES = 3
TRANSIENT_STATUSES = {502, 503, 504}
CONTAINER_WAIT_S = 30     # Meta 官方建議建立容器後平均等 30 秒再發布
CONTAINER_POLL_S = 10     # 30 秒後還在 IN_PROGRESS：每 10 秒再查（HQ 2026-11-06 L2）
CONTAINER_MAX_WAIT_S = 120  # 單格最多等 2 分鐘；租約 LEASE_TIMEOUT_MINUTES＝20 分鐘要容得下 6 格
# 2026-12-16（HQ tasks L125，6C 查照差異版第 4 版，Tim「按照你的建議，執行」）：送出出錯≠沒發出。
#   官方 troubleshooting 頁（查證 2026-12-16）：容器 status 有 PUBLISHED；對已 PUBLISHED 的容器再送 threads_publish
#   不會重發、會回原貼文編號；送出沒回編號時建議每分鐘查一次狀態、最多 5 分鐘。
CREATE_RETRY_WAITS = (30, 60)   # 建容器不會發文 ⇒ 5xx／連線錯／逾時可安全重試
CONFIRM_POLL_S = 60             # 送出出錯後查容器狀態的間隔（官方：每分鐘一次）
CONFIRM_MAX_CHECKS = 5          # 最多 5 次（官方：不超過 5 分鐘）
RUN_BUDGET_S = 16 * 60          # 整次執行的重試與確認預算：工作時限 25 分（publish-scheduled.yml）
                                #   − 10:57 起等到 11:00 的 3 分 − 預算到期後最後一格最多約 4～5 分 − 收尾
NOTES = []                # 本次要推給 Tim 的異常（最後一次合併推）
SUMMARY = []              # 寫進 Actions 摘要（公開 repo：只寫標題與結果，不寫全文以外的東西）

_USER_ID_CACHE = None
_RUN_T0 = time.monotonic()


def elapsed():
    return time.monotonic() - _RUN_T0


def over_budget():
    return elapsed() > RUN_BUDGET_S


class Uncertain(Exception):
    """送出出錯、查不出這一格有沒有發出。cid＝那一格的容器編號（24 小時內可再查）。"""
    def __init__(self, msg, cid=None):
        super().__init__(msg)
        self.cid = cid


def is_transient(e):
    """5xx、連線錯、逾時＝可重試；4xx＝內容或權限問題，重試沒用。"""
    if isinstance(e, urllib.error.HTTPError):
        return e.code >= 500
    return isinstance(e, (urllib.error.URLError, TimeoutError, ConnectionError, OSError))


def note(msg):
    NOTES.append(msg)
    print(f'::warning::{msg}', flush=True)


def summary(line):
    SUMMARY.append(line)
    print(line, flush=True)


def label(entry):
    d = (entry.get('scheduled_at') or '')[5:10].replace('-', '/')
    t = (entry.get('title') or pc.first_line((entry.get('posts') or [{}])[0].get('content', '')))[:12]
    return f'{d}〈{t}〉'


# ── GitHub API ───────────────────────────────────────────────────────────────

def gh_api(method, path, body_dict=None):
    url = path if path.startswith('http') else f'https://api.github.com{path}'
    body_bytes = json.dumps(body_dict).encode('utf-8') if body_dict is not None else None
    headers = {'Authorization': f'Bearer {GITHUB_TOKEN}', 'Accept': 'application/vnd.github+json',
               'User-Agent': 'tzlth-publisher'}
    if body_bytes:
        headers['Content-Type'] = 'application/json'
    attempts = GET_TRANSIENT_RETRIES if method == 'GET' else 1
    last_status, last_body = None, {}
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=body_bytes, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            try:
                last_status, last_body = e.code, json.loads(e.read())
            except Exception:  # noqa: BLE001
                last_status, last_body = e.code, {}
        except urllib.error.URLError as e:
            last_status, last_body = 599, {'error': str(e)}
        transient = last_status in TRANSIENT_STATUSES or last_status == 599
        if method == 'GET' and transient and attempt < attempts - 1:
            time.sleep(2 ** attempt)
            continue
        break
    return last_status, last_body


def read_json_file(path):
    status, body = gh_api('GET', f'/repos/{REPO}/contents/{path}')
    if status == 404:
        return [], None
    if status != 200:
        raise RuntimeError(f'GitHub read error {path}: {status} — {body}')
    return json.loads(b64decode(body['content'])), body['sha']


def write_json_file(path, data, sha, message):
    encoded = b64encode(json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8')).decode()
    payload = {'message': message, 'content': encoded}
    if sha:
        payload['sha'] = sha
    status, _ = gh_api('PUT', f'/repos/{REPO}/contents/{path}', payload)
    return status


def entry_mode(entry):
    return CROSS_MODE if entry.get('source') == CROSS_SOURCE else MODE


def any_live():
    return MODE == 'live' or CROSS_MODE == 'live'


def read_scheduled_file():
    return read_json_file(FILE_PATH)


def write_scheduled_file(posts, sha, message):
    if not any_live():
        raise RuntimeError('空跑模式不得寫佇列（SOP 第六節）')
    return write_json_file(FILE_PATH, posts, sha, message)


def append_dry_log(record):
    """空跑紀錄（不是佇列）：給週日彙總與空跑判讀用。"""
    for attempt in range(3):
        log, sha = read_json_file(DRY_LOG_PATH)
        log = (log or []) + [record]
        st = write_json_file(DRY_LOG_PATH, log[-DRY_LOG_KEEP:], sha,
                             f'[skip ci] dry-run log: {record.get("task")} {record.get("date")}')
        if st in (200, 201):
            return True
        time.sleep(2)
    WRITE_FAILURES.append('dry-log')
    print('::error::空跑紀錄寫不回 GitHub', flush=True)
    return False


def dispatch(workflow, inputs):
    st, body = gh_api('POST', f'/repos/{REPO}/actions/workflows/{workflow}/dispatches',
                      {'ref': 'master', 'inputs': inputs})
    return st in (200, 204), st, body


def list_runs(workflow, since):
    """since 之後建立的執行紀錄（每筆加 _t＝建立時間）；讀不到回 None。"""
    stamp = since.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    q = urllib.parse.quote(f'>={stamp}')
    st, body = gh_api('GET', f'/repos/{REPO}/actions/workflows/{workflow}/runs?created={q}&per_page=100')
    if st != 200:
        return None
    out = []
    for r in body.get('workflow_runs', []):
        try:
            r['_t'] = datetime.fromisoformat(r['created_at'].replace('Z', '+00:00'))
        except (KeyError, ValueError, AttributeError):
            continue
        out.append(r)
    return out


# ── Threads API ──────────────────────────────────────────────────────────────

def threads_post(endpoint, params):
    params['access_token'] = THREADS_TOKEN
    body = urllib.parse.urlencode(params).encode('utf-8')
    req = urllib.request.Request(f'{GRAPH_API}{endpoint}', data=body, method='POST',
                                 headers={'Content-Type': 'application/x-www-form-urlencoded'})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def threads_get(path):
    return pc.threads_get(path, THREADS_TOKEN)


def get_user_id():
    global _USER_ID_CACHE
    if _USER_ID_CACHE:
        return _USER_ID_CACHE
    me = threads_get('/me?fields=id,username')
    if 'id' not in me:
        raise RuntimeError(f'Could not get user ID: {me}')
    _USER_ID_CACHE = me['id']
    return _USER_ID_CACHE


def create_container(text, reply_to=None):
    params = {'text': text, 'media_type': 'TEXT'}
    if reply_to:
        params['reply_to_id'] = reply_to
    for i, wait in enumerate((0,) + CREATE_RETRY_WAITS):
        if wait:
            print(f'  建立容器出錯，{wait} 秒後重試（第 {i} 次）', flush=True)
            time.sleep(wait)
        try:
            c = threads_post(f'/{get_user_id()}/threads', params)
            break
        except Exception as e:  # noqa: BLE001
            if not is_transient(e) or i == len(CREATE_RETRY_WAITS) or over_budget():
                raise
    if 'id' not in c:
        raise RuntimeError(f'container failed: {c}')
    return c['id']


def container_status(cid):
    """回傳 (status, error_message)；讀不到回 (None, 原因)。官方值：FINISHED／IN_PROGRESS／ERROR／EXPIRED／PUBLISHED。"""
    try:
        r = threads_get(f'/{cid}?fields=status,error_message')
    except Exception as e:  # noqa: BLE001
        return None, str(e)[:120]
    return r.get('status'), r.get('error_message')


def wait_container(cid):
    """發布前確認容器好了（HQ 2026-11-06 Threads 排程評估 L2；官方文件：容器建立後平均等 30 秒，
    可查 status；這裡先等 30 秒再查，IN_PROGRESS 每 CONTAINER_POLL_S 秒再查，最多等到 CONTAINER_MAX_WAIT_S）。
    ERROR／EXPIRED／PUBLISHED → 不發布、丟例外（由呼叫端記成該格失敗，與既有「發到一半不重試」一致）。
    讀不到狀態（API 沒回 status 或連線錯）→ 照舊直接發布：不讓查狀態這一步變成新的失敗點。
    時間上限看整次預算 RUN_BUDGET_S（2026-12-16：佇列最多到 7 格、程式上限 10 格，舊的「6 格在租約內」算式已不成立）。"""
    time.sleep(CONTAINER_WAIT_S)
    st, err = poll_status(cid, CONTAINER_WAIT_S)
    if st == 'FINISHED':
        return
    if st is None:
        print(f'  container {cid} status unreadable（{err or "no status"}）→ publish as before', flush=True)
        return
    raise RuntimeError(f'container {st}: {err or ""}'.strip() if st != 'IN_PROGRESS'
                       else f'container still IN_PROGRESS after {CONTAINER_MAX_WAIT_S}s')


def poll_status(cid, waited=0):
    """IN_PROGRESS 就每 CONTAINER_POLL_S 秒再查，到 CONTAINER_MAX_WAIT_S 為止；回傳最後一次 (status, error)。"""
    while True:
        st, err = container_status(cid)
        if st != 'IN_PROGRESS' or waited >= CONTAINER_MAX_WAIT_S:
            return st, err
        time.sleep(CONTAINER_POLL_S)
        waited += CONTAINER_POLL_S


def send_publish(cid):
    r = threads_post(f'/{get_user_id()}/threads_publish', {'creation_id': cid})
    if 'id' not in r:
        raise RuntimeError(f'publish failed: {r}')
    return r['id']


def publish_container(cid):
    wait_container(cid)
    try:
        return send_publish(cid)
    except Exception as e:  # noqa: BLE001
        print(f'  送出出錯（{str(e)[:80]}）→ 查容器狀態確認有沒有發出', flush=True)
        return confirm_publish(cid, e)


def confirm_publish(cid, first_err):
    """送出出錯後確認（官方：每分鐘查一次、最多 5 分鐘）。回傳貼文編號；確定沒發出丟 RuntimeError；查不出丟 Uncertain。
    PUBLISHED → 同一個容器再送一次只回原編號（官方）；FINISHED → 還沒發出，再送一次；ERROR／EXPIRED → 沒發出。"""
    for _ in range(CONFIRM_MAX_CHECKS):
        if over_budget():
            break
        time.sleep(CONFIRM_POLL_S)
        st, _err = container_status(cid)
        if st in ('ERROR', 'EXPIRED'):
            raise RuntimeError(f'container {st} after publish error: {str(first_err)[:80]}')
        if st not in ('PUBLISHED', 'FINISHED'):
            continue                      # 讀不到或 IN_PROGRESS：下一分鐘再查
        try:
            return send_publish(cid)
        except Exception as e2:  # noqa: BLE001
            st2, _ = container_status(cid)
            if st == 'FINISHED' and st2 == 'FINISHED':
                raise RuntimeError(f'publish failed twice, container still FINISHED（沒發出）: {str(e2)[:80]}')
            if st2 in ('ERROR', 'EXPIRED'):
                raise RuntimeError(f'container {st2} after publish retry: {str(e2)[:80]}')
            raise Uncertain(f'container {st2 or st}, post id unknown: {str(e2)[:80]}', cid)
    raise Uncertain(f'publish error, status unconfirmed: {str(first_err)[:80]}', cid)


def publish_single_post(content, reply_text=None):
    """單篇（舊格式，保留給 API 直呼）。回傳 (post_id, reply_error)。"""
    post_id = publish_container(create_container(content))
    reply_error = None
    if reply_text and reply_text.strip():
        try:
            publish_container(create_container(reply_text.strip(), reply_to=post_id))
        except Exception as e:  # noqa: BLE001
            reply_error = str(e)
            print(f'::warning::首則留言發布失敗（主文已發出）：{e}', flush=True)
    return post_id, reply_error


def publish_thread(cells, ids=None):
    """回傳 (已發的編號列表, error_or_None, resume_or_None)。
    ids＝上一次已發出的格（接手時帶入）。確定失敗不重試（error）；查不出有沒有發出、或超過整次預算 → resume
    （{'cell': 第幾格, 'cid': 容器編號或 None}，由呼叫端改回 pending，下一次先確認那一格再接著發）。"""
    ids = list(ids or [])
    for c in cells[len(ids):]:
        n = len(ids) + 1
        if over_budget():
            return ids, f'cell_{n}_not_started: run budget', {'cell': n, 'cid': None}
        try:
            pid = publish_container(create_container(c, reply_to=ids[-1] if ids else None))
            ids.append(pid)
            print(f'  Published cell {len(ids)}: {pid}', flush=True)
        except Uncertain as e:
            return ids, f'cell_{n}_uncertain: {e}', {'cell': n, 'cid': e.cid}
        except Exception as e:  # noqa: BLE001
            return ids, f'cell_{n}_failed: {e}', None
        time.sleep(2)
    return ids, None, None


def resolve_resume(entry, cells, now):
    """接手上一次不確定的那一格。回傳 (已發編號, None) 或 (None, 判斷不了的原因)。"""
    r = entry.get('resume') or {}
    ids = list(entry.get('post_ids') or [])
    cid = r.get('cid')
    if cid:
        st, _ = container_status(cid)
        if st in ('PUBLISHED', 'FINISHED'):
            try:
                ids.append(send_publish(cid))        # PUBLISHED：回原編號；FINISHED：這次才發出
                return ids, None
            except Exception as e:  # noqa: BLE001
                return None, f'第 {len(ids) + 1} 格容器 {st}，再送仍出錯：{str(e)[:60]}'
        if st in ('ERROR', 'EXPIRED'):
            return ids, None                          # 那一格沒發出，從那一格重建
        if not ids:                                   # 讀不到狀態：第 1 格才有首行可查
            try:
                dup = pc.already_posted(cells[0], THREADS_TOKEN, now)
            except Exception as e:  # noqa: BLE001
                return None, f'容器狀態讀不到、查首行也出錯：{str(e)[:60]}'
            return ([dup['id']] if dup else ids), None
        return None, f'第 {len(ids) + 1} 格容器狀態讀不到'
    return ids, None                                  # 預算到期停下：那一格還沒開始，從那一格發


# ── 租約與狀態（live 才會呼叫）────────────────────────────────────────────────

def now_tw():
    return datetime.now(TW_OFFSET)


def now_tw_iso():
    return now_tw().isoformat()


ZOMBIE_ERROR = ('租約逾時（發文中斷）：可能已發出、也可能沒發出。請到 Threads 確認；'
                '沒發出再重新排程（為避免重複發文，系統不自動重試）')


def reset_zombie_leases(posts):
    now = now_tw()
    changed = False
    for p in posts:
        if p.get('status') != 'in_progress':
            continue
        lease_str = p.get('lease_acquired_at')
        try:
            stale = (not lease_str) or (now - pc.parse_ts(lease_str)).total_seconds() > LEASE_TIMEOUT_MINUTES * 60
        except Exception as e:  # noqa: BLE001
            print(f'  Lease parse error on {p["id"][:8]}: {e}', flush=True)
            continue
        if stale:
            p['status'] = 'failed'
            p['error'] = ZOMBIE_ERROR
            p['failed_at'] = now_tw_iso()
            p.pop('lease_acquired_at', None)
            changed = True
            note(f'Threads 排程 {label(p)} 發文中斷（租約逾時），可能已發出，請到 Threads 確認')
    return changed


def acquire_lease(entry_id):
    posts, sha = read_scheduled_file()
    target = next((p for p in posts if p.get('id') == entry_id), None)
    if not target or target.get('status') != 'pending':
        return False
    target['status'] = 'in_progress'
    target['lease_acquired_at'] = now_tw_iso()
    return write_scheduled_file(posts, sha, f'lease: claim {entry_id[:8]}') in (200, 201)


def update_entry(entry_id, final_status, **kw):
    for attempt in range(STATUS_UPDATE_RETRIES):
        posts, sha = read_scheduled_file()
        target = next((p for p in posts if p.get('id') == entry_id), None)
        if not target:
            print(f'  Status update: entry {entry_id[:8]} not found', flush=True)
            return False
        target['status'] = final_status
        target.pop('lease_acquired_at', None)
        stamp = {'published': 'published_at', 'partially_published': 'published_at',
                 'failed': 'failed_at', 'cancelled': 'cancelled_at'}.get(final_status)
        if stamp:
            target[stamp] = now_tw_iso()
        if final_status == 'published':
            target['error'] = None
        for k, v in kw.items():
            target[k] = v
        st = write_scheduled_file(posts, sha, f'status: {entry_id[:8]} → {final_status}')
        if st in (200, 201):
            return True
        print(f'  Status update SHA conflict (attempt {attempt + 1}/{STATUS_UPDATE_RETRIES})', flush=True)
        time.sleep(2)
    print(f'::error::最終狀態寫不回 GitHub：{entry_id[:8]} → {final_status}', flush=True)
    WRITE_FAILURES.append(f'status {entry_id[:8]}')
    return False


def cleanup_old_records():
    posts, sha = read_scheduled_file()
    cutoff_iso = (now_tw() - timedelta(days=HISTORY_DAYS)).isoformat()

    def keep(p):
        if p.get('status') in ('pending', 'in_progress'):
            return True
        ts = p.get('published_at') or p.get('failed_at') or p.get('cancelled_at') or p.get('created_at', '')
        return ts >= cutoff_iso

    new_posts = [p for p in posts if keep(p)]
    if len(new_posts) == len(posts):
        return
    st = write_scheduled_file(new_posts, sha, f'chore: cleanup records older than {HISTORY_DAYS} days')
    if st not in (200, 201):
        print(f'::warning::清理舊紀錄寫回失敗（HTTP {st}），下次再清', flush=True)


# ── 各工作 ───────────────────────────────────────────────────────────────────

def cells_of(entry):
    return [p.get('content', '') for p in sorted(entry.get('posts', []), key=lambda p: p.get('seq', 0))]


def token_ok():
    try:
        me = threads_get('/me?fields=id,username')
        return 'id' in me, me.get('username', '')
    except Exception as e:  # noqa: BLE001
        return False, str(e)[:120]


def reply_permission_ok():
    """threads_publishing_limit 需要 threads_manage_replies：查得到＝能發串文第 2 格以後。只讀、不發文。
    2026-10-29（HQ tasks「看板排程面板改善」F）：原本只看回應有沒有 `data`，沒有回覆權限時 API 可能照樣回 data、
    只是不給 reply_config ⇒ 改成 reply_config 真的有回來才算有。10-28 兩次 probe 實際回應有 reply_config（quota_total 1000）。"""
    try:
        r = threads_get('/me/threads_publishing_limit?fields=quota_usage,config,reply_quota_usage,reply_config')
        ok = any(isinstance(d, dict) and d.get('reply_config') for d in (r.get('data') or []))
        return ok, r
    except urllib.error.HTTPError as e:
        return False, f'HTTP {e.code} {e.read()[:200]!r}'
    except Exception as e:  # noqa: BLE001
        return False, str(e)[:200]


def preflight():
    ok, who = token_ok()
    if not ok:
        note(f'Threads token 失效或讀不到（{who}），今天的排程不會發。請換 token（4 個落點，HQ projects/SYS-02-threads.md §B）')
        return False
    summary(f'- token：有效（@{who}）')
    return True


def run_publish():
    now = now_tw()
    posts, sha = read_scheduled_file()
    if any_live() and reset_zombie_leases(posts):
        if write_scheduled_file(posts, sha, 'chore: mark zombie leases failed') not in (200, 201):
            WRITE_FAILURES.append('zombie')
        posts, sha = read_scheduled_file()
    def keep(e):
        # 空跑不寫佇列 ⇒ 過了時間的 pending 永遠是 pending：昨天的不看（否則之後每天都報「晚了不發」，2026-10-28 實作時撈出）；
        # 今天已過時段的也不看（否則 18:57 那次會把 11:00 那筆報成晚了，每天一則假警報，RCF-295）
        if entry_mode(e) == 'live':
            return True
        if (e.get('scheduled_at') or '')[:10] != now.date().isoformat():
            return False
        try:
            return now - pc.parse_ts(e['scheduled_at']) <= timedelta(minutes=pc.LATE_MAX_MINUTES)
        except Exception:  # noqa: BLE001
            return True
    posts = [e for e in posts if keep(e)]
    ready, late, deferred = pc.classify_due(posts, now)
    for e, why in late:
        if e.get('resume'):
            # 上一次有一格不確定或停在預算：可能已發出一部分 ⇒ 不能寫「不發」（2026-12-16 6C）
            got = len(e.get('post_ids') or [])
            msg = (f'Threads 排程 {label(e)} 上次第 {e["resume"].get("cell")} 格不確定有沒有發出，已晚超過 '
                   f'{pc.LATE_MAX_MINUTES // 60} 小時不再接手。已確定發出 {got} 格，請到 Threads 確認，不要直接重發')
            note(msg)
            if entry_mode(e) == 'live':
                update_entry(e['id'], 'partially_published' if got else 'failed', error=msg)
            continue
        msg = f'Threads 排程 {label(e)} 已晚超過 {pc.LATE_MAX_MINUTES // 60} 小時，不發（{why}）'
        note(msg)
        if entry_mode(e) == 'live':
            update_entry(e['id'], 'failed', error=msg)
    for e in deferred:
        note(f'Threads 排程 {label(e)} 超過單次上限 {pc.MAX_PER_RUN} 則，延到下一次（補發那次會補）')
    if not ready:
        summary('- 沒有到期的排程')
        if any_live():
            cleanup_old_records()
        return
    if not preflight():
        return
    for entry in ready:
        cells = cells_of(entry)
        ok, code, why = pc.check_entry(entry)
        summary(f'### {label(entry)}｜{len(cells)} 格｜檢查：{"通過" if ok else why}')
        if not ok:
            note(f'Threads 排程 {label(entry)} 不發：{why}')
            if entry_mode(entry) == 'live':
                update_entry(entry['id'], 'failed', error=f'{code}: {why}')
            continue
        if entry_mode(entry) != 'live':
            run_publish_dry(entry, cells, now)
            continue
        resuming = bool(entry.get('resume'))
        if not resuming:
            try:
                dup = pc.already_posted(cells[0], THREADS_TOKEN, now)
            except Exception as e:  # noqa: BLE001
                # 查不了近 48 小時有沒有發過 ⇒ 不發、保持 pending（補發那次會再試；2026-12-16 6C）
                note(f'Threads 排程 {label(entry)} 發前查不了近 48 小時的貼文（{str(e)[:60]}），這次先不發，補發那次會再試')
                continue
            if dup:
                update_entry(entry['id'], 'cancelled', error=f'already_posted: {dup.get("permalink", "")}')
                note(f'Threads 排程 {label(entry)} 近 48 小時已有首行相同的貼文，不重發')
                continue
        wait = (pc.parse_ts(entry['scheduled_at']) - now_tw()).total_seconds()
        if wait > 0:
            print(f'  等到排程時間：{int(wait)} 秒', flush=True)
            time.sleep(wait)
        if not acquire_lease(entry['id']):        # 等待期間 Tim 取消 → 拿不到租約 → 不發
            summary('- 拿不到租約（已取消或已被處理），不發')
            continue
        start_ids = []
        if resuming:
            start_ids, why = resolve_resume(entry, cells, now)
            if start_ids is None:
                got = len(entry.get('post_ids') or [])
                msg = f'Threads {label(entry)} 接手確認失敗：{why}。已確定發出 {got} 格，請到 Threads 確認，不要直接重發'
                update_entry(entry['id'], 'partially_published' if got else 'failed', error=msg, resume=None)
                note(msg)
                continue
            summary(f'- 接手上次不確定的那則：已確認發出 {len(start_ids)} 格，接著發剩下的')
        ids, err, resume = publish_thread(cells, start_ids)
        if resume:
            update_entry(entry['id'], 'pending', post_ids=ids, error=err, resume=resume)
            what = '這次執行時間用完' if resume.get('cid') is None else '送出時出錯、查不出有沒有發出'
            note(f'Threads {label(entry)} 第 {resume["cell"]} 格{what}（已確定發出 {len(ids)} 格）。'
                 f'先不要手動發，補發那次會先確認再接著發')
            continue
        if err is None:
            rb = pc.readback(ids, cells, THREADS_TOKEN)
            update_entry(entry['id'], 'published', post_ids=ids, permalink=rb['permalink'], readback=rb, resume=None)
            summary(f'- ✅ 已發 {len(ids)} 格：{rb["permalink"]}｜讀回{"一致" if rb["ok"] else "不一致：" + str(rb["mismatch"])}')
            if not rb['ok']:
                note(f'Threads {label(entry)} 已發出，但讀回第 {rb["mismatch"]} 格和核准版不同，請看一下')
        elif ids:
            update_entry(entry['id'], 'partially_published', post_ids=ids, published_count=len(ids), resume=None,
                         total_count=len(cells), error=err)
            note(f'Threads {label(entry)} 只發出 {len(ids)}/{len(cells)} 格就失敗（不自動重試，避免重複）。'
                 f'請在 App 手動接上剩下的格，或刪掉重發')
        else:
            update_entry(entry['id'], 'failed', error=err, resume=None)
            note(f'Threads {label(entry)} 第 1 格發布失敗，已確認沒有發出任何內容：{err[:80]}')
    if any_live():
        cleanup_old_records()


def run_publish_dry(entry, cells, now):
    """空跑：不發、不寫佇列。驗回覆權限，並為每格建一個不發布的容器，確認 API 收得下這些字。"""
    rec = {'task': 'publish', 'date': entry['scheduled_at'][:10], 'entry': entry['id'], 'title': entry.get('title', ''),
           'cells': len(cells), 'hash_ok': True, 'at': now_tw_iso()}
    perm, detail = reply_permission_ok()
    rec['reply_permission'] = perm
    summary(f'- 回覆權限（串文第 2 格以後要用）：{"有" if perm else "沒有／讀不到"}')
    if not perm:
        note(f'Threads 空跑：token 沒有發回覆的權限（threads_manage_replies），正式發文會只發出第 1 格。{str(detail)[:80]}')
    bad = []
    for i, c in enumerate(cells, 1):
        try:
            create_container(pc.normalize_cell(c))      # 不呼叫 threads_publish ＝ 不公開
        except Exception as e:  # noqa: BLE001
            bad.append(f'第 {i} 格：{str(e)[:80]}')
    rec['container_errors'] = bad
    summary(f'- 逐格建立不發布的容器：{"全部成功" if not bad else "；".join(bad)}')
    if bad:
        note(f'Threads 空跑 {label(entry)}：API 不收這些格 → {"；".join(bad)}')
    for i, c in enumerate(cells, 1):
        summary(f'  - 第 {i} 格：{pc.weighted_len(pc.normalize_cell(c))} 字元｜{pc.first_line(c)[:30]}')
    append_dry_log(rec)


def today_entries(posts, now):
    d = now.date().isoformat()
    return [e for e in posts if (e.get('scheduled_at') or '')[:10] == d and pc.parse_ts(e['scheduled_at']) <= now]


def run_compare():
    now = now_tw()
    posts, _ = read_scheduled_file()
    todays = today_entries(posts, now)
    if not todays:
        summary('- 今天沒有已到期的排程')
        return
    if not preflight():
        return
    for e in todays:
        cells = cells_of(e)
        slot = (e.get('scheduled_at') or '')[11:16]
        if entry_mode(e) == 'live':
            if e.get('status') == 'pending':
                ok, st, _ = dispatch(PUBLISH_WORKFLOW, {'task': 'publish'})
                if ok and e.get('resume'):
                    note(f'Threads {label(e)} {slot} 上次第 {e["resume"].get("cell")} 格不確定，現在先確認再接著發（請之後看一下）')
                elif ok:
                    note(f'Threads {label(e)} {slot} 沒發出，現在補發一次（請之後看一下）')
                else:
                    note(f'Threads {label(e)} {slot} 沒發出，補發觸發失敗（HTTP {st}；暫停中也會這樣）')
            summary(f'- {label(e)}：{e.get("status")}')
            continue
        if now - pc.parse_ts(e['scheduled_at']) > timedelta(minutes=pc.LATE_MAX_MINUTES):
            continue        # 空跑比對只看當次時段；20:30 那次不再比一次 11:00（RCF-295）
        root, got = pc.find_manual_thread(cells, THREADS_TOKEN, now)
        rec = {'task': 'compare', 'date': now.date().isoformat(), 'entry': e['id'], 'title': e.get('title', ''),
               'cells': len(cells), 'at': now_tw_iso()}
        if not root:
            rec['result'] = 'not_found'
            summary(f'- {label(e)}：找不到你今天手發、首行相同的那篇（還沒發或改了標題），記入週日彙總')
        else:
            diffs = pc.diff_cells(cells, got)
            rec.update(result='same' if not diffs else 'diff', diffs=diffs, permalink=root.get('permalink', ''))
            summary(f'- {label(e)}：與你手發的版本{"逐格一致" if not diffs else "有差異"}')
            for d in diffs:
                summary(f'  - {d}')
            if diffs:
                note(f'Threads 空跑比對 {label(e)}：和你手發的版本有 {len(diffs)} 處不同（可能是你發文時改的）。'
                     f'明細看 GitHub Actions「Threads Publish Follow-up」今天那次')
        append_dry_log(rec)


# 巡看檢查的 QStash 觸發時段（HQ 2026-12-03 巡看誤報修正，查照第 7 版，Tim「按照你的建議，執行」）：
#   GitHub 排程巡看實際晚 6～24 小時、時間亂飄（12-03 在台灣 12:07 跑，比 12:30 比對還早 → 誤報「12:30 沒跑」）。
#   改成逐時段判斷：時段＋15 分落在（上一次「成功跑完」的排程巡看, 現在］才檢查，最多回看 72 小時；
#   有跑＝那支 workflow 在時段前 5 分～後 60 分內有一次 workflow_dispatch（QStash 重試 2 次約 3 分鐘內送完）。
#   ⚠️ 已知殘餘：時段內剛好有手動執行（預跑、測試）會被當成有跑——觸發者是同一個帳號，分不出來（10-28 10:57 實例，測試有鎖）。
WATCH_SLOTS = (
    # (顯示, workflow, 時, 分, 看哪一類文)
    ('10:57 的發文觸發', PUBLISH_WORKFLOW, 10, 57, 'orig'),
    ('12:30 的比對／補發觸發', FOLLOWUP_WORKFLOW, 12, 30, 'orig'),
    ('18:57 的跨發觸發', PUBLISH_WORKFLOW, 18, 57, 'cross'),
    ('20:30 的跨發補發觸發', FOLLOWUP_WORKFLOW, 20, 30, 'cross'),
)
WORKFLOW_TITLES = {PUBLISH_WORKFLOW: 'Publish Scheduled Threads Posts', FOLLOWUP_WORKFLOW: 'Threads Publish Follow-up'}
SLOT_CHECK_AFTER = timedelta(minutes=15)
SLOT_RUN_BEFORE = timedelta(minutes=5)
SLOT_RUN_AFTER = timedelta(minutes=60)
WATCH_DEFAULT_LOOKBACK = timedelta(hours=24)
WATCH_MAX_LOOKBACK = timedelta(hours=72)
WATCH_GAP_WARN = timedelta(hours=48)


def tw_fmt(t):
    return t.astimezone(TW_OFFSET).strftime('%m/%d %H:%M')


def check_triggers(posts, now):
    """上一次成功的排程巡看之後，到時間的 QStash 觸發有沒有跑。"""
    earliest = now - WATCH_MAX_LOOKBACK - timedelta(hours=2)
    runs = {wf: list_runs(wf, earliest) for wf in (PUBLISH_WORKFLOW, FOLLOWUP_WORKFLOW)}
    if any(v is None for v in runs.values()):
        summary('- 觸發檢查：讀不到 GitHub 執行紀錄，這次不檢查')
        return
    prev = [r['_t'] for r in runs[FOLLOWUP_WORKFLOW]
            if r.get('event') == 'schedule' and r.get('conclusion') == 'success' and r['_t'] < now]
    if not prev:
        since = now - WATCH_DEFAULT_LOOKBACK
    else:
        last = max(prev)
        if now - last > WATCH_GAP_WARN:
            note(f'Threads 巡看上次在 {tw_fmt(last)}，中間 {int((now - last).total_seconds() // 3600)} 小時沒有巡看'
                 f'（GitHub 排程延後或跳過）；這次最多回看 {int(WATCH_MAX_LOOKBACK.total_seconds() // 3600)} 小時')
        since = max(last, now - WATCH_MAX_LOOKBACK)
    kinds = {}
    for e in posts:
        d = (e.get('scheduled_at') or '')[:10]
        kinds.setdefault(d, set()).add('cross' if e.get('source') == CROSS_SOURCE else 'orig')
    checked = 0
    day = since.astimezone(TW_OFFSET).date()
    while day <= now.astimezone(TW_OFFSET).date():
        for name, wf, hh, mm, kind in WATCH_SLOTS:
            slot = datetime(day.year, day.month, day.day, hh, mm, tzinfo=TW_OFFSET)
            if not (since < slot + SLOT_CHECK_AFTER <= now) or kind not in kinds.get(day.isoformat(), ()):
                continue
            checked += 1
            if not any(r.get('event') == 'workflow_dispatch' and slot - SLOT_RUN_BEFORE <= r['_t'] <= slot + SLOT_RUN_AFTER
                       for r in runs[wf]):
                note(f'Threads 排程：{day:%m/%d} {name}（QStash）沒有跑。當天的文有沒有發出，隔天總部健康巡查會核對；'
                     f'要馬上確認就看 GitHub Actions「{WORKFLOW_TITLES[wf]}」那天的執行紀錄')
        day += timedelta(days=1)
    summary(f'- 觸發檢查：{tw_fmt(since)} 之後到時間的時段 {checked} 個')


def run_watch():
    now = now_tw()
    posts, _ = read_scheduled_file()
    check_triggers(posts, now)
    due = [e for e in today_entries(posts, now)]
    if due:
        if any_live():
            for e in [x for x in due if entry_mode(x) == 'live']:
                if e.get('status') == 'pending' and now - pc.parse_ts(e['scheduled_at']) > timedelta(minutes=30):
                    note(f'Threads {label(e)} 到現在還沒發出')
    summary(f'- 巡看：今天到期 {len(due)} 則')
    if now.weekday() == 6:                      # 週日彙總（空跑期；Tim 2026-10-28 D3）
        weekly_digest(now)
    token_reminder(now)


def weekly_digest(now):
    try:
        log, _ = read_json_file(DRY_LOG_PATH)
    except Exception as e:  # noqa: BLE001
        note(f'Threads 週彙總讀不到空跑紀錄：{e}')
        return
    since = (now - timedelta(days=7)).date().isoformat()
    recent = [r for r in (log or []) if r.get('date', '') >= since]
    # 2026-12-01（HQ reports/line-push-review-2026-12.md 第 2 步，Tim「執行」）：原本 MODE=live 時沒有空跑紀錄也照送，
    #   11-22 正式上線後每週都是「發文空跑 0 次」，白佔主帳號額度 ⇒ 這週沒有任何空跑紀錄就不送（不分 MODE）。
    if not recent:
        return
    pubs = [r for r in recent if r.get('task') == 'publish']
    cmps = [r for r in recent if r.get('task') == 'compare']
    same = sum(r.get('result') == 'same' for r in cmps)
    diff = sum(r.get('result') == 'diff' for r in cmps)
    nf = sum(r.get('result') == 'not_found' for r in cmps)
    bad = sum(bool(r.get('container_errors')) or r.get('reply_permission') is False for r in pubs)
    NOTES.append(f'📋 Threads 排程空跑週彙總（{since}～{now.date().isoformat()}）：發文空跑 {len(pubs)} 次、'
                 f'其中有問題 {bad} 次；與你手發比對 一致 {same}／不同 {diff}／找不到 {nf}。'
                 f'正式上線前至少要 2 週、5 次（RCF-278）')


def token_reminder(now):
    if not TOKEN_EXPIRES_ON:
        return
    try:
        left = (datetime.fromisoformat(TOKEN_EXPIRES_ON).date() - now.date()).days
    except ValueError:
        return
    if left <= 3 or (left <= 14 and now.weekday() == 6):
        NOTES.append(f'⏰ Threads token 還有 {left} 天到期（{TOKEN_EXPIRES_ON}），到期當天 11:00 就發不出去。'
                     f'請換 token（4 個落點）並改 workflow 的 THREADS_TOKEN_EXPIRES_ON')


def run_preflight():
    """上線前與每批核准後：未來 10 天的待發（11:00 原創與 19:00 跨發）逐格建不發布的容器（不呼叫 threads_publish、不寫佇列）。
    2026-11-06（HQ RCF-278 補記，11:00 切正式前）：原本只挑跨發，週 10 原創 38 格從沒預跑過 ⇒ 改成全部待發都挑。"""
    now = now_tw()
    posts, _ = read_scheduled_file()
    todo = [e for e in posts if e.get('status') == 'pending'
            and timedelta(0) <= pc.parse_ts(e['scheduled_at']) - now <= timedelta(days=10)]
    todo.sort(key=lambda e: pc.parse_ts(e['scheduled_at']))
    if not preflight():
        return
    perm, detail = reply_permission_ok()
    summary(f'- 回覆權限：{"有" if perm else "沒有"}')
    if not perm:
        note(f'Threads 預跑：token 沒有發回覆的權限，串文第 2 格以後會失敗。{str(detail)[:80]}')
    bad = 0
    results = []      # (entry, cells, errs, [(格號, 容器編號)])
    for e in todo:
        ok, _code, why = pc.check_entry(e)
        cells = cells_of(e)
        errs, cids = ([] if ok else [why]), []
        if ok:
            for i, c in enumerate(cells, 1):
                try:
                    cids.append((i, create_container(pc.normalize_cell(c))))
                except Exception as ex:  # noqa: BLE001
                    errs.append(f'第 {i} 格：{str(ex)[:80]}')
        results.append((e, cells, errs, cids))
    # 發布前查狀態（L2）同一條路：全部建完等一次 30 秒，再逐格查（不發布）
    tally = {'FINISHED': 0, 'unreadable': 0, 'other': 0}
    if any(r[3] for r in results):
        time.sleep(CONTAINER_WAIT_S)
    for e, cells, errs, cids in results:
        unread = 0
        for i, cid in cids:
            st, err = poll_status(cid, CONTAINER_WAIT_S)
            if st == 'FINISHED':
                tally['FINISHED'] += 1
            elif st is None:
                tally['unreadable'] += 1
                unread += 1
            else:
                tally['other'] += 1
                errs.append(f'第 {i} 格狀態 {st} {err or ""}'.strip())
        bad += bool(errs)
        ok_txt = 'API 每格都收、狀態 FINISHED（未發布）' if not unread else f'API 每格都收、狀態讀不到 {unread} 格（未發布）'
        summary(f'- {label(e)}｜{len(cells)} 格｜{ok_txt if not errs else "；".join(errs)}')
    summary(f'- 容器狀態：FINISHED {tally["FINISHED"]}｜讀不到 {tally["unreadable"]}｜其他 {tally["other"]}')
    summary(f'- 預跑合計 {len(todo)} 則，有問題 {bad} 則（未發布）')
    if bad:
        note(f'Threads 預跑：{bad} 則有問題，明細看 Actions「Publish Scheduled Threads Posts」')


def run_probe():
    ok = preflight()
    perm, detail = reply_permission_ok()
    summary(f'- 回覆權限：{"有" if perm else "沒有"}｜{str(detail)[:200]}')
    if ok:
        try:
            cid = create_container('（看板排程實測：不發布的容器）')
            summary(f'- 建立不發布的容器：成功（{cid}）')
        except Exception as e:  # noqa: BLE001
            summary(f'- 建立不發布的容器：失敗 {str(e)[:200]}')
            note(f'Threads probe：建立容器失敗 {str(e)[:80]}')
    if not perm:
        note('Threads probe：token 沒有發回覆的權限，串文第 2 格以後會失敗')


def main():
    if not GITHUB_TOKEN or not THREADS_TOKEN:
        print('ERROR: GITHUB_TOKEN 或 THREADS_ACCESS_TOKEN 未設定', flush=True)
        sys.exit(1)
    if MODE not in ('dry', 'live') or CROSS_MODE not in ('dry', 'live'):
        print(f'ERROR: 模式只能是 dry／live，收到 PUBLISH_MODE={MODE!r}、CROSS_PUBLISH_MODE={CROSS_MODE!r}', flush=True)
        sys.exit(1)
    summary(f'## Threads 排程｜{TASK}｜11:00 {MODE}｜19:00 跨發 {CROSS_MODE}｜{now_tw().strftime("%Y-%m-%d %H:%M")} 台灣')
    {'publish': run_publish, 'compare': run_compare, 'watch': run_watch, 'probe': run_probe,
     'preflight': run_preflight}[TASK]()
    finish()


def finish():
    out = os.environ.get('GITHUB_STEP_SUMMARY')
    if out:
        with open(out, 'a', encoding='utf-8') as f:
            f.write('\n'.join(SUMMARY) + '\n')
    rc = notify_line.send(NOTES) if NOTES else 0
    if WRITE_FAILURES:
        print(f'::error::寫回 GitHub 失敗 {len(WRITE_FAILURES)} 處：{", ".join(WRITE_FAILURES)}', flush=True)
        sys.exit(1)
    if rc:
        sys.exit(1)


if __name__ == '__main__':
    main()
