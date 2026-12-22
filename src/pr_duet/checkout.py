"""Clone cache, detached worktree, agent-config strip, trusted-config copy, inputs, tripwire.

See docs/architecture.md (Checkout and inputs) and docs/guards.md (Worktree preparation, Worktree tripwire).
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from pr_duet.config import RepoLink
from pr_duet.diff import DiffMap, intersect_added, parse_new_side

STRIP_PATHS = (".claude", ".codex", ".agents", ".mcp.json")
_EXCLUDE = (".git",)  # .pr-duet is fingerprinted: its inputs exist before the first fingerprint


def cache_dir(worktree: Path) -> Path:
    """Where the reviewers' tool caches (venv, bytecode, linter caches) go: a sibling of the worktree, so running
    the tests leaves the fingerprinted tree untouched. Created fresh by prepare(), removed with the worktree."""
    return worktree.with_name(worktree.name + ".caches")


def _create_cache_dir(worktree: Path) -> None:
    """The path is predictable and the temp dir may be shared, so whatever sits there (a planted venv, a symlink)
    is removed and the directory is created private and without exist_ok: a race leaves a FileExistsError, never
    a reused tree."""
    caches = cache_dir(worktree)
    if caches.is_symlink():
        caches.unlink()
    elif caches.exists():
        shutil.rmtree(caches)
    try:
        caches.mkdir(mode=0o700)
    except FileExistsError as e:
        raise CheckoutError(f"{caches} reappeared while being created; refusing to use it") from e


class CheckoutError(Exception):
    pass


def git(args: list[str], cwd: Path | None = None, env: dict | None = None) -> str:
    """`env` is the gh environment with the run's account token pinned (forge.account): a fetch over https goes
    through gh's credential helper, which honours it, so the fetch uses the run's account and not whichever
    account is active in gh at that moment."""
    # No hook runs for the PR checkout: `worktree add` runs the clone's post-checkout hook inside the new tree,
    # and a hook of the user's own clone (pre-commit, husky, lefthook) takes its configuration from the tree it
    # runs in, the PR's. A relative core.hooksPath in the user's config would resolve inside that tree as well.
    cmd = ["git", "-c", "core.hooksPath=/dev/null", *(["-C", str(cwd)] if cwd else []), *args]
    # Decoded by hand: text mode would also turn a bare \r inside a diff line into \n, and the new-side line
    # map (diff.parse_new_side) counts lines the way GitHub does, by \n only.
    proc = subprocess.run(cmd, capture_output=True, env=env)
    out = proc.stdout.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace")
        raise CheckoutError(f"{' '.join(cmd)} failed: {err.strip() or out.strip()}")
    return out


# ---- tripwire ---------------------------------------------------------------


def _link_digest(p: Path) -> str:
    return hashlib.sha256(os.readlink(p).encode()).hexdigest()


def fingerprint(root: Path) -> dict[str, tuple[int, int, str]]:
    """Map every file, symlink and directory under root (except .git) to (mode, size, sha256).

    Directories appear as "rel/" with size 0, so a new empty directory shows. A directory symlink
    (os.walk lists it under dirnames) is recorded like a file symlink and not followed.
    """
    out: dict[str, tuple[int, int, str]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        keep: list[str] = []
        for d in sorted(dirnames):
            if rel_dir == Path(".") and d in _EXCLUDE:
                continue
            p = Path(dirpath) / d
            rel = str(rel_dir / d) if rel_dir != Path(".") else d
            st = p.lstat()
            if p.is_symlink():
                out[rel] = (st.st_mode, 0, _link_digest(p))
                continue
            out[rel + "/"] = (st.st_mode, 0, "")
            keep.append(d)
        dirnames[:] = keep
        for name in filenames:
            p = Path(dirpath) / name
            rel = str(rel_dir / name) if rel_dir != Path(".") else name
            st = p.lstat()
            if p.is_symlink():
                out[rel] = (st.st_mode, st.st_size, _link_digest(p))
            elif stat.S_ISREG(st.st_mode):
                out[rel] = (st.st_mode, st.st_size, hashlib.sha256(p.read_bytes()).hexdigest())
            else:
                # A FIFO, socket or device node is recorded by mode only, never opened: opening a FIFO blocks
                # until a writer appears, which would hang the run instead of reporting the change, and opening
                # a socket fails with a raw OSError.
                out[rel] = (st.st_mode, 0, "")
    return out


def sweep_bytecode(root: Path, before: dict) -> list[str]:
    """Remove the __pycache__ directories a reviewer's Python wrote into the worktree since `before`.

    cache_env points PYTHONPYCACHEPREFIX outside the worktree, but `python -I` (and `-E`) ignores every PYTHON*
    variable, so an isolated-mode import still writes bytecode next to the source. Only a new, real directory
    holding nothing but regular *.pyc files goes; anything else in it stays for the tripwire to report.
    """
    removed: list[str] = []
    for dirpath, dirnames, _ in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        if rel_dir == Path("."):
            dirnames[:] = [d for d in dirnames if d not in _EXCLUDE]
        for d in list(dirnames):
            p = Path(dirpath) / d
            rel = str(rel_dir / d) if rel_dir != Path(".") else d
            if d != "__pycache__" or rel + "/" in before or p.is_symlink():
                continue
            if all(e.suffix == ".pyc" and not e.is_symlink() and e.is_file() for e in p.iterdir()):
                shutil.rmtree(p)
                removed.append(rel + "/")
                dirnames.remove(d)
    return removed


_PYTEST_CACHE_TOP = {"README.md", ".gitignore", "CACHEDIR.TAG"}


def _pytest_cache_only(p: Path) -> bool:
    """True when p holds nothing but what pytest's cacheprovider writes: README.md, .gitignore and CACHEDIR.TAG at
    the top, and regular files under v/ (v/cache/nodeids, v/cache/lastfailed, a plugin's v/<name>/...)."""
    if not (p / "CACHEDIR.TAG").is_file():
        return False
    for e in p.iterdir():
        if e.is_symlink():
            return False
        if e.name == "v" and e.is_dir():
            for dirpath, dirnames, filenames in os.walk(e):
                for name in dirnames + filenames:
                    q = Path(dirpath) / name
                    if q.is_symlink() or not (q.is_dir() or q.is_file()):
                        return False
        elif e.name not in _PYTEST_CACHE_TOP or not e.is_file():
            return False
    return True


def sweep_pytest_cache(root: Path, before: dict) -> list[str]:
    """Remove a .pytest_cache directory a reviewer's pytest wrote into the worktree since `before`.

    cache_env sets PYTEST_ADDOPTS=-p no:cacheprovider, but a reviewer's shell can still run pytest without it (a
    review aborted on exactly this). Only a new, real `.pytest_cache` holding nothing but pytest's own cache layout
    goes; anything else in it stays for the tripwire to report.
    """
    removed: list[str] = []
    for dirpath, dirnames, _ in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        if rel_dir == Path("."):
            dirnames[:] = [d for d in dirnames if d not in _EXCLUDE]
        for d in list(dirnames):
            p = Path(dirpath) / d
            rel = str(rel_dir / d) if rel_dir != Path(".") else d
            if d != ".pytest_cache" or rel + "/" in before or p.is_symlink():
                continue
            if _pytest_cache_only(p):
                shutil.rmtree(p)
                removed.append(rel + "/")
                dirnames.remove(d)
    return removed


def fingerprint_after(root: Path, before: dict) -> dict[str, tuple[int, int, str]]:
    """fingerprint() after a reviewer ran, with its stray bytecode and pytest cache swept first (sweep_bytecode,
    sweep_pytest_cache)."""
    sweep_bytecode(root, before)
    sweep_pytest_cache(root, before)
    return fingerprint(root)


def tripwire_diff(before: dict, after: dict) -> list[str]:
    changes = [f"added {p}" for p in after.keys() - before.keys()]
    changes += [f"removed {p}" for p in before.keys() - after.keys()]
    changes += [f"changed {p}" for p in before.keys() & after.keys() if before[p] != after[p]]
    return sorted(changes)


# ---- strip and copy -----------------------------------------------------------


def strip_agent_config(worktree: Path) -> list[str]:
    removed: list[str] = []
    for name in sorted(STRIP_PATHS):
        target = worktree / name
        if target.is_symlink() or target.is_file():
            target.unlink()
            removed.append(name)
        elif target.is_dir():
            shutil.rmtree(target)
            removed.append(name)
    return removed


def _tighten(path: Path) -> None:
    if path.is_dir():
        path.chmod(0o700)
        for child in path.iterdir():
            _tighten(child)
    else:
        path.chmod(0o600)


def copy_trusted(worktree: Path, link: RepoLink) -> list[str]:
    warnings: list[str] = []
    trusted = Path(os.path.expanduser(link.trusted_clone))
    for rel in link.link:
        src = trusted / rel
        dst = worktree / rel
        bad = f"trusted link path must be relative and inside the worktree: {rel}"
        if Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise CheckoutError(bad)
        walk = worktree
        for part in dst.parent.relative_to(worktree).parts:
            walk = walk / part
            if walk.is_symlink():
                raise CheckoutError(f"refusing to copy {rel}: {walk} in the checkout is a symlink")
        if not dst.resolve().is_relative_to(worktree.resolve()):
            raise CheckoutError(bad)
        if not src.exists():
            warnings.append(f"trusted path not found, skipped: {rel}")
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        elif dst.is_dir():
            shutil.rmtree(dst)
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=False)
        else:
            shutil.copyfile(src, dst)
        _tighten(dst)
    return warnings


