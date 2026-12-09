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
import threading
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
_watcher = None


def _report(where: str) -> None:
    ui.messageBox(f'Favorite Files – error in {where}:\n\n{traceback.format_exc()}',
                  actions.TITLE)


CONFIG_INPUT_ID = 'favFilesConfiguration'

# Configurations offered by the insert dialog that is currently open.
_dialog_configs = []
# Last configuration picked per file this session, used as the dialog default.
_last_config = {}


def _insert_target(action: str, arg):
    if action == 'insert':
        return arg
    if action == 'insertPending':
        return actions.pending_insert_id
    return None


def _chosen_config(command: adsk.core.Command):
    """Row id selected in the configuration dropdown, or None if there is no dropdown."""
    dropdown = adsk.core.DropDownCommandInput.cast(command.commandInputs.itemById(CONFIG_INPUT_ID))
    if not dropdown or not dropdown.selectedItem or not _dialog_configs:
        return None
    return _dialog_configs[dropdown.selectedItem.index]['id']


class _ExecuteHandler(adsk.core.CommandEventHandler):
    def notify(self, args: adsk.core.CommandEventArgs):
        try:
            cmd_id = args.command.parentCommandDefinition.id
            entry = menu.lookup(cmd_id)
            if not entry:
                return
            action, arg = entry
            if action in ('insert', 'insertPending'):
                row_id = _chosen_config(args.command)
                file_id = _insert_target(action, arg)
                if row_id and file_id:
                    _last_config[file_id] = row_id
                if action == 'insert':
                    actions.insert(arg, row_id)
                else:
                    actions.insert_pending(row_id)
            elif action != 'none':
                app.fireCustomEvent(CUSTOM_EVENT_ID, json.dumps({'action': action, 'arg': arg}))
        except Exception:
            _report('command execute')


def _add_config_picker(command: adsk.core.Command, file_id: str) -> None:
    """For a configured design, turn the insert command into a small dialog that
    asks which configuration to insert (like Fusion's own Insert does)."""
    global _dialog_configs
    _dialog_configs = actions.configurations(file_id)
    if not _dialog_configs:
        return  # not configured: no inputs, so the command executes immediately
    command.okButtonText = 'Insert'
    last = _last_config.get(file_id)
    dropdown = command.commandInputs.addDropDownCommandInput(
        CONFIG_INPUT_ID, 'Configuration', adsk.core.DropDownStyles.TextListDropDownStyle)
    for i, row in enumerate(_dialog_configs):
        dropdown.listItems.add(row['name'], row['id'] == last if last else i == 0)
    if dropdown.selectedItem is None and dropdown.listItems.count:
        dropdown.listItems.item(0).isSelected = True


class _CreatedHandler(adsk.core.CommandCreatedEventHandler):
    def notify(self, args: adsk.core.CommandCreatedEventArgs):
        try:
            command = args.command
            command.execute.add(_execute_handler)
            entry = menu.lookup(command.parentCommandDefinition.id)
            file_id = _insert_target(*entry) if entry else None
            if file_id:
                _add_config_picker(command, file_id)
        except Exception:
            _report('command created')


class _DeferredHandler(adsk.core.CustomEventHandler):
    def notify(self, args: adsk.core.CustomEventArgs):
        try:
            data = json.loads(args.additionalInfo)
            action = data.get('action')
            if action == 'fileChanged':  # sent by the watcher thread
                if menu.is_stale():
                    menu.rebuild()
            elif actions.run(action, data.get('arg')):
                menu.rebuild()
        except Exception:
            _report('deferred action')


POLL_SECONDS = 5


class _Watcher(threading.Thread):
    """Notices favorites.json changing (another computer's edit arriving through
    the sync client) and asks the main thread to reload. Only fireCustomEvent is
    called from here; everything else happens in the deferred handler."""

    def __init__(self):
        super().__init__(daemon=True)
        self._stop_event = threading.Event()
        self._last = store.signature()

    def run(self):
        while not self._stop_event.wait(POLL_SECONDS):
            try:
                sig = store.signature()
                if sig != self._last:
                    self._last = sig
                    app.fireCustomEvent(CUSTOM_EVENT_ID, json.dumps({'action': 'fileChanged'}))
            except Exception:
                pass

    def stop(self):
        self._stop_event.set()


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
    global _custom_event, _watcher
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
        _watcher = _Watcher()
        _watcher.start()
        actions.log(f'Started. Favorites file: {store.path()}')
    except Exception:
        _report('startup')


def stop(_context: str):
    global _custom_event, _watcher
    try:
        if _watcher:
            _watcher.stop()
            _watcher = None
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
