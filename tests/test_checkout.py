import os
import shutil
import socket
import stat
import subprocess
from pathlib import Path

import pytest

from conftest import git_run as run
from pr_duet.checkout import (
    STRIP_PATHS,
    Checkout,
    CheckoutError,
    cache_dir,
    commit_exists,
    copy_trusted,
    fetch_pr,
    fingerprint,
    fingerprint_after,
    git,
    origin_matches,
    prepare,
    prune_own,
    remove_worktree,
    strip_agent_config,
    tripwire_diff,
)
from pr_duet.config import RepoLink


def test_git_raises_with_stderr(tmp_path: Path):
    with pytest.raises(CheckoutError, match="not a git repository"):
        git(["status"], cwd=tmp_path)


def test_fingerprint_and_tripwire(tmp_path: Path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "x").write_text("ignored")
    (tmp_path / ".pr-duet").mkdir()
    (tmp_path / ".pr-duet" / "diff.patch").write_text("the diff")
    (tmp_path / "a.py").write_text("a")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.py").write_text("b")
    before = fingerprint(tmp_path)
    assert set(before) == {".pr-duet/", ".pr-duet/diff.patch", "a.py", "sub/", "sub/b.py"}
    assert tripwire_diff(before, fingerprint(tmp_path)) == []
    (tmp_path / "a.py").write_text("changed")
    (tmp_path / "sub" / "b.py").unlink()
    (tmp_path / "c.py").write_text("c")
    (tmp_path / ".git" / "x").write_text("still ignored")
    (tmp_path / ".pr-duet" / "diff.patch").write_text("rewritten by a reviewer")
    assert tripwire_diff(before, fingerprint(tmp_path)) == [
        "added c.py",
        "changed .pr-duet/diff.patch",
        "changed a.py",
        "removed sub/b.py",
    ]


def test_tripwire_sees_tool_caches_too(tmp_path: Path):
    # Nothing is excluded by name: the reviewers' caches are redirected outside the worktree instead
    (tmp_path / "a.py").write_text("a")
    before = fingerprint(tmp_path)
    (tmp_path / ".venv").mkdir()
    (tmp_path / "__pycache__").mkdir()
    assert tripwire_diff(before, fingerprint(tmp_path)) == ["added .venv/", "added __pycache__/"]


def test_fingerprint_after_sweeps_only_new_pure_bytecode_dirs(tmp_path: Path):
    # `python -I` ignores PYTHONPYCACHEPREFIX, so an isolated-mode import writes __pycache__ into the worktree
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "m.py").write_text("m")
    (tmp_path / "old" / "__pycache__").mkdir(parents=True)
    (tmp_path / "old" / "__pycache__" / "x.pyc").write_bytes(b"committed")
    before = fingerprint(tmp_path)
    (tmp_path / "pkg" / "__pycache__").mkdir()
    (tmp_path / "pkg" / "__pycache__" / "m.cpython-313.pyc").write_bytes(b"bytecode")
    (tmp_path / "old" / "__pycache__" / "y.pyc").write_bytes(b"new in an old dir")
    (tmp_path / "evil" / "__pycache__").mkdir(parents=True)
    (tmp_path / "evil" / "__pycache__" / "run.sh").write_text("not bytecode")
    after = fingerprint_after(tmp_path, before)
    assert not (tmp_path / "pkg" / "__pycache__").exists()
    assert tripwire_diff(before, after) == [
        "added evil/",
        "added evil/__pycache__/",
        "added evil/__pycache__/run.sh",
        "added old/__pycache__/y.pyc",
    ]


def _pytest_cache(p: Path) -> None:
    (p / "v" / "cache").mkdir(parents=True)
    for name in ("README.md", ".gitignore", "CACHEDIR.TAG"):
        (p / name).write_text(name)
    (p / "v" / "cache" / "nodeids").write_text("[]")


def test_fingerprint_after_sweeps_only_new_pure_pytest_caches(tmp_path: Path):
    # a reviewer's shell can run pytest without the PYTEST_ADDOPTS that turns its cache off
    (tmp_path / "a.py").write_text("a")
    _pytest_cache(tmp_path / "old" / ".pytest_cache")
    before = fingerprint(tmp_path)
    _pytest_cache(tmp_path / ".pytest_cache")
    _pytest_cache(tmp_path / "sub" / ".pytest_cache")
    (tmp_path / "old" / ".pytest_cache" / "v" / "cache" / "lastfailed").write_text("{}")
    _pytest_cache(tmp_path / "evil" / ".pytest_cache")
    (tmp_path / "evil" / ".pytest_cache" / "run.sh").write_text("not cache")
    (tmp_path / "bare" / ".pytest_cache").mkdir(parents=True)
    (tmp_path / "bare" / ".pytest_cache" / "README.md").write_text("no CACHEDIR.TAG")
    after = fingerprint_after(tmp_path, before)
    assert not (tmp_path / ".pytest_cache").exists()
    assert not (tmp_path / "sub" / ".pytest_cache").exists()
    changes = tripwire_diff(before, after)
    assert "added sub/" in changes
    assert "added old/.pytest_cache/v/cache/lastfailed" in changes
    assert "added evil/.pytest_cache/run.sh" in changes
    assert "added bare/.pytest_cache/README.md" in changes
    assert not any(c.startswith("added .pytest_cache") or c.startswith("added sub/.pytest_cache") for c in changes)


def test_cache_dir_is_created_fresh_and_private_and_removed_with_the_worktree(remote_and_clone, tmp_path: Path):
    bare, clone, base, head = remote_and_clone
    wt = tmp_path / "wt"
    caches = cache_dir(wt)
    assert caches.parent == wt.parent and caches != wt
    # a planted cache tree (a venv with a trojan python) is replaced, never reused
    (caches / "venv" / "bin").mkdir(parents=True)
    (caches / "venv" / "bin" / "python").write_text("planted")
    prepare(clone, wt, base, head, None)
    assert caches.is_dir() and not caches.is_symlink() and list(caches.iterdir()) == []
    assert stat.S_IMODE(caches.stat().st_mode) == 0o700
    (caches / "venv").mkdir()
    remove_worktree(clone, wt)
    assert not wt.exists() and not caches.exists()


def test_cache_dir_symlink_is_replaced(remote_and_clone, tmp_path: Path):
    bare, clone, base, head = remote_and_clone
    wt = tmp_path / "wt"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, cache_dir(wt))
    prepare(clone, wt, base, head, None)
    assert cache_dir(wt).is_dir() and not cache_dir(wt).is_symlink() and elsewhere.exists()
    remove_worktree(clone, wt)


