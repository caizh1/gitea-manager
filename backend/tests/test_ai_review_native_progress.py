"""验证原生运行信号、提交隔离和 Gitea 实际发布证据。"""
import contextlib
import json
import unittest
from unittest.mock import Mock

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from ai_review.common import PublishUnknown, WriteRejected
from ai_review.gitea import Gitea

from ai_review.native_progress import current_epoch, insert_signal, migrate, project, published_reports
from ai_review.pr_agent_signals import docker_records, pr_locator, report_fingerprint, signal_from


HEAD = 'a' * 40
OLD_HEAD = 'c' * 40
REPORT = '## PR Reviewer Guide 🔍\n\n<!-- pr-agent:review:full -->\n\n<table>\n<tr><td>固定测试结果</td></tr>\n</table>'
FINGERPRINT = report_fingerprint(REPORT)


def started(at):
    return {'kind': 'start', 'at': at}


def ended(start, end, span='新任务', outcome='OK'):
    return {'kind': 'finish', 'began': start, 'at': end, 'outcome': outcome, 'span': span}


def result(at, head=HEAD):
    return {'kind': 'result', 'at': at, 'head': head, 'fingerprint': FINGERPRINT}


def receipt(at, partial=False):
    return {'id': 4, 'at': at, 'fingerprint': FINGERPRINT, 'partial': partial}


