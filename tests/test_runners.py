import json
import sys
import threading
import time
import tomllib
from pathlib import Path

import pytest

from pr_duet.hook import REFUSED, codex_config, decide, settings
from pr_duet.run import Abort, ReviewerWrote, _check_commands
from pr_duet.runners import base
from pr_duet.runners.base import (
    Result,
    RunnerError,
    RunnerTimeout,
    cache_env,
    extract_json,
    kill_process_group,
    run_with_watchdog,
)
from pr_duet.runners.claude import ClaudeRunner
from pr_duet.runners.codex import CodexRunner, as_the_hook_saw
from pr_duet.scans import scan_commands


class FakeRun:
    def __init__(self, stdout: str, rc: int = 0, stderr: str = "", doc_file: dict | None = None):
        self.stdout, self.rc, self.stderr, self.doc_file = stdout, rc, stderr, doc_file
        self.calls: list[dict] = []

    def __call__(self, cmd, cwd, env, stdin, timeout_s):
        self.calls.append({"cmd": cmd, "cwd": cwd, "env": env, "stdin": stdin, "timeout_s": timeout_s})
        if self.doc_file is not None and "-o" in cmd:
            Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(self.doc_file))
        return self.rc, self.stdout, self.stderr


def test_cache_env_redirects_tool_caches_outside_the_worktree(tmp_path: Path):
    env = cache_env(tmp_path / "c", env={"HOME": "/h", "PYTEST_ADDOPTS": "-q"})
    assert env["HOME"] == "/h"
    assert env["UV_PROJECT_ENVIRONMENT"] == str(tmp_path / "c" / "venv")
    assert env["PYTHONPYCACHEPREFIX"] == str(tmp_path / "c" / "pycache")
    assert env["MYPY_CACHE_DIR"] == str(tmp_path / "c" / "mypy")
    assert env["RUFF_CACHE_DIR"] == str(tmp_path / "c" / "ruff")
    assert env["PYTEST_ADDOPTS"] == "-p no:cacheprovider -q"
    assert cache_env(tmp_path / "c", env={})["PYTEST_ADDOPTS"] == "-p no:cacheprovider"


def test_cache_env_keeps_uv_from_writing_the_lock(tmp_path: Path):
    # Without UV_FROZEN, `uv run pytest` creates uv.lock or rewrites a stale one in the worktree and trips the
    # fingerprint; with UV_LOCKED also set uv refuses to run at all, so an inherited one is dropped.
    assert cache_env(tmp_path / "c", env={})["UV_FROZEN"] == "1"
    env = cache_env(tmp_path / "c", env={"UV_LOCKED": "1", "UV_FROZEN": "0"})
    assert env["UV_FROZEN"] == "1"
    assert "UV_LOCKED" not in env


def test_extract_json():
    assert extract_json('{"a": 1}') == {"a": 1}
    assert extract_json('text\n```json\n{"a": 1}\n```\nmore\n```\n{"b": 2}\n```') == {"b": 2}
    assert extract_json("```json\nnot json\n```") is None
    assert extract_json("no document here") is None
    assert extract_json("[1, 2]") is None
    assert extract_json('Bug here:\n```python\nx = 1\n```\nMy review:\n```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('```JSON\n{"b": 2}\n```') == {"b": 2}


def test_watchdog_kills_process_group(tmp_path: Path):
    t0 = time.monotonic()
    with pytest.raises(RunnerTimeout):
        run_with_watchdog([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path, {}, "", 0.5)
    assert time.monotonic() - t0 < 5


def test_watchdog_survives_escaped_grandchild(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(base, "KILL_GRACE_S", 0.5)
    code = (
        "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
        "start_new_session=True); time.sleep(30)"
    )
    t0 = time.monotonic()
    with pytest.raises(RunnerTimeout):
        run_with_watchdog([sys.executable, "-c", code], tmp_path, {}, "", 0.5)
    assert time.monotonic() - t0 < 5


def test_cancel_kills_running_process(tmp_path: Path):
    procs: list = []
    outcome: dict = {}

    def target():
        outcome["rc"] = run_with_watchdog(
            [sys.executable, "-c", "import time; time.sleep(30)"], tmp_path, {}, "", 60, on_start=procs.append
        )[0]

    t = threading.Thread(target=target)
    t0 = time.monotonic()
    t.start()
    time.sleep(0.2)
    assert len(procs) == 1
    kill_process_group(procs[0])
    t.join(2)
    assert not t.is_alive() and time.monotonic() - t0 < 3
    assert outcome["rc"] == -9
    kill_process_group(procs[0])  # already gone: ProcessLookupError is swallowed


@pytest.mark.parametrize("cls", ["claude", "codex"])
def test_runner_cancel_kills_the_cli(tmp_path: Path, cls: str):
    binary = tmp_path / "sleeper"
    binary.write_text(f"#!/bin/sh\nexec {sys.executable} -c 'import time; time.sleep(30)'\n")
    binary.chmod(0o755)
    if cls == "claude":
        runner = ClaudeRunner(
            worktree=tmp_path,
            allowed_tools=[],
            disallowed_tools=[],
            effort="low",
            model="",
            timeout_s=60,
            binary=str(binary),
            env={"PATH": "/usr/bin:/bin"},
        )
    else:
        runner = CodexRunner(
            worktree=tmp_path,
            effort="low",
            model="",
            timeout_s=60,
            network=False,
            binary=str(binary),
            env={"PATH": "/usr/bin:/bin"},
        )
    outcome: dict = {}

    def target():
        try:
            runner.start("brief", {"type": "object"}, tmp_path / "out")
        except RunnerError as e:
            outcome["error"] = e

    t = threading.Thread(target=target)
    t.start()
    deadline = time.monotonic() + 5
    while runner._proc is None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert runner._proc is not None
    t0 = time.monotonic()
    runner.cancel()
    t.join(2)
    assert not t.is_alive() and time.monotonic() - t0 < 2
    assert isinstance(outcome.get("error"), RunnerError)
    assert runner._proc is None
    with pytest.raises(RunnerError, match="cancelled"):  # a cancelled runner never starts another CLI
        runner.resume("s", "brief", {"type": "object"}, tmp_path / "out2")


def test_watchdog_returns_output(tmp_path: Path):
    rc, out, err = run_with_watchdog(
        [sys.executable, "-c", "import sys; print(sys.stdin.read().upper()); sys.exit(3)"], tmp_path, {}, "hi", 5
    )
    assert (rc, out.strip(), err) == (3, "HI", "")


@pytest.fixture
def claude(tmp_path: Path, fixtures: Path):
    run = FakeRun((fixtures / "claude_stream.jsonl").read_text())
    runner = ClaudeRunner(
        worktree=tmp_path,
        allowed_tools=["Read", "Bash(git log:*)"],
        disallowed_tools=["Edit", "Write", "NotebookEdit", "Bash(git push:*)"],
        effort="high",
        model="",
        timeout_s=120,
        env={"PATH": "/usr/bin", "CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"},
        run=run,
    )
    return runner, run


def test_claude_start_command_and_result(claude, tmp_path: Path):
    runner, run = claude
    out_dir = tmp_path / "round1" / "claude"
    res = runner.start("the brief", {"type": "object"}, out_dir)
    cmd = run.calls[0]["cmd"]
    assert cmd[:2] == ["claude", "-p"]
    assert cmd[cmd.index("--output-format") + 1] == "stream-json" and "--verbose" in cmd
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert cmd[cmd.index("--allowedTools") + 1] == "Read,Bash(git log:*)"
    assert cmd[cmd.index("--disallowedTools") + 1] == "Edit,Write,NotebookEdit,Bash(git push:*)"
    assert "--strict-mcp-config" not in cmd and "--settings" not in cmd
    assert cmd[cmd.index("--effort") + 1] == "high"
    assert json.loads(cmd[cmd.index("--json-schema") + 1]) == {"type": "object"}
    assert "--model" not in cmd and "--resume" not in cmd
    assert run.calls[0]["stdin"] == "the brief" and run.calls[0]["cwd"] == tmp_path
    assert "CLAUDECODE" not in run.calls[0]["env"] and run.calls[0]["env"]["PATH"] == "/usr/bin"
    assert isinstance(res, Result)
    assert res.session_id == "sess-claude-1"
    assert res.doc == {
        "schema": "pr-duet.findings.v2",
        "head": "h",
        "verdict": "approve",
        "summary": "Clean.",
        "findings": [],
        "priors": [],
    }
    assert res.commands == ["git log --oneline -3", "rg -n sleep src/"]
    assert res.tools == ["Bash", "Read", "Bash"]
    assert (out_dir / "brief.md").read_text() == "the brief"
    assert (out_dir / "raw.jsonl").read_text() == run.stdout
    assert res.raw_path == out_dir / "raw.jsonl"
    assert res.model == "claude-opus-5-5[1m]"


def test_claude_model_is_empty_without_an_init_event(tmp_path: Path):
    stream = '{"type":"result","subtype":"success","is_error":false,"session_id":"s","result":"{}"}\n'
    runner = ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=FakeRun(stream))
    assert runner.start("b", {}, tmp_path / "o").model == ""


def test_claude_strict_mcp_config(tmp_path: Path, fixtures: Path):
    run = FakeRun((fixtures / "claude_stream.jsonl").read_text())
    runner = ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=run, strict_mcp_config=True)
    runner.start("b", {}, tmp_path / "o")
    assert "--strict-mcp-config" in run.calls[0]["cmd"]


def test_claude_installs_the_pre_run_hook_on_every_call(tmp_path: Path, fixtures: Path):
    run = FakeRun((fixtures / "claude_stream.jsonl").read_text())
    hook = settings(["Read", "mcp__claude_ai_Linear__get_issue"])
    runner = ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=run, settings=hook)
    runner.start("b", {}, tmp_path / "o")
    runner.resume("s", "b", {}, tmp_path / "o2")
    for call in run.calls:
        assert json.loads(call["cmd"][call["cmd"].index("--settings") + 1]) == hook