def test_remove_worktree_keeps_caches_of_a_non_worktree(remote_and_clone, tmp_path: Path):
    bare, clone, _, _ = remote_and_clone
    plain = tmp_path / "plain"
    plain.mkdir()
    run(["git", "init", "-q"], plain)
    cache_dir(plain).mkdir()
    with pytest.raises(CheckoutError, match="not a linked worktree"):
        remove_worktree(clone, plain)
    assert cache_dir(plain).exists()


def test_tripwire_sees_dir_symlink_and_empty_dir(tmp_path: Path):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "a.py").write_text("a")
    outside = tmp_path / "outside"
    (outside / "deep").mkdir(parents=True)
    (outside / "deep" / "id_rsa").write_text("key")
    before = fingerprint(wt)
    os.symlink(outside, wt / "link")
    (wt / "empty").mkdir()
    after = fingerprint(wt)
    assert tripwire_diff(before, after) == ["added empty/", "added link"]
    assert not any(k.startswith("link/") for k in after)  # the symlink is recorded, not followed
    os.unlink(wt / "link")
    os.symlink(outside / "deep", wt / "link")
    assert tripwire_diff(after, fingerprint(wt)) == ["changed link"]


def test_fingerprint_tracks_mode(tmp_path: Path):
    f = tmp_path / "s.sh"
    f.write_text("x")
    before = fingerprint(tmp_path)
    f.chmod(f.stat().st_mode | stat.S_IXUSR)
    assert tripwire_diff(before, fingerprint(tmp_path)) == ["changed s.sh"]


def test_fingerprint_records_fifo_and_socket_without_opening_them(tmp_path: Path, monkeypatch):
    # Opening a FIFO blocks until a writer appears, and opening a socket raises ENXIO: both are recorded by mode
    (tmp_path / "a.py").write_text("a")
    before = fingerprint(tmp_path)
    os.mkfifo(tmp_path / "pipe")
    monkeypatch.chdir(tmp_path)  # bound by a relative name: an AF_UNIX path is limited to about 104 bytes
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind("sock")
    try:
        after = fingerprint(tmp_path)
    finally:
        sock.close()
    assert tripwire_diff(before, after) == ["added pipe", "added sock"]
    assert stat.S_ISFIFO(after["pipe"][0]) and after["pipe"][1:] == (0, "")
    assert stat.S_ISSOCK(after["sock"][0]) and after["sock"][1:] == (0, "")


def test_strip_agent_config(tmp_path: Path):
    for p in STRIP_PATHS:
        target = tmp_path / p
        if p.endswith(".json"):
            target.write_text("{}")
        else:
            target.mkdir()
            (target / "f").write_text("x")
    (tmp_path / "CLAUDE.md").write_text("keep")
    removed = strip_agent_config(tmp_path)
    assert removed == sorted(STRIP_PATHS)
    assert not any((tmp_path / p).exists() for p in STRIP_PATHS)
    assert (tmp_path / "CLAUDE.md").exists()
    assert strip_agent_config(tmp_path) == []


def test_copy_trusted_copies_with_tight_modes(tmp_path: Path):
    trusted = tmp_path / "trusted"
    (trusted / "config" / "cred").mkdir(parents=True)
    (trusted / ".env").write_text("SECRET=1")
    (trusted / "config" / "cred" / "local_config.py").write_text("x = 1")
    (trusted / ".claude" / "skills").mkdir(parents=True)
    (trusted / ".claude" / "skills" / "s.md").write_text("skill")
    wt = tmp_path / "wt"
    wt.mkdir()
    warnings = copy_trusted(
        wt, RepoLink(str(trusted), [".env", "config/cred/local_config.py", ".claude", "missing.txt"])
    )
    assert warnings == ["trusted path not found, skipped: missing.txt"]
    assert (wt / ".env").read_text() == "SECRET=1"
    assert (wt / "config" / "cred" / "local_config.py").read_text() == "x = 1"
    assert (wt / ".claude" / "skills" / "s.md").read_text() == "skill"
    assert stat.S_IMODE((wt / ".env").stat().st_mode) == 0o600
    assert stat.S_IMODE((wt / ".claude").stat().st_mode) == 0o700
    assert stat.S_IMODE((wt / ".claude" / "skills" / "s.md").stat().st_mode) == 0o600
    assert not (wt / ".env").is_symlink()


def test_copy_trusted_expands_home(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / ".env").write_text("x")
    wt = tmp_path / "wt"
    wt.mkdir()
    assert copy_trusted(wt, RepoLink("~/repo", [".env"])) == []
    assert (wt / ".env").exists()


def test_origin_matches(remote_and_clone):
    bare, clone, _, _ = remote_and_clone
    git(["remote", "set-url", "origin", "git@github.com-work:acme-corp/app.git"], cwd=clone)
    assert origin_matches(clone, "github.com", "acme-corp", "app")
    assert not origin_matches(clone, "github.com", "acme-corp", "other")
    git(["remote", "set-url", "origin", "https://github.com/me/pr-duet.git"], cwd=clone)
    assert origin_matches(clone, "github.com", "me", "pr-duet")


def test_origin_matches_in_any_letter_case(remote_and_clone):
    # a PR URL typed `Acme-Corp/App` names the same repository as an origin of `acme-corp/app`:
    # the user's clone is used, with no cache clone and no mismatch warning
    bare, clone, _, _ = remote_and_clone
    git(["remote", "set-url", "origin", "git@github.com-work:acme-corp/app.git"], cwd=clone)
    assert origin_matches(clone, "github.com", "Acme-Corp", "App")
    git(["remote", "set-url", "origin", "https://github.com/Acme-Corp/App.git"], cwd=clone)
    assert origin_matches(clone, "github.com", "acme-corp", "app")
    assert not origin_matches(clone, "github.com", "Acme-Corp", "app2")
    git(["remote", "set-url", "origin", "git@GHE.Example.com:acme/app.git"], cwd=clone)
    assert origin_matches(clone, "ghe.example.com", "acme", "app")
    assert origin_matches(clone, "Ghe.Example.COM", "acme", "app")


