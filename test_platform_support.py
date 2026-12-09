"""Local platform behavior exercised without starting services or native UI."""
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch
import platform_support as platform
import workbench_runtime as runtime
from server import Handler
from windows.bridge import main as bridge_main


class LocalSkillChecks(unittest.TestCase):
    def test_uses_user_skills_then_configured_home_then_legacy_home(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            configured = home / 'custom codex'
            roots = (home / '.agents', configured, home / '.codex')
            paths = [root / 'skills/dev-command-workflow/SKILL.md' for root in roots]
            for path in paths:
                path.parent.mkdir(parents=True)
                path.write_text('# fixture')
            with patch.object(Path, 'home', return_value=home), patch.dict('os.environ', CODEX_HOME=str(configured)):
                for path in paths:
                    with self.subTest(root=path.parent.parent):
                        self.assertEqual(platform.local_skill('dev-command-workflow'), path)
                        path.unlink()


class WindowsPlatformChecks(unittest.TestCase):
    def test_acl_rejects_public_grants_other_owner_and_reparse_points(self):
        sid = 'S-1-5-21-100-200-300-1001'
        cases = [
            (f'O:{sid}D:PAI(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)', True),
            (f'O:{sid}D:(A;;FA;;;{sid})(A;;FA;;;OW)', True),
            (f'O:{sid}D:(A;;FA;;;{sid})(A;;FA;;;S-1-3-4)', True),
            (f'O:{sid}D:(A;;FA;;;OW)', False),
            (f'O:{sid}D:(A;;FA;;;{sid})(A;;FA;;;WD)', False),
            (f'O:BAD:(A;;FA;;;{sid})', False),
            (f'O:{sid}', False),
        ]
        with patch.object(platform, 'current_sid', return_value=sid), \
             patch.object(Path, 'lstat', return_value=SimpleNamespace(st_file_attributes=0)):
            for descriptor, expected in cases:
                with self.subTest(descriptor=descriptor), patch.object(platform, '_security_descriptor', return_value=descriptor):
                    self.assertEqual(platform.private_windows_path('fixture'), expected)
        with patch.object(Path, 'lstat', return_value=SimpleNamespace(st_file_attributes=1024)), \
             patch.object(platform, '_security_descriptor') as descriptor:
            self.assertFalse(platform.private_windows_path('fixture'))
            descriptor.assert_not_called()

    def test_windows_runtime_descriptor_retries_short_read_contention(self):
        with patch.object(platform, 'IS_WINDOWS', True), patch.object(runtime.time, 'sleep') as pause, \
             patch.object(runtime, 'checked', side_effect=[PermissionError(), FileNotFoundError()]) as checked:
            self.assertIsNone(runtime.read_instance('fixture'))
            self.assertEqual(checked.call_count, 2)
            pause.assert_called_once()
        with patch.object(platform, 'IS_WINDOWS', True), patch.object(runtime.time, 'sleep'), \
             patch.object(runtime, 'checked', side_effect=PermissionError()) as checked:
            with self.assertRaises(PermissionError):
                runtime.read_instance('fixture')
            self.assertEqual(checked.call_count, 6)

    def test_cmd_shims_resolve_to_node_without_shell_expansion(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'node tools & space'
            script = root / 'node_modules/@openai/codex/bin/codex.js'
            script.parent.mkdir(parents=True)
            script.write_text('// fixture')
            def which(name):
                return str(root / ('node.exe' if name == 'node' else 'codex.cmd'))
            with patch.object(platform, 'IS_WINDOWS', True), patch.object(platform.shutil, 'which', side_effect=which):
                command = platform.windows_command(['codex', 'exec', 'literal & $() 中文'])
            self.assertEqual(command, [str(root / 'node.exe'), str(script), 'exec', 'literal & $() 中文'])
            with patch.object(platform, 'IS_WINDOWS', True), patch.object(platform.shutil, 'which', return_value=str(root / 'unknown.cmd')):
                with self.assertRaisesRegex(ValueError, '受支持'):
                    platform.windows_command(['unknown', 'literal'])

    def test_process_identity_detects_worktree_change(self):
        process = Mock()
        process.cwd.return_value = str(Path('/changed').resolve())
        fake = SimpleNamespace(Process=Mock(return_value=process), NoSuchProcess=ProcessLookupError, AccessDenied=PermissionError)
        with patch.object(platform, 'windows_psutil', return_value=fake), self.assertRaisesRegex(ValueError, '工作区已变化'):
            platform.process_identities([dict(pid=10, cwd=str(Path('/expected').resolve()))])

    def test_frontend_inventory_keeps_ports_and_actual_worktree(self):
        process = Mock(pid=321)
        process.name.return_value = 'node.exe'
        process.cmdline.return_value = ['node.exe', r'C:\repo\node_modules\vite\bin\vite.js', '--mode', 'dev']
        process.cwd.return_value = str(Path('/project').resolve())
        process.net_connections.return_value = [SimpleNamespace(status='LISTEN', laddr=SimpleNamespace(ip='0.0.0.0', port=8081))]
        fake = SimpleNamespace(CONN_LISTEN='LISTEN', NoSuchProcess=ProcessLookupError, AccessDenied=PermissionError)
        with patch.object(platform, 'windows_psutil', return_value=fake), patch.object(platform, 'owned_processes', return_value=[process]):
            self.assertEqual(platform.service_inventory(), [dict(pid=321, cwd=str(Path('/project').resolve()), ports=[8081], bindings=[dict(host='0.0.0.0', port=8081)], mode='dev')])

    def test_shutdown_requires_confirmation_and_refuses_active_tasks(self):
        handler = Handler.__new__(Handler)
        handler.path = '/api/runtime/shutdown'
        handler.headers_ok = Mock()
        handler.reply = Mock()
        server = SimpleNamespace(token='test-token', shutdown=Mock(),
            repo=SimpleNamespace(batch=SimpleNamespace(guard=Mock()), resolver=SimpleNamespace(guard=Mock())),
            development=SimpleNamespace(status=Mock(return_value={'task': {'status': 'running'}})))
        handler.server = server
        for data in ({}, {'confirmed': True}):
            body = json.dumps(data).encode()
            handler.headers = {'X-Session-Token': 'test-token', 'Content-Type': 'application/json', 'Content-Length': str(len(body))}
            handler.rfile = io.BytesIO(body)
            with patch('server.threading.Thread') as thread:
                handler.do_POST()
            self.assertEqual(handler.reply.call_args.args[0], 400)
            thread.assert_not_called()
        server.development.status.return_value = {}
        body = b'{"confirmed":true}'
        handler.headers['Content-Length'] = str(len(body)); handler.rfile = io.BytesIO(body)
        with patch('server.threading.Thread') as thread:
            handler.do_POST()
        self.assertEqual(handler.reply.call_args.args, (200, {'status': 'stopping'}))
        thread.assert_called_once_with(target=server.shutdown, daemon=True)
        thread.return_value.start.assert_called_once()

    def test_bridge_listing_cannot_start_a_workbench(self):
        with patch('sys.argv', ['bridge.py', 'list']), patch('windows.bridge._read', return_value={'default_id': '', 'projects': {}}), \
             patch('windows.bridge.launch') as launch, patch('sys.stdout', new_callable=io.StringIO) as output:
            self.assertEqual(bridge_main(), 0)
            self.assertEqual(json.loads(output.getvalue())['projects'], [])
            launch.assert_not_called()

    def test_restart_requires_current_identity_confirmation_and_idle_tasks(self):
        handler = Handler.__new__(Handler)
        handler.path = '/api/runtime/restart'
        handler.headers_ok = Mock()
        handler.reply = Mock()
        server = SimpleNamespace(token='test-token', shutdown=Mock(), restart_requested=False,
            runtime=SimpleNamespace(identity={'identity': 'current-instance'}),
            repo=SimpleNamespace(batch=SimpleNamespace(guard=Mock()), resolver=SimpleNamespace(guard=Mock())),
            development=SimpleNamespace(status=Mock(return_value={})))
        handler.server = server
        data = dict(confirmed=True, expected_identity='current-instance')

        def request(payload, token='test-token'):
            body = json.dumps(payload).encode()
            handler.headers = {'X-Session-Token': token, 'Content-Type': 'application/json', 'Content-Length': str(len(body))}
            handler.rfile = io.BytesIO(body)
            handler.do_POST()

        with patch('server.threading.Thread') as thread:
            for payload in ({}, {**data, 'confirmed': False}, {**data, 'expected_identity': 'stale'}):
                request(payload)
                self.assertEqual(handler.reply.call_args.args[0], 400)
            request(data, token='wrong')
            self.assertEqual(handler.reply.call_args.args[0], 400)
            for guard in (server.repo.batch.guard, server.repo.resolver.guard):
                guard.side_effect = ValueError('active task')
                request(data)
                self.assertEqual(handler.reply.call_args.args[0], 400)
                guard.side_effect = None
            server.development.status.return_value = {'task': {'status': 'running'}}
            request(data)
            self.assertEqual(handler.reply.call_args.args[0], 400)
            self.assertFalse(server.restart_requested)
            thread.assert_not_called()
            server.development.status.return_value = {}
            request(data)
            self.assertEqual(handler.reply.call_args.args, (200, {'status': 'restarting'}))
            self.assertTrue(server.restart_requested)
            thread.assert_called_once_with(target=server.shutdown, daemon=True)
            request(data)
            self.assertEqual(handler.reply.call_args.args[0], 400)
            self.assertEqual(thread.call_count, 1)
            server.restart_requested = False
            thread.return_value.start.side_effect = RuntimeError('fixture thread failure')
            request(data)
            self.assertEqual(handler.reply.call_args.args[0], 400)
            self.assertFalse(server.restart_requested)
            thread.return_value.start.side_effect = None
            handler.reply.side_effect = [BrokenPipeError('client disconnected'), None]
            request(data)
            self.assertTrue(server.restart_requested)
            self.assertEqual(thread.return_value.start.call_count, 3)

    def test_shutdown_cli_requires_explicit_confirmation(self):
        with patch('sys.argv', ['bridge.py', 'shutdown']), patch('windows.bridge.shutdown_all') as shutdown, \
             patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(bridge_main(), 1)
            shutdown.assert_not_called()
class ProjectStartupChecks(unittest.TestCase):
    def test_slow_launch_outlives_previous_ten_second_limit(self):
        from launch_codex import launch

        result = {'status': 'running', 'url': 'http://127.0.0.1:8123/#fixture'}
        with tempfile.TemporaryFile() as log, patch('launch_codex.directory'), \
                patch('launch_codex.FileLock'), patch('launch_codex.checked', return_value=os.dup(log.fileno())), \
                patch('launch_codex.subprocess.Popen') as spawn, patch('launch_codex.time.sleep'), \
                patch('launch_codex.STARTUP_TIMEOUT', 60), \
                patch('launch_codex.time.monotonic', side_effect=[0, 0, 14]), \
                patch('launch_codex.status', side_effect=[{'status': 'not_running'}, {'status': 'not_running'}, result]):
            spawn.return_value.poll.return_value = None
            self.assertEqual(launch('/fixture', '/fixture/.git', True),
                             {**result, 'status': 'started', 'repo': '/fixture'})
            spawn.assert_called_once()

    def test_project_polls_join_launch_instead_of_spawning_again(self):
        from concurrent.futures import Future
        from launch_codex import ProjectLaunches, launch

        job = Future()
        target = ('/fixture', '/fixture/.git')
        with patch('launch_codex.ThreadPoolExecutor') as executor, patch('launch_codex.directory', return_value=False):
            executor.return_value.submit.return_value = job
            launches = ProjectLaunches()
            self.addCleanup(launches.close)
            self.assertEqual(launches.connect(*target, True), {'status': 'starting'})
            self.assertEqual(launches.connect(*target, False), {'status': 'starting'})
            self.assertEqual(launches.connect(*target, True), {'status': 'starting'})
            executor.return_value.submit.assert_called_once_with(launch, *target, True)
            result = {'status': 'started', 'url': 'http://127.0.0.1:8123/#fixture'}
            job.set_result(result)
            self.assertEqual(launches.connect(*target, False), result)
