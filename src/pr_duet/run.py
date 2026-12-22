"""Orchestration: one PR in, one review out (docs/architecture.md)."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
from concurrent.futures import FIRST_EXCEPTION, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Callable, Iterator, Mapping, TextIO, TypeVar

from pr_duet import checkout as co
from pr_duet import forge
from pr_duet.briefs import (
    BriefContext,
    correction_brief,
    cross_brief,
    round1_brief,
    shown_priors,
    standards_present,
    ticket_ids,
)
from pr_duet.config import AIRGAP_ALLOWED_TOOLS, AIRGAP_DISALLOWED_TOOLS, STYLES, Config, gh_user_for, repo_link_for
from pr_duet.diff import parse_new_side
from pr_duet.hook import CLAUDE_CHILD_AGENT_TOOLS, codex_config, mcp_allowed
from pr_duet.hook import settings as hook_settings
from pr_duet.priors import Prior, unread_folds
from pr_duet.priors import build as build_priors
from pr_duet.priors import record as prior_record
from pr_duet.protocol import (
    CROSS_SCHEMA,
    CROSS_SCHEMA_NAME,
    FINDINGS_SCHEMA,
    FINDINGS_SCHEMA_NAME,
    SIDES,
    DocError,
    parse_cross,
    parse_findings,
)
from pr_duet.render import RenderMeta, fold_comments, render_review
from pr_duet.runners.base import KILL_GRACE_S, Result, Runner, RunnerError, RunnerTimeout, cache_env, parse_jsonl
from pr_duet.runners.claude import ClaudeRunner
from pr_duet.runners.codex import REDACTED, CodexRunner, as_the_hook_saw, codex_mcp_servers
from pr_duet.scans import scan_commands, scan_secrets
from pr_duet.state import ReviewState

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_ALREADY = 0, 1, 2, 3

T = TypeVar("T")


class UsageError(Exception):
    pass


class Abort(Exception):
    pass


class ReviewerWrote(Abort):
    """A reviewer ran a mutating command or a tool it must not: the one failure the user must hear about whichever
    side failed first, since nothing else reports the write."""


class AlreadyReviewed(Exception):
    pass


@dataclass
class RunOptions:
    target: str
    dry_run: bool = False
    yes: bool = False
    force: bool = False
    keep: bool = False
    event: str | None = None
    style: str | None = None  # None: the config's style_own or style_others
    directions: str | None = None  # what the user wants the reviewers to pay attention to
    since: str | None = None  # review only what changed since this commit (a full review when it cannot be)
    repo_dir: Path | None = None
    out_dir: Path | None = None
    cwd: Path = field(default_factory=Path.cwd)


@dataclass
class PostOptions:
    """`pr-duet post`: publish the review a `--dry-run` rendered for the PR's current head, as it was printed,
    or in the other style when `style` names it. `blocking_only` posts the variant that leaves out what does not
    block; `followups` posts what that variant left out. The two are exclusive."""

    target: str
    event: str | None = None
    style: str | None = None
    force: bool = False
    blocking_only: bool = False
    followups: bool = False
    out_dir: Path | None = None
    cwd: Path = field(default_factory=Path.cwd)


RunnerFactory = Callable[[Path, Config, "dict | None"], dict[str, Runner]]


def default_runners(worktree: Path, cfg: Config, env: dict | None = None) -> dict[str, Runner]:
    """The two reviewers, run with `env` (this process's environment when None) plus the cache overrides."""
    timeout_s = cfg.timeout_min * 60
    allowed = cfg.claude_allowed_tools if cfg.network else list(AIRGAP_ALLOWED_TOOLS)
    disallowed = list(cfg.claude_disallowed_tools) + ([] if cfg.network else list(AIRGAP_DISALLOWED_TOOLS))
    env = cache_env(co.cache_dir(worktree), env)
    # Codex MCP servers run outside its sandbox, with network: every run names each one to disable it, but for the
    # servers `[codex] allowed_tools` names, which stay on with only those tools when the network is on. Plugin
    # servers go with plugins switched off (MCP_SOURCES_OFF); the listing fails closed if any one stays on. The
    # hook refuses any other MCP tool before it runs, and _check_commands aborts on one that ran all the same.
    mcp = codex_mcp_servers(env=env, cwd=worktree, allowed=cfg.codex_allowed_tools if cfg.network else [])
    codex = CodexRunner(
        worktree,
        cfg.effort,
        cfg.codex_model,
        timeout_s,
        cfg.network,
        env=env,
        sandbox=cfg.codex_sandbox or None,
        mcp_servers=mcp.off,
        mcp_keep=mcp.keep,
    )
    # The hook records the commands it lets Codex run beside the caches, outside the fingerprinted tree, so a
    # command Codex redacts in its stream is scanned as the hook saw it (runners.codex.as_the_hook_saw)
    codex.hook_log = co.cache_dir(worktree) / "codex-hook.jsonl"
    codex.hooks = codex_config(codex.mcp_tools, codex.hook_log)
    codex.mcp_missing = list(mcp.missing)
    return {
        # The pre-run hook refuses what _check_commands would abort on, so the reviewer hears why and goes on
        "claude": ClaudeRunner(
            worktree,
            allowed,
            disallowed,
            cfg.effort,
            cfg.claude_model,
            timeout_s,
            env=env,
            strict_mcp_config=not cfg.network,
            settings=hook_settings(allowed),
        ),
        "codex": codex,
    }


def artifacts_root(out_dir: Path | None, env=os.environ) -> Path:
    if out_dir:
        # Reviewers run inside the worktree, so a relative --out-dir must not be re-read from there.
        return out_dir.absolute()
    xdg = env.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else Path(env.get("HOME", str(Path.home()))) / ".cache"
    return base / "pr-duet"


def pr_dir(root: Path, target: forge.Target) -> Path:
    """GitHub takes host, owner and repo in any letter case: one PR has one directory however its URL spells them,
    or `post` misses the review a `--dry-run` saved under another spelling."""
    return root / target.host.lower() / f"{target.owner}__{target.repo}".lower() / str(target.number)


def run_dir(root: Path, target: forge.Target, head: str) -> Path:
    return pr_dir(root, target) / head[:12]


def _check_open(info: forge.PRInfo, url: str, force: bool) -> None:
    """A closed or merged PR is reviewed only with --force: nobody acts on the review, so the reviewers' time and
    tokens are wasted, and GitHub may refuse an approve or request-changes there. A draft is open and reviewed
    as any other: the review-fix loop runs on a PR still in progress."""
    if force or not info.state or info.state.upper() == "OPEN":
        return
    raise Abort(f"{url} is {info.state.lower()}; nothing reviewed or posted. Rerun with --force to go ahead anyway")


def suggest_event(state: ReviewState) -> str:
    """A pre-existing finding was already at base: it never counts against the PR.

    See docs/github.md, Review event and the gate.
    """
    introduced = [fs for fs in state.posted() if not fs.pre_existing]  # what the review lists, no more
    if state.carried():  # an earlier confirmed blocker still open, listed under "Still open from earlier reviews"
        return "request-changes"
    if any(fs.status == "agreed" and fs.finding.severity == "blocking" for fs in introduced):
        return "request-changes"
    if not any(fs.status in ("agreed", "disputed") for fs in introduced) and not state.active():
        # an earlier confirmed blocker the brief left out for length, or pr-duet's earlier comments that could not
        # be read, were not checked: one may still be open
        return "comment" if state.unchecked() or state.priors_unread else "approve"
    return "comment"


class _Run:
    """Mutable run record, rewritten to run.json after every stage."""

    def __init__(self, directory: Path, target: forge.Target, info: forge.PRInfo, cfg: Config) -> None:
        self.dir = directory
        self.data: dict = {
            "status": "running",
            "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "target": asdict(target),
            "pr": asdict(info),
            "config": asdict(cfg),
            "checkout": {},
            "scope": None,
            "rounds": {},
            "state": None,
            "review": None,
            "post": None,
            "log": [],
        }

    def save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "run.json").write_text(json.dumps(self.data, indent=2, default=str))


