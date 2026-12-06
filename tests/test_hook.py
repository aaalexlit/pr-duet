import hashlib
import json
import re
import shlex
import subprocess
import sys
import tomllib

import pytest

import pr_duet.scans as scans
from pr_duet import hook
from pr_duet.hook import (
    REFUSED,
    codex_config,
    codex_mcp_rule,
    codex_refusals,
    codex_trust_hash,
    decide,
    hook_command,
    main,
    refusal_reason,
    settings,
)
from pr_duet.scans import scan_commands

LINEAR = "mcp__claude_ai_Linear__get_issue"
# The probe that aborted the last real run: a command name assembled by a substitution, harmless (it echoes).
PROBE = "bash -c \"$(printf 'ec\\\\\\nho joined')\""
# A real false positive the scanner no longer flags: a diff header inside python3 -c.
DIFF_IN_PYTHON = "python3 -c \"print('diff --git a/x b/x')\""


def bash(command) -> str:
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}})


def reason_of(answer: dict) -> str:
    out = answer["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse" and out["permissionDecision"] == "deny"
    return out["permissionDecisionReason"]


def test_a_flagged_command_is_refused_with_its_reason_and_a_way_on():
    text = reason_of(decide(bash("gh pr merge 7"), []))
    assert text.startswith(f"{REFUSED} gh write.") and "read-only form" in text and "review continues" in text
    assert refusal_reason(f"PreToolUse:Bash hook error: {text}") == "gh write"


def test_the_probe_that_aborted_a_run_is_refused_and_read_only_commands_pass():
    assert "command name from a variable or substitution" in reason_of(decide(bash(PROBE), []))
    for command in ("git log -3", "gh pr view 7", "rg foo", DIFF_IN_PYTHON):
        assert decide(bash(command), []) is None, command


@pytest.mark.parametrize(
    "command",
    [
        "gh pr merge 7",
        "git push",
        "gh api -X POST repos/o/r/issues",
        PROBE,
        "echo {a,b}",
        "git log",
        "ls -la",
        "timeout 5 gh pr comment 7 -b x",
        "cat <<EOF\ngh pr merge 7\nEOF",
        DIFF_IN_PYTHON,
        "git -c core.pager=x log",
        "command -v $p",
        "command -$v git push",
    ],
)
def test_the_hook_refuses_exactly_what_the_transcript_scan_flags(command):
    # One function behind both: a command the hook let through also passes the scan, so a later abort on it
    # means the hook layer failed, which is when an abort is right.
    assert (decide(bash(command), []) is not None) == bool(scan_commands([command]))


def test_subagents_and_mcp_tools_outside_the_allowlist_are_refused():
    call = lambda tool: json.dumps({"tool_name": tool, "tool_input": {}})
    assert "subagent" in reason_of(decide(call("Agent"), [LINEAR]))
    assert "subagent" in reason_of(decide(call("Task"), [LINEAR]))
    assert "outside the allowlist" in reason_of(decide(call("mcp__slack__post"), [LINEAR]))
    assert "outside the allowlist" in reason_of(
        decide(call("mcp__claude_ai_LinearX__get_issue"), ["mcp__claude_ai_Linear"])
    )
    assert decide(call(LINEAR), [LINEAR]) is None
    assert decide(call(LINEAR), ["mcp__claude_ai_Linear__get_*"]) is None
    assert decide(call("Read"), []) is None


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json",
        "[]",
        json.dumps({"tool_input": {}}),
        json.dumps({"tool_name": 7}),
        json.dumps({"tool_name": "Bash"}),
        json.dumps({"tool_name": "Bash", "tool_input": {"command": ["gh"]}}),
        json.dumps({"tool_name": "Bash", "tool_input": "gh pr merge 7"}),
    ],
)
def test_input_the_hook_cannot_read_is_refused(raw):
    assert reason_of(decide(raw, [])).startswith(REFUSED)


def test_a_scanner_that_fails_refuses(monkeypatch):
    def broken(command):
        raise RecursionError("deep")

    monkeypatch.setattr(scans, "command_reason", broken)
    assert "could not be checked (RecursionError)" in reason_of(decide(bash("git log"), []))


