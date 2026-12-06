"""PreToolUse hook for both reviewers: refuse, before it runs, a reviewer call that the after-the-fact checks
(run._check_commands) would abort on, so the reviewer hears why and the review goes on (docs/guards.md, Pre-run hook).
Claude Code gets it through `--settings` (settings), Codex through one `-c` override (codex_config).

The reviewer's CLI runs it as `hook_command(allowed_tools)` spells it: this interpreter, isolated (`-I`), under
`env -i`, so nothing from the PR checkout or the reviewer's environment (tokens included) reaches it. It reads
the hook event on stdin and prints a deny decision, or nothing to let the call through. It fails closed: input
it cannot read, or any error while checking, is a refusal. A hook that cannot start at all lets the call run,
and the transcript scan and the tripwire catch it afterwards as before.

Given `--log <file>` (Codex), it appends each shell command it lets through to that file, one JSON line each:
Codex redacts secret-shaped text in the commands of its --json stream, which can leave the transcript scan a
command that no longer parses, and runners.codex.as_the_hook_saw puts back the text the hook judged."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
from pathlib import Path

# Every refusal reason starts with this: runners.claude reads a denied call's tool_result for it to tell a
# refusal of this hook from Claude Code's own permission denials.
REFUSED = "pr-duet refused this call:"
_NEXT = "Nothing ran. Use a read-only form, or go on without it; the review continues."

# the tools the hook is asked about; the rest pass without a check
MATCHER = "Bash|Agent|Task|mcp__.*"
TIMEOUT_S = 30

CLAUDE_CHILD_AGENT_TOOLS = ("Agent", "Task")
LOG_FLAG = "--log"


def hook_command(allowed_tools: list[str], log: Path | None = None) -> list[str]:
    """The hook's command line: this interpreter by absolute path, `--log <file>` when the commands it lets
    through are to be recorded, the run's MCP allow rules as arguments."""
    rules = [t for t in allowed_tools if t.startswith("mcp__")]
    logged = [LOG_FLAG, str(log)] if log is not None else []
    return ["/usr/bin/env", "-i", sys.executable, "-I", "-m", "pr_duet.hook", *logged, *rules]


def settings(allowed_tools: list[str]) -> dict:
    """The `--settings` document that installs the hook for one Claude Code call."""
    command = shlex.join(hook_command(allowed_tools))
    return {
        "hooks": {
            "PreToolUse": [
                {"matcher": MATCHER, "hooks": [{"type": "command", "command": command, "timeout": TIMEOUT_S}]}
            ]
        }
    }


# Codex hooks shell and MCP calls (MCP since 0.166; tool_name `mcp__<server>__<tool>`). Its child agents are
# switched off on every call, and so is every MCP server outside `[codex] allowed_tools` (runners.codex).
CODEX_MATCHER = "^Bash$|^mcp__.*"
# Codex skips a hook it does not trust, without a word. The trust entry of the first hook given by `-c` (session
# flags), matcher group 0, handler 0 (codex-rs/hooks/src/engine/discovery.rs and lib.rs hook_key, 0.164.0).
CODEX_TRUST_KEY = "/<session-flags>/config.toml:pre_tool_use:0:0"


def codex_config(allowed_tools: list[str], log: Path | None = None) -> str:
    """The one `-c` value that installs the hook for one Codex call and trusts that hook alone, so neither
    `--dangerously-bypass-hook-trust` (which also runs every hook nobody approved) nor a trust entry written to
    ~/.codex is needed. The hook and its trust go in one value: given as two `-c` values, the trust did not take.
    A hash Codex computes otherwise (another version) leaves the hook untrusted and skipped, and a flagged
    command then aborts the run afterwards as before. `log` is the file the hook records each command it lets
    through in; the trust hash covers it like the rest of the command."""
    command = shlex.join(hook_command(allowed_tools, log))
    group = (
        f'{{matcher={json.dumps(CODEX_MATCHER)}, hooks=[{{type="command", command={json.dumps(command)}, '
        f"timeout={TIMEOUT_S}}}]}}"
    )
    state = f"{{{json.dumps(CODEX_TRUST_KEY)}={{trusted_hash={json.dumps(codex_trust_hash(command))}}}}}"
    return f"hooks={{PreToolUse=[{group}], state={state}}}"


def codex_trust_hash(command: str) -> str:
    """The trusted_hash Codex expects for the hook: sha256 of the hook's normalized identity as compact JSON with
    sorted keys (discovery.rs hook_hash, config/src/fingerprint.rs). serde_json writes non-ASCII as raw UTF-8,
    so it is not escaped here either: a venv under `Código/` would otherwise hash differently and go untrusted."""
    identity = {
        "event_name": "pre_tool_use",
        "matcher": CODEX_MATCHER,
        "hooks": [{"type": "command", "command": command, "timeout": TIMEOUT_S, "async": False}],
    }
    raw = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()


# one segment of a Codex MCP rule: no `__` inside and no `_` at either end, so `mcp__<server>__<tool>` splits one
# way only, and the server is a bare TOML key for `-c mcp_servers.<server>...`
_SEGMENT = r"[A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*"
_CODEX_RULE = re.compile(rf"mcp__({_SEGMENT})__({_SEGMENT})")


def codex_mcp_rule(rule: str) -> tuple[str, str] | None:
    """The (server, tool) a `[codex] allowed_tools` entry names, or None when it is not one exact MCP tool name.
    Codex keeps a server's tools on by exact name (`enabled_tools`), so no glob and no bare server is taken."""
    m = _CODEX_RULE.fullmatch(rule)
    return (m.group(1), m.group(2)) if m else None