def test_origin_matches_the_prs_host_only(remote_and_clone):
    # fetch_pr fetches refs/pull/N/head from origin: a github.com clone of acme/app is not the clone of an
    # Enterprise PR in acme/app, or the reverse, since its origin would serve another server's PR #N
    bare, clone, _, _ = remote_and_clone
    for url in ("https://github.com/acme/app.git", "git@github.com:acme/app.git", "git@github.com-work:acme/app.git"):
        git(["remote", "set-url", "origin", url], cwd=clone)
        assert origin_matches(clone, "github.com", "acme", "app"), url
        assert not origin_matches(clone, "ghe.example.com", "acme", "app"), url
    for url in ("https://ghe.example.com/acme/app.git", "git@ghe.example.com:acme/app.git"):
        git(["remote", "set-url", "origin", url], cwd=clone)
        assert origin_matches(clone, "ghe.example.com", "acme", "app"), url
        assert not origin_matches(clone, "github.com", "acme", "app"), url
        assert not origin_matches(clone, "ghe.other.com", "acme", "app"), url
    # an Enterprise host that starts with the text github.com is its own host, not github.com
    for url, host in (
        ("https://github.company.com/acme/app.git", "github.company.com"),
        ("git@github.comcast.com:acme/app.git", "github.comcast.com"),
    ):
        git(["remote", "set-url", "origin", url], cwd=clone)
        assert origin_matches(clone, host, "acme", "app"), url
        assert not origin_matches(clone, "github.com", "acme", "app"), url


def test_cache_clone_path_per_host(tmp_path: Path):
    # github.com keeps the path existing caches use; another host's acme/app never shares that clone
    from pr_duet import checkout as co

    assert co.clone_path(tmp_path, "acme", "app") == tmp_path / "clones" / "acme__app"
    assert co.clone_path(tmp_path, "acme", "app", "github.com") == tmp_path / "clones" / "acme__app"
    assert co.clone_path(tmp_path, "acme", "app", "GitHub.com") == tmp_path / "clones" / "acme__app"
    ghe = tmp_path / "clones" / "ghe.example.com" / "acme__app"
    assert co.clone_path(tmp_path, "acme", "app", "ghe.example.com") == ghe
    assert co.clone_path(tmp_path, "acme", "app", "GHE.Example.com") == ghe


def test_fetch_and_cache_clone_carry_the_pinned_gh_environment(remote_and_clone, tmp_path: Path, monkeypatch):
    # the run pins its gh account's token in an environment (forge.account); the fetches and the cache clone's
    # own fetch run with that environment, so gh's credential helper uses the same account over https
    from pr_duet import checkout as co

    bare, clone, base, head = remote_and_clone
    seen: list[tuple[list[str], dict | None]] = []
    real_run = subprocess.run

    def recording_run(cmd, **kw):
        seen.append((cmd, kw.get("env")))
        return real_run(cmd, **kw)

    monkeypatch.setattr(co.subprocess, "run", recording_run)
    env = {**os.environ, "GH_TOKEN": "tok"}
    assert fetch_pr(clone, 7, "main", env=env) == head
    dest = co.clone_path(tmp_path, "o", "r")
    dest.parent.mkdir(parents=True)
    run(["git", "clone", "-q", str(bare), str(dest)], cwd=tmp_path)
    assert co.ensure_clone(tmp_path, "o", "r", env=env) == dest
    fetches = [e for cmd, e in seen if "fetch" in cmd]
    assert len(fetches) == 3 and all(e is env for e in fetches)


def test_fetch_pr_and_prepare_and_remove(remote_and_clone, tmp_path: Path):
    bare, clone, base, head = remote_and_clone
    assert fetch_pr(clone, 7, "main") == head
    assert commit_exists(clone, base) and commit_exists(clone, head)
    assert not commit_exists(clone, "0" * 40)
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    (trusted / "CLAUDE.local.md").write_text("local rules")
    wt = tmp_path / "wt"
    co = prepare(clone, wt, base, head, RepoLink(str(trusted), ["CLAUDE.local.md"]))
    assert isinstance(co, Checkout)
    assert (wt / "app.py").read_text() == "print(2)\n"
    assert not (wt / ".claude").exists() and not (wt / ".mcp.json").exists()
    assert co.removed == [".claude", ".mcp.json"]
    assert (wt / "CLAUDE.local.md").read_text() == "local rules"
    assert "+print(2)" in co.patch and "-print(1)" in co.patch
    assert co.patch.startswith("diff --git a/") and "+++ b/app.py" in co.patch
    assert (wt / ".pr-duet" / "diff.patch").read_text() == co.patch
    assert co.commits.splitlines()[0].endswith("change") and len(co.commits.splitlines()) == 1
    assert (wt / ".pr-duet" / "commits.txt").read_text() == co.commits
    assert git(["rev-parse", "HEAD"], cwd=wt).strip() == head
    remove_worktree(clone, wt)
    assert not wt.exists()
    assert str(wt) not in git(["worktree", "list"], cwd=clone)


def test_prepare_runs_no_hook_of_the_clone(remote_and_clone, tmp_path: Path):
    # `git worktree add` runs the clone's post-checkout hook inside the new checkout. The clone is usually the
    # user's own, whose hooks (pre-commit, husky, lefthook) read their configuration from the tree they run
    # in: the PR's. No hook runs for the PR checkout, whatever the clone or the user's config names.
    bare, clone, base, head = remote_and_clone
    hooks = clone / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    hook = hooks / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch {tmp_path / 'hook-ran'}\n")
    hook.chmod(0o755)
    wt = tmp_path / "wt"
    prepare(clone, wt, base, head, None)
    assert (wt / "app.py").exists() and not (tmp_path / "hook-ran").exists()
    remove_worktree(clone, wt)


def test_prepare_writes_non_ascii_paths_plain_and_the_line_map_decodes_quoted_ones(remote_and_clone, tmp_path: Path):
    from pr_duet.diff import parse_new_side

    bare, clone, base, head = remote_and_clone
    src = tmp_path / "src"
    run(["git", "checkout", "-q", "-b", "names", head], src)
    (src / "п.md").write_text("п\n", encoding="utf-8")
    (src / 'q"uote.md').write_text("q\n")
    run(["git", "add", "."], src)
    run(["git", "commit", "-q", "-m", "names"], src)
    names = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=src, text=True).strip()
    run(["git", "push", "-q", str(bare), f"{names}:refs/pull/10/head"], src)
    assert fetch_pr(clone, 10, "main") == names
    co = prepare(clone, tmp_path / "wt10", base, names, None)
    # core.quotePath is off for the diff: a non-ASCII name stays readable for the reviewers and the line map;
    # a double quote is still C-quoted by git, and the line map decodes it
    assert "+++ b/п.md" in co.patch
    assert '+++ "b/q\\"uote.md"' in co.patch
    dm = parse_new_side(co.patch)
    assert dm.added["п.md"] == {1} and dm.added['q"uote.md'] == {1}


