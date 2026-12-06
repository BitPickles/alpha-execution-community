"""User-owned Finder and login entries for the same installed macOS workbench."""
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import shlex
import stat
import subprocess
from tempfile import NamedTemporaryFile

from monitoring.contracts import Problem, fields
from monitoring.process import instance_lock
from .operations_api import runtime_storage


def fingerprint(args):
    paths = [args.monitor_dir, args.trade_terminal_dir, args.account_center_dir, runtime_storage(args)[0]]
    values = [str(Path(path).resolve()) if path else None for path in paths]
    return sha256(json.dumps(values, ensure_ascii=True).encode('ascii')).hexdigest()


@dataclass(frozen=True)
class DesktopProfile:
    root: Path
    argv: tuple
    port: int
    workspace: str
    home: Path

    @property
    def label(self):
        return f'com.alphaexecution.workbench.{self.port}.{self.workspace[:24]}'

    def command(self, option):
        python = self.root / 'workspace-operator/runtime/bin/python3.12'
        return [str(python), '-I', '-B', str(self.root / 'scripts/launch_workspace_macos.py'),
                option, '--', *self.argv]


def _regular(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or info.st_mode & 0o022 or info.st_size > 65536 or path.resolve() != path):
        raise ValueError('入口文件归属已变化。')
    return path.read_bytes()


def _save(path, data, mode, existing):
    if path.parent.resolve() != path.parent:
        raise ValueError('入口目录已变化。')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.parent.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError('入口需要当前用户自己的目录。')
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            os.fchmod(file.fileno(), mode)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            if existing is None:
                os.link(temp, path)
            elif _regular(path) == existing:
                os.replace(temp, path)
            else:
                raise ValueError('入口已被修改。')
        finally:
            temp.unlink(missing_ok=True)


class _ManagedEntry:
    def __init__(self, profile, path):
        self.profile, self.path = profile, path
        base = profile.home / 'Library/Application Support/AlphaExecutionCommunity/Dashboard/desktop' / profile.label
        self.record = base / (path.suffix[1:] + '.sha256')
        self.lock = base / 'desktop.lock'

    def _inspect(self):
        if not os.path.lexists(self.path):
            return 'ABSENT', None
        try:
            content = _regular(self.path)
            if _regular(self.record) == sha256(content).hexdigest().encode('ascii'):
                return ('INSTALLED' if self.content() == content else 'UPDATE'), content
        except (ValueError, OSError):
            pass
        return 'CONFLICT', None

    def _install(self, mode):
        state, old = self._inspect()
        if state == 'CONFLICT':
            raise Problem('同名入口已经属于其他程序或工作区。', 409)
        if state != 'INSTALLED':
            data = self.content()
            digest = sha256(data).hexdigest().encode('ascii')
            previous = _regular(self.record) if os.path.lexists(self.record) else None
            _save(self.path, data, mode, old)
            try:
                _save(self.record, digest, 0o600, previous)
            except Exception:
                if _regular(self.path) == data:
                    if old is None:
                        self.path.unlink()
                    else:
                        _save(self.path, old, mode, data)
                raise


class MacApplicationEntry(_ManagedEntry):
    def __init__(self, profile):
        self.name = 'Alpha Quant 工作台' + ('' if profile.port == 8913 else f' ({profile.port})')
        super().__init__(profile, profile.home / 'Applications' / (self.name + '.command'))

    def content(self):
        return ('#!/bin/sh\nexec ' + shlex.join(self.profile.command('--open-workspace')) + '\n').encode()

    def read(self):
        return dict(state=self._inspect()[0], name=self.name, location='应用程序')

    def install(self):
        with instance_lock(self.lock):
            self._install(0o700)
        return self.read()


class MacLoginStartup(_ManagedEntry):
    def __init__(self, profile, *, control=None):
        super().__init__(profile, profile.home / 'Library/LaunchAgents' / (profile.label + '.plist'))
        self.control = control or self._control

    def content(self):
        return plistlib.dumps(dict(Label=self.profile.label, ProgramArguments=self.profile.command('--ensure-running'),
                                   RunAtLoad=True, StartInterval=60, ProcessType='Background',
                                   LimitLoadToSessionType='Aqua', WorkingDirectory=str(self.profile.root)))

    def _control(self, action):
        domain = f'gui/{os.getuid()}'
        name = domain + '/' + self.profile.label
        check = subprocess.run(['/bin/launchctl', 'print', name], capture_output=True, timeout=6)
        loaded = check.returncode == 0
        if loaded and not any(line.strip() == b'path = ' + os.fsencode(self.path) for line in check.stdout.splitlines()):
            raise Problem('此登录项名称已被占用。', 409)
        if loaded and action in ('reload', 'disable'):
            subprocess.run(['/bin/launchctl', 'bootout', name], capture_output=True, check=True, timeout=8)
            loaded = False
        if not loaded and action != 'disable':
            subprocess.run(['/bin/launchctl', 'bootstrap', domain, str(self.path)], capture_output=True, check=True, timeout=8)

    def read(self):
        status, _ = self._inspect()
        state = {'INSTALLED': 'ENABLED', 'UPDATE': 'CHANGED'}.get(status, status)
        return dict(supported=True, state=state, enabled=True if state in ('ENABLED', 'CHANGED') else
                    False if state == 'ABSENT' else None, port=self.profile.port, retryMinutes=1,
                    policy='登录后自动打开后台工作台，每分钟检查一次。')

    def configure(self, body):
        fields(body, ('enabled',))
        if type(body['enabled']) is not bool:
            raise Problem('后台启动设置只接受开启或关闭。')
        with instance_lock(self.lock):
            state, old = self._inspect()
            if state == 'CONFLICT':
                raise Problem('此登录项已经属于其他配置。', 409)
            try:
                if body['enabled']:
                    self._install(0o600)
                    try:
                        self.control('reload' if state == 'UPDATE' else 'enable')
                    except (Problem, OSError, ValueError, subprocess.SubprocessError):
                        if state != 'INSTALLED' and self._inspect()[0] == 'INSTALLED':
                            if old is None:
                                self.path.unlink()
                            else:
                                _save(self.path, old, 0o600, self.content())
                                _save(self.record, sha256(old).hexdigest().encode('ascii'), 0o600, _regular(self.record))
                        raise
                elif old is not None:
                    self.control('disable')
                    if _regular(self.path) != old:
                        raise ValueError('登录项已更改，请重新读取。')
                    self.path.unlink()
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                raise Problem('macOS 尚未完成本次登录项更改，请在这里重试。', 503) from error
        return self.read()
