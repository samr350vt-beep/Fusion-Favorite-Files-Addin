# Favorite Files – Autodesk Fusion add-in

Keep a list of favorite cloud **files and folders** and open or insert them from a
toolbar dropdown.

## Features

- **★ Favorites dropdown** in the Quick Access Toolbar (next to the File menu, so it's
  available in every workspace). It also appears in **SOLID › INSERT**.
  - **Add Favorite File…**: Fusion's cloud file picker. It opens at the folder currently
    shown in the Data Panel, and you can select several files at once.
  - **Add Favorite Folder…**: Fusion's cloud folder picker.
  - **Add Current Design**: adds the active saved design.
  - **File favorites** offer *Open*, *Insert into Current Design* and *Remove from Favorites*.
  - **Folder favorites** offer:
    - *Open from Folder…* and *Insert from Folder…*, which open the picker at that folder;
    - *Refresh Folder Contents* and *Remove from Favorites*;
    - every file in the folder, each with *Open* / *Insert*.
- **Right-click menu** in the canvas or browser:
  - With nothing selected: *Add Design to Favorites* and *Add Design's Folder to Favorites*.
  - On a linked (externally referenced) component: *Add "<name>" to Favorites* and
    *Add Component's Folder to Favorites*.
- **Insert** always tries a **linked** (external reference) insert. If the file is in a
  different project, or the current design hasn't been saved yet, it inserts an embedded
  copy and tells you why. Each insert is a single undo step. Inserting also works while the
  Manufacture workspace is active.
- **Open** switches to the tab if the file is already open.

### Data Panel right-click

Fusion's API doesn't let add-ins add items to the Data Panel's right-click menu. Instead,
browse to a folder in the Data Panel, then choose **★ › Add Favorite File…**. The picker
opens at that same folder.

## Install

1. Clone this repo.
2. In Fusion, open **Utilities › Add-Ins › Scripts and Add-Ins**, click **+**, and choose
   the repo's `FavoriteFiles` folder.
3. Select **FavoriteFiles**, click **Run**, and tick **Run on Startup**.

Don't symlink the folder into Fusion's `API/AddIns` directory. Fusion records a symlinked
add-in under both the link's path and the real path, so it shows up twice.

## Data

Favorites are stored as JSON outside the add-in folder, so updating the add-in keeps them:

- macOS: `~/Library/Application Support/FavoriteFiles/favorites.json`
- Windows: `%APPDATA%\FavoriteFiles\favorites.json`

Files are saved by their lineage ID, so a favorite always opens the **latest version**,
even after the file is renamed or moved. Folder contents are cached when you add the
folder. Use *Refresh Folder Contents* to pick up new files.

## Development

| Path | Purpose |
| --- | --- |
| `FavoriteFiles/FavoriteFiles.py` | Entry point (`run`/`stop`), event handlers, command dispatch |
| `FavoriteFiles/menu.py` | Builds the dropdowns and owns the command registry |
| `FavoriteFiles/actions.py` | Open, insert, add, remove and refresh logic |
| `FavoriteFiles/context_menu.py` | Right-click menu items |
| `FavoriteFiles/store.py` | JSON storage |
| `tools/make_icons.py` | Regenerates the PNG icons (`python3 tools/make_icons.py`) |
| `tools/fusion_smoke_test.py` | End-to-end test against a running Fusion |
| `tools/fusion_harness.py` | Reusable Fusion MCP test harness, including port auto-detection |

Stopping and starting the add-in reloads all of its modules, so code changes take effect
without restarting Fusion.

### Smoke test

With Fusion running and the **Fusion MCP Server** turned on (*Preferences › General ›
API*), run:

```sh
python3 tools/fusion_smoke_test.py            # safe: uses a new, unsaved design
python3 tools/fusion_smoke_test.py --linked   # also opens a real design (closed unsaved)

# also test a configured design: lists its configurations, checks it is never inserted
# as an embedded copy, and inserts a non-default configuration into a saved design
# in the same project (names or lineage URNs)
python3 tools/fusion_smoke_test.py --configured "My Configured Part" --config-target "Scratch Design"
```

The test finds Fusion's MCP server automatically, even if a crash moved it off its usual
port 27182. To point Claude Code's `fusion` MCP connection at the current port, run
`python3 tools/fusion_harness.py register`.

The test restarts the add-in, which picks up your code changes. It backs up and restores
your favorites and never saves anything. It needs only the Python standard library.
