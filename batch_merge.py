"""Local batch merges using the single-merge guards, resolver and hooks."""
from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
from pathlib import Path
import re
import secrets
import threading
import time


SYNC_WORKERS = 5
PUSH_WORKERS = 5


class SyncRefs:
    def __init__(self, resolver, path):
        self.resolver = resolver
        self.path = path
        self.lock = threading.RLock()
        self.expected = resolver.ref_tips(path)

    def check(self):
        with self.lock:
            if self.resolver.ref_tips(self.path) != self.expected:
                raise ValueError('批量同步期间 Git 引用发生意外变化，请重新预览。')

    def accept_commit(self, branch, sha):
        self.expected['refs/heads/' + branch] = sha
        self.check()


class BatchMerger:
    def __init__(self, repo):
        self.repo = repo
        self.lock = threading.RLock()
        self.plans = {}
        self.push_plans = {}
        self.job = None
        self.worker = None
        self.stop = threading.Event()
        self.recoveries = {}
        self.resume_plans = {}

    def status(self):
        with self.lock:
            for index, failure in self.recoveries.items():
                repair = self.repo.resolver.status(failure['path'])
                if repair and repair.get('kind') == 'repair':
                    self.job['rows'][index]['repair'] = repair
            return copy.deepcopy(self.job)

    def guard(self):
        with self.lock:
            if self.job and (self.job['status'] == 'running' or (self.job.get('push') or {}).get('status') == 'running'):
                raise ValueError('批量任务正在执行，请等待结束或停止后续任务。')
            for failure in self.recoveries.values():
                repair = self.repo.resolver.status(failure['path'])
                if repair and repair.get('kind') == 'repair' and repair['status'] == 'running':
                    raise ValueError('Codex 正在修复本次失败，请等待结束后检查。')

    def _targets(self, refs):
        branches = {b['ref']: b for b in self.repo.branches() if b['ref']}
        targets = []
        for ref in refs:
            item = branches.get(ref)
            if not item or not item['branch'] or item['missing']:
                raise ValueError('目标必须是当前仓库可用的已命名分支。')
            if any(t['branch'] == item['branch'] for t in targets):
                raise ValueError('同一目标分支只能选择一次。')
            state = self.repo.snapshot(item['path']) if item['path'] else None
            if state and (state['blocked'] or state['branch'] != item['branch']):
                raise ValueError(item['branch'] + '：' + (state['blocked'] or '工作区分支已变化'))
            targets.append(dict(ref=ref, branch=item['branch'], path=item['path'],
                                sha=self.repo.source(ref), state=state))
        return targets

    def preview(self, data):
        self.guard()
        self.repo.resolver.guard()
        mode, sources, targets = (data.get(k) for k in ('mode', 'sources', 'targets'))
        if (mode not in ('all-in', 'sync') or not all(isinstance(v, list) and v and
                len(v) <= 30 and all(isinstance(r, str) for r in v) and len(set(v)) == len(v)
                for v in (sources, targets)) or
                (mode == 'all-in' and len(targets) != 1) or (mode == 'sync' and len(sources) != 1)):
            raise ValueError('梭哈模式为多个来源 → 一个目标；同步模式为一个来源 → 多个目标，最多 30 项。')
        remote_context = self.repo.consume_merge_preparation(data['preparation'], sources, targets) if data.get('preparation') else None
        targets = self._targets(targets)
        tips = {ref: self.repo.source(ref) for ref in sources}
        rows = []
        for target in targets:
            for ref in sources:
                if ref in (target['ref'], 'refs/heads/' + target['branch']):
                    raise ValueError('来源和目标不能是同一分支。')
                sha = tips[ref]
                code, base = self.repo_git('merge-base', target['sha'], sha, allowed=(0, 1))
                if code:
                    raise ValueError('来源与 ' + target['branch'] + ' 没有共同祖先。')
                rows.append(dict(source=ref, source_sha=sha, target=target['branch'], target_ref=target['ref'],
                    path=target['path'], count=int(self.repo_git('rev-list', '--count', target['sha'] + '..' + sha)[1]),
                    stat=self.repo_git('diff', '--no-ext-diff', '--no-textconv', '--stat', base.strip(), sha, '--', display=True)[1],
                    status='pending', summary='等待执行', commit='', resolution=None))
        identifier = secrets.token_urlsafe(24)
        self.plans = {k: v for k, v in self.plans.items() if time.monotonic() - v['time'] < 600}
        if len(self.plans) >= 10:
            self.plans.clear()
        self.plans[identifier] = dict(mode=mode, sources=tips, targets=targets, rows=rows, remote_context=remote_context, time=time.monotonic())
        return dict(plan=identifier, mode=mode, rows=copy.deepcopy(rows))

    def repo_git(self, *args, **kwargs):
        return self.repo.resolver.git(self.repo.root, *args, **kwargs)

    def start(self, identifier, auto_commit):
        with self.lock:
            self.guard()
            self.repo.resolver.guard()
            if auto_commit is not True:
                raise ValueError('请确认允许创建本地合并提交；不会自动推送。')
            plan = self.plans.get(identifier) if isinstance(identifier, str) else None
            if not plan or time.monotonic() - plan['time'] >= 600:
                raise ValueError('批量预览已失效，请重新预览。')
            for target in plan['targets']:
                self.repo.guard_development(target['path'], 'refs/heads/' + target['branch'])
            self.plans.pop(identifier)
            if self._targets([t['ref'] for t in plan['targets']]) != plan['targets'] or any(
                    self.repo.source(ref) != sha for ref, sha in plan['sources'].items()):
                raise ValueError('预览后分支或工作区已变化，请重新预览。')
            self.repo.check_merge_remote(plan.get('remote_context'))
            self.stop.clear()
            self.recoveries.clear()
            self.resume_plans.clear()
            self.job = dict(id=secrets.token_urlsafe(24), mode=plan['mode'], status='running',
                            summary='正在准备批量合并…', rows=copy.deepcopy(plan['rows']))
            run = self._run_sync if plan['mode'] == 'sync' else self._run
            self.worker = threading.Thread(target=run, args=(plan,), daemon=True)
            try:
                self.worker.start()
            except RuntimeError:
                self.job.update(status='failed', summary='无法启动批量队列，未执行合并；请重新预览。')
                raise ValueError(self.job['summary']) from None
            return self.status()

    def cancel(self, identifier):
        with self.lock:
            if not self.job or self.job['id'] != identifier:
                raise ValueError('批量任务已变化，请刷新状态。')
            active = self.job.get('push') if (self.job.get('push') or {}).get('status') == 'running' else self.job
            if active['status'] == 'running':
                self.stop.set()
                active['summary'] = '正在停止后续任务；已完成的提交、推送及当前命令现场会保留。'
            return self.status()

    def close(self):
        self.stop.set()

    def _check_stop(self):
        if self.stop.is_set():
            raise ValueError('已停止后续任务，已完成的提交、推送及当前现场均已保留。')

    def _update(self, row=None, **values):
        with self.lock:
            (row if row is not None else self.job).update(values)

    def _check_sources(self, plan):
        if any(self.repo.source(ref) != sha for ref, sha in plan['sources'].items()):
            raise ValueError('执行期间来源引用已变化，请重新预览。')

    def _prepare_row(self, plan, row, expected, resumed=None):
        self._check_stop()
        self._check_sources(plan)
        target = next(item for item in plan['targets'] if item['ref'] == row['target_ref'])
        if resumed:
            if self.repo.commit_context(row['path']) != resumed:
                raise ValueError('确认后待提交合并已变化，未继续提交，请重新检查修复。')
            state = self.repo.snapshot(row['path'])
        elif target['ref'] in expected:
            state = self.repo.snapshot(row['path'] or target['path'])
            if state != expected[target['ref']]:
                raise ValueError('上一轮完成后目标工作区已变化，请重新预览。')
        else:
            if self._targets([target['ref']]) != [target]:
                raise ValueError('目标分支或工作区已变化，请重新预览。')
            state = self.repo.prepare_target(target['ref'])
            if state['head'] != target['sha'] or state['branch'] != target['branch']:
                raise ValueError('准备工作区期间目标分支已变化，未执行合并。')
            if plan.get('remote_context') and not target['state']:
                updated = self.repo.update_branch(state['path'], state['branch'], state['head'], True,
                                                  fetch=False, allow_missing=True, batch_running=True)
                state = updated['state']
                if updated['status'] == 'codex':
                    self._update(row, update=True, path=state['path'], resolution=state.get('resolution'))
                    raise ValueError('目标分支更新已进入合并审查，请先完成更新提交，再重新预览同步。')
        if state['blocked'] and not resumed:
            raise ValueError(state['blocked'])
        target['path'] = state['path']
        self._update(row, path=state['path'])
        return state

    def _merge_row(self, plan, row, state, *, sync_refs=None):
        preview = self.repo.preview(row['path'], row['source'])
        if preview['sourceSha'] != row['source_sha'] or preview['state'] != state:
            raise ValueError('执行前来源或目标状态已变化，已停止。')
        self._check_stop()
        self.repo.plans[preview['plan']].update(remote_context=plan.get('remote_context'),
            parallel=sync_refs is not None, check_refs=sync_refs.check if sync_refs else None,
            batch_scope=lambda conflicts: self._scope(row, conflicts, parallel=sync_refs is not None))
        return self.repo.merge(preview['plan'])

    def _scope(self, row, conflicts=(), *, parallel=False):
        path = row['path']
        files = set(self.repo.resolver.git(path, 'diff', '--cached', '--name-only', '-z', 'HEAD', '--')[1].split('\0')) - {''}
        files.update(conflicts)
        # Sync checks shared refs separately from the per-worktree fingerprint.
        protect = self.repo.resolver.protected
        return dict(files=sorted(files), protected=protect(path, files, include_refs=not parallel),
                    protected_index=protect(path, files, include_refs=not parallel, include_worktree=False))

    def _wait_resolution(self, row, *, drain=False):
        while True:
            if not drain:
                self._check_stop()
            resolution = self.repo.resolver.status(row['path'])
            self._update(row, resolution=resolution)
            if not resolution or resolution['status'] != 'running':
                return resolution
            if drain:
                time.sleep(.25)
            else:
                self.stop.wait(.25)

    def _ready_to_commit(self, row, result, *, parallel=False):
        if result['kind'] == 'conflicts':
            self._update(row, summary='Codex 正在解决冲突…')
            resolution = self._wait_resolution(row, drain=parallel)
            if not resolution or resolution['status'] != 'succeeded':
                raise ValueError((resolution or {}).get('summary') or '冲突处理未完成，现场已保留。')
        elif result['kind'] not in ('pending', 'unchanged'):
            raise ValueError(result['output'] or '合并失败，现场已保留。')
        self._update(row, summary='等待核对并创建本地合并提交…')

    def _commit_row(self, row, state, result, *, sync_refs=None):
        self._check_stop()
        path = row['path']
        if result['kind'] == 'unchanged':
            after = self.repo.snapshot(path)
            if any(after[key] != state[key] for key in state if key != 'resolution'):
                raise ValueError('合并后工作区状态意外变化，请人工检查。')
            self._update(row, status='skipped', summary='来源已包含，无需合并', head=after['head'])
            return after
        commit = self.repo.preview_commit(path, parallel=True) if sync_refs else self.repo.preview_commit(path)
        context = self.repo.commit_plans[commit['plan']]['context']
        if (result['kind'] == 'pending' and context['state'] != result['state'] or
                'context' in result and context != result['context']):
            raise ValueError('合并后工作区状态已变化，未自动提交；请检查新增改动。')
        if (commit['head'] != state['head'] or commit['branch'] != row['target'] or
                context['parents'] != [row['source_sha']]):
            raise ValueError('待提交合并的分支、HEAD 或来源不符，未自动提交。')
        self._check_stop()
        committed = self.repo.commit_merge(commit['plan'])
        after = committed['state']
        self._update(row, commit=committed['sha'])
        if sync_refs:
            sync_refs.accept_commit(row['target'], committed['sha'])
        if after['blocked']:
            raise ValueError('提交后工作区仍有改动，请检查当前分支。')
        self._update(row, status='succeeded', summary='已合并并提交到本地', head=after['head'], recoverable=False)
        return after

    def _fail_row(self, plan, expected, index, state, stage, error, scope):
        row = self.job['rows'][index]
        self._update(row, status='stopped' if self.stop.is_set() else 'failed', summary=str(error), recoverable=False)
        if stage in ('commit', 'resolve'):
            self._remember_failure(plan, expected, index, state, stage, str(error), scope)

    def _run(self, plan, start=0, expected=None, resumed=None):
        expected = {} if expected is None else expected
        for index in range(start, len(self.job['rows'])):
            row = self.job['rows'][index]
            resume = resumed if index == start else None
            state = resume['state'] if resume else None
            stage, scope = ('commit' if resume else ''), None
            try:
                state = self._prepare_row(plan, row, expected, resume)
                self._update(row, status='running', summary='正在合并…')
                self._update(summary=row['source'].removeprefix('refs/heads/').removeprefix('refs/remotes/') + ' → ' + row['target'])
                result = dict(kind='pending', state=state) if resume else self._merge_row(plan, row, state)
                if result['kind'] in ('conflicts', 'pending'):
                    stage = 'resolve' if result['kind'] == 'conflicts' else 'commit'
                    scope = result.get('batch_scope') or self._scope(row, result['state']['conflicts'])
                self._ready_to_commit(row, result)
                stage = 'commit'
                if scope and self.repo.resolver.protected(row['path'], scope['files']) != scope['protected']:
                    raise ValueError('原合并范围外有改动，请检查修复后继续。')
                expected[row['target_ref']] = self._commit_row(row, state, result)
                with self.lock:
                    self.recoveries.pop(index, None)
            except Exception as error:
                self._fail_row(plan, expected, index, state, stage, error, scope)
                self._update(status='stopped' if self.stop.is_set() else 'failed', summary=str(error))
                return
        self._update(status='succeeded', summary='全部批量合并已完成，本地提交已保留，未推送。')

    def _sync_target(self, plan, index, state, sync_refs):
        row = self.job['rows'][index]
        with self.lock:
            if self.stop.is_set():
                return
            self._update(row, status='running', summary='正在合并…')
        stage, scope = '', None
        try:
            result = self._merge_row(plan, row, state, sync_refs=sync_refs)
            if result['kind'] in ('pending', 'conflicts'):
                stage = 'resolve' if result['kind'] == 'conflicts' else 'commit'
                scope = result['batch_scope']
            self._ready_to_commit(row, result, parallel=True)
            if result['kind'] != 'unchanged':
                # Bind the result to the exact index used for the commit phase.
                context = self.repo.commit_context(row['path'], parallel=True)
                if result['kind'] == 'pending' and context['state'] != result['state']:
                    raise ValueError('合并后工作区状态已变化，未自动提交；请检查新增改动。')
                result = dict(kind='pending', state=context['state'], context=context)
            self._sync_commit(plan, index, state, result, scope, sync_refs)
        except Exception as error:
            if stage == 'resolve':
                self._wait_resolution(row, drain=True)
            self._fail_row(plan, {}, index, state, stage, error, scope)

    def _sync_commit(self, plan, index, state, result, scope, sync_refs):
        row = self.job['rows'][index]
        try:
            # Only the verified local ref update is accepted while other worktrees are resolving.
            with sync_refs.lock:
                self._check_stop()
                sync_refs.check()
                self._check_sources(plan)
                if scope and self.repo.resolver.protected(row['path'], scope['files'], include_refs=False) != scope['protected']:
                    raise ValueError('检测到合并范围外的改动，现场待检查。')
                self._commit_row(row, state, result, sync_refs=sync_refs)
            with self.lock:
                self.recoveries.pop(index, None)
        except Exception as error:
            self._fail_row(plan, {}, index, state, 'commit', error, scope)

    def _run_sync(self, plan, resume_index=None, resumed=None):
        self._update(summary='正在并发同步各目标分支…')
        try:
            if resumed:
                row = self.job['rows'][resume_index]
                try:
                    state = self._prepare_row(plan, row, {}, resumed)
                    self._update(row, status='running', summary='正在核对修复并创建本地合并提交…')
                    result = dict(kind='pending', state=state, context=resumed)
                    sync_refs = SyncRefs(self.repo.resolver, self.repo.root)
                    self._sync_commit(plan, resume_index, state, result, self._scope(row, parallel=True), sync_refs)
                except Exception as error:
                    self._fail_row(plan, {}, resume_index, resumed['state'], 'commit', error, None)
            prepared = {}
            expected = plan.setdefault('sync_prepared', {})
            # Create worktrees and prepare shared Git configuration before starting merge workers.
            for index, row in enumerate(self.job['rows']):
                if self.stop.is_set():
                    break
                if row['status'] != 'pending':
                    continue
                try:
                    state = self._prepare_row(plan, row, expected)
                    prepared[index] = expected[row['target_ref']] = state
                    self._update(row, status='pending', summary='等待并发合并…')
                except Exception as error:
                    self._fail_row(plan, {}, index, None, '', error, None)
                    if row.get('update'):
                        self._wait_resolution(row, drain=True)
            if prepared and not self.stop.is_set():
                sync_refs = SyncRefs(self.repo.resolver, self.repo.root)
                with ThreadPoolExecutor(max_workers=SYNC_WORKERS) as workers:
                    # A worker takes the next queued target as soon as its current target ends.
                    tasks = [workers.submit(self._sync_target, plan, index, state, sync_refs)
                             for index, state in prepared.items()]
                    for task in tasks:
                        task.result()
            self._repair_sync_hooks()
            self._finish_sync()
        except Exception as error:
            self._update(status='stopped' if self.stop.is_set() else 'failed', summary=str(error))

    def _finish_sync(self):
        rows = self.job['rows']
        completed = sum(row['status'] in ('succeeded', 'skipped') for row in rows)
        if completed == len(rows):
            self._update(status='succeeded', summary='全部目标已同步，可统一检查并预览批量推送。')
        elif self.stop.is_set():
            self._update(status='stopped', summary=f'已停止后续同步，{completed}/{len(rows)} 项完成，当前现场已保留。')
        else:
            self._update(status='failed', summary=f'{completed}/{len(rows)} 项同步完成，请检查失败项后再批量推送。')

    def _repair_sync_hooks(self):
        for index, failure in self.recoveries.items():
            if self.stop.is_set():
                break
            row = self.job['rows'][index]
            if (not row['recoverable'] or row.get('repair') or failure['stage'] != 'commit' or
                    not failure['error'].startswith('提交未完成，暂存内容已保留，请检查 hooks 输出')):
                continue
            try:
                self._verify_failure(failure)
                repair = self._start_repair(failure, open_on_finish=False)
                self._update(row, repair=repair)
                # The normal repair flow keeps the changes for review before staging or retrying hooks.
                while repair['status'] == 'running':
                    time.sleep(.25)
                    repair = self.repo.resolver.status(failure['path'])
                    self._update(row, repair=repair)
            except Exception as error:
                self._update(row, repair=dict(status='failed', summary=str(error)))

    def _remember_failure(self, plan, expected, index, before, stage, error, scope):
        row = self.job['rows'][index]
        path = row['path']
        try:
            state = self.repo.snapshot(path)
            identity = self.repo.resolver.identity(path)
            if (state['branch'] != row['target'] or state['head'] != before['head'] or
                    not state['branch'] or not state['upstream_ok'] or
                    state['operations'] != ['MERGE_HEAD'] or identity[3].split() != [row['source_sha']]):
                return
            if scope is None:
                with self.lock:
                    scope = self.recoveries.get(index)
            include_refs = plan['mode'] != 'sync'
            if not scope or (self.repo.resolver.protected(path, scope['files'], include_refs=include_refs) != scope['protected']
                             and not self._additional_files(path, scope, include_refs=include_refs)):
                return
            with self.lock:
                self.recoveries[index] = dict(scope, plan=plan, expected=copy.deepcopy(expected), index=index,
                    path=path, identity=identity, stage=stage, error=error)
                row['recoverable'] = True
        except Exception:
            # An uncertain Git result must never become an automatic retry.
            with self.lock:
                self.recoveries.pop(index, None)

    def _recoverable(self, identifier, index=None, *, review_additional=False):
        self.guard()
        self.repo.resolver.guard()
        if index is None and len(self.recoveries) == 1:
            index = next(iter(self.recoveries))
        failure = self.recoveries.get(index) if type(index) is int else None
        if not failure or not self.job or self.job['id'] != identifier or self.job['status'] not in ('failed', 'stopped'):
            raise ValueError('此失败没有可安全续跑的现场，请重新读取当前工作区。')
        return self._verify_failure(failure, review_additional=review_additional)

    def _verify_failure(self, failure, *, review_additional=False):
        path = failure['path']
        row = self.job['rows'][failure['index']]
        sync = failure['plan']['mode'] == 'sync'
        state = self.repo.snapshot(path)
        if state['operations'] != ['MERGE_HEAD']:
            raise ValueError('原待提交合并现场已结束或改变（可能已提交或中止），不能继续旧批次；'
                             '请刷新进度，重新选择尚未完成的分支并预览。')
        if (state['branch'] != row['target'] or state['head'] != failure['identity'][2].strip() or
                not state['upstream_ok'] or self.repo.resolver.identity(path) != failure['identity']):
            raise ValueError('目标分支、HEAD 或待合并提交已变化，不能继续旧批次。')
        if any(self.repo.source(ref) != sha for ref, sha in failure['plan']['sources'].items()):
            raise ValueError('来源引用已变化，不能继续旧批次，请重新预览。')
        if not sync:
            for target in failure['plan']['targets']:
                if target['ref'] == row['target_ref']:
                    continue
                expected = failure['expected'].get(target['ref'])
                if (self.repo.snapshot(target['path']) != expected if expected else self._targets([target['ref']]) != [target]):
                    raise ValueError('其他目标分支或工作区已变化，不能继续旧批次，请重新预览。')
        additional = []
        if self.repo.resolver.protected(path, failure['files'], include_refs=not sync) != failure['protected']:
            additional = self._additional_files(path, failure, include_refs=not sync)
            if not additional:
                raise ValueError('Git 配置、引用、修复范围外的索引或未跟踪文件已变化，不能继续旧批次。')
            if not review_additional:
                raise ValueError('有清单外的文件修复，请先使用“检查修复并继续”审查其差异。')
        return failure, additional

    def _additional_files(self, path, scope, *, include_refs):
        # Only worktree edits can extend the review. Keep the original index and metadata binding.
        resolver = self.repo.resolver
        if resolver.protected(path, scope['files'], include_refs=include_refs,
                              include_worktree=False) != scope.get('protected_index'):
            return []
        git = resolver.git
        if (git(path, 'ls-files', '--others', '--exclude-standard', '-z')[1] or
                any(entry and (entry[0].islower() or entry[0] == 'S')
                    for entry in git(path, 'ls-files', '-v', '-z')[1].split('\0'))):
            return []
        changed = git(path, 'diff', '--no-ext-diff', '--no-textconv', '--name-only',
                      '--no-renames', '--ignore-submodules=none', '-z', '--', literal=True)[1].split('\0')
        extra = sorted(set(changed) - set(scope['files']) - {''})
        if not extra:
            return []
        paths = [':(top,literal)' + name for name in extra]
        entries = git(path, 'ls-files', '--stage', '-z', '--', *paths)[1].split('\0')
        if len(entries) != len(extra) + 1 or any(
                entry.split()[0] not in ('100644', '100755') for entry in entries if entry):
            return []
        hooks = Path(git(path, 'rev-parse', '--path-format=absolute', '--git-path', 'hooks')[1].strip()).resolve()
        for name in extra:
            file = Path(path) / name
            if (name == '.husky' or name.startswith('.husky/') or file.resolve().is_relative_to(hooks) or
                    not file.is_file() or any(part.is_symlink() for part in (file, *file.parents) if part != Path(path)
                                              and Path(path) in part.parents)):
                return []
        return extra

    def repair(self, identifier, index):
        with self.lock:
            if type(index) is not int:
                raise ValueError('失败项已变化，请刷新批量结果。')
            failure, _ = self._recoverable(identifier, index)
            row = self.job['rows'][index]
            repair = self._start_repair(failure)
            self.resume_plans.clear()
            self._update(row, repair=repair)
            return self.status()

    def _start_repair(self, failure, *, open_on_finish=True):
        row = self.job['rows'][failure['index']]
        path = failure['path']
        self.repo.guard_development(path)
        state = self.repo.snapshot(path)
        return self.repo.resolver.start_repair(path, state,
            dict(stage=failure['stage'], error=failure['error'], source=row['source'], source_sha=row['source_sha']),
            open_on_finish=open_on_finish)

    def preview_resume(self, identifier, index=None):
        with self.lock:
            failure, additional = self._recoverable(identifier, index, review_additional=True)
            path = failure['path']
            protect = self.repo.resolver.protected
            fingerprint = protect(path, ())
            files = sorted(set(failure['files']) | set(additional))
            for name in failure['files']:
                file = Path(path) / name
                if file.is_file() and not file.is_symlink() and re.search(
                        rb'^(?:<{7,} |\|{7,} |={7,}\r?$|>{7,} )', file.read_bytes(), re.MULTILINE):
                    raise ValueError('仍有冲突标记，请先修复：' + name)
            additional_content = self.repo.resolution_content(path, additional)
            command = self.repo.resolver.git
            command(path, 'diff', '--check', 'HEAD', '--')
            branch = self.job['rows'][failure['index']]['target']
            message = self.repo.merge_message(branch, path, failure['identity'][2].strip(),
                                              [self.job['rows'][failure['index']]['source_sha']])
            diff = ('diff', '--no-ext-diff', '--no-textconv', '--no-renames')
            listing = command(path, *diff, '--name-status', 'HEAD', '--', display=True)[1]
            stat = command(path, *diff, '--stat', 'HEAD', '--', display=True)[1]
            patch = command(path, *diff, 'HEAD', '--', display=True)[1]
            additional_patch = command(path, *diff, '--binary', 'HEAD', '--',
                                       *[':(top,literal)' + name for name in additional], literal=True)[1] if additional else ''
            content = self._resume_content(path)
            sync = failure['plan']['mode'] == 'sync'
            outside = protect(path, files, include_refs=not sync)
            outside_index = protect(path, files, include_refs=not sync, include_worktree=False)
            if (self._verify_failure(failure, review_additional=True)[1] != additional or
                    protect(path, ()) != fingerprint):
                raise ValueError('生成预览期间内容已变化，请重新检查修复。')
            token = secrets.token_urlsafe(24)
            self.resume_plans = {token: dict(batch=identifier, index=failure['index'], time=time.monotonic(),
                fingerprint=fingerprint, message=message, content=content, additional=additional,
                additional_content=additional_content, files=files, outside=outside, outside_index=outside_index)}
            remaining = (1 + sum(row['status'] == 'pending' for row in self.job['rows']) if sync
                         else len(self.job['rows']) - failure['index'])
            return dict(plan=token, path=path, branch=branch, head=failure['identity'][2].strip(), message=message,
                files=listing, stat=stat, patch=patch, additional=additional, additional_patch=additional_patch,
                remaining=remaining)

    def _resume_content(self, path):
        patch = self.repo.resolver.git(path, 'diff', '--no-ext-diff', '--no-textconv', '--binary',
                                      'HEAD', '--', literal=True)[1]
        return hashlib.sha256(patch.encode(errors='surrogateescape')).hexdigest()

    def resume(self, identifier, confirm_additional=False):
        with self.lock:
            reviewed = self.resume_plans.get(identifier) if isinstance(identifier, str) else None
            if not reviewed or time.monotonic() - reviewed['time'] >= 600:
                raise ValueError('继续预览已失效，请重新检查修复。')
            failure, additional = self._recoverable(reviewed['batch'], reviewed['index'], review_additional=True)
            if additional != reviewed['additional']:
                raise ValueError('补充文件清单已变化，请重新检查修复。')
            if additional and confirm_additional is not True:
                raise ValueError('请确认将预览中的补充文件纳入本次合并。')
            path = failure['path']
            sync = failure['plan']['mode'] == 'sync'
            self.repo.guard_development(path)
            rows = self.job['rows']
            pending = [row for row in rows if row['status'] == 'pending'] if sync else rows[failure['index'] + 1:]
            for row in pending:
                self.repo.guard_development(row['path'], 'refs/heads/' + row['target'])
            self.resume_plans.pop(identifier)
            if self.repo.resolver.protected(path, ()) != reviewed['fingerprint']:
                raise ValueError('预览后内容已变化，请重新检查修复；未暂存或提交。')
            if self.repo.resolution_content(path, additional) != reviewed['additional_content']:
                raise ValueError('补充文件内容已变化，请重新检查修复；未暂存或提交。')
            paths = [':(top,literal)' + name for name in reviewed['files']]
            if paths:
                self.repo.resolver.git(path, 'add', '-A', '--', *paths)
            if (self.repo.resolver.protected(path, reviewed['files'], include_refs=not sync) != reviewed['outside'] or
                    self._resume_content(path) != reviewed['content']):
                raise ValueError('确认暂存期间内容或范围外现场已变化，未提交，请检查后重新预览。')
            preview = self.repo.preview_commit(path, reviewed['message'])
            context = self.repo.commit_plans.pop(preview['plan'])['context']
            if (context['state']['head'] != failure['identity'][2].strip() or context['parents'] != [
                    self.job['rows'][failure['index']]['source_sha']] or
                    self.repo.resolver.protected(path, reviewed['files'], include_refs=not sync) != reviewed['outside'] or
                    self.repo.resolution_content(path, additional) != reviewed['additional_content'] or
                    self._resume_content(path) != reviewed['content']):
                raise ValueError('待提交合并已变化，未继续；确认暂存的修复已保留。')
            failure.update(files=reviewed['files'], protected=reviewed['outside'], protected_index=reviewed['outside_index'])
            self.stop.clear()
            self.job.update(status='running', summary='已确认修复，正在继续失败项及后续任务…')
            self._update(self.job['rows'][failure['index']], recoverable=False)
            if sync:
                run, args = self._run_sync, (failure['plan'], failure['index'], context)
            else:
                run, args = self._run, (failure['plan'], failure['index'], failure['expected'], context)
            self.worker = threading.Thread(target=run, args=args, daemon=True)
            try:
                self.worker.start()
            except RuntimeError:
                self.job.update(status='failed', summary='无法启动继续任务，已确认的暂存内容保留，请重试检查。')
                self._update(self.job['rows'][failure['index']], recoverable=True)
                raise ValueError(self.job['summary']) from None
            return self.status()

    def _completed(self, identifier):
        self.guard()
        self.repo.resolver.guard()
        if not self.job or self.job['id'] != identifier or self.job['status'] != 'succeeded':
            raise ValueError('只有当前已全部完成的批量合并可以批量推送。')

    def _push_context(self, item, completed=None):
        context = self.repo.push_context(item['context']['state']['path'])
        config = self.repo.resolver.git(context['state']['path'], 'config', '--null', '--list')[1]
        completed = completed or {}
        entries = [entry.partition('\n')[::2] for entry in config.split('\0') if entry]
        def filtered(raw):
            return [entry for entry in raw.split('\0') if entry.partition('\n')[0] not in completed]
        expected = dict(item['context'], config=context['config'])
        if (context != expected or hashlib.sha256(config.encode()).hexdigest() != context['config'] or
                filtered(config) != filtered(item['config']) or
                any([value for name, value in entries if name == key] != [expected_value]
                    for key, expected_value in completed.items())):
            raise ValueError('批量预览后分支、工作区或配置已变化，请重新预览；未推送该项。')
        return context

    def preview_push(self, identifier):
        self._completed(identifier)
        targets = {row['target']: row for row in self.job['rows']}
        items, rows = [], []
        for branch, row in targets.items():
            preview = self.repo.preview_push(row['path'], allow_unchanged=True)
            if preview['branch'] != branch or preview['head'] != row['head']:
                raise ValueError(branch + '：合并完成后 HEAD 或分支已变化，请检查后单独预览推送。')
            context = self.repo.push_plans[preview['plan']]['context']
            config = self.repo.resolver.git(row['path'], 'config', '--null', '--list')[1]
            if hashlib.sha256(config.encode()).hexdigest() != context['config']:
                raise ValueError('读取推送预览时配置已变化，请重试预览。')
            items.append(dict(plan=preview['plan'], context=copy.deepcopy(context), config=config))
            rows.append(dict(preview, status='pending', summary='远端已一致，将跳过' if preview['unchanged'] else '等待确认推送'))
        plan_id = secrets.token_urlsafe(24)
        self.push_plans = {k: v for k, v in self.push_plans.items() if time.monotonic() - v['time'] < 600}
        if len(self.push_plans) >= 10:
            self.push_plans.clear()
        self.push_plans[plan_id] = dict(batch=identifier, items=items, rows=rows, time=time.monotonic())
        return dict(plan=plan_id, rows=copy.deepcopy(rows), parallelism=PUSH_WORKERS)

    def push(self, identifier):
        with self.lock:
            self.guard()
            plan = self.push_plans.pop(identifier, None) if isinstance(identifier, str) else None
            if not plan or time.monotonic() - plan['time'] >= 600:
                raise ValueError('批量推送预览已失效，请重新预览。')
            self._completed(plan['batch'])
            for item in plan['items']:
                context = self._push_context(item)
                reviewed = self.repo.push_plans.get(item['plan'])
                if (not reviewed or time.monotonic() - reviewed['time'] >= 600 or
                        self.repo.remote_tip(context) != reviewed['tip']):
                    raise ValueError('推送预览或远端已变化，请重新预览；尚未执行批量推送。')
            self.stop.clear()
            rows = [dict(row, summary='等待核对远端' if row['unchanged'] else '排队等待推送') for row in plan['rows']]
            self.job['push'] = dict(status='running', summary='正在并发推送到同名远端分支…', rows=rows)
            self.worker = threading.Thread(target=self._run_push, args=(plan,), daemon=True)
            try:
                self.worker.start()
            except RuntimeError:
                self.job['push'].update(status='failed', summary='无法启动批量推送，请重新预览。')
                raise ValueError(self.job['push']['summary']) from None
            return self.status()

    def _run_push(self, plan):
        push = self.job['push']
        config_lock = threading.Lock()
        completed = {}
        errors = []

        def push_target(item, row):
            with self.lock:
                if self.stop.is_set() or errors:
                    return
                self._update(row, status='running', summary='正在核对远端并推送…')

            def check_context():
                with config_lock:
                    self._check_stop()
                    return self._push_context(item, completed)

            def set_upstream(context):
                with config_lock:
                    self._push_context(item, completed)
                    completed.update(self.repo.set_push_upstream(context))

            try:
                reviewed = self.repo.push_plans.get(item['plan'])
                if not reviewed:
                    raise ValueError('单项推送预览已失效，请重新预览。')
                reviewed.update(check_context=check_context, set_upstream=set_upstream, check_stop=self._check_stop)
                value = self.repo.push(item['plan'])
                self._update(row, status='skipped' if value.get('unchanged') else 'succeeded',
                             summary='远端已一致，已跳过' if value.get('unchanged') else '已推送并回读确认')
            except Exception as error:
                with self.lock:
                    errors.append(str(error))
                    self._update(row, status='stopped' if self.stop.is_set() else 'failed', summary=str(error))

        try:
            with ThreadPoolExecutor(max_workers=PUSH_WORKERS) as workers:
                futures = [workers.submit(push_target, item, row) for item, row in zip(plan['items'], push['rows'])]
                for future in futures:
                    future.result()
            if all(row['status'] in ('succeeded', 'skipped') for row in push['rows']):
                self._update(push, status='succeeded', summary='批量推送已完成，所有同名远端分支均已核对。')
            elif self.stop.is_set():
                self._update(push, status='stopped', summary='已停止后续推送，已发起项的实际结果见下方。')
            else:
                self._update(push, status='failed', summary=errors[0])
        except Exception as error:
            self._update(push, status='failed', summary=str(error))
