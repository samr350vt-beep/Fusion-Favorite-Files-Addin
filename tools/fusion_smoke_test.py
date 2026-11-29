#!/usr/bin/env python3
"""End-to-end smoke test for the Favorite Files add-in, run against a live Fusion.

It talks to Fusion's local MCP server (Preferences > General > API > Fusion MCP
Server), sends small Python scripts into Fusion, and checks the results:

  1. restarts the add-in (picks up code changes) and checks both dropdowns
  2. finds test data in the active project (or uses --folder-id)
  3. adds a file + folder favorite, rejects a duplicate, checks the menu tree
  4. fires the deferred custom event (folder refresh) and waits for it
  5. inserts into a NEW unsaved design -> embedded copy, one undo step
  6. (--linked) opens a real design through the add-in, checks re-open reuses the
     tab, blocks self-insert, does a linked insert, undoes it, closes unsaved
  7. (--configured FILE --config-target DESIGN) lists the file's configurations,
     checks it is never inserted as an embedded copy (with addByInsert stubbed
     out, so a regression can't crash Fusion), inserts it linked into DESIGN as a
     non-default configuration, and checks a single undo removes it
  8. stops the add-in and checks nothing is left behind, then starts it again

Your favorites.json is backed up first and restored at the end, and any
document the test opened is closed WITHOUT saving. Nothing is saved to the cloud.

Usage:
  python3 tools/fusion_smoke_test.py [--linked] [--folder-id URN] [--url URL]
      [--configured FILE --config-target DESIGN]

Exit code is 0 when every check passes.
"""

import argparse
import importlib.util
import json
import os
import sys
import textwrap
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_URL = os.environ.get('FUSION_MCP_URL', 'http://127.0.0.1:27182/mcp')
MARK = '@@SMOKE@@'


# ---------------------------------------------------------------- MCP client

class McpError(Exception):
    pass


class Mcp:
    def __init__(self, url: str):
        self.url = url
        self.session = None
        self._id = 0
        _, headers = self._post({
            'jsonrpc': '2.0', 'id': self._next(), 'method': 'initialize',
            'params': {'protocolVersion': '2025-06-18', 'capabilities': {},
                       'clientInfo': {'name': 'favfiles-smoke-test', 'version': '1'}}})
        self.session = headers.get('Mcp-Session-Id')
        self._post({'jsonrpc': '2.0', 'method': 'notifications/initialized'}, expect_body=False)

    def _next(self) -> int:
        self._id += 1
        return self._id

    def _post(self, payload, expect_body=True, timeout=180):
        headers = {'Content-Type': 'application/json',
                   'Accept': 'application/json, text/event-stream'}
        if self.session:
            headers['Mcp-Session-Id'] = self.session
        req = urllib.request.Request(self.url, json.dumps(payload).encode(), headers, method='POST')
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode('utf-8', 'replace')
            resp_headers = resp.headers
        if not expect_body or not body.strip():
            return None, resp_headers
        if 'text/event-stream' in (resp_headers.get('Content-Type') or ''):
            data = [line[5:].strip() for line in body.splitlines() if line.startswith('data:')]
            body = data[-1] if data else '{}'
        msg = json.loads(body)
        if 'error' in msg:
            raise McpError(msg['error'])
        return msg.get('result') or {}, resp_headers

    def call_tool(self, name: str, arguments: dict) -> str:
        result, _ = self._post({'jsonrpc': '2.0', 'id': self._next(), 'method': 'tools/call',
                                'params': {'name': name, 'arguments': arguments}})
        text = ''.join(c.get('text', '') for c in result.get('content', []))
        if result.get('isError'):
            raise McpError(text)
        return text


# ---------------------------------------------------------------- Fusion-side helpers

