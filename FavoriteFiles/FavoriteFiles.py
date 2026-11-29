"""Favorite Files: a Fusion add-in for favoriting cloud files and folders.

Adds a "Favorites" dropdown to the Quick Access Toolbar and to
SOLID > INSERT, plus right-click items in the canvas/browser.

Execution model:
  * Every command routes through one CommandCreated handler that attaches
    one Execute handler.
  * "insert" runs inside the command's execute (single undo step).
  * Everything else (dialogs, opening documents, edits to the favorites list,
    which rebuild the menus and so delete the running command's own definition)
    is deferred through a custom event, so it runs after the command finishes.
"""

import importlib
import json
import traceback

import adsk.core
import adsk.fusion

from . import store, actions, menu, context_menu

# Pick up code edits when the add-in is stopped and started again.
for _m in (store, actions, menu, context_menu):
    importlib.reload(_m)

app = adsk.core.Application.get()
ui = app.userInterface

CUSTOM_EVENT_ID = 'FavFiles_deferredAction'

_handlers = []
_custom_event = None


def _report(where: str) -> None:
    ui.messageBox(f'Favorite Files – error in {where}:\n\n{traceback.format_exc()}',
                  actions.TITLE)


class _ExecuteHandler(adsk.core.CommandEventHandler):
    def notify(self, args: adsk.core.CommandEventArgs):
        try:
            cmd_id = args.command.parentCommandDefinition.id
            entry = menu.lookup(cmd_id)
            if not entry:
                return
            action, arg = entry
            if action == 'insert':
                actions.insert(arg)
            elif action == 'insertPending':
                actions.insert_pending()
            elif action != 'none':
                app.fireCustomEvent(CUSTOM_EVENT_ID, json.dumps({'action': action, 'arg': arg}))
        except Exception:
            _report('command execute')


class _CreatedHandler(adsk.core.CommandCreatedEventHandler):
    def notify(self, args: adsk.core.CommandCreatedEventArgs):
        try:
            args.command.execute.add(_execute_handler)
        except Exception:
            _report('command created')


class _DeferredHandler(adsk.core.CustomEventHandler):
    def notify(self, args: adsk.core.CustomEventArgs):
        try:
            data = json.loads(args.additionalInfo)
            if actions.run(data.get('action'), data.get('arg')):
                menu.rebuild()
        except Exception:
            _report('deferred action')


class _MarkingMenuHandler(adsk.core.MarkingMenuEventHandler):
    def notify(self, args: adsk.core.MarkingMenuEventArgs):
        try:
            context_menu.on_marking_menu(args)
        except Exception:
            actions.log('context menu error:\n' + traceback.format_exc())


_execute_handler = _ExecuteHandler()
_created_handler = _CreatedHandler()
_deferred_handler = _DeferredHandler()
_marking_menu_handler = _MarkingMenuHandler()


def run(_context: str):
    global _custom_event
    try:
        try:
            app.unregisterCustomEvent(CUSTOM_EVENT_ID)
        except Exception:
            pass
        _custom_event = app.registerCustomEvent(CUSTOM_EVENT_ID)
        _custom_event.add(_deferred_handler)

        menu.init(_created_handler)
        ui.markingMenuDisplaying.add(_marking_menu_handler)

        _handlers[:] = [_execute_handler, _created_handler, _deferred_handler,
                        _marking_menu_handler]
        actions.log(f'Started. Favorites file: {store.PATH}')
    except Exception:
        _report('startup')


def stop(_context: str):
    global _custom_event
    try:
        try:
            ui.markingMenuDisplaying.remove(_marking_menu_handler)
        except Exception:
            pass
        menu.teardown()
        if _custom_event:
            _custom_event.remove(_deferred_handler)
        try:
            app.unregisterCustomEvent(CUSTOM_EVENT_ID)
        except Exception:
            pass
        _custom_event = None
        _handlers.clear()
    except Exception:
        _report('shutdown')
