"""DeepSeek Harness CLI events and Branch Desk's stored chat references."""
import json
from pathlib import Path
import re

import platform_support as platform

CODEX_CHAT = r'codex://threads/[A-Za-z0-9_-]{1,128}'
DSH_ID = r'session-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
DSH_CHAT = r'dsh://open\?session=' + DSH_ID


def chat_url(value):
    return value if isinstance(value, str) and re.fullmatch(f'(?:{CODEX_CHAT}|{DSH_CHAT})', value) else ''


def open_dsh():
    # The current desktop protocol focuses the app. The workbench retains the exact chat ID.
    platform.open_desktop_url('dsh://open')


def dsh_command(executable, writable=None):
    mode = 'workspace-write' if writable else 'read-only'
    args = [*executable, '--profile', 'headless', '--permission-mode', mode, '--approval-policy', 'never']
    if writable:
        args += ['--add-dir', str(writable)]
    return platform.windows_command([*args, '--json', '-'])


class DshRun:
    def __init__(self, cwd):
        self.cwd = Path(cwd).resolve()
        self.session_id = ''
        self.report = ''

    def event(self, item):
        if item.get('type') == 'session':
            identifier = item.get('sessionId', '')
            cwd = item.get('cwd')
            if (self.session_id or not isinstance(identifier, str) or not re.fullmatch(DSH_ID, identifier)
                    or not isinstance(cwd, str) or Path(cwd).resolve() != self.cwd):
                raise ValueError('DSH 返回的会话标识或工作目录无效。')
            self.session_id = identifier
            return 'dsh://open?session=' + identifier
        if item.get('type') == 'final':
            reason = item.get('reason') or {}
            message = item.get('text')
            if (not self.session_id or item.get('sessionId') != self.session_id or
                    reason.get('kind') != 'completed' or not isinstance(message, str) or not message.strip()):
                raise ValueError('DSH 未正常完成，请查看对应会话或日志。')
            self.report = message
        return ''

    def save_report(self, path):
        if not self.report:
            raise ValueError('DSH 未返回完整结果，请查看已有会话或日志。')
        path.write_text(self.report, encoding='utf-8')


def cli_events(stream, log):
    for line in stream:
        log.write(line)
        log.flush()
        yield json.loads(line)