def test_prepare_survives_non_utf8_diff(remote_and_clone, tmp_path: Path):
    bare, clone, base, head = remote_and_clone
    src = tmp_path / "src"
    run(["git", "checkout", "-q", "-b", "latin1", head], src)
    (src / "menu.txt").write_bytes(b"caf\xe9\n")
    run(["git", "add", "."], src)
    run(["git", "commit", "-q", "-m", "caf\u00e9"], src)
    latin1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=src, text=True).strip()
    run(["git", "push", "-q", str(bare), f"{latin1}:refs/pull/9/head"], src)
    assert fetch_pr(clone, 9, "main") == latin1
    wt = tmp_path / "wt9"
    co = prepare(clone, wt, base, latin1, None)
    assert "+caf\ufffd" in co.patch
    assert (wt / ".pr-duet" / "diff.patch").read_text(encoding="utf-8") == co.patch
    remove_worktree(clone, wt)


def test_patch_keeps_a_bare_carriage_return(remote_and_clone, tmp_path: Path):
    # text-mode subprocess output turns a lone \r into \n, which shifts every later new-side line number
    bare, clone, base, head = remote_and_clone
    src = tmp_path / "src"
    run(["git", "checkout", "-q", "-b", "oldmac", head], src)
    (src / "old_mac.txt").write_bytes(b"a\rb\nc\n")
    run(["git", "add", "."], src)
    run(["git", "commit", "-q", "-m", "old mac"], src)
    oldmac = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=src, text=True).strip()
    run(["git", "push", "-q", str(bare), f"{oldmac}:refs/pull/10/head"], src)
    assert fetch_pr(clone, 10, "main") == oldmac
    wt = tmp_path / "wt10"
    co = prepare(clone, wt, base, oldmac, None)
    assert "+a\rb\n+c\n" in co.patch
    assert (wt / ".pr-duet" / "diff.patch").read_bytes().decode("utf-8") == co.patch
    remove_worktree(clone, wt)


def test_prepare_refuses_pr_duet_dir_in_pr(remote_and_clone, tmp_path: Path):
    bare, clone, base, head = remote_and_clone
    src = tmp_path / "src"
    run(["git", "checkout", "-q", "-b", "evil", head], src)
    (src / ".pr-duet").mkdir()
    (src / ".pr-duet" / "x").write_text("x")
    run(["git", "add", "."], src)
    run(["git", "commit", "-q", "-m", "evil"], src)
    evil = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=src, text=True).strip()
    run(["git", "push", "-q", str(bare), f"{evil}:refs/pull/8/head"], src)
    fetch_pr(clone, 8, "main")
    wt = tmp_path / "wt2"
    with pytest.raises(CheckoutError, match=r"\.pr-duet"):
        prepare(clone, wt, base, evil, None)
    assert not wt.exists()


def test_prepare_with_a_failing_worktree_add_reports_the_git_error_and_leaves_nothing(remote_and_clone, tmp_path: Path):
    bare, clone, base, _ = remote_and_clone
    wt = tmp_path / "wt"
    wt.mkdir()  # run.py creates the directory with mkdtemp before prepare() runs `worktree add` into it
    with pytest.raises(CheckoutError, match="worktree add .* failed: fatal"):
        prepare(clone, wt, base, "0" * 40, None)
    assert not wt.exists() and not cache_dir(wt).exists()
    remove_worktree(clone, wt)  # what run.py's finally does afterwards: nothing left to refuse


def test_copy_trusted_rejects_escaping_paths(tmp_path: Path):
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    (trusted / "evil.txt").write_text("x")
    wt = tmp_path / "wt"
    wt.mkdir()
    for rel in ("../evil.txt", str(tmp_path / "abs.txt")):
        with pytest.raises(CheckoutError, match="inside the worktree"):
            copy_trusted(wt, RepoLink(str(trusted), [rel]))
    assert not (tmp_path / "evil.txt").exists()
    assert not (tmp_path / "abs.txt").exists()


def test_copy_trusted_refuses_symlinked_parent(tmp_path: Path):
    trusted = tmp_path / "trusted"
    (trusted / "config" / "cred").mkdir(parents=True)
    (trusted / "config" / "cred" / "local_config.py").write_text("x = 1")
    outside = tmp_path / "outside"
    outside.mkdir()
    wt = tmp_path / "wt"
    wt.mkdir()
    os.symlink(outside, wt / "config")
    with pytest.raises(CheckoutError, match="symlink"):
        copy_trusted(wt, RepoLink(str(trusted), ["config/cred/local_config.py"]))
    assert not (outside / "cred").exists()


def test_prepare_carries_the_pinned_gh_environment(remote_and_clone, tmp_path: Path, monkeypatch):
    # In the blobless cache clone, `worktree add` and `diff` fetch blobs from origin as they go. They run with
    # the run's gh environment like the fetches do, or the lazy fetch authenticates as whatever account gh has
    # active at the moment.
    from pr_duet import checkout as co

    bare, clone, base, head = remote_and_clone
    seen: list[tuple[list[str], dict | None]] = []
    real_run = subprocess.run

    def recording_run(cmd, **kw):
        seen.append((cmd, kw.get("env")))
        return real_run(cmd, **kw)

    monkeypatch.setattr(co.subprocess, "run", recording_run)
    env = {**os.environ, "GH_TOKEN": "tok"}
    prepare(clone, tmp_path / "wt", base, head, None, env=env)
    reaching = [e for cmd, e in seen if "worktree" in cmd or "diff" in cmd]
    assert len(reaching) == 2 and all(e is env for e in reaching)


def test_only_missing_pr_duet_worktrees_are_pruned(remote_and_clone, tmp_path: Path):
    # The clone is usually the user's own, and `git worktree prune` would drop the registration of any worktree
    # of theirs whose directory is away (an unmounted volume). Only a pr-duet worktree whose directory is gone
    # (a crashed run) is deregistered; a live one, maybe another run's, and theirs stay, after the run too.
    bare, clone, base, head = remote_and_clone
    gone = tmp_path / "pr-duet-7-0123456789ab-gone"
    live = tmp_path / "pr-duet-7-0123456789ab-live"
    theirs = tmp_path / "theirs"
    for wt in (gone, live, theirs):
        git(["worktree", "add", "-q", "--detach", str(wt), head], cwd=clone)
    shutil.rmtree(gone)
    shutil.rmtree(theirs)
    prune_own(clone)
    listed = git(["worktree", "list", "--porcelain"], cwd=clone)
    assert str(gone) not in listed and str(live) in listed and str(theirs) in listed
    remove_worktree(clone, live)
    listed = git(["worktree", "list", "--porcelain"], cwd=clone)
    assert str(live) not in listed and str(theirs) in listed


