"""Branch testing contracts with fake services and a local fake CLI; no browser or model."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from branch_testing import BranchTestingLauncher


FAKE = r'''import json, os, pathlib, sys, time
args = sys.argv[1:]
prompt = sys.stdin.read()
pathlib.Path(os.environ['TEST_CAPTURE']).write_text(json.dumps(dict(args=args, prompt=prompt, cwd=os.getcwd())))
mode = os.environ.get('TEST_MODE', 'passed')
print(json.dumps(dict(type='thread.started', thread_id='fixture-test-thread')), flush=True)
if mode == 'failure':
    print(json.dumps(dict(type='turn.failed')), flush=True)
    sys.exit(1)
report = pathlib.Path(args[args.index('--output-last-message') + 1])
if mode != 'missing':
    (report.parent / 'test-status.json').write_text(json.dumps(dict(status=mode)))
report.write_text('# 测试报告\n\n逐条结果。')
print(json.dumps(dict(type='turn.completed')), flush=True)
time.sleep(.03)
'''


class BranchTestingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='branch-testing-check-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.path = str(self.root / '中文 #& 项目')
        Path(self.path).mkdir()
        self.branch = 'M-123-【Unity】需求'
        self.state = dict(path=self.path, branch=self.branch, head='a' * 40, operations=[], conflicts=[])
        self.repo = SimpleNamespace(snapshot=Mock(side_effect=lambda _: dict(self.state)),
            worktrees=lambda: [dict(path=self.path, branch=self.branch)],
            resolver=SimpleNamespace(guard=Mock()), batch=SimpleNamespace(guard=Mock()))
        self.item = dict(status='running', ports=[8081], backend='http://127.0.0.1:8185', backend_source='runtime')
        self.services = SimpleNamespace(config={}, status=Mock(side_effect=lambda **_: dict(items={self.path: dict(self.item)})), start=Mock())
        self.options = dict(supported=True, preset='bibase', backend_override=True)
        self.skill = self.root / '.agents/skills/lark-requirement-frontend-test/SKILL.md'
        self.skill.parent.mkdir(parents=True)
        self.skill.write_text('# test skill')
        self.executable = self.root / 'fake-codex'
        self.executable.write_text('#!' + sys.executable + '\n' + FAKE)
        self.executable.chmod(0o700)
        self.capture = self.root / 'capture.json'
        self.directories = []
        def directory(prefix):
            target = self.root / (prefix + str(len(self.directories)))
            target.mkdir()
            self.directories.append(target)
            return str(target)
        patches = [patch('branch_testing.Path.home', return_value=self.root),
            patch('branch_testing.shutil.which', return_value=str(self.executable)),
            patch('branch_testing.service_options', return_value=self.options),
            patch('branch_testing.tempfile.mkdtemp', side_effect=directory),
            patch.dict(os.environ, TEST_CAPTURE=str(self.capture), TEST_MODE='passed')]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        opener = patch('branch_testing.open_codex')
        self.opener = opener.start()
        self.addCleanup(opener.stop)
        connector = patch('branch_testing.socket.create_connection')
        self.connector = connector.start()
        self.addCleanup(connector.stop)
        self.launcher = BranchTestingLauncher(self.repo, self.services)
        self.addCleanup(self.close)

    def close(self):
        self.launcher.close()
        for job in self.launcher.jobs.values():
            job['worker'].join(timeout=5)

    def start(self):
        return self.launcher.start(dict(path=self.path, branch=self.branch))

    def finish(self):
        job = self.launcher.jobs[self.path]
        job['worker'].join(timeout=5)
        self.assertFalse(job['worker'].is_alive())
        return self.launcher.status()[self.path]

    def test_running_branch_uses_skill_and_hands_off_only_after_cli_exit(self):
        observed = []
        def opened(url):
            process = self.launcher.jobs[self.path]['process']
            observed.append((url, process.poll(), process.stdout.closed, process.stdin.closed))
        self.opener.side_effect = opened
        self.start()
        result = self.finish()
        capture = json.loads(self.capture.read_text())
        self.assertEqual((result['status'], result['result_status']), ('finished', 'passed'))
        self.services.start.assert_not_called()
        self.assertEqual(capture['cwd'], self.path)
        self.assertTrue(capture['prompt'].startswith('$lark-requirement-frontend-test\n'))
        for value in [str(self.skill), self.branch, 'http://127.0.0.1:8081/', 'http://127.0.0.1:8185', '不调整尺寸', '验收', '不授权业务修复', '点击此按钮授权本需求的 Chrome 浏览器交互、截图验收']:
            self.assertIn(value, capture['prompt'])
        args = capture['args']
        self.assertEqual(args[args.index('-C') + 1], self.path)
        self.assertEqual(args[args.index('--sandbox') + 1], 'workspace-write')
        self.assertNotIn('--model', args)
        self.assertNotIn('--dangerously-bypass-approvals-and-sandbox', args)
        self.assertEqual(observed, [('codex://threads/fixture-test-thread', 0, True, True)])

    def test_stopped_and_failed_branch_start_once_with_local_target(self):
        for state in ('stopped', 'failed'):
            with self.subTest(state=state):
                self.item['status'] = state
                self.services.config = {'test_backend': 'https://remote.example'}
                def start(data):
                    self.item['status'] = 'running'
                    return dict(items={self.path: dict(self.item)})
                self.services.start.side_effect = start
                self.services.start.reset_mock()
                self.start()
                self.assertEqual(self.finish()['result_status'], 'passed')
                self.services.start.assert_called_once_with(dict(path=self.path, branch=self.branch, backend='http://127.0.0.1:8185'))

    def test_saved_local_backend_is_used(self):
        self.services.config = {'test_backend': 'http://localhost:9000'}
        self.item.update(status='stopped', backend='http://localhost:9000')
        self.services.start.side_effect = lambda _: dict(items={self.path: {**self.item, 'status': 'running'}})
        self.start()
        self.assertEqual(self.finish()['result_status'], 'passed')
        self.assertEqual(self.services.start.call_args.args[0]['backend'], 'http://localhost:9000')

    def test_starting_service_is_waited_for_and_never_started_again(self):
        self.services.status.side_effect = [dict(items={self.path: {'status': 'starting'}}), dict(items={self.path: self.item})]
        with patch.object(self.launcher.closed, 'wait', return_value=False):
            self.start()
            self.assertEqual(self.finish()['result_status'], 'passed')
        self.services.start.assert_not_called()

    def test_unknown_stopping_remote_or_unverified_service_blocks_cli(self):
        for update in [dict(status='unknown'), dict(status='stopping'), dict(backend='https://remote.example'),
                       dict(backend_source='config'), dict(ports=[]), dict(processes=[dict(backends=[])])]:
            with self.subTest(update=update):
                self.item = dict(status='running', ports=[8081], backend='http://127.0.0.1:8185', backend_source='runtime')
                self.item.update(update)
                self.start()
                self.assertEqual(self.finish()['status'], 'failed')
                self.assertFalse(self.capture.exists())
                self.services.start.assert_not_called()

    def test_backend_unavailable_blocks_cli_without_starting_backend(self):
        self.connector.side_effect = OSError('connection refused')
        self.start()
        self.assertIn('本地后端未连接', self.finish()['summary'])
        self.assertFalse(self.capture.exists())

    def test_service_start_failure_and_timeout_preserve_failure(self):
        self.item['status'] = 'stopped'
        self.services.start.side_effect = ValueError('缺少 Vite 依赖')
        self.start()
        self.assertEqual(self.finish()['summary'], '缺少 Vite 依赖')
        self.item['status'] = 'starting'
        with patch('branch_testing.time.monotonic', side_effect=[0, 100]):
            self.start()
            self.assertIn('启动尚未确认', self.finish()['summary'])
        self.assertFalse(self.capture.exists())

    def test_missing_skill_cli_and_changed_branch_reject_before_side_effects(self):
        self.skill.unlink()
        with self.assertRaisesRegex(ValueError, 'skill'):
            self.start()
        self.skill.write_text('# restored')
        with patch('branch_testing.shutil.which', return_value=None), self.assertRaisesRegex(ValueError, 'CLI'):
            self.start()
        with self.assertRaisesRegex(ValueError, '分支已变化'):
            self.launcher.start(dict(path=self.path, branch='other'))
        self.state['operations'] = ['MERGE_HEAD']
        with self.assertRaisesRegex(ValueError, 'Git 操作'):
            self.start()
        self.assertEqual(self.launcher.status(), {})
        self.services.start.assert_not_called()

    def test_head_change_during_preparation_blocks_cli(self):
        self.repo.snapshot.side_effect = [self.state, {**self.state, 'head': 'b' * 40}]
        self.start()
        self.assertIn('版本已变化', self.finish()['summary'])
        self.assertFalse(self.capture.exists())

    def test_duplicate_click_reuses_active_job_and_guard_blocks_mutation(self):
        release = threading.Event()
        original = self.launcher.prepare_service
        def prepare(context):
            release.wait(3)
            return original(context)
        self.launcher.prepare_service = prepare
        try:
            first = self.start()
            self.assertEqual(self.start(), first)
            with self.assertRaisesRegex(ValueError, '测试任务仍在运行'):
                self.launcher.guard()
            self.assertEqual(len(self.directories), 1)
        finally:
            release.set()
        self.assertEqual(self.finish()['result_status'], 'passed')
        self.launcher.guard()

    def test_incomplete_failed_invalid_or_missing_results_never_become_passed(self):
        for mode in ('incomplete', 'failed', 'invalid', 'missing', 'failure'):
            with self.subTest(mode=mode), patch.dict(os.environ, TEST_MODE=mode):
                self.start()
                result = self.finish()
                self.assertNotEqual(result.get('result_status'), 'passed')
                self.assertEqual(result['status'], 'finished' if mode in ('incomplete', 'failed') else 'failed')

    def test_open_failure_keeps_session_link_and_close_cancels_starting_wait(self):
        self.opener.side_effect = OSError('desktop unavailable')
        self.start()
        result = self.finish()
        self.assertTrue(result['warning'])
        self.assertEqual(result['url'], 'codex://threads/fixture-test-thread')
        self.item['status'] = 'starting'
        self.start()
        self.launcher.close()
        self.assertEqual(self.finish()['status'], 'failed')
        with self.assertRaisesRegex(ValueError, '正在关闭'):
            self.start()


if __name__ == '__main__':
    unittest.main()