# ---- clone and refs -------------------------------------------------------------


def clone_path(cache_root: Path, owner: str, repo: str, host: str = "github.com") -> Path:
    """A github.com repository keeps the path it always had; one on another host gets a directory of that host's,
    so `acme/x` on github.com and `acme/x` on an Enterprise host never share a clone (a host name has no `__`, so
    it never names an `<owner>__<repo>` clone)."""
    host = host.lower()
    base = cache_root / "clones" if host == "github.com" else cache_root / "clones" / host
    return base / f"{owner}__{repo}"


def ensure_clone(
    cache_root: Path, owner: str, repo: str, gh_bin: str = "gh", env: dict | None = None, host: str = "github.com"
) -> Path:
    """`host` is the PR's: given a bare OWNER/REPO, gh clones from a host of its own choosing
    (forge.Target.repo_ref)."""
    dest = clone_path(cache_root, owner, repo, host)
    if (dest / ".git").exists():
        git(["fetch", "-q", "origin"], cwd=dest, env=env)
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    ref = f"{host}/{owner}/{repo}"
    proc = subprocess.run(
        [gh_bin, "repo", "clone", ref, str(dest), "--", "--filter=blob:none", "-q"],
        capture_output=True,
        text=True,
        env=env,
    )
    if proc.returncode != 0:
        raise CheckoutError(f"gh repo clone {ref} failed: {proc.stderr.strip()}")
    return dest