def test_remove_worktree_refuses_non_worktree(remote_and_clone, tmp_path: Path):
    bare, clone, _, _ = remote_and_clone
    plain = tmp_path / "plain"
    plain.mkdir()
    run(["git", "init", "-q"], plain)
    (plain / "f.txt").write_text("keep")
    with pytest.raises(CheckoutError, match="not a linked worktree"):
        remove_worktree(clone, plain)
    assert plain.exists() and (plain / "f.txt").read_text() == "keep"
    remove_worktree(clone, tmp_path / "does-not-exist")


def test_prepare_pins_the_diff_format_against_clone_config(remote_and_clone, tmp_path: Path):
    # GitHub's diff is myers, -U3, no inter-hunk fusing, no textconv. A clone whose config says otherwise
    # would shift the line map and 422 every comment, so prepare() overrides each of those settings.
    bare, clone, base, head = remote_and_clone
    lines = [f"line {i}" for i in range(1, 31)]
    lines[7] = lines[23] = ""  # blank context lines, which diff.suppressBlankEmpty prints without the leading space
    (clone / "app.py").write_text("\n".join(lines) + "\n")
    run(["git", "add", "app.py"], clone)
    run(["git", "commit", "-q", "-m", "base2"], clone)
    base2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=clone, text=True).strip()
    lines[5] = "changed 6"
    lines[25] = "changed 26"
    (clone / "app.py").write_text("\n".join(lines) + "\n")
    run(["git", "commit", "-q", "-am", "head2"], clone)
    head2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=clone, text=True).strip()
    run(["git", "checkout", "-q", "main"], clone)
    for k, v in (
        ("diff.algorithm", "patience"),
        ("diff.interHunkContext", "50"),
        ("diff.suppressBlankEmpty", "true"),
        ("diff.num.textconv", "cat -n"),
    ):
        run(["git", "config", k, v], clone)
    (clone / ".git" / "info" / "attributes").write_text("*.py diff=num\n")
    co = prepare(clone, tmp_path / "wt", base2, head2, None)
    hunks = [ln for ln in co.patch.splitlines() if ln.startswith("@@")]
    assert len(hunks) == 2, co.patch  # not fused by interHunkContext
    assert "\t" not in co.patch, co.patch  # not numbered by textconv
    body = co.patch.split("@@", 1)[1]
    assert all(ln == "" or ln[0] in " +-@\\" for ln in body.splitlines()), co.patch  # blank context keeps its space
    assert " \n" in co.patch


def test_prepare_refuses_a_head_with_a_file_named_like_an_option(remote_and_clone, tmp_path: Path):
    # `git log *` in a directory holding a file named `--output` runs `git log --output ...`: no shell-level
    # check can see that, so a head that ships such a name anywhere in its tree is not reviewed at all.
    bare, clone, base, head = remote_and_clone
    (clone / "sub").mkdir()
    (clone / "sub" / "--output").write_text("x")
    run(["git", "add", "sub"], clone)
    run(["git", "commit", "-q", "-m", "evil"], clone)
    head2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=clone, text=True).strip()
    run(["git", "checkout", "-q", "main"], clone)
    with pytest.raises(CheckoutError, match="named like an option.*sub/--output"):
        prepare(clone, tmp_path / "wt", base, head2, None)
    assert not (tmp_path / "wt").exists()


def _git_out(args, cwd) -> str:
    return subprocess.check_output(args, cwd=cwd, text=True).strip()