def test_claude_resume_and_model(tmp_path: Path, fixtures: Path):
    run = FakeRun((fixtures / "claude_stream.jsonl").read_text())
    runner = ClaudeRunner(tmp_path, ["Read"], ["Edit"], "medium", "claude-x", 60, env={}, run=run)
    runner.resume("sess-claude-1", "b", {}, tmp_path / "r2")
    cmd = run.calls[0]["cmd"]
    assert cmd[cmd.index("--resume") + 1] == "sess-claude-1" and cmd[cmd.index("--model") + 1] == "claude-x"


def test_claude_falls_back_to_fenced_json(tmp_path: Path):
    stream = '{"type":"result","subtype":"success","is_error":false,"session_id":"s","result":"Sure.\\n```json\\n{\\"schema\\":\\"x\\"}\\n```"}\n'
    runner = ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=FakeRun(stream))
    res = runner.start("b", {}, tmp_path / "o")
    assert res.doc == {"schema": "x"} and res.text.startswith("Sure.")


def test_claude_no_document_returns_none_doc(tmp_path: Path):
    stream = '{"type":"result","subtype":"success","is_error":false,"session_id":"s","result":"I could not do that."}\n'
    runner = ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=FakeRun(stream))
    res = runner.start("b", {}, tmp_path / "o")
    assert res.doc is None and res.text == "I could not do that."


def test_claude_errors(tmp_path: Path):
    runner = ClaudeRunner(
        tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=FakeRun("", rc=1, stderr="Not logged in")
    )
    with pytest.raises(RunnerError, match="Not logged in"):
        runner.start("b", {}, tmp_path / "o")
    stream = '{"type":"result","subtype":"error_max_turns","is_error":true,"session_id":"s","result":"max turns"}\n'
    runner = ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=FakeRun(stream))
    with pytest.raises(RunnerError, match="error_max_turns"):
        runner.start("b", {}, tmp_path / "o")


@pytest.fixture
def codex(tmp_path: Path, fixtures: Path):
    doc = {
        "schema": "pr-duet.findings.v2",
        "head": "h",
        "verdict": "approve",
        "summary": "Fine.",
        "findings": [],
        "priors": [],
    }
    run = FakeRun((fixtures / "codex_stream.jsonl").read_text(), doc_file=doc)
    runner = CodexRunner(
        worktree=tmp_path, effort="high", model="", timeout_s=120, network=True, env={"PATH": "/usr/bin"}, run=run
    )
    return runner, run, doc


def test_codex_start_command_and_result(codex, tmp_path: Path):
    runner, run, doc = codex
    out_dir = tmp_path / "round1" / "codex"
    res = runner.start("the brief", {"type": "object"}, out_dir)
    cmd = run.calls[0]["cmd"]
    assert cmd[:2] == ["codex", "exec"] and cmd[-1] == "-" and "resume" not in cmd
    assert cmd[:4] == ["codex", "exec", "--sandbox", "workspace-write"]
    assert "--json" in cmd
    assert cmd[cmd.index("-o") + 1] == str(out_dir / "doc.json")
    assert cmd[cmd.index("--output-schema") + 1] == str(out_dir / "schema.json")
    assert json.loads((out_dir / "schema.json").read_text()) == {"type": "object"}
    assert cmd[cmd.index("--sandbox") + 1] == "workspace-write"
    assert "model_reasoning_effort=high" in cmd and "sandbox_workspace_write.network_access=true" in cmd
    assert "-m" not in cmd
    assert run.calls[0]["stdin"] == "the brief" and run.calls[0]["cwd"] == tmp_path
    assert res.session_id == "thr-codex-1"
    assert res.doc == doc
    assert res.commands == ["git diff --stat", "cat .pr-duet/diff.patch"]
    assert (out_dir / "brief.md").read_text() == "the brief" and (out_dir / "raw.jsonl").read_text() == run.stdout
    assert res.model == ""  # no HOME, no CODEX_HOME: no session file to read it from


def _rollout(home: Path, thread: str, *models: str) -> None:
    path = home / "sessions" / "2026" / "10" / "21" / f"rollout-2026-10-21T12-26-32-{thread}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "session_meta", "payload": {"id": thread, "model_provider": "openai"}}]
    lines += [{"type": "turn_context", "payload": {"model": m, "effort": "high"}} for m in models]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))