def origin_url(repo_dir: Path) -> str | None:
    try:
        return git(["remote", "get-url", "origin"], cwd=repo_dir).strip()
    except CheckoutError:
        return None


def origin_matches(repo_dir: Path, host: str, owner: str, repo: str) -> bool:
    """GitHub takes host, owner and repo in any letter case (as run.pr_dir), so a PR URL typed `Acme-Corp/x` is
    the clone whose origin says `acme-corp/x`, not a reason for a cache clone or a mismatch warning. The host
    counts too: fetch_pr fetches `refs/pull/N/head` from origin, and a github.com clone of an Enterprise PR's
    `acme/x` would fetch another server's PR #N (an SSH alias such as `github.com-work` is github.com, as
    forge.parse_remote reads it)."""
    from pr_duet.forge import ForgeError, parse_remote  # forge never imports checkout

    url = origin_url(repo_dir)
    if not url:
        return False
    try:
        h, o, r = parse_remote(url)
    except ForgeError:
        return False
    return h == host.lower() and o.lower() == owner.lower() and r.lower() == repo.lower()


def fetch_pr(clone: Path, number: int, base_ref: str, env: dict | None = None) -> str:
    git(["fetch", "-q", "origin", f"refs/pull/{number}/head"], cwd=clone, env=env)
    head = git(["rev-parse", "FETCH_HEAD"], cwd=clone).strip()
    git(["fetch", "-q", "origin", base_ref], cwd=clone, env=env)
    return head


