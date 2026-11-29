"""JSON persistence for favorites.

Favorites live outside the add-in folder so reinstalling/updating the add-in
does not wipe them:
  macOS:   ~/Library/Application Support/FavoriteFiles/favorites.json
  Windows: %APPDATA%/FavoriteFiles/favorites.json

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


def _data_dir() -> str:
    if sys.platform == 'win32':
        base = os.environ.get('APPDATA') or os.path.expanduser('~')
    else:
        base = os.path.expanduser('~/Library/Application Support')
    path = os.path.join(base, 'FavoriteFiles')
    os.makedirs(path, exist_ok=True)
    return path


PATH = os.path.join(_data_dir(), 'favorites.json')


def load() -> list:
    try:
        with open(PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        # Corrupt file: keep a backup rather than silently discarding it.
        try:
            os.replace(PATH, PATH + '.corrupt')
        except OSError:
            pass
        return []


def save(favs: list) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(PATH), suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(favs, f, indent=2)
        os.replace(tmp, PATH)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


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