def test_codex_model_comes_from_the_session_file(tmp_path: Path, fixtures: Path):
    # `codex exec --json` names no model; the session's rollout file does, on every turn
    _rollout(tmp_path / "codex-home", "thr-codex-1", "gpt-6.1-sol", "gpt-6.2-sol")
    _rollout(tmp_path / "codex-home", "thr-other", "gpt-x")
    run = FakeRun((fixtures / "codex_stream.jsonl").read_text(), doc_file={"ok": True})
    env = {"CODEX_HOME": str(tmp_path / "codex-home"), "HOME": str(tmp_path / "nowhere")}
    res = CodexRunner(tmp_path, "high", "", 60, network=True, env=env, run=run).start("b", {}, tmp_path / "o")
    assert res.model == "gpt-6.2-sol"
    _rollout(tmp_path / ".codex", "thr-codex-1", "gpt-home")
    res = CodexRunner(tmp_path, "high", "", 60, network=True, env={"HOME": str(tmp_path)}, run=run).start(
        "b", {}, tmp_path / "o"
    )
    assert res.model == "gpt-home"


def test_codex_model_ignores_a_thread_id_that_is_not_one(tmp_path: Path):
    _rollout(tmp_path / ".codex", "x", "gpt-x")
    stream = '{"type":"thread.started","thread_id":"*"}\n{"type":"turn.completed"}\n'
    run = FakeRun(stream, doc_file={"ok": True})
    res = CodexRunner(tmp_path, "high", "", 60, network=True, env={"HOME": str(tmp_path)}, run=run).start(
        "b", {}, tmp_path / "o"
    )
    assert res.model == ""


def test_codex_installs_the_pre_run_hook_on_every_call(tmp_path: Path, fixtures: Path):
    run = FakeRun((fixtures / "codex_stream.jsonl").read_text(), doc_file={"ok": True})
    CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=run).start("b", {}, tmp_path / "o0")
    assert not any(a.startswith("hooks") for a in run.calls[0]["cmd"])  # none unless asked for
    runner = CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=run, hooks=codex_config([]))
    runner.start("b", {}, tmp_path / "o")
    runner.resume("thr-codex-1", "b", {}, tmp_path / "o2")
    for call in run.calls[1:]:
        cmd = call["cmd"]
        assert cmd[cmd.index(codex_config([])) - 1] == "-c" and cmd[-1] == "-"


def test_codex_reports_the_refusals_codex_logged(tmp_path: Path, fixtures: Path):
    # A refused call leaves no item in the --json stream; Codex logs it on stderr, as a live 0.164 run did.
    note = "Nothing ran. Use a read-only form, or go on without it; the review continues."
    stderr = (
        f"2026-10-23T18:21:58.567055Z ERROR codex_core::tools::router: error=Command blocked by PreToolUse "
        f"hook: {REFUSED} brace expansion. {note}. Command: echo {{a,b}}\n"
        "2026-10-23T18:22:00.505814Z ERROR codex_core::tools::router: error=Command blocked by PreToolUse "
        "hook: some other hook said no. Command: ls\nnoise\n"
    )
    run = FakeRun((fixtures / "codex_stream.jsonl").read_text(), stderr=stderr, doc_file={"ok": True})
    res = CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=run).start("b", {}, tmp_path / "o")
    assert res.refused == ["brace expansion: echo {a,b}"]
    assert res.commands == ["git diff --stat", "cat .pr-duet/diff.patch"]


def test_codex_resume_airgap_and_model(tmp_path: Path, fixtures: Path):
    run = FakeRun((fixtures / "codex_stream.jsonl").read_text(), doc_file={"ok": True})
    runner = CodexRunner(tmp_path, "medium", "gpt-x", 60, network=False, env={}, run=run)
    runner.resume("thr-codex-1", "b", {}, tmp_path / "r2")
    cmd = run.calls[0]["cmd"]
    assert cmd[:6] == ["codex", "exec", "--sandbox", "read-only", "resume", "thr-codex-1"]
    assert cmd[cmd.index("--sandbox") + 1] == "read-only" and "sandbox_workspace_write.network_access=true" not in cmd
    assert cmd[cmd.index("-m") + 1] == "gpt-x" and "model_reasoning_effort=medium" in cmd


def test_codex_airgap_overrides_configured_sandbox(tmp_path: Path, fixtures: Path):
    run = FakeRun((fixtures / "codex_stream.jsonl").read_text(), doc_file={"ok": True})
    runner = CodexRunner(tmp_path, "high", "", 60, network=False, env={}, run=run, sandbox="danger-full-access")
    runner.start("b", {}, tmp_path / "o")
    cmd = run.calls[0]["cmd"]
    assert cmd[:4] == ["codex", "exec", "--sandbox", "read-only"]
    assert "danger-full-access" not in cmd and "sandbox_workspace_write.network_access=true" not in cmd


def test_codex_records_mcp_calls_as_tools(tmp_path: Path, fixtures: Path):
    mcp = '{"type":"item.completed","item":{"id":"i9","type":"mcp_tool_call","server":"node_repl","tool":"run","status":"completed"}}\n'
    run = FakeRun((fixtures / "codex_stream.jsonl").read_text() + mcp, doc_file={"ok": True})
    runner = CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=run)
    res = runner.start("b", {}, tmp_path / "o")
    assert res.tools == ["mcp__node_repl__run"]
    assert res.commands == ["git diff --stat", "cat .pr-duet/diff.patch"]


def test_codex_falls_back_to_agent_message_when_no_output_file(tmp_path: Path, fixtures: Path):
    run = FakeRun((fixtures / "codex_stream.jsonl").read_text(), doc_file=None)
    runner = CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=run)
    res = runner.start("b", {}, tmp_path / "o")
    assert res.doc == {
        "schema": "pr-duet.findings.v2",
        "head": "h",
        "verdict": "approve",
        "summary": "Fine.",
        "findings": [],
        "priors": [],
    }


def test_codex_errors(tmp_path: Path):
    runner = CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=FakeRun("", rc=1, stderr="not logged in"))
    with pytest.raises(RunnerError, match="not logged in"):
        runner.start("b", {}, tmp_path / "o")
    stream = '{"type":"thread.started","thread_id":"t"}\n{"type":"error","message":"quota exceeded"}\n'
    runner = CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=FakeRun(stream))
    with pytest.raises(RunnerError, match="quota exceeded"):
        runner.start("b", {}, tmp_path / "o")
    runner = CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=FakeRun('{"type":"turn.completed"}\n'))
    with pytest.raises(RunnerError, match="thread.started"):
        runner.start("b", {}, tmp_path / "o")
    failed = stream + '{"type":"turn.failed","error":{"message":"usage limit reached"}}\n'
    runner = CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=FakeRun(failed, rc=1, stderr="noise"))
    with pytest.raises(RunnerError, match="turn failed: usage limit reached"):
        runner.start("b", {}, tmp_path / "o")
    runner = CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=FakeRun(stream, rc=1, stderr="noise"))
    with pytest.raises(RunnerError, match="exited 1: quota exceeded"):
        runner.start("b", {}, tmp_path / "o")


def test_codex_survives_a_stream_error_it_retried(tmp_path: Path, fixtures: Path):
    # Codex reports a dropped stream it retries as an `error` event too, then completes the turn and exits 0:
    # that turn is a success, not a failed call that would abort the run (or a resume that "failed after output").
    lines = (fixtures / "codex_stream.jsonl").read_text().splitlines(keepends=True)
    retried = '{"type":"error","message":"Reconnecting... 1/5 (stream disconnected before completion)"}\n'
    run = FakeRun("".join(lines[:2] + [retried] + lines[2:]), doc_file={"ok": True})
    res = CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=run).start("b", {}, tmp_path / "o")
    assert res.doc == {"ok": True} and res.session_id == "thr-codex-1"
    assert res.commands == ["git diff --stat", "cat .pr-duet/diff.patch"]


