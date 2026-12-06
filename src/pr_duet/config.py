"""Configuration: defaults, ~/.config/pr-duet/config.toml, CLI overrides."""

from __future__ import annotations

import dataclasses
import math
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from pr_duet.hook import codex_mcp_rule

DEFAULT_ALLOWED_TOOLS: list[str] = [
    "Read",
    "Glob",
    "Grep",
    "WebFetch",
    "Bash(git log:*)",
    "Bash(git show:*)",
    "Bash(git diff:*)",
    "Bash(git blame:*)",
    "Bash(git grep:*)",
    "Bash(gh pr view:*)",
    "Bash(gh pr diff:*)",
    "Bash(gh pr checks:*)",
    "Bash(gh issue view:*)",
    "Bash(gh run view:*)",
    "Bash(gh api:*)",
    "Bash(python3 ~/.claude/skills/snowflake-dwh/scripts/snowflake_query.py:*)",
    "Bash(rg:*)",
    "Bash(cat:*)",
    "Bash(ls:*)",
    "Bash(head:*)",
    "Bash(wc:*)",
    "mcp__claude_ai_Linear__get_issue",
    "mcp__claude_ai_Linear__list_comments",
    "mcp__claude_ai_Linear__list_issues",
]

# The Codex MCP tools a networked run keeps on, by exact name, from servers in ~/.codex/config.toml (`codex mcp add
# linear --url https://mcp.linear.app/mcp`). Every other server, and every other tool of these, is switched off.
DEFAULT_CODEX_ALLOWED_TOOLS: list[str] = [
    "mcp__linear__get_issue",
    "mcp__linear__list_comments",
    "mcp__linear__list_issues",
]

# Claude write prevention: deny list on top of the allowlist, which cannot restrict Bash where a managed Claude Code
# policy allows `Bash(*)` (docs/runners.md, Claude allow and deny lists).
DEFAULT_DISALLOWED_TOOLS: list[str] = [
    "Edit",
    "Write",
    "NotebookEdit",
    # A subagent's tool calls are aggregated, not streamed, so its Bash never reaches the transcript scan.
    "Agent",
    "Task",
    "Bash(git push:*)",
    "Bash(git commit:*)",
    "Bash(git checkout:*)",
    "Bash(git switch:*)",
    "Bash(git reset:*)",
    "Bash(git rebase:*)",
    "Bash(git merge:*)",
    "Bash(git stash:*)",
    "Bash(git clean:*)",
    "Bash(git cherry-pick:*)",
    "Bash(git am:*)",
    "Bash(git apply:*)",
    "Bash(git worktree:*)",
    "Bash(git tag:*)",
    # branch mutations by flag; the listing forms (bare, -a, -r, --list, --contains ...) stay allowed
    "Bash(git branch -D:*)",
    "Bash(git branch -d:*)",
    "Bash(git branch --delete:*)",
    "Bash(git branch -f:*)",
    "Bash(git branch --force:*)",
    "Bash(git branch -m:*)",
    "Bash(git branch -M:*)",
    "Bash(git branch --move:*)",
    "Bash(git branch -c:*)",
    "Bash(git branch -C:*)",
    "Bash(git branch --copy:*)",
    "Bash(git branch -u:*)",
    "Bash(git branch --set-upstream-to:*)",
    "Bash(git branch --unset-upstream:*)",
    "Bash(git branch --edit-description:*)",
    "Bash(git -C:*)",
    "Bash(git config:*)",
    "Bash(git remote:*)",
    "Bash(git update-ref:*)",
    "Bash(git symbolic-ref:*)",
    "Bash(git notes:*)",
    "Bash(git replace:*)",
    # gh takes -R/--repo before the command group, where the prefix rules below cannot see the group
    "Bash(gh -R:*)",
    "Bash(gh --repo:*)",
    "Bash(gh --repo=:*)",
    "Bash(gh pr edit:*)",
    "Bash(gh pr merge:*)",
    "Bash(gh pr review:*)",
    "Bash(gh pr comment:*)",
    "Bash(gh pr close:*)",
    "Bash(gh pr ready:*)",
    "Bash(gh pr create:*)",
    "Bash(gh pr checkout:*)",
    "Bash(gh pr reopen:*)",
    "Bash(gh pr lock:*)",
    "Bash(gh pr unlock:*)",
    "Bash(gh pr update-branch:*)",
    "Bash(gh co:*)",
    "Bash(gh issue create:*)",
    "Bash(gh issue edit:*)",
    "Bash(gh issue comment:*)",
    "Bash(gh issue close:*)",
    "Bash(gh issue delete:*)",
    "Bash(gh issue reopen:*)",
    "Bash(gh issue lock:*)",
    "Bash(gh issue unlock:*)",
    "Bash(gh issue pin:*)",
    "Bash(gh issue unpin:*)",
    "Bash(gh issue transfer:*)",
    "Bash(gh issue develop:*)",
    "Bash(gh repo delete:*)",
    "Bash(gh repo edit:*)",
    "Bash(gh repo create:*)",
    "Bash(gh repo fork:*)",
    "Bash(gh repo sync:*)",
    "Bash(gh repo rename:*)",
    "Bash(gh repo archive:*)",
    "Bash(gh repo unarchive:*)",
    "Bash(gh repo set-default:*)",
    "Bash(gh repo deploy-key:*)",
    "Bash(gh repo autolink:*)",
    "Bash(gh repo clone:*)",
    "Bash(gh release:*)",
    "Bash(gh workflow run:*)",
    "Bash(gh workflow enable:*)",
    "Bash(gh workflow disable:*)",
    "Bash(gh run rerun:*)",
    "Bash(gh run cancel:*)",
    "Bash(gh run delete:*)",
    "Bash(gh run download:*)",
    "Bash(gh cache delete:*)",
    # whole groups the reviewers have no read-only use for
    "Bash(gh project:*)",
    "Bash(gh codespace:*)",
    "Bash(gh secret:*)",
    "Bash(gh variable:*)",
    "Bash(gh label:*)",
    "Bash(gh gist:*)",
    "Bash(gh ssh-key:*)",
    "Bash(gh gpg-key:*)",
    "Bash(gh auth:*)",
    "Bash(gh extension:*)",
    "Bash(gh alias:*)",
    "Bash(gh config:*)",
    "Bash(gh api -X:*)",
    "Bash(gh api --method:*)",
    "Bash(gh api -f:*)",
    "Bash(gh api -F:*)",
    "Bash(gh api --field:*)",
    "Bash(gh api --raw-field:*)",
    "Bash(gh api --input:*)",
    "Bash(curl -X:*)",
    "Bash(curl --request:*)",
    "Bash(curl -d:*)",
    "Bash(curl --data:*)",
    "Bash(curl --data-binary:*)",
    "Bash(curl --data-raw:*)",
    "Bash(curl -F:*)",
    "Bash(curl --form:*)",
    "Bash(curl -T:*)",
    "Bash(curl --upload-file:*)",
    "Bash(rm:*)",
    "Bash(mv:*)",
    "Bash(cp:*)",
    "Bash(touch:*)",
    "Bash(tee:*)",
    "Bash(mkdir:*)",
    "Bash(chmod:*)",
    "Bash(chown:*)",
    "Bash(ln:*)",
    "Bash(sed -i:*)",
    "Bash(truncate:*)",
    "Bash(dd:*)",
]

