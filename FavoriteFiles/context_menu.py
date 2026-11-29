"""Right-click (marking menu / context menu) integration.

Fusion's API does not expose the Data Panel's context menu, so these items
appear in the canvas/browser context menu instead:
  - nothing (or the root component) selected -> add the current design / its folder
  - a linked (referenced) occurrence selected  -> add its source file / its folder
"""

import adsk.core
import adsk.fusion

from . import menu

app = adsk.core.Application.get()
ui = app.userInterface

SEP_ID = menu.PREFIX + 'ctxSep'


def _add(controls, cmd_ids) -> None:
    if not cmd_ids:
        return
    if not controls.itemById(SEP_ID):
        controls.addSeparator(SEP_ID)
    for cmd_id in cmd_ids:
        cd = menu.command_def(cmd_id)
        if cd and not controls.itemById(cmd_id):
            controls.addCommand(cd)


def _referenced_file(entity):
    occ = adsk.fusion.Occurrence.cast(entity)
    if not occ:
        return None
    try:
        native = occ.nativeObject or occ
    except Exception:
        native = occ
    if not native.isReferencedComponent:
        return None
    ref = native.documentReference
    return ref.dataFile if ref else None


def on_marking_menu(args: adsk.core.MarkingMenuEventArgs) -> None:
    if not adsk.fusion.Design.cast(app.activeProduct):
        return
    controls = args.linearMarkingMenu.controls
    entities = list(args.selectedEntities)

    if len(entities) == 1:
        df = _referenced_file(entities[0])
        if df is not None:
            ref_def = menu.command_def(menu.PREFIX + 'ctxAddRef')
            ref_def.controlDefinition.name = f'Add "{df.name}" to Favorites'
            menu.set_action(menu.PREFIX + 'ctxAddRef', ('addFileById', df.id))
            try:
                menu.set_action(menu.PREFIX + 'ctxAddRefFolder', ('addFolderById', df.parentFolder.id))
                ids = [menu.PREFIX + 'ctxAddRef', menu.PREFIX + 'ctxAddRefFolder']
            except Exception:
                ids = [menu.PREFIX + 'ctxAddRef']
            _add(controls, ids)
            return

    root_only = len(entities) == 0 or (
        len(entities) == 1 and adsk.fusion.Component.cast(entities[0]) is not None)
    doc = app.activeDocument
    if root_only and doc and doc.dataFile:
        _add(controls, [menu.PREFIX + 'ctxAddDesign', menu.PREFIX + 'ctxAddFolder'])
