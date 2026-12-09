#!/usr/bin/env python3
"""fusion_harness: test harness for Autodesk Fusion add-ins, driven through
Fusion's local MCP server (Preferences > General > API > Fusion MCP Server).

Standard library only. It is not specific to any add-in: copy it into an add-in
repo's tools/ folder so the repo stays self-contained.

Command line:
  python3 fusion_harness.py url                  print the Fusion MCP URL (auto-detected)
  python3 fusion_harness.py register [--scope S] point Claude Code's `fusion` MCP server
                                                 at that URL (local scope = current folder)

In a test script:
  import fusion_harness as fh
  fx = fh.Fusion(addin_name='MyAddin')          # finds the MCP server itself
  res = fx.run('''
  def body():
      return {'doc': app.activeDocument.name}
  ''', read_only=True)

Each script body defines body() -> dict (JSON-serialisable). It runs inside
Fusion with these names available: adsk, app, ui, json, os, sys, contextlib,
STATE (a module that persists between calls), ARGS (the args dict), and the
helpers addin(), mod(), design_of(), find_open(), projects(), stub_method().

Fusion's MCP server usually listens on 27182, but after a crash or restart it
can come up on another port. find_mcp_url() checks $FUSION_MCP_URL, then 27182,
then every port the Fusion process is listening on, and accepts the first one
that answers as the Fusion MCP server.
"""

import argparse
import contextlib
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.request

DEFAULT_PORT = 27182
MARK = '@@FUSION_HARNESS@@'


class FusionHarnessError(Exception):
    pass


class FusionNotFound(FusionHarnessError):
    pass


# ---------------------------------------------------------------- MCP client

class Mcp:
    """Minimal streamable-HTTP MCP client (JSON or SSE responses)."""

    def __init__(self, url: str, timeout: float = 300):
        self.url = url
        self.timeout = timeout
        self.session = None
        self._id = 0
        _, headers = self._post({
            'jsonrpc': '2.0', 'id': self._next(), 'method': 'initialize',
            'params': {'protocolVersion': '2025-06-18', 'capabilities': {},
                       'clientInfo': {'name': 'fusion-harness', 'version': '1'}}})
        self.session = headers.get('Mcp-Session-Id')
        self._post({'jsonrpc': '2.0', 'method': 'notifications/initialized'}, expect_body=False)

    def _next(self) -> int:
        self._id += 1
        return self._id

    def _post(self, payload, expect_body=True, timeout=None):
        headers = {'Content-Type': 'application/json',
                   'Accept': 'application/json, text/event-stream'}
        if self.session:
            headers['Mcp-Session-Id'] = self.session
        req = urllib.request.Request(self.url, json.dumps(payload).encode(), headers, method='POST')
        with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
            body = resp.read().decode('utf-8', 'replace')
            resp_headers = resp.headers
        if not expect_body or not body.strip():
            return None, resp_headers
        if 'text/event-stream' in (resp_headers.get('Content-Type') or ''):
            data = [line[5:].strip() for line in body.splitlines() if line.startswith('data:')]
            body = data[-1] if data else '{}'
        msg = json.loads(body)
        if 'error' in msg:
            raise FusionHarnessError(msg['error'])
        return msg.get('result') or {}, resp_headers

    def list_tools(self) -> list:
        result, _ = self._post({'jsonrpc': '2.0', 'id': self._next(), 'method': 'tools/list',
                                'params': {}})
        return [t.get('name', '') for t in result.get('tools', [])]

    def call_tool(self, name: str, arguments: dict) -> str:
        result, _ = self._post({'jsonrpc': '2.0', 'id': self._next(), 'method': 'tools/call',
                                'params': {'name': name, 'arguments': arguments}})
        text = ''.join(c.get('text', '') for c in result.get('content', []))
        if result.get('isError'):
            raise FusionHarnessError(text)
        return text


# ---------------------------------------------------------------- port auto-detection

def is_fusion_mcp(url: str, timeout: float = 1.5) -> bool:
    """True if `url` answers as Fusion's MCP server (has fusion_mcp_* tools)."""
    try:
        client = Mcp(url, timeout=timeout)
        return any(name.startswith('fusion_mcp_') for name in client.list_tools())
    except (urllib.error.URLError, OSError, ValueError, FusionHarnessError):
        return False


def _fusion_listen_ports() -> list:
    """TCP ports the running Fusion process(es) listen on."""
    ports = []
    try:
        if sys.platform == 'darwin' or sys.platform.startswith('linux'):
            out = subprocess.run(['lsof', '-nP', '-iTCP', '-sTCP:LISTEN'],
                                 capture_output=True, text=True, timeout=10).stdout
            for line in out.splitlines():
                if line.startswith('Autodesk') or 'Fusion' in line.split(' ', 1)[0]:
                    m = re.search(r':(\d+) \(LISTEN\)', line)
                    if m:
                        ports.append(int(m.group(1)))
        elif sys.platform == 'win32':
            tasks = subprocess.run(['tasklist', '/FO', 'CSV', '/NH'],
                                   capture_output=True, text=True, timeout=10).stdout
            pids = {row.split('","')[1] for row in tasks.splitlines()
                    if 'fusion' in row.lower() and '","' in row}
            out = subprocess.run(['netstat', '-ano', '-p', 'tcp'],
                                 capture_output=True, text=True, timeout=10).stdout
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 5 and parts[3] == 'LISTENING' and parts[4] in pids:
                    ports.append(int(parts[1].rsplit(':', 1)[1]))
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        pass
    return sorted(set(ports))