PRELUDE = '''
import contextlib, json, os, sys
import adsk.core, adsk.fusion

app = adsk.core.Application.get()
ui = app.userInterface
STATE = sys.modules.setdefault('_favfiles_smoke', type(sys)('_favfiles_smoke'))


def mod(name=''):
    suffix = 'FavoriteFiles_py' + ('.' + name if name else '')
    for key, value in list(sys.modules.items()):
        if key.endswith(suffix):
            return value
    raise RuntimeError('FavoriteFiles add-in is not loaded (no module *' + suffix + ')')


def addin():
    for s in app.scripts.itemsByName('FavoriteFiles'):
        if s.isAddIn:
            return s
    raise RuntimeError('FavoriteFiles add-in is not installed in Fusion')


@contextlib.contextmanager
def quiet(actions):
    """Capture actions._msg text instead of showing modal message boxes."""
    msgs, orig = [], actions._msg
    actions._msg = msgs.append
    try:
        yield msgs
    finally:
        actions._msg = orig


def tree(controls):
    out = []
    for c in controls:
        dd = adsk.core.DropDownControl.cast(c)
        if dd:
            out.append({'name': dd.name, 'items': tree(dd.controls)})
        else:
            cd = getattr(c, 'commandDefinition', None)
            out.append(cd.name if cd else '---')
    return out


def dropdown_trees():
    parents = {'QAT': ui.toolbars.itemById('QAT'),
               'InsertPanel': ui.allToolbarPanels.itemById('InsertPanel')}
    out = {}
    for loc, parent in parents.items():
        dd = parent.controls.itemById('FavFiles_dropdown') if parent else None
        out[loc] = tree(adsk.core.DropDownControl.cast(dd).controls) if dd else None
    return out


def design_of(doc):
    return adsk.fusion.Design.cast(doc.products.itemByProductType('DesignProductType'))


def find_open(file_id):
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
'''


def fusion(mcp: Mcp, body: str, args=None, read_only=False) -> dict:
    """Run `body` (which defines body() -> dict) inside Fusion and return its dict."""
    script = (PRELUDE + f'\nARGS = {args or {}!r}\n' + textwrap.dedent(body)
              + f'\n\ndef run(_context):\n    print({MARK!r} + json.dumps(body()))\n')
    text = mcp.call_tool('fusion_mcp_execute', {
        'featureType': 'script', 'object': {'script': script, 'readOnly': read_only}})
    try:
        payload = json.loads(text)
    except ValueError:
        payload = {'success': MARK in text, 'message': text}
    if not payload.get('success'):
        raise McpError(payload.get('error') or text)
    message = payload.get('message', '')
    if MARK not in message:
        raise McpError('Fusion script returned no result:\n' + message)
    return json.loads(message.split(MARK, 1)[1].strip().splitlines()[0])


ACTIVE_IS = '''
def body():
    doc = getattr(STATE, ARGS['attr'], None)
    return {'ok': doc is not None and app.activeDocument == doc}
'''


def undo_in(mcp: Mcp, state_attr: str) -> bool:
    """Undo in the test document only. Re-checks the active document right before
    undoing, so an undo never lands in a design the user switched to."""
    if not fusion(mcp, ACTIVE_IS, {'attr': state_attr}, read_only=True)['ok']:
        return False
    mcp.call_tool('fusion_mcp_update', {'featureType': 'undo'})
    return True


def wait_for(fn, timeout: float, interval: float = 1.0):
    deadline = time.time() + timeout
    while True:
        value = fn()
        if value or time.time() >= deadline:
            return value
        time.sleep(interval)


# ---------------------------------------------------------------- Fusion scripts

RESTART = '''
def body():
    s = addin()
    if s.isRunning:
        s.stop()
    s.run(True)
    return {'running': s.isRunning}
'''

UI_STATE = '''
def body():
    return {'trees': dropdown_trees(),
            'defs': sorted(d.id for d in ui.commandDefinitions
                           if d.id.startswith('FavFiles_') and not d.id.startswith('FavFiles_dyn_'))}
'''

