# filetree

A live tree of a folder in the terminal. The tree changes when files are created or deleted, and
each new file gets a green **✚ new** mark for 5 minutes. The layout is made for a narrow pane at
the side of the screen.

<p align="center">
  <img src="demo.svg" alt="filetree in a narrow terminal pane: new files appear with a new mark, and the menu expands and collapses the tree" width="680">
</p>

## Features

- **Live updates.** New files appear at their sorted position, and deleted files go away. The app
  uses macOS FSEvents through [watchfiles](https://github.com/samuelcolvin/watchfiles).
- **New marks.** A new file shows "✚ new 2m" for 5 minutes. A closed folder shows "● 3 new" when it
  has new files inside it. Files created in the 5 minutes before the start also get the mark.
- **Mouse.** Click a folder to open or close it. Double-click a file to open it in its default
  macOS app. Scroll with the mouse wheel.
- **Menu.** Collapse all, expand one level, or expand all. In a narrow pane, the menu and the
  status bar go on more rows.
- **Reload.** When `filetree.py` changes, the app restarts itself. It keeps the open folders, the
  cursor and the new marks. If the new file has a syntax error, the old version keeps running.

## Requirements

- macOS. The new marks use the macOS file creation time, and a double-click uses `open`.
- [uv](https://docs.astral.sh/uv/). The script lists its packages ([Typer](https://typer.tiangolo.com),
  [Textual](https://textual.textualize.io) and watchfiles) at the top, and `uv` installs them on the
  first run.

## Install

```sh
git clone git@github.com:jinyk/filetree.git ~/code/filetree
echo "alias filetree='\"\$HOME/code/filetree/filetree.py\"'" >> ~/.zshrc
```

Open a new terminal window. Then run `filetree` in any folder.

## Usage

```sh
filetree                     # the current folder
filetree ~/code/my-project   # a different folder
filetree -m 10               # new marks stay for 10 minutes
filetree --all               # also show .git and .DS_Store
```

| Key or mouse | Action |
|---|---|
| `1` | Collapse all: show only the top level |
| `2` | Expand one level: open each top-level folder |
| `3` | Expand all: open every folder except `.git` |
| `n` | Go to the next new file, and open its folders |
| `q` | Quit |
| Arrow keys, `Enter` | Move the cursor, and open or close a folder |
| Click | Open or close a folder |
| Double-click | Open a file in its default macOS app |

## Limits

- "Expand all" stops at 5,000 items, so a very large folder stays fast. The deepest folders stay
  closed, and a click opens them.
- `.git` and `.DS_Store` are hidden. Use `--all` to show them.
- The startup search for new files does not read `node_modules`, `.venv`, `.git` and other large
  folders.