def find_mcp_url(explicit: str = None) -> str:
    """URL of Fusion's MCP server: explicit / $FUSION_MCP_URL, else auto-detected."""
    url = explicit or os.environ.get('FUSION_MCP_URL')
    if url:
        return url
    default = f'http://127.0.0.1:{DEFAULT_PORT}/mcp'
    if is_fusion_mcp(default):
        return default
    ports = _fusion_listen_ports()
    candidates = [f'http://127.0.0.1:{p}/mcp' for p in ports if p != DEFAULT_PORT]
    if candidates:
        # Probe in parallel: Fusion's other ports accept connections but never answer.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=len(candidates)) as pool:
            for candidate, ok in zip(candidates, pool.map(is_fusion_mcp, candidates)):
                if ok:
                    return candidate
    if not ports:
        raise FusionNotFound('Fusion does not seem to be running (no listening Fusion ports found).')
    raise FusionNotFound('Fusion is running but its MCP server did not answer on any of its ports '
                         f'{ports}. Turn on Preferences > General > API > Fusion MCP Server.')


# ---------------------------------------------------------------- Fusion-side prelude

PRELUDE = '''
import contextlib, json, os, sys
import adsk.core, adsk.fusion

app = adsk.core.Application.get()
ui = app.userInterface
STATE = sys.modules.setdefault('_fusion_harness_' + ADDIN_NAME, type(sys)('_fusion_harness'))


def addin():
    """The add-in's Script object (found by name, so any install location works)."""
    for s in app.scripts.itemsByName(ADDIN_NAME):
        if s.isAddIn:
            return s
    raise RuntimeError(ADDIN_NAME + ' add-in is not installed in Fusion')


def mod(name=''):
    """The running add-in's main module, or one of its submodules: mod('store')."""
    suffix = ADDIN_NAME + '_py' + ('.' + name if name else '')
    for key, value in list(sys.modules.items()):
        if key.endswith(suffix):
            return value
    raise RuntimeError(ADDIN_NAME + ' add-in is not loaded (no module *' + suffix + ')')


def design_of(doc):
    return adsk.fusion.Design.cast(doc.products.itemByProductType('DesignProductType'))


def find_open(file_id):
    """Open documents whose DataFile has this lineage id."""
    return [d for d in app.documents if d.dataFile and d.dataFile.id == file_id]


def projects():
    """Data Panel's active project, then the active document's project.
    (activeProject raises while the Data Panel is not inside a project.)"""
    found = []
    try:
        found.append(app.data.activeProject)
    except Exception:
        pass
    try:
        doc = app.activeDocument
        if doc and doc.dataFile:
            found.append(doc.dataFile.parentProject)
    except Exception:
        pass
    unique = {}
    for p in found:
        if p is not None:
            unique.setdefault(p.id, p)
    return list(unique.values())


@contextlib.contextmanager
def stub_method(cls, name):
    """Temporarily replace cls.name with a stub that records its arguments and
    raises, e.g. to prove a dangerous API call is never made. Yields the list
    of recorded calls; the real method is always restored."""
    calls, real = [], getattr(cls, name)

    def stub(self, *args, **kwargs):
        calls.append(args)
        raise RuntimeError(name + ' stubbed out by fusion_harness')

    setattr(cls, name, stub)
    try:
        yield calls
    finally:
        setattr(cls, name, real)
'''

_ACTIVE_IS = '''
def body():
    doc = getattr(STATE, ARGS['attr'], None)
    return {'ok': doc is not None and app.activeDocument == doc}
'''

_RESTART = '''
def body():
    s = addin()
    if s.isRunning:
        s.stop()
    s.run(True)
    return {'running': s.isRunning, 'folder': s.folder}
'''


