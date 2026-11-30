"""将原生 PR-Agent 的运行证据投影为 Gitea 状态评论。"""
import contextlib
from hashlib import sha256
import json
import logging
import re
import time

from .common import ReviewError, digest, encode
from .gitea import pr_status
from .native_runs import JOB_PREFIX
from .pr_agent_signals import RETENTION, SHA, is_report, pr_locator, report_fingerprint, timestamp

LABELS = {
    'queued': '已识别到新提交，等待审查',
    'running': '正在审查最新提交',
    'succeeded': '审查完成',
    'partial': '部分完成',
    'failed': '审查失败',
    'publish_unknown': '暂时查不到本次审查结果',
    'stopped': '已停止审查',
}
UPDATE_NOTICE = re.compile(
    r'\*\*\[(?:持续更新的审查|Persistent Review)\]\((https?://[^\s()]+)#issuecomment-([1-9][0-9]*)\)\*\*'
    r' (?:已更新至最新提交|updated to latest commit) (https?://[^\s]+)')
RUN_MARKER = re.compile(r'(?m)^<!-- pr-agent:review:(?:full|incremental) -->\n<!-- manager-pr-agent-run:([a-f0-9]{32}) -->$')


def migrate(connection):
    connection.executescript('''
        CREATE TABLE IF NOT EXISTS native_progress_source (
            id INTEGER PRIMARY KEY, container TEXT NOT NULL, cursor TEXT NOT NULL,
            started REAL NOT NULL, checked REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS native_progress_signals (
            repository INTEGER NOT NULL, number INTEGER NOT NULL, key TEXT NOT NULL, at REAL NOT NULL,
            value TEXT NOT NULL, PRIMARY KEY(repository,number,key));
        CREATE INDEX IF NOT EXISTS native_signals_pr_time ON native_progress_signals(repository,number,at);
        CREATE INDEX IF NOT EXISTS native_signals_time ON native_progress_signals(at);
        CREATE TABLE IF NOT EXISTS native_progress_prs (
            repository INTEGER NOT NULL, number INTEGER NOT NULL, next_at REAL NOT NULL DEFAULT 0,
            view TEXT NOT NULL DEFAULT '{}', reports TEXT NOT NULL DEFAULT '[]', error TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(repository,number));
        CREATE INDEX IF NOT EXISTS native_progress_due ON native_progress_prs(next_at);
    ''')


def request_sync(connection, repository, number):
    connection.execute('''INSERT INTO native_progress_prs(repository,number) VALUES (?,?)
            ON CONFLICT(repository,number) DO UPDATE SET next_at=0''', (repository, number))
    connection.execute('''INSERT INTO pr_state(repository,number,generation,signature) VALUES (?,?,0,'[{},0,0,false]')
            ON CONFLICT(repository,number) DO UPDATE SET progress_seq=progress_seq+1''', (repository, number))


def insert_signal(connection, repository, number, key, value):
    if connection.execute('INSERT OR IGNORE INTO native_progress_signals VALUES (?,?,?,?,?)',
                          (repository, number, key, value['at'], encode(value))).rowcount:
        request_sync(connection, repository, number)


def owns_progress(repo, config):
    return (repo.get('native_pr_agent') == 'ready' and not repo.get('access_archived')
            and config['engine'] == 'pr_agent')


def current_epoch(pr, timeline):
    # Gitea 的事件具有单调编号。该编号也区分重新打开 PR 或强推回相同 SHA。
    revisions = [(row['id'], timestamp(row.get('created_at'))) for row in timeline
                 if row.get('type') in ('pull_push', 'reopen', 'change_target_branch') and type(row.get('id')) is int]
    return max(revisions, default=(0, timestamp(pr.get('created_at'))))


