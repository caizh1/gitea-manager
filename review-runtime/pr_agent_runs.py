"""记录原生审查的生命周期，审查和发布仍由 PR-Agent 执行。"""
import asyncio
from contextvars import ContextVar
import fcntl
from functools import wraps
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
from uuid import uuid4

from starlette_context import context
from pr_agent.agent.pr_agent import PRAgent
from pr_agent.algo.run_details import command_failed
from pr_agent.commands.pr_reviewer import PRReviewer
from pr_agent.git_providers.gitea_provider import GiteaProvider

SHA = re.compile(r'[a-f0-9]{40}')
REPORT = re.compile(r'(?m)^<!-- pr-agent:review:(?:full|incremental) -->$')
active_run = ContextVar('manager_review_run', default=None)
logger = logging.getLogger(__name__)


class Ledger:
    def __init__(self, root):
        self.root = Path(root)
        self.boot = uuid4().hex
        self.lock = None

    def save(self, record):
        if self.lock is None:
            lock = (self.root / (self.boot + '.lock')).open('xb')
            try:
                fcntl.flock(lock, fcntl.LOCK_EX)
            except OSError:
                lock.close()
                raise
            self.lock = lock
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.root, prefix='.run-', delete=False, mode='w') as stream:
                temporary = Path(stream.name)
                json.dump(record, stream, separators=(',', ':'))
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self.root / (record['id'] + '.json'))
            directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


ledger = Ledger(os.environ['PR_AGENT_RUN_DIR']) if os.environ.get('PR_AGENT_RUN_DIR') else None


class ReviewRun:
    def __init__(self, identity):
        self.record = dict(identity, id=uuid4().hex, boot=ledger.boot, started=time.time(),
                           state='running', head='', partial=False, pending=False, comment=None)
        self.provider = None
        self.command = None

    def save(self):
        try:
            ledger.save(self.record)
        except OSError as exc:
            logger.warning('无法保存原生审查记录 %s（%s）', self.record['id'], type(exc).__name__)

    def complete(self, state):
        self.record.update(state=state, finished=time.time())
        self.save()

    def update_coverage(self):
        command = self.command
        self.record['partial'] |= bool(command and (command.review_failed_chunk_count
                                       or command.partial_files_list or command.remaining_files_list))

    def prepare_report(self, body):
        if not isinstance(body, str):
            return None
        match = REPORT.search(body)
        if not match or match.start() > 1024:
            return None
        marker = '\n<!-- manager-pr-agent-run:' + self.record['id'] + ' -->'
        # 保留原生身份标记及报告的长度上限。达到长度上限时保留原文，
        # 仍可从这次直接写入的回执确认发布。
        if len(body) + len(marker) <= self.provider.max_comment_chars:
            body = body[:match.end()] + marker + body[match.end():]
            self.record.pop('report_sha256', None)
        else:
            self.record['report_sha256'] = sha256(body.encode()).hexdigest()
        self.record.update(pending=True, rejected=False)
        self.update_coverage()
        self.record['partial'] |= ('**Review coverage:**' in body or
                                   bool(re.search(r'[1-9][0-9]* chunk\(s\) failed and are not covered', body)) or
                                   (len(body) >= self.provider.max_comment_chars and body.endswith('...')))
        self.save()
        return body

    def record_receipt(self, reply):
        ident = getattr(reply, 'id', None)
        if type(ident) is int and ident > 0:
            self.record.update(comment=ident, pending=False)
            self.save()


class RecordingAgent(PRAgent):
    async def _create_command(self, command_class, pr_url, **kwargs):
        if ledger is None or command_class is not PRReviewer or not context.get('manager_review_identity'):
            return await super()._create_command(command_class, pr_url, **kwargs)
        attempt = ReviewRun(context['manager_review_identity'])
        attempt.save()
        try:
            command = await super()._create_command(command_class, pr_url, **kwargs)
        except asyncio.CancelledError:
            attempt.complete('publish_unknown')
            raise
        except Exception:
            attempt.complete('failed')
            raise

        provider = command.git_provider
        if isinstance(provider, GiteaProvider) and provider.pr_number == attempt.record['number']:
            attempt.provider = provider
            head = provider.get_pr_head_sha()
            if SHA.fullmatch(head):
                attempt.record['head'] = head
                attempt.save()
        elif isinstance(provider, GiteaProvider):
            # 审查实际读取的 PR 与签名事件不一致，保留待确认证据。
            attempt.complete('publish_unknown')
            return command

        original = command.run

        async def run():
            attempt.command = command
            token = active_run.set(attempt)
            try:
                result = await original()
                attempt.update_coverage()
                if attempt.record['pending']:
                    state = 'publish_unknown'
                elif command_failed() or attempt.record.get('rejected'):
                    state = 'failed'
                elif attempt.record['comment']:
                    state = 'partial' if attempt.record['partial'] else 'succeeded'
                elif getattr(command, '_structured_review_data', None) is not None:
                    state = 'partial' if attempt.record['partial'] else 'succeeded'
                else:
                    state = 'skipped'
                attempt.complete(state)
                return result
            except asyncio.CancelledError:
                attempt.complete('publish_unknown')
                raise
            except Exception:
                attempt.complete('publish_unknown' if attempt.record['pending'] else 'failed')
                raise
            finally:
                attempt.command = None
                active_run.reset(token)

        command.run = run
        return command


def observe_publication(api_type):
    """从本次 Gitea 请求取得评论 ID，处理创建与持续更新。"""
    def observe(original):
        @wraps(original)
        def send(api, owner, repo, index_or_id, comment):
            attempt = active_run.get()
            if not attempt or attempt.provider is None or attempt.provider.repo_api is not api:
                return original(api, owner, repo, index_or_id, comment)
            report = attempt.prepare_report(comment)
            try:
                reply = original(api, owner, repo, index_or_id, report if report is not None else comment)
            except Exception as exc:
                if report is not None and getattr(exc, 'status', None) in (400, 401, 403, 404, 422):
                    attempt.record['pending'] = False
                    attempt.record['rejected'] = True
                    attempt.save()
                raise
            if report is not None:
                attempt.record_receipt(reply)
            return reply
        return send

    # 保持上游两个方法的关键字参数兼容。
    create = observe(api_type.create_comment)
    edit = observe(api_type.edit_comment)

    def create_comment(api, owner, repo, index, comment):
        return create(api, owner, repo, index, comment)

    def edit_comment(api, owner, repo, comment_id, comment):
        return edit(api, owner, repo, comment_id, comment)

    api_type.create_comment = create_comment
    api_type.edit_comment = edit_comment