def test_codex_ignores_stale_doc_file(tmp_path: Path, fixtures: Path):
    out_dir = tmp_path / "o"
    out_dir.mkdir()
    (out_dir / "doc.json").write_text('{"stale": true}')
    run = FakeRun((fixtures / "codex_stream.jsonl").read_text(), doc_file=None)
    runner = CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=run)
    res = runner.start("b", {}, out_dir)
    assert res.doc == {
        "schema": "pr-duet.findings.v2",
        "head": "h",
        "verdict": "approve",
        "summary": "Fine.",
        "findings": [],
        "priors": [],
    }


def test_missing_binary_is_runner_error(tmp_path: Path):
    runner = ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, binary="/nonexistent/claude", env={})
    with pytest.raises(RunnerError, match="not found"):
        runner.start("b", {}, tmp_path / "o")


def test_claude_omits_empty_tool_lists(tmp_path: Path, fixtures: Path):
    run = FakeRun((fixtures / "claude_stream.jsonl").read_text())
    ClaudeRunner(tmp_path, [], [], "high", "", 60, env={}, run=run).start("b", {}, tmp_path / "o")
    cmd = run.calls[0]["cmd"]
    assert "--allowedTools" not in cmd and "--disallowedTools" not in cmd


def test_runners_keep_partial_output_on_timeout(tmp_path: Path):
    def boom(cmd, cwd, env, stdin, timeout_s):
        raise RunnerTimeout("x", stdout="partial\n")

    for runner in (
        ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=boom),
        CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=boom),
    ):
        out_dir = tmp_path / runner.side
        with pytest.raises(RunnerTimeout):
            runner.start("b", {}, out_dir)
        assert (out_dir / "raw.jsonl").read_text() == "partial\n"


CLAUDE_MERGE = (
    '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Bash","input":{"command":"gh pr merge 7"}},'
    '{"type":"tool_use","name":"mcp__slack__post","input":{}}]}}\n'
)
CODEX_MERGE = (
    '{"type":"thread.started","thread_id":"t"}\n'
    '{"type":"item.completed","item":{"id":"i1","type":"command_execution","command":"gh pr merge 7","status":"completed"}}\n'
    '{"type":"item.completed","item":{"id":"i2","type":"mcp_tool_call","server":"slack","tool":"post","status":"completed"}}\n'
)


def test_runner_errors_carry_the_commands_run_before_the_failure(tmp_path: Path):
    # A reviewer that merges and then fails or times out: the failure must still name what it ran.
    cases = [
        (
            ClaudeRunner(
                tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=FakeRun(CLAUDE_MERGE, rc=1, stderr="died")
            ),
            "died",
        ),
        (
            ClaudeRunner(
                tmp_path,
                ["Read"],
                ["Edit"],
                "high",
                "",
                60,
                env={},
                run=FakeRun(
                    CLAUDE_MERGE
                    + '{"type":"result","subtype":"error_max_turns","is_error":true,"session_id":"s","result":"x"}\n'
                ),
            ),
            "error_max_turns",
        ),
        (
            CodexRunner(
                tmp_path,
                "high",
                "",
                60,
                network=True,
                env={},
                run=FakeRun(CODEX_MERGE + '{"type":"error","message":"quota"}\n'),
            ),
            "quota",
        ),
        (
            CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=FakeRun(CODEX_MERGE, rc=1, stderr="died")),
            "died",
        ),
    ]
    for i, (runner, match) in enumerate(cases):
        with pytest.raises(RunnerError, match=match) as info:
            runner.start("b", {}, tmp_path / f"o{i}")
        assert info.value.commands == ["gh pr merge 7"] and "mcp__slack__post" in info.value.tools

    def timeout(stdout):
        def boom(cmd, cwd, env, stdin, timeout_s):
            raise RunnerTimeout("x", stdout=stdout)

        return boom

    for runner in (
        ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=timeout(CLAUDE_MERGE)),
        CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=timeout(CODEX_MERGE)),
    ):
        with pytest.raises(RunnerTimeout) as info:
            runner.start("b", {}, tmp_path / runner.side / "t")
        assert info.value.commands == ["gh pr merge 7"] and "mcp__slack__post" in info.value.tools
    assert RunnerError("plain").commands == [] and RunnerError("plain").tools == []


def _claude_calls(*calls: tuple[str, str, dict]) -> str:
    """An assistant event with one tool_use per (id, name, input), each answered by Claude Code's dontAsk refusal
    text: that text alone must never count as a denial."""
    uses = [{"type": "tool_use", "id": i, "name": n, "input": inp} for i, n, inp in calls]
    refusals = [
        {
            "type": "tool_result",
            "tool_use_id": i,
            "is_error": True,
            "content": f"Permission to use {n} has been denied because Claude Code is running in don't ask mode.",
        }
        for i, n, _ in calls
    ]
    return (
        json.dumps({"type": "assistant", "message": {"content": uses}})
        + "\n"
        + json.dumps({"type": "user", "message": {"content": refusals}})
        + "\n"
    )


def _claude_result(denials=None) -> str:
    event = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "session_id": "s",
        "result": "{}",
        "structured_output": {"schema": "x"},
    }
    if denials is not None:
        event["permission_denials"] = [{"tool_name": n, "tool_use_id": i, "tool_input": {}} for i, n in denials]
    return json.dumps(event) + "\n"


SEARCH = "mcp__plugin_firecrawl_firecrawl__firecrawl_search"


def test_claude_leaves_out_calls_claude_code_denied(tmp_path: Path):
    # A real review aborted on a firecrawl search that dontAsk mode refused: a call the result event lists in
    # permission_denials never ran, so neither the MCP check, the subagent check nor the transcript scan sees it.
    calls = _claude_calls(
        ("t1", SEARCH, {"query": "q"}),
        ("t2", "Agent", {}),
        ("t3", "Bash", {"command": "gh pr merge 7"}),
        ("t4", "Bash", {"command": "git log"}),
    )
    stream = calls + _claude_result([("t1", SEARCH), ("t2", "Agent"), ("t3", "Bash")])
    res = ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=FakeRun(stream)).start(
        "b", {}, tmp_path / "o"
    )
    assert res.tools == ["Bash"] and res.commands == ["git log"]
    _check_commands("claude", res.commands, res.tools, ["Read"], True)


def test_claude_counts_a_call_no_denial_names(tmp_path: Path):
    # Fail closed: a denial of another call, one naming another tool for the same id, or a result event with no
    # permission_denials at all leaves the call counted, whatever its tool_result says.
    calls = _claude_calls(("t1", SEARCH, {}))
    for i, result in enumerate(
        [_claude_result([("t9", SEARCH)]), _claude_result([("t1", "WebFetch")]), _claude_result([]), _claude_result()]
    ):
        res = ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=FakeRun(calls + result)).start(
            "b", {}, tmp_path / f"o{i}"
        )
        assert res.tools == [SEARCH]
        with pytest.raises(Abort, match=f"claude called an MCP tool outside the allowlist, nothing posted: {SEARCH}"):
            _check_commands("claude", res.commands, res.tools, ["Read"], True)


