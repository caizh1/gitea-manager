"""读取本套部署原生 PR-Agent 的日志，只保留核对状态所需字段。"""
import contextlib
from datetime import datetime
from hashlib import sha256
import json
import logging
import os
from pathlib import PurePosixPath
import re
import socket
import threading
import time
from urllib.parse import unquote, urlsplit

from .common import ReviewError, digest

RETENTION = 7 * 86400
LOG_LIMIT = 1024 * 1024
SHA = re.compile(r'[a-f0-9]{40}')
LOG_STAMP = re.compile(rb'(\d{4}-\d\d-\d\dT[\d:.]+Z) (.*)', re.DOTALL)
REVIEW_MARKERS = {'<!-- pr-agent:review:full -->', '<!-- pr-agent:review:incremental -->'}


def timestamp(value):
    if not isinstance(value, str):
        return 0
    try:
        date = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return date.timestamp() if date.tzinfo else 0
    except (AttributeError, ValueError, OverflowError, OSError):
        return 0


def is_report(body):
    return isinstance(body, str) and any(line.strip() in REVIEW_MARKERS for line in body.splitlines()[:5])


def report_fingerprint(body):
    # 输出副本含全部问题，Gitea 总览可能把部分问题移到行内评论。
    # 核对总览的固定表格字段，并另行核对发布时段和原生输出的 SHA。
    table = re.search(r'(?s)<table>\s*(.*?)(?:<tr><td>⚡|</table>)', body)
    if table and table[1].strip():
        body = table[1].strip()
    else:
        body = '\n'.join(line for line in body.splitlines()
                         if line.strip() not in REVIEW_MARKERS and not line.startswith('#### (')
                         and not re.fullmatch(r'<!-- manager-pr-agent-run:[a-f0-9]{32} -->', line.strip()))
        body = re.sub(r'\n{3,}', '\n\n', body.strip())
    return sha256(body.encode()).hexdigest() if body else ''


def pr_locator(url):
    if not isinstance(url, str) or len(url) > 2048:
        return None
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port or {'http': 80, 'https': 443}.get(parsed.scheme)
        if not (host and port) or parsed.username is not None or parsed.query or parsed.fragment:
            return None
        match = re.fullmatch(r'(.*?)(/api/v1/repos)?/([^/]+/[^/]+)/pulls/([1-9][0-9]{0,9})', unquote(parsed.path))
        if match:
            return (parsed.scheme, host, port, match[1], match[3].casefold()), int(match[4])
    except ValueError:
        pass
    return None


def repository_keys(repo):
    name = repo['repo_name']
    for value in (repo.get('gitea_url'), repo.get('gitea_web_url')):
        if value and (identity := pr_locator(f'{value.rstrip("/")}/{name}/pulls/1')):
            yield identity[0]


def signal_from(record, observed):
    log = record.get('record')
    if isinstance(log, dict) and log.get('name') == 'pr_agent.commands.pr_reviewer':
        meta, message = log.get('extra'), log.get('message')
        if (isinstance(meta, dict) and isinstance(message, str) and message.startswith('Reviewing PR: ')
                and meta.get('command') == 'review'):
            return meta.get('pr_url'), {'kind': 'start', 'at': observed}
    if record.get('type') == 'review' and isinstance(record.get('pr'), dict):
        pr = record['pr']
        head, body = pr.get('head_sha'), record.get('markdown')
        if pr.get('provider') == 'gitea' and isinstance(head, str) and SHA.fullmatch(head) and isinstance(body, str):
            return pr.get('url'), {'kind': 'result', 'at': timestamp(record.get('timestamp')) or observed,
                                   'head': head, 'fingerprint': report_fingerprint(body),
                                   'output_hash': sha256(body.encode()).hexdigest()}
    if record.get('name') == 'pr_agent review':
        attrs, status = record.get('attributes'), record.get('status')
        if not isinstance(attrs, dict) or not isinstance(status, dict):
            return None
        if attrs.get('vcs.provider.name') != 'gitea' or attrs.get('pr_agent.command') != 'review':
            return None
        began, ended = timestamp(record.get('start_time')), timestamp(record.get('end_time'))
        context = record.get('context')
        trace = context.get('span_id') if isinstance(context, dict) else None
        outcome = status.get('status_code')
        if (began and ended >= began and outcome in ('OK', 'ERROR') and isinstance(trace, str)
                and re.fullmatch(r'0x[a-f0-9]{16}', trace)):
            return attrs.get('pr_agent.pr_url'), {'kind': 'finish', 'at': ended, 'began': began,
                                                  'outcome': outcome, 'span': trace}
    return None


