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
  8. sync folder: switches storage to a temporary folder (with the folder picker
     faked), checks a change written there by "another computer" shows up in the
     menus by itself, stops syncing, and checks different lists are merged
  9. stops the add-in and checks nothing is left behind, then starts it again

Your favorites.json is backed up first and restored at the end, and any
document the test opened is closed WITHOUT saving. Nothing is saved to the cloud.

Usage:
  python3 tools/fusion_smoke_test.py [--linked] [--folder-id URN] [--url URL]
      [--configured FILE --config-target DESIGN]

The Fusion MCP server is found automatically, even if it moved off port 27182
after a crash (override with --url or $FUSION_MCP_URL).

Exit code is 0 when every check passes.
"""

import argparse
import contextlib
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fusion_harness as fh  # noqa: E402  (stdlib-only)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADDIN = 'FavoriteFiles'

# Add-in specific helpers, on top of the harness prelude (app, ui, STATE, mod(),
# addin(), design_of(), find_open(), projects(), stub_method()).
PRELUDE = '''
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
'''


# ---------------------------------------------------------------- Fusion scripts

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

# Runs a sync action with the folder picker and message boxes replaced by a fake
# that "picks" ARGS['folder'] and answers Yes, so nothing modal appears.
SYNC_FLOW = '''
class _Dlg:
    title = ''
    initialDirectory = ''

    def __init__(self, folder):
        self.folder = folder

    def showDialog(self):
        return adsk.core.DialogResults.DialogOK


class _FakeUI:
    def __init__(self, folder):
        self.folder, self.boxes = folder, []

    def createFolderDialog(self):
        return _Dlg(self.folder)

    def messageBox(self, text, *rest):
        self.boxes.append(text)
        return adsk.core.DialogResults.DialogYes


def body():
    actions, store, menu = mod('actions'), mod('store'), mod('menu')
    real_ui, fake = actions.ui, _FakeUI(ARGS.get('folder'))
    actions.ui = fake
    try:
        changed = actions.run(ARGS['action'], None)
    finally:
        actions.ui = real_ui
    menu.rebuild()
    return {'changed': changed, 'boxes': fake.boxes, 'sync': store.sync_folder(),
            'path': store.path(), 'ids': [f['id'] for f in store.load()],
            'trees': dropdown_trees()}
'''

TREES = '''
def body():
    return {'trees': dropdown_trees()}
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


def run_tests(fx: fh.Fusion, store, args, r: fh.Results) -> None:
    r.step('Restart add-in')
    res = fx.restart_addin()
    if not r.check(res['running'], 'add-in is running'):
        return
    res = fx.run(UI_STATE, read_only=True)
    for loc, items in res['trees'].items():
        names = [i if isinstance(i, str) else i['name'] for i in items or []]
        r.check(items is not None and names[:3] == STATIC_TOP,
                f'{loc} dropdown has the Add commands', f'got {names[:4]}')
    r.check(res['defs'] == STATIC_DEFS, 'static command definitions registered',
            f'got {res["defs"]}')

    r.step('Find test data')
    need = 2 if args.linked else 1
    data = fx.run(DISCOVER, {'folder_id': args.folder_id, 'need': need, 'scan_limit': 60},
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
    fx.run(REBUILD)

    r.step('Add favorites')
    res = fx.run(ADD, {'file': file_a['id'], 'folder': folder['id']})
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
        files = sub[5:]  # after the four folder commands and the separator
        r.check(sub[:4] == FOLDER_ITEMS and file_a['name'] in files,
                f'{loc}: folder favorite submenu lists its files', f'got {sub[:6]}')
        r.check(bool(files) and all(isinstance(i, str) for i in files),
                f'{loc}: folder files are plain items (third-level submenus never get clicks)',
                f'got {files[:3]}')

    r.step('Deferred custom event (folder refresh)')
    fx.run(FIRE_REFRESH, {'folder': folder['id']})
    count = fh.wait_for(lambda: fx.run(CHILD_COUNT, {'folder': folder['id']},
                                    read_only=True)['children'], timeout=30)
    r.check(count >= need, 'refresh ran through the custom event and re-cached the folder',
            f'children after 30 s: {count}')

    r.step('Insert into a new unsaved design')
    res = fx.run(INSERT_COPY, {'file': file_a['id']})
    r.check(res['after'] == res['before'] + 1, 'one occurrence inserted',
            f'{res["before"]} -> {res["after"]}; msgs: {res["msgs"]}')
    r.check(res['linked'] is False and any('embedded copy' in m for m in res['msgs']),
            'falls back to an embedded copy with an explanation', f'msgs: {res["msgs"]}')
    if r.check(res['active_is_test_doc'] and fx.undo_in('copy_doc'),
               'test design is still the active document when undoing'):
        res = fx.run(CHECK_COPY_UNDO)
        r.check(res['after_undo'] == 0, 'a single undo removes the insert',
                f'occurrences after undo: {res["after_undo"]}')
        r.check(res['closed'], 'test design closed without saving')

    if args.linked:
        run_linked(fx, files, r)
    else:
        r.step('Open + linked insert')
        r.note('skipped (pass --linked to open a real design and test a linked insert)')

    if args.configured and args.config_target:
        run_configured(fx, args, r)
    else:
        r.step('Configured design')
        r.note('skipped (pass --configured FILE and --config-target DESIGN, '
               'both in the same project)')

    run_sync(fx, store, r)

    r.step('Stop / start leaves nothing behind')
    res = fx.run(TEARDOWN)
    r.check(res['defs_after_stop'] == [], 'no command definitions left after stop',
            f'left: {res["defs_after_stop"]}')
    r.check(all(v is None for v in res['trees_after_stop'].values()),
            'no dropdowns left after stop', f'{res["trees_after_stop"]}')
    r.check(res['running'], 'add-in started again')


def sync_items(res):
    """{location: item names of the Sync submenu} from a script result's trees."""
    out = {}
    for loc, items in res['trees'].items():
        node = find_node(items, 'Sync')
        out[loc] = node['items'] if node else None
    return out