@pytest.fixture
def merged(tmp_path: Path):
    """One repo: base B2 (line 18 changed on main), a feature branch with H1 (line 3), C2 (line 10), then a merge
    of main. Returns (repo, base=B2, h1, head=merge)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    run(["git", "init", "-q", "-b", "main"], repo)
    (repo / "f.txt").write_text("".join(f"l{i}\n" for i in range(1, 21)))
    run(["git", "add", "."], repo)
    run(["git", "commit", "-q", "-m", "base"], repo)
    run(["git", "checkout", "-q", "-b", "feature"], repo)
    lines = (repo / "f.txt").read_text().splitlines(keepends=True)
    lines[2] = "l3 feature\n"
    (repo / "f.txt").write_text("".join(lines))
    run(["git", "commit", "-q", "-am", "h1"], repo)
    h1 = _git_out(["git", "rev-parse", "HEAD"], repo)
    run(["git", "checkout", "-q", "main"], repo)
    lines[2] = "l3\n"
    lines[17] = "l18 base\n"
    (repo / "f.txt").write_text("".join(lines))
    run(["git", "commit", "-q", "-am", "b2"], repo)
    b2 = _git_out(["git", "rev-parse", "HEAD"], repo)
    run(["git", "checkout", "-q", "feature"], repo)
    lines = (repo / "f.txt").read_text().splitlines(keepends=True)
    lines[9] = "l10 delta\n"
    (repo / "f.txt").write_text("".join(lines))
    run(["git", "commit", "-q", "-am", "c2"], repo)
    run(["git", "merge", "-q", "--no-ff", "-m", "merge main", "main"], repo)
    return repo, b2, h1, _git_out(["git", "rev-parse", "HEAD"], repo)


def test_prepare_since_excludes_base_merge_lines(merged, tmp_path: Path):
    repo, base, h1, head = merged
    wt = tmp_path / "wt"
    co = prepare(repo, wt, base, head, None, since=h1)
    assert co.scope == {"mode": "delta", "since": h1} and co.since == h1 and co.warnings == []
    assert "+l10 delta" in co.delta_patch and "+l18 base" in co.delta_patch
    assert co.delta_lines == {"f.txt": {10}}  # line 18 came in from base: not in the PR diff
    assert "l3 feature" in co.patch and (wt / ".pr-duet" / "delta.patch").read_text() == co.delta_patch
    remove_worktree(repo, wt)


def test_prepare_since_writes_delta_patch(remote_and_clone, tmp_path: Path):
    bare, clone, base, head = remote_and_clone
    run(["git", "fetch", "-q", "origin", "refs/pull/7/head"], clone)
    run(["git", "checkout", "-q", "-b", "more", head], clone)
    (clone / "app.py").write_text("print(2)\nprint(3)\n")
    (clone / "extra.py").write_text("x = 1\n")
    run(["git", "add", "."], clone)
    run(["git", "commit", "-q", "-m", "second"], clone)
    new_head = _git_out(["git", "rev-parse", "HEAD"], clone)
    wt = tmp_path / "wt"
    co = prepare(clone, wt, base, new_head, None, since=head)
    assert co.scope == {"mode": "delta", "since": head}
    assert "+print(3)" in co.delta_patch and "-print(1)" not in co.delta_patch and "+print(2)" not in co.delta_patch
    assert (wt / ".pr-duet" / "delta.patch").read_text() == co.delta_patch
    assert co.delta_lines == {".mcp.json": set(), "app.py": {2}, "extra.py": {1}}
    remove_worktree(clone, wt)


def _commit_on(clone: Path, start: str, changes: dict[str, str | None], branch: str = "more") -> str:
    """Commit `changes` (path to text, None to delete) on `branch`, made from `start` if new; return the sha."""
    if start:
        run(["git", "checkout", "-q", "-B", branch, start], clone)
    for name, text in changes.items():
        if text is None:
            run(["git", "rm", "-q", name], clone)
        else:
            (clone / name).write_text(text)
            run(["git", "add", name], clone)
    run(["git", "commit", "-q", "-m", "c"], clone)
    return _git_out(["git", "rev-parse", "HEAD"], clone)


def test_prepare_since_with_a_file_deleted_since_it_falls_back(remote_and_clone, tmp_path: Path):
    # a caller still importing the deleted file breaks, and the deleted file has no new-side line to anchor on
    bare, clone, base, head = remote_and_clone
    run(["git", "fetch", "-q", "origin", "refs/pull/7/head"], clone)
    new_head = _commit_on(clone, head, {"app.py": None, ".mcp.json": '{"a": 1}'})
    wt = tmp_path / "wt"
    co = prepare(clone, wt, base, new_head, None, since=head)
    _assert_full(co, wt, "a file was deleted or renamed since it")
    remove_worktree(clone, wt)


def test_prepare_since_with_a_file_renamed_since_it_falls_back(remote_and_clone, tmp_path: Path):
    bare, clone, base, head = remote_and_clone
    run(["git", "fetch", "-q", "origin", "refs/pull/7/head"], clone)
    since = _commit_on(clone, head, {"app.py": "".join(f"line {i}\n" for i in range(20))})
    run(["git", "mv", "app.py", "app2.py"], clone)
    new_head = _commit_on(clone, "", {".mcp.json": '{"a": 1}'})
    wt = tmp_path / "wt"
    co = prepare(clone, wt, base, new_head, None, since=since)
    _assert_full(co, wt, "a file was deleted or renamed since it")
    remove_worktree(clone, wt)


def test_prepare_since_with_a_file_put_back_to_base_falls_back(remote_and_clone, tmp_path: Path):
    # app.py is back to base, so neither patch names it, but its caller may have broken; .mcp.json keeps a delta
    bare, clone, base, head = remote_and_clone
    run(["git", "fetch", "-q", "origin", "refs/pull/7/head"], clone)
    new_head = _commit_on(clone, head, {"app.py": "print(1)\n", ".mcp.json": '{"a": 1}'})
    wt = tmp_path / "wt"
    co = prepare(clone, wt, base, new_head, None, since=head)
    _assert_full(co, wt, "back to its base version")
    remove_worktree(clone, wt)


def _repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    """A repo with `files` committed on main and a `feature` branch checked out at it; returns (repo, base)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    run(["git", "init", "-q", "-b", "main"], repo)
    for name, text in files.items():
        (repo / name).write_text(text)
    run(["git", "add", "."], repo)
    run(["git", "commit", "-q", "-m", "base"], repo)
    base = _git_out(["git", "rev-parse", "HEAD"], repo)
    run(["git", "checkout", "-q", "-b", "feature"], repo)
    return repo, base


def test_prepare_since_with_a_mode_only_change_since_it_falls_back(tmp_path: Path):
    # the PR diff shows job.sh with mode headers only, no `---`/`+++`: its line map does not name it, and a delta
    # limited to it would leave out that the script no longer runs
    repo, base = _repo(tmp_path, {"job.sh": "echo hi\n", "app.py": "a = 1\n"})
    run(["git", "checkout", "-q", "main"], repo)
    run(["git", "update-index", "--chmod=+x", "job.sh"], repo)
    run(["git", "commit", "-q", "-m", "exec"], repo)
    base = _git_out(["git", "rev-parse", "HEAD"], repo)
    run(["git", "checkout", "-q", "-B", "feature", base], repo)
    since = _commit_on(repo, "", {"app.py": "a = 2\n"}, branch="feature")
    run(["git", "update-index", "--chmod=-x", "job.sh"], repo)
    head = _commit_on(repo, "", {"app.py": "a = 3\n"}, branch="feature")
    wt = tmp_path / "wt"
    co = prepare(repo, wt, base, head, None, since=since)
    assert "old mode 100755" in co.patch
    _assert_full(co, wt, "mode or binary content changed since it")
    remove_worktree(repo, wt)


@pytest.mark.parametrize("restored", ["echo hi\n", "echo hi\necho bye\n"])
def test_prepare_since_with_a_deleted_executable_restored_without_its_bit_falls_back(tmp_path: Path, restored: str):
    # job.sh is executable at base, absent at `since`, and back at head without the bit: in the delta it is an added
    # file (zero old mode), and the PR diff shows the lost bit with no line the delta shares, or only the edited one
    repo, _ = _repo(tmp_path, {"job.sh": "echo hi\n", "app.py": "a = 1\n"})
    run(["git", "checkout", "-q", "main"], repo)
    run(["git", "update-index", "--chmod=+x", "job.sh"], repo)
    run(["git", "commit", "-q", "-m", "exec"], repo)
    base = _git_out(["git", "rev-parse", "HEAD"], repo)
    run(["git", "checkout", "-q", "-B", "feature", base], repo)
    run(["git", "rm", "-q", "-f", "job.sh"], repo)
    since = _commit_on(repo, "", {"app.py": "a = 2\n"}, branch="feature")
    head = _commit_on(repo, "", {"job.sh": restored, "app.py": "a = 3\n"}, branch="feature")
    assert _git_out(["git", "ls-tree", head, "job.sh"], repo).startswith("100644")
    wt = tmp_path / "wt"
    co = prepare(repo, wt, base, head, None, since=since)
    assert "old mode 100755" in co.patch
    _assert_full(co, wt, "a file whose mode the PR changes changed since it")
    remove_worktree(repo, wt)