def read_revision_events(client, number):
    # 时间线的总数是过滤后的本页条目数。读取已显示的版本事件，
    # 页面继续用自身模板中的事件编号和 SHA 复核，不以短页证明没有新版本。
    maximum = client.request('GET', '/settings/api').get('max_response_items')
    if type(maximum) is not int or maximum < 1:
        raise ReviewError('Gitea 版本事件分页大小无效')
    limit = min(maximum, 50)
    path = client.prefix + f'/issues/{number}/timeline'
    events, empty = [], 0
    for page in range(1, 51):
        rows = client.request('GET', path, params={'page': page, 'limit': limit}) or []
        if not isinstance(rows, list):
            raise ReviewError('Gitea 版本事件读取结果无效')
        events.extend(row for row in rows if isinstance(row, dict)
                      and row.get('type') in ('pull_push', 'reopen', 'change_target_branch'))
        empty = 0 if rows else empty + 1
        if empty == 2:
            return events
    raise ReviewError('Gitea 版本事件超过读取上限')


def published_reports(rows, bot, belongs):
    if type(bot) is not int or bot <= 0:
        return []
    reports = {}
    notices = []
    for row in rows:
        if (row.get('type', 'comment') != 'comment' or type(row.get('id')) is not int or row['id'] <= 0
                or (row.get('user') or {}).get('id') != bot
                or not belongs(row)):
            continue
        body = row.get('body', '')
        if not is_report(body):
            if isinstance(body, str) and (notice := UPDATE_NOTICE.fullmatch(body.strip())):
                current = row.get('pull_request_url') or row.get('html_url', '').split('#', 1)[0]
                identity = pr_locator(current)
                commit_base, _, sha = notice[3].rpartition('/commit/')
                if (identity and pr_locator(notice[1]) == identity and SHA.fullmatch(sha)
                        and pr_locator(f'{commit_base}/pulls/{identity[1]}') == identity):
                    notices.append((int(notice[2]), row['id'], timestamp(row.get('created_at')), sha))
            continue
        created = timestamp(row.get('created_at'))
        changed = max(timestamp(row.get('updated_at')), created)
        if not changed:
            continue
        # 只识别原生渲染器在报告正文外附加的覆盖说明。
        chunk_failure = re.search(r'(?m)^ℹ️ \*\*Chunked review:\*\* .+ [1-9][0-9]* chunk\(s\) failed and are not covered by this review\.$', body)
        input_clipped = re.search(r'(?m)^⚠️ \*\*Review coverage:\*\* The following files ', body)
        reports[row['id']] = {'id': row['id'], 'at': changed, 'created': created, 'fingerprint': report_fingerprint(body),
                              'partial': bool(chunk_failure or input_clipped or len(body) == 65000 and body.endswith('...'))}
        marker = RUN_MARKER.search('\n'.join(body.splitlines()[:6]))
        if marker:
            reports[row['id']]['run'] = JOB_PREFIX + marker[1]
        else:
            reports[row['id']]['body_sha256'] = sha256(body.encode()).hexdigest()
    proofs = list(reports.values())
    for report_id, receipt_id, at, head in notices:
        report = reports.get(report_id)
        if report and at >= report['at']:
            # 同一 SHA 的原样编辑可能不改变报告时间，原生更新通知仍确认本次写入。
            proofs.append(dict(report, at=at, receipt=receipt_id, head=head))
    return proofs


def unmatched_starts(starts, finishes):
    """每条结束追踪只认领一条开工，保留重叠命令中未结束的开工。"""
    unmatched = starts.copy()
    for ended in sorted(finishes, key=lambda row: (row['at'], row['began'])):
        matched = next((at for at in unmatched if ended['began'] <= at <= ended['at']), None)
        if matched is not None:
            unmatched.remove(matched)
    return unmatched