DISCOVER = '''
def body():
    if ARGS.get('folder_id'):
        folder = app.data.findFolderById(ARGS['folder_id'])
        if folder is None:
            raise RuntimeError('Folder not found: ' + ARGS['folder_id'])
        candidates = [folder]
    else:
        candidates = []
        for project in projects():
            root = project.rootFolder
            candidates += [root] + list(root.dataFolders)[:ARGS['scan_limit']]
    names = sorted({c.parentProject.name for c in candidates})
    for folder in candidates:
        if not ARGS.get('folder_id') and folder.dataFiles.count > 15:
            continue
        f3d = [f for f in folder.dataFiles if (f.fileExtension or '').lower() == 'f3d']
        if len(f3d) >= ARGS['need']:
            return {'folder': {'id': folder.id, 'name': folder.name},
                    'project': folder.parentProject.name,
                    'files': [{'id': f.id, 'name': f.name} for f in f3d[:ARGS['need']]]}
    return {'folder': None, 'project': ', '.join(names) or '(no active project or saved document)'}
'''

REBUILD = '''
def body():
    mod('menu').rebuild()
    return {'ok': True}
'''

ADD = '''
def body():
    actions, store, menu = mod('actions'), mod('store'), mod('menu')
    with quiet(actions) as msgs:
        r = {'addFile': actions.run('addFileById', ARGS['file']),
             'dupFile': actions.run('addFileById', ARGS['file']),
             'addFolder': actions.run('addFolderById', ARGS['folder'])}
    menu.rebuild()
    r['msgs'] = msgs
    r['favs'] = [{'id': f['id'], 'type': f['type'], 'children': len(f.get('children') or [])}
                 for f in store.load()]
    r['trees'] = dropdown_trees()
    return r
'''

FIRE_REFRESH = '''
def body():
    mod('store').update(ARGS['folder'], children=[])
    app.fireCustomEvent('FavFiles_deferredAction',
                        json.dumps({'action': 'refresh', 'arg': ARGS['folder']}))
    return {'ok': True}
'''

CHILD_COUNT = '''
def body():
    fav = mod('store').get(ARGS['folder']) or {}
    return {'children': len(fav.get('children') or [])}
'''

INSERT_COPY = '''
def body():
    actions = mod('actions')
    doc = app.documents.add(adsk.core.DocumentTypes.FusionDesignDocumentType)
    STATE.copy_doc = doc
    design = design_of(doc)
    before = design.rootComponent.occurrences.count
    with quiet(actions) as msgs:
        actions.insert(ARGS['file'])
    occs = design.rootComponent.occurrences
    last = occs.item(occs.count - 1) if occs.count else None
    return {'before': before, 'after': occs.count, 'msgs': msgs,
            'linked': last.isReferencedComponent if last else None,
            'active_is_test_doc': app.activeDocument == doc}
'''

CHECK_COPY_UNDO = '''
def body():
    doc = STATE.copy_doc
    count = design_of(doc).rootComponent.occurrences.count
    closed = doc.close(False)
    STATE.copy_doc = None
    return {'after_undo': count, 'closed': closed}
'''

OPEN_TARGET = '''
def body():
    if find_open(ARGS['target']):
        return {'already_open': True}
    STATE.linked_target = ARGS['target']
    app.fireCustomEvent('FavFiles_deferredAction',
                        json.dumps({'action': 'open', 'arg': ARGS['target']}))
    return {'already_open': False}
'''

OPEN_COUNT = '''
def body():
    return {'count': len(find_open(ARGS['target']))}
'''

REOPEN_TARGET = '''
def body():
    app.fireCustomEvent('FavFiles_deferredAction',
                        json.dumps({'action': 'open', 'arg': ARGS['target']}))
    return {'ok': True}
'''