def review(
    opts: RunOptions,
    cfg: Config,
    *,
    gh: forge.Gh | None = None,
    make_runners: RunnerFactory = default_runners,
    ask: Callable[[str], str] = input,
    out: TextIO | None = None,
    err: TextIO | None = None,
    isatty: bool | None = None,
) -> int:
    out = out or sys.stdout  # resolved per call so pytest's capsys sees the output
    err = err or sys.stderr
    gh = gh or forge.Gh()
    isatty = sys.stdin.isatty() if isatty is None else isatty
    with _interruptible():
        return _exit_code(lambda: _review(opts, cfg, gh, make_runners, ask, out, err, isatty), err)


def post(
    opts: PostOptions, cfg: Config, *, gh: forge.Gh | None = None, out: TextIO | None = None, err: TextIO | None = None
) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    gh = gh or forge.Gh()
    with _interruptible():
        return _exit_code(lambda: _post(opts, cfg, gh, out, err), err)


def _exit_code(run: Callable[[], int], err: TextIO) -> int:
    try:
        return run()
    except UsageError as e:
        print(f"pr-duet: {e}", file=err)
        return EXIT_USAGE
    except AlreadyReviewed as e:
        print(f"pr-duet: {e}", file=err)
        return EXIT_ALREADY
    except (Abort, co.CheckoutError, forge.ForgeError, RunnerError, DocError, OSError, UnicodeError) as e:
        print(f"pr-duet: {e}", file=err)
        return EXIT_FAIL


_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


@contextmanager
def _interruptible():
    """SIGTERM and SIGHUP (a closed terminal, a host stopping its background task) raise KeyboardInterrupt in the
    main thread, so the cancel of both reviewers, the worktree removal and the lock release run as for Ctrl-C.
    Without a handler the process dies with the lock in place, the credential copies in $TMPDIR and both CLIs,
    in their own sessions, running on unscanned."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    previous = {s: signal.signal(s, interrupt) for s in _SIGNALS}
    try:
        yield
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)


def _say(err: TextIO, msg: str) -> None:
    try:
        print(f"pr-duet: {msg}", file=err, flush=True)
    except OSError:  # the terminal is gone (SIGHUP): the cleanup this message narrates matters more
        pass


def _take_lock(lock: Path, err: TextIO) -> None:
    """Create the run lock, taking over one left by a process that no longer exists (a killed run)."""
    for attempt in (1, 2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if attempt == 1 and _lock_is_stale(lock):
                _say(err, f"stale lock from a process that no longer exists, taking it over: {lock}")
                lock.unlink(missing_ok=True)
                continue
            raise Abort(f"another run holds the lock for this head: {lock}")
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return


def _lock_is_stale(lock: Path) -> bool:
    """True only when the lock names a pid that no longer exists; an unreadable or foreign one counts as held."""
    try:
        pid = int(lock.read_text().strip())
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:  # alive, another user's
        return False
    return False


def _post_lock_path(target: forge.Target, head: str) -> Path:
    """One lock per PR head for every run of this user, under the user's cache directory whatever --out-dir
    says: the run lock sits under the artifacts root, so two runs with different roots never see each other's.
    Not the temp directory, which other users share on Linux and could plant the directory in."""
    name = f"{target.host}__{target.owner}__{target.repo}__{target.number}__{head}.lock".lower()  # as pr_dir
    return artifacts_root(None) / "locks" / name


@contextmanager
def _post_lock(target: forge.Target, head: str) -> Iterator[None]:
    path = _post_lock_path(target, head)
    locks = path.parent
    locks.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(locks)  # the directory must be this user's own and nobody else's to write: planted otherwise
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise Abort(f"the lock directory {locks} is a symlink, not owned by you or writable by others; refusing it")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # releases the flock; the file stays, as a lock file must


def _publish(
    gh: forge.Gh,
    target: forge.Target,
    head: str,
    force: bool,
    event: str,
    body: str,
    comments: list[dict],
    err: TextIO,
    already: str,
    moved: str,
) -> tuple[str, int]:
    """The final marker check, the head check and the post, under the lock every run of this head on the machine
    shares: a run under another --out-dir that posts in between is seen, and nothing goes out twice."""
    with _post_lock(target, head):
        if not force and forge.has_marker(gh, target, head):
            raise AlreadyReviewed(already)
        if forge.head_now(gh, target) != head:
            raise Abort(moved)
        return _post_with_fallback(gh, target, head, event, body, comments, err)


def _post_with_fallback(
    gh: forge.Gh, target: forge.Target, head: str, event: str, body: str, comments: list[dict], err: TextIO
) -> tuple[str, int]:
    """Post the review. When GitHub rejects the inline comments (422: a line its own diff does not show), post
    once more with them folded into the body rather than lose the run. Returns the URL and the comment count."""
    try:
        return forge.post_review(gh, target, forge.build_payload(head, event, body, comments)), len(comments)
    except forge.ForgeError as e:
        # the status gh reported, not the message: its command line names the PR (`pulls/1422/reviews`)
        if not (isinstance(e, forge.GhError) and e.status == 422) or not comments:
            raise
        _say(err, f"GitHub rejected the inline comments ({str(e).splitlines()[0]}); posting them in the review body")
        payload = forge.build_payload(head, event, body + fold_comments(comments), [])
        return forge.post_review(gh, target, payload), 0


def _cause(e: forge.ForgeError) -> str:
    """The first line of what went wrong. For gh, what it printed rather than the message, which opens with the
    command line: the GraphQL query starts with a newline, so the message's first line is `... -f query=`."""
    text = e.output if isinstance(e, forge.GhError) and e.output.strip() else str(e)
    return text.strip().splitlines()[0]