def mcp_allowed(tool: str, allowed_tools: list[str]) -> bool:
    """Whether an allow rule covers the MCP tool the way Claude Code reads it: the exact name, the bare server
    `mcp__<server>`, or `mcp__<server>__<glob>` with `*` in the tool segment only (a glob in the server segment,
    as in `mcp__*`, is skipped by Claude Code and covers nothing here either). A name alone does not say where
    its server ends: `mcp__a__b__c` is tool `b__c` of `a` or tool `c` of `a__b`, `mcp__a___c` is tool `_c` of `a`
    or tool `c` of `a_`. So a rule covers the name only when the tool segment left after the rule's server has
    no `__` and does not start with `_`, and a bare rule only for a server with neither (Claude Code reads its
    server as ending at the first `__`). Fail closed: `mcp__a` covers nothing of `mcp__ab__x`."""
    if tool in allowed_tools:
        return True
    for rule in allowed_tools:
        if not rule.startswith("mcp__"):
            continue
        if "*" not in rule:
            server, pattern = rule[len("mcp__") :], "*"
            if "__" in server or server.endswith("_"):
                continue
        else:
            server, _, pattern = rule[len("mcp__") :].rpartition("__")
            if "*" in server:
                continue
        name = tool.removeprefix(f"mcp__{server}__") if server else tool
        if name == tool or not name or "__" in name or name.startswith("_"):
            continue
        if re.fullmatch(".*".join(map(re.escape, pattern.split("*"))), name):
            return True
    return False


def refusal(tool: str, tool_input: object, allowed_tools: list[str]) -> str | None:
    """Why the call must not run, or None: the checks _check_commands makes of a Claude call after the fact."""
    if tool == "Bash":
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        if not isinstance(command, str):
            return "no command text to check"
        from pr_duet.scans import command_reason  # inside the caller's try: a scanner that fails to load refuses

        return command_reason(command)
    if tool in CLAUDE_CHILD_AGENT_TOOLS:
        return "a subagent's commands are not scanned"
    if tool.startswith("mcp__") and not mcp_allowed(tool, allowed_tools):
        return "MCP tool outside the allowlist"
    return None


def decide(raw: str, allowed_tools: list[str], log: Path | None = None) -> dict | None:
    """The hook's answer to one event: a deny decision, or None to let the call through, after recording a shell
    command it lets through in `log`."""
    try:
        event = json.loads(raw)
        tool = event["tool_name"]
        if not isinstance(tool, str):
            raise TypeError("tool_name is not a string")
        reason = refusal(tool, event.get("tool_input"), allowed_tools)
    except Exception as e:
        reason = f"the call could not be checked ({type(e).__name__})"
    if reason is not None:
        return _deny(reason)
    if log is not None and tool == "Bash":
        _record(log, event["tool_input"]["command"])
    return None


def _record(log: Path, command: str) -> None:
    """Append one command the hook let through to `log`, in one write. A record that fails lets the call run all
    the same: without it a command Codex redacted is scanned as its transcript shows it, as it was before the
    log existed, and fails closed there if it no longer parses. The file is never followed through a symlink."""
    line = (json.dumps({"command": command}) + "\n").encode()
    try:
        fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError:
        pass


def _deny(reason: str) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": f"{REFUSED} {reason}. {_NEXT}",
        }
    }


def refusal_reason(text: str) -> str | None:
    """The reason in a refused call's tool_result text, or None when the text holds no refusal of this hook."""
    _, marker, rest = text.partition(REFUSED)
    if not marker:
        return None
    return rest.split(_NEXT, 1)[0].strip().removesuffix(".")


def codex_refusals(stderr: str) -> list[str]:
    """The calls the hook refused in one Codex call, as "<reason>: <command or tool>", from Codex's own log on
    stderr: a refused call leaves no item in the --json stream. A command's output never reaches that log, and a
    line there could only add a refusal, never hide a call that ran. A multi-line command keeps its first line."""
    refused: list[str] = []
    for line in stderr.splitlines():
        for blocked, label in _CODEX_BLOCKED:
            _, marker, rest = line.partition(f"{blocked}{REFUSED}")
            if marker:
                reason, _, after = rest.partition(_NEXT)
                refused.append(f"{reason.strip().removesuffix('.')}: {after.partition(label)[2]}")
                break
    return refused


# how Codex logs a call a hook denied (0.166): "Command blocked by PreToolUse hook: <reason>. Command: <command>"
# for a shell call, "Tool call blocked by PreToolUse hook: <reason>. Tool: <mcp__server__tool>" for an MCP call
_CODEX_BLOCKED = (
    ("Command blocked by PreToolUse hook: ", ". Command: "),
    ("Tool call blocked by PreToolUse hook: ", ". Tool: "),
)


def main(argv: list[str] | None = None) -> int:
    allowed = list(sys.argv[1:] if argv is None else argv)
    log = None
    if allowed[:1] == [LOG_FLAG] and len(allowed) > 1:
        log, allowed = Path(allowed[1]), allowed[2:]
    try:
        answer = decide(sys.stdin.read(), allowed, log)
    except BaseException as e:  # stdin unreadable, or anything else: refuse
        answer = _deny(f"the call could not be checked ({type(e).__name__})")
    if answer:
        print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