# Extra denials air-gapped mode (network = false) adds to the deny list.
AIRGAP_DISALLOWED_TOOLS: list[str] = ["Bash", "WebFetch", "WebSearch"]

AIRGAP_ALLOWED_TOOLS: list[str] = ["Read", "Glob", "Grep"]


@dataclass(frozen=True)
class RepoLink:
    trusted_clone: str
    link: list[str]


@dataclass
class Config:
    self_logins: list[str] = field(default_factory=list)
    max_rounds: int = 4
    min_confidence: float = 0.5
    timeout_min: int = 20
    max_refusals: int = 5  # per reviewer and run: calls the pre-run hook refuses before the run aborts
    effort: str = "high"
    network: bool = True
    gh_accounts: dict[str, str] = field(default_factory=dict)
    claude_model: str = ""
    claude_allowed_tools: list[str] = field(default_factory=lambda: list(DEFAULT_ALLOWED_TOOLS))
    claude_disallowed_tools: list[str] = field(default_factory=lambda: list(DEFAULT_DISALLOWED_TOOLS))
    codex_model: str = ""
    codex_allowed_tools: list[str] = field(default_factory=lambda: list(DEFAULT_CODEX_ALLOWED_TOOLS))
    codex_sandbox: str = ""  # empty = workspace-write; "danger-full-access" is the seatbelt fallback. Ignored when network is off: air-gapped runs are always read-only
    repos: dict[str, RepoLink] = field(default_factory=dict)
    style_own: str = "full"  # comment style on PRs by self_logins (render.STYLES)
    style_others: str = "facts"  # and on everyone else's: no sign of how a finding was reached


_TOP_KEYS = {
    "self_logins",
    "max_rounds",
    "min_confidence",
    "timeout_min",
    "max_refusals",
    "effort",
    "network",
    "gh_accounts",
    "claude",
    "codex",
    "repos",
    "style_own",
    "style_others",
}


def config_path(env: Mapping[str, str] = os.environ) -> Path:
    xdg = env.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path(env.get("HOME", str(Path.home()))) / ".config"
    return base / "pr-duet" / "config.toml"