def _marked(body: str) -> bool:
    """Whether pr-duet posted this body: it opens with the review marker or a finding's marker, as render writes
    them. A marker quoted further in, such as a person's reply saying "the `<!-- pr-duet` marker is skipped", is
    not one, so that reply still reaches the reviewers."""
    return body.startswith(("<!-- pr-duet head=", "<!-- pr-duet:"))


def _existing_comments(
    gh: forge.Gh, target: forge.Target, err: TextIO
) -> tuple[list[forge.PRComment], int, dict, list[Prior]]:
    """The comments already on the PR that the reviewers get as already raised, how many were withheld for a
    failed write check, what run.json records about them, and pr-duet's own earlier inline comments as priors.
    Only users with write access count: anyone can comment on a public PR, and a comment is text a stranger puts
    in front of both models. pr-duet's own inline comments are known by their marker, or, in the facts style that
    has none, by the marked review they came with. They are not "already raised" (that would keep a rerun from
    raising a finding nobody fixed) but priors (`priors.py`), and the replies by writers in their threads go to
    the prior, not to the comments. pr-duet's own review bodies are left out. A comment pr-duet cannot read costs
    the reviewers that context, not the run.

    Write access is asked per author. The endpoint answers only an account that can push to the repository, so
    once it refuses (can_write None), nobody else is asked and each comment left unsettled is judged by its own
    `author_association` instead: owner, organization member or collaborator. An answer already given stands.
    A check that fails (a rate limit, say) leaves that author's comments out like a "no", but they are counted as
    withheld: one may be the reply saying a defect was fixed, so the reviewers then check every defect at head."""
    try:
        fetched = forge.pr_comments(gh, target)
    except forge.ForgeError as e:
        _say(err, f"could not read the PR's existing comments; reviewing without them ({str(e).splitlines()[0]})")
        return [], 0, {"error": str(e), "priors_unread": True}, []
    # an inline comment in the facts style carries no marker of its own, so it is known by the marked review it was
    # posted with. A marker is text anyone can type, so a marked comment or review counts as pr-duet's only when its
    # author passes the write check below, like any other comment; otherwise it is dropped (not a prior, not kept).
    marked_reviews = {c.id for c in fetched if c.kind == "review" and c.id and _marked(c.body)}
    own_inline = [
        c
        for c in fetched
        if c.kind == "inline" and (_marked(c.body) or c.review_id in marked_reviews) and c.thread in (None, c.id)
    ]
    others = [c for c in fetched if not _marked(c.body) and not (c.kind == "inline" and c.review_id in marked_reviews)]
    marked_all = [c for c in fetched if _marked(c.body) or (c.kind == "inline" and c.review_id in marked_reviews)]
    # Whether each inline thread is resolved: a resolved thread whose fix did not take must still be reported, so
    # the reviewers skip only an open one. A read that fails leaves every thread unknown, which they treat as
    # maybe resolved: a failure costs a repeated comment, never a missed defect.
    resolution = "none"  # no inline comment, so no thread to ask about
    if any(c.kind == "inline" for c in others + own_inline):
        try:
            resolved = forge.thread_resolution(gh, target)
            resolution = "read"
            others = [replace(c, resolved=resolved.get(c.id)) if c.kind == "inline" else c for c in others]
            own_inline = [replace(c, resolved=resolved.get(c.id)) for c in own_inline]
        except forge.ForgeError as e:
            resolution = "error"
            _say(
                err,
                f"could not read which review threads are resolved; each counts as maybe resolved ({_cause(e)})",
            )
    writers: dict[str, bool | None] = {}
    unchecked: list[str] = []  # the check failed: not known to lack write access, and left out all the same
    fallback = False
    for login in dict.fromkeys(c.author for c in others + marked_all):
        if fallback:
            writers[login] = None
            continue
        try:
            writers[login] = forge.can_write(gh, target, login)
        except forge.ForgeError as e:
            writers[login] = False
            unchecked.append(login)
            _say(
                err,
                f"could not check whether {login} has write access; leaving their comments out ({str(e).splitlines()[0]})",
            )
        fallback = writers[login] is None

    def trusted(c: forge.PRComment) -> bool:
        return bool(writers[c.author]) or (writers[c.author] is None and c.association in forge.TRUSTED_ASSOCIATIONS)

    kept = [c for c in others if trusted(c)]
    own_inline = [c for c in own_inline if trusted(c)]
    own_ids = {c.id for c in own_inline}
    replies = [c for c in kept if c.kind == "inline" and c.thread in own_ids and c.id not in own_ids]
    kept = [c for c in kept if not (c.kind == "inline" and c.thread in own_ids)]
    # pr-duet's own review bodies, oldest first (forge.pr_comments): the re-raises and the comments folded in there,
    # and how each review settled the priors its findings repeated
    own_bodies = [c for c in marked_all if c.kind == "review" and trusted(c)]
    # a finding in a review body has no thread: a writer's conversation comment or review that links to that review
    # is its reply, and stays in `kept` too, as it may say more
    answers = replies + [c for c in kept if c.kind != "inline"]
    priors = build_priors(own_inline, answers, f"https://{target.host}/{target.slug}/pull/{target.number}", own_bodies)
    withheld = sum(c.author in unchecked for c in others)
    # a marked comment whose author's check failed may be one of pr-duet's earlier findings, now left out; so may a
    # blocker an older pr-duet folded into a review body without the lines that make it a prior
    priors_unread = any(c.author in unchecked for c in marked_all) or any(unread_folds(c.body) for c in own_bodies)
    if priors_unread:
        _say(err, "could not check the authors of some earlier pr-duet comments; their findings were not checked")
    no_write = sorted({c.author for c in others + marked_all if not trusted(c)} - set(unchecked))
    if fallback:
        _say(
            err,
            "this account cannot read the repository's collaborator permissions; trusting comments by its "
            f"owner, organization members and collaborators ({', '.join(sorted(forge.TRUSTED_ASSOCIATIONS))})",
        )
    if no_write:
        _say(err, f"left out comments by users without write access: {_shown(no_write)}")
    return (
        kept,
        withheld,
        {
            "fetched": len(fetched),
            "kept": len(kept),
            "priors": len(priors),
            "no_write_access": no_write,
            "unchecked": sorted(unchecked),
            "write_check": "author_association" if fallback else "permission",
            "threads": resolution,
            "priors_unread": priors_unread,
        },
        priors,
    )