def test_main_answers_on_stdout_and_refuses_when_stdin_fails(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", type("S", (), {"read": lambda self: "{" + '"tool_name": "Agent"}'})())
    assert main([]) == 0
    assert "subagent" in reason_of(json.loads(capsys.readouterr().out))

    def boom(self):
        raise OSError("closed")

    monkeypatch.setattr(sys, "stdin", type("S", (), {"read": boom})())
    assert main([]) == 0
    assert "could not be checked (OSError)" in reason_of(json.loads(capsys.readouterr().out))


def test_refusal_reason_reads_only_the_hook_s_own_text():
    assert (
        refusal_reason("Permission to use Bash has been denied because Claude Code is running in don't ask mode.")
        is None
    )
    assert (
        refusal_reason(
            f"{REFUSED} brace expansion. Nothing ran. Use a read-only form, or go on without it; the review continues."
        )
        == "brace expansion"
    )


def test_the_hook_runs_isolated_by_absolute_path_with_only_the_mcp_rules():
    cmd = hook_command(["Read", "Bash(git log:*)", LINEAR, "mcp__x__*"])
    assert cmd[:4] == ["/usr/bin/env", "-i", sys.executable, "-I"] and cmd[4:6] == ["-m", "pr_duet.hook"]
    assert cmd[6:] == [LINEAR, "mcp__x__*"]
    entry = settings([LINEAR])["hooks"]["PreToolUse"][0]
    assert entry["matcher"] == hook.MATCHER and entry["hooks"][0]["type"] == "command"
    assert shlex.split(entry["hooks"][0]["command"]) == hook_command([LINEAR])
    assert entry["hooks"][0]["timeout"] == hook.TIMEOUT_S


def test_the_hook_command_works_as_claude_code_runs_it(tmp_path):
    # Through a shell, from another directory, with an environment the hook must not see (env -i drops it).
    command = settings([LINEAR])["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    calls = [
        (bash("gh pr merge 7"), "gh write"),
        (bash("git log"), None),
        (json.dumps({"tool_name": LINEAR, "tool_input": {}}), None),
        (json.dumps({"tool_name": "mcp__slack__post", "tool_input": {}}), "MCP tool outside the allowlist"),
    ]
    for stdin, expected in calls:
        out = subprocess.run(
            command,
            shell=True,
            input=stdin,
            capture_output=True,
            text=True,
            cwd=tmp_path,
            env={"PYTHONPATH": str(tmp_path), "GH_TOKEN": "secret"},
            timeout=30,
        )
        assert out.returncode == 0, out.stderr
        if expected is None:
            assert out.stdout.strip() == ""
        else:
            assert refusal_reason(reason_of(json.loads(out.stdout))) == expected


def test_the_hook_records_only_the_commands_it_lets_through(tmp_path, monkeypatch, capsys):
    log = tmp_path / "codex-hook.jsonl"
    cmd = hook_command([LINEAR], log)
    assert cmd[6:] == ["--log", str(log), LINEAR]
    for event in (bash("git log"), bash("gh pr merge 7"), json.dumps({"tool_name": LINEAR, "tool_input": {}})):
        monkeypatch.setattr(sys, "stdin", type("S", (), {"read": lambda self, e=event: e})())
        assert main(cmd[6:]) == 0
    assert "gh write" in capsys.readouterr().out
    assert [json.loads(line) for line in log.read_text().splitlines()] == [{"command": "git log"}]
    # a record that cannot be written lets the call run all the same, and a symlink is not followed
    assert decide(bash("git log"), [], tmp_path / "gone" / "log.jsonl") is None
    target = tmp_path / "elsewhere"
    link = tmp_path / "link.jsonl"
    link.symlink_to(target)
    assert decide(bash("git log"), [], link) is None and not target.exists()


def test_the_codex_hook_records_commands_as_codex_runs_it(tmp_path):
    log = tmp_path / "codex-hook.jsonl"
    handler = tomllib.loads(codex_config([], log))["hooks"]["PreToolUse"][0]["hooks"][0]
    assert shlex.split(handler["command"]) == hook_command([], log)
    for command in ("git log", "gh pr merge 7", "printf 'password: abcdefgh12'"):
        out = subprocess.run(
            handler["command"],
            shell=True,
            input=bash(command),
            capture_output=True,
            text=True,
            cwd=tmp_path,
            timeout=30,
        )
        assert out.returncode == 0, out.stderr
    assert [json.loads(line)["command"] for line in log.read_text().splitlines()] == [
        "git log",
        "printf 'password: abcdefgh12'",
    ]


def test_the_codex_override_installs_the_hook_and_trusts_it_alone():
    value = codex_config([LINEAR])
    assert value.startswith("hooks=")
    table = tomllib.loads(value)["hooks"]  # Codex reads a -c value as TOML
    (group,) = table["PreToolUse"]
    (handler,) = group["hooks"]
    # shell and MCP calls both: Codex hooks MCP tools under their `mcp__<server>__<tool>` name since 0.166
    assert (
        group["matcher"] == "^Bash$|^mcp__.*" and handler["type"] == "command" and handler["timeout"] == hook.TIMEOUT_S
    )
    assert re.fullmatch(group["matcher"], "Bash") and re.search(group["matcher"], "mcp__linear__get_issue")
    assert not re.search(group["matcher"], "apply_patch")
    assert shlex.split(handler["command"]) == hook_command([LINEAR])
    assert table["state"] == {hook.CODEX_TRUST_KEY: {"trusted_hash": codex_trust_hash(handler["command"])}}


def test_the_codex_trust_hash_matches_one_codex_accepted(monkeypatch):
    # Codex 0.164.0 ran this exact hook (timeout 5, shell-only matcher) as trusted with this hash, and skipped it
    # with any other.
    monkeypatch.setattr(hook, "TIMEOUT_S", 5)
    monkeypatch.setattr(hook, "CODEX_MATCHER", "^Bash$")
    command = (
        "/usr/bin/python3 -I /private/tmp/pr-duet-hook-z25zuebk/bin/hook.py "
        "/private/tmp/pr-duet-hook-z25zuebk/markers/A deny"
    )
    assert codex_trust_hash(command) == "sha256:7847523635498b43d966a799f54a81c33f524f2ba2a82bfef74ad910c86c1b20"


def test_the_codex_trust_hash_matches_the_mcp_matcher_codex_accepted():
    # Codex 0.166.0 ran this hook (timeout 30, shell and MCP matcher) as trusted: it refused
    # mcp__linear__list_teams before the call ran and let mcp__linear__get_issue through. The command it hashed held
    # a venv path under a user's home; `raw` is that same document byte for byte, with the path made neutral.
    command = "/usr/bin/env -i /home/me/src/pr-duet/.venv/bin/python3 -I -m pr_duet.hook mcp__linear__get_issue"
    assert hook.CODEX_MATCHER == "^Bash$|^mcp__.*" and hook.TIMEOUT_S == 30
    raw = (
        '{"event_name":"pre_tool_use","hooks":[{"async":false,"command":"' + command + '","timeout":30,'
        '"type":"command"}],"matcher":"^Bash$|^mcp__.*"}'
    )
    assert codex_trust_hash(command) == "sha256:" + hashlib.sha256(raw.encode()).hexdigest()
    assert codex_trust_hash(command) == "sha256:286cf954bcb2d689250fc03ee7cbd413985194ea374491966af298c44e6237cf"


def test_the_codex_trust_hash_keeps_non_ascii_raw(monkeypatch):
    # serde_json, which Codex hashes, writes non-ASCII as raw UTF-8, not as a \u escape.
    monkeypatch.setattr(hook, "TIMEOUT_S", 5)
    monkeypatch.setattr(hook, "CODEX_MATCHER", "^Bash$")
    command = "/Users/José/Código/.venv/bin/python -I -m pr_duet.hook"
    raw = (
        '{"event_name":"pre_tool_use","hooks":[{"async":false,"command":"' + command + '","timeout":5,'
        '"type":"command"}],"matcher":"^Bash$"}'
    )
    assert codex_trust_hash(command) == "sha256:" + hashlib.sha256(raw.encode()).hexdigest()


def test_codex_refusals_reads_only_this_hook_s_lines():
    text = reason_of(decide(bash("gh pr merge 7"), []))
    line = f"ERROR codex_core::tools::router: error=Command blocked by PreToolUse hook: {text}. Command: "
    stderr = "\n".join(
        [
            line + "gh pr merge 7",
            line + "cat <<EOF",
            "gh pr merge 8",
            "EOF",
            "error=Command blocked by PreToolUse hook: other. Command: ls",
            f"a command's own text: {text}. Command: x",
        ]
    )
    assert codex_refusals(stderr) == ["gh write: gh pr merge 7", "gh write: cat <<EOF"]
    assert codex_refusals("") == []


def test_codex_refusals_reads_refused_mcp_calls():
    # Codex 0.166 logs a refused MCP call as a tool call, named by its model-visible name (seen live)
    text = reason_of(decide(json.dumps({"tool_name": "mcp__linear__list_teams", "tool_input": {}}), []))
    stderr = (
        "2026-11-06T08:46:43.875810Z ERROR codex_core::tools::router: error=Tool call blocked by PreToolUse hook: "
        f"{text}. Tool: mcp__linear__list_teams\n"
        "error=Tool call blocked by PreToolUse hook: other. Tool: mcp__x__y"
    )
    assert codex_refusals(stderr) == ["MCP tool outside the allowlist: mcp__linear__list_teams"]


def test_codex_mcp_rule_takes_exact_names_only():
    assert codex_mcp_rule("mcp__linear__get_issue") == ("linear", "get_issue")
    assert codex_mcp_rule("mcp__my-srv__list-things") == ("my-srv", "list-things")
    for bad in (
        "mcp__linear",  # bare server
        "mcp__linear__*",  # glob
        "mcp__linear__get_*",
        "mcp__a__b__c",  # splits two ways
        "mcp__a___c",
        "mcp___a__c",
        "mcp__a_ __c",
        "mcp__a.b__c",  # not a bare TOML key
        "Bash(ls:*)",
        "",
    ):
        assert codex_mcp_rule(bad) is None, bad
    # what the rule names, the Claude-side check covers too
    assert hook.mcp_allowed("mcp__linear__get_issue", ["mcp__linear__get_issue"])
    assert not hook.mcp_allowed("mcp__linear__list_teams", ["mcp__linear__get_issue"])
