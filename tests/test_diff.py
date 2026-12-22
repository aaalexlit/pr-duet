from pathlib import Path

import pytest

from pr_duet.diff import Anchor, DiffMap, anchor, intersect_added, parse_new_side


@pytest.fixture
def dm(fixtures: Path) -> DiffMap:
    return parse_new_side((fixtures / "sample.patch").read_text())


def test_parses_hunks_context_and_added(dm: DiffMap):
    assert dm.files["src/app/retry.py"] == {8, 9, 10, 11, 12, 13, 14, 15, 30, 31, 32, 33}
    assert dm.added["src/app/retry.py"] == {10, 11, 32, 33}
    assert dm.files["src/app/new.py"] == {1, 2} and dm.added["src/app/new.py"] == {1, 2}


def test_skips_deleted_binary_and_rename_only(dm: DiffMap):
    assert "src/app/old.py" not in dm.files
    assert "assets/logo.png" not in dm.files
    assert "src/app/moved_to.py" in dm.files and dm.files["src/app/moved_to.py"] == set()
    assert "src/app/moved_from.py" not in dm.files


def test_added_line_starting_with_plus_plus_is_hunk_content_not_a_header():
    patch = (
        "diff --git a/x.cpp b/x.cpp\n--- a/x.cpp\n+++ b/x.cpp\n"
        "@@ -1,2 +1,3 @@\n int i = 0;\n+++ i;\n return i;\n"
        "@@ -10,1 +11,2 @@\n int j;\n+-- j;\n"
    )
    dm = parse_new_side(patch)
    assert set(dm.files) == {"x.cpp"}
    assert dm.added["x.cpp"] == {2, 12}
    assert dm.files["x.cpp"] == {1, 2, 3, 11, 12}


def test_c_quoted_header_paths_are_decoded():
    # git writes a path with a double quote, backslash, control character or (with core.quotePath on) a non-ASCII
    # byte as a C string: wrapped in double quotes, \t-style escapes, \NNN octal bytes ("\320\277" is п in UTF-8)
    patch = (
        'diff --git "a/\\320\\277.md" "b/\\320\\277.md"\n--- "a/\\320\\277.md"\n+++ "b/\\320\\277.md"\n'
        "@@ -1 +1,2 @@\n a\n+b\n"
        'diff --git a/q.md "b/t\\tq\\"u\\\\o.md"\nsimilarity index 100%\nrename from q.md\nrename to "t\\tq\\"u\\\\o.md"\n'
        'diff --git a/s.md "b/s\\"p.md"\n--- a/s.md\n+++ "b/s\\"p.md"\n@@ -1 +1 @@\n-x\n+y\n'
    )
    dm = parse_new_side(patch)
    assert set(dm.files) == {"п.md", 't\tq"u\\o.md', 's"p.md'}
    assert dm.files["п.md"] == {1, 2} and dm.added["п.md"] == {2}
    assert dm.added['s"p.md'] == {1}
    assert anchor(dm, "п.md", 2, 2) == Anchor("п.md", 2, None, "")


def test_lines_break_on_newline_only():
    # str.splitlines also breaks on \x0c, \x0b, \x1c-\x1e, \x85 and  ; git and GitHub count \n only
    head = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
    dm = parse_new_side(head + "@@ -1,3 +1,4 @@\n a\n+\x0c\n b\n+c\n")
    assert dm.files["x.py"] == {1, 2, 3, 4} and dm.added["x.py"] == {2, 4}
    dm = parse_new_side(head + "@@ -1,2 +1,4 @@\n a\n+x y\n+p\x85q\n b\n")
    assert dm.files["x.py"] == {1, 2, 3, 4} and dm.added["x.py"] == {2, 3}
    # a bare carriage return inside a line is not a line break either
    dm = parse_new_side(head + "@@ -1,2 +1,3 @@\n a\n+x\ry\n b\n")
    assert dm.files["x.py"] == {1, 2, 3} and dm.added["x.py"] == {2}
    # CRLF files keep their \r on every content line; headers and hunk marks still parse
    dm = parse_new_side(head + "@@ -1,2 +1,3 @@\n a\r\n+b\r\n c\r\n")
    assert dm.files["x.py"] == {1, 2, 3} and dm.added["x.py"] == {2}


def test_pure_deletion_hunk_keeps_context_only(dm: DiffMap):
    assert dm.files["src/app/shrunk.py"] == {1, 2, 3}
    assert dm.added["src/app/shrunk.py"] == set()
    assert dm.removed_at["src/app/shrunk.py"] == {1, 2}  # `import sys` sat between new lines 1 and 2


def test_paths_name_deleted_files_and_old_rename_names(dm: DiffMap):
    assert dm.paths == {
        "src/app/retry.py",
        "src/app/new.py",
        "src/app/old.py",
        "src/app/moved_from.py",
        "src/app/moved_to.py",
        "src/app/shrunk.py",
    }


def test_a_removed_line_in_a_deleted_file_is_not_a_header():
    patch = "diff --git a/q.sql b/q.sql\ndeleted file mode 100644\n--- a/q.sql\n+++ /dev/null\n@@ -1,2 +0,0 @@\n--- x\n-select 1;\n"
    assert parse_new_side(patch).paths == {"q.sql"}