def _shown(hits: list[str]) -> str:
    return ", ".join(hits[:10]) + (f", and {len(hits) - 10} more" if len(hits) > 10 else "")


def _preview(body: str, comments: list[dict]) -> str:
    """The review as one text: what is printed, saved to review.md and scanned for secrets."""
    return body + "".join(f"\n---\n`{c['path']}:{c['line']}`\n\n{c['body']}" for c in comments)


def _check_style(style: str | None) -> None:
    if style is not None and style not in STYLES:
        raise UsageError(f"--style must be one of {', '.join(STYLES)}")


def _review(opts, cfg, gh, make_runners, ask, out, err, isatty) -> int:
    if opts.event is not None and opts.event not in forge.EVENTS:
        raise UsageError(f"--event must be one of {', '.join(forge.EVENTS)}")
    _check_style(opts.style)
    origin = co.origin_url(opts.repo_dir or opts.cwd)
    try:
        target = forge.parse_target(opts.target, origin)
    except forge.ForgeError as e:
        raise UsageError(str(e)) from None
    forge.trust_host(gh, target.host)
    with forge.account(gh, gh_user_for(cfg, target.owner), target.host) as pinned:
        info = forge.pr_info(gh, target)
        _check_open(info, target.url, opts.force)
        own = info.author.lower() in {s.lower() for s in cfg.self_logins}
        if own and opts.event not in (None, "comment"):
            raise UsageError(
                "pr-duet posts COMMENT reviews on your own PRs; --event approve/request-changes is not allowed"
            )
        if not own and opts.yes and not opts.event and not opts.dry_run:
            raise UsageError("--yes on someone else's PR requires --event comment|approve|request-changes")
        if not own and not opts.yes and not opts.dry_run and not isatty:
            raise UsageError("no TTY: pass --yes --event <e> to post on someone else's PR, or --dry-run")
        if not opts.force and forge.has_marker(gh, target, info.head_sha):
            raise AlreadyReviewed(
                f"head {info.head_sha[:12]} already has a pr-duet review on {target.url}; rerun with --force"
            )

        root = artifacts_root(opts.out_dir)
        rdir = run_dir(root, target, info.head_sha)
        rdir.mkdir(parents=True, exist_ok=True)
        # raw.jsonl keeps whatever a reviewer read (a trusted .env included) and review.md is kept even when it
        # aborts on a secret: owner-only, whatever the umask or an earlier run left
        rdir.chmod(0o700)
        lock = rdir / ".lock"
        _take_lock(lock, err)
        worktree: Path | None = None
        clone: Path | None = None
        run: _Run | None = None
        try:
            run = _Run(rdir, target, info, cfg)
            run.data["directions"] = opts.directions
            pr_comments, withheld, run.data["pr_comments"], priors = _existing_comments(gh, target, err)
            run.data["priors"] = [prior_record(p) for p in priors]
            run.save()
            clone = _resolve_clone(opts, target, root, err, gh.env)
            fetched = co.fetch_pr(clone, target.number, info.base_ref, env=gh.env)
            if fetched != info.head_sha:
                raise Abort(f"PR head moved: gh reports {info.head_sha[:12]}, fetched {fetched[:12]}; rerun")
            if not co.commit_exists(clone, info.base_sha):
                co.git(["fetch", "-q", "origin", info.base_sha], cwd=clone, env=gh.env)
            if not co.commit_exists(clone, info.base_sha):
                raise Abort(f"base commit {info.base_sha[:12]} not reachable from origin")
            co.prune_own(clone)  # registrations left by crashed runs, and nothing else of the user's worktrees
            # One private, empty directory per invocation: two runs of the same head (different --out-dir, so
            # different locks) can never share or remove each other's worktree, and nobody can plant one.
            worktree = Path(tempfile.mkdtemp(prefix=f"pr-duet-{target.number}-{info.head_sha[:12]}-"))
            link = repo_link_for(cfg, target.owner, target.repo)
            if link is not None and not cfg.network:
                # Air-gapped reviewers cannot use a credential, and the review they post is an outbound channel
                # a copy in the worktree could leak through. Nothing from [repos].link goes in.
                _say(err, f"network off: trusted files not copied ({', '.join(link.link)})")
                link = None
            # without pr-duet's earlier findings no prior is open, so a delta would drop a re-report of an earlier
            # blocker as outside it: review the whole diff
            priors_unread = bool(run.data["pr_comments"].get("priors_unread"))
            since = None if priors_unread else opts.since
            checkout = co.prepare(clone, worktree, info.base_sha, info.head_sha, link, env=gh.env, since=since)
            if priors_unread and opts.since is not None:
                why = "earlier pr-duet findings could not be read"
                checkout.scope = {"mode": "full", "reason": why}
                checkout.warnings.append(f"--since ignored, reviewing the whole diff: {why}")
            run.data["scope"] = checkout.scope
            run.data["checkout"] = {
                "clone": str(clone),
                "worktree": str(worktree),
                "removed": checkout.removed,
                "warnings": checkout.warnings,
            }
            for w in checkout.warnings:
                _say(err, w)
            if not checkout.patch.strip():
                raise Abort("the diff is empty; nothing to review")
            hits = scan_secrets(checkout.patch + checkout.delta_patch)
            if hits:
                raise Abort(
                    f"the diff contains what looks like a secret ({_shown(hits)}); refusing to send it to a model"
                )
            run.save()

            state = ReviewState(cfg.max_rounds, cfg.min_confidence)
            state.set_priors(priors)
            state.priors_unread = priors_unread
            state.delta = checkout.delta_lines
            # The reviewers' own gh calls read GitHub as the run's account too, whichever account is active,
            # through a config dir in the owner-only run dir: outside the worktree and its caches, where a
            # sandboxed reviewer command may write, and removed when the run ends (a crashed run's copy, token
            # and all, here). A token the user exported goes the same way, never as a variable. Air-gapped,
            # they can use no credential, so they get none; with no token at all, they run as this process does.
            _remove_gh_dirs(rdir)
            reviewer_env = forge.reviewer_env(gh, pinned, target.host, rdir if cfg.network else None)
            runners = make_runners(worktree, cfg, reviewer_env)
            ctx_base = dict(
                head=info.head_sha,
                base=info.base_sha,
                title=info.title,
                body=info.body,
                author=info.author,
                tickets=ticket_ids(info.title, info.body, info.head_ref),
                standards=standards_present(worktree),
                network=cfg.network,
                min_confidence=cfg.min_confidence,
                max_refusals=cfg.max_refusals,
                directions=opts.directions or "",
                comments=pr_comments,
                withheld=withheld,
                priors=priors,
                delta_since=checkout.since,
                # what the runner kept on, not what the config asked for: a server Codex lacks has no tools
                codex_mcp_tools=list(getattr(runners["codex"], "mcp_tools", [])),
            )
            allowed_tools = {
                "claude": cfg.claude_allowed_tools if cfg.network else list(AIRGAP_ALLOWED_TOOLS),
                "codex": ctx_base["codex_mcp_tools"],
            }
            session: dict[str, str] = {}
            round1_briefs: dict[str, str] = {}
            transcript: dict[str, list[str]] = {s: [] for s in SIDES}
            refusals: dict[str, int] = {s: 0 for s in SIDES}
            # every distinct model a side's CLI reported, in order: the configured one may be empty or an alias
            models: dict[str, list[str]] = {s: [] for s in SIDES}
            run.data["refusals"] = []

            def ctx(side: str) -> BriefContext:
                return BriefContext(side=side, start_index=state.next_index[side], **ctx_base)

            def guarded(side: str, round_no: int, run_cli: Callable[[], Result]) -> Result:
                """A reviewer call whose failure is checked like its success: the CLI ran (and may have written)
                before it failed or was killed, so what it ran is scanned first and named in the abort, and what
                the pre-run hook refused before the failure is logged and counted: a resume that fails is retried
                in a fresh session, and its refusals must not slip past max_refusals with it."""
                try:
                    res = run_cli()
                except RunnerError as e:
                    checked(side, round_no, e.commands, e.tools, e.refused, failed=str(e))
                    raise
                if res.model and res.model not in models[side]:
                    models[side].append(res.model)
                return res

            def checked(
                side: str,
                round_no: int,
                commands: list[str],
                tools: list[str],
                refused: list[str],
                failed: str | None = None,
            ) -> None:
                """Scan what the reviewer ran, and log each call the pre-run hook refused. The refusals are logged
                first, so a backstop abort on a later call still leaves them in stderr and run.json, and counted
                after, so a write is named as one rather than as a refusal too many. A refused call never ran, so
                the review goes on, but past max_refusals the reviewer is probing the guard rather than reviewing,
                and the run stops."""
                for r in refused:
                    _say(err, f"{side}: refused a call: {r}")
                    run.data["refusals"].append({"side": side, "round": round_no, "call": r})
                if side == "codex":
                    commands = as_the_hook_saw(commands, getattr(runners[side], "hook_log", None))
                _check_commands(side, commands, tools, allowed_tools[side], cfg.network, failed=failed)
                refusals[side] += len(refused)
                if refusals[side] > cfg.max_refusals:
                    raise Abort(
                        f"{side} made {refusals[side]} calls pr-duet refused, more than max_refusals = "
                        f"{cfg.max_refusals}; nothing posted. Last: {refused[-1]}"
                    )

            def call(side: str, round_no: int, brief: str, schema: dict, schema_name: str, parse):
                runner = runners[side]
                out_dir = rdir / f"round{round_no}" / side
                resume_failed = None
                failed_refused: list[str] = []
                if round_no == 1:
                    res = guarded(side, round_no, lambda: runner.start(brief, schema, out_dir))
                else:
                    try:
                        res = guarded(side, round_no, lambda: runner.resume(session[side], brief, schema, out_dir))
                    except RunnerTimeout:
                        raise
                    except RunnerError as e:
                        if _produced_output(out_dir / "raw.jsonl"):
                            raise Abort(
                                f"{side}: resume failed after the session produced output ({e}); nothing posted"
                            )
                        _say(err, f"{side}: resume failed ({e}); starting a fresh session with the exchange so far")
                        fresh = (
                            round1_briefs[side]
                            + "\n\n## Exchange so far\n\n"
                            + "\n\n".join(transcript[side])
                            + "\n\n"
                            + brief
                        )
                        out_dir = out_dir / "fresh"
                        resume_failed = str(e)
                        failed_refused = list(e.refused)
                        res = guarded(side, round_no, lambda: runner.start(fresh, schema, out_dir))
                checked(side, round_no, res.commands, res.tools, res.refused)
                refused = failed_refused + list(res.refused)
                doc = None
                try:
                    doc = parse(res.doc)
                except DocError as e:
                    _say(err, f"{side}: invalid {schema_name} ({e}); asking for a correction")
                    sid, msg = res.session_id, str(e)
                    res = guarded(
                        side,
                        round_no,
                        lambda: runner.resume(sid, correction_brief(msg, schema_name), schema, out_dir / "correction"),
                    )
                    checked(side, round_no, res.commands, res.tools, res.refused)
                    refused += res.refused
                    try:
                        doc = parse(res.doc)
                    except DocError as e2:
                        raise Abort(f"{side} returned an invalid {schema_name} document twice: {e2}")
                session[side] = res.session_id
                (out_dir / "doc.json").write_text(json.dumps(res.doc, indent=2))
                transcript[side].append(
                    f"### Round {round_no}, your reply\n```json\n{json.dumps(res.doc, indent=2)}\n```"
                )
                run.data["rounds"].setdefault(str(round_no), {})[side] = {
                    "brief": str(out_dir / "brief.md"),
                    "raw": str(res.raw_path),
                    "doc": res.doc,
                    "seconds": res.seconds,
                    "commands": res.commands,
                    "tools": res.tools,
                    "session_id": res.session_id,
                    "refused": refused,
                    "model": res.model,
                }
                if resume_failed is not None:
                    run.data["rounds"][str(round_no)][side]["resume_failed"] = resume_failed
                return doc

            prior_ids = frozenset(p.id for p in shown_priors(priors))
            left_out = [p.id for p in priors if p.id not in prior_ids and p.confirmed and p.level in ("P0", "P1")]
            if left_out:
                _say(
                    err,
                    f"{len(left_out)} earlier confirmed P0/P1 findings were left out of the brief for length and are "
                    f"not checked this run: {_shown(left_out)}",
                )

            def parse_findings_for(side):
                return lambda raw: parse_findings(_require(raw), side, prior_ids=prior_ids)

            def sides(jobs: dict, before: dict) -> dict:
                """Both reviewers, then the tripwire: on a failure as well, since the CLI that failed or was
                killed may have changed the tree first, and that is reported with the failure."""
                try:
                    return _run_sides(jobs, runners)
                except (RunnerError, Abort) as e:
                    changes = co.tripwire_diff(before, co.fingerprint_after(worktree, before))
                    if changes:
                        raise Abort(
                            f"a reviewer changed the worktree before the run failed ({e}), nothing posted: "
                            + ", ".join(changes[:10])
                        ) from e
                    raise

            # round 1
            before = co.fingerprint(worktree)
            _say(err, "round 1: both reviewers, in parallel")
            jobs = {}
            for side in SIDES:
                round1_briefs[side] = round1_brief(ctx(side))
                jobs[side] = partial(
                    call, side, 1, round1_briefs[side], FINDINGS_SCHEMA, FINDINGS_SCHEMA_NAME, parse_findings_for(side)
                )
            docs = sides(jobs, before)
            _tripwire(before, co.fingerprint_after(worktree, before))
            # settle the priors first: add_findings drops what re-raises a declined one
            state.settle_priors({side: docs[side].priors for side in SIDES}, shown=prior_ids)
            run.data["priors"] = state.prior_records()
            for side in SIDES:
                state.add_findings(side, docs[side].findings, 1)
                run.data["rounds"]["1"][side]["summary"] = docs[side].summary
                run.data["rounds"]["1"][side]["verdict"] = docs[side].verdict
            state.end_round(1)
            run.data["state"] = state.to_dict()
            run.save()

            # rounds 2+
            round_no = 1
            while not state.done():
                round_no += 1
                inputs = {side: state.inputs_for(side) for side in SIDES}
                active = [side for side in SIDES if not inputs[side].empty()]
                if not active:
                    break
                _say(err, f"round {round_no}: {', '.join(active)}")
                before = co.fingerprint(worktree)
                jobs = {}
                for side in active:
                    brief = cross_brief(ctx(side), round_no, inputs[side].to_judge, inputs[side].to_answer)
                    vids = {fs.finding.id for fs in inputs[side].to_judge}
                    rids = {fs.finding.id for fs in inputs[side].to_answer}
                    mine = {fid for fid, fs in state.findings.items() if fs.side == side}
                    parse = (
                        lambda s, v, r, o: (
                            lambda raw: parse_cross(_require(raw), s, v, r, own_ids=o, prior_ids=prior_ids)
                        )
                    )(side, vids, rids, mine)
                    jobs[side] = partial(call, side, round_no, brief, CROSS_SCHEMA, CROSS_SCHEMA_NAME, parse)
                cross_docs = sides(jobs, before)
                _tripwire(before, co.fingerprint_after(worktree, before))
                for side in active:
                    state.apply_cross(side, cross_docs[side], round_no)
                state.end_round(round_no)
                run.data["state"] = state.to_dict()
                run.save()

            run.data["priors"] = state.prior_records()  # `carried` follows what the rounds left posted
            # render, in every style: `post --style` publishes the one the dry run did not print
            style = opts.style or (cfg.style_own if own else cfg.style_others)
            dm = parse_new_side(checkout.patch)
            meta = RenderMeta(
                info.head_sha,
                state.round,
                ", ".join(models["claude"]) or cfg.claude_model,
                ", ".join(models["codex"]) or cfg.codex_model,
                checkout.scope.get("since") if checkout.scope.get("mode") == "delta" else None,
            )
            styles = {}
            # the same state, map and meta: a comment in two variants is the same bytes in each
            blocking_only = {}
            followups = {}  # what blocking_only leaves out, to post after it
            for s in STYLES:
                r = render_review(state, dm, meta, s)
                styles[s] = {"body": r.body, "comments": r.comments, "in_body": r.in_body}
                b = render_review(state, dm, meta, s, blocking_only=True)
                blocking_only[s] = {"body": b.body, "comments": b.comments, "in_body": b.in_body}
                f = render_review(state, dm, meta, s, followups=True)
                followups[s] = {"body": f.body, "comments": f.comments, "in_body": f.in_body}
            rendered = styles[style]
            preview = _preview(rendered["body"], rendered["comments"])
            (rdir / "review.md").write_text(preview)
            run.data["review"] = {**styles[style], "style": style}
            run.data["styles"] = styles
            run.data["blocking_only"] = blocking_only
            run.data["followups"] = followups
            run.data["log"] = state.log
            run.save()
            # A steered reviewer could quote a credential it read in the worktree (a trusted copy, a file the PR
            # adds): the posted review is an outbound channel no sandbox or network setting closes. Same scan as
            # the diff, on the text about to go out in either style; the artifacts above stay for inspection.
            hits = scan_secrets(
                "\n".join(
                    _preview(v["body"], v["comments"])
                    for v in (*styles.values(), *blocking_only.values(), *followups.values())
                )
            )
            if hits:
                # review.md holds the selected style only; a hit elsewhere is in run.json, under the first key
                # whose variants hold it
                where = rdir / "review.md"
                if not scan_secrets(preview):
                    groups = (("styles", styles), ("blocking_only", blocking_only), ("followups", followups))
                    key = next(
                        (
                            k
                            for k, variants in groups
                            if scan_secrets("\n".join(_preview(v["body"], v["comments"]) for v in variants.values()))
                        ),
                        "styles",  # a hit only across two texts' join: run.json holds them all
                    )
                    where = f'{rdir / "run.json"} under "{key}"'
                raise Abort(
                    f"the rendered review contains what looks like a secret ({_shown(hits)}); nothing posted. "
                    f"It is in {where}"
                )

            if opts.dry_run:
                print(preview, file=out)
                run.data["status"] = "printed"
                run.save()
                # what `post` publishes, kept apart from run.json: the next run of this head rewrites that from its
                # start, and its own review, never printed, must not take the place of the one the user read
                (rdir / "dry-run.json").write_text(
                    json.dumps(
                        {
                            "review": run.data["review"],
                            "styles": styles,
                            "blocking_only": blocking_only,
                            "followups": followups,
                        },
                        indent=2,
                        default=str,
                    )
                )
                return EXIT_OK

            event = _choose_event(opts, own, state, isatty, ask, out, preview)
            if event is None:
                run.data["status"] = "skipped"
                run.save()
                _say(err, "skipped; the rendered review is in " + str(rdir / "review.md"))
                return EXIT_OK
            # Another run on this head (a different --out-dir, or one started before this one posted) saw no
            # marker at its start either: the check is repeated here, after the rounds, before anything goes out.
            url, n_comments = _publish(
                gh,
                target,
                info.head_sha,
                opts.force,
                event,
                rendered["body"],
                rendered["comments"],
                err,
                already=f"head {info.head_sha[:12]} got a pr-duet review from another run while this one was "
                f"reviewing; nothing posted. This run's review is in {rdir / 'review.md'}",
                moved="the PR head moved while reviewing; nothing posted. Rerun on the new head",
            )
            run.data["post"] = {
                "event": event,
                "style": style,
                "blocking_only": False,
                "followups": False,
                "url": url,
                "comments": n_comments,
            }
            run.data["status"] = "posted"
            run.save()
            print(url or target.url, file=out)
            return EXIT_OK
        except BaseException as e:
            if run is not None:
                run.data["status"] = "aborted: interrupted" if isinstance(e, KeyboardInterrupt) else f"aborted: {e}"
                run.save()
            raise
        finally:
            if worktree is not None and clone is not None:
                if opts.keep:
                    _say(err, f"--keep: worktree left in place, credential copies remain under {worktree}")
                else:
                    try:
                        co.remove_worktree(clone, worktree)
                    except co.CheckoutError as e:
                        _say(err, f"worktree not removed: {e}")
            _remove_gh_dirs(rdir)
            lock.unlink(missing_ok=True)