def test_prepare_since_from_a_subdirectory_limits_the_delta_to_the_root_paths(tmp_path: Path):
    # run from pkg/ of the user's checkout, `:(literal)README.md` would name pkg/README.md, not the root file
    repo, base = _repo(tmp_path, {"README.md": "r1\n", "app.py": "a = 1\n"})
    (repo / "pkg").mkdir()
    (repo / "pkg" / "README.md").write_text("p1\n")
    run(["git", "add", "pkg"], repo)
    since = _commit_on(repo, "", {"README.md": "r2\n"}, branch="feature")
    head = _commit_on(repo, "", {"README.md": "r2\nr3\n", "app.py": "a = 2\n"}, branch="feature")
    wt = tmp_path / "wt"
    co = prepare(repo / "pkg", wt, base, head, None, since=since)
    assert co.scope == {"mode": "delta", "since": since}
    assert co.delta_lines == {"README.md": {2}, "app.py": {1}, "pkg/README.md": set()}
    remove_worktree(repo, wt)


def test_prepare_from_a_subdirectory_still_refuses_an_option_like_name_at_the_root(remote_and_clone, tmp_path):
    bare, clone, base, head = remote_and_clone
    (clone / "sub").mkdir()
    (clone / "sub" / "x.py").write_text("x")
    (clone / "--output").write_text("x")
    run(["git", "add", "sub", "--", "--output"], clone)
    run(["git", "commit", "-q", "-m", "evil"], clone)
    head2 = _git_out(["git", "rev-parse", "HEAD"], clone)
    with pytest.raises(CheckoutError, match="named like an option.*--output"):
        prepare(clone / "sub", tmp_path / "wt", base, head2, None)


def test_prepare_since_with_a_binary_change_since_it_falls_back(tmp_path: Path):
    repo, base = _repo(tmp_path, {"app.py": "a = 1\n"})
    since = _commit_on(repo, "", {"app.py": "a = 2\n"}, branch="feature")
    (repo / "logo.bin").write_bytes(b"\x00\x01\x02")
    head = _commit_on(repo, "", {"logo.bin": "\x00\x01\x02\x03", "app.py": "a = 3\n"}, branch="feature")
    wt = tmp_path / "wt"
    co = prepare(repo, wt, base, head, None, since=since)
    assert "Binary files" in co.patch
    _assert_full(co, wt, "mode or binary content changed since it")
    remove_worktree(repo, wt)


def test_prepare_since_with_a_hunk_put_back_to_base_falls_back(tmp_path: Path):
    # at since the PR added validate(x) inside m.py and a caller that relies on it; the next commit takes only the
    # validate(x) line out. The PR diff no longer has that hunk, so a finding anchored on the removal, as the brief
    # says, would be outside the delta lines, and so would one on the caller.
    base_text = "".join(f"line {i}\n" for i in range(1, 31))
    repo, base = _repo(tmp_path, {"m.py": base_text})
    lines = base_text.splitlines(keepends=True)
    since = _commit_on(repo, "", {"m.py": "".join(lines[:10] + ["validate(x)\n"] + lines[10:] + ["caller()\n"])})
    head = _commit_on(repo, "", {"m.py": base_text + "caller()\n"})
    wt = tmp_path / "wt"
    co = prepare(repo, wt, base, head, None, since=since)
    _assert_full(co, wt, "a change the PR made is back to its base version since it")
    remove_worktree(repo, wt)


def test_prepare_since_with_a_pr_line_rewritten_keeps_the_delta(tmp_path: Path):
    # a fix that rewrites a line the PR added leaves a PR line there: not a revert
    base_text = "".join(f"line {i}\n" for i in range(1, 31))
    repo, base = _repo(tmp_path, {"m.py": base_text})
    lines = base_text.splitlines(keepends=True)
    since = _commit_on(repo, "", {"m.py": "".join(lines[:10] + ["validate(x)\n"] + lines[10:])})
    head = _commit_on(repo, "", {"m.py": "".join(lines[:10] + ["validate(x, strict=True)\n"] + lines[10:])})
    wt = tmp_path / "wt"
    co = prepare(repo, wt, base, head, None, since=since)
    assert co.scope == {"mode": "delta", "since": since} and co.delta_lines == {"m.py": {11}}
    remove_worktree(repo, wt)


def test_prepare_since_with_a_revert_next_to_a_kept_edit_falls_back(tmp_path: Path):
    # at since the PR changed lines 2 and 3; the next commit puts line 2 back to base and changes line 3 again. Git
    # puts both in one run, and line 3 is still a PR line, but line 2 is in neither patch: a finding on what its
    # revert took away would be outside the delta.
    base_text = "".join(f"line {i}\n" for i in range(1, 11))
    repo, base = _repo(tmp_path, {"w.py": base_text})
    lines = base_text.splitlines(keepends=True)
    since = _commit_on(repo, "", {"w.py": "".join(lines[:1] + ["decode(p)\n", "timeout=5\n"] + lines[3:])})
    head = _commit_on(repo, "", {"w.py": "".join(lines[:2] + ["timeout=9\n"] + lines[3:])})
    wt = tmp_path / "wt"
    co = prepare(repo, wt, base, head, None, since=since)
    _assert_full(co, wt, "a change the PR made is back to its base version since it")
    remove_worktree(repo, wt)


def test_prepare_since_with_a_file_emptied_falls_back(tmp_path: Path):
    # the PR added lib.py and a caller; the next commit empties lib.py. The removal leaves no line to anchor on.
    repo, base = _repo(tmp_path, {"app.py": "x = 1\n"})
    since = _commit_on(repo, "", {"lib.py": "def f():\n    return 1\n", "app.py": "from lib import f\nx = f()\n"})
    head = _commit_on(repo, "", {"lib.py": ""})
    wt = tmp_path / "wt"
    co = prepare(repo, wt, base, head, None, since=since)
    _assert_full(co, wt, "a file lost all its lines since it")
    remove_worktree(repo, wt)


