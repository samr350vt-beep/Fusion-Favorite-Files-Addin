"""Builds the "Favorites" toolbar dropdowns and owns the command registry.

Every command definition the add-in creates is registered here as
cmd_id -> (action, arg). The single CommandCreated handler (in
FavoriteFiles.py) looks the action up when a command runs.

Static definitions (Add File…, context-menu items, …) live for the add-in's
lifetime. Dynamic ones (one per favorite/action) use the FavFiles_dyn_ prefix
and are recreated on every rebuild().
"""

import hashlib
import os

import adsk.core

from . import actions, store

app = adsk.core.Application.get()
ui = app.userInterface

PREFIX = 'FavFiles_'
DYN = PREFIX + 'dyn_'
DROPDOWN_ID = PREFIX + 'dropdown'

_RES = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'resources')
ICON_STAR = os.path.join(_RES, 'star')
ICON_FILE = os.path.join(_RES, 'file')
ICON_FOLDER = os.path.join(_RES, 'folder')

# (location kind, id, positionID next to which the dropdown is placed)
LOCATIONS = [
    ('toolbar', 'QAT', 'FileSubMenuCommand'),
    ('panel', 'InsertPanel', ''),
]

# Static command definitions: id -> (name, tooltip, action, icon)
STATIC = {
    PREFIX + 'addFile': ('Add Favorite File…',
                         'Pick one or more cloud files to add to favorites.\n'
                         'Opens at the folder currently shown in the Data Panel.',
                         ('addFile', None), ICON_STAR),
    PREFIX + 'addFolder': ('Add Favorite Folder…', 'Pick a cloud folder to add to favorites.',
                           ('addFolder', None), ICON_FOLDER),
    PREFIX + 'addCurrent': ('Add Current Design', 'Add the active (saved) design to favorites.',
                            ('addCurrentDesign', None), ICON_STAR),
    PREFIX + 'insertPending': ('Insert Favorite', 'Insert the file picked from a favorite folder.',
                               ('insertPending', None), ''),
    # Context (right-click) menu items; their targets are set when the menu shows.
    PREFIX + 'ctxAddDesign': ('Add Design to Favorites', 'Add this design to Favorite Files.',
                              ('addCurrentDesign', None), ICON_STAR),
    PREFIX + 'ctxAddFolder': ("Add Design's Folder to Favorites",
                              "Add the folder containing this design to Favorite Files.",
                              ('addCurrentFolder', None), ICON_FOLDER),
    PREFIX + 'ctxAddRef': ('Add Component Source to Favorites',
                           "Add the linked component's source file to Favorite Files.",
                           ('addFileById', None), ICON_STAR),
    PREFIX + 'ctxAddRefFolder': ("Add Component's Folder to Favorites",
                                 "Add the folder containing the linked component's source file.",
                                 ('addFolderById', None), ICON_FOLDER),
}

_registry = {}
_created_handler = None


def _h(text: str) -> str:
    return hashlib.sha1(text.encode('utf-8')).hexdigest()[:10]


def lookup(cmd_id: str):
    return _registry.get(cmd_id)


def set_action(cmd_id: str, action) -> None:
    _registry[cmd_id] = action


def command_def(cmd_id: str):
    return ui.commandDefinitions.itemById(cmd_id)


def _new_def(cmd_id, name, tooltip, action, icon=''):
    existing = ui.commandDefinitions.itemById(cmd_id)
    if existing:
        existing.deleteMe()
    cd = ui.commandDefinitions.addButtonDefinition(cmd_id, name, tooltip, icon)
    cd.commandCreated.add(_created_handler)
    _registry[cmd_id] = action
    return cd


def _dyn_def(action: str, target_id: str, name: str, tooltip: str):
    cmd_id = f'{DYN}{action}_{_h(target_id)}'
    cd = ui.commandDefinitions.itemById(cmd_id) if cmd_id in _registry else None
    return cd or _new_def(cmd_id, name, tooltip, (action, target_id))


def _parent_controls(kind: str, loc_id: str):
    if kind == 'toolbar':
        tb = ui.toolbars.itemById(loc_id)
        return tb.controls if tb else None
    panel = ui.allToolbarPanels.itemById(loc_id)
    return panel.controls if panel else None


def _dropdowns() -> list:
    result = []
    for kind, loc_id, pos in LOCATIONS:
        controls = _parent_controls(kind, loc_id)
        if controls is None:
            continue
        dd = controls.itemById(DROPDOWN_ID)
        if dd is None:
            dd = controls.addDropDown('Favorites', ICON_STAR, DROPDOWN_ID, pos, False)
        result.append(adsk.core.DropDownControl.cast(dd))
    return result


