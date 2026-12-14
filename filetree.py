#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["typer>=0.15", "textual>=1.0", "watchfiles>=1.0"]
# ///
"""filetree: a live tree of a folder in the terminal.

The tree updates when files are created or deleted. A new file shows a
green "new" mark for some minutes. Click a folder to open or close it.
When this script file changes, the app restarts itself and keeps its state.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import typer
from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.widgets import Static, Tree
from textual.widgets.tree import TreeNode
from watchfiles import Change, DefaultFilter, awatch

# "Expand all" stops when the tree has this many items, so a very large folder stays fast.
EXPAND_ALL_LIMIT = 5000
# Folders that the startup search for recent files does not read, because they can hold many
# thousands of files.
HEAVY_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "target", ".mypy_cache",
              ".pytest_cache", ".ruff_cache", "build", "dist", "DerivedData", "Pods"}
# Names that are hidden unless the person asks for --all.
HIDDEN_NAMES = {".git", ".DS_Store"}

FILE_COLORS = {
    "#e0af68": {".py", ".pyi"},
    "#ff9e64": {".rs", ".swift", ".go", ".java", ".kt", ".c", ".h", ".cpp", ".m"},
    "#bb9af7": {".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte"},
    "#7dcfff": {".json", ".yaml", ".yml", ".toml", ".ini", ".plist", ".xml", ".lock"},
    "#c0caf5": {".md", ".txt", ".rst", ".html", ".css", ".scss"},
    "#f7768e": {".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".pdf", ".webp", ".mp4"},
    "#9ece6a": {".sh", ".zsh", ".bash", ".ps1", ".bat"},
}
EXT_COLOR = {ext: color for color, exts in FILE_COLORS.items() for ext in exts}

SCRIPT = Path(__file__).resolve()
# The app saves its state in this file before it restarts, and reads it after.
STATE_ENV = "FILETREE_STATE"

NEW_COLOR = "#9ece6a"
DIR_COLOR = "#7aa2f7"


@dataclass
class Entry:
    path: Path
    is_dir: bool
    size: int = 0
    loaded: bool = False


def sort_key(entry: Entry) -> tuple[bool, str]:
    return (not entry.is_dir, entry.path.name.casefold())


def human_size(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return ""


def human_age(seconds: float) -> str:
    if seconds < 10:
        return "now"
    if seconds < 60:
        return f"{int(seconds)}s"
    return f"{int(seconds // 60)}m"


def pretty_path(path: Path) -> str:
    home = Path.home()
    return "~/" + str(path.relative_to(home)) if path.is_relative_to(home) else str(path)


class PathLabel(Static):
    """The folder path. When the path is too long, the start is cut and replaced by "…"."""

    def __init__(self, path: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self.path = path

    def on_resize(self) -> None:
        width = self.content_size.width
        text = self.path
        if width and len(text) > width:
            text = "…" + text[-(width - 1):]
        self.update(Text(text, style="bold"))


class PackedBar(Static):
    """A bar of items that goes on more rows when the pane is too narrow for one row.

    Each item is (plain text length, markup). The separator goes between items on the same
    row, and never at the start of a row.
    """

    def __init__(self, sep: str = "  ", **kwargs) -> None:
        super().__init__(**kwargs)
        self.sep = sep
        self.items: list[tuple[int, str]] = []
        self.packed_for: tuple[int, list[tuple[int, str]]] | None = None

    def set_items(self, items: list[tuple[int, str]]) -> None:
        self.items = items
        self.repack()

    def on_resize(self) -> None:
        self.repack()

    def repack(self) -> None:
        width = self.content_size.width or max(self.app.size.width - 2, 1)
        if self.packed_for == (width, self.items):
            return
        self.packed_for = (width, list(self.items))
        rows: list[list[str]] = [[]]
        used = 0
        for length, markup in self.items:
            needed = length if not rows[-1] else used + len(self.sep) + length
            if rows[-1] and needed > width:
                rows.append([])
                needed = length
            rows[-1].append(markup)
            used = needed
        self.update("\n".join(self.sep.join(row) for row in rows))


class FilesTree(Tree[Entry]):
    """The tree. A double click on a file opens it in its default macOS app."""

    async def _on_click(self, event: events.Click) -> None:
        await super()._on_click(event)
        line = event.style.meta.get("line")
        if event.chain == 2 and line is not None:
            # Use the row that was clicked. A click on a folder arrow does not move the cursor.
            node = self.get_node_at_line(line)
            if node is not None and node.data is not None and not node.data.is_dir:
                self.app.open_file(node.data.path)


class Header(Horizontal):
    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root

    def compose(self) -> ComposeResult:
        yield PathLabel(pretty_path(self.root), id="path")
        yield Static(Text("⟡ filetree", style="bold"), id="brand")


class FileTree(App):
    TITLE = "filetree"
    CSS = """
    Screen { background: $background; }
    Header { height: 1; padding: 0 1; margin-bottom: 1; }
    #path { width: 1fr; color: $primary; }
    #brand { width: auto; margin-left: 2; color: $primary 70%; }
    Tree {
        border: round $primary 60%;
        background: $surface;
        padding: 0 0 0 1;
        scrollbar-size-vertical: 1;
        overflow-x: hidden;
        scrollbar-color: $primary 40%;
    }
    Tree:focus { border: round $primary; }
    Tree > .tree--guides { color: $foreground 25%; }
    Tree > .tree--guides-hover { color: $primary 70%; }
    Tree > .tree--guides-selected { color: $primary; }
    /* Notifications show in the center of the pane, not at the bottom. */
    ToastRack { height: 100%; align: center middle; margin-bottom: 0; overflow-y: hidden; }
    ToastHolder { align-horizontal: center; }
    Toast { width: auto; max-width: 90%; padding: 1 2; text-align: center; }
    #status {
        dock: bottom; height: auto; padding: 0 1;
        background: $panel; color: $text-muted;
    }
    #menu {
        height: auto; margin: 1 0; padding: 0 1; color: $text-muted;
        link-style: none; link-color: $text-muted;
        link-style-hover: bold; link-color-hover: $text; link-background-hover: $primary 25%;
    }
    """
    BINDINGS = [
        Binding("1", "set_mode('collapse')", "Collapse all", show=False),
        Binding("2", "set_mode('level1')", "Expand one level", show=False),
        Binding("3", "set_mode('all')", "Expand all", show=False),
        Binding("n", "next_new", "Next new file", show=False),
        Binding("q", "quit", "Quit", show=False),
    ]

    def __init__(self, root: Path, minutes: float, show_all: bool) -> None:
        super().__init__()
        self.root = root
        self.window = minutes * 60
        self.show_all = show_all
        self.nodes: dict[Path, TreeNode[Entry]] = {}
        # Path of each new file or folder, and the time it was created.
        self.new_since: dict[Path, float] = {}
        self.mode = "collapse"
        self.last_event = 0.0
        self.theme = "tokyo-night"
        self.script_mtime = self.read_script_mtime()
        self.restore = self.read_saved_state()

    # ---- layout -------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header(self.root)
        tree = FilesTree(self.root.name or str(self.root), Entry(self.root, True), id="tree")
        tree.guide_depth = 3
        tree.auto_expand = True
        yield PackedBar(sep=" · ", id="status")
        yield tree
        yield PackedBar(sep="  ", id="menu")

    def on_mount(self) -> None:
        tree = self.query_one(Tree)
        self.nodes[self.root] = tree.root
        self.load_children(tree.root)
        tree.root.expand()
        self.refresh_label(tree.root)
        tree.focus()
        if self.restore:
            self.apply_saved_state(self.restore)
        self.render_menu()
        self.find_recent_files()
        self.watch_folder()
        self.set_interval(5, self.tick)
        self.set_interval(1, self.render_status)
        self.set_interval(1, self.check_script_changed)

    # ---- reading the folder -------------------------------------------------

    def visible(self, name: str) -> bool:
        return self.show_all or name not in HIDDEN_NAMES

    def load_children(self, node: TreeNode[Entry]) -> None:
        entry = node.data
        if entry is None or not entry.is_dir or entry.loaded:
            return
        entry.loaded = True
        children: list[Entry] = []
        try:
            with os.scandir(entry.path) as it:
                for item in it:
                    if not self.visible(item.name):
                        continue
                    try:
                        is_dir = item.is_dir(follow_symlinks=False)
                        size = 0 if is_dir else item.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
                    children.append(Entry(Path(item.path), is_dir, size))
        except OSError:
            return
        for child in sorted(children, key=sort_key):
            self.add_node(node, child)

    def add_node(self, parent: TreeNode[Entry], entry: Entry, before: TreeNode | None = None) -> TreeNode[Entry]:
        label = self.label_for(entry, expanded=False)
        if before is None:
            node = parent.add(label, entry, allow_expand=entry.is_dir)
        else:
            node = parent.add(label, entry, before=before, allow_expand=entry.is_dir)
        self.nodes[entry.path] = node
        return node

    def insert_sorted(self, parent: TreeNode[Entry], entry: Entry) -> None:
        key = sort_key(entry)
        for child in parent.children:
            if child.data is not None and sort_key(child.data) > key:
                self.add_node(parent, entry, before=child)
                return
        self.add_node(parent, entry)

    # ---- labels --------------------------------------------------------------

    def new_count_under(self, folder: Path) -> int:
        return sum(1 for p in self.new_since if p != folder and p.is_relative_to(folder))

    def label_for(self, entry: Entry, expanded: bool) -> Text:
        now = time.time()
        name = entry.path.name or str(entry.path)
        created = self.new_since.get(entry.path)
        text = Text()
        if entry.is_dir:
            text.append(name + "/", style=f"bold {NEW_COLOR}" if created else f"bold {DIR_COLOR}")
        else:
            color = NEW_COLOR if created else EXT_COLOR.get(entry.path.suffix.lower(), "#a9b1d6")
            text.append(name, style=f"bold {color}" if created else color)
            text.append(f"  {human_size(entry.size)}", style="#565f89")
        if created:
            text.append("  ")
            text.append(f" ✚ new {human_age(now - created)} ", style=f"bold #1a1b26 on {NEW_COLOR}")
        if entry.is_dir and not expanded:
            count = self.new_count_under(entry.path)
            if count:
                text.append(f"  ● {count} new", style=NEW_COLOR)
        return text

    def refresh_label(self, node: TreeNode[Entry]) -> None:
        if node.data is not None:
            node.set_label(self.label_for(node.data, node.is_expanded))

    def refresh_path_and_parents(self, path: Path) -> None:
        current = path
        while True:
            node = self.nodes.get(current)
            if node is not None:
                self.refresh_label(node)
            if current == self.root or current.parent == current:
                break
            current = current.parent

    def update_subtitle(self) -> None:
        self.render_status()

    def render_menu(self) -> None:
        items = [("1", "collapse", "Collapse all"), ("2", "level1", "Expand one level"),
                 ("3", "all", "Expand all"), ("n", "next_new", "Next new"), ("q", "quit", "Quit")]
        parts = []
        for key, mode, label in items:
            action = f"app.set_mode('{mode}')" if key in "123" else f"app.{mode}"
            if mode == self.mode:
                markup = (f"[@click={action}][bold reverse $primary] {key} [/]"
                          f"[bold $primary on $primary 20%] {label} [/][/]")
            else:
                markup = f"[@click={action}][reverse] {key} [/] {label} [/]"
            parts.append((len(key) + len(label) + 4, markup))
        self.query_one("#menu", PackedBar).set_items(parts)
        self.render_status()

    def render_status(self) -> None:
        recent = time.time() - self.last_event < 2
        dot = f"[bold {NEW_COLOR}]●[/]" if recent else f"[{NEW_COLOR}]●[/]"
        # Count the files and folders that the tree lists now. Row 0 is the root folder.
        tree = self.query_one(Tree)
        files = folders = 0
        for line in range(1, tree.last_line + 1):
            node = tree.get_node_at_line(line)
            if node is not None and node.data is not None:
                if node.data.is_dir:
                    folders += 1
                else:
                    files += 1
        files_text = f"{files:,} file" + ("" if files == 1 else "s")
        folders_text = f"{folders:,} folder" + ("" if folders == 1 else "s")
        items = [(10, f"{dot} watching"), (len(files_text), files_text), (len(folders_text), folders_text)]
        if self.new_since:
            new = f"✚ {len(self.new_since)} new"
            items.append((len(new), f"[{NEW_COLOR}]{new}[/]"))
        self.query_one("#status", PackedBar).set_items(items)

    # ---- expand and collapse -------------------------------------------------

    @on(Tree.NodeExpanded)
    def node_expanded(self, event: Tree.NodeExpanded) -> None:
        self.load_children(event.node)
        self.refresh_label(event.node)
        self.update_subtitle()

    @on(Tree.NodeCollapsed)
    def node_collapsed(self, event: Tree.NodeCollapsed) -> None:
        self.refresh_label(event.node)
        self.update_subtitle()

    def expand_deep(self, node: TreeNode[Entry], depth: int | None) -> None:
        """Open a folder and its subfolders to the given depth. None means no limit."""
        self.load_children(node)
        node.expand()
        for child in node.children:
            entry = child.data
            if entry is None or not entry.is_dir:
                continue
            if depth is None or depth > 1:
                self.expand_deep(child, None if depth is None else depth - 1)
            else:
                child.collapse_all()

    def expand_everything(self, root: TreeNode[Entry]) -> None:
        """Open every folder except .git, level by level, up to EXPAND_ALL_LIMIT items.

        At the limit, the deepest folders stay closed. A click still opens them.
        """
        queue = [root]
        closed = 0
        shown = 1
        while queue:
            node = queue.pop(0)
            if shown >= EXPAND_ALL_LIMIT:
                node.collapse()
                closed += 1
                continue
            self.load_children(node)
            node.expand()
            shown += len(node.children)
            for child in node.children:
                entry = child.data
                if entry is None or not entry.is_dir:
                    continue
                if entry.path.name == ".git":
                    child.collapse()
                else:
                    queue.append(child)
        if closed:
            self.notify(f"The tree has {EXPAND_ALL_LIMIT:,} items. {closed:,} deep folders stay closed.",
                        timeout=4)

    def action_set_mode(self, mode: str) -> None:
        self.mode = mode
        root = self.query_one(Tree).root
        if mode == "collapse":
            for child in root.children:
                child.collapse_all()
            root.expand()
        elif mode == "level1":
            self.expand_deep(root, 2)
        else:
            self.expand_everything(root)
        for node in list(self.nodes.values()):
            if node.data is not None and node.data.is_dir:
                self.refresh_label(node)
        self.render_menu()

    @work(thread=True, group="open")
    def open_file(self, path: Path) -> None:
        """Open a file with the default app for its type, the same as a double click in Finder."""
        result = subprocess.run(["open", str(path)], capture_output=True, text=True)
        if result.returncode != 0:
            message = result.stderr.strip() or f"open stopped with code {result.returncode}"
            self.call_from_thread(self.notify, f"Cannot open {path.name}.\n{message}",
                                  severity="error", timeout=6)

    def action_next_new(self) -> None:
        """Move the cursor to the next new file, and open its folders."""
        tree = self.query_one(Tree)
        if not self.new_since:
            self.notify("No new files at the moment.", timeout=2)
            return
        targets = sorted(self.new_since, key=lambda p: str(p).casefold())
        current = tree.cursor_node.data.path if tree.cursor_node and tree.cursor_node.data else None
        later = [p for p in targets if current is None or str(p).casefold() > str(current).casefold()]
        target = (later or targets)[0]
        node = self.reveal(target)
        if node is not None:
            # The tree computes the line numbers of opened folders at the next refresh.
            def go() -> None:
                tree.move_cursor(node)
                tree.scroll_to_node(node)
            self.call_after_refresh(go)

    def reveal(self, path: Path) -> TreeNode[Entry] | None:
        try:
            parts = path.relative_to(self.root).parts
        except ValueError:
            return None
        current = self.root
        for part in parts[:-1]:
            current = current / part
            node = self.nodes.get(current)
            if node is None:
                return None
            self.load_children(node)
            node.expand()
        return self.nodes.get(path)

    # ---- new-file tracking ---------------------------------------------------

    @work(thread=True, exclusive=True, group="scan")
    def find_recent_files(self) -> None:
        """Mark files that were created in the last few minutes before the app started."""
        cutoff = time.time() - self.window
        found: dict[Path, float] = {}
        for folder, dirs, files in os.walk(self.root):
            dirs[:] = [d for d in dirs if d not in HEAVY_DIRS and self.visible(d)]
            for name in dirs + files:
                if not self.visible(name):
                    continue
                path = Path(folder) / name
                try:
                    born = path.lstat().st_birthtime
                except (OSError, AttributeError):
                    continue
                if born > cutoff:
                    found[path] = born
        self.call_from_thread(self.apply_recent, found)

    def apply_recent(self, found: dict[Path, float]) -> None:
        for path, born in found.items():
            self.new_since.setdefault(path, born)
            self.refresh_path_and_parents(path)
        self.update_subtitle()

    @work(exclusive=True, group="watch")
    async def watch_folder(self) -> None:
        watch_filter = None if self.show_all else DefaultFilter()
        async for changes in awatch(self.root, watch_filter=watch_filter, step=100):
            self.apply_changes(changes)

    def apply_changes(self, changes: set[tuple[Change, str]]) -> None:
        now = time.time()
        self.last_event = now
        for change, raw in sorted(changes, key=lambda c: len(c[1])):
            path = Path(raw)
            if path == self.root or not path.is_relative_to(self.root):
                continue
            if any(not self.visible(part) for part in path.relative_to(self.root).parts):
                continue
            if change == Change.deleted or not path.exists():
                self.remove_path(path)
            elif path in self.nodes:
                self.update_size(path)
            else:
                # FSEvents sometimes reports a new file as "modified", so a path that the
                # tree does not know is a new path.
                self.add_path(path, now)
        self.update_subtitle()

    def add_path(self, path: Path, now: float) -> None:
        try:
            st = path.lstat()
        except OSError:
            return
        is_dir = path.is_dir() and not path.is_symlink()
        self.new_since[path] = now
        parent = self.nodes.get(path.parent)
        if parent is not None and parent.data is not None and parent.data.loaded:
            self.insert_sorted(parent, Entry(path, is_dir, 0 if is_dir else st.st_size))
        self.refresh_path_and_parents(path)

    def update_size(self, path: Path) -> None:
        node = self.nodes[path]
        if node.data is None or node.data.is_dir:
            return
        try:
            node.data.size = path.lstat().st_size
        except OSError:
            return
        self.refresh_label(node)

    def remove_path(self, path: Path) -> None:
        gone = [p for p in self.nodes if p == path or p.is_relative_to(path)]
        node = self.nodes.get(path)
        for p in gone:
            self.nodes.pop(p, None)
        for p in [p for p in self.new_since if p == path or p.is_relative_to(path)]:
            del self.new_since[p]
        if node is not None:
            node.remove()
        self.refresh_path_and_parents(path.parent)

    def tick(self) -> None:
        """Update the "new" ages, and remove the mark from files older than the window."""
        now = time.time()
        expired = [p for p, born in self.new_since.items() if now - born > self.window]
        for p in expired:
            del self.new_since[p]
        for p in expired + list(self.new_since):
            self.refresh_path_and_parents(p)
        self.update_subtitle()


    # ---- restart when the script changes ------------------------------------

    @staticmethod
    def read_script_mtime() -> float:
        try:
            return SCRIPT.stat().st_mtime
        except OSError:
            return 0.0

    def check_script_changed(self) -> None:
        mtime = self.read_script_mtime()
        if mtime == self.script_mtime:
            return
        # An editor can write the file in more than one step. Wait one more second for the
        # time stamp to stay the same.
        if time.time() - mtime < 1:
            return
        self.script_mtime = mtime
        try:
            compile(SCRIPT.read_text(encoding="utf-8"), str(SCRIPT), "exec")
        except (OSError, SyntaxError, ValueError) as error:
            line = getattr(error, "lineno", None)
            where = f" (line {line})" if line else ""
            self.notify(f"The new filetree.py has an error{where}. The app did not restart.\n{error}",
                        severity="error", timeout=8)
            return
        self.save_state()
        self.exit("restart")

    def save_state(self) -> None:
        tree = self.query_one(Tree)
        cursor = tree.cursor_node
        state = {
            "mode": self.mode,
            "expanded": [str(p) for p, n in self.nodes.items() if n.is_expanded and p != self.root],
            "cursor": str(cursor.data.path) if cursor is not None and cursor.data is not None else None,
            "scroll_y": tree.scroll_y,
            "new_since": {str(p): t for p, t in self.new_since.items()},
        }
        fd, name = tempfile.mkstemp(prefix="filetree-", suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump(state, f)
        os.environ[STATE_ENV] = name

    @staticmethod
    def read_saved_state() -> dict | None:
        name = os.environ.pop(STATE_ENV, None)
        if not name:
            return None
        try:
            with open(name) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None
        finally:
            try:
                os.remove(name)
            except OSError:
                pass

    def apply_saved_state(self, state: dict) -> None:
        self.mode = state.get("mode", self.mode)
        for raw, born in state.get("new_since", {}).items():
            if Path(raw).exists():
                self.new_since[Path(raw)] = born
        # Open the parent folders before their subfolders.
        for raw in sorted(state.get("expanded", []), key=lambda r: len(Path(r).parts)):
            node = self.nodes.get(Path(raw))
            if node is not None:
                self.load_children(node)
                node.expand()
        for node in list(self.nodes.values()):
            self.refresh_label(node)
        tree = self.query_one(Tree)
        cursor = self.nodes.get(Path(state["cursor"])) if state.get("cursor") else None
        scroll_y = state.get("scroll_y", 0)

        def put_back() -> None:
            if cursor is not None:
                tree.move_cursor(cursor)
            tree.scroll_to(y=scroll_y, animate=False)

        self.call_after_refresh(put_back)
        self.notify("↻ filetree.py reloaded", timeout=2)


cli = typer.Typer(add_completion=False, rich_markup_mode="rich")


@cli.command()
def main(
    path: Path = typer.Argument(Path("."), help="The folder to show. The default is the current folder.",
                                exists=True, file_okay=False, resolve_path=True),
    minutes: float = typer.Option(5, "--minutes", "-m", min=0.1,
                                  help="How long a new file keeps its [green]new[/green] mark."),
    show_all: bool = typer.Option(False, "--all", "-a", help="Also show [bold].git[/bold] and .DS_Store."),
) -> None:
    """Show a [bold]live tree[/bold] of a folder. New files get a [green]✚ new[/green] mark.

    Click a folder to open or close it. Keys: [bold]1[/bold] collapse all, [bold]2[/bold] expand one
    level, [bold]3[/bold] expand all, [bold]n[/bold] next new file, [bold]q[/bold] quit.
    """
    result = FileTree(path, minutes, show_all).run()
    if result == "restart":
        # Run the script again through its uv line, so a change to the dependencies also applies.
        args = [str(SCRIPT), str(path), "--minutes", str(minutes)] + (["--all"] if show_all else [])
        os.execv(str(SCRIPT), args)


if __name__ == "__main__":
    cli()