LINKED_INSERT = '''
def body():
    actions = mod('actions')
    doc = find_open(ARGS['target'])[0]
    STATE.linked_doc = doc
    doc.activate()
    design = design_of(doc)
    before = design.rootComponent.occurrences.count
    with quiet(actions) as self_msgs:
        actions.insert(ARGS['target'])
    with quiet(actions) as msgs:
        actions.insert(ARGS['file'])
    occs = design.rootComponent.occurrences
    last = occs.item(occs.count - 1) if occs.count else None
    return {'before': before, 'after': occs.count, 'self_msgs': self_msgs, 'msgs': msgs,
            'linked': last.isReferencedComponent if last else None,
            'workspace': ui.activeWorkspace.id if ui.activeWorkspace else None,
            'active_is_test_doc': app.activeDocument == doc}
'''

CHECK_LINKED_UNDO = '''
def body():
    doc = STATE.linked_doc
    count = design_of(doc).rootComponent.occurrences.count
    closed = doc.close(False)
    STATE.linked_doc = None
    STATE.linked_target = None
    return {'after_undo': count, 'closed': closed}
'''

CONFIG_RESOLVE = '''
def resolve(spec):
    """A lineage URN; else a name matched against the user's saved favorites
    (including cached folder contents); else a breadth-first search, up to 3
    folder levels deep, of the active project / active document's project."""
    if spec.startswith('urn:'):
        return app.data.findFileById(spec)
    if spec in ARGS['known']:
        return app.data.findFileById(ARGS['known'][spec])
    for project in projects():
        queue, visited = [(project.rootFolder, 0)], 0
        while queue and visited < ARGS['scan_limit']:
            folder, depth = queue.pop(0)
            visited += 1
            for f in folder.dataFiles:
                if f.name == spec:
                    return f
            if depth < 3:
                queue += [(sub, depth + 1) for sub in folder.dataFolders]
    return None


def body():
    actions = mod('actions')
    out = {}
    for key in ('file', 'target'):
        f = resolve(ARGS[key])
        out[key] = f and {'id': f.id, 'name': f.name, 'ext': (f.fileExtension or '').lower(),
                          'project': f.parentProject.id, 'projectName': f.parentProject.name,
                          'configured': actions._is_configured(f)}
    if out['file']:
        out['rows'] = actions.configurations(out['file']['id'])
    if out['target']:
        docs = find_open(out['target']['id'])
        out['target_open'] = bool(docs)
        out['target_modified'] = bool(docs) and docs[0].isModified
    return out
'''

CONFIG_OPEN = '''
def body():
    STATE.config_opened = True
    STATE.config_target = ARGS['target']
    app.fireCustomEvent('FavFiles_deferredAction',
                        json.dumps({'action': 'open', 'arg': ARGS['target']}))
    return {'ok': True}
'''

CONFIG_INSERT = '''
def body():
    actions = mod('actions')
    doc = find_open(ARGS['target'])[0]
    STATE.config_doc = doc
    doc.activate()
    design = design_of(doc)
    before = design.rootComponent.occurrences.count
    with quiet(actions) as msgs:
        actions.insert(ARGS['file'], ARGS['row'])
    occs = design.rootComponent.occurrences
    last = occs.item(occs.count - 1) if occs.count > before else None
    row = None
    try:
        row = last.configurationRow.id if last is not None and last.configurationRow else None
    except Exception:
        pass
    return {'before': before, 'after': occs.count, 'msgs': msgs, 'row': row,
            'occ': last.name if last is not None else None,
            'linked': last.isReferencedComponent if last is not None else None,
            'active_is_test_doc': app.activeDocument == doc}
'''

CONFIG_FINISH = '''
def body():
    doc = STATE.config_doc
    count = design_of(doc).rootComponent.occurrences.count
    modified = doc.isModified
    closed = None
    if getattr(STATE, 'config_opened', False):
        closed = doc.close(False)
        STATE.config_opened = False
        STATE.config_target = None
    STATE.config_doc = None
    return {'after_undo': count, 'modified': modified, 'closed': closed}
'''