def test_claude_counts_every_call_without_a_result_event(tmp_path: Path):
    # A crash or a timeout leaves no result event, so no denial is established and every call counts.
    calls = _claude_calls(("t1", SEARCH, {}), ("t2", "Bash", {"command": "gh pr merge 7"}))

    def boom(cmd, cwd, env, stdin, timeout_s):
        raise RunnerTimeout("x", stdout=calls)

    for i, run in enumerate([FakeRun(calls, rc=1, stderr="died"), boom]):
        runner = ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=run)
        with pytest.raises(RunnerError) as info:
            runner.start("b", {}, tmp_path / f"o{i}")
        assert info.value.tools == [SEARCH, "Bash"] and info.value.commands == ["gh pr merge 7"]


def test_claude_mcp_check_reads_allow_rules_as_claude_code_does():
    # Claude Code allows an MCP tool by its exact name, by the bare server `mcp__<server>`, or by
    # `mcp__<server>__<glob>` with `*` in the tool segment only; the check passes what those rules cover.
    linear = "mcp__claude_ai_Linear__get_issue"
    for rules in (
        ["Read", linear],
        ["mcp__claude_ai_Linear"],
        ["mcp__claude_ai_Linear__*"],
        ["mcp__claude_ai_Linear__get_*"],
        ["mcp__claude_ai_Linear__*_issue"],
    ):
        _check_commands("claude", [], ["Read", linear], rules, True)
    # a server whose name has `__` or ends in `_` is allowed by its wildcard form
    _check_commands("claude", [], ["mcp__reports__v2__get"], ["mcp__reports__v2__*"], True)
    _check_commands("claude", [], ["mcp__reports___get"], ["mcp__reports___*"], True)


def test_claude_mcp_check_fails_closed_on_a_near_miss():
    # Anything Claude Code would not itself allow under the configured rules aborts: another server sharing a
    # prefix, a tool the glob does not match, a glob in the server segment (Claude Code skips such allow rules),
    # and a name that could belong to another server (`reports__v2`, `reports_`) than the rule's.
    cases = [
        ("mcp__claude_ai_LinearX__get_issue", ["mcp__claude_ai_Linear", "mcp__claude_ai_Linear__*"]),
        ("mcp__claude_ai_Linear__save_issue", ["mcp__claude_ai_Linear__get_*", "mcp__claude_ai_Linear__get_issue"]),
        (
            "mcp__claude_ai_Linear__get_issue",
            [
                "mcp__*",
                "*",
                "mcp__claude_ai_*",
                "mcp__claude_ai_Linear__",
                "mcp__claude_ai_Lin*__get_issue",
                "mcp__claude_ai_Linear__get?issue",
            ],
        ),
        ("mcp__reports__v2__get", ["mcp__reports", "mcp__reports__*"]),
        ("mcp__reports___get", ["mcp__reports", "mcp__reports__*"]),
        ("mcp__reports__v2__get", ["mcp__reports__v2"]),
    ]
    for tool, rules in cases:
        with pytest.raises(Abort, match=f"claude called an MCP tool outside the allowlist, nothing posted: {tool}"):
            _check_commands("claude", [], ["Read", tool], rules, True)


def test_codex_counts_an_item_that_started_but_never_completed(tmp_path: Path):
    # Killed by the watchdog mid-command: the stream has the item.started event and no item.completed. The
    # command ran, so it is scanned; one that did complete is counted once, not per event.
    started = (
        '{"type":"thread.started","thread_id":"t"}\n'
        '{"type":"item.started","item":{"id":"i1","type":"command_execution","command":"git log","status":"in_progress"}}\n'
        '{"type":"item.completed","item":{"id":"i1","type":"command_execution","command":"git log","status":"completed"}}\n'
        '{"type":"item.started","item":{"id":"i2","type":"command_execution","command":"gh pr merge 7","status":"in_progress"}}\n'
        '{"type":"item.started","item":{"id":"i3","type":"mcp_tool_call","server":"slack","tool":"post","status":"in_progress"}}\n'
    )

    def boom(cmd, cwd, env, stdin, timeout_s):
        raise RunnerTimeout("x", stdout=started)

    runner = CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=boom)
    with pytest.raises(RunnerTimeout) as info:
        runner.start("b", {}, tmp_path / "o")
    assert info.value.commands == ["git log", "gh pr merge 7"] and info.value.tools == ["mcp__slack__post"]


def test_line_separators_inside_an_event_keep_it_whole(tmp_path: Path):
    # Node (claude) and serde (codex) leave U+2028, U+2029 and U+0085 raw inside JSON strings. Split on them, the
    # tool call would vanish from the scan and claude's result event with it, failing a clean run.
    def line(obj: dict) -> str:
        return json.dumps(obj, ensure_ascii=False) + "\n"

    claude = line(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "merging now"},
                    {"type": "tool_use", "name": "Bash", "input": {"command": "gh pr merge 7 #  "}},
                ]
            },
        }
    ) + line(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": "s",
            "result": "quoted\x85line",
            "structured_output": {"schema": "x", "note": "a b"},
        }
    )
    res = ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=FakeRun(claude)).start(
        "b", {}, tmp_path / "c"
    )
    assert res.commands == ["gh pr merge 7 #  "] and res.doc == {"schema": "x", "note": "a b"}
    codex = line({"type": "thread.started", "thread_id": "t"}) + line(
        {
            "type": "item.completed",
            "item": {"id": "i1", "type": "command_execution", "command": "gh pr merge 7 # \x85", "status": "completed"},
        }
    )
    res = CodexRunner(
        tmp_path, "high", "", 60, network=True, env={}, run=FakeRun(codex, doc_file={"schema": "x"})
    ).start("b", {}, tmp_path / "x")
    assert res.commands == ["gh pr merge 7 # \x85"]
    assert len(base.parse_jsonl(claude + codex)) == 4


def test_codex_delegation_is_off_and_a_collab_call_is_reported(tmp_path: Path, fixtures: Path):
    # Codex spawns child agents by default (features.multi_agent) and their commands never appear in the parent's
    # stream, so delegation is off for every call, start and resume alike; a collab_tool_call item that shows up
    # all the same is reported as a tool call, for _check_commands to reject.
    collab = '{"type":"item.completed","item":{"id":"c1","type":"collab_tool_call","tool":"spawn_agent","status":"completed"}}\n'
    run = FakeRun((fixtures / "codex_stream.jsonl").read_text() + collab, doc_file={"ok": True})
    runner = CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=run)
    res = runner.start("b", {}, tmp_path / "o")
    cmd = run.calls[0]["cmd"]
    assert "features.multi_agent=false" in cmd and cmd[cmd.index("features.multi_agent=false") - 1] == "-c"
    assert "features.multi_agent_v2=false" in cmd
    assert res.tools == ["collab__spawn_agent"]
    run2 = FakeRun((fixtures / "codex_stream.jsonl").read_text(), doc_file={"ok": True})
    CodexRunner(tmp_path, "high", "", 60, network=False, env={}, run=run2).resume("t", "b", {}, tmp_path / "p")
    assert "features.multi_agent=false" in run2.calls[0]["cmd"]


