"""Operations behind every Favorite Files command.

`run(action, arg)` is the single entry point used by the deferred (custom
event) dispatcher; it returns True when the favorites list changed so the
caller can rebuild the menus. `insert()` is called directly from a command's
execute handler so the insert is a single undo step.
"""

import os
import time

import adsk.core
import adsk.fusion

from . import store

app = adsk.core.Application.get()
ui = app.userInterface

TITLE = 'Favorite Files'
OPEN_FILTER = 'f3d;f2d;f2t;fbrd;fsch;flbr;fprj;prt;par;sldprt;sldasm;ipt;iam;stp;ste;step'
INSERTABLE_EXTS = {'f3d'}

# Set by browse-to-insert; consumed by the hidden "insertPending" command.
pending_insert_id = None


def _msg(text: str) -> None:
    ui.messageBox(text, TITLE)


def log(text: str) -> None:
    try:
        app.log(f'[{TITLE}] {text}')
    except Exception:
        pass


def is_insertable(ext: str) -> bool:
    return (ext or '').lower() in INSERTABLE_EXTS


# ---------------------------------------------------------------- lookups

def _find_file(file_id: str, quiet: bool = False):
    df = None
    try:
        df = app.data.findFileById(file_id)
    except Exception:
        df = None
    if df is None and not quiet:
        hub = app.data.activeHub.name if app.data.activeHub else 'unknown'
        _msg("Couldn't find this file. It may have been deleted or moved to a "
             f"different hub (active hub: {hub}).\n\n"
             'You can remove it from the favorite\'s submenu.')
    if df is not None:
        try:
            df = df.latestVersion or df
        except Exception:
            pass
    return df


def _find_folder(folder_id: str, quiet: bool = False):
    folder = None
    try:
        folder = app.data.findFolderById(folder_id)
    except Exception:
        folder = None
    if folder is None and not quiet:
        _msg("Couldn't find this folder. It may have been deleted or is in a different hub.")
    return folder


# ---------------------------------------------------------------- entries

def _project_fields(project) -> dict:
    fields = {'projectName': '', 'projectId': '', 'hubId': ''}
    try:
        fields['projectName'] = project.name
        fields['projectId'] = project.id
        fields['hubId'] = project.parentHub.id
    except Exception:
        pass
    return fields


def _file_entry(df) -> dict:
    entry = {'id': df.id, 'type': 'file', 'name': df.name,
             'ext': (df.fileExtension or '').lower(), 'added': time.time()}
    entry.update(_project_fields(df.parentProject))
    return entry


def _list_children(folder) -> list:
    children = []
    for f in folder.dataFiles:
        children.append({'id': f.id, 'name': f.name, 'ext': (f.fileExtension or '').lower()})
    children.sort(key=lambda c: c['name'].lower())
    return children


def _folder_entry(folder) -> dict:
    entry = {'id': folder.id, 'type': 'folder', 'name': folder.name,
             'added': time.time(), 'children': _list_children(folder)}
    entry.update(_project_fields(folder.parentProject))
    return entry


def _add_file(df) -> bool:
    if not store.add(_file_entry(df)):
        _msg(f'"{df.name}" is already a favorite.')
        return False
    log(f'Added file favorite: {df.name}')
    return True


def _add_folder(folder) -> bool:
    if store.get(folder.id):
        _msg(f'Folder "{folder.name}" is already a favorite.')
        return False
    store.add(_folder_entry(folder))
    log(f'Added folder favorite: {folder.name}')
    return True


# ---------------------------------------------------------------- adding

def add_file_via_dialog() -> bool:
    dlg = ui.createCloudFileDialog()
    dlg.title = 'Add Favorite File(s)'
    dlg.isMultiSelectEnabled = True
    dlg.filter = OPEN_FILTER
    if dlg.showOpen() != adsk.core.DialogResults.DialogOK:
        return False
    changed = False
    existing = []
    for df in dlg.dataFiles:
        if store.add(_file_entry(df)):
            changed = True
        else:
            existing.append(df.name)
    if existing:
        _msg('Already in favorites:\n' + '\n'.join(existing))
    return changed


