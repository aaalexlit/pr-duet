"""Claude Code headless runner (docs/runners.md)."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from pr_duet.hook import refusal_reason
from pr_duet.runners.base import (
    Result,
    RunFn,
    RunnerError,
    RunnerTimeout,
    base_env,
    elapsed,
    extract_json,
    kill_process_group,
    parse_jsonl,
    run_with_watchdog,
    write_brief,
)


class ClaudeRunner:
    side = "claude"

    def __init__(
        self,
        worktree: Path,
        allowed_tools: list[str],
        disallowed_tools: list[str],
        effort: str,
        model: str,
        timeout_s: float,
        binary: str = "claude",
        env: dict | None = None,
        run: RunFn | None = None,
        strict_mcp_config: bool = False,
        settings: dict | None = None,
    ) -> None:
        self.worktree = worktree
        self.allowed_tools = list(allowed_tools)
        self.disallowed_tools = list(disallowed_tools)
        self.effort = effort
        self.model = model
        self.timeout_s = timeout_s
        self.binary = binary
        self.strict_mcp_config = strict_mcp_config
        # extra Claude Code settings for every call: the pre-run hook (pr_duet.hook.settings)
        self.settings = settings
        self.env = base_env(env, drop=("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"))
        self._run = run or run_with_watchdog
        self._proc: subprocess.Popen | None = None
        self._cancelled = False

    def _cmd(self, schema: dict, session_id: str | None) -> list[str]:
        cmd = [self.binary, "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "dontAsk"]
        if self.allowed_tools:
            cmd += ["--allowedTools", ",".join(self.allowed_tools)]
        if self.disallowed_tools:
            cmd += ["--disallowedTools", ",".join(self.disallowed_tools)]
        cmd += ["--effort", self.effort, "--json-schema", json.dumps(schema)]
        if self.model:
            cmd += ["--model", self.model]
        if self.strict_mcp_config:
            cmd.append("--strict-mcp-config")
        if self.settings:
            cmd += ["--settings", json.dumps(self.settings)]
        if session_id:
            cmd += ["--resume", session_id]
        return cmd

    def start(self, brief: str, schema: dict, out_dir: Path) -> Result:
        return self._call(self._cmd(schema, None), brief, out_dir)

    def resume(self, session_id: str, brief: str, schema: dict, out_dir: Path) -> Result:
        return self._call(self._cmd(schema, session_id), brief, out_dir)

    def cancel(self) -> None:
        """Kill the running CLI's process group, if any (one-sided abort or Ctrl-C)."""
        self._cancelled = True
        proc = self._proc
        if proc is not None:
            kill_process_group(proc)

    def _set_proc(self, proc: subprocess.Popen) -> None:
        self._proc = proc
        if self._cancelled:  # cancel() raced the spawn
            kill_process_group(proc)

    def _invoke(self, cmd: list[str], brief: str) -> tuple[int, str, str]:
        if self._run is not run_with_watchdog:  # injected fakes take the five positional args only
            return self._run(cmd, self.worktree, self.env, brief, self.timeout_s)
        if self._cancelled:
            raise RunnerError(f"{self.side}: cancelled")
        try:
            return run_with_watchdog(cmd, self.worktree, self.env, brief, self.timeout_s, on_start=self._set_proc)
        finally:
            self._proc = None

    def _call(self, cmd: list[str], brief: str, out_dir: Path) -> Result:
        write_brief(out_dir, brief)
        t0 = time.monotonic()
        raw_path = out_dir / "raw.jsonl"
        try:
            rc, out, err = self._invoke(cmd, brief)
        except RunnerTimeout as e:
            raw_path.write_text(e.stdout, encoding="utf-8", errors="replace")
            e.commands, e.tools, e.refused = _ran(parse_jsonl(e.stdout))
            raise
        raw_path.write_text(out, encoding="utf-8", errors="replace")
        events = parse_jsonl(out)
        commands, tools, refused = _ran(events)
        result = next((e for e in reversed(events) if e.get("type") == "result"), None)
        if result is None:
            raise RunnerError(
                f"claude exited {rc} without a result event: {(err or out).strip()[:500]}", commands, tools, refused
            )
        if result.get("is_error"):
            raise RunnerError(
                f"claude result {result.get('subtype', 'error')}: {str(result.get('result', ''))[:500]}",
                commands,
                tools,
                refused,
            )
        text = str(result.get("result") or "")
        doc = result.get("structured_output")
        if not isinstance(doc, dict):
            doc = extract_json(text)
        init = next((e for e in reversed(events) if e.get("type") == "system" and e.get("subtype") == "init"), None)
        model = (init or {}).get("model")
        return Result(
            session_id=str(result.get("session_id", "")),
            doc=doc,
            raw_path=raw_path,
            seconds=elapsed(t0),
            commands=commands,
            text=text,
            tools=tools,
            refused=refused,
            model=model if isinstance(model, str) else "",
        )