class ProjectionTests(unittest.TestCase):
    def test_running_requires_live_agent_and_expires(self):
        self.assertEqual(project([], [], {}, HEAD, 3, 10, None, 60, 40)['state'], 'queued')
        live = {'started': 3, 'checked': 40}
        self.assertEqual(project([started(31)], [], {}, HEAD, 3, 10, live, 60, 40)['state'], 'running')
        self.assertEqual(project([started(31)], [], {}, HEAD, 3, 10, {'started': 33, 'checked': 39}, 60, 40)['state'],
                         'publish_unknown')

    def test_completed_command_requires_matching_current_publication(self):
        signals = [started(21), result(31.2), ended(20, 32.1)]
        for reports, expected in (([], 'publish_unknown'), ([receipt(29)], 'publish_unknown'),
                                  ([receipt(31)], 'succeeded'), ([receipt(31, True)], 'partial')):
            self.assertEqual(project(signals, reports, {}, HEAD, 3, 10, None, 60, 40)['state'], expected)
        self.assertEqual(project(signals, [receipt(31)], {}, OLD_HEAD, 3, 10, None, 60, 40)['state'],
                         'publish_unknown')

    def test_total_model_failure_has_a_terminal_state_without_comment(self):
        signals = [started(21), ended(20, 32, outcome='ERROR')]
        self.assertEqual(project(signals, [], {}, HEAD, 3, 10, None, 60, 45)['state'], 'failed')
        signals += [result(31.1)]
        self.assertEqual(project(signals, [], {}, HEAD, 3, 10, None, 60, 45)['state'], 'publish_unknown')

    def test_killed_attempt_cannot_block_review_after_agent_restart(self):
        signals = [started(20), started(30), result(40), ended(29, 42)]
        source = {'started': 24, 'checked': 45}
        self.assertEqual(project(signals, [receipt(40)], {}, HEAD, 0, 10, source, 60, 45)['state'], 'succeeded')

    def test_late_end_does_not_close_the_new_review(self):
        old_end = ended(19, 39, span='旧任务')
        signals = [started(20), old_end, started(30)]
        live = {'started': 5, 'checked': 40}
        self.assertEqual(project(signals, [receipt(38)], {}, HEAD, 4, 28, live, 60, 40)['state'], 'running')
        # 两个输出落在同一追踪窗口时，无法证明哪一个属于新的运行。
        ambiguous = signals + [result(38, OLD_HEAD), result(38.2), ended(29, 43)]
        self.assertEqual(project(ambiguous, [receipt(42)], {}, HEAD, 4, 28, live, 60, 45)['state'], 'publish_unknown')
        separated = signals + [result(38, OLD_HEAD), result(42), ended(29, 43)]
        self.assertEqual(project(separated, [receipt(42)], {}, HEAD, 4, 28, live, 60, 45)['state'], 'succeeded')

    def test_same_second_unconfirmed_republish_is_not_succeeded(self):
        signals = [started(20.1), result(20.2), ended(20.05, 20.4, span='上一次'),
                   started(20.6), result(20.7), ended(20.5, 20.9)]
        self.assertEqual(project(signals, [receipt(20)], {}, HEAD, 0, 10, None, 60, 40)['state'],
                         'publish_unknown')

    def test_previous_opening_is_not_running_after_same_second_push(self):
        prior = {'epoch': 3, 'head': OLD_HEAD, 'state': 'running', 'started': 30.1}
        live = {'started': 10, 'checked': 35}
        self.assertEqual(project([started(30.1)], [], prior, HEAD, 4, 30, live, 60, 35)['state'], 'queued')

    def test_duplicate_deliveries_agree_after_both_commands_end(self):
        signals = [started(20.1), started(20.6), result(25.2), result(25.4),
                   ended(20, 26.4, span='第一次'), ended(20.5, 26.7)]
        created = dict(receipt(25), created=25)
        updated = dict(receipt(26), receipt=5, head=HEAD)
        self.assertEqual(project(signals, [created], {}, HEAD, 0, 10, None, 60, 40)['state'], 'publish_unknown')
        self.assertEqual(project(signals, [created, updated], {}, HEAD, 0, 10, None, 60, 40)['state'], 'succeeded')
        # 原评论的更新时间和更新通知可能是同一次编辑。
        self.assertEqual(project(signals, [dict(created, created=20), updated], {},
                                 HEAD, 0, 10, None, 60, 40)['state'], 'publish_unknown')

    def test_different_results_can_be_bound_when_other_command_has_already_ended(self):
        older, newer = result(25.2), dict(result(27.1), fingerprint='新报告指纹')
        signals = [started(20.1), started(20.6), older, newer,
                   ended(20, 26.4, span='第一次'), ended(20.5, 28.7)]
        earlier = receipt(25)
        latest = dict(receipt(27), fingerprint='新报告指纹', partial=True)
        self.assertEqual(project(signals, [earlier], {}, HEAD, 0, 10, None, 60, 40)['state'], 'publish_unknown')
        self.assertEqual(project(signals, [earlier, latest], {}, HEAD, 0, 10, None, 60, 40)['state'], 'partial')

    def test_recorded_success_survives_signal_expiry(self):
        view = project([started(20), result(21), ended(19, 22)], [receipt(21)], {}, HEAD, 1, 10, None, 60, 22)
        self.assertEqual(project([], [receipt(21)], view, HEAD, 1, 10, None, 60, 800_000), view)
        self.assertEqual(project([], [receipt(21)], view, HEAD, 2, 10, None, 60, 800_000)['state'], 'queued')

    def test_only_authored_gitea_reports_are_publication_evidence(self):
        body = REPORT + '\n\n⚠️ **Review coverage:** The following files were not included in this review because of the token budget:'
        row = {'type': 'comment', 'id': 4, 'user': {'id': 3}, 'body': body, 'updated_at': '2026-11-27T06:30:00Z'}
        self.assertEqual(published_reports([row], 3, lambda _: True)[0]['partial'], True)
        self.assertEqual(published_reports([row], 4, lambda _: True), [])
        self.assertEqual(published_reports([row], 3, lambda _: False), [])
        self.assertEqual(current_epoch({}, [dict(row, type='reopen', created_at=row['updated_at'])])[0], 4)

    def test_update_notice_confirms_an_identical_report_on_the_same_commit(self):
        base = 'http://example.invalid/gitea/demo/code'
        pr_url = base + '/pulls/7'
        report = {'id': 4, 'user': {'id': 3}, 'body': REPORT, 'pull_request_url': pr_url,
                  'updated_at': '2026-11-27T06:30:00Z'}
        notice = {'id': 15, 'user': {'id': 3}, 'pull_request_url': pr_url, 'created_at': '2026-11-27T06:31:00Z',
                  'body': f'**[持续更新的审查]({pr_url}#issuecomment-4)** 已更新至最新提交 {base}/commit/{HEAD}'}
        proofs = published_reports([report, notice], 3, lambda _: True)
        self.assertEqual([(row['id'], row.get('receipt'), row.get('head')) for row in proofs],
                         [(4, None, None), (4, 15, HEAD)])
        for invalid in (dict(notice, user={'id': 5}), dict(notice, body=notice['body'].replace('/pulls/7', '/pulls/8')),
                        dict(notice, body=notice['body'].replace(base + '/commit/', base + '-other/commit/'))):
            self.assertEqual(len(published_reports([report, invalid], 3, lambda _: True)), 1)