class Fusion:
    """Runs Python inside Fusion and returns each script's body() result."""

    def __init__(self, url: str = None, addin_name: str = '', prelude: str = ''):
        self.url = find_mcp_url(url)
        self.mcp = Mcp(self.url)
        self.addin_name = addin_name
        self.prelude = PRELUDE + textwrap.dedent(prelude)

    def run(self, body: str, args: dict = None, read_only: bool = False) -> dict:
        """Run a script that defines body() -> dict. read_only=True lets it run
        while a command dialog is open, but any modification raises."""
        script = (f'ADDIN_NAME = {self.addin_name!r}\n' + self.prelude
                  + f'\nARGS = {args or {}!r}\n' + textwrap.dedent(body)
                  + f'\n\ndef run(_context):\n    print({MARK!r} + json.dumps(body()))\n')
        text = self.mcp.call_tool('fusion_mcp_execute', {
            'featureType': 'script', 'object': {'script': script, 'readOnly': read_only}})
        try:
            payload = json.loads(text)
        except ValueError:
            payload = {'success': MARK in text, 'message': text}
        if not payload.get('success'):
            raise FusionHarnessError(payload.get('error') or text)
        message = payload.get('message', '')
        if MARK not in message:
            raise FusionHarnessError('Fusion script returned no result:\n' + message)
        # Output printed before the marker (or lost to an add-in restart) is ignored.
        return json.loads(message.split(MARK, 1)[1].strip().splitlines()[0])

    def undo(self) -> None:
        """Undo the last operation in the ACTIVE document. Prefer undo_in()."""
        self.mcp.call_tool('fusion_mcp_update', {'featureType': 'undo'})

    def undo_in(self, state_attr: str) -> bool:
        """Undo only if STATE.<state_attr> is still the active document, so an
        undo never lands in a design the user switched to. Returns False if skipped."""
        if not self.run(_ACTIVE_IS, {'attr': state_attr}, read_only=True)['ok']:
            return False
        self.undo()
        return True

    def restart_addin(self) -> dict:
        """Stop and start the add-in (it reloads its code if it uses importlib.reload)."""
        return self.run(_RESTART)


# ---------------------------------------------------------------- test helpers

def wait_for(fn, timeout: float, interval: float = 1.0):
    """Call fn() until it returns something truthy or `timeout` seconds pass."""
    deadline = time.time() + timeout
    while True:
        value = fn()
        if value or time.time() >= deadline:
            return value
        time.sleep(interval)


@contextlib.contextmanager
def preserved_file(path: str):
    """Back up `path` (also to disk, in case the test is killed) and restore it,
    or delete it if it did not exist, when the block exits."""
    backup = path + '.harness-backup'
    original = None
    if os.path.exists(path):
        with open(path, 'rb') as f:
            original = f.read()
        with open(backup, 'wb') as f:
            f.write(original)
    try:
        yield original
    finally:
        if original is not None:
            with open(path, 'wb') as f:
                f.write(original)
            os.remove(backup)
        elif os.path.exists(path):
            os.remove(path)


class Results:
    """PASS/FAIL printer and counter."""

    def __init__(self):
        self.passed = 0
        self.failed = 0

    @staticmethod
    def step(title: str) -> None:
        print(f'\n== {title}')

    def check(self, ok: bool, label: str, detail='') -> bool:
        if ok:
            self.passed += 1
            print(f'  PASS  {label}')
        else:
            self.failed += 1
            print(f'  FAIL  {label}' + (f'\n        {detail}' if detail else ''))
        return ok

    @staticmethod
    def note(text: str) -> None:
        print(f'  note  {text}')

    def summary(self) -> int:
        print(f'\n{self.passed} passed, {self.failed} failed')
        return 1 if self.failed else 0


# ---------------------------------------------------------------- CLI

def _claude_cli() -> str:
    found = shutil.which('claude')
    if found:
        return found
    bundled = glob.glob(os.path.expanduser(
        '~/.vscode/extensions/anthropic.claude-code-*/resources/native-binary/claude'
        + ('.exe' if sys.platform == 'win32' else '')))
    if bundled:
        return max(bundled, key=os.path.getmtime)
    raise FusionHarnessError('Claude Code CLI not found (not on PATH or in the VS Code extension).')


def register(url: str, scope: str) -> None:
    claude = _claude_cli()
    subprocess.run([claude, 'mcp', 'remove', 'fusion', '-s', scope],
                   capture_output=True, text=True)
    done = subprocess.run([claude, 'mcp', 'add', '--transport', 'http', '--scope', scope,
                           'fusion', url], capture_output=True, text=True)
    print((done.stdout + done.stderr).strip())
    if done.returncode != 0:
        raise FusionHarnessError('claude mcp add failed')
    print('Reload Claude Code (or start a new session) for the change to take effect.')


def main() -> int:
    parser = argparse.ArgumentParser(description='Fusion MCP helper')
    sub = parser.add_subparsers(dest='cmd', required=True)
    sub.add_parser('url', help='print the Fusion MCP URL')
    reg = sub.add_parser('register', help="point Claude Code's `fusion` MCP server at Fusion")
    reg.add_argument('--scope', default='local', choices=['local', 'project', 'user'],
                     help='local = this folder only (default); user = every folder')
    args = parser.parse_args()
    try:
        url = find_mcp_url()
        if args.cmd == 'url':
            print(url)
        else:
            print(f'Fusion MCP server: {url}')
            register(url, args.scope)
        return 0
    except FusionHarnessError as e:
        print(e, file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
