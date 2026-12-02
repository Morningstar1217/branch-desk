"""Merge preparation uses disposable Git repositories and local bare origins only."""
import io
import json
import os
from types import SimpleNamespace
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch

from development import DevelopmentLauncher
from server import GIT, GuardError
import test_server


class MergePreparationChecks(unittest.TestCase):
    commit = test_server.MergeChecks.commit
    local_origin = test_server.MergeChecks.local_origin

    def cmd(self, *args):
        return subprocess.check_output(
            [GIT, '-C', str(self.path), *args], stderr=subprocess.STDOUT,
            env={**os.environ, 'GIT_TRACE2_EVENT': '0'},
        ).decode().strip()

    def setUp(self):
        test_server.MergeChecks.setUp(self)
        self.remote = self.local_origin()
        self.cmd('update-ref', 'refs/remotes/origin/target', self.base)
        self.cmd('update-ref', 'refs/remotes/origin/incoming', self.incoming)
        self.cmd('branch', '--set-upstream-to=origin/target', 'target')
        self.sources = ['refs/remotes/origin/incoming']
        self.targets = ['refs/heads/target']
        self.addCleanup(self.stop_batch)

    def remote_command(self, *args):
        return subprocess.check_output(
            [GIT, '--git-dir', str(self.remote), *args], stderr=subprocess.STDOUT,
            env={**os.environ, 'GIT_TRACE2_EVENT': '0'},
        ).decode().strip()

    def prepare(self, sources=None, targets=None):
        return self.repo.prepare_merges(
            self.sources if sources is None else sources,
            self.targets if targets is None else targets,
        )

    def stop_batch(self):
        self.repo.batch.close()
        if self.repo.batch.worker:
            self.repo.batch.worker.join(timeout=30)

    def batch_plan(self, sources=None, targets=None):
        sources = self.sources if sources is None else sources
        targets = self.targets if targets is None else targets
        prepared = self.prepare(sources, targets)
        self.assertEqual(prepared['status'], 'ready')
        return self.repo.batch.preview(dict(mode='all-in', sources=sources, targets=targets,
                                           preparation=prepared['preparation']))

    def finish_batch(self, plan):
        self.repo.batch.start(plan['plan'], True)
        self.repo.batch.worker.join(timeout=50)
        result = self.repo.batch.status()
        self.assertNotEqual(result['status'], 'running', result)
        return result

    def advance_source(self):
        self.cmd('checkout', 'incoming')
        (self.path / 'source-only.txt').write_text('latest source\n')
        self.commit('fix: source advanced')
        tip = self.cmd('rev-parse', 'HEAD')
        self.cmd('push', 'origin', 'incoming:refs/heads/incoming')
        self.cmd('checkout', 'target')
        return tip

    def test_preparation_updates_target_before_preview_and_refreshes_remote_source(self):
        self.remote_command('update-ref', 'refs/heads/target', self.incoming)
        self.cmd('checkout', 'incoming')
        (self.path / 'source-only.txt').write_text('latest source\n')
        self.commit('fix: source advanced')
        source_tip = self.cmd('rev-parse', 'HEAD')
        self.cmd('push', 'origin', 'incoming:refs/heads/incoming')
        self.cmd('checkout', 'target')
        self.cmd('update-ref', 'refs/remotes/origin/incoming', self.base)
        remote_before = self.remote_command('show-ref')

        prepared = self.prepare()

        self.assertEqual(prepared['status'], 'ready')
        self.assertEqual(self.cmd('rev-parse', 'HEAD'), self.incoming)
        self.assertEqual(self.cmd('rev-parse', self.sources[0]), source_tip)
        self.assertEqual(self.repo.snapshot(self.target)['operations'], [])
        self.assertEqual(self.repo.snapshot(self.target)['status'], '')
        self.assertFalse((self.path / 'source-only.txt').exists())
        self.assertEqual(self.remote_command('show-ref'), remote_before)
        plan = self.repo.preview(self.target, self.sources[0], preparation=prepared['preparation'])
        self.assertEqual(plan['state']['head'], self.incoming)
        self.assertEqual(plan['sourceSha'], source_tip)
        self.assertEqual(plan['count'], 1)

    def test_other_remote_source_is_refreshed_and_bound_to_its_own_remote(self):
        self.cmd('remote', 'add', 'source-remote', str(self.remote))
        self.cmd('update-ref', 'refs/remotes/source-remote/incoming', self.base)
        source = 'refs/remotes/source-remote/incoming'
        prepared = self.prepare(sources=[source])
        self.assertEqual(self.cmd('rev-parse', source), self.incoming)
        plan = self.repo.preview(self.target, source, preparation=prepared['preparation'])
        before = self.repo.snapshot(self.target)
        self.remote_command('update-ref', 'refs/heads/incoming', self.base)
        with self.assertRaisesRegex(GuardError, '远端.*变化'):
            self.repo.merge(plan['plan'])
        self.assertEqual(self.repo.snapshot(self.target), before)

    def test_source_deleted_on_remote_is_rejected_before_target_update(self):
        self.remote_command('update-ref', 'refs/heads/target', self.incoming)
        self.remote_command('update-ref', '-d', 'refs/heads/incoming')
        before = self.repo.snapshot(self.target)

        with self.assertRaises((GuardError, ValueError)):
            self.prepare()

        self.assertEqual(self.repo.snapshot(self.target), before)
        self.assertEqual(self.cmd('rev-parse', 'HEAD'), self.base)
        self.resolver_start.assert_not_called()

    def test_local_ahead_is_preserved_and_never_pushed(self):
        (self.path / 'local-only.txt').write_text('local commit\n')
        self.commit('fix: local change')
        head = self.cmd('rev-parse', 'HEAD')
        remote_before = self.remote_command('show-ref')

        prepared = self.prepare()

        self.assertEqual(prepared['status'], 'ready')
        self.assertEqual(self.cmd('rev-parse', 'HEAD'), head)
        self.assertEqual(prepared['updates'][0]['status'], 'ahead')
        self.assertEqual(prepared['updates'][0]['count'], 1)
        self.assertEqual(self.repo.snapshot(self.target)['status'], '')
        self.assertEqual(self.remote_command('show-ref'), remote_before)
        self.assertEqual((self.path / 'local-only.txt').read_text(), 'local commit\n')

    def test_new_local_target_without_same_name_remote_can_be_prepared(self):
        self.cmd('branch', '--unset-upstream', 'target')
        self.remote_command('update-ref', '-d', 'refs/heads/target')
        before = self.repo.snapshot(self.target)

        prepared = self.prepare()

        self.assertEqual(prepared['status'], 'ready')
        self.assertEqual(prepared['updates'][0]['status'], 'local')
        self.assertEqual(self.repo.snapshot(self.target), before)
        self.assertNotIn('refs/heads/target', self.remote_command('show-ref'))

    def test_invalid_inputs_and_dirty_target_are_rejected_before_fetch(self):
        invalid = (
            ([], self.targets),
            (self.sources * 2, self.targets),
            (self.sources, []),
            (self.sources, self.targets * 2),
            (self.targets, self.targets),
            (self.sources, ['refs/heads/missing']),
        )
        before = self.repo.snapshot(self.target)
        with patch.object(self.repo, 'fetch_remote', wraps=self.repo.fetch_remote) as fetch:
            for sources, targets in invalid:
                with self.subTest(sources=sources, targets=targets), self.assertRaises((GuardError, ValueError)):
                    self.prepare(sources, targets)
            fetch.assert_not_called()
        self.assertEqual(self.repo.snapshot(self.target), before)
        (self.path / 'user-work.txt').write_text('uncommitted work\n')
        with patch.object(self.repo, 'fetch_remote', wraps=self.repo.fetch_remote) as fetch, \
                self.assertRaises((GuardError, ValueError)):
            self.prepare()
        fetch.assert_not_called()
        self.assertEqual((self.path / 'user-work.txt').read_text(), 'uncommitted work\n')
        self.assertEqual(self.cmd('rev-parse', 'HEAD'), self.base)

    def test_all_existing_targets_are_checked_before_any_target_is_updated(self):
        self.remote_command('update-ref', 'refs/heads/target', self.incoming)
        self.cmd('branch', 'second', self.base)
        worktree = Path(self.temp.name) / 'second target'
        self.cmd('worktree', 'add', str(worktree), 'second')
        (worktree / 'user-work.txt').write_text('preserve this edit\n')
        with patch.object(self.repo, 'fetch_remote', wraps=self.repo.fetch_remote) as fetch, \
                self.assertRaises((GuardError, ValueError)):
            self.prepare(targets=[*self.targets, 'refs/heads/second'])
        fetch.assert_not_called()
        self.assertEqual(self.cmd('rev-parse', 'target'), self.base)
        self.assertEqual((worktree / 'user-work.txt').read_text(), 'preserve this edit\n')

    def test_divergence_pauses_before_source_merge_and_preserves_both_histories(self):
        self.remote_command('update-ref', 'refs/heads/target', self.incoming)
        self.cmd('checkout', 'incoming')
        (self.path / 'source-only.txt').write_text('must wait for source merge\n')
        self.commit('fix: source advanced')
        self.cmd('push', 'origin', 'incoming:refs/heads/incoming')
        self.cmd('checkout', 'target')
        (self.path / 'local-only.txt').write_text('local commit\n')
        self.commit('fix: local change')
        head = self.cmd('rev-parse', 'HEAD')
        remote_before = self.remote_command('show-ref')
        with patch('server.shutil.which', return_value='/fixture/codex'):
            prepared = self.prepare()

        self.assertEqual((prepared['status'], prepared['kind']), ('codex', 'pending'))
        self.assertEqual(prepared['state']['head'], head)
        self.assertEqual(prepared['state']['operations'], ['MERGE_HEAD'])
        self.assertEqual(self.cmd('rev-parse', 'HEAD'), head)
        self.assertEqual(self.cmd('rev-parse', 'MERGE_HEAD'), self.incoming)
        self.assertEqual((self.path / 'local-only.txt').read_text(), 'local commit\n')
        self.assertEqual((self.path / 'incoming.txt').read_text(), 'incoming\n')
        self.assertFalse((self.path / 'source-only.txt').exists())
        self.assertEqual(self.remote_command('show-ref'), remote_before)
        self.assertEqual(self.resolver_start.call_count, 1)
        self.assertEqual(self.resolver_start.call_args.kwargs['update'],
                         {'ref': 'refs/remotes/origin/target', 'sha': self.incoming})
        self.assertFalse(self.repo.plans)

    def test_target_without_worktree_is_not_created_or_moved_during_preparation(self):
        self.cmd('branch', 'parked', self.base)
        self.remote_command('update-ref', 'refs/heads/parked', self.incoming)
        worktrees = self.cmd('worktree', 'list', '--porcelain')
        with patch.object(self.repo, 'prepare_target', wraps=self.repo.prepare_target) as create:
            prepared = self.prepare(targets=['refs/heads/parked'])
        self.assertEqual(prepared['status'], 'ready')
        create.assert_not_called()
        self.assertEqual(self.cmd('worktree', 'list', '--porcelain'), worktrees)
        self.assertEqual(self.cmd('rev-parse', 'parked'), self.base)
        self.assertEqual(self.cmd('rev-parse', 'refs/remotes/origin/parked'), self.incoming)

    def test_remote_target_change_after_preparation_blocks_confirmed_merge(self):
        prepared = self.prepare()
        plan = self.repo.preview(self.target, self.sources[0], preparation=prepared['preparation'])
        before = self.repo.snapshot(self.target)
        self.remote_command('update-ref', 'refs/heads/target', self.incoming)

        with self.assertRaisesRegex((GuardError, ValueError), '远端|变化|重新'):
            self.repo.merge(plan['plan'])

        self.assertEqual(self.repo.snapshot(self.target), before)
        self.resolver_start.assert_not_called()


    def test_batch_creates_remote_only_target_and_merges_with_same_name_upstream(self):
        self.remote_command('update-ref', 'refs/heads/new-target', self.base)
        self.cmd('update-ref', 'refs/remotes/origin/new-target', self.base)
        remote_before = self.remote_command('show-ref')
        plan = self.batch_plan(targets=['refs/remotes/origin/new-target'])
        self.assertEqual(len(self.repo.worktrees()), 1)

        result = self.finish_batch(plan)

        self.assertEqual(result['status'], 'succeeded', result)
        row = result['rows'][0]
        self.assertEqual(row['status'], 'succeeded', row)
        self.assertEqual(self.cmd('-C', row['path'], 'branch', '--show-current'), 'new-target')
        self.assertEqual(self.cmd('-C', row['path'], 'rev-parse', '--symbolic-full-name', '@{upstream}'),
                         'refs/remotes/origin/new-target')
        parents = self.cmd('-C', row['path'], 'rev-list', '--parents', '-n', '1', 'HEAD').split()[1:]
        self.assertEqual(parents, [self.base, self.incoming])
        self.assertEqual(self.repo.snapshot(row['path'])['status'], '')
        self.assertEqual(self.remote_command('show-ref'), remote_before)
        self.assertEqual(self.cmd('rev-parse', 'target'), self.base)

    def test_batch_updates_uncreated_local_target_before_merging_source(self):
        source_tip = self.advance_source()
        self.cmd('branch', 'parked', self.base)
        self.remote_command('update-ref', 'refs/heads/parked', self.incoming)
        remote_before = self.remote_command('show-ref')
        plan = self.batch_plan(targets=['refs/heads/parked'])
        self.assertEqual(self.cmd('rev-parse', 'parked'), self.base)
        self.assertEqual(len(self.repo.worktrees()), 1)

        result = self.finish_batch(plan)

        self.assertEqual(result['status'], 'succeeded', result)
        row = result['rows'][0]
        parents = self.cmd('-C', row['path'], 'rev-list', '--parents', '-n', '1', 'HEAD').split()[1:]
        self.assertEqual(parents, [self.incoming, source_tip])
        self.assertEqual((Path(row['path']) / 'incoming.txt').read_text(), 'incoming\n')
        self.assertEqual((Path(row['path']) / 'source-only.txt').read_text(), 'latest source\n')
        self.assertEqual(self.repo.snapshot(row['path'])['status'], '')
        self.assertEqual(self.remote_command('show-ref'), remote_before)
        self.assertEqual(self.cmd('rev-parse', 'target'), self.base)

    def test_batch_pauses_uncreated_local_target_divergence_before_source_merge(self):
        self.advance_source()
        self.cmd('checkout', '-b', 'parked', self.base)
        (self.path / 'local-only.txt').write_text('local target history\n')
        self.commit('fix: local target change')
        local_head = self.cmd('rev-parse', 'HEAD')
        self.cmd('checkout', 'target')
        self.remote_command('update-ref', 'refs/heads/parked', self.incoming)
        remote_before = self.remote_command('show-ref')
        plan = self.batch_plan(targets=['refs/heads/parked'])
        with patch('server.shutil.which', return_value='/fixture/codex'):
            result = self.finish_batch(plan)

        self.assertEqual(result['status'], 'failed', result)
        row = result['rows'][0]
        self.assertEqual(row['status'], 'failed', row)
        self.assertIn('更新', result['summary'])
        self.assertEqual(self.cmd('-C', row['path'], 'rev-parse', 'HEAD'), local_head)
        self.assertEqual(self.cmd('-C', row['path'], 'rev-parse', 'MERGE_HEAD'), self.incoming)
        self.assertFalse(row['commit'])
        self.assertEqual((Path(row['path']) / 'local-only.txt').read_text(), 'local target history\n')
        self.assertEqual((Path(row['path']) / 'incoming.txt').read_text(), 'incoming\n')
        self.assertFalse((Path(row['path']) / 'source-only.txt').exists())
        self.assertEqual(self.remote_command('show-ref'), remote_before)
        self.assertEqual(self.resolver_start.call_args.kwargs['update'],
                         {'ref': 'refs/remotes/origin/parked', 'sha': self.incoming})

    def test_remote_change_before_batch_start_prevents_every_merge(self):
        plan = self.batch_plan()
        before = self.repo.snapshot(self.target)
        self.remote_command('update-ref', 'refs/heads/target', self.incoming)
        with patch.object(self.repo, 'prepare_target', wraps=self.repo.prepare_target) as create, \
                self.assertRaisesRegex((GuardError, ValueError), '远端|变化|重新'):
            self.repo.batch.start(plan['plan'], True)
        create.assert_not_called()
        self.assertIsNone(self.repo.batch.status())
        self.assertEqual(self.repo.snapshot(self.target), before)
        self.resolver_start.assert_not_called()

    def test_development_scope_uses_merge_targets_and_pins_review_refs_before_fetch(self):
        directory = Path(self.temp.name) / 'development worktree'
        branch = 'M-123-development'
        ref = 'refs/heads/' + branch
        origin_master = 'refs/remotes/origin/master'
        self.cmd('worktree', 'add', '-b', branch, '--', str(directory), self.base)
        self.cmd('update-ref', origin_master, self.base)
        self.remote_command('update-ref', 'refs/heads/master', self.incoming)
        self.remote_command('update-ref', 'refs/heads/target', self.incoming)
        self.repo.development = development = DevelopmentLauncher(self.repo, None)
        review = development.review_scope('123')
        development.jobs['123'] = dict(public={'status': 'running'}, review=review)

        with self.assertRaisesRegex(ValueError, '开发读取'):
            self.prepare(targets=[*self.targets, ref])
        self.assertEqual(self.cmd('rev-parse', origin_master), self.base)
        self.assertEqual(self.cmd('rev-parse', 'target'), self.base)

        prepared = self.prepare(sources=[ref])
        self.assertEqual(prepared['updates'][0]['status'], 'updated')
        self.assertEqual(self.cmd('rev-parse', origin_master), self.incoming)
        self.assertEqual(review['refs'][origin_master], self.base)
        self.assertEqual(self.cmd('rev-parse', ref), self.base)

        plan = self.repo.batch.preview(dict(mode='sync', sources=self.sources, targets=[*self.targets, ref]))
        with self.assertRaisesRegex(ValueError, '开发读取'):
            self.repo.batch.start(plan['plan'], True)
        self.assertIsNone(self.repo.batch.status())
        self.assertIn(plan['plan'], self.repo.batch.plans)

        source_tip = self.advance_source()
        plan = self.batch_plan()
        result = self.finish_batch(plan)
        self.assertEqual(result['status'], 'succeeded', result)
        self.cmd('merge-base', '--is-ancestor', source_tip, 'target')
        self.assertEqual(self.cmd('rev-parse', ref), self.base)