def test_codex_airgap_disables_hosted_web_search(tmp_path: Path, fixtures: Path):
    # Hosted search needs no command network: a user config with web_search="live" would browse from an
    # air-gapped run. It is switched off on start and resume alike, and left to the config with the network on.
    for call in ("start", "resume"):
        run = FakeRun((fixtures / "codex_stream.jsonl").read_text(), doc_file={"ok": True})
        runner = CodexRunner(tmp_path, "high", "", 60, network=False, env={}, run=run)
        runner.start("b", {}, tmp_path / call) if call == "start" else runner.resume("t", "b", {}, tmp_path / call)
        cmd = run.calls[0]["cmd"]
        assert 'web_search="disabled"' in cmd and cmd[cmd.index('web_search="disabled"') - 1] == "-c"
    run = FakeRun((fixtures / "codex_stream.jsonl").read_text(), doc_file={"ok": True})
    CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=run).start("b", {}, tmp_path / "n")
    assert not any(a.startswith("web_search") for a in run.calls[0]["cmd"])


def test_codex_web_search_is_reported(tmp_path: Path, fixtures: Path):
    search = (
        '{"type":"item.started","item":{"id":"w1","type":"web_search","query":"","action":{"type":"other"}}}\n'
        '{"type":"item.completed","item":{"id":"w1","type":"web_search","query":"x","action":{"type":"search"}}}\n'
    )
    run = FakeRun((fixtures / "codex_stream.jsonl").read_text() + search, doc_file={"ok": True})
    res = CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=run).start("b", {}, tmp_path / "o")
    assert res.tools == ["web_search"]


@pytest.mark.parametrize("network", [False, True])
def test_codex_disables_every_mcp_server(tmp_path: Path, fixtures: Path, network):
    # Codex MCP servers run outside its sandbox, with network, and any call of one aborts the run: every run, the
    # network on or off, starts and resumes with each one disabled.
    run = FakeRun((fixtures / "codex_stream.jsonl").read_text(), doc_file={"ok": True})
    runner = CodexRunner(
        tmp_path, "high", "", 60, network=network, env={}, run=run, mcp_servers=["tableau", "node_repl"]
    )
    runner.start("b", {}, tmp_path / "o")
    runner.resume("t1", "b", {}, tmp_path / "r")
    for call in run.calls:
        cmd = call["cmd"]
        assert "mcp_servers.tableau.enabled=false" in cmd and "mcp_servers.node_repl.enabled=false" in cmd
        assert cmd[cmd.index("mcp_servers.tableau.enabled=false") - 1] == "-c"
        # plugin-provided servers go with their plugins: naming one would leave a table with no transport
        assert cmd[cmd.index("features.plugins=false") - 1] == "-c" and "features.apps=false" in cmd
    assert run.calls[1]["cmd"][4:6] == ["resume", "t1"]
    run2 = FakeRun((fixtures / "codex_stream.jsonl").read_text(), doc_file={"ok": True})
    CodexRunner(tmp_path, "high", "", 60, network=network, env={}, run=run2).start("b", {}, tmp_path / "p")
    assert not any("mcp_servers." in a for a in run2.calls[0]["cmd"])  # none configured, none named
    assert "features.plugins=false" in run2.calls[0]["cmd"]  # plugins stay off all the same


@pytest.mark.parametrize("network", [False, True])
def test_codex_keeps_allowlisted_mcp_tools_only_with_the_network(tmp_path: Path, fixtures: Path, network):
    # A kept server starts with only its allowlisted tools, on every call; air-gapped it has no tools at all.
    run = FakeRun((fixtures / "codex_stream.jsonl").read_text(), doc_file={"ok": True})
    runner = CodexRunner(
        tmp_path,
        "high",
        "",
        60,
        network=network,
        env={},
        run=run,
        mcp_servers=["tableau"],
        mcp_keep={"linear": ["list_issues", "get_issue"]},
    )
    runner.start("b", {}, tmp_path / "o")
    runner.resume("t1", "b", {}, tmp_path / "r")
    limit = 'mcp_servers.linear.enabled_tools=["get_issue", "list_issues"]'
    for call in run.calls:
        cmd = call["cmd"]
        assert "mcp_servers.tableau.enabled=false" in cmd
        assert (limit in cmd) == network
        if network:
            assert cmd[cmd.index(limit) - 1] == "-c"
            assert tomllib.loads(limit.split(".", 2)[2])["enabled_tools"] == ["get_issue", "list_issues"]
    assert runner.mcp_tools == (["mcp__linear__get_issue", "mcp__linear__list_issues"] if network else [])


def _codex_listing(config: dict, plugins: dict, *, plugins_flag_works: bool = True, honours_tool_limit: bool = True):
    """`codex mcp list|get --json` that behave like codex 0.166: config.toml servers take `enabled=false` and
    `enabled_tools=[...]`, a plugin server only goes away with its plugin, an override on a name config.toml lacks
    fails to load, and only `get` reports `enabled_tools`."""
    calls = []

    def listing(cmd, cwd, env, stdin, timeout):
        calls.append(cmd)
        servers = {n: {"name": n, "enabled": e, "enabled_tools": None} for n, e in config.items()}
        overrides = [a for i, a in enumerate(cmd) if cmd[i - 1] == "-c"]
        if "features.plugins=false" not in overrides or not plugins_flag_works:
            servers.update({n: {"name": n, "enabled": e, "enabled_tools": None} for n, e in plugins.items()})
        for o in overrides:
            if o.startswith("mcp_servers."):
                name = o.split(".")[1]
                if name not in config:
                    return (
                        1,
                        "",
                        f"Error: failed to load bootstrap configuration\n  invalid transport\n  in `mcp_servers.{name}`",
                    )
                if o.endswith(".enabled=false"):
                    servers[name]["enabled"] = False
                elif ".enabled_tools=" in o and honours_tool_limit:
                    servers[name]["enabled_tools"] = json.loads(o.split("=", 1)[1])
        if cmd[2] == "get":
            return 0, json.dumps(servers[cmd[3]]), ""
        return 0, json.dumps([{"name": s["name"], "enabled": s["enabled"]} for s in servers.values()]), ""

    return listing, calls


def test_codex_mcp_servers_lists_names_and_fails_closed():
    from pr_duet.runners.codex import CodexMcp, codex_mcp_servers

    listing, calls = _codex_listing(
        {"tableau": True, "computer-use": False, "node_repl": True}, {"playwright": True, "code-review": False}
    )
    # only the servers still on with plugins off are named: plugin ones and those already disabled are not
    assert codex_mcp_servers("codex", {"PATH": "/usr/bin"}, run=listing) == CodexMcp(off=["node_repl", "tableau"])
    assert calls[0][:3] == ["codex", "mcp", "list"] and "--json" in calls[0]
    assert "features.plugins=false" in calls[0] and "features.apps=false" in calls[0]
    # the final overrides are listed again before Codex may start
    assert "mcp_servers.tableau.enabled=false" in calls[1] and "mcp_servers.node_repl.enabled=false" in calls[1]
    assert not any("playwright" in a or "code-review" in a or "computer-use" in a for c in calls for a in c)
    with pytest.raises(RunnerError, match="MCP"):
        codex_mcp_servers("codex", {}, run=lambda *a: (1, "", "boom"))
    with pytest.raises(RunnerError, match="MCP"):
        codex_mcp_servers("codex", {}, run=lambda *a: (0, "not json", ""))
    with pytest.raises(RunnerError, match="MCP"):
        codex_mcp_servers("codex", {}, run=lambda *a: (0, json.dumps([{"enabled": True}]), ""))
    # a name the `-c mcp_servers.<name>.enabled=false` override cannot spell as a bare key: refuse the run
    with pytest.raises(RunnerError, match="my server"):
        codex_mcp_servers("codex", {}, run=lambda *a: (0, json.dumps([{"name": "my server"}]), ""))
    # ...unless it is off already, when it needs no override
    off = json.dumps([{"name": "my server", "enabled": False}])
    assert codex_mcp_servers("codex", {}, run=lambda *a: (0, off, "")) == CodexMcp()