class LogTests(unittest.TestCase):
    def test_end_notification_from_docker_multiline_output(self):
        url = 'http://example.invalid/gitea/api/v1/repos/demo/code/pulls/7'
        end = {'name': 'pr_agent review', 'context': {'span_id': '0x' + 'a' * 16},
               'attributes': {'vcs.provider.name': 'gitea', 'pr_agent.command': 'review', 'pr_agent.pr_url': url},
               'status': {'status_code': 'ERROR'}, 'start_time': '2026-11-27T06:30:00.123456Z',
               'end_time': '2026-11-27T06:30:01.789123Z'}
        stamp = '2026-11-27T06:30:02.000001000Z'
        blob = ''.join(stamp + ' ' + line + '\n' for line in json.dumps(end, indent=4).splitlines()).encode()
        self.assertEqual(list(docker_records([blob[:14], blob[14:189], blob[189:]])), [(stamp, end)])
        self.assertEqual(signal_from(end, 0)[1]['outcome'], 'ERROR')
        self.assertEqual(pr_locator(url), pr_locator('http://example.invalid/gitea/demo/code/pulls/7'))
        self.assertNotEqual(pr_locator(url), pr_locator('http://other.invalid/gitea/demo/code/pulls/7'))

    def test_signal_replay_is_idempotent_and_same_pr_number_is_isolated(self):
        import sqlite3
        with contextlib.closing(sqlite3.connect(':memory:')) as db:
            db.execute('''CREATE TABLE pr_state(repository INTEGER,number INTEGER,generation INTEGER,signature TEXT,
                       progress_seq INTEGER DEFAULT 1,PRIMARY KEY(repository,number))''')
            migrate(db)
            for repository in (1, 2, 1, 2, 1):
                insert_signal(db, repository, 7, '同一追踪', started(12))
            self.assertEqual(db.execute('SELECT repository,progress_seq FROM pr_state ORDER BY repository').fetchall(),
                             [(1, 1), (2, 1)])


class TransportTests(unittest.TestCase):
    def test_only_unsent_requests_can_safely_retry_creating_a_comment(self):
        client = object.__new__(Gitea)
        client.url, client.guard = 'https://example.invalid', None
        creation = '/repos/demo/code/issues/7/comments'
        refused = requests.ConnectionError(MaxRetryError(None, '/', NewConnectionError(None, '连接失败')))
        for failure in (requests.ConnectTimeout(), refused):
            client.session = Mock()
            client.session.request.side_effect = failure
            with self.assertRaises(WriteRejected) as rejected:
                client.request('POST', creation, {'body': '隔离验收'})
            self.assertTrue(rejected.exception.retryable)
        client.session.request.side_effect = requests.ReadTimeout()
        with self.assertRaises(PublishUnknown):
            client.request('POST', creation, {'body': '隔离验收'})


if __name__ == '__main__':
    unittest.main()
