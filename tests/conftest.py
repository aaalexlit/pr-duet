import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def private_tempdir(tmp_path_factory, monkeypatch) -> Path:
    """Every mkdtemp and the posting locks (keyed by PR and head, machine-wide) land in a directory of the
    test's own (a sibling of tmp_path, which some tests fingerprint whole), never in the user's temp directory."""
    d = tmp_path_factory.mktemp("tmp")
    monkeypatch.setattr(tempfile, "tempdir", str(d))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path_factory.mktemp("cache")))  # the posting locks' home
    return d


@pytest.fixture
def fixtures() -> Path:
    return FIXTURES


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(
        """
self_logins = ["me", "me-work"]
max_rounds = 3
min_confidence = 0.6
timeout_min = 5
effort = "medium"
network = false

[gh_accounts]
default = "me"
"work-org" = "me-work"

[claude]
model = "claude-x"
allowed_tools = ["Read", "Bash(git log:*)"]
disallowed_tools = ["Edit", "Bash(rm:*)"]

[codex]
model = "gpt-x"
sandbox = "danger-full-access"

[repos."work-org/thing"]
trusted_clone = "~/src/thing"
link = [".env", ".claude"]
"""
    )
    return p


class FakeGhRun:
    """Scripted gh: `responses` maps a space-joined argv prefix (without 'gh') to (rc, stdout, stderr)."""

    def __init__(self, responses: dict[str, tuple[int, str, str]]):
        self.responses = responses
        self.calls: list[tuple[list[str], str | None]] = []
        self.envs: list[dict] = []  # the environment of each call, in step with `calls`

    def __call__(self, cmd, stdin, env):
        self.calls.append((cmd, stdin))
        self.envs.append(dict(env))
        joined = " ".join(cmd[1:])
        for prefix, result in self.responses.items():
            if joined.startswith(prefix):
                if isinstance(result, list):  # one result per call, the last one repeating
                    return result.pop(0) if len(result) > 1 else result[0]
                return result
        raise AssertionError(f"unexpected gh call: {joined}")

    def posted(self) -> list[dict]:
        return [json.loads(stdin) for cmd, stdin in self.calls if cmd[1:3] == ["api", "-X"] and stdin]

    def switches(self) -> list[str]:
        return [cmd[4] for cmd, _ in self.calls if cmd[1:3] == ["auth", "switch"]]

    def tokens(self) -> list[str | None]:
        """GH_TOKEN as seen by every call that talks to GitHub (not the `auth token` lookup itself)."""
        return [env.get("GH_TOKEN") for (cmd, _), env in zip(self.calls, self.envs) if cmd[1] != "auth"]


def git_run(args, cwd):
    subprocess.run(
        args,
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
    )


@pytest.fixture
def remote_and_clone(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """A bare 'origin' with main plus refs/pull/7/head, and a clone of it. Returns (bare, clone, base, head)."""
    src = tmp_path / "src"
    src.mkdir()
    git_run(["git", "init", "-q", "-b", "main"], src)
    (src / "app.py").write_text("print(1)\n")
    (src / ".claude").mkdir()
    (src / ".claude" / "settings.json").write_text("{}")
    git_run(["git", "add", "."], src)
    git_run(["git", "commit", "-q", "-m", "base"], src)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=src, text=True).strip()
    git_run(["git", "checkout", "-q", "-b", "feature"], src)
    (src / "app.py").write_text("print(2)\n")
    (src / ".mcp.json").write_text("{}")
    git_run(["git", "add", "."], src)
    git_run(["git", "commit", "-q", "-m", "change"], src)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=src, text=True).strip()
    git_run(["git", "checkout", "-q", "main"], src)
    bare = tmp_path / "origin.git"
    git_run(["git", "clone", "-q", "--bare", str(src), str(bare)], tmp_path)
    git_run(["git", "update-ref", "refs/pull/7/head", head], bare)
    git_run(["git", "update-ref", "-d", "refs/heads/feature"], bare)
    clone = tmp_path / "clone"
    git_run(["git", "clone", "-q", str(bare), str(clone)], tmp_path)
    return bare, clone, base, head
