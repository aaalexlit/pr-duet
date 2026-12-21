"""Command line: pr-duet review | post | check | show | install-skills (docs/architecture.md)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import TextIO

from pr_duet import __version__
from pr_duet.checkout import CheckoutError, git, origin_url
from pr_duet.config import STYLES, Config, apply_overrides, load_config
from pr_duet.forge import EVENTS, ForgeError, Gh, account, parse_target
from pr_duet.install import install_skills
from pr_duet.run import (
    EXIT_FAIL,
    EXIT_OK,
    EXIT_USAGE,
    PostOptions,
    RunOptions,
    artifacts_root,
    default_runners,
    post,
    pr_dir,
    review,
)
from pr_duet.runners.base import RunnerError


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise _Usage(message)


class _Usage(Exception):
    pass


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(prog="pr-duet", description="Claude Code and Codex cross-review a pull request, then post one review.")
    p.add_argument("--version", action="version", version=f"pr-duet {__version__}")
    sub = p.add_subparsers(dest="command", required=True, parser_class=_Parser)  # subparser errors must also return 2

    r = sub.add_parser("review", help="review a PR and post (or print) the result")
    r.add_argument("target", help="PR URL, or a number resolved against the current directory's origin")
    r.add_argument("--dry-run", action="store_true", help="print the review instead of posting it")
    r.add_argument("--yes", action="store_true", help="skip the gate on someone else's PR (needs --event)")
    r.add_argument(
        "--force",
        action="store_true",
        help="post even if this head already has a pr-duet review, or the PR is closed or merged",
    )
    r.add_argument("--keep", action="store_true", help="leave the worktree in place")
    r.add_argument("--event", choices=sorted(EVENTS), help="review event on someone else's PR")
    r.add_argument(
        "--style",
        choices=list(STYLES),
        help="facts: findings only; full: also who found and judged each (default: style_own/style_others)",
    )
    r.add_argument("--directions", help="what the reviewers should pay attention to, as text added to their brief")
    r.add_argument(
        "--since",
        metavar="SHA",
        help="review only what changed since this commit; falls back to a full review if it is not an ancestor of head",
    )
    r.add_argument("--max-rounds", type=int, dest="max_rounds")
    r.add_argument("--min-confidence", type=float, dest="min_confidence")
    r.add_argument("--effort", choices=["low", "medium", "high", "xhigh"])
    r.add_argument("--claude-model", dest="claude_model")
    r.add_argument("--codex-model", dest="codex_model")
    r.add_argument("--timeout", type=int, dest="timeout_min", help="minutes per reviewer call")
    r.add_argument("--repo-dir", type=Path, dest="repo_dir", help="local clone to add the worktree to")
    r.add_argument("--out-dir", type=Path, dest="out_dir", help="artifacts root (default ~/.cache/pr-duet)")
    r.add_argument("--no-network", action="store_true", dest="no_network", help="air-gapped reviewers")

    po = sub.add_parser("post", help="post the review the last --dry-run printed for the PR's current head")
    po.add_argument("target", help="PR URL, or a number resolved against the current directory's origin")
    po.add_argument("--event", choices=sorted(EVENTS), help="review event on someone else's PR (own PRs: comment)")
    po.add_argument("--style", choices=list(STYLES), help="post this style instead of the one the dry run printed")
    variant = po.add_mutually_exclusive_group()
    variant.add_argument(
        "--blocking-only",
        action="store_true",
        dest="blocking_only",
        help="post only what blocks (agreed, introduced P0 and P1), with a line saying the rest was left out",
    )
    variant.add_argument(
        "--followups",
        action="store_true",
        help="post only what --blocking-only left out (non-blocking suggestions), after a blocking-only post",
    )
    po.add_argument(
        "--force",
        action="store_true",
        help="post even if this head already has a pr-duet review, or the PR is closed or merged",
    )
    po.add_argument("--out-dir", type=Path, dest="out_dir", help="artifacts root the dry run used")

    sub.add_parser("check", help="gh reads GitHub as each configured account; one-line brief to each reviewer")

    s = sub.add_parser("show", help="print the last run's review and finding states")
    s.add_argument("target")
    s.add_argument("--out-dir", type=Path, dest="out_dir")

    i = sub.add_parser(
        "install-skills",
        help="copy the /pr-duet and /pr-duet-loop Claude Code skills into $CLAUDE_CONFIG_DIR/skills (or ~/.claude/skills)",
    )
    mode = i.add_mutually_exclusive_group()
    mode.add_argument(
        "--link", action="store_true", help="symlink to the installed package's skills instead of copying"
    )
    mode.add_argument("--uninstall", action="store_true", help="remove what install-skills put there, nothing else")
    return p


def main(argv: list[str] | None = None, out: TextIO | None = None, err: TextIO | None = None) -> int:
    out = out or sys.stdout  # resolved per call so pytest's capsys sees the output
    err = err or sys.stderr
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except _Usage as e:
        print(f"pr-duet: {e}", file=err)
        print(parser.format_usage(), file=err, end="")
        return EXIT_USAGE
    except SystemExit as e:  # --version / --help
        return int(e.code or 0)
    if args.command == "install-skills":  # needs no config, so a broken config.toml cannot block it
        return install_skills(os.environ, link=args.link, uninstall=args.uninstall, out=out, err=err)
    try:
        cfg = load_config()
    except (ValueError, KeyError, TypeError, AttributeError) as e:  # safety net: any malformed config is a usage error
        print(f"pr-duet: invalid config: {e}", file=err)
        return EXIT_USAGE
    if args.command == "review":
        try:
            cfg = apply_overrides(
                cfg,
                max_rounds=args.max_rounds,
                min_confidence=args.min_confidence,
                effort=args.effort,
                claude_model=args.claude_model,
                codex_model=args.codex_model,
                timeout_min=args.timeout_min,
                network=False if args.no_network else None,
            )
        except ValueError as e:  # an out-of-range override, caught before any reviewer starts
            print(f"pr-duet: {e}", file=err)
            return EXIT_USAGE
        opts = RunOptions(
            target=args.target,
            dry_run=args.dry_run,
            yes=args.yes,
            force=args.force,
            keep=args.keep,
            event=args.event,
            style=args.style,
            directions=args.directions,
            since=args.since,
            repo_dir=args.repo_dir,
            out_dir=args.out_dir,
        )
        return _interrupted_is_a_failure(lambda: review(opts, cfg, out=out, err=err), err)
    if args.command == "post":
        popts = PostOptions(
            target=args.target,
            event=args.event,
            style=args.style,
            force=args.force,
            blocking_only=args.blocking_only,
            followups=args.followups,
            out_dir=args.out_dir,
        )
        return _interrupted_is_a_failure(lambda: post(popts, cfg, out=out, err=err), err)
    if args.command == "check":
        return check(cfg, out, err)
    return show(args.target, cfg, Path.cwd(), args.out_dir, out, err)


def _interrupted_is_a_failure(run, err: TextIO) -> int:
    """Ctrl-C, SIGTERM or SIGHUP: the run has cancelled both reviewers and cleaned up by the time this is reached."""
    try:
        return run()
    except KeyboardInterrupt:
        print("pr-duet: interrupted; nothing posted", file=err)
        return EXIT_FAIL


CHECK_SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}
CHECK_BRIEF = (
    "This is a connectivity check for pr-duet. Do not run any tools. "
    'Reply with exactly the JSON document {"ok": true} and nothing else.'
)


def check_gh(cfg: Config, out: TextIO) -> bool:
    """gh reads GitHub as a run would: each [gh_accounts] user pinned from gh's store, or the exported token, or,
    with neither, the active account. `gh api user` is read-only and needs a token GitHub accepts."""
    gh = Gh()
    exported = gh.has_token_for("github.com")  # [gh_accounts] names no host, so check reads github.com
    users: list[str | None] = [None] if exported else sorted(set(cfg.gh_accounts.values())) or [None]
    ok = True
    for user in users:
        label = f"gh ({user})" if user else "gh"
        try:
            with account(gh, user):
                login = gh("api", "user", "--jq", ".login").strip()
        except (ForgeError, OSError) as e:  # OSError: no gh on PATH
            print(f"{label}: FAIL: {e}", file=out)
            ok = False
            continue
        print(f"{label}: ok as {login}", file=out)
    return ok


def check(cfg: Config, out: TextIO, err: TextIO) -> int:
    rc = EXIT_OK if check_gh(cfg, out) else EXIT_FAIL
    tmp = Path(tempfile.mkdtemp(prefix="pr-duet-check-"))
    try:
        git(["init", "-q"], cwd=tmp)  # real codex exec refuses to run outside a git repo
    except CheckoutError as e:
        print(f"check: FAIL: {e}", file=out)
        shutil.rmtree(tmp, ignore_errors=True)
        return EXIT_FAIL
    try:
        try:  # Codex is asked for its MCP servers (to disable them) before either runner exists
            runners = default_runners(tmp, apply_overrides(cfg, timeout_min=2))
        except RunnerError as e:
            print(f"check: FAIL: {e}", file=out)
            return EXIT_FAIL
        codex = runners["codex"]
        if getattr(codex, "mcp_tools", None):
            print(f"codex: MCP tools on: {', '.join(codex.mcp_tools)}", file=out)
        for server in getattr(codex, "mcp_missing", []):
            # not a failure: the review runs without those tools, and the brief says so
            print(
                f"codex: note: [codex] allowed_tools names the MCP server {server}, which Codex has not configured "
                f"or has off; add it with `codex mcp add {server} ...`",
                file=out,
            )
        for side, runner in runners.items():
            try:
                res = runner.start(CHECK_BRIEF, CHECK_SCHEMA, tmp / side)
            except RunnerError as e:
                print(f"{side}: FAIL: {e}", file=out)
                rc = EXIT_FAIL
                continue
            if isinstance(res.doc, dict) and res.doc.get("ok") is True:
                print(f"{side}: ok ({res.seconds:.1f}s)", file=out)
            else:
                print(f"{side}: FAIL: reply was {res.text[:200]!r}", file=out)
                rc = EXIT_FAIL
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return rc


def show(target_arg: str, cfg: Config, cwd: Path, out_dir: Path | None, out: TextIO, err: TextIO) -> int:
    try:
        target = parse_target(target_arg, origin_url(cwd))
    except ForgeError as e:
        print(f"pr-duet: {e}", file=err)
        return EXIT_USAGE
    runs_dir = pr_dir(artifacts_root(out_dir), target)
    runs = [p for p in runs_dir.iterdir() if p.is_dir()] if runs_dir.exists() else []
    if not runs:
        print(f"pr-duet: no runs recorded for {target.url} under {runs_dir}", file=err)
        return EXIT_FAIL

    def stamp(p: Path) -> float:  # run.json is rewritten by reruns; the directory mtime is not
        rj = p / "run.json"
        return (rj if rj.exists() else p).stat().st_mtime

    latest = max(runs, key=stamp)
    review_md = latest / "review.md"
    run_json = latest / "run.json"
    data = json.loads(run_json.read_text()) if run_json.exists() else {}
    print(f"run: {latest}  status: {data.get('status', 'unknown')}", file=out)
    if review_md.exists():
        print(review_md.read_text(), file=out)
    findings = (data.get("state") or {}).get("findings") or {}
    if findings:
        print("| id | side | status | severity | origin | location | claim |", file=out)
        print("| --- | --- | --- | --- | --- | --- | --- |", file=out)
        for fid, fs in findings.items():
            f = fs["finding"]
            print(
                f"| {fid} | {fs['side']} | {fs['status']} | {f['severity']} | {f.get('origin', 'introduced')} "
                f"| `{f['file']}:{f['line_start']}` | {f['claim']} |",
                file=out,
            )
    return EXIT_OK
