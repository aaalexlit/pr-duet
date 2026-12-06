"""Shared runner pieces: result type, watchdog, JSON extraction (docs/runners.md)."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

KILL_GRACE_S = 5.0

RunFn = Callable[[list[str], Path, dict, str, float], tuple[int, str, str]]


class RunnerError(Exception):
    """The CLI failed. `commands` and `tools` are what it ran before it failed, as far as its output shows: the
    transcript scan and the MCP check read them, so a write before the failure is still named. `refused` is
    what the pre-run hook refused before it failed (Result.refused), so the failure still logs it."""

    def __init__(
        self,
        message: str,
        commands: list[str] | None = None,
        tools: list[str] | None = None,
        refused: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.commands = list(commands or [])
        self.tools = list(tools or [])
        self.refused = list(refused or [])


class RunnerTimeout(RunnerError):
    def __init__(
        self,
        message: str,
        stdout: str = "",
        stderr: str = "",
        commands: list[str] | None = None,
        tools: list[str] | None = None,
    ) -> None:
        super().__init__(message, commands, tools)
        self.stdout = stdout
        self.stderr = stderr


@dataclass
class Result:
    session_id: str
    doc: dict | None
    raw_path: Path
    seconds: float
    commands: list[str] = field(default_factory=list)
    text: str = ""
    tools: list[str] = field(default_factory=list)
    # calls the pre-run hook refused (pr_duet.hook), as "<reason>: <command or tool>": none of them ran
    refused: list[str] = field(default_factory=list)
    # the model the CLI reported it ran, which the configured one (empty, or an alias) may not name; "" if unknown
    model: str = ""


class Runner(Protocol):
    side: str

    def start(self, brief: str, schema: dict, out_dir: Path) -> Result: ...

    def resume(self, session_id: str, brief: str, schema: dict, out_dir: Path) -> Result: ...

    def cancel(self) -> None: ...


def kill_process_group(proc: subprocess.Popen) -> None:
    """SIGKILL the CLI's whole process group; it runs in its own session, so Ctrl-C never reaches it."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def run_with_watchdog(
    cmd: list[str],
    cwd: Path,
    env: dict,
    stdin: str,
    timeout_s: float,
    *,
    on_start: Callable[[subprocess.Popen], None] | None = None,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
    except FileNotFoundError:
        raise RunnerError(f"{cmd[0]}: executable not found") from None
    if on_start is not None:
        on_start(proc)
    try:
        out, err = proc.communicate(stdin, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        kill_process_group(proc)
        try:
            out, err = proc.communicate(timeout=KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            # A descendant outside the killed group still holds the pipes.
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()
            out, err = "", ""
            proc.wait()
        raise RunnerTimeout(f"{cmd[0]} exceeded {timeout_s:g}s and was killed", out or "", err or "")
    return proc.returncode, out, err


_FENCE_LINE = re.compile(r"^[ \t]*```[^\n]*$", re.M)


def extract_json(text: str) -> dict | None:
    text = text or ""
    lines = list(_FENCE_LINE.finditer(text))
    bodies = [text[a.end() : b.start()] for a, b in zip(lines[0::2], lines[1::2])]
    for block in reversed(bodies):
        try:
            obj = json.loads(block)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    try:
        obj = json.loads(text.strip())
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def parse_jsonl(text: str) -> list[dict]:
    events: list[dict] = []
    # JSONL is split on "\n" only: Node and serde leave U+2028, U+2029 and U+0085 raw inside JSON strings, and
    # str.splitlines would cut such an event in two and drop it, a tool call and its scan with it.
    for line in text.split("\n"):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events


def base_env(env: dict | None, drop: tuple[str, ...] = ()) -> dict:
    out = dict(os.environ if env is None else env)
    for key in drop:
        out.pop(key, None)
    return out


def cache_env(cache_root: Path, env: dict | None = None) -> dict:
    """The reviewers' environment with every tool cache the tests may create pointed under cache_root, so a
    `uv run pytest` leaves no .venv, uv.lock, __pycache__, .pytest_cache or linter cache in the fingerprinted
    worktree."""
    out = dict(os.environ if env is None else env)
    out["UV_PROJECT_ENVIRONMENT"] = str(cache_root / "venv")
    # `uv run` locks the project before it runs: it writes uv.lock into the worktree when the repo has none and
    # rewrites it when pyproject.toml moved past it, and the tripwire aborts on either. UV_FROZEN runs from the
    # lock as it stands (no lock: uv exits with an error, nothing written); an inherited UV_LOCKED goes, since uv
    # refuses to start with both set.
    out.pop("UV_LOCKED", None)
    out["UV_FROZEN"] = "1"
    out["PYTHONPYCACHEPREFIX"] = str(cache_root / "pycache")
    out["MYPY_CACHE_DIR"] = str(cache_root / "mypy")
    out["RUFF_CACHE_DIR"] = str(cache_root / "ruff")
    out["PYTEST_ADDOPTS"] = " ".join(filter(None, ["-p no:cacheprovider", out.get("PYTEST_ADDOPTS", "")]))
    return out


def write_brief(out_dir: Path, brief: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "brief.md").write_text(brief, encoding="utf-8", errors="replace")


def elapsed(start: float) -> float:
    return round(time.monotonic() - start, 1)