def commit_exists(clone: Path, sha: str) -> bool:
    try:
        git(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=clone)
        return True
    except CheckoutError:
        return False


# ---- worktree ---------------------------------------------------------------------


_SHA40 = re.compile(r"[0-9a-fA-F]{40}")

# The one diff format of the review: diff.patch and delta.patch both use it, so the line maps agree. See the
# comment in prepare() for why each flag is there.
_DIFF_FLAGS = [
    "-c",
    "core.quotePath=false",
    "-c",
    "diff.suppressBlankEmpty=false",
    "diff",
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--diff-algorithm=myers",
    "--inter-hunk-context=0",
    "--indent-heuristic",
    "--find-renames",
    "--submodule=short",
    "--ignore-submodules=none",
    "-U3",
    "--src-prefix=a/",
    "--dst-prefix=b/",
]


@dataclass
class Checkout:
    clone: Path
    worktree: Path
    base_sha: str
    head_sha: str
    patch: str
    commits: str
    removed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    since: str | None = None  # the commit the delta is taken from; None for a full review
    delta_patch: str = ""  # `git diff <since> <head>`, limited to the PR diff's paths; "" for a full review
    delta_lines: dict[str, set[int]] | None = None  # new-side lines in both patches; None: the whole diff is in scope
    scope: dict = field(default_factory=lambda: {"mode": "full", "reason": "no --since"})


def _delta(
    clone: Path, since: str, base_sha: str, head_sha: str, patch: str, env: dict | None
) -> tuple[str, str | None, str | None]:
    """(delta patch, reason, normalized since). The reason is None when a delta was taken, and then the patch and
    the sha are set; otherwise only the reason is. `since` is untrusted (a watcher passes what it stored): it is
    checked as a full hex sha before any git call and goes to git only as its own argument, never through a
    shell. Never raises: a delta that cannot be taken, for whatever reason, is a full review."""
    if not _SHA40.fullmatch(since):
        return "", "since is not a full 40-character hex sha", None
    try:
        return _delta_checked(clone, since.lower(), base_sha, head_sha, patch, env)
    except Exception as e:  # an OSError from git (argv too long) is not a CheckoutError, and must not fail the run
        return "", f"delta diff failed: {type(e).__name__}", None


def _changed_paths(clone: Path, spec: list[str], env: dict | None) -> set[str]:
    """Every path `git diff <spec>` names, both sides of a rename, unquoted (-z). A change with no line in the patch,
    a mode-only or binary one, is named too."""
    out = git(
        ["diff", "--no-ext-diff", "--no-renames", "--ignore-submodules=none", "--name-only", "-z", *spec],
        cwd=clone,
        env=env,
    )
    return {n for n in out.split("\0") if n}