def _remove_gh_dirs(rdir: Path) -> None:
    """The reviewers' gh config dirs (forge.reviewer_env) in a run dir: each holds a token."""
    for d in rdir.glob("gh-*"):
        shutil.rmtree(d, ignore_errors=True)


def _post(opts: PostOptions, cfg: Config, gh: forge.Gh, out: TextIO, err: TextIO) -> int:
    if opts.event is not None and opts.event not in forge.EVENTS:
        raise UsageError(f"--event must be one of {', '.join(forge.EVENTS)}")
    _check_style(opts.style)
    if opts.blocking_only and opts.followups:
        raise UsageError("--followups and --blocking-only cannot be combined: post one, then the other")
    try:
        target = forge.parse_target(opts.target, co.origin_url(opts.cwd))
    except forge.ForgeError as e:
        raise UsageError(str(e)) from None
    forge.trust_host(gh, target.host)
    with forge.account(gh, gh_user_for(cfg, target.owner), target.host):
        info = forge.pr_info(gh, target)
        _check_open(info, target.url, opts.force)
        own = info.author.lower() in {s.lower() for s in cfg.self_logins}
        if own and opts.event not in (None, "comment"):
            raise UsageError(
                "pr-duet posts COMMENT reviews on your own PRs; --event approve/request-changes is not allowed"
            )
        if not own and not opts.event:
            raise UsageError("someone else's PR: pass --event comment|approve|request-changes")
        event = forge.EVENTS[opts.event or "comment"]
        rdir = run_dir(artifacts_root(opts.out_dir), target, info.head_sha)
        saved = rdir / "dry-run.json"  # the last dry run's review, whatever later runs of the head left in run.json
        data = json.loads(saved.read_text()) if saved.exists() else {}
        review = data.get("review") or {}
        if not review.get("body"):
            raise Abort(
                f"no rendered review for head {info.head_sha[:12]} under {rdir}; "
                f"run `pr-duet review {target.url} --dry-run` first"
            )
        if opts.style is not None and opts.style != review.get("style"):
            review = (data.get("styles") or {}).get(opts.style) or {}
            if not review.get("body"):
                raise Abort(
                    f"the dry run of head {info.head_sha[:12]} saved no {opts.style} review; "
                    f"run `pr-duet review {target.url} --dry-run --style {opts.style}`"
                )
        style = opts.style or review.get("style")
        for flag, key, name in (
            (opts.blocking_only, "blocking_only", "blocking-only"),
            (opts.followups, "followups", "follow-ups"),
        ):
            if flag:
                review = ((data.get(key) or {}).get(style) or {}) if style else {}
                if not review.get("body"):
                    raise Abort(
                        f"the dry run of head {info.head_sha[:12]} saved no {name} review; run the review again"
                    )
        lock = rdir / ".lock"
        _take_lock(lock, err)
        try:
            body, comments = review["body"], list(review.get("comments") or [])
            preview = _preview(body, comments)
            hits = scan_secrets(preview)  # the saved text is scanned again: it is what goes out
            if hits:
                raise Abort(f"the rendered review contains what looks like a secret ({_shown(hits)}); nothing posted")
            url, n_comments = _publish(
                gh,
                target,
                info.head_sha,
                opts.force,
                event,
                body,
                comments,
                err,
                already=f"head {info.head_sha[:12]} already has a pr-duet review on {target.url}; rerun with --force",
                moved="the PR head moved; nothing posted. Rerun the review on the new head",
            )
            data["post"] = {
                "event": event,
                "style": style,
                "blocking_only": opts.blocking_only,
                "followups": opts.followups,
                "url": url,
                "comments": n_comments,
            }
            data["status"] = "posted"
            saved.write_text(json.dumps(data, indent=2, default=str))
            # review.md is what was posted, which `show` prints: the dry run wrote the style it printed, not this one
            (rdir / "review.md").write_text(preview)
            print(url or target.url, file=out)
            return EXIT_OK
        finally:
            lock.unlink(missing_ok=True)


