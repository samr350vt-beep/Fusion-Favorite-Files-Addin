"""JSON persistence for favorites.

Favorites live outside the add-in folder so reinstalling/updating the add-in
does not wipe them. By default:
  macOS:   ~/Library/Application Support/FavoriteFiles/favorites.json
  Windows: %APPDATA%/FavoriteFiles/favorites.json

To share favorites between computers, the user picks a *sync folder* (for
example one inside OneDrive or Dropbox) and favorites.json is read and written
there instead. The choice is machine-specific, so it is kept in a settings file
that is never inside a synced folder:
  macOS:   ~/Library/Application Support/FavoriteFilesConfig/settings.json
  Windows: %LOCALAPPDATA%/FavoriteFilesConfig/settings.json

Entry shape:
  {
    "id": <DataFile lineage id | DataFolder id>,
    "type": "file" | "folder",
    "name": str,
    "ext": str,                     # files only, e.g. "f3d"
    "projectName": str, "projectId": str, "hubId": str,
    "added": float (epoch seconds),
    "children": [{"id", "name", "ext"}]   # folders only (cached listing)
  }
"""

import json
import os
import sys
import tempfile

FILE = 'favorites.json'


def _base_dir(local: bool = False) -> str:
    if sys.platform == 'win32':
        return os.environ.get('LOCALAPPDATA' if local else 'APPDATA') or os.path.expanduser('~')
    return os.path.expanduser('~/Library/Application Support')


def default_dir() -> str:
    return os.path.join(_base_dir(), 'FavoriteFiles')


def default_path() -> str:
    return os.path.join(default_dir(), FILE)


def _settings_path() -> str:
    return os.path.join(_base_dir(local=True), 'FavoriteFilesConfig', 'settings.json')


# ---------------------------------------------------------------- settings

def _read_settings() -> dict:
    try:
        with open(_settings_path(), 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: str, data) -> None:
    """Atomic write: a half-written file must never be picked up by a sync client."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def sync_folder():
    """The chosen sync folder, or None when favorites are only stored locally."""
    folder = _read_settings().get('syncFolder')
    return folder if isinstance(folder, str) and folder else None


def path() -> str:
    """Where favorites.json is read and written right now."""
    return os.path.join(sync_folder() or default_dir(), FILE)


def same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def set_sync_folder(folder, favs=None) -> None:
    """Switch where favorites are stored; None goes back to the local default.

    `favs`, when given, is written to the new location first (unless that is
    already the file in use, for example through a junction), so a failed write
    leaves the old setting in place. Pass favs=None to only change the setting.
    """
    new = os.path.join(folder or default_dir(), FILE)
    if favs is not None and not same_file(new, path()):
        _write_json(new, favs)
    settings = _read_settings()
    if folder:
        settings['syncFolder'] = folder
    else:
        settings.pop('syncFolder', None)
    _write_json(_settings_path(), settings)


# ---------------------------------------------------------------- favorites

def read_file(file_path: str):
    """The list stored in file_path, or None if the file doesn't exist.

    Raises OSError if it can't be read (for example a sync client that hasn't
    downloaded it) and ValueError if it isn't valid JSON.
    """
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    return data if isinstance(data, list) else []


def load() -> list:
    """Raises OSError when the file exists but can't be read: returning an empty
    list instead would let the next change overwrite a (synced) file that is
    merely not available yet."""
    p = path()
    try:
        return read_file(p) or []
    except ValueError:
        # Corrupt file: keep a backup rather than silently discarding it.
        try:
            os.replace(p, p + '.corrupt')
        except OSError:
            pass
        return []


def save(favs: list) -> None:
    _write_json(path(), favs)


def signature():
    """Cheap fingerprint of the favorites file, to notice changes made elsewhere."""
    try:
        st = os.stat(path())
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def merge(primary: list, extra: list) -> list:
    """`primary` plus the entries of `extra` whose id it lacks."""
    ids = {f.get('id') for f in primary}
    return list(primary) + [f for f in extra if f.get('id') not in ids]


def get(fav_id: str):
    return next((f for f in load() if f.get('id') == fav_id), None)


def add(entry: dict) -> bool:
    """Add a favorite. Returns False if one with the same id already exists."""
    favs = load()
    if any(f.get('id') == entry['id'] for f in favs):
        return False
    favs.append(entry)
    save(favs)
    return True


def remove(fav_id: str) -> bool:
    favs = load()
    kept = [f for f in favs if f.get('id') != fav_id]
    if len(kept) == len(favs):
        return False
    save(kept)
    return True


def update(fav_id: str, **fields) -> bool:
    favs = load()
    for f in favs:
        if f.get('id') == fav_id:
            f.update(fields)
            save(favs)
            return True
    return False