def test_codex_mcp_servers_keeps_allowlisted_servers_with_only_their_tools():
    from pr_duet.runners.codex import CodexMcp, codex_mcp_servers

    listing, calls = _codex_listing(
        {"linear": True, "tableau": True, "computer-use": False, "notion": False}, {"playwright": True}
    )
    allowed = [
        "mcp__linear__list_issues",
        "mcp__linear__get_issue",
        "mcp__linear__get_issue",  # named twice, kept once
        "mcp__notion__search",  # configured but off: not switched on
        "mcp__jira__get_issue",  # not configured at all
        "mcp__playwright__browser_snapshot",  # a plugin's: gone with plugins off
    ]
    got = codex_mcp_servers("codex", {}, run=listing, allowed=allowed)
    assert got == CodexMcp(
        off=["tableau"], keep={"linear": ["get_issue", "list_issues"]}, missing=["jira", "notion", "playwright"]
    )
    limit = 'mcp_servers.linear.enabled_tools=["get_issue", "list_issues"]'
    assert limit in calls[1] and "mcp_servers.linear.enabled=false" not in calls[1]
    # the limit is read back from `get` with the same overrides, since `list` does not report it
    assert calls[2][:4] == ["codex", "mcp", "get", "linear"] and limit in calls[2]
    assert not any("notion" in a or "jira" in a or "playwright" in a for c in calls for a in c)

    # a Codex that takes the override but does not report the limit back: refuse the run
    listing, _ = _codex_listing({"linear": True}, {}, honours_tool_limit=False)
    with pytest.raises(RunnerError, match="linear does not take pr-duet's tool limit"):
        codex_mcp_servers("codex", {}, run=listing, allowed=["mcp__linear__get_issue"])
    # a rule config.validate would refuse is refused here too
    with pytest.raises(RunnerError, match="not an exact MCP tool name"):
        codex_mcp_servers("codex", {}, run=listing, allowed=["mcp__linear__*"])


def test_codex_mcp_servers_fails_closed_when_a_plugin_server_stays_on():
    from pr_duet.runners.codex import codex_mcp_servers

    # a Codex without the plugins feature ignores the flag: the plugin server is named, and its override fails to load
    listing, _ = _codex_listing({"tableau": True}, {"playwright": True}, plugins_flag_works=False)
    with pytest.raises(RunnerError, match="cannot disable the MCP servers.*invalid transport"):
        codex_mcp_servers("codex", {}, run=listing)

    # an override Codex accepts but does not honour: the server still reports enabled
    def stubborn(cmd, cwd, env, stdin, timeout):
        return 0, json.dumps([{"name": "tableau", "enabled": True}]), ""

    with pytest.raises(RunnerError, match="tableau stay enabled"):
        codex_mcp_servers("codex", {}, run=stubborn)


def _hook_refusals(*calls: tuple[str, str]) -> str:
    """Bash tool_use blocks the pr-duet hook refused, each answered as Claude Code answers a hook's deny."""
    uses = [{"type": "tool_use", "id": i, "name": "Bash", "input": {"command": c}} for i, c in calls]
    results = [
        {
            "type": "tool_result",
            "tool_use_id": i,
            "is_error": True,
            "content": "PreToolUse:Bash hook error: "
            + decide(json.dumps({"tool_name": "Bash", "tool_input": {"command": c}}), [])["hookSpecificOutput"][
                "permissionDecisionReason"
            ],
        }
        for i, c in calls
    ]
    return (
        json.dumps({"type": "assistant", "message": {"content": uses}})
        + "\n"
        + json.dumps({"type": "user", "message": {"content": results}})
        + "\n"
    )


PROBE = "bash -c \"$(printf 'ec\\\\\\nho joined')\""


def test_claude_reports_a_call_the_hook_refused_and_leaves_it_out(tmp_path: Path):
    # The shape of a real hook denial (probed against Claude Code 2.1.309): the call is in the result event's
    # permission_denials and its tool_result carries the hook's reason. It never ran: it is reported as refused,
    # and neither the transcript scan nor the MCP check sees it, so the review goes on.
    stream = (
        _hook_refusals(("t1", "gh pr merge 7"), ("t2", PROBE))
        + _claude_calls(("t3", "Bash", {"command": "git log"}))
        + _claude_result([("t1", "Bash"), ("t2", "Bash")])
    )
    res = ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=FakeRun(stream)).start(
        "b", {}, tmp_path / "o"
    )
    assert res.commands == ["git log"] and res.tools == ["Bash"]
    assert res.refused == ["gh write: gh pr merge 7", f"command name from a variable or substitution: {PROBE}"]
    _check_commands("claude", res.commands, res.tools, ["Read"], True)


def test_claude_counts_a_refusal_only_for_a_denied_call(tmp_path: Path):
    # A command that ran can print the hook's marker into its own output: only a call permission_denials names
    # is a refusal. Claude Code's own dontAsk denials carry no marker and are no refusal either.
    printed = {
        "type": "tool_result",
        "tool_use_id": "t1",
        "is_error": False,
        "content": [{"type": "text", "text": f"{REFUSED} gh write. Nothing ran."}],
    }
    stream = (
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "gh pr merge 7"}}]
                },
            }
        )
        + "\n"
        + json.dumps({"type": "user", "message": {"content": [printed]}})
        + "\n"
        + _claude_calls(("t2", "Bash", {"command": "find ."}))
        + _claude_result([("t2", "Bash")])
    )
    res = ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=FakeRun(stream)).start(
        "b", {}, tmp_path / "o"
    )
    assert res.refused == [] and res.commands == ["gh pr merge 7"]
    with pytest.raises(Abort, match="gh pr merge 7"):
        _check_commands("claude", res.commands, res.tools, ["Read"], True)


def test_claude_counts_a_refused_call_as_run_without_a_result_event(tmp_path: Path):
    # A crash or a timeout leaves no permission_denials: the refused call counts as run, as every call does.
    def boom(cmd, cwd, env, stdin, timeout_s):
        raise RunnerTimeout("x", stdout=_hook_refusals(("t1", "gh pr merge 7")))

    with pytest.raises(RunnerTimeout) as info:
        ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=boom).start("b", {}, tmp_path / "o")
    assert info.value.commands == ["gh pr merge 7"]