def _run_sides(pool_jobs: dict[str, Callable[[], T]], runners: Mapping[str, Runner]) -> dict[str, T]:
    """Run each side's job in parallel. The first failure, or Ctrl-C, cancels the sides still running.

    Each CLI runs in its own session, so neither Ctrl-C nor the other side's abort would reach it otherwise.
    A side cancelled that way fails too, after its transcript is scanned: a write it ran before the kill is the
    failure reported, not the first side's timeout or the interrupt.
    """
    pool = ThreadPoolExecutor(max_workers=max(1, len(pool_jobs)))
    futures: dict[Future, str] = {pool.submit(job): side for side, job in pool_jobs.items()}
    try:
        done, pending = wait(futures, return_when=FIRST_EXCEPTION)
        failed = [f for f in futures if f in done and f.exception() is not None]
        if failed:
            for f in pending:
                runners[futures[f]].cancel()
            wait(pending)
            _raise_writes(futures)
            raise failed[0].exception()
        return {side: f.result() for f, side in futures.items()}
    except KeyboardInterrupt as e:
        running = [f for f in futures if not f.done()]
        for f in running:
            runners[futures[f]].cancel()
        wait(running, timeout=KILL_GRACE_S)
        _raise_writes(futures, e)
        raise
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _raise_writes(futures: Mapping[Future, str], cause: BaseException | None = None) -> None:
    """Raise what every finished side reports it wrote, in SIDES order, if any side does."""
    wrote = [e for f in futures if f.done() and not f.cancelled() and isinstance(e := f.exception(), ReviewerWrote)]
    if wrote:
        raise (wrote[0] if len(wrote) == 1 else ReviewerWrote("; ".join(str(e) for e in wrote))) from cause


