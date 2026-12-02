// Pure-memory batch checks; no browser, service, Codex task or Git operation.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const read = name => fs.readFileSync(path.join(__dirname, 'web', name), 'utf8');
const clone = value => JSON.parse(JSON.stringify(value));
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};
const text = node => typeof node === 'string' ? node : Array.isArray(node)
  ? node.map(text).join('') : node && typeof node === 'object' ? text(node.children) : '';
function walk(node, parents = [], result = []) {
  if (Array.isArray(node)) node.forEach(child => walk(child, parents, result));
  else if (node && typeof node === 'object') {
    result.push({ node, parents });
    walk(node.children, [...parents, node], result);
  }
  return result;
}

async function fixture() {
  const f = { calls: [], confirmations: [], handlers: {}, focused: 0, confirm: true, events: [], messages: [] };
  f.serverJob = { id: 'batch-one', mode: 'sync', status: 'failed', summary: '第 10 项失败',
    rows: Array.from({ length: 11 }, (_, index) => ({ source: 'refs/remotes/origin/master',
      source_sha: 'a'.repeat(40), target: 'task-' + (index + 1), path: '/fixture/task-' + (index + 1),
      status: index < 9 ? 'succeeded' : index === 9 ? 'failed' : 'pending',
      recoverable: index === 9, summary: index === 9 ? '等待检查修复' : '其他任务', commit: '' })) };
  const unmounted = [], timers = new Map();
  let timerId = 0;
  const context = vm.createContext({ console, localStorage: { getItem() { return null; } },
    setTimeout: fn => { timers.set(++timerId, fn); return timerId; }, clearTimeout: id => timers.delete(id) });
  context.window = context;
  vm.runInContext(read('vendor/vue.global.prod.js'), context);
  const vue = context.Vue, scope = vue.effectScope();
  context.Vue = { ...vue, onMounted() {}, onUnmounted: fn => unmounted.push(fn) };
  vm.runInContext(read('batch.js'), context);
  const props = vue.reactive({ disabled: false, selectedPath: '', overview: { root: '/fixture', refs: [], branches: [] },
    async prepareMerge(sources, targets) { f.calls.push({ route: 'merge/prepare', data: { sources, targets } }); return f.prepared || { status: 'ready', preparation: 'prepared-token' }; },
    async reviewUpdate(value, sources) { f.calls.push({ route: 'review-update', data: { value, sources } }); },
    showMessage(text, type) { f.messages.push({ text, type }); }, async confirmAction(options) { f.confirmations.push(options); return f.confirm; },
    async api(route, data) {
      f.calls.push({ route, data });
      if (route === 'batch/status') return clone(f.serverJob);
      assert(f.handlers[route], 'Unexpected request: ' + route);
      return f.handlers[route](data);
    } });
  f.app = scope.run(() => context.BatchDialog.setup(props, { emit(name, value) { f.events.push({ name, value }); } }));
  f.app.modal.value = { open: true, showModal() { this.open = true; }, close() { this.open = false; } };
  f.app.body.value = { scrollTop: 0, focus() { f.focused++; } };
  const compileErrors = [];
  const render = vue.compile(context.BatchDialog.template,
    { decodeEntities: value => value, onError: error => compileErrors.push(error.message) });
  assert.deepEqual(compileErrors, []);
  f.render = () => walk(render(vue.proxyRefs({ ...props, ...f.app }), []));
  f.tick = async () => { await vue.nextTick(); await vue.nextTick(); };
  f.close = () => { unmounted.forEach(fn => fn()); scope.stop(); };
  f.props = props;
  await f.app.poll(); f.app.showJob(); await f.tick();
  f.calls = []; f.focused = 0; f.app.body.value.scrollTop = 900;
  return f;
}

function assertRowFeedback(f, role, expected) {
  const rendered = f.render();
  const matches = rendered.filter(({ node }) => node.props?.role === role && text(node).includes(expected));
  assert.equal(matches.length, 1, 'Feedback appears once, not also at the scrolled-away top');
  const row = matches[0].parents.find(node => node.type === 'li' && node.props?.['data-status']);
  assert(row, 'Feedback belongs to a result row');
  const rows = rendered.filter(({ node }) => node.type === 'li' && node.props?.['data-status']);
  assert.equal(rows.findIndex(entry => entry.node === row), 9, 'Feedback belongs to the tenth result');
}