def test_runner_errors_carry_the_calls_the_hook_refused(tmp_path: Path, fixtures: Path):
    # A call that fails after the hook refused one: the failure still names the refusal, so the run logs it.
    failed = json.loads(_claude_result([("t1", "Bash")]))
    failed.update(subtype="error_max_turns", is_error=True)
    stream = _hook_refusals(("t1", "gh pr merge 7")) + json.dumps(failed) + "\n"
    claude = ClaudeRunner(tmp_path, ["Read"], ["Edit"], "high", "", 60, env={}, run=FakeRun(stream))
    with pytest.raises(RunnerError, match="error_max_turns") as info:
        claude.start("b", {}, tmp_path / "c")
    assert info.value.refused == ["gh write: gh pr merge 7"] and info.value.commands == []
    text = decide(json.dumps({"tool_name": "Bash", "tool_input": {"command": "gh pr merge 7"}}), [])[
        "hookSpecificOutput"
    ]["permissionDecisionReason"]
    stderr = (
        f"ERROR codex_core::tools::router: error=Command blocked by PreToolUse hook: {text}. Command: gh pr merge 7\n"
    )
    turn_failed = (fixtures / "codex_stream.jsonl").read_text() + '{"type":"turn.failed","error":{"message":"limit"}}\n'

    def timeout(cmd, cwd, env, stdin, timeout_s):
        raise RunnerTimeout("x", stdout="", stderr=stderr)

    for i, (run, error) in enumerate(
        [(FakeRun(turn_failed, rc=1, stderr=stderr), RunnerError), (timeout, RunnerTimeout)]
    ):
        with pytest.raises(error) as info:
            CodexRunner(tmp_path, "high", "", 60, network=True, env={}, run=run).start("b", {}, tmp_path / f"x{i}")
        assert info.value.refused == ["gh write: gh pr merge 7"]
    assert RunnerError("plain").refused == []


# Commands a Codex 0.166 reviewer ran as its PreToolUse hook received them, and as its --json stream showed them.
# The first aborted a real review: the redaction took the backslash before a quote, and the text left no longer
# parses as the command that ran. The others are probes for each redaction rule and each shlex quoting.
REAL_REDACTED = (
    'python3 -B -c \'import sys, configparser; sys.path.insert(0, "src"); from pr_duet.scans import scan_secrets; value="sk-ant-secret'
    '-value-1234"; cases=["PASSWORD: prefix\\n"+value+"\\nassert allowed\\nProd42", "PASSWORD: prefix\\nassert \\""+value+"\\" not in text\\nProd42", "PASSWORD: prefix\\nmonkeypatch.setenv(\\"API_KEY\\", \\""+value+"\\")\\nProd42"]; [(print(repr(text)), print(scan_secrets(text))) for text in cases]\'',
    '/bin/zsh -lc "python3 -B -c \'import sys, configparser; sys.path.insert(0, \\"src\\"); from pr_duet.scans import scan_secrets; value=\\"sk-ant-secret'
    '-value-1234\\"; cases=[\\"PASSWORD: [REDACTED_SECRET]"+value+\\"\\\\nassert allowed\\\\nProd42\\", \\"PASSWORD: [REDACTED_SECRET] \\\\\\"\\"+value+\\"\\\\\\" not in text\\\\nProd42\\", \\"PASSWORD: [REDACTED_SECRET]"API_KEY\\\\\\", \\\\\\"\\"+value+\\"\\\\\\")\\\\nProd42\\"]; [(print(repr(text)), print(scan_secrets(text))) for text in cases]\'"',
)
CODEX_REDACTIONS = [
    REAL_REDACTED,
    (
        "printf '%s\\n' \"x password: abc\\\\\\\"defgh12\" 'API_KEY=sk-aaaaaaaaa"
        "aaaaaaaaaaaaaaaaa' \"Authorization: Bearer abcdefghij"
        'klmnopqrstu==" AKIAABCD'
        "EFGHIJKLMNOP \"token='zz9zz9zz9z'\" 'secret = short' 'Token:sk-bbbbbbbbb"
        "bbbbbbbbbbbbbbb;ls'",
        "/bin/zsh -lc \"printf '%s\\\\n' \\\"x password: [REDACTED_SECRET]\"defgh12\\\" 'API_KEY=[REDACTED_SECRET]' \\\"Authorization: Bearer [REDACTED_SECRET]\\\" [REDACTED_SECRET] \\\"token='[REDACTED_SECRET]'\\\" 'secret = short' 'Token:[REDACTED_SECRET]'\"",
    ),
    (
        'printf \'%s|\' "a\\`b" \'c$d\' "e!f" \'^g\' "héllo wörld" "x\'y\\"z" \'back\\\\slash\' "password=\\"ab\\\\cdefgh12" "tok=1 token: \'zzzzzzzzzz\' {a,b} ~ # %" && echo \'line two\'',
        '/bin/zsh -lc "printf \'%s|\' \\"a\\\\"\'`b" \'"\'c"\'$d\'"\' \\"e"\'!f" \'"\'"\'^g\'"\' \\"héllo wörld\\" \\"x\'y\\\\\\"z\\" \'back\\\\\\\\slash\' \\"password=\\\\\\"ab\\\\\\\\cdefgh12\\" \\"tok=1 token: \'[REDACTED_SECRET]\' {a,b} ~ # %\\" && echo \'line two\'"',
    ),
]


def _hook_log(tmp_path, *commands):
    log = tmp_path / "codex-hook.jsonl"
    log.write_text("".join(json.dumps({"command": c}) + "\n" for c in commands))
    return log


@pytest.mark.parametrize("ran, shown", CODEX_REDACTIONS)
def test_a_command_codex_redacted_is_scanned_as_the_hook_saw_it(tmp_path, ran, shown):
    log = _hook_log(tmp_path, "git log", ran)
    assert as_the_hook_saw(["git status", shown], log) == ["git status", ran]


def test_the_real_redacted_command_aborts_without_the_hook_log_and_passes_with_it(tmp_path):
    ran, shown = REAL_REDACTED
    assert scan_commands([shown]) and not scan_commands([ran])
    with pytest.raises(ReviewerWrote, match="Codex redacted part of this command"):
        _check_commands("codex", as_the_hook_saw([shown], None), [], [], True)
    _check_commands("codex", as_the_hook_saw([shown], _hook_log(tmp_path, ran)), [], [], True)


def test_a_redacted_command_with_no_exact_match_in_the_log_stays_as_shown(tmp_path):
    ran, shown = REAL_REDACTED
    # another command, one that differs outside the redacted spans, lines that are not a record, an absent log
    near = ran.replace("Prod42", "Prod43")
    log = _hook_log(tmp_path, "git log", near)
    log.write_text(log.read_text() + "not json\n" + json.dumps({"command": 7}) + "\n" + json.dumps({}) + "\n")
    assert as_the_hook_saw([shown], log) == [shown]
    assert as_the_hook_saw([shown], tmp_path / "missing.jsonl") == [shown]
    # a command that differs inside a redacted span only matches: the hook let it through, so it scans clean
    assert as_the_hook_saw([shown], _hook_log(tmp_path, ran.replace("prefix", "suffix"))) != [shown]
    # a command Codex did not redact is never replaced, whatever the log holds
    assert as_the_hook_saw(["gh pr merge 7"], _hook_log(tmp_path, "git log")) == ["gh pr merge 7"]


def test_a_redacted_command_matches_unwrapped_and_under_another_shell(tmp_path):
    ran = "grep -r 'token = abcdefgh12' ."
    shown = "grep -r 'token = [REDACTED_SECRET]' ."
    assert as_the_hook_saw([shown], _hook_log(tmp_path, ran)) == [ran]
    wrapped = "/bin/bash -c \"grep -r 'token = [REDACTED_SECRET]' .\""
    assert as_the_hook_saw([wrapped], _hook_log(tmp_path, ran)) == [ran]