class MergePreparationRequestChecks(unittest.TestCase):
    def handler(self, route, data):
        handler = test_server.RequestChecks().handler({'Host': '127.0.0.1:8123',
            'X-Session-Token': 'test-token', 'Content-Type': 'application/json'})
        body = json.dumps(data).encode()
        handler.headers['Content-Length'] = str(len(body))
        handler.path = '/api/' + route
        handler.rfile = io.BytesIO(body)
        handler.reply = Mock()
        handler.server.repo = SimpleNamespace(batch=Mock(), prepare_merges=Mock(return_value={'status': 'ready'}), preview=Mock())
        handler.server.services = SimpleNamespace()
        return handler

    def test_prepare_route_is_authenticated(self):
        payload = {'sources': ['refs/heads/incoming'], 'targets': ['refs/heads/target']}
        handler = self.handler('merge/prepare', payload)
        handler.do_POST()
        handler.server.repo.prepare_merges.assert_called_once_with(payload['sources'], payload['targets'])
        handler.reply.assert_called_once_with(200, {'status': 'ready'})
        handler = self.handler('merge/prepare', payload)
        handler.headers['X-Session-Token'] = 'wrong'
        handler.do_POST()
        handler.server.repo.prepare_merges.assert_not_called()
        self.assertEqual(handler.reply.call_args.args[0], 400)

    def test_public_preview_routes_require_preparation_before_dispatch(self):
        for route in ('preview', 'batch/preview'):
            with self.subTest(route=route):
                handler = self.handler(route, {'path': '/fixture', 'ref': 'refs/heads/incoming'})
                handler.do_POST()
                self.assertEqual(handler.reply.call_args.args[0], 400)
                handler.server.repo.preview.assert_not_called()
                handler.server.repo.batch.preview.assert_not_called()


if __name__ == '__main__':
    unittest.main()