def same_path(a, b) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def run_sync(fx: fh.Fusion, store, r: fh.Results) -> None:
    r.step('Sync folder (temporary folders; settings and favorites restored afterwards)')
    a, b = [{'id': '1'}, {'id': '2'}], [{'id': '2', 'name': 'dup'}, {'id': '3'}]
    merged = store.merge(a, b)
    r.check([f['id'] for f in merged] == ['1', '2', '3'] and merged[1] is a[1],
            'merge keeps existing entries and appends new ones')

    base = tempfile.mkdtemp(prefix='favfiles_sync_test_')
    orig_sync = store.sync_folder()
    remote_entry = {'id': 'urn:favfiles:test:remote', 'type': 'file', 'ext': 'f3d', 'added': 0,
                    'name': 'Remote Test Favorite'}
    try:
        local_ids = [f['id'] for f in store.load()]

        # 1. An empty folder gets this computer's favorites.
        d1 = os.path.join(base, 'empty')
        os.makedirs(d1)
        res = fx.run(SYNC_FLOW, {'action': 'chooseSync', 'folder': d1})
        r.check(res['changed'] and res['sync'] and same_path(res['sync'], d1)
                and same_path(res['path'], os.path.join(d1, store.FILE)),
                'choosing an empty folder switches storage to it', f'got {res["sync"]}, {res["path"]}')
        copied = store.read_file(os.path.join(d1, store.FILE))
        r.check(copied is not None and [f['id'] for f in copied] == local_ids == res['ids'],
                'this computer\'s favorites were copied there', f'{res["ids"]} vs {local_ids}')
        r.check(len(res['boxes']) == 1 and 'sync through' in res['boxes'][0], 'success message shown',
                f'boxes: {res["boxes"]}')
        for loc, items in sync_items(res).items():
            r.check(bool(items) and items[0].startswith('Syncing: ') and items[1:] == [
                'Choose Sync Folder…', 'Stop Syncing', 'Reload Favorites'],
                f'{loc}: Sync submenu while syncing', f'got {items}')

        # 2. An edit arriving from "another computer" shows up without any action here.
        remote = store.read_file(os.path.join(d1, store.FILE)) + [remote_entry]
        store._write_json(os.path.join(d1, store.FILE), remote)

        def shown():
            trees = fx.run(TREES, read_only=True)['trees']
            return all(find_node(items, 'Remote Test Favorite') for items in trees.values())

        r.check(fh.wait_for(shown, timeout=30, interval=2),
                'a change made by another computer appears in the menus on its own')

        # 3. Stop syncing: back to the local file, list kept.
        res = fx.run(SYNC_FLOW, {'action': 'stopSync'})
        r.check(res['changed'] and res['sync'] is None and same_path(res['path'], store.default_path()),
                'stop syncing goes back to the local favorites file', f'got {res["sync"]}, {res["path"]}')
        r.check(remote_entry['id'] in res['ids'], 'favorites kept after stopping')
        for loc, items in sync_items(res).items():
            r.check(bool(items) and items[0].startswith('Not syncing')
                    and 'Stop Syncing' not in items,
                    f'{loc}: Sync submenu when not syncing', f'got {items}')

        # 4. A folder with different favorites: asks, then merges both lists.
        d2 = os.path.join(base, 'other')
        os.makedirs(d2)
        other = {'id': 'urn:favfiles:test:other', 'type': 'file', 'ext': 'f3d', 'added': 0,
                 'name': 'Other Computer Favorite'}
        store._write_json(os.path.join(d2, store.FILE), [other])
        res = fx.run(SYNC_FLOW, {'action': 'chooseSync', 'folder': d2})
        r.check(any('Merge' in box for box in res['boxes']), 'asks before merging different lists',
                f'boxes: {res["boxes"]}')
        r.check(res['ids'][0] == other['id'] and set(res['ids']) == set(local_ids) | {
            other['id'], remote_entry['id']}, 'merged list holds both computers\' favorites',
                f'got {res["ids"]}')
    finally:
        store.set_sync_folder(orig_sync)  # setting only; the favorites file is restored by the caller
        shutil.rmtree(base, ignore_errors=True)
        fx.run(REBUILD)