def test_removed_at_marks_pure_removals_only():
    patch = (
        "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
        "@@ -1,5 +1,4 @@\n a\n-b\n c\n-d\n+D\n e\n"
        "@@ -20,2 +19,1 @@\n y\n-z\n"
    )
    dm = parse_new_side(patch)
    # b removed between new lines 1 and 2; d replaced by D (anchored on D, line 3); z removed at the end of the file
    assert dm.removed_at == {"x.py": {1, 2, 19}} and dm.added["x.py"] == {3}


def test_exact_single_and_multi_line_anchor(dm: DiffMap):
    assert anchor(dm, "src/app/retry.py", 10, 10) == Anchor("src/app/retry.py", 10, None, "")
    assert anchor(dm, "src/app/retry.py", 12, 14) == Anchor("src/app/retry.py", 14, 12, "")


def test_outside_diff_snaps_to_nearest_added_line(dm: DiffMap):
    a = anchor(dm, "src/app/retry.py", 20, 22)
    assert a.line == 11 and a.start_line is None
    assert a.note == "reported at lines 20-22, outside the diff; anchored to the nearest changed line"
    assert anchor(dm, "src/app/retry.py", 40, 40).line == 33
    assert anchor(dm, "src/app/retry.py", 9, 10).line == 10  # partly in diff still snaps to one line


def test_file_with_no_added_lines_uses_context(dm: DiffMap):
    assert anchor(dm, "src/app/shrunk.py", 10, 10).line == 3


def test_unknown_or_empty_file_returns_none(dm: DiffMap):
    assert anchor(dm, "src/app/old.py", 1, 1) is None
    assert anchor(dm, "assets/logo.png", 1, 1) is None
    assert anchor(dm, "src/app/moved_to.py", 1, 1) is None
    assert anchor(dm, "nope.py", 1, 1) is None


def test_empty_patch():
    assert parse_new_side("") == DiffMap({}, {})


def test_intersect_added_anchors_a_pure_removal_on_its_neighbours():
    pr = DiffMap(files={"a.py": set(range(1, 11))}, added={"a.py": set(range(1, 11))})
    # the delta removed a null check between lines 4 and 5 of the PR's own code
    delta = DiffMap(files={"a.py": {3, 4, 5, 6}}, added={"a.py": set()}, removed_at={"a.py": {4, 5}})
    assert intersect_added(pr, delta) == {"a.py": {4, 5}}
    # a removal of base code the PR already removed next to: the PR's own removal border counts too
    pr = DiffMap(files={"a.py": {1, 2}}, added={"a.py": set()}, removed_at={"a.py": {1, 2}})
    assert intersect_added(pr, delta) == {"a.py": set()}
    pr = DiffMap(files={"a.py": {4, 5}}, added={"a.py": set()}, removed_at={"a.py": {4, 5}})
    assert intersect_added(pr, delta) == {"a.py": {4, 5}}


def test_intersect_added_puts_both_sides_of_a_removal_next_to_a_pr_line_in_scope():
    from pr_duet.diff import Change

    # base `def h` / `check` / `return`; the PR added `log` after `check`, then the delta removed `check`. The PR
    # diff shows `-check +log` (a replacement: line 2 only); the delta, a pure removal between lines 1 and 2.
    pr = DiffMap(files={"m.py": {1, 2, 3}}, added={"m.py": {2}})
    delta = DiffMap(
        files={"m.py": {1, 2, 3}},
        added={"m.py": set()},
        removed_at={"m.py": {1, 2}},
        changes=[Change("m.py", frozenset({2}), frozenset({1, 2}), removal=True)],
    )
    assert intersect_added(pr, delta) == {"m.py": {1, 2}}
    # a removal with no PR line beside it (a base merge) stays out
    far = DiffMap(files={"m.py": {8, 9}}, added={"m.py": set()}, removed_at={"m.py": {8, 9}})
    far.changes = [Change("m.py", frozenset({9}), frozenset({8, 9}), removal=True)]
    assert intersect_added(pr, far) == {"m.py": set()}


def test_intersect_added_keeps_only_pr_lines():
    pr = DiffMap(files={"a.py": {1, 2, 3}, "b.py": {1}}, added={"a.py": {2, 3}, "b.py": {1}})
    delta = DiffMap(files={"a.py": {3, 4}, "c.py": {1}}, added={"a.py": {3, 4}, "c.py": {1}})
    # 4 came in from a base merge (not in the PR diff); c.py is not in the PR diff; b.py is not in the delta
    assert intersect_added(pr, delta) == {"a.py": {3}, "b.py": set()}


def test_changes_hold_each_run_in_both_sides_line_numbers():
    from pr_duet.diff import Change

    patch = (
        "diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n"
        "@@ -9,5 +9,4 @@\n l9\n l10\n-validate(x)\n l12\n l13\n"
        "@@ -20,3 +19,4 @@\n l20\n-old\n+new\n+more\n l22\n"
        "@@ -30,2 +30,3 @@\n l30\n+added\n l31\n"
    )
    dm = parse_new_side(patch)
    assert dm.changes == [
        Change("m.py", frozenset({11}), frozenset({10, 11}), removal=True),
        Change("m.py", frozenset({21}), frozenset({20, 21})),
        Change("m.py", frozenset({30, 31}), frozenset({31})),
    ]
    assert dm.removed_at == {"m.py": {10, 11}}