def _clear(controls) -> None:
    for i in range(controls.count - 1, -1, -1):
        c = controls.item(i)
        dd = adsk.core.DropDownControl.cast(c)
        if dd:
            _clear(dd.controls)
        c.deleteMe()


def _sorted(favs: list) -> list:
    return sorted(favs, key=lambda f: (f.get('type') != 'folder', f.get('name', '').lower()))


def _file_items(controls, file_id: str, name: str, ext: str, loc: int, removable: bool) -> None:
    sub = controls.addDropDown(name, ICON_FILE, f'{DYN}dd{loc}_{_h(file_id)}')
    sub.controls.addCommand(_dyn_def('open', file_id, 'Open', f'Open "{name}".'))
    if actions.is_insertable(ext):
        sub.controls.addCommand(_dyn_def(
            'insert', file_id, 'Insert into Current Design',
            f'Insert "{name}" into the active design as a linked component '
            '(an embedded copy if it is in a different project).'))
    if removable:
        sub.controls.addCommand(_dyn_def('remove', file_id, 'Remove from Favorites',
                                         f'Remove "{name}" from favorites.'))


def _folder_items(controls, fav: dict, loc: int) -> None:
    fid, name = fav['id'], fav['name']
    sub = controls.addDropDown(name, ICON_FOLDER, f'{DYN}dd{loc}_{_h(fid)}')
    c = sub.controls
    c.addCommand(_dyn_def('browseOpen', fid, 'Open from Folder…',
                          f'Browse "{name}" and open a file.'))
    c.addCommand(_dyn_def('browseInsert', fid, 'Insert from Folder…',
                          f'Browse "{name}" and insert a file into the active design.'))
    c.addCommand(_dyn_def('refresh', fid, 'Refresh Folder Contents',
                          f'Re-read the file list of "{name}" from the cloud.'))
    c.addCommand(_dyn_def('remove', fid, 'Remove from Favorites',
                          f'Remove folder "{name}" from favorites.'))
    children = fav.get('children') or []
    if children:
        c.addSeparator(f'{DYN}sep{loc}_{_h(fid)}', '', False)
        for child in children:
            _file_items(c, child['id'], child['name'], child.get('ext', ''), loc, removable=False)


def _populate(controls, favs: list, loc: int) -> None:
    for cmd_id in (PREFIX + 'addFile', PREFIX + 'addFolder', PREFIX + 'addCurrent'):
        controls.addCommand(command_def(cmd_id))
    controls.addSeparator(f'{DYN}sep{loc}_top', '', False)
    if not favs:
        empty = _dyn_def('none', 'empty', 'No favorites yet', 'Use the Add commands above.')
        empty.controlDefinition.isEnabled = False
        controls.addCommand(empty)
        return
    for fav in favs:
        if fav.get('type') == 'folder':
            _folder_items(controls, fav, loc)
        else:
            _file_items(controls, fav['id'], fav['name'], fav.get('ext', ''), loc, removable=True)


def _delete_defs(prefix: str) -> None:
    """Delete command definitions by prefix, including the implicit ones Fusion
    creates for dropdown controls (those never appear in _registry)."""
    ids = [cd.id for cd in ui.commandDefinitions if cd.id.startswith(prefix)]
    for cmd_id in ids:
        cd = ui.commandDefinitions.itemById(cmd_id)
        if cd:
            cd.deleteMe()
        _registry.pop(cmd_id, None)


def rebuild() -> None:
    dropdowns = _dropdowns()
    for dd in dropdowns:
        _clear(dd.controls)
    _delete_defs(DYN)
    favs = _sorted(store.load())
    for loc, dd in enumerate(dropdowns):
        _populate(dd.controls, favs, loc)


def init(created_handler) -> None:
    global _created_handler
    _created_handler = created_handler
    for cmd_id, (name, tooltip, action, icon) in STATIC.items():
        _new_def(cmd_id, name, tooltip, action, icon)
    rebuild()


def teardown() -> None:
    for kind, loc_id, _pos in LOCATIONS:
        controls = _parent_controls(kind, loc_id)
        dd = controls.itemById(DROPDOWN_ID) if controls else None
        if dd:
            _clear(adsk.core.DropDownControl.cast(dd).controls)
            dd.deleteMe()
    _delete_defs(PREFIX)
    _registry.clear()