def run_linked(fx: fh.Fusion, files, r: fh.Results) -> None:
    r.step('Open + linked insert (real design, closed without saving)')
    file_a, target = files[0], files[1]
    print(f'        opening: {target["name"]}')
    res = fx.run(OPEN_TARGET, {'target': target['id']})
    if res['already_open']:
        r.note('skipped: that design is already open in Fusion; close it and rerun')
        return
    count = fh.wait_for(lambda: fx.run(OPEN_COUNT, {'target': target['id']},
                                    read_only=True)['count'], timeout=120, interval=2)
    if not r.check(count == 1, 'Open (deferred event) opened the design', f'open copies: {count}'):
        return
    fx.run(REOPEN_TARGET, {'target': target['id']})
    time.sleep(3)
    count = fx.run(OPEN_COUNT, {'target': target['id']}, read_only=True)['count']
    r.check(count == 1, 'Open again reuses the existing tab', f'open copies: {count}')

    res = fx.run(LINKED_INSERT, {'target': target['id'], 'file': file_a['id']})
    r.check(any("can't be inserted into itself" in m for m in res['self_msgs']),
            'self-insert is blocked', f'msgs: {res["self_msgs"]}')
    r.check(res['after'] == res['before'] + 1 and res['linked'] is True,
            f'linked insert (workspace {res["workspace"]})',
            f'{res["before"]} -> {res["after"]}, linked={res["linked"]}, msgs: {res["msgs"]}')
    if r.check(res['active_is_test_doc'] and fx.undo_in('linked_doc'),
               'opened design is still the active document when undoing'):
        res2 = fx.run(CHECK_LINKED_UNDO)
        r.check(res2['after_undo'] == res['before'], 'a single undo removes the linked insert',
                f'occurrences: {res["before"]} before, {res2["after_undo"]} after undo')
        r.check(res2['closed'], 'design closed without saving')


