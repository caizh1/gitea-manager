"""将原生审查的持久回执登记到只读任务记录。"""
from contextlib import closing
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import quote, urlsplit

from .common import ReviewError, encode

RUN_ID = re.compile(r'[0-9a-f]{32}')
JOB_PREFIX = 'pr-agent-'
SHA = re.compile(r'[a-f0-9]{40}')
LABELS = {
    'running': '审查中', 'succeeded': '已完成', 'partial': '部分完成',
    'failed': '执行失败', 'skipped': '已跳过', 'publish_unknown': '结果待确认',
}
logger = logging.getLogger(__name__)


def migrate(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS native_review_runs (
            id TEXT PRIMARY KEY, repository INTEGER NOT NULL, number INTEGER NOT NULL,
            status TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
            finished REAL, target_head TEXT NOT NULL, access_scope TEXT NOT NULL,
            pr_url TEXT NOT NULL, comment INTEGER, bot INTEGER, next_check REAL,
            pending INTEGER NOT NULL, partial INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS native_runs_created ON native_review_runs(created,id);
        CREATE INDEX IF NOT EXISTS native_runs_repository ON native_review_runs(repository,created,id);
        CREATE INDEX IF NOT EXISTS native_runs_pr_created ON native_review_runs(repository,number,created,id);
        CREATE INDEX IF NOT EXISTS native_runs_pending ON native_review_runs(next_check)
            WHERE next_check IS NOT NULL;
        CREATE VIEW IF NOT EXISTS review_task_index AS
            SELECT id,repository,number,status,created,0 AS native FROM jobs
            UNION ALL
            SELECT id,repository,number,status,created,1 AS native FROM native_review_runs;
    """)
    columns = {row[1] for row in connection.execute('PRAGMA table_info(native_review_runs)')}
    if 'report_sha256' not in columns:
        connection.execute("ALTER TABLE native_review_runs ADD COLUMN report_sha256 TEXT NOT NULL DEFAULT ''")
    if 'progress_epoch' not in columns:
        connection.execute('ALTER TABLE native_review_runs ADD COLUMN progress_epoch INTEGER')
    # 升级前只收到了运行回执、没有采到 Docker 日志的 PR 也需要首次同步。
    connection.execute('''INSERT OR IGNORE INTO native_progress_prs(repository,number)
                          SELECT DISTINCT repository,number FROM native_review_runs''')
    connection.execute('''INSERT OR IGNORE INTO pr_state(repository,number,generation,signature)
                          SELECT DISTINCT repository,number,0,'[{},0,0,false]' FROM native_review_runs''')


def pr_url(repo, number):
    base = repo.get('gitea_web_url') or repo['gitea_url']
    parsed = urlsplit(base)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment or '\\' in base):
        return ''
    return base.rstrip('/') + '/' + quote(repo['repo_name'], safe='/') + f'/pulls/{number}'


def read_record(path):
    with path.open() as stream:
        row = json.loads(stream.read(8192))
    if (not isinstance(row, dict) or row.get('id') != path.stem or not RUN_ID.fullmatch(row.get('boot', ''))
            or row.get('state') not in LABELS or not SHA.fullmatch(row['head']) and row['head'] != ''
            or any(type(row.get(key)) is not int or row[key] <= 0 for key in ('number', 'repository', 'repo_id'))
            or type(row.get('started')) not in (int, float)):
        raise ValueError('原生审查回执字段无效')
    return row


def writer_alive(folder, boot):
    with (folder / (boot + '.lock')).open('rb') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def import_records(store, folder, paused=lambda: False):
    from .common import digest
    from .native_progress import request_sync
    for path in folder.glob('*.json'):
        if paused():
            break
        if not RUN_ID.fullmatch(path.stem):
            continue
        try:
            run = read_record(path)
            if run['state'] == 'running' and not writer_alive(folder, run['boot']):
                # 写入器可能刚好在读取旧回执后正常退出，先读到它的最终状态。
                run = read_record(path)
                if run['state'] == 'running':
                    if run.get('comment') and not run.get('pending'):
                        run['state'] = 'partial' if run.get('partial') else 'succeeded'
                    else:
                        run['state'] = 'publish_unknown'
            with store.tx() as c:
                if paused():
                    break
                repo = store.repo(run['repository'], c)
                if (repo.get('original_repo_id', repo['repo_id']) != run['repo_id']
                        or not repo.get('native_pr_agent')):
                    raise ValueError('回执仓库与原生通道不一致')
                bot = repo.get('bot_id')
                started = run['started']
                finished = run.get('finished')
                now = time.time()
                comment = run.get('comment')
                pending = bool(run.get('pending'))
                next_check = now if run['state'] == 'publish_unknown' and pending else None
                ident = JOB_PREFIX + run['id']
                changed = c.execute('''INSERT INTO native_review_runs
                    (id,repository,number,status,created,updated,finished,target_head,access_scope,
                     pr_url,comment,bot,next_check,pending,partial,report_sha256) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET status=excluded.status,updated=excluded.updated,
                        finished=excluded.finished,target_head=excluded.target_head,comment=excluded.comment,
                        next_check=excluded.next_check,pending=excluded.pending,partial=excluded.partial,report_sha256=excluded.report_sha256
                    WHERE native_review_runs.status='running' AND
                        (excluded.status!='running' OR native_review_runs.target_head!=excluded.target_head
                         OR native_review_runs.comment IS NOT excluded.comment
                         OR native_review_runs.pending!=excluded.pending
                         OR native_review_runs.partial!=excluded.partial)''',
                          (ident, repo['id'], run['number'], run['state'], started, finished or now,
                           finished, run['head'], encode(repo.get('access_scope') or {}), pr_url(repo, run['number']),
                           comment, bot, next_check, pending, bool(run.get('partial')), run.get('report_sha256', ''))).rowcount
                if changed:
                    request_sync(c, repo['id'], run['number'])
            if run['state'] != 'running':
                path.unlink(missing_ok=True)
        except (ValueError, KeyError, TypeError, ReviewError) as exc:
            # 保留不匹配的回执供管理员检查，同时让后续记录继续入库。
            logger.warning('原生审查记录 %s 待检查（%s）', digest(path.name)[:12], type(exc).__name__)
            path.rename(path.with_suffix('.invalid'))


def confirm_publication(store, paused):
    from .authorization import guarded_client
    from .native_progress import request_sync
    with closing(store.connect()) as c:
        rows = c.execute('''SELECT * FROM native_review_runs WHERE next_check<=?
                             ORDER BY next_check LIMIT 5''', (time.time(),)).fetchall()
    for row in rows:
        if paused():
            return
        client = None
        comment = None
        try:
            repo = store.repo(row['repository'])
            if not repo.get('access_archived') and row['bot'] == repo.get('bot_id') and row['bot']:
                client = guarded_client(store, repo)
                client.http_timeout = 4
                client.repository()
                marker = f"<!-- manager-pr-agent-run:{row['id'].removeprefix(JOB_PREFIX)} -->"
                for reply in client.pages(client.prefix + f"/issues/{row['number']}/comments", max_pages=20):
                    if ((reply.get('user') or {}).get('id') == row['bot'] and type(reply.get('id')) is int
                            and marker in (reply.get('body') or '').splitlines()[:12]):
                        comment = reply['id']
                        break
        except ReviewError:
            pass
        finally:
            if client is not None:
                client.close()
        with store.tx() as c:
            if paused():
                return
            now = time.time()
            if comment:
                state = 'partial' if row['partial'] else 'succeeded'
                c.execute('UPDATE native_review_runs SET comment=?,status=?,updated=?,next_check=NULL WHERE id=?',
                          (comment, state, now, row['id']))
                request_sync(c, row['repository'], row['number'])
            else:
                next_check = now + 300 if now - row['created'] < 86400 else None
                c.execute('UPDATE native_review_runs SET next_check=? WHERE id=?', (next_check, row['id']))


def task_row(row):
    value = dict(row)
    state = value['status']
    report = value['pr_url']
    if value['comment'] and report:
        report += f"#issuecomment-{value['comment']}"
    else:
        report = ''
    return dict(id=value['id'], repository=value['repository'], number=value['number'], status=state,
                stage=LABELS[state], created=value['created'], updated=value['updated'],
                started_at=value['created'], finished_at=value['finished'], native_pr_agent=True,
                pr_url=value['pr_url'], report_url=report,
                progress=dict(head=value['target_head'], label=LABELS[state]))


def get_task(store, ident):
    with closing(store.connect()) as c:
        row = c.execute('SELECT * FROM native_review_runs WHERE id=?', (ident,)).fetchone()
    return task_row(row) if row else None


def start(app):
    path = os.environ.get('PR_AGENT_RUN_DIR')
    if not path or app.extensions.get('pr_agent_runs'):
        return
    from .store import Store
    from services.upgrade_maintenance import active

    app.extensions['pr_agent_runs'] = True

    def collect():
        store = Store(app.config.get('AI_REVIEW_DB'))
        with store.lock('pr-agent-run-reader', blocking=True):
            warned = False
            while True:
                try:
                    if not active():
                        folder = Path(path)
                        if not folder.is_dir():
                            raise OSError('原生审查记录卷不可用')
                        import_records(store, folder, active)
                        confirm_publication(store, active)
                        warned = False
                except Exception as exc:
                    if not warned:
                        logger.warning('原生审查记录暂未同步，将自动重试（%s）', type(exc).__name__)
                    warned = True
                time.sleep(2)

    threading.Thread(target=collect, name='原生审查记录', daemon=True).start()
