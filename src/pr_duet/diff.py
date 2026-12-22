"""New-side line map of a unified diff, and anchoring of findings onto it (docs/github.md, Diff line anchoring)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,\d+)? @@")


@dataclass(frozen=True)
class Change:
    """One run of removed and added lines in a patch, in both sides' line numbers."""

    path: str
    # the old-side lines it removes; for a pure addition, the old-side lines on either side of where it goes
    old: frozenset[int]
    # the new-side lines it adds; for a pure removal, the new-side lines on either side of it (`removed_at`)
    new: frozenset[int]
    removal: bool = False  # a pure removal: lines removed with none added in their place


@dataclass
class DiffMap:
    files: dict[str, set[int]] = field(default_factory=dict)
    added: dict[str, set[int]] = field(default_factory=dict)
    # the new-side lines on either side of a pure removal (lines removed with none added in their place), per file
    removed_at: dict[str, set[int]] = field(default_factory=dict)
    # every path the patch names: new and old sides, so a deleted file and a rename's old name too
    paths: set[str] = field(default_factory=set)
    # every run of changed lines, in patch order
    changes: list[Change] = field(default_factory=list)


def intersect_added(pr: DiffMap, delta: DiffMap) -> dict[str, set[int]]:
    """The delta lines: per file of the PR diff, the new-side lines both diffs change. A line only the delta adds came
    in with a base merge, so it is not the PR's and not in scope; a file only the delta touches is not the PR's.
    A pure removal adds no line, so the lines on either side of it (`DiffMap.removed_at`) count as changed: a
    finding a removed check or `await` caused anchors there. The brief allows either side, so a removal the delta
    makes next to a line the PR diff changes puts both sides in scope: the PR diff may show it as part of a
    replacement, with only one of them a PR line."""
    out = {
        f: (lines | pr.removed_at.get(f, set())) & (delta.added.get(f, set()) | delta.removed_at.get(f, set()))
        for f, lines in pr.added.items()
    }
    for c in delta.changes:
        if c.removal and c.path in out and c.new & (pr.added[c.path] | pr.removed_at.get(c.path, set())):
            out[c.path] |= c.new
    return out


@dataclass(frozen=True)
class Anchor:
    path: str
    line: int
    start_line: int | None
    note: str


def _strip_prefix(path: str) -> str:
    return path[2:] if path.startswith(("a/", "b/")) else path


_C_ESCAPE = re.compile(rb"\\(?:([0-7]{1,3})|(.))", re.DOTALL)
_C_ESCAPES = {
    b"a": b"\a",
    b"b": b"\b",
    b"f": b"\f",
    b"n": b"\n",
    b"r": b"\r",
    b"t": b"\t",
    b"v": b"\v",
    b"\\": b"\\",
    b'"': b'"',
}


def _unquote(path: str) -> str:
    """A header path git wrote as a C string: a path with a double quote, backslash or control character (and,
    unless core.quotePath is off, any non-ASCII byte) comes wrapped in double quotes, with \\t-style escapes and
    \\NNN octal bytes. The bytes decode as UTF-8, like the rest of the patch."""
    if len(path) < 2 or path[0] != '"' or path[-1] != '"':
        return path
    raw = path[1:-1].encode("utf-8", "surrogateescape")

    def one(m: re.Match[bytes]) -> bytes:
        if m.group(1):
            return bytes([int(m.group(1), 8) & 0xFF])
        return _C_ESCAPES.get(m.group(2), b"\\" + m.group(2))

    return _C_ESCAPE.sub(one, raw).decode("utf-8", "replace")