def _require(raw):
    if raw is None:
        raise DocError("no JSON document in the reply")
    return raw


def _check_commands(
    side: str, commands: list[str], tools: list[str], allowed_tools: list[str], network: bool, failed: str | None = None
) -> None:
    """Abort on a mutating command or a disallowed MCP tool in what the reviewer ran. `failed` is the runner's
    error when the call did not return: what ran before the failure is checked all the same, and named."""
    before = f" before it failed ({failed})" if failed else ""
    hits = scan_commands(commands)
    if hits:
        redacted = (
            " (Codex redacted part of this command in its log, and no command the pre-run hook let through matches it)"
            if side == "codex" and REDACTED in hits[0]
            else ""
        )
        raise ReviewerWrote(f"{side} ran a mutating command{before}, nothing posted: {hits[0]}{redacted}")
    # A child agent Codex spawns (collab__*) runs commands its own stream never shows, so no tool call of Codex is
    # allowed but hosted web search with the network on and the MCP tools its runner kept on (`allowed_tools` is
    # then runners.codex.mcp_tools, empty air-gapped). Air-gapped, web search is switched off; one that ran all the
    # same aborts. Every other MCP server is disabled before every call (runners.codex._flags), and every other tool
    # of a kept server too; an MCP call outside the list that ran all the same aborts.
    # A Claude subagent (Agent, Task) is the same blind spot: the default deny list names both, but a configured
    # one replaces it, so a call aborts whatever the lists say. A Claude call that Claude Code itself denied never
    # ran and is not in `commands` or `tools` (runners.claude._denied); Codex reports no such list.
    if side == "codex":
        bad = [
            t
            for t in tools
            if not (network and t == "web_search") and not (t.startswith("mcp__") and t in allowed_tools)
        ]
    else:
        bad = [
            t
            for t in tools
            if t in CLAUDE_CHILD_AGENT_TOOLS or (t.startswith("mcp__") and not mcp_allowed(t, allowed_tools))
        ]
    if bad:
        what = (
            "delegated to a child agent whose commands are not scanned"
            if bad[0].startswith("collab__") or bad[0] in CLAUDE_CHILD_AGENT_TOOLS
            else "searched the web with the network off"
            if bad[0] == "web_search"
            else "called an MCP tool outside the allowlist"
        )
        raise ReviewerWrote(f"{side} {what}{before}, nothing posted: {bad[0]}")