def recorded_progress(run, reports, starts, finishes, previous, head, epoch, epoch_at, source, timeout, now):
    """回执与报告以运行编号关联。仅用同一执行器的时间判断是否另有更新的命令。"""
    if not run or not head or run['target_head'] != head or run['progress_epoch'] not in (None, epoch):
        return None
    began, finished = run['created'], run['finished']
    # 命令追踪先开始，再创建运行记录，最后才输出开工日志。迟到的旧结束事件不能盖过重审。
    if (any(row['began'] > began for row in finishes)
            or (finished and any(at > finished for at in starts))):
        return None
    if finished and sum(began <= at <= finished for at in starts) > 1:
        if any(at >= began for at in unmatched_starts(starts, finishes)):
            return None
    if not finished and run['status'] != 'running' and any(at >= began for at in unmatched_starts(starts, finishes)):
        return None
    same_epoch = previous.get('head') == head and previous.get('epoch') == epoch
    if same_epoch and previous.get('started') and finished and previous['started'] > finished:
        return None
    if (previous and not same_epoch and (previous.get('attempt') == run['id']
            or previous.get('started') and began <= previous['started'] <= (finished or now))):
        return None

    report = next((row for row in reports if row['id'] == run['comment'] and not row.get('receipt')), None)
    # 这两个时间都来自 Gitea。旧评论在同一秒内新建时，按单调的时间线编号区分先后。
    if epoch and run['progress_epoch'] is None:
        if report and (report['at'] < epoch_at or report['at'] == epoch_at and report['id'] <= epoch):
            return None
        if not report and began < epoch_at:
            return None
    view = dict(head=head, epoch=epoch, started=began, finished=finished, attempt=run['id'], state='publish_unknown')
    if run['status'] == 'running':
        if source and now - source['checked'] < 15 and 0 < source['started'] <= began and now - began < timeout:
            view['state'] = 'running'
    elif run['status'] == 'failed':
        view['state'] = 'failed'
    elif run['status'] in ('succeeded', 'partial') and report:
        if (report.get('run') == run['id'] or not report.get('run') and run['report_sha256']
                and run['report_sha256'] == report.get('body_sha256')):
            view.update(state='partial' if run['status'] == 'partial' or report['partial'] else 'succeeded', report=report)
        elif not report.get('run') and not run['report_sha256']:
            # 达到长度上限的旧报告可能放不下运行标记，保留原有输出指纹与回执核对。
            return None
    return view