def _mode_changed(clone: Path, spec: list[str], env: dict | None) -> set[str]:
    """The paths whose file mode `git diff <spec>` changes (an executable bit, a file turned symlink), from the raw
    format: `:<old mode> <new mode> <old sha> <new sha> <status>` then the path, NUL-separated (-z). An added or
    deleted file has an all-zero mode on one side and does not count."""
    out = git(
        ["diff", "--no-ext-diff", "--no-renames", "--ignore-submodules=none", "--raw", "-z", *spec], cwd=clone, env=env
    ).split("\0")
    changed = set()
    for meta, path in zip(out[0::2], out[1::2]):
        modes = meta.lstrip(":").split(" ")[:2]
        if len(modes) == 2 and modes[0] != modes[1] and "000000" not in modes:
            changed.add(path)
    return changed


def _reverts(pr: DiffMap, at_since: DiffMap, delta: DiffMap) -> bool:
    """Whether a run of delta lines undoes a change the PR had at `since`, in whole or in part: it removes or
    replaces lines the PR had added (or adds lines back where the PR had removed some), and a line it adds is not a
    line the PR diff changes now, so that part is back to its base version. Git puts an edit next to the revert in
    the same run, so one PR line left in the run does not cover the rest. A pure removal adds no line: it counts
    when neither line beside it is a PR line now (intersect_added puts both in scope when one is). A base merge
    touches no line of the PR's own, and a fix that rewrites a PR line leaves a PR line, so neither counts."""
    for c in delta.changes:
        had = at_since.added.get(c.path, set()) | at_since.removed_at.get(c.path, set())
        now = pr.added.get(c.path, set()) | pr.removed_at.get(c.path, set())
        if c.old & had and not (c.new & now if c.removal else c.new <= now):
            return True
    return False


def _delta_checked(
    clone: Path, since: str, base_sha: str, head_sha: str, patch: str, env: dict | None
) -> tuple[str, str | None, str | None]:
    if since == head_sha.lower():
        return "", "since equals head: nothing changed since it", None
    if not commit_exists(clone, since):
        try:
            git(["fetch", "-q", "origin", since], cwd=clone, env=env)
        except CheckoutError:
            pass
        if not commit_exists(clone, since):
            return "", "since not found in the clone or on origin", None
    try:
        git(["merge-base", "--is-ancestor", since, head_sha], cwd=clone, env=env)
    except CheckoutError:
        return "", "since is not an ancestor of head (force-push or rebase)", None
    # every path the PR diff names, a deleted file, a rename's old name and a mode-only or binary change too, so the
    # delta diff sees them. The patch has no `---`/`+++` header for the last two, so its line map cannot name them.
    paths = sorted(_changed_paths(clone, [f"{base_sha}...{head_sha}"], env) | parse_new_side(patch).paths)
    if not paths:  # an empty pathspec would mean every path
        return "", "the PR diff has no paths to limit the delta to", None
    # `top`: git reads a pathspec against the current directory, and the clone may be a subdirectory of the user's
    # checkout (run._resolve_clone), while the names are relative to the repository root
    pathspec = [f":(top,literal){p}" for p in paths]
    try:
        delta = git([*_DIFF_FLAGS, since, head_sha, "--", *pathspec], cwd=clone, env=env)
    except CheckoutError:
        return "", "the delta diff failed", None
    if not delta.strip():  # an empty scope would review nothing: what changed is outside the PR's paths
        return "", "nothing in the PR diff's paths changed since it", None
    # A file the PR changed at `since` and has since put back to its base version is in neither patch's paths, yet
    # a caller of what it took away can break. A deleted or renamed file has no new-side line to anchor a finding
    # on (a caller still importing it). Neither fits the delta line map: review the whole diff.
    reverted = (
        _changed_paths(clone, [since, head_sha], env) & _changed_paths(clone, [f"{base_sha}...{since}"], env)
    ) - set(paths)
    if reverted:
        return "", "a file changed since it is back to its base version", None
    dm = parse_new_side(delta)
    if dm.paths - set(dm.files):
        return "", "a file was deleted or renamed since it", None
    # A removal that leaves no line on either side (a file emptied) is like a deleted file: what it took away can
    # break a caller, and no delta line is left to anchor that finding on.
    if any(not c.new for c in dm.changes):
        return "", "a file lost all its lines since it, with none left to anchor on", None
    # A mode or binary change has no line either: a finding that a script no longer runs would be outside the delta.
    changed = _changed_paths(clone, [since, head_sha, "--", *pathspec], env)
    if changed - set(dm.files) or _mode_changed(clone, [since, head_sha, "--", *pathspec], env):
        return "", "a file's mode or binary content changed since it, with no line to anchor on", None
    # A file deleted after base and put back since it with another mode is an added file in the delta, whose zero
    # old mode _mode_changed skips, while the PR diff shows only the mode change, with no line the delta shares:
    # a finding that the script no longer runs would be outside the delta.
    if _mode_changed(clone, [f"{base_sha}...{head_sha}", "--", *pathspec], env) & set(dm.files):
        return "", "a file whose mode the PR changes changed since it, with no line to anchor on", None
    # A hunk put back to its base version is like a file put back: in neither patch's lines, yet what it took away
    # can break a caller, and a finding anchored on the removal would be outside the delta.
    at_since = parse_new_side(git([*_DIFF_FLAGS, f"{base_sha}...{since}", "--", *pathspec], cwd=clone, env=env))
    if _reverts(parse_new_side(patch), at_since, dm):
        return "", "a change the PR made is back to its base version since it", None
    return delta, None, since