def _ran(events: list[dict]) -> tuple[list[str], list[str], list[str]]:
    """The Bash commands and the tool names of every tool_use block, in order, from a complete or a cut-off
    stream: a CLI that failed or was killed has still run what came before. A call Claude Code denied (dontAsk
    mode, the deny list, the pr-duet hook) never ran and is left out, but only as the result event names it
    (_denied). The third list is the denied calls the pr-duet hook refused, as "<reason>: <command or tool>"."""
    denied = _denied(events)
    reasons = _refusal_reasons(events, denied)
    commands: list[str] = []
    tools: list[str] = []
    refused: list[str] = []
    for e in events:
        if e.get("type") != "assistant":
            continue
        for block in (e.get("message") or {}).get("content") or []:
            if block.get("type") != "tool_use":
                continue
            use_id = block.get("id")
            name = str(block.get("name", ""))
            command = str((block.get("input") or {}).get("command", "")) if name == "Bash" else ""
            if isinstance(use_id, str) and use_id in denied and denied[use_id] == block.get("name"):
                if use_id in reasons:
                    refused.append(f"{reasons[use_id]}: {command or name}")
                continue
            tools.append(name)
            if name == "Bash":
                commands.append(command)
    return commands, tools, refused


def _refusal_reasons(events: list[dict], denied: dict[str, str]) -> dict[str, str]:
    """The pr-duet hook's reason for each denied call it refused, from the call's tool_result. Read for denied
    calls only: those never ran, so their tool_result is Claude Code's denial text, not a command's output a
    command could have printed the marker into."""
    reasons: dict[str, str] = {}
    for e in events:
        if e.get("type") != "user":
            continue
        for block in (e.get("message") or {}).get("content") or []:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            if block.get("tool_use_id") not in denied:
                continue
            content = block.get("content")
            text = (
                content
                if isinstance(content, str)
                else " ".join(str(c.get("text", "")) for c in content or [] if isinstance(c, dict))
            )
            reason = refusal_reason(text)
            if reason is not None:
                reasons[block["tool_use_id"]] = reason
    return reasons


def _denied(events: list[dict]) -> dict[str, str]:
    """The tool_use ids Claude Code refused to run, with their tool names, from the last result event's
    permission_denials. Only that list counts: the "has been denied" text of a tool_result is model-visible
    output, not a record. With no result event (a timeout, a crash) or no list in it nothing counts as denied,
    so every call is scanned; a denial names the tool it refused, and one naming another tool counts for none."""
    result = next((e for e in reversed(events) if e.get("type") == "result"), None)
    denials = (result or {}).get("permission_denials")
    if not isinstance(denials, list):
        return {}
    return {
        d["tool_use_id"]: d["tool_name"]
        for d in denials
        if isinstance(d, dict) and all(isinstance(d.get(k), str) and d[k] for k in ("tool_use_id", "tool_name"))
    }
