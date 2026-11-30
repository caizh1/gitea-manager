"""使用真实回执入库、状态同步与评论写入入口重现 PR 234 的时间差。"""
from datetime import datetime, timezone
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from ai_review.native_progress import NativeProgress, insert_signal
from ai_review.native_runs import import_records
from ai_review.pr_agent_signals import report_fingerprint
from ai_review.progress import ProgressSync
from ai_review.store import Store


PR = 234
HEAD = 'aae7eba' + '0' * 33
RUN = '12ab' * 8
START = 1796025066
REPORT_AT = 1796025196
RESULT_AT = 1796025470.864
FINISH = 1796025471.406
BOT = 17
URL = 'https://gitea.invalid/qa/code/pulls/234'
BODY = '## PR Reviewer Guide 🔍\n\n<!-- pr-agent:review:full -->\n<!-- manager-pr-agent-run:' + RUN + ' -->\n\n<table><tr><td>测试报告</td></tr></table>'


def stamp(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = Store(self.root / 'review.db')
        self.store.save_config(dict(revision=self.store.config()['revision'], engine='pr_agent', enabled=True))
        self.repo = self.store.save_repo(1, 7, dict(enabled=True, repo_name='qa/code', gitea_url='https://gitea.invalid'))['id']
        self.store.repo_status(self.repo, native_pr_agent='ready', bot_id=BOT)
        self.report = dict(id=6583, body=BODY, user={'id': BOT}, pull_request_url=URL,
                           created_at=stamp(REPORT_AT), updated_at=stamp(REPORT_AT))
        self.comments = {6583: self.report}
        self.events = []
        self.writes = []
        client = Mock(prefix='/repos/qa/code')
        self.pr = dict(merged=True, head={'sha': HEAD}, created_at=stamp(START - 60))
        client.pr.return_value = self.pr
        client.pages.side_effect = lambda path: list(self.comments.values())
        client.request.side_effect = self.request
        self.sync = NativeProgress(ProgressSync(self.store, lambda _: client))

    def request(self, method, path, data=None, params=None, **kwargs):
        if path == '/settings/api':
            return {'max_response_items': 50}
        if path.endswith('/timeline'):
            return self.events if params['page'] == 1 else []
        if method == 'GET':
            return self.comments.get(int(path.rsplit('/', 1)[1]))
        ident = 6578 if method == 'POST' else int(path.rsplit('/', 1)[1])
        self.writes.append((method, ident))
        row = dict(id=ident, body=data['body'], user={'id': BOT}, pull_request_url=URL)
        self.comments[ident] = row
        return row

    def record(self, **values):
        run = dict(id=RUN, boot='b' * 32, number=PR, repository=self.repo, repo_id=7, head=HEAD,
                   started=START + .01, finished=FINISH - .001, state='succeeded', comment=6583)
        run.update(values)
        (self.root / (run['id'] + '.json')).write_text(json.dumps(run))
        import_records(self.store, self.root)

    def signals(self):
        with self.store.tx() as c:
            insert_signal(c, self.repo, PR, '开工', dict(kind='start', at=START + 1))
            insert_signal(c, self.repo, PR, '输出', dict(kind='result', at=RESULT_AT, head=HEAD, fingerprint=report_fingerprint(BODY)))
            insert_signal(c, self.repo, PR, '结束', dict(kind='finish', began=START, at=FINISH, span='原生追踪', outcome='OK'))

    def summary(self):
        self.assertTrue(self.sync.sync(self.repo, PR))
        return self.comments[6578]['body'].split(' -->\n### ')[1]

    @patch('time.time', return_value=FINISH + 2)
    def test_late_receipt_repairs_existing_merged_summary_once(self, _clock):
        self.signals()
        self.assertIn('PR 已合并 · 暂时查不到本次审查结果', self.summary())
        self.record()
        self.assertIn({'repository': self.repo, 'number': PR}, self.sync.pending())
        self.assertEqual(self.summary(), 'AI Code Review · PR 已合并 · 审查完成\n\n[查看审查报告](#issuecomment-6583)')
        self.record()
        self.summary()
        self.assertEqual(self.writes, [('POST', 6578), ('PATCH', 6578)])
        self.assertEqual(self.store.jobs()['total'], 1)

    def test_expired_logs_and_future_gitea_clock(self):
        self.record(state='partial', partial=True)
        self.events = [dict(id=6540, type='pull_push', created_at=stamp(FINISH + 250))]
        self.report['updated_at'] = stamp(FINISH + 270)
        self.assertIn('部分完成\n\n[查看审查报告](#issuecomment-6583)', self.summary())
        self.events.append(dict(id=6600, type='reopen', created_at=stamp(FINISH + 270)))
        self.assertNotIn('查看审查报告', self.summary())
        self.assertNotIn('查看审查报告', self.summary())

    def test_live_comment_must_still_belong_to_this_run_and_pr(self):
        self.record()
        self.assertIn('审查完成', self.summary())
        for change in (dict(user={'id': BOT + 1}), dict(pull_request_url=URL + '0'),
                       dict(body=BODY.replace(RUN, 'd' * 32))):
            with self.subTest(change=change), patch.dict(self.report, change):
                self.assertIn('暂时查不到本次审查结果', self.summary())
        self.comments.pop(6583)
        self.assertNotIn('查看审查报告', self.summary())

    def test_later_attempt_on_same_head_cannot_reuse_persistent_comment(self):
        self.record()
        self.assertIn('审查完成', self.summary())
        newer = 'e' * 32
        self.record(id=newer, started=FINISH + 10, finished=FINISH + 60, comment=6583)
        self.assertIn('暂时查不到本次审查结果', self.summary())
        self.report['body'] = BODY.replace(RUN, newer)
        self.assertIn('审查完成', self.summary())
        self.pr['head']['sha'] = 'f' * 40
        self.assertNotIn('查看审查报告', self.summary())

    def test_new_unrecorded_command_does_not_inherit_success(self):
        self.record()
        self.assertIn('审查完成', self.summary())
        with self.store.tx() as c:
            insert_signal(c, self.repo, PR, '另一次开工', dict(kind='start', at=FINISH + 2))
        with patch('time.time', return_value=FINISH + 3):
            self.assertNotIn('查看审查报告', self.summary())
        with patch('time.time', return_value=FINISH + 8 * 86400):
            self.assertNotIn('查看审查报告', self.summary())
            self.assertNotIn('查看审查报告', self.summary())

    def test_full_size_report_requires_matching_body_digest(self):
        body = '## PR Reviewer Guide 🔍\n<!-- pr-agent:review:full -->\n'.ljust(65000, '文')
        self.report['body'] = body
        self.record(report_sha256=sha256(body.encode()).hexdigest())
        self.assertIn('审查完成', self.summary())
        self.report['body'] = body[:-1] + '改'
        self.assertIn('暂时查不到本次审查结果', self.summary())

    @patch('time.time', return_value=FINISH + 2)
    def test_overlapping_unfinished_retry_cannot_take_completed_receipt(self, _clock):
        self.record()
        self.signals()
        with self.store.tx() as c:
            insert_signal(c, self.repo, PR, '重叠开工', dict(kind='start', at=RESULT_AT - 10))
        self.assertNotIn('查看审查报告', self.summary())

    def test_latest_failed_attempt_and_identical_pr_number_in_another_repo(self):
        self.record()
        self.record(id='e' * 32, started=FINISH + 1, finished=FINISH + 2, state='failed', comment=None)
        other = self.store.save_repo(1, 8, dict(enabled=True, repo_name='qa/other', gitea_url='https://gitea.invalid'))['id']
        self.store.repo_status(other, native_pr_agent='ready', bot_id=BOT)
        self.record(id='f' * 32, repository=other, repo_id=8, started=FINISH + 3, finished=FINISH + 4)
        self.assertIn('PR 已合并 · 审查失败', self.summary())
        self.assertNotIn('查看审查报告', self.summary())

    def test_v27_upgrade_requeues_existing_receipt_without_logs_or_new_review(self):
        self.record()
        with self.store.tx() as c:
            c.execute('DROP INDEX native_runs_pr_created')
            c.execute('ALTER TABLE native_review_runs DROP COLUMN report_sha256')
            c.execute('ALTER TABLE native_review_runs DROP COLUMN progress_epoch')
            c.execute('DELETE FROM pr_state')
            c.execute('DELETE FROM native_progress_prs')
            c.execute('PRAGMA user_version=27')
        upgraded = Store(self.store.path)
        with closing(upgraded.connect()) as c:
            self.assertEqual(c.execute('SELECT id,comment FROM native_review_runs').fetchone()[:], ('pr-agent-' + RUN, 6583))
            self.assertEqual(c.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 0)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM pr_state').fetchone()[0], 0)
        with patch('services.upgrade_maintenance.active', return_value=True):
            self.assertFalse(self.sync.refresh_pending())
            self.assertEqual(self.sync.pending(), [])
        self.assertTrue(self.sync.refresh_pending())
        self.assertIn({'repository': self.repo, 'number': PR}, self.sync.pending())
        self.assertIn('审查完成', self.summary())