def prepare(
    clone: Path,
    worktree: Path,
    base_sha: str,
    head_sha: str,
    link: RepoLink | None,
    env: dict | None = None,
    since: str | None = None,
) -> Checkout:
    """`env` as for git(): in the blobless cache clone, `worktree add` and `diff` fetch the blobs they need from
    origin as they go, so they run with the run's gh environment like the fetches do.

    `since` asks for a delta review: when it is an ancestor of head, `.pr-duet/delta.patch` holds what changed
    since it and delta_lines the new-side lines both it and the PR diff add. Otherwise the review is a full one,
    with the reason in `scope` and a warning."""
    _create_cache_dir(worktree)
    try:
        git(["worktree", "add", "-q", "--detach", str(worktree), head_sha], cwd=clone, env=env)
    except CheckoutError:
        # No worktree to remove yet: the caller's directory is still empty (run.py made it with mkdtemp), so
        # remove_worktree would refuse it and hide git's error. Take the empty directory and the caches away.
        try:
            worktree.rmdir()
        except OSError:
            pass
        shutil.rmtree(cache_dir(worktree), ignore_errors=True)
        raise
    try:
        if (worktree / ".pr-duet").exists() or (worktree / ".pr-duet").is_symlink():
            raise CheckoutError("the PR head already contains a .pr-duet directory; refusing to review it")
        # A file named `--output` or `-O` turns a reviewer's `git log *` into `git log --output ...`: a glob
        # expands to whatever names exist, and no scan of the command text can see that. Such a head is not
        # reviewed at all, at any depth (`git -C sub log *` sees sub's names).
        option_like = [
            n
            # --full-tree: from a subdirectory of the user's checkout, ls-tree would list only that subdirectory
            for n in git(["ls-tree", "-r", "--full-tree", "--name-only", "-z", head_sha], cwd=clone, env=env).split(
                "\0"
            )
            if any(part.startswith("-") for part in n.split("/"))
        ]
        if option_like:
            raise CheckoutError(
                "the PR head contains a file named like an option, which a glob could pass to a "
                f"command; refusing to review it: {', '.join(option_like[:5])}"
            )
        removed = strip_agent_config(worktree)
        warnings = copy_trusted(worktree, link) if link else []
        # Pin the format so clone-level diff.* settings cannot change the line map GitHub's comments rely on:
        # the algorithm (diff.algorithm), the hunk fusing (diff.interHunkContext), the context, the prefixes, the
        # indent heuristic, rename detection, the submodule format, textconv drivers (on by default for `git
        # diff`, and a line that is not in GitHub's own diff 422s the whole review) and diff.suppressBlankEmpty,
        # which would print a blank context line without its leading space.
        # core.quotePath off: a non-ASCII file name is written as it is, not as "\320\277.md", so the reviewers
        # and the line map (diff.parse_new_side) see the name a finding will use. A double quote, backslash or
        # control character still gets C-quoted; the line map decodes those.
        patch = git([*_DIFF_FLAGS, f"{base_sha}...{head_sha}"], cwd=clone, env=env)
        commits = git(["log", "--format=%h %s", f"{base_sha}..{head_sha}"], cwd=clone, env=env)
        inputs = worktree / ".pr-duet"
        inputs.mkdir()
        (inputs / "diff.patch").write_text(patch, encoding="utf-8", newline="")  # keep a bare \r as it is
        (inputs / "commits.txt").write_text(commits, encoding="utf-8")
        scope: dict = {"mode": "full", "reason": "no --since"}
        delta_patch, delta_lines, delta_since = "", None, None
        if since is not None:
            delta_patch, why, delta_since = _delta(clone, since, base_sha, head_sha, patch, env)
            if why is None:
                (inputs / "delta.patch").write_text(delta_patch, encoding="utf-8", newline="")
                delta_lines = intersect_added(parse_new_side(patch), parse_new_side(delta_patch))
                scope = {"mode": "delta", "since": delta_since}
            else:
                delta_patch = ""
                scope = {"mode": "full", "reason": why}
                warnings.append(f"--since ignored, reviewing the whole diff: {why}")
    except Exception:
        remove_worktree(clone, worktree)
        raise
    return Checkout(
        clone,
        worktree,
        base_sha,
        head_sha,
        patch,
        commits,
        removed,
        warnings,
        delta_since,
        delta_patch,
        delta_lines,
        scope,
    )