def add_folder_via_dialog() -> bool:
    dlg = ui.createCloudFolderDialog()
    dlg.title = 'Add Favorite Folder'
    if dlg.showDialog() != adsk.core.DialogResults.DialogOK:
        return False
    folder = dlg.dataFolder
    return _add_folder(folder) if folder else False


def _current_data_file():
    doc = app.activeDocument
    df = doc.dataFile if doc else None
    if df is None:
        _msg('Save this design first, then add it to favorites.')
    return df


def add_current_design() -> bool:
    df = _current_data_file()
    return _add_file(df) if df else False


def add_current_folder() -> bool:
    df = _current_data_file()
    return _add_folder(df.parentFolder) if df else False


def add_file_by_id(file_id: str) -> bool:
    df = _find_file(file_id)
    return _add_file(df) if df else False


def add_folder_by_id(folder_id: str) -> bool:
    folder = _find_folder(folder_id)
    return _add_folder(folder) if folder else False


# ---------------------------------------------------------------- managing

def remove(fav_id: str) -> bool:
    fav = store.get(fav_id)
    if not fav:
        return False
    res = ui.messageBox(f'Remove "{fav["name"]}" from favorites?', TITLE,
                        adsk.core.MessageBoxButtonTypes.YesNoButtonType,
                        adsk.core.MessageBoxIconTypes.QuestionIconType)
    if res != adsk.core.DialogResults.DialogYes:
        return False
    return store.remove(fav_id)


def refresh_folder(folder_id: str) -> bool:
    folder = _find_folder(folder_id)
    if not folder:
        return False
    store.update(folder_id, name=folder.name, children=_list_children(folder))
    log(f'Refreshed folder: {folder.name}')
    return True


# ---------------------------------------------------------------- syncing

def _count(n: int) -> str:
    return f'{n} favorite{"" if n == 1 else "s"}'


def _ids(favs: list) -> set:
    return {f.get('id') for f in favs}