# Inserting a configured design as an embedded copy crashed Fusion, so the guard
# is checked with Occurrences.addByInsert stubbed out: a regression shows up as a
# recorded call (test failure) instead of a real insert (possible crash).
CONFIG_GUARD = '''
def body():
    actions = mod('actions')
    calls = []
    real = adsk.fusion.Occurrences.addByInsert

    def stub(self, data_file, transform, is_referenced):
        calls.append(bool(is_referenced))
        raise RuntimeError('addByInsert stubbed out by the smoke test')

    doc = app.documents.add(adsk.core.DocumentTypes.FusionDesignDocumentType)
    STATE.copy_doc = doc
    adsk.fusion.Occurrences.addByInsert = stub
    msgs = []
    try:
        # Prove the stub intercepts calls made the way actions.insert makes them.
        try:
            design_of(doc).rootComponent.occurrences.addByInsert(None, None, True)
        except RuntimeError:
            pass
        stub_works, calls[:] = calls == [True], []
        if stub_works:
            with quiet(actions) as msgs:
                actions.insert(ARGS['file'])
    finally:
        adsk.fusion.Occurrences.addByInsert = real
        closed = doc.close(False)
        STATE.copy_doc = None
    return {'stub_works': stub_works, 'calls': calls, 'msgs': msgs, 'closed': closed,
            'restored': adsk.fusion.Occurrences.addByInsert is real}
'''

TEARDOWN = '''
def body():
    s = addin()
    s.stop()
    defs = [d.id for d in ui.commandDefinitions if d.id.startswith('FavFiles_')]
    trees = dropdown_trees()
    s.run(True)
    return {'defs_after_stop': defs, 'trees_after_stop': trees, 'running': s.isRunning}
'''

CLEANUP = '''
def body():
    closed = []
    for name in ('copy_doc', 'linked_doc'):
        doc = getattr(STATE, name, None)
        setattr(STATE, name, None)
        if doc is not None:
            try:
                closed.append(doc.close(False))
            except Exception:
                pass
    # Targets the test opened itself (never documents the user already had open).
    targets = [getattr(STATE, 'linked_target', None)]
    if getattr(STATE, 'config_opened', False):
        targets.append(getattr(STATE, 'config_target', None))
    STATE.linked_target = STATE.config_target = STATE.config_doc = None
    STATE.config_opened = False
    for target in filter(None, targets):
        for doc in find_open(target):
            try:
                closed.append(doc.close(False))
            except Exception:
                pass
    try:
        mod('menu').rebuild()
    except Exception:
        pass
    return {'closed': closed}
'''


# ---------------------------------------------------------------- test runner

class Results:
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


def find_node(items, name):
    return next((i for i in items or [] if isinstance(i, dict) and i.get('name') == name), None)


FILE_ITEMS = ['Open', 'Insert into Current Design', 'Remove from Favorites']
FOLDER_ITEMS = ['Open from Folder…', 'Insert from Folder…', 'Refresh Folder Contents',
                'Remove from Favorites']
STATIC_TOP = ['Add Favorite File…', 'Add Favorite Folder…', 'Add Current Design']
STATIC_DEFS = sorted(['FavFiles_addFile', 'FavFiles_addFolder', 'FavFiles_addCurrent',
                      'FavFiles_insertPending', 'FavFiles_ctxAddDesign', 'FavFiles_ctxAddFolder',
                      'FavFiles_ctxAddRef', 'FavFiles_ctxAddRefFolder', 'FavFiles_dropdown'])