# the directory name run.py gives a worktree: tempfile.mkdtemp(prefix=f"pr-duet-{number}-{head[:12]}-")
_OWN_WORKTREE = re.compile(r"pr-duet-\d+-[0-9a-f]{12}-")


def prune_own(clone: Path) -> None:
    """Deregister every pr-duet worktree whose directory is gone (a run that was killed), and nothing else.
    `git worktree prune` would also drop the registration of any worktree of the user's own clone whose directory
    is away at the moment, an unmounted volume say, and break it. A pr-duet worktree that still has its `.git`
    file may be another run's and stays; `locked` ones stay too."""
    try:
        listing = git(["worktree", "list", "--porcelain"], cwd=clone)
    except CheckoutError:
        return
    for block in listing.split("\n\n"):
        lines = block.splitlines()
        if not lines or not lines[0].startswith("worktree "):
            continue
        path = Path(lines[0][len("worktree ") :])
        if not _OWN_WORKTREE.match(path.name) or any(line.split(" ")[0] == "locked" for line in lines[1:]):
            continue
        if (path / ".git").is_file():
            continue
        try:
            git(["worktree", "remove", "--force", str(path)], cwd=clone)
        except CheckoutError:
            pass


def remove_worktree(clone: Path, worktree: Path) -> None:
    try:
        git(["worktree", "remove", "--force", str(worktree)], cwd=clone)
    except CheckoutError:
        pass
    if worktree.exists() and not (worktree / ".git").is_file():
        prune_own(clone)
        raise CheckoutError(f"refusing to delete {worktree}: not a linked worktree")
    if worktree.exists():
        shutil.rmtree(worktree, ignore_errors=True)
    caches = cache_dir(worktree)
    if caches.is_symlink():
        caches.unlink(missing_ok=True)
    else:
        shutil.rmtree(caches, ignore_errors=True)
    prune_own(clone)