def project(signals, reports, previous, head, epoch, epoch_at, source, timeout, now, *, run=None, live_reports=None):
    """以命令开始时间取最新一轮。用发布回读证明有结果，用运行追踪证明已结束。"""
    version_changed = bool(previous and (previous.get('epoch') != epoch or previous.get('head') != head))
    starts = sorted(row['at'] for row in signals if row['kind'] == 'start')
    previous_start = previous.get('started') if version_changed and not previous.get('finished') else None
    finishes = sorted((row for row in signals if row['kind'] == 'finish'), key=lambda row: row['began'])
    recorded = recorded_progress(run, reports if live_reports is None else live_reports, starts, finishes,
                                 previous, head, epoch, epoch_at, source, timeout, now)
    if recorded is not None:
        return recorded
    # 带运行编号的回执只能证明自己的运行。旧缓存可能还没有解析出同条评论上的编号。
    if run is not None:
        marked = {(row['id'], row['at'], row['fingerprint']) for row in reports if row.get('run')}
        reports = [row for row in reports if (row['id'], row['at'], row['fingerprint']) not in marked]
    results = [row for row in signals if row['kind'] == 'result']
    start = max((at for at in starts if at >= epoch_at and at != previous_start), default=0)
    finish = next((row for row in reversed(finishes) if row['began'] >= epoch_at), None)
    view = {'head': head, 'epoch': epoch, 'started': None, 'finished': None, 'attempt': '',
            'state': 'queued'}
    same_version = previous.get('epoch') == epoch and previous.get('head') == head
    if same_version and previous.get('report'):
        view['report'] = previous['report']
    if same_version and not start and not finish:
        if previous.get('state') == 'running':
            return dict(previous, state='publish_unknown')
        if (previous.get('state') in ('publish_unknown', 'failed')
                or previous.get('state') in ('succeeded', 'partial') and not previous.get('report', {}).get('run')):
            return dict(previous)

    if finish and start and finish['began'] < start:
        if start in unmatched_starts(starts, finishes):
            finish = None
    if not finish:
        if start:
            active = source and now - source['checked'] < 15 and 0 < source['started'] <= start
            view.update(state='running' if active and now - start < timeout else 'publish_unknown',
                        started=start, attempt=str(start))
        return view

    view.update(state='publish_unknown', started=finish['began'], finished=finish['at'], attempt=finish['span'])
    if (same_version
            and previous.get('attempt') == finish['span'] and previous.get('state') in ('succeeded', 'partial', 'failed')):
        return dict(previous)

    outputs = [row for row in results if finish['began'] <= row['at'] <= finish['at']]
    if finish['outcome'] == 'ERROR':
        # Gitea 推送时间以秒保存。同秒内若已知有上一轮跨越这次推送，错误不能绑定到当前提交。
        overlaps_push = epoch and int(finish['began']) == epoch_at and any(
            row['began'] < epoch_at <= row['at'] for row in finishes)
        earlier_version = previous_start and finish['began'] <= previous_start <= finish['at']
        if not overlaps_push and not earlier_version and not outputs:
            view['state'] = 'failed'
        return view
    latest_publication = finish['at']
    shared_window = len(outputs) > 1
    required_receipts = 1
    if shared_window:
        others = [row for row in finishes if row['span'] != finish['span']
                  and row['began'] <= finish['at'] and row['at'] >= finish['began']]
        if len(others) + 1 != len(outputs):
            return view
        last_end = max(row['at'] for row in others)
        latest_output = max(outputs, key=lambda row: row['at'])
        same_fingerprint = any(row is not latest_output and row['fingerprint'] == latest_output['fingerprint'] for row in outputs)
        if latest_output['at'] > last_end and (not same_fingerprint or int(latest_output['at']) > int(last_end)):
            # 其他命令均已返回，之后发出的结果只能来自最新命令。
            outputs = [latest_output]
        else:
            # 无法单独归属时，只接受同一提交的相同结果，且每次运行都有独立发布回执。
            if (any(row['began'] < epoch_at or row['outcome'] != 'OK' for row in others)
                    or {row['head'] for row in outputs} != {head}
                    or len({row.get('output_hash') or row['fingerprint'] for row in outputs}) != 1):
                return view
            required_receipts = len(outputs)
            outputs = [min(outputs, key=lambda row: row['at'])]
            latest_publication = max(last_end, finish['at'])
    if len(outputs) != 1 or outputs[0]['head'] != head or not outputs[0]['fingerprint']:
        return view

    result = outputs[0]
    # 更早的运行如果尚未结束，可能在这轮期间也发出结果。等待它结束后再归属。
    for older_start in starts:
        if not finish['began'] - timeout <= older_start < finish['began']:
            continue
        older = [row for row in finishes if row['began'] <= older_start <= row['at']]
        if not older:
            if source and older_start < source['started'] <= finish['began']:
                continue
            return view
        if not shared_window and any(row['at'] >= result['at'] and row['outcome'] == 'OK'
               and not any(row['began'] <= output['at'] <= row['at']
                           and not finish['began'] <= output['at'] <= finish['at'] for output in results)
               for row in older):
            return view

    candidates = [row for row in reports if int(result['at']) <= row['at'] <= int(latest_publication)
                  and row['fingerprint'] == result['fingerprint'] and row.get('head', head) == head]
    # Gitea 同一秒内的两次更新没有可区分的时间戳，不能把旧回执归给第二次运行。
    for output in results:
        if output['at'] < finish['began'] and output['fingerprint'] == result['fingerprint']:
            other = next((row for row in finishes if row['began'] <= output['at'] <= row['at']), None)
            if other:
                candidates = [row for row in candidates if row['at'] > int(other['at'])]
    prior = previous.get('report')
    if same_version and previous.get('attempt') != finish['span'] and prior:
        candidates = [row for row in candidates if (row['id'], row['at'], row.get('receipt'))
                      != (prior['id'], prior['at'], prior.get('receipt'))]
    if required_receipts > 1:
        # 普通评论的更新时间与随后的通知可能是同一次编辑。只计独立创建和通知。
        creations = {row['id'] for row in candidates if row.get('created', 0) >= int(result['at'])}
        updates = {row['receipt'] for row in candidates if row.get('receipt')}
        if len(creations) + len(updates) < required_receipts:
            return view
    if candidates and len({row['id'] for row in candidates}) == 1:
        report = max(candidates, key=lambda row: (row['at'], row.get('receipt', 0)))
        view.update(state='partial' if report['partial'] else 'succeeded', report=report)
    return view