def docker_records(chunks):
    """Docker 每行带时间戳。追踪以缩进 JSON 输出，也可能跟其他日志交错。"""
    block, block_size = [], 0
    buffer = b''
    skipping = False
    for chunk in chunks:
        if skipping:
            _, delimiter, chunk = chunk.partition(b'\n')
            if not delimiter:
                continue
            skipping = False
        buffer += chunk
        lines = buffer.split(b'\n')
        buffer = lines.pop()
        if len(buffer) > LOG_LIMIT:
            skipping, buffer = True, b''
        for line in lines:
            match = LOG_STAMP.fullmatch(line)
            if not match:
                continue
            stamp, value = match[1].decode('ascii'), match[2]
            if value == b'{':
                block, block_size = [value], 1
                continue
            if block and (value.startswith(b' ') or value == b'}'):
                block_size += len(value) + 1
                if block_size > LOG_LIMIT:
                    block = []
                elif value == b'}':
                    value = b'\n'.join([*block, value])
                    block = []
                else:
                    block.append(value)
                    continue
            record = None
            if value.startswith(b'{') and len(value) <= LOG_LIMIT:
                try:
                    record = json.loads(value)
                except (ValueError, RecursionError):
                    pass
            yield stamp, record if isinstance(record, dict) else None


def source(docker):
    manager = docker.containers.get(socket.gethostname())
    project = manager.labels.get('com.docker.compose.project')
    if not project:
        raise ReviewError('无法识别 Manager 所在 Compose 项目')
    agents = docker.containers.list(all=True, filters={'label': [
        f'com.docker.compose.project={project}', 'com.docker.compose.service=review-pr-agent',
        'com.docker.compose.oneoff=False']})
    if len(agents) != 1:
        raise ReviewError('当前项目的原生 PR-Agent 容器无法唯一确认')
    agent = agents[0]
    channels = str(PurePosixPath(os.environ['PR_AGENT_CHANNEL_DIR']))
    own_mounts = {row['Source'] for row in manager.attrs['Mounts'] if row['Destination'] == channels}
    if not any(row['Source'] in own_mounts and row['Destination'] == '/app/pr-agent-channels' and not row['RW']
               for row in agent.attrs['Mounts']):
        raise ReviewError('原生 PR-Agent 的仓库配置卷与当前 Manager 不一致')
    return agent


def record_signals(store, agent):
    from .native_progress import insert_signal
    from services.upgrade_maintenance import active

    with contextlib.closing(store.connect()) as c:
        cursor = c.execute('SELECT cursor FROM native_progress_source WHERE container=?', (agent.id,)).fetchone()
    previous = cursor['cursor'] if cursor else ''
    now = time.time()
    since = max(int(timestamp(previous)), int(now - RETENTION))
    repositories = {}
    minimum_times = {}
    for repo in store.repos(public=True):
        if repo.get('native_pr_agent') == 'ready' and not repo.get('access_archived'):
            minimum_times[repo['id']] = repo.get('native_progress_from') or 0
            for key in repository_keys(repo):
                repositories.setdefault(key, set()).add(repo['id'])
    records = []
    latest = previous
    if repositories:
        with contextlib.closing(agent.logs(stream=True, follow=False, stdout=True, stderr=False, timestamps=True, since=since)) as stream:
            for stamp, record in docker_records(stream):
                if stamp <= previous:
                    continue
                latest = max(latest, stamp)
                if not record or not (signal := signal_from(record, timestamp(stamp))):
                    continue
                url, value = signal
                identity = pr_locator(url)
                matches = repositories.get(identity[0], ()) if identity else ()
                if len(matches) == 1:
                    repository = next(iter(matches))
                    if (value.get('began') or value['at']) >= minimum_times[repository]:
                        records.append((repository, identity[1], digest(value), value))
    runtime = agent.attrs['State']
    with store.tx() as c:
        if active():
            return
        for repository, number, key, value in records:
            insert_signal(c, repository, number, key, value)
        c.execute('''INSERT INTO native_progress_source VALUES (1,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET container=excluded.container,cursor=excluded.cursor,
            started=excluded.started,checked=excluded.checked''',
                  (agent.id, latest, timestamp(runtime['StartedAt']) if runtime['Running'] else 0, now))
        c.execute('DELETE FROM native_progress_signals WHERE at<?', (now - RETENTION,))


def start_monitor(app):
    if os.environ.get('AI_REVIEW_NATIVE_PROGRESS') != '1' or app.extensions.get('pr_agent_monitor'):
        return
    from .store import Store
    from services.upgrade_maintenance import active
    import docker

    app.extensions['pr_agent_monitor'] = True

    def run():
        store = Store(app.config.get('AI_REVIEW_DB'))
        with store.lock('pr-agent-signal-reader', blocking=True):
            poll(store)

    def poll(store):
        warned = False
        while True:
            if not active():
                client = None
                try:
                    client = docker.from_env(timeout=3)
                    record_signals(store, source(client))
                    warned = False
                except Exception:
                    if not warned:
                        logging.info('原生 PR-Agent 状态日志暂不可读，将自动重试')
                    warned = True
                finally:
                    if client:
                        client.close()
            time.sleep(1)

    threading.Thread(target=run, name='PR-Agent 状态采集', daemon=True).start()