(async () => {
  const reselect = await fixture();
  try {
    const originMaster = { ref: 'refs/remotes/origin/master', name: 'origin/master' };
    reselect.props.overview.refs = [originMaster];
    reselect.app.sources.value = ['refs/heads/previous-source'];
    reselect.app.targets.value = ['refs/heads/previous-target'];
    reselect.app.sourceSearch.value = 'previous source';
    reselect.app.targetSearch.value = 'previous target';
    reselect.app.error.value = 'previous error';
    const button = reselect.render().find(({ node }) => node.type === 'button' && text(node) === '重新选择分支')?.node;
    assert(button && !button.props.disabled);
    await button.props.onClick();
    await reselect.tick();
    assert.equal(reselect.app.step.value, '选择与排序');
    assert.equal(reselect.app.modal.value.open, true);
    assert.equal(reselect.app.body.value.scrollTop, 0);
    assert.equal(reselect.focused, 1);
    assert.deepEqual(clone(reselect.app.sources.value), [originMaster.ref]);
    assert.equal(reselect.app.targets.value.length, 0);
    assert.equal(reselect.app.sourceSearch.value, '');
    assert.equal(reselect.app.targetSearch.value, '');
    assert.equal(reselect.app.error.value, '');
    assert.equal(reselect.calls.length, 0, 'Reselecting branches only changes the dialog');
    reselect.app.showJob();
    assert.equal(reselect.app.step.value, '执行结果');
    assert.equal(reselect.app.job.value.id, 'batch-one');
  } finally { reselect.close(); }

  const sync = await fixture();
  try {
    const local = (branch, missing = false) => ({ ref: 'refs/heads/' + branch, name: branch, branch, missing });
    const originMaster = { ref: 'refs/remotes/origin/master', name: 'origin/master' };
    const originTarget = { ref: 'refs/remotes/origin/task-remote', name: 'origin/task-remote', branch: 'task-remote' };
    const otherRemote = (remote, branch) => ({ ref: 'refs/remotes/' + remote + '/' + branch, name: remote + '/' + branch, branch });
    sync.props.overview.refs = [originMaster, originTarget];
    sync.props.overview.branches = [
      local('master'), local('task-a'), local('task-b'), local('keep'), local('task-missing', true), originTarget,
      otherRemote('upstream', 'task-shared'), otherRemote('mirror', 'task-shared'),
    ];
    sync.app.modal.value.close();
    await sync.app.open('sync');
    await sync.tick();
    sync.calls = [];

    const find = predicate => sync.render().find(({ node }) => predicate(node))?.node;
    const selectAll = () => find(node => node.type === 'button' && text(node) === '全选');
    const options = label => find(node => node.props?.['aria-label'] === label);
    assert(find(node => node.type === 'p' && text(node).includes('逐个同步')));
    sync.props.overview.batchSyncParallelism = 5;
    assert(find(node => node.type === 'p' && text(node).includes('最多同时同步 5 个目标')));
    assert(find(node => node.type === 'p' && text(node).includes('分组调度')));
    sync.props.overview.batchSyncRolling = true;
    assert(find(node => node.type === 'p' && text(node).includes('空出位置就启动下一项')));
    assert(!find(node => node.type === 'summary' && text(node).includes('常用组合')));
    assert(text(options('来源分支列表')).includes('origin/task-remote'));
    assert(!text(options('目标分支列表')).includes('origin/task-remote'));
    assert.equal(sync.app.sources.value[0], originMaster.ref);

    sync.app.toggle('targets', 'refs/heads/task-b', true);
    sync.app.toggle('targets', 'refs/heads/keep', true);
    sync.app.targetSearch.value = 'task';
    selectAll().props.onClick();
    const order = ['refs/heads/task-b', 'refs/heads/keep', 'refs/heads/task-a', 'refs/remotes/upstream/task-shared'];
    assert.deepEqual(clone(sync.app.targets.value), order);
    assert.equal(selectAll().props.disabled, true);
    sync.app.targetSearch.value = '';
    assert.equal(selectAll().props.disabled, true, 'The current source cannot be bulk-selected as a target');
    assert.equal(sync.calls.length, 0);

    sync.props.overview.branches.push(...Array.from({ length: 27 }, (_, i) => local('extra-' + i)));
    selectAll().props.onClick();
    assert.deepEqual(clone(sync.app.targets.value), order);
    assert.match(sync.messages.at(-1).text, /最多 30 项/);
    sync.props.overview.branches.pop();
    selectAll().props.onClick();
    assert.equal(sync.app.targets.value.length, 30);
    assert.deepEqual(clone(sync.app.targets.value.slice(0, order.length)), order);

    sync.app.modal.value.close();
    await sync.app.open('all-in');
    await sync.tick();
    assert(find(node => node.type === 'summary' && text(node).includes('常用组合')));
    assert(text(options('目标分支列表')).includes('origin/task-remote'));
    assert(!selectAll());
  } finally { sync.close(); }

  const pushReview = await fixture();
  try {
    pushReview.serverJob.status = 'succeeded';
    await pushReview.app.poll();
    pushReview.calls = [];
    pushReview.handlers['batch/push/preview'] = () => ({ plan: 'push-review', parallelism: 5, rows: [] });
    await pushReview.app.previewPush();
    await pushReview.tick();
    assert(pushReview.render().some(({ node }) => node.type === 'p' &&
      text(node).includes('最多同时推送 5 个同名目标，空出位置就启动下一项')));
    assert.deepEqual(pushReview.calls.map(call => call.route), ['batch/push/preview']);
  } finally { pushReview.close(); }

  for (const [method, route, progress] of [
    ['previewResume', 'batch/resume/preview', '正在检查修复结果'],
    ['repair', 'batch/repair', '正在启动 Codex 修复'],
  ]) {
    const f = await fixture();
    try {
      const request = deferred(); f.handlers[route] = () => request.promise;
      const pending = f.app[method](9); await f.tick();
      assert.equal(f.app.loading.value, true);
      assertRowFeedback(f, 'status', progress);
      assert.equal(f.app.body.value.scrollTop, 900, 'A pending row action does not jump away');
      request.reject(Error('现场已变化，请重新检查'));
      await pending; await f.tick();
      assert.equal(f.app.loading.value, false);
      assertRowFeedback(f, 'alert', '现场已变化，请重新检查');
      assert.equal(f.app.body.value.scrollTop, 900);
      f.handlers[route] = async () => { throw Error('再次检查失败'); };
      await f.app[method](9); await f.tick();
      assert.equal(f.calls.filter(call => call.route === route).length, 2, 'Failure permits a fresh retry');
      assert.equal(f.app.loading.value, false);
      assertRowFeedback(f, 'alert', '再次检查失败');
      f.serverJob.id = 'batch-two';
      await f.app.poll(); await f.tick();
      assert.equal(f.app.rowAction.value, null, 'A different batch clears the old row action');
    } finally { f.close(); }
  }

  const cancelled = await fixture();
  try {
    const confirmation = deferred(); cancelled.confirm = confirmation.promise;
    const pending = cancelled.app.repair(9); await cancelled.tick();
    assertRowFeedback(cancelled, 'status', '等待确认修复');
    confirmation.resolve(false); await pending; await cancelled.tick();
    assert.equal(cancelled.calls.length, 0, 'Cancelling confirmation never starts a repair');
    assert.equal(cancelled.app.loading.value, false);
    assert.equal(cancelled.app.rowAction.value, null);
    assert.equal(cancelled.app.error.value, '');
  } finally { cancelled.close(); }

  const success = await fixture();
  try {
    success.handlers['batch/resume/preview'] = async () => ({ plan: 'reviewed', branch: 'task-10',
      path: '/fixture/task-10', head: 'b'.repeat(40), remaining: 2, message: 'merge: reviewed repair',
      files: 'M\tfile.vue', stat: '1 file changed', patch: 'fixture diff' });
    await success.app.previewResume(9); await success.tick();
    assert.equal(success.app.loading.value, false);
    assert.equal(success.app.resumePreview.value.plan, 'reviewed');
    assert.equal(success.app.rowAction.value, null);
    assert.equal(success.app.body.value.scrollTop, 0);
    assert.equal(success.focused, 1);
    assert(success.render().some(({ node }) => node.props?.id === 'batch-resume-heading'));
    assert.deepEqual(success.calls.map(call => call.route), ['batch/resume/preview'], 'A preview never resumes or commits');
    assert.equal(success.calls[0].data.index, 9, 'The preview applies to the chosen failed row');
  } finally { success.close(); }

  const extended = await fixture();
  try {
    extended.handlers['batch/resume/preview'] = async () => ({
      plan: 'reviewed-extra', branch: 'task-10', path: '/fixture/task-10', head: 'b'.repeat(40),
      remaining: 2, additional: ['ltvPreferences.ts'], additional_patch: '+restore preference',
      files: 'M\tfile.vue', message: 'merge: reviewed repair'
    });
    await extended.app.previewResume(9);
    await extended.tick();
    const button = () => extended.render().find(({ node }) =>
      node.type === 'button' && text(node).includes('确认提交并继续')).node;
    assert(extended.render().some(({ node }) => node.type === 'li' && text(node) === 'ltvPreferences.ts'));
    assert(extended.render().some(({ node }) => node.type === 'pre' && text(node) === '+restore preference'));
    assert.equal(button().props.disabled, true);
    await extended.app.resume();
    assert.equal(extended.calls.length, 1);
    extended.app.includeAdditional.value = true;
    assert.equal(button().props.disabled, false);
    extended.handlers['batch/resume'] = async () => clone(extended.serverJob);
    await button().props.onClick();
    assert.deepEqual(clone(extended.calls.find(call => call.route === 'batch/resume').data),
      { plan: 'reviewed-extra', confirm_additional: true });
    await extended.app.previewResume(9);
    assert.equal(extended.app.includeAdditional.value, false);
  } finally { extended.close(); }

  for (const guard of ['disabled', 'running', 'unrecoverable', 'loading']) {
    const f = await fixture();
    try {
      if (guard === 'disabled') f.props.disabled = true;
      if (guard === 'running') f.app.job.value.status = 'running';
      if (guard === 'unrecoverable') f.app.job.value.rows[9].recoverable = false;
      if (guard === 'loading') f.app.loading.value = true;
      await f.app.repair(9); await f.app.previewResume(9);
      assert.equal(f.calls.length, 0, guard + ' prevents both requests');
      assert.equal(f.confirmations.length, 0);
      assert.equal(f.app.rowAction.value, null);
    } finally { f.close(); }
  }
  for (const resolution of [{ status: 'running', kind: 'update' }, { status: 'failed', kind: 'update' }, null]) {
    const f = await fixture();
    try {
      const row = f.app.job.value.rows[9]; row.update = true; row.resolution = resolution;
      f.props.disabled = true; await f.tick();
      const button = f.render().find(({ node }) => node.type === 'button' && text(node) === '检查更新结果');
      assert(button, 'An update row exposes its direct review action even without a resolver result');
      assert.equal(button.node.props.disabled, false, 'A running resolver does not block this read-only action');
      f.handlers.status = async data => {
        assert.deepEqual(clone(data), { path: row.path });
        return { path: row.path, branch: row.target, conflicts: [], operations: ['MERGE_HEAD'], resolution };
      };
      await f.app.reviewTarget(9); await f.tick();
      assert.deepEqual(f.calls.map(call => call.route), ['status', 'review-update']);
      assert.equal(f.calls[1].data.value.state.branch, row.target);
      assert.equal(f.calls[1].data.value.kind, 'pending');
      assert.deepEqual(clone(f.calls[1].data.sources), [row.source]);
      assert.equal(f.app.modal.value.open, false); assert.equal(f.app.loading.value, false);
      f.calls = []; f.app.modal.value.open = true;
      f.handlers.status = async () => ({ path: row.path, branch: 'another-branch', conflicts: [] });
      await f.app.reviewTarget(9); await f.tick();
      assert.deepEqual(f.calls.map(call => call.route), ['status']);
      assert.equal(f.app.modal.value.open, true); assert.match(f.app.error.value, /分支已变化/);
    } finally { f.close(); }
  }
  for (const status of ['ready', 'codex', 'failed']) {
    const f = await fixture();
    try {
      f.app.sources.value = ['refs/heads/source']; f.app.targets.value = ['refs/heads/target']; await f.tick();
      f.app.screen.value = 'edit'; f.calls = []; f.events = [];
      if (status === 'codex') f.prepared = { status: 'codex', kind: 'pending', state: { path: '/fixture/target', branch: 'target' } };
      if (status === 'failed') f.props.prepareMerge = async () => { throw Error('origin unavailable'); };
      f.handlers['batch/preview'] = async data => {
        assert.equal(data.preparation, 'prepared-token');
        return { plan: 'fresh-batch', rows: [] };
      };
      await f.app.generate(); await f.tick();
      assert.equal(f.app.loading.value, false);
      assert.deepEqual(f.events.filter(item => item.name === 'locked').map(item => item.value), [true, false]);
      if (status === 'ready') {
        assert.deepEqual(f.calls.map(call => call.route), ['merge/prepare', 'batch/preview']);
        assert.equal(f.app.preview.value.plan, 'fresh-batch'); assert.equal(f.app.modal.value.open, true);
      } else if (status === 'codex') {
        assert.deepEqual(f.calls.map(call => call.route), ['merge/prepare', 'review-update']);
        assert.equal(f.app.preview.value, null); assert.equal(f.app.modal.value.open, false);
      } else {
        assert.equal(f.app.preview.value, null); assert.equal(f.app.modal.value.open, true);
        assert.equal(f.app.error.value, 'origin unavailable'); assert.equal(f.calls.length, 0);
      }
      assert(!f.calls.some(call => ['batch/start', 'commit', 'push'].includes(call.route)));
    } finally { f.close(); }
  }
  console.log('Batch UI checks passed: branch selection, row feedback, retries, preview focus, additional file consent and batch guards.');
})().catch(error => { console.error(error); process.exitCode = 1; });