def payload_for(repo, number, state, view, lifecycle):
    status = view['state']
    report_id = (view.get('report') or {}).get('id') if status in ('succeeded', 'partial') else None
    return {
        'version': 1, 'repository_id': repo['repo_id'], 'repository': repo['repo_name'], 'number': number,
        'job': digest([repo['id'], number, view['attempt']])[:32], 'generation': state['generation'],
        'job_generation': state['generation'], 'sequence': state['progress_seq'],
        'review_engine': 'pr_agent_native', 'native_epoch': view['epoch'], 'native_partial': status == 'partial',
        'status': 'succeeded' if status == 'partial' else status, 'stage': status, 'label': LABELS[status],
        'detail': LABELS[status], 'error': '', 'head': view['head'], 'current_head': view['head'],
        'enabled': status != 'stopped', 'pr_status': lifecycle,
        'received_at': view['started'], 'started_at': view['started'], 'finished_at': view['finished'],
        'lease_until': view['lease_until'], 'checked_at': view['verified_at'],
        'elapsed_seconds': None, 'units_completed': 0, 'units_total': None,
        'findings': None, 'coverage': None, 'review_id': None,
        'review_fragment': f'issuecomment-{report_id}' if report_id else '',
    }


class NativeProgress:
    def __init__(self, publisher):
        self.publisher = publisher
        self.store = publisher.store

    def refresh_pending(self):
        from services.upgrade_maintenance import active
        with self.store.tx() as c:
            if active():
                return False
            # 旧库可能只有运行回执。升级器核对完原表行数并解除维护后，再补进度记录。
            c.execute('''INSERT OR IGNORE INTO native_progress_prs(repository,number)
                         SELECT DISTINCT repository,number FROM native_review_runs''')
            c.execute('''INSERT OR IGNORE INTO pr_state(repository,number,generation,signature)
                         SELECT DISTINCT repository,number,0,'[{},0,0,false]' FROM native_review_runs''')
            c.execute("""UPDATE native_progress_prs SET next_at=0
                         WHERE json_extract(view,'$.state') IN ('running','publish_unknown')""")
        return True

    def pending(self):
        with contextlib.closing(self.store.connect()) as c:
            if self.store.config(connection=c)['engine'] != 'pr_agent':
                return []
            return [dict(row) for row in c.execute('''SELECT n.repository,n.number
                FROM native_progress_prs n JOIN repositories r ON r.id=n.repository
                WHERE n.next_at<=? AND json_extract(r.value,'$.native_pr_agent')='ready'
                  AND COALESCE(json_extract(r.value,'$.access_archived'),0)=0
                ORDER BY n.next_at LIMIT 25''', (time.time(),))]

    def sync(self, repository, number):
        from .progress import comment_body, retain_summary, state_for
        from services.upgrade_maintenance import active

        client = None
        try:
            with self.store.lock(f'进度-{repository}-{number}'):
                if active():
                    return False
                repo, config = self.store.repo(repository), self.store.config()
                if not owns_progress(repo, config):
                    return False
                state, _ = state_for(self.store, repository, number, include_job=False)
                if not state or state['summary_reserved']:
                    self.defer(repository, number)
                    return False
                with contextlib.closing(self.store.connect()) as c:
                    old = c.execute('SELECT * FROM native_progress_prs WHERE repository=? AND number=?',
                                    (repository, number)).fetchone()
                    sig = c.execute('''SELECT value FROM native_progress_signals WHERE repository=? AND number=?
                                       AND at>? ORDER BY at DESC LIMIT 256''',
                                    (repository, number, time.time() - RETENTION)).fetchall()
                    source = c.execute('SELECT * FROM native_progress_source WHERE id=1').fetchone()
                    runs = c.execute('''SELECT id,target_head,bot,created,finished,status,comment,report_sha256,progress_epoch
                        FROM native_review_runs WHERE repository=? AND number=? ORDER BY created DESC,id DESC LIMIT 2''',
                                     (repository, number)).fetchall()
                    run = runs[0] if runs and (len(runs) == 1 or runs[0]['created'] != runs[1]['created']) else None
                if not old:
                    return False
                previous = json.loads(old['view'])
                client = self.publisher.factory(repo)
                client.http_timeout = 4
                client.repository()
                pr = client.pr(number)
                head = (pr.get('head') or {}).get('sha') or ''
                lifecycle = pr_status(pr)
                if not SHA.fullmatch(head):
                    head = previous.get('head', '') if lifecycle != 'open' else ''
                epoch, epoch_at = current_epoch(pr, read_revision_events(client, number))
                comments = client.pages(client.prefix + f'/issues/{number}/comments')
                reports = published_reports(comments, repo['bot_id'], lambda row: self.publisher.belongs(row, repo, number))
                now = time.time()
                # 保留短暂出现过的真实回执，允许重叠运行结束后完成归属。
                sightings = json.loads(old['reports']) if previous.get('epoch') == epoch and previous.get('head') == head else []
                for report in reports:
                    if report not in sightings:
                        sightings.append(report)
                sightings = sorted(sightings, key=lambda row: row['at'])[-16:]
                view = project([json.loads(row['value']) for row in sig], sightings, previous, head, epoch, epoch_at, source,
                               max(60, config['review_timeout_seconds']), now,
                               run=run if run and run['bot'] == repo['bot_id'] else None, live_reports=reports)
                if not repo['enabled'] or not config['enabled']:
                    view['state'] = 'stopped'
                elif not head:
                    view['state'] = 'publish_unknown'
                view['lifecycle'] = lifecycle
                view['lease_until'] = (int(now // 30) * 30 + 75) if view['state'] == 'running' else None
                view.pop('verified_at', None)
                before = dict(previous)
                verified_at = before.pop('verified_at', None)
                view['verified_at'] = verified_at if view == before and verified_at else now
                payload = payload_for(repo, number, state, view, lifecycle)
                delay = 3 if view['state'] == 'running' or (
                    view['state'] == 'publish_unknown' and view['finished'] and now - view['finished'] <= 90) else 60
                if view['state'] in ('succeeded', 'partial', 'failed') or view['state'] == 'stopped':
                    delay = 3600
                # 写入失败也保留已实际见过的报告回执，等待下一轮补查。
                with self.store.tx() as c:
                    c.execute('UPDATE native_progress_prs SET reports=? WHERE repository=? AND number=?',
                              (encode(sightings), repository, number))
                if previous != view or not state['summary_id']:
                    comment = self.publisher.load_summary(client, repo, number, state, rows=comments)
                    body = comment_body(payload)
                    if comment:
                        body = retain_summary(body, comment)
                    if active() or not self.publisher.write_summary(client, repo, number, pr, state, body, comment, native=True):
                        self.defer(repository, number)
                        return False
                with self.store.tx() as c:
                    if run and view['attempt'] == run['id']:
                        c.execute('UPDATE native_review_runs SET progress_epoch=? WHERE id=? AND progress_epoch IS NULL',
                                  (epoch, run['id']))
                    c.execute('''UPDATE native_progress_prs SET view=?,next_at=CASE WHEN
                        EXISTS(SELECT 1 FROM pr_state WHERE repository=? AND number=? AND progress_seq=?) THEN ? ELSE 0 END,
                        error='' WHERE repository=? AND number=?''',
                              (encode(view), repository, number, state['progress_seq'], now + delay, repository, number))
                return True
        except Exception as exc:
            message = str(exc) if isinstance(exc, ReviewError) else '原生审查状态同步异常：' + type(exc).__name__
            self.defer(repository, number, message)
            return False
        finally:
            if client:
                client.close()

    def defer(self, repository, number, error=''):
        try:
            with self.store.tx() as c:
                c.execute('UPDATE native_progress_prs SET next_at=?,error=? WHERE repository=? AND number=?',
                          (time.time() + (5 if error else 1), error[:1000], repository, number))
        except Exception:
            logging.warning('原生审查状态同步暂时无法保存')