def _produced_output(raw: Path) -> bool:
    try:
        events = parse_jsonl(raw.read_text())
    except OSError:
        return False
    return any(e.get("type") == "assistant" or str(e.get("type", "")).startswith("item.") for e in events)


def _tripwire(before: dict, after: dict) -> None:
    changes = co.tripwire_diff(before, after)
    if changes:
        raise Abort("a reviewer changed the worktree, nothing posted: " + ", ".join(changes[:10]))


def _resolve_clone(opts: RunOptions, target: forge.Target, root: Path, err: TextIO, env: dict) -> Path:
    if opts.repo_dir:
        if not co.origin_matches(opts.repo_dir, target.host, target.owner, target.repo):
            _say(err, f"--repo-dir {opts.repo_dir} origin does not match {target.repo_ref}; using it anyway")
        return opts.repo_dir
    if co.origin_matches(opts.cwd, target.host, target.owner, target.repo):
        return opts.cwd
    _say(err, f"no local clone of {target.repo_ref} here; using the cache clone under {root / 'clones'}")
    return co.ensure_clone(root, target.owner, target.repo, env=env, host=target.host)


def _choose_event(
    opts: RunOptions, own: bool, state: ReviewState, isatty: bool, ask, out: TextIO, preview: str
) -> str | None:
    if own:
        return forge.EVENTS["comment"]
    if opts.yes:
        return forge.EVENTS[opts.event]
    print(preview, file=out)
    suggested = opts.event or suggest_event(state)
    print(f"Suggested event from the findings: {suggested}", file=out)
    try:
        answer = (
            ask(f"Post as [c]omment / [a]pprove / [r]equest changes / [s]kip (default: {suggested}): ").strip().lower()
        )
    except EOFError:
        raise UsageError("no answer at the gate; nothing posted")
    choice = {
        "": suggested,
        "c": "comment",
        "comment": "comment",
        "a": "approve",
        "approve": "approve",
        "r": "request-changes",
        "request-changes": "request-changes",
        "s": None,
        "skip": None,
    }
    if answer not in choice:
        raise UsageError(f"unrecognised answer {answer!r}; nothing posted")
    picked = choice[answer]
    return None if picked is None else forge.EVENTS[picked]
