"""原生审查回执进入同一列表与统计，支持中断恢复和组织隔离。"""
from contextlib import closing
import fcntl
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from ai_review import native_runs, statistics
from ai_review.store import Store


class NativeRunTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = Store(self.root / 'review.db')
        self.repo = self.store.save_repo(1, 7, {'enabled': True, 'repo_name': 'qa/example',
                                              'gitea_url': 'https://gitea.invalid'})['id']
        self.store.repo_status(self.repo, native_pr_agent='ready', bot_id=8,
                               access_scope={'binding_id': 2, 'instance_epoch': '原组织'})
        self.boot = uuid4().hex
        self.lock = (self.root / (self.boot + '.lock')).open('wb')
        self.addCleanup(self.lock.close)
        fcntl.flock(self.lock, fcntl.LOCK_EX)

    def event(self, state, **values):
        run = dict(id=uuid4().hex, boot=self.boot, repository=self.repo, repo_id=7, number=3,
                   head='a' * 40, started=time.time(), state=state, pending=False, partial=False)
        run.update(values)
        self.write(run)
        return run

    def write(self, run):
        (self.root / (run['id'] + '.json')).write_text(json.dumps(run))

    def sync(self):
        native_runs.import_records(self.store, self.root)

    def test_same_head_independent_attempts_and_counts(self):
        attempt = self.event('running')
        self.sync()
        self.assertEqual(self.store.jobs()['items'][0]['status'], 'running')
        attempt.update(state='succeeded', finished=time.time(), comment=12)
        self.write(attempt)
        self.event('partial', comment=13, partial=True)
        self.event('failed')
        self.event('skipped')
        self.sync()
        self.write(attempt)
        self.sync()
        rows = self.store.jobs(repository=self.repo)
        self.assertEqual(rows['total'], 4)
        self.assertEqual(self.store.jobs(status='partial')['total'], 1)
        self.assertEqual(self.store.jobs(allowed_repositories=[])['total'], 0)
        self.assertIsNone(self.store.claim())
        value = native_runs.get_task(self.store, native_runs.JOB_PREFIX + attempt['id'])
        self.assertEqual(value['report_url'], 'https://gitea.invalid/qa/example/pulls/3#issuecomment-12')
        window = statistics.period({'timezone': 'Asia/Shanghai'})
        overview = statistics.overview(self.store, window)
        self.assertEqual(overview['statuses'], dict(succeeded=1, partial=1, failed=1, skipped=1))
        self.assertEqual(sum(day['partial'] for day in overview['daily']), 1)
        self.assertEqual(overview['coverage']['missing_results'], 0)

    def test_interrupted_attempt_and_late_publication(self):
        attempt = self.event('running', pending=True, partial=True)
        self.sync()
        self.lock.close()
        self.sync()
        ident = native_runs.JOB_PREFIX + attempt['id']
        row = native_runs.get_task(self.store, ident)
        self.assertEqual(row['status'], 'publish_unknown')
        self.assertIsNone(row['finished_at'])
        marker = '<!-- manager-pr-agent-run:' + attempt['id'] + ' -->'
        with patch('ai_review.authorization.guarded_client') as create:
            client = create.return_value
            client.pages.return_value = [{'id': 19, 'user': {'id': 9}, 'body': marker},
                                         {'id': 20, 'user': {'id': 8}, 'body': marker}]
            native_runs.confirm_publication(self.store, lambda: False)
        row = native_runs.get_task(self.store, ident)
        self.assertEqual(row['status'], 'partial')
        self.assertTrue(row['report_url'].endswith('#issuecomment-20'))
        with closing(self.store.connect()) as c:
            self.assertEqual(json.loads(c.execute('SELECT access_scope FROM native_review_runs').fetchone()[0]),
                             {'binding_id': 2, 'instance_epoch': '原组织'})