def load_store_module():
    spec = importlib.util.spec_from_file_location(
        'favfiles_store', os.path.join(ROOT, 'FavoriteFiles', 'store.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_tests(mcp: Mcp, store, args, r: Results) -> None:
    r.step('Restart add-in')
    res = fusion(mcp, RESTART)
    if not r.check(res['running'], 'add-in is running'):
        return
    res = fusion(mcp, UI_STATE, read_only=True)
    for loc, items in res['trees'].items():
        names = [i if isinstance(i, str) else i['name'] for i in items or []]
        r.check(items is not None and names[:3] == STATIC_TOP,
                f'{loc} dropdown has the Add commands', f'got {names[:4]}')
    r.check(res['defs'] == STATIC_DEFS, 'static command definitions registered',
            f'got {res["defs"]}')

    r.step('Find test data')
    need = 2 if args.linked else 1
    data = fusion(mcp, DISCOVER, {'folder_id': args.folder_id, 'need': need, 'scan_limit': 60},
                  read_only=True)
    if not r.check(data['folder'] is not None,
                   f'folder with >= {need} .f3d file(s) in project "{data["project"]}"',
                   'pass --folder-id URN of a small folder containing Fusion designs'):
        return
    folder, files = data['folder'], data['files']
    file_a = files[0]
    print(f'        folder: {folder["name"]}\n        file:   {file_a["name"]}')

    # Start from an empty favorites list (the real one is restored afterwards).
    store.save([])
    fusion(mcp, REBUILD)

    r.step('Add favorites')
    res = fusion(mcp, ADD, {'file': file_a['id'], 'folder': folder['id']})
    r.check(res['addFile'] is True, 'add file favorite')
    r.check(res['dupFile'] is False and any('already a favorite' in m for m in res['msgs']),
            'duplicate is rejected with a message', f'msgs: {res["msgs"]}')
    r.check(res['addFolder'] is True, 'add folder favorite')
    folder_fav = next((f for f in res['favs'] if f['id'] == folder['id']), {})
    r.check(folder_fav.get('children', 0) >= need, 'folder contents cached',
            f'children: {folder_fav.get("children")}')
    for loc, items in res['trees'].items():
        file_node = find_node(items, file_a['name'])
        r.check(file_node is not None and file_node['items'] == FILE_ITEMS,
                f'{loc}: file favorite submenu', f'got {file_node}')
        folder_node = find_node(items, folder['name'])
        sub = folder_node['items'] if folder_node else []
        r.check(sub[:4] == FOLDER_ITEMS and find_node(sub, file_a['name']) is not None,
                f'{loc}: folder favorite submenu lists its files', f'got {sub[:6]}')

    r.step('Deferred custom event (folder refresh)')
    fusion(mcp, FIRE_REFRESH, {'folder': folder['id']})
    count = wait_for(lambda: fusion(mcp, CHILD_COUNT, {'folder': folder['id']},
                                    read_only=True)['children'], timeout=30)
    r.check(count >= need, 'refresh ran through the custom event and re-cached the folder',
            f'children after 30 s: {count}')

    r.step('Insert into a new unsaved design')
    res = fusion(mcp, INSERT_COPY, {'file': file_a['id']})
    r.check(res['after'] == res['before'] + 1, 'one occurrence inserted',
            f'{res["before"]} -> {res["after"]}; msgs: {res["msgs"]}')
    r.check(res['linked'] is False and any('embedded copy' in m for m in res['msgs']),
            'falls back to an embedded copy with an explanation', f'msgs: {res["msgs"]}')
    if r.check(res['active_is_test_doc'] and undo_in(mcp, 'copy_doc'),
               'test design is still the active document when undoing'):
        res = fusion(mcp, CHECK_COPY_UNDO)
        r.check(res['after_undo'] == 0, 'a single undo removes the insert',
                f'occurrences after undo: {res["after_undo"]}')
        r.check(res['closed'], 'test design closed without saving')

    if args.linked:
        run_linked(mcp, files, r)
    else:
        r.step('Open + linked insert')
        r.note('skipped (pass --linked to open a real design and test a linked insert)')

    if args.configured and args.config_target:
        run_configured(mcp, args, r)
    else:
        r.step('Configured design')
        r.note('skipped (pass --configured FILE and --config-target DESIGN, '
               'both in the same project)')

    r.step('Stop / start leaves nothing behind')
    res = fusion(mcp, TEARDOWN)
    r.check(res['defs_after_stop'] == [], 'no command definitions left after stop',
            f'left: {res["defs_after_stop"]}')
    r.check(all(v is None for v in res['trees_after_stop'].values()),
            'no dropdowns left after stop', f'{res["trees_after_stop"]}')
    r.check(res['running'], 'add-in started again')


def run_linked(mcp: Mcp, files, r: Results) -> None:
    r.step('Open + linked insert (real design, closed without saving)')
    file_a, target = files[0], files[1]
    print(f'        opening: {target["name"]}')
    res = fusion(mcp, OPEN_TARGET, {'target': target['id']})
    if res['already_open']:
        r.note('skipped: that design is already open in Fusion; close it and rerun')
        return
    count = wait_for(lambda: fusion(mcp, OPEN_COUNT, {'target': target['id']},
                                    read_only=True)['count'], timeout=120, interval=2)
    if not r.check(count == 1, 'Open (deferred event) opened the design', f'open copies: {count}'):
        return
    fusion(mcp, REOPEN_TARGET, {'target': target['id']})
    time.sleep(3)
    count = fusion(mcp, OPEN_COUNT, {'target': target['id']}, read_only=True)['count']
    r.check(count == 1, 'Open again reuses the existing tab', f'open copies: {count}')

    res = fusion(mcp, LINKED_INSERT, {'target': target['id'], 'file': file_a['id']})
    r.check(any("can't be inserted into itself" in m for m in res['self_msgs']),
            'self-insert is blocked', f'msgs: {res["self_msgs"]}')
    r.check(res['after'] == res['before'] + 1 and res['linked'] is True,
            f'linked insert (workspace {res["workspace"]})',
            f'{res["before"]} -> {res["after"]}, linked={res["linked"]}, msgs: {res["msgs"]}')
    if r.check(res['active_is_test_doc'] and undo_in(mcp, 'linked_doc'),
               'opened design is still the active document when undoing'):
        res2 = fusion(mcp, CHECK_LINKED_UNDO)
        r.check(res2['after_undo'] == res['before'], 'a single undo removes the linked insert',
                f'occurrences: {res["before"]} before, {res2["after_undo"]} after undo')
        r.check(res2['closed'], 'design closed without saving')


def run_configured(mcp: Mcp, args, r: Results) -> None:
    r.step('Configured design (insert chosen configuration, crash guard)')
    res = fusion(mcp, CONFIG_RESOLVE, {'file': args.configured, 'target': args.config_target,
                                       'known': args.known_files, 'scan_limit': 150},
                 read_only=True)
    cfg, target = res['file'], res['target']
    if not r.check(cfg is not None, f'found configured file "{args.configured}"'):
        return
    if not r.check(target is not None, f'found target design "{args.config_target}"'):
        return
    print(f'        file:   {cfg["name"]}  ({cfg["id"]})\n'
          f'        target: {target["name"]}  ({target["id"]})')
    if not r.check(cfg['configured'], 'file is a configured design'):
        return
    if not r.check(cfg['project'] == target['project'] and target['ext'] == 'f3d'
                   and target['id'] != cfg['id'],
                   'target is another Fusion design in the same project',
                   f'file project "{cfg["projectName"]}", target project "{target["projectName"]}"'):
        return
    rows = res['rows']
    r.check(len(rows) >= 1, f'configurations listed without opening the file: '
            f'{", ".join(row["name"] for row in rows)}')
    if not rows:
        return

    res_guard = fusion(mcp, CONFIG_GUARD, {'file': cfg['id']})
    r.check(res_guard['restored'], 'addByInsert restored after stubbing')
    if r.check(res_guard['stub_works'], 'addByInsert stub intercepts calls (guard check is safe)'):
        r.check(res_guard['calls'] == [] and any('configured design' in m for m in res_guard['msgs']),
                'never inserts a configured design as an embedded copy (unsaved target refused)',
                f'addByInsert calls: {res_guard["calls"]}; msgs: {res_guard["msgs"]}')

    if res['target_open']:
        if res['target_modified']:
            r.note('skipped insert: the target design is open with unsaved changes')
            return
        r.note('target design is already open; it will be undone but left open')
    else:
        fusion(mcp, CONFIG_OPEN, {'target': target['id']})
        count = wait_for(lambda: fusion(mcp, OPEN_COUNT, {'target': target['id']},
                                        read_only=True)['count'], timeout=120, interval=2)
        if not r.check(count == 1, 'target design opened'):
            return

    chosen = rows[-1]  # the last row, so a switch away from the default is exercised
    res = fusion(mcp, CONFIG_INSERT, {'target': target['id'], 'file': cfg['id'],
                                      'row': chosen['id']})
    r.check(res['after'] == res['before'] + 1 and res['linked'] is True and not res['msgs'],
            f'linked insert ({res["occ"]})',
            f'{res["before"]} -> {res["after"]}, linked={res["linked"]}, msgs: {res["msgs"]}')
    r.check(res['row'] == chosen['id'], f'inserted as the chosen configuration "{chosen["name"]}"',
            f'got row id {res["row"]}')
    if r.check(res['active_is_test_doc'] and undo_in(mcp, 'config_doc'),
               'target design is still the active document when undoing'):
        fin = fusion(mcp, CONFIG_FINISH)
        r.check(fin['after_undo'] == res['before'],
                'a single undo removes the insert and the configuration switch',
                f'occurrences: {res["before"]} before, {fin["after_undo"]} after undo')
        if fin['closed'] is not None:
            r.check(fin['closed'], 'target design closed without saving')
        else:
            r.check(not fin['modified'], 'target design is unmodified again')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--url', default=DEFAULT_URL, help=f'Fusion MCP URL (default {DEFAULT_URL})')
    parser.add_argument('--folder-id', help='DataFolder id (urn) to use for test data')
    parser.add_argument('--linked', action='store_true',
                        help='also open a real design and test open + linked insert')
    parser.add_argument('--configured', metavar='FILE',
                        help='configured design (name or lineage URN) for the configuration check')
    parser.add_argument('--config-target', metavar='DESIGN',
                        help='saved design in the same project to insert the configured file into '
                             '(opened and closed unsaved; if already open it is only undone)')
    args = parser.parse_args()

    try:
        mcp = Mcp(args.url)
    except (urllib.error.URLError, OSError) as e:
        print(f'Cannot reach the Fusion MCP server at {args.url}: {e}\n'
              'Is Fusion running with Preferences > General > API > Fusion MCP Server enabled?')
        return 2

    store = load_store_module()
    backup_path = store.PATH + '.smoke-backup'
    had_file = os.path.exists(store.PATH)
    original = open(store.PATH, 'rb').read() if had_file else None
    if had_file:
        with open(backup_path, 'wb') as f:  # survives a hard kill of this script
            f.write(original)

    # Names -> ids from the user's real favorites, so --configured/--config-target
    # can be given by name without searching the cloud.
    args.known_files = {}
    try:
        for fav in json.loads(original or b'[]'):
            entries = [fav] if fav.get('type') == 'file' else fav.get('children') or []
            for entry in entries:
                args.known_files.setdefault(entry['name'], entry['id'])
    except (ValueError, AttributeError, KeyError, TypeError):
        pass

    r = Results()
    try:
        run_tests(mcp, store, args, r)
    except McpError as e:
        r.check(False, 'Fusion script error', str(e).strip()
                + '\n        (if a command dialog is open in Fusion, close it and rerun)')
    finally:
        if had_file:
            with open(store.PATH, 'wb') as f:
                f.write(original)
            os.remove(backup_path)
        elif os.path.exists(store.PATH):
            os.remove(store.PATH)
        try:
            closed = fusion(mcp, CLEANUP)['closed']
            if closed:
                print(f'\ncleanup: closed {len(closed)} leftover test document(s) without saving')
        except Exception as e:  # best effort
            print(f'\ncleanup warning: {e}')
        print('favorites.json restored')

    print(f'\n{r.passed} passed, {r.failed} failed')
    return 1 if r.failed else 0


if __name__ == '__main__':
    sys.exit(main())