def _same_folder(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def choose_sync_folder() -> bool:
    """Store favorites in a folder that a sync client (OneDrive, Dropbox, ...) shares.

    Nothing is lost: favorites already in the folder and favorites on this
    computer are merged, and this computer's old local file is left untouched.
    """
    current = store.sync_folder()
    dlg = ui.createFolderDialog()
    dlg.title = 'Choose Sync Folder (for example a folder in OneDrive or Dropbox)'
    if current and os.path.isdir(current):
        dlg.initialDirectory = current
    if dlg.showDialog() != adsk.core.DialogResults.DialogOK:
        return False
    folder = os.path.normpath(dlg.folder)
    if current and _same_folder(current, folder):
        _msg('Favorites already sync through this folder.')
        return False

    try:
        local = store.load()
        remote = store.read_file(os.path.join(folder, store.FILE))
    except (OSError, ValueError) as e:
        _msg(f"Couldn't read the favorites in that folder:\n{e}\n\nNothing was changed.")
        return False

    if remote is None:
        merged, detail = local, f'Copied your {_count(len(local))} there.'
    else:
        merged = store.merge(remote, local)
        detail = f'The folder now holds {_count(len(merged))}.'
        if _ids(local) - _ids(remote) and _ids(remote) - _ids(local):
            res = ui.messageBox(
                f'That folder already has {_count(len(remote))}, and this computer has '
                f'{_count(len(local))}.\n\nMerge them into one list ({_count(len(merged))})?\n\n'
                "This computer's current list is kept as a backup in its own folder.",
                TITLE, adsk.core.MessageBoxButtonTypes.YesNoButtonType,
                adsk.core.MessageBoxIconTypes.QuestionIconType)
            if res != adsk.core.DialogResults.DialogYes:
                return False
    try:
        store.set_sync_folder(folder, merged)
    except OSError as e:
        _msg(f"Couldn't write to that folder:\n{e}\n\nNothing was changed.")
        return False
    log(f'Syncing favorites through {folder}')
    _msg(f'Favorites now sync through:\n{folder}\n\n{detail}\n\n'
         'Choose the same folder on your other computers. Changes made elsewhere '
         'show up here within a few seconds.')
    return True


def stop_sync() -> bool:
    """Go back to a local-only favorites file, keeping the current list."""
    current = store.sync_folder()
    if not current:
        _msg('Favorites are not syncing.')
        return False
    res = ui.messageBox(
        f'Stop syncing favorites through:\n{current}\n\n'
        'This computer keeps a local copy of the current list. The shared file stays '
        'in the folder for your other computers.',
        TITLE, adsk.core.MessageBoxButtonTypes.YesNoButtonType,
        adsk.core.MessageBoxIconTypes.QuestionIconType)
    if res != adsk.core.DialogResults.DialogYes:
        return False
    try:
        store.set_sync_folder(None, store.load())
    except OSError as e:
        _msg(f"Couldn't stop syncing:\n{e}\n\nNothing was changed.")
        return False
    log('Stopped syncing favorites')
    return True


# ---------------------------------------------------------------- open / insert

def open_file(file_id: str) -> bool:
    df = _find_file(file_id)
    if not df:
        return False
    for doc in app.documents:
        try:
            if doc.dataFile and doc.dataFile.id == df.id:
                doc.activate()
                return False
        except Exception:
            continue
    app.documents.open(df, True)
    return False


def _active_design():
    """The active document's Design, even when another workspace (e.g. Manufacture) is active."""
    design = adsk.fusion.Design.cast(app.activeProduct)
    if design:
        return design
    doc = app.activeDocument
    if not doc:
        return None
    try:
        return adsk.fusion.Design.cast(doc.products.itemByProductType('DesignProductType'))
    except Exception:
        return None


def _is_configured(df) -> bool:
    try:
        return bool(df.isConfiguredDesign)
    except Exception:
        return False


def configurations(file_id: str) -> list:
    """[{'id', 'name'}] for a configured design, [] otherwise.

    Reads the configuration table without opening the file (~1 s). The table's
    activeRow can't be read this way, so callers default to the first row.
    """
    df = _find_file(file_id, quiet=True)
    if df is None or not _is_configured(df):
        return []
    try:
        table = adsk.fusion.ConfigurationTopTable.cast(df.configurationTable)
        rows = []
        for row in table.rows:
            try:
                if row.isTestRow:
                    continue
            except Exception:
                pass
            rows.append({'id': row.id, 'name': row.name})
        return rows
    except Exception as e:
        log(f'Could not read configurations of {df.name}: {e}')
        return []


def _switch_configuration(occ, row_id: str, file_name: str) -> None:
    try:
        current = occ.configurationRow
        if current is None or current.id == row_id:
            return
        row = current.parentTable.rows.itemById(row_id)
        if row is None or not occ.switchConfiguration(row):
            raise RuntimeError('switchConfiguration returned false')
    except Exception as e:
        _msg(f'"{file_name}" was inserted, but switching its configuration failed:\n{e}\n\n'
             'Use Change Configuration on the component instead.')


def insert(file_id: str, config_row_id: str = None) -> None:
    """Insert a file into the active design: linked when possible, else embedded.

    Configured designs are only ever inserted linked: inserting one as an
    embedded copy crashed Fusion (build 2706) during testing.
    """
    design = _active_design()
    if not design:
        _msg('Open or switch to a design to insert into.')
        return
    df = _find_file(file_id)
    if not df:
        return
    if not is_insertable(df.fileExtension):
        _msg(f'"{df.name}" is a .{df.fileExtension} file; only Fusion designs (.f3d) can be inserted.')
        return

    doc = design.parentDocument
    current = doc.dataFile if doc else None
    if current is not None and current.id == df.id:
        _msg("A design can't be inserted into itself.")
        return

    same_project = False
    if current is not None:
        try:
            same_project = current.parentProject.id == df.parentProject.id
        except Exception:
            same_project = False

    configured = _is_configured(df)
    if configured and not same_project:
        why = ('save this design first' if current is None
               else 'it must be in the same project as this design')
        _msg(f'"{df.name}" is a configured design, so it can only be inserted as a linked '
             f'component: {why}.')
        return

    root = design.rootComponent
    occ = None
    if same_project:
        try:
            occ = root.occurrences.addByInsert(df, adsk.core.Matrix3D.create(), True)
        except Exception as e:
            if configured:
                _msg(f'Could not insert configured design "{df.name}":\n{e}')
                return
            occ = None
    if occ is not None and configured and config_row_id:
        _switch_configuration(occ, config_row_id, df.name)
    if occ is None:
        try:
            occ = root.occurrences.addByInsert(df, adsk.core.Matrix3D.create(), False)
        except Exception as e:
            _msg(f'Could not insert "{df.name}":\n{e}')
            return
        if current is None:
            why = 'this design has not been saved yet'
        elif not same_project:
            why = 'it is in a different project'
        else:
            why = 'a linked insert was not possible'
        _msg(f'"{df.name}" was inserted as an embedded copy (not linked) because {why}.')

    try:
        ui.activeSelections.clear()
        ui.activeSelections.add(occ)
    except Exception:
        pass
    log(f'Inserted {df.name} ({"linked" if occ.isReferencedComponent else "copy"})')


def _browse(folder_id: str, title: str):
    folder = _find_folder(folder_id)
    if not folder:
        return None
    try:
        # CloudFileDialog.dataFolder must be in the active project.
        if app.data.activeProject.id != folder.parentProject.id:
            app.data.activeProject = folder.parentProject
    except Exception:
        pass
    dlg = ui.createCloudFileDialog()
    dlg.title = title
    dlg.isMultiSelectEnabled = False
    dlg.filter = OPEN_FILTER
    try:
        dlg.dataFolder = folder
    except Exception:
        pass
    if dlg.showOpen() != adsk.core.DialogResults.DialogOK:
        return None
    return dlg.dataFile


def browse_open(folder_id: str) -> bool:
    df = _browse(folder_id, 'Open from Favorite Folder')
    if df:
        open_file(df.id)
    return False


def browse_insert(folder_id: str) -> bool:
    """Pick a file, then run the hidden insert command so the insert is undoable."""
    global pending_insert_id
    df = _browse(folder_id, 'Insert from Favorite Folder')
    if df:
        pending_insert_id = df.id
        cmd = ui.commandDefinitions.itemById('FavFiles_insertPending')
        if cmd:
            cmd.execute()
    return False


def insert_pending(config_row_id: str = None) -> None:
    global pending_insert_id
    file_id, pending_insert_id = pending_insert_id, None
    if file_id:
        insert(file_id, config_row_id)


# ---------------------------------------------------------------- dispatch

_DEFERRED = {
    'open': open_file,
    'addFile': lambda _a: add_file_via_dialog(),
    'addFolder': lambda _a: add_folder_via_dialog(),
    'addCurrentDesign': lambda _a: add_current_design(),
    'addCurrentFolder': lambda _a: add_current_folder(),
    'addFileById': add_file_by_id,
    'addFolderById': add_folder_by_id,
    'remove': remove,
    'refresh': refresh_folder,
    'chooseSync': lambda _a: choose_sync_folder(),
    'stopSync': lambda _a: stop_sync(),
    'reload': lambda _a: True,  # re-read favorites.json and rebuild the menus
    'browseOpen': browse_open,
    'browseInsert': browse_insert,
}


def run(action: str, arg) -> bool:
    fn = _DEFERRED.get(action)
    return bool(fn(arg)) if fn else False