def run_configured(fx: fh.Fusion, args, r: fh.Results) -> None:
    r.step('Configured design (insert chosen configuration, crash guard)')
    res = fx.run(CONFIG_RESOLVE, {'file': args.configured, 'target': args.config_target,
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

    res_guard = fx.run(CONFIG_GUARD, {'file': cfg['id']})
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
        fx.run(CONFIG_OPEN, {'target': target['id']})
        count = fh.wait_for(lambda: fx.run(OPEN_COUNT, {'target': target['id']},
                                        read_only=True)['count'], timeout=120, interval=2)
        if not r.check(count == 1, 'target design opened'):
            return

    chosen = rows[-1]  # the last row, so a switch away from the default is exercised
    res = fx.run(CONFIG_INSERT, {'target': target['id'], 'file': cfg['id'],
                                      'row': chosen['id']})
    r.check(res['after'] == res['before'] + 1 and res['linked'] is True and not res['msgs'],
            f'linked insert ({res["occ"]})',
            f'{res["before"]} -> {res["after"]}, linked={res["linked"]}, msgs: {res["msgs"]}')
    r.check(res['row'] == chosen['id'], f'inserted as the chosen configuration "{chosen["name"]}"',
            f'got row id {res["row"]}')
    if r.check(res['active_is_test_doc'] and fx.undo_in('config_doc'),
               'target design is still the active document when undoing'):
        fin = fx.run(CONFIG_FINISH)
        r.check(fin['after_undo'] == res['before'],
                'a single undo removes the insert and the configuration switch',
                f'occurrences: {res["before"]} before, {fin["after_undo"]} after undo')
        if fin['closed'] is not None:
            r.check(fin['closed'], 'target design closed without saving')
        else:
            r.check(not fin['modified'], 'target design is unmodified again')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--url', help='Fusion MCP URL (default: $FUSION_MCP_URL, else auto-detected)')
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
        fx = fh.Fusion(args.url, addin_name=ADDIN, prelude=PRELUDE)
    except (fh.FusionHarnessError, OSError) as e:
        print(f'Cannot reach the Fusion MCP server: {e}')
        return 2
    print(f'Fusion MCP server: {fx.url}')

    store = load_store_module()
    r = fh.Results()
    try:
        with contextlib.ExitStack() as stack:
            original = stack.enter_context(fh.preserved_file(store.path()))
            # The local default file is backed up too: the sync checks write to it.
            if not store.same_file(store.default_path(), store.path()):
                stack.enter_context(fh.preserved_file(store.default_path()))
            # Names -> ids from the user's real favorites, so --configured and
            # --config-target can be given by name without searching the cloud.
            args.known_files = {}
            try:
                for fav in json.loads(original or b'[]'):
                    entries = [fav] if fav.get('type') == 'file' else fav.get('children') or []
                    for entry in entries:
                        args.known_files.setdefault(entry['name'], entry['id'])
            except (ValueError, AttributeError, KeyError, TypeError):
                pass
            try:
                run_tests(fx, store, args, r)
            except fh.FusionHarnessError as e:
                r.check(False, 'Fusion script error', str(e).strip()
                        + '\n        (if a command dialog is open in Fusion, close it and rerun)')
        print('\nfavorites.json restored')
    finally:
        try:  # after the restore, so the menus are rebuilt from the real favorites
            closed = fx.run(CLEANUP)['closed']
            if closed:
                print(f'cleanup: closed {len(closed)} leftover test document(s) without saving')
        except Exception as e:  # best effort
            print(f'cleanup warning: {e}')

    return r.summary()


if __name__ == '__main__':
    sys.exit(main())
