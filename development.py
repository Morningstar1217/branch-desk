"""Start a skill-driven requirement review and preserve its conversation."""
import json
import os
import platform_support as platform
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading

from agent_tools import DshRun, chat_url, dsh_command, cli_events, open_dsh
from conflict_resolver import open_codex
from feishu_project import ScheduleError

READ_TOOLS = ('list_workitem_field_config', 'get_workitem_brief', 'get_node_detail', 'list_workitem_comments')
REQUIRED_TOOLS = frozenset(READ_TOOLS[:2])


class DevelopmentLauncher:
    def __init__(self, repo, schedule):
        self.repo, self.schedule = repo, schedule
        self.jobs = {}
        self.history = getattr(repo, 'history', None)
        self.lock = threading.RLock()
        self.stopping = False

    def status(self):
        with self.lock:
            if not self.schedule.config.get('enabled'):
                return {}
            saved = self.history.tasks(self.schedule.space_id) if self.history else {}
            summaries = dict(finished='上次计划已生成，可打开已有开发任务继续确认和实施。',
                             blocked='上次需求读取受阻，请打开已有会话查看原因。',
                             failed='上次需求读取未完成，请查看已有会话后决定是否重新读取。',
                             interrupted='服务曾中断，读取结果未确认；请先查看已有会话，不自动重试。',
                             running='需求正在读取，请等待本轮结束。')
            result = {key: dict(work_item_id=key, status=item['status'], url=item['thread_url'],
                               previous_url=item['previous_url'], summary=summaries[item['status']], warning='')
                      for key, item in saved.items() if item['status'] in summaries}
            result.update({key: dict(job['public']) for key, job in self.jobs.items()})
            return result

    def persist(self, public):
        if self.history:
            self.history.remember_development(public, self.schedule.space_id)
            if self.history.warning:
                public['warning'] = self.history.warning

    def review_scope(self, identifier):
        saved = self.history.tasks(self.schedule.space_id).get(identifier, {}) if self.history else {}
        refs = {item['ref']: item['sha'] for item in self.repo.refs()}
        branch_ref = saved.get('branch_ref', '')
        if not branch_ref:
            prefix = 'refs/heads/M-' + identifier
            matches = [ref for ref in refs if ref == prefix or ref.startswith(prefix + '-')]
            if len(matches) == 1:
                branch_ref = matches[0]
        trees = self.repo.worktrees()
        linked = [tree for tree in trees if branch_ref and 'refs/heads/' + tree['branch'] == branch_ref
                  and not tree['missing']]
        tree = linked[0] if len(linked) == 1 else next(tree for tree in trees if tree['path'] == self.repo.root)
        path = self.repo.target(tree['path'])
        checkout_ref = 'refs/heads/' + tree['branch'] if tree['branch'] else ''
        reference_refs = (branch_ref, checkout_ref, 'refs/remotes/origin/master', 'refs/remotes/origin/main',
                          'refs/remotes/origin/' + branch_ref.removeprefix('refs/heads/'),
                          'refs/remotes/origin/' + tree['branch'])
        snapshot = {ref: refs[ref] for ref in reference_refs if ref in refs}
        if checkout_ref and tree['head']:
            snapshot[checkout_ref] = tree['head']
        return dict(path=path, head=tree['head'], branch_ref=branch_ref, checkout_ref=checkout_ref,
                    refs=snapshot)

    def guard_worktree(self, path=None, ref=None):
        path = str(Path(path).resolve()) if isinstance(path, str) and path else None
        with self.lock:
            for job in self.jobs.values():
                if job['public']['status'] != 'running':
                    continue
                review = job['review']
                if path == review['path'] or (ref and ref in (review['branch_ref'], review['checkout_ref'])):
                    label = (ref or review['checkout_ref']).removeprefix('refs/heads/') or Path(review['path']).name
                    raise ValueError(f'「{label}」正在进行开发读取，请等待该任务结束后重试。')

    def start(self, data):
        self.schedule.ensure_enabled()
        identifier = self.schedule.identifier(data.get('work_item_id'))
        restart_from = data.get('restart_from')
        if restart_from is not None and not chat_url(restart_from):
            raise ScheduleError('重新读取需要有效的原任务链接，请刷新后重试。')
        with self.lock:
            if self.stopping:
                raise ScheduleError('工具正在关闭，未启动开发任务。')
            previous = self.jobs.get(identifier)
            previous_public = self.status().get(identifier)
            if restart_from:
                if not previous_public or previous_public['url'] != restart_from:
                    raise ScheduleError('开发任务已变化，请刷新后重新选择；未重复启动。')
                if previous_public['status'] == 'running':
                    raise ScheduleError('需求仍在读取，请等待结束后再重新读取。')
            elif previous_public and (previous_public['status'] not in ('failed', 'blocked', 'interrupted') or previous_public['url']):
                return dict(previous_public)
            if any(job['public']['status'] == 'running' for job in self.jobs.values()):
                raise ScheduleError('已有需求正在读取，请等待本轮完成后再启动其他需求。')
            try:
                skill = platform.local_skill('lark-requirement-frontend-dev')
            except ValueError as exc:
                raise ScheduleError(str(exc)) from exc
            tool = getattr(self.repo, 'agent_tool', lambda scene: 'codex')('development')
            try:
                executable = (platform.resolve_agent_executable(tool) if tool == 'dsh' else shutil.which('codex'))
            except ValueError as exc:
                raise ScheduleError(str(exc)) from exc
            if not executable:
                raise ScheduleError('未找到 Codex CLI，请先安装并登录。')
            requirement = self.schedule.requirement({'work_item_id': identifier})
            client = self.schedule.client
            tools = [name for name in READ_TOOLS if name not in client.disabled and
                     (client.allowed is None or name in client.allowed)]
            if not REQUIRED_TOOLS.issubset(tools):
                raise ScheduleError('读取受阻：FeishuProjectMcp 的需求读取工具未启用，请检查工具权限。')
            # Keep the conversation in the registered project; the skill manages worktrees later.
            path = self.repo.target(self.repo.root)
            review = self.review_scope(identifier)
            self.repo.resolver.guard(review['path'])
            directory = Path(tempfile.mkdtemp(prefix='worktree-merge-development-'))
            public = dict(work_item_id=identifier, status='running', summary=f'正在 {Path(path).name} 项目中自动运行本地 skill、读取需求并生成计划…',
                          url='', warning='', tool=tool)
            job = dict(public=public, process=None, worker=None, tools=tools, review=review)
            context = dict(**requirement, path=path, review=review,
                           read_status_file=str(directory / 'read-status.json'))
            if restart_from:
                public['previous_url'] = restart_from
                context['previous_thread_url'] = restart_from
            self.jobs[identifier] = job
            worker = threading.Thread(target=self._run, args=(job, executable, directory, context, skill), daemon=True)
            job['worker'] = worker
            try:
                worker.start()
                self.persist(public)
            except RuntimeError:
                if previous:
                    self.jobs[identifier] = previous
                else:
                    self.jobs.pop(identifier, None)
                raise ScheduleError('无法启动开发任务线程，请稍后重试。') from None
            return dict(public)

    @staticmethod
    def prompt(context, skill, dsh=False):
        review = context['review']
        permission = 'CLI 首轮使用只读权限' if dsh else 'CLI 首轮使用完全访问'
        status_instruction = ('''最后一行单独输出「BRANCH_DESK_STATUS=ready」或「BRANCH_DESK_STATUS=blocked」。
优先调用已启用的 FeishuProjectMcp 工具读取需求（至少完成 get_workitem_brief 和 list_workitem_field_config，按需调用 get_node_detail、list_workitem_comments），并按 skill 补充拉取关联文档与内嵌表。'''
            if dsh else f'结束前在 {context["read_status_file"]} 写入 {{"status":"ready"}} 或 {{"status":"blocked"}}。')
        return f'''$lark-requirement-frontend-dev
{context['url']}

请实际读取本机 skill：{skill}，按其全流程审查、规划与命名会话，直接以正常中文 Markdown 回复。
项目目录：{context['path']}。本轮检查工作区文件和未提交改动的唯一目录：{review['path']}，启动时 HEAD：{review['head']}。
启动时选定的需求引用：{review['branch_ref'] or '无唯一需求分支'}。未检出该引用时，工作区文件属于当前检出的基线，需求分支已提交内容按下面的 SHA 查。
用于本轮代码审查的引用快照：{json.dumps(review['refs'], ensure_ascii=False)}。比较分支或读取规范时使用对应的固定 SHA，避免并行 fetch 改变审查基线。
本轮优先基于上述 worktree 的可变文件审查；若需创建/切换 worktree 或查阅其他 worktree，须遵守 skill 与本机工作约定的 Git/worktree 边界（临时分析材料须放在目标仓库及所有 worktree 之外）。
本轮先完成需求读取、原型对照、代码审查与开发计划；在用户于会话中明确确认计划前，不修改业务代码、不写 devLogs 或技术设计、不执行飞书回填写入或状态流转、不启停服务或提交推送。
需求与关联文档/内嵌表通过可用接口或 CLI 完整读取并分页读全；原型按 analyze-web-prototype 规范分析（优先读取原型源码并结合可用浏览器/预览核对页面、交互与视觉状态，临时文件放仓库外；若当前环境缺少浏览器/授权或来源受限，明确列为缺口并继续可独立完成的部分，不静默跳过或编造结果）。
在计划末尾集中列出实施所需目录/Git、命令/网络和 MCP 写入范围（含技术设计云文档与前端开发节点回填项），等待用户在本会话确认计划后再继续开发（页面与交互实现、接口联调、本地技术设计与 devLogs、完整验收测试与回归、授权后的飞书回填）。{permission}；桌面续聊须按其实际权限状态判断。服务启停、浏览器、外部写入、提交推送仍按用户授权边界执行，不修改全局权限。
后续实施如 Git/worktree 权限受阻，停止业务文件写入，不绕到临时副本开发。重新读取不继承旧计划确认，不覆盖已有成果。
只为工具同步读取状态：{status_instruction} 主需求正文读全、计划可形成时为 ready，主正文或必要分页受阻时为 blocked。接口契约、浏览器/原型环境或可选资料待确认列入计划缺口。
状态文件不代替本会话的计划；主需求读取失败时明确说明“读取受阻”，不要将 JSON 作为最终聊天回复。
'''

    def _stop(self, job):
        with self.lock:
            process = job['process']
            if process is not None and process.poll() is None:
                try:
                    platform.terminate_tree(process.pid) if platform.IS_WINDOWS else os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    process.kill()  # macOS can reject killpg when the short-lived process has just exited.

    def close(self):
        with self.lock:
            self.stopping = True
            for job in self.jobs.values():
                self._stop(job)

    def _run(self, job, executable, directory, context, skill):
        process = timer = None
        public = job['public']
        dsh = DshRun(context['path']) if public['tool'] == 'dsh' else None
        name = 'DSH' if dsh else 'Codex'
        try:
            prompt = self.prompt(context, skill, dsh=True) if dsh else self.prompt(context, skill)
            (directory / 'prompt.txt').write_text(prompt, encoding='utf-8')
            if dsh:
                args = dsh_command(executable)
                env = platform.agent_child_env('dsh', executable=executable)
            else:
                args = [executable, '--no-daemon', 'exec', '--sandbox', 'danger-full-access',
                        '-C', context['path'], '--json', '--output-last-message', str(directory / 'result.md')]
                # Codex exec cannot answer approval prompts; auto-approve only the enabled read tools.
                for tool_name in job['tools']:
                    args += ['-c', f'mcp_servers.FeishuProjectMcp.tools.{tool_name}.approval_mode="auto"']
                args += ['-c', 'mcp_servers.cua_repl={enabled=false,command="false"}',
                         '-c', 'mcp_servers.chrome-devtools={enabled=false,command="false"}', '-']
                args, env = platform.windows_command(args), os.environ.copy()
            completed = False
            read_successes, read_failures = set(), set()
            calls = {}
            tool_prefix = 'mcp__FeishuProjectMcp__'
            with (directory / 'stderr.log').open('w') as stderr, (directory / 'events.jsonl').open('w') as events:
                with self.lock:
                    if self.stopping:
                        raise ScheduleError('工具正在关闭，未启动开发任务。')
                    process = subprocess.Popen(args, cwd=context['path'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=stderr, text=True, encoding='utf-8', errors='replace', **platform.child_options(),
                        env=env)
                    job['process'] = process
                timer = threading.Timer(1800, self._stop, args=(job,))
                timer.daemon = True
                timer.start()
                process.stdin.write(prompt)
                process.stdin.close()
                for event in cli_events(process.stdout, events):
                    if dsh:
                        url = dsh.event(event)
                        if url:
                            with self.lock:
                                public.update(url=url, summary='DSH 正在按 skill 读取需求并审查代码…')
                                self.persist(public)
                        kind = event.get('type')
                        if kind == 'tool_call':
                            tool_name = event.get('tool', '')
                            if tool_name.startswith(tool_prefix) and tool_name.removeprefix(tool_prefix) in job['tools']:
                                calls[event['callId']] = tool_name.removeprefix(tool_prefix)
                        if kind == 'tool_result':
                            tool_name = calls.pop(event.get('callId'), '')
                            if tool_name:
                                result_text = event.get('result', '').strip()
                                if (event.get('status') == 'completed' and not event.get('error') and
                                        result_text and not result_text.lower().startswith('error=')):
                                    read_successes.add(tool_name)
                                    read_failures.discard(tool_name)
                                else:
                                    read_failures.add(tool_name)
                        continue
                    item = event.get('item', {})
                    if (event.get('type') == 'item.completed' and item.get('type') == 'mcp_tool_call'
                            and item.get('server') == 'FeishuProjectMcp' and item.get('tool') in job['tools']):
                        tool_name = item.get('tool')
                        if item.get('status') == 'completed' and not item.get('error') and not (item.get('result') or {}).get('isError'):
                            read_successes.add(tool_name)
                            read_failures.discard(tool_name)
                        else:
                            read_failures.add(tool_name)
                    if event.get('type') == 'thread.started':
                        thread_id = event.get('thread_id', '')
                        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', thread_id):
                            raise ScheduleError('Codex 返回的会话标识无效。')
                        with self.lock:
                            public.update(url='codex://threads/' + thread_id, summary='Codex 正在按 skill 优先通过接口读取需求并审查代码…')
                            self.persist(public)
                    if event.get('type') == 'turn.completed':
                        completed = True
                    if event.get('type') in ('turn.failed', 'error'):
                        raise ScheduleError('Codex 读取任务失败，请在对应会话中查看原因。')
                if process.wait() != 0 or not (dsh.report if dsh else completed) or not public['url']:
                    raise ScheduleError(f'{name} 本轮未正常结束，请查看已有开发会话；未自动重试。')
                if dsh:
                    report, _, marker = dsh.report.rstrip().rpartition('\n')
                    status = marker.removeprefix('BRANCH_DESK_STATUS=') if marker.startswith('BRANCH_DESK_STATUS=') else ''
                    # Missing required tool evidence is a blocked read even if the model omits the marker.
                    if not REQUIRED_TOOLS.issubset(read_successes):
                        status, report = 'blocked', report.strip() or dsh.report
                    result = {'status': status}
                    (directory / 'result.md').write_text(report.strip(), encoding='utf-8')
                else:
                    result = json.loads((directory / 'read-status.json').read_text(encoding='utf-8'))
                    report = (directory / 'result.md').read_text(encoding='utf-8').strip()
                if (not isinstance(result, dict) or set(result) != {'status'} or
                        result['status'] not in ('ready', 'blocked') or not report):
                    raise ScheduleError(f'{name} 未返回有效审查结果。')
            # The report distinguishes missing primary text from optional material or contract gaps.
            blocked = result['status'] == 'blocked' or bool(read_failures & REQUIRED_TOOLS) or not REQUIRED_TOOLS.issubset(read_successes)
            outcome = dict(status='blocked' if blocked else 'finished', summary=(
                '读取受阻：需求或关联资料尚未完整取得，请在已有 Codex 会话查看原因并继续；未自动重试。' if blocked else
                f'计划已生成，请到 {name} 一并确认计划和实施权限范围，再继续开发；尚未修改业务代码。'))
        except Exception:
            self._stop(job)
            outcome = dict(status='failed', summary=(
                f'读取受阻：{name} 任务失败、超时或结果无效，请查看已有会话；未自动重试。' if public['url'] else
                f'读取受阻：未能建立 {name} 会话，请检查 CLI 登录和 MCP 配置后重试。'))
        finally:
            if timer:
                timer.cancel()
            self._stop(job)
            if process is not None:
                process.wait()
                for stream in (process.stdin, process.stdout):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
            # The CLI owns the conversation until it exits, including after turn.completed.
            with self.lock:
                public.update(outcome)
                self.persist(public)
                if public['url'] and not self.stopping:
                    try:
                        open_dsh() if dsh else open_codex(public['url'])
                    except (OSError, subprocess.SubprocessError):
                        public['warning'] = f'未能自动打开 {name}，可点击“打开开发任务”。'