def load_config(path: Path | None = None, env: Mapping[str, str] = os.environ) -> Config:
    path = path or config_path(env)
    if not path.exists():
        return Config()
    raw: dict[str, Any] = tomllib.loads(path.read_text())
    unknown = set(raw) - _TOP_KEYS
    if unknown:
        raise ValueError(f"unknown config key(s) in {path}: {', '.join(sorted(unknown))}")
    cfg = Config()
    for key in (
        "self_logins",
        "max_rounds",
        "min_confidence",
        "timeout_min",
        "max_refusals",
        "effort",
        "network",
        "style_own",
        "style_others",
    ):
        if key in raw:
            setattr(cfg, key, raw[key])
    accounts = raw.get("gh_accounts", {})
    if not isinstance(accounts, dict) or not all(isinstance(v, str) for v in accounts.values()):
        raise ValueError(f"config {path}: [gh_accounts] must be a table of strings")
    cfg.gh_accounts = dict(accounts)
    for table in ("claude", "codex"):
        if not isinstance(raw.get(table, {}), dict):
            raise ValueError(f"config {path}: [claude] and [codex] must be tables")
    claude = raw.get("claude", {})
    cfg.claude_model = claude.get("model", "")
    if claude.get("allowed_tools"):
        cfg.claude_allowed_tools = list(claude["allowed_tools"])
    if claude.get("disallowed_tools"):
        cfg.claude_disallowed_tools = list(claude["disallowed_tools"])
    codex = raw.get("codex", {})
    cfg.codex_model = codex.get("model", "")
    cfg.codex_sandbox = codex.get("sandbox", "")
    if "allowed_tools" in codex:  # an empty list is a choice here: Codex with no MCP tool at all
        cfg.codex_allowed_tools = codex["allowed_tools"]
    repos = raw.get("repos", {})
    if not isinstance(repos, dict):
        raise ValueError(f"config {path}: [repos] must be a table of tables, each with trusted_clone")
    for key, entry in repos.items():
        if not isinstance(entry, dict) or "trusted_clone" not in entry:
            raise ValueError(f"config {path}: [repos.{key}] needs trusted_clone")
        cfg.repos[key] = RepoLink(entry["trusted_clone"], list(entry.get("link", [])))
    return validate(cfg)


EFFORTS = ("low", "medium", "high", "xhigh")
STYLES = ("facts", "full")  # review comment styles, see render


def _finite_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def validate(cfg: Config) -> Config:
    """Type and range checks on the settings the run computes with, from the file and from the command line
    alike. A confidence floor above 1 would silently drop every finding and suggest approval; a string where a
    bool is expected would read as true and switch the network on."""
    if not _finite_number(cfg.min_confidence) or not 0 <= cfg.min_confidence <= 1:
        raise ValueError(f"min_confidence must be a number between 0 and 1, got {cfg.min_confidence!r}")
    if not isinstance(cfg.max_rounds, int) or isinstance(cfg.max_rounds, bool) or cfg.max_rounds < 1:
        raise ValueError(f"max_rounds must be a whole number of at least 1, got {cfg.max_rounds!r}")
    if not _finite_number(cfg.timeout_min) or cfg.timeout_min <= 0:
        raise ValueError(f"timeout_min must be a number above 0, got {cfg.timeout_min!r}")
    if not isinstance(cfg.max_refusals, int) or isinstance(cfg.max_refusals, bool) or cfg.max_refusals < 0:
        raise ValueError(f"max_refusals must be a whole number of at least 0, got {cfg.max_refusals!r}")
    if cfg.effort not in EFFORTS:
        raise ValueError(f"effort must be one of {', '.join(EFFORTS)}, got {cfg.effort!r}")
    if not isinstance(cfg.network, bool):
        raise ValueError(f"network must be true or false, got {cfg.network!r}")
    if not isinstance(cfg.self_logins, list) or not all(isinstance(s, str) for s in cfg.self_logins):
        raise ValueError(f"self_logins must be a list of strings, got {cfg.self_logins!r}")
    for key in ("style_own", "style_others"):
        if getattr(cfg, key) not in STYLES:
            raise ValueError(f"{key} must be one of {', '.join(STYLES)}, got {getattr(cfg, key)!r}")
    tools = cfg.codex_allowed_tools
    if not isinstance(tools, list) or not all(isinstance(t, str) and codex_mcp_rule(t) for t in tools):
        raise ValueError(
            "[codex] allowed_tools must list exact MCP tool names as mcp__<server>__<tool> (no globs, no bare "
            f"server, no `__` inside either part), got {tools!r}"
        )
    return cfg


def apply_overrides(cfg: Config, **overrides: Any) -> Config:
    out = dataclasses.replace(cfg)
    for key, value in overrides.items():
        if value is None:
            continue
        if not hasattr(out, key):
            raise ValueError(f"unknown config field: {key}")
        setattr(out, key, value)
    return validate(out)


def _folded_get(table: Mapping[str, Any], key: str) -> Any:
    """GitHub owner and repository names are case-insensitive, so `Acme-Corp/x` finds `acme-corp/x`."""
    return next((v for k, v in table.items() if k.lower() == key.lower()), None)


def gh_user_for(cfg: Config, owner: str) -> str | None:
    return _folded_get(cfg.gh_accounts, owner) or cfg.gh_accounts.get("default")


def repo_link_for(cfg: Config, owner: str, repo: str) -> RepoLink | None:
    return _folded_get(cfg.repos, f"{owner}/{repo}")