def parse_new_side(patch: str) -> DiffMap:
    dm = DiffMap()
    current: str | None = None
    new_line = 0
    old_line = 0
    in_hunk = False
    headers = True  # before this file's first hunk: a `--- ` line is the old-side header, not a removed `-- ` line
    run_old: set[int] = set()  # the run of changed lines so far: the old-side lines it removes
    run_new: set[int] = set()  # and the new-side lines it adds

    def border(after: bool) -> None:
        """A run of changed lines ended: record it. A pure removal also marks the new-side line before it, and the
        one after it when there is one; a pure addition gets the old-side lines around it the same way."""
        nonlocal run_old, run_new
        if (run_old or run_new) and current is not None:
            old, new, removal = set(run_old), set(run_new), not run_new
            if removal:
                new = {n for n in ({new_line - 1, new_line} if after else {new_line - 1}) if n >= 1}
                dm.removed_at.setdefault(current, set()).update(new)
            elif not old:
                old = {n for n in ({old_line - 1, old_line} if after else {old_line - 1}) if n >= 1}
            dm.changes.append(Change(current, frozenset(old), frozenset(new), removal))
        run_old, run_new = set(), set()

    # git and GitHub count lines by "\n" only; str.splitlines would also break on \x0c, \x0b, \x1c-\x1e, \x85
    # and   inside a source line and shift every later line number. A bare \r stays inside its line.
    lines = patch.split("\n")
    if lines[-1] == "":
        lines.pop()
    for raw in lines:
        if raw.startswith("diff --git "):
            border(False)
            current, in_hunk, headers = None, False, True
            continue
        if raw.startswith("rename from ") and headers:
            dm.paths.add(_unquote(raw[len("rename from ") :].strip()))
            continue
        if raw.startswith("rename to "):
            current = _unquote(raw[len("rename to ") :].strip())
            dm.paths.add(current)
            dm.files.setdefault(current, set())
            dm.added.setdefault(current, set())
            continue
        # Inside a hunk a line starting with "+++ " is an added source line (`++ i;`), not the next file header:
        # every file header is preceded by `diff --git`, which ends the hunk.
        if raw.startswith("--- ") and headers:
            source = raw[4:].split("\t")[0].strip()
            if source != "/dev/null":
                dm.paths.add(_strip_prefix(_unquote(source)))
            continue
        if raw.startswith("+++ ") and not in_hunk:
            target = (
                raw[4:].split("\t")[0].strip()
            )  # a real tab (git adds one after a name with spaces) is escaped inside quotes
            if target == "/dev/null":
                current = None
            else:
                current = _strip_prefix(_unquote(target))
                dm.files.setdefault(current, set())
                dm.added.setdefault(current, set())
                dm.paths.add(current)
            in_hunk = False
            continue
        if raw.startswith("Binary files "):
            current = None
            continue
        m = _HUNK.match(raw)
        if m:
            border(False)
            # an empty old side (`-k,0`) starts after old line k; any other starts at it
            old_line = int(m.group(1)) + (1 if m.group(2) == "0" else 0)
            new_line = int(m.group(3))
            in_hunk, headers = current is not None, False
            continue
        if not in_hunk or current is None:
            continue
        if raw.startswith("\\"):
            continue
        if raw.startswith("+"):
            # removed lines followed by added ones: a replacement, anchored on the added lines
            run_new.add(new_line)
            dm.files[current].add(new_line)
            dm.added[current].add(new_line)
            new_line += 1
        elif raw.startswith("-"):
            run_old.add(old_line)
            old_line += 1
        else:  # context line (starts with a space, or is empty on a trailing blank)
            border(True)
            dm.files[current].add(new_line)
            new_line += 1
            old_line += 1
    border(False)
    return dm


def anchor(dm: DiffMap, file: str, line_start: int, line_end: int) -> Anchor | None:
    lines = dm.files.get(file)
    if not lines:
        return None
    wanted = range(line_start, line_end + 1)
    if all(n in lines for n in wanted):
        return Anchor(file, line_end, line_start if line_end > line_start else None, "")
    candidates = dm.added.get(file) or lines
    nearest = min(sorted(candidates), key=lambda n: abs(n - line_start))
    note = f"reported at lines {line_start}-{line_end}, outside the diff; anchored to the nearest changed line"
    return Anchor(file, nearest, None, note)