def test_prepare_since_puts_both_sides_of_a_removal_next_to_a_pr_line_in_scope(tmp_path: Path):
    # base `def h` / `check` / `return`; the PR adds `log` after `check`, then removes `check`. The PR diff shows a
    # replacement on line 2 only; a finding anchored on line 1, just before the removal, must still be in scope.
    repo, base = _repo(tmp_path, {"m.py": "def h(req):\n    check(req)\n    return go()\n"})
    since = _commit_on(repo, "", {"m.py": "def h(req):\n    check(req)\n    log(req)\n    return go()\n"})
    head = _commit_on(repo, "", {"m.py": "def h(req):\n    log(req)\n    return go()\n"})
    wt = tmp_path / "wt"
    co = prepare(repo, wt, base, head, None, since=since)
    assert co.scope == {"mode": "delta", "since": since} and co.delta_lines == {"m.py": {1, 2}}
    remove_worktree(repo, wt)


def test_prepare_since_anchors_a_removal_on_its_neighbours(remote_and_clone, tmp_path: Path):
    bare, clone, base, head = remote_and_clone
    run(["git", "fetch", "-q", "origin", "refs/pull/7/head"], clone)
    since = _commit_on(clone, head, {"app.py": "a\nb\nc\n"})
    new_head = _commit_on(clone, "", {"app.py": "a\nc\n"})
    wt = tmp_path / "wt"
    co = prepare(clone, wt, base, new_head, None, since=since)
    assert co.scope == {"mode": "delta", "since": since} and "-b" in co.delta_patch
    assert co.delta_lines == {".mcp.json": set(), "app.py": {1, 2}}
    remove_worktree(clone, wt)


def test_prepare_since_with_nothing_changed_in_the_prs_paths_falls_back(remote_and_clone, tmp_path: Path):
    bare, clone, base, head = remote_and_clone
    run(["git", "fetch", "-q", "origin", "refs/pull/7/head"], clone)
    since = _commit_on(clone, head, {"other.txt": "x\n"})
    new_head = _commit_on(clone, "", {"other.txt": None})  # back to base: not in the PR diff
    wt = tmp_path / "wt"
    co = prepare(clone, wt, base, new_head, None, since=since)
    _assert_full(co, wt, "nothing in the PR diff's paths changed")
    remove_worktree(clone, wt)


def _assert_full(co: Checkout, wt: Path, needle: str):
    assert co.scope["mode"] == "full" and needle in co.scope["reason"]
    assert co.since is None and co.delta_patch == "" and co.delta_lines is None
    assert any(needle in w for w in co.warnings)
    assert not (wt / ".pr-duet" / "delta.patch").exists()
    assert (wt / ".pr-duet" / "diff.patch").read_text() == co.patch


def test_prepare_without_since_is_a_full_review(remote_and_clone, tmp_path: Path):
    bare, clone, base, head = remote_and_clone
    wt = tmp_path / "wt"
    co = prepare(clone, wt, base, head, None)
    assert co.scope["mode"] == "full" and co.warnings == [] and co.delta_lines is None and co.since is None
    remove_worktree(clone, wt)


def test_prepare_since_not_ancestor_falls_back(merged, tmp_path: Path):
    repo, base, h1, head = merged
    run(["git", "checkout", "-q", "-b", "other", base], repo)
    (repo / "g.txt").write_text("g\n")
    run(["git", "add", "."], repo)
    run(["git", "commit", "-q", "-m", "other"], repo)
    other = _git_out(["git", "rev-parse", "HEAD"], repo)
    wt = tmp_path / "wt"
    co = prepare(repo, wt, base, head, None, since=other)
    _assert_full(co, wt, "not an ancestor")
    remove_worktree(repo, wt)


def test_prepare_since_equal_head_falls_back(merged, tmp_path: Path):
    repo, base, h1, head = merged
    wt = tmp_path / "wt"
    co = prepare(repo, wt, base, head, None, since=head.upper())
    _assert_full(co, wt, "equals head")
    remove_worktree(repo, wt)


def test_prepare_since_unknown_sha_falls_back(remote_and_clone, tmp_path: Path):
    bare, clone, base, head = remote_and_clone
    wt = tmp_path / "wt"
    co = prepare(clone, wt, base, head, None, since="1234567890abcdef1234567890abcdef12345678")
    _assert_full(co, wt, "not found")
    remove_worktree(clone, wt)


@pytest.mark.parametrize("bad", ["abc1234", "--output=/tmp/x", "g" * 40, "a" * 41, "", "HEAD", "main; rm -rf /"])
def test_prepare_since_not_40_hex_falls_back_without_calling_git(remote_and_clone, tmp_path: Path, bad: str):
    bare, clone, base, head = remote_and_clone
    wt = tmp_path / "wt"
    co = prepare(clone, wt, base, head, None, since=bad)
    _assert_full(co, wt, "40")
    remove_worktree(clone, wt)


def test_prepare_since_fetches_a_sha_the_clone_lacks(remote_and_clone, tmp_path: Path):
    # a commit only origin has is fetched once by sha: it is found (so the reason is the ancestry, not "not found")
    bare, clone, base, head = remote_and_clone
    other = tmp_path / "other"
    run(["git", "clone", "-q", str(bare), str(other)], tmp_path)
    run(["git", "checkout", "-q", "-b", "side", base], other)
    (other / "side.txt").write_text("s\n")
    run(["git", "add", "."], other)
    run(["git", "commit", "-q", "-m", "side"], other)
    side = _git_out(["git", "rev-parse", "HEAD"], other)
    run(["git", "push", "-q", "origin", "side:refs/pull/9/head"], other)
    assert not commit_exists(clone, side)
    wt = tmp_path / "wt"
    co = prepare(clone, wt, base, head, None, since=side)
    assert commit_exists(clone, side)
    _assert_full(co, wt, "not an ancestor")
    remove_worktree(clone, wt)


def test_prepare_since_survives_an_oserror_from_the_delta_diff(merged, tmp_path: Path, monkeypatch):
    import pr_duet.checkout as ck

    repo, base, h1, head = merged
    real = ck.git

    def flaky(args, cwd=None, env=None):
        if "diff" in args and h1 in args:
            raise OSError(7, "Argument list too long")
        return real(args, cwd=cwd, env=env)

    monkeypatch.setattr(ck, "git", flaky)
    wt = tmp_path / "wt"
    co = prepare(repo, wt, base, head, None, since=h1)
    _assert_full(co, wt, "delta diff failed: OSError")
    remove_worktree(repo, wt)
