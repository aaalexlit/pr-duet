"""Codex CLI headless runner (docs/runners.md)."""

from __future__ import annotations

import json
import re
import string
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from pr_duet.hook import codex_mcp_rule, codex_refusals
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


class CodexRunner:
    side = "codex"

    def __init__(
        self,
        worktree: Path,
        effort: str,
        model: str,
        timeout_s: float,
        network: bool,
        binary: str = "codex",
        env: dict | None = None,
        run: RunFn | None = None,
        sandbox: str | None = None,
        mcp_servers: list[str] | None = None,
        hooks: str | None = None,
        mcp_keep: dict[str, list[str]] | None = None,
    ) -> None:
        self.worktree = worktree
        self.effort = effort
        self.model = model
        self.timeout_s = timeout_s
        self.network = network
        self.binary = binary
        self.env = base_env(env)
        self._run = run or run_with_watchdog
        self._proc: subprocess.Popen | None = None
        self._cancelled = False
        # Air-gapped mode is read-only whatever the config says: a configured seatbelt fallback such as
        # danger-full-access would otherwise run an untrusted PR's reviewer unconfined.
        self.sandbox = (sandbox or "workspace-write") if network else "read-only"
        # The MCP servers the user configured; every one is disabled but those `[codex] allowed_tools` names (their
        # processes run outside the sandbox, with network). These are the names codex_mcp_servers found still on
        # with plugins and apps off (MCP_SOURCES_OFF), which every call switches off as well, so the servers they
        # bring never start either.
        self.mcp_servers = list(mcp_servers or [])
        # The servers kept on, each with only its allowlisted tools (`enabled_tools`); empty when air-gapped. The
        # pre-run hook refuses any other MCP tool, and _check_commands aborts on one that ran all the same.
        self.mcp_keep = {server: sorted(tools) for server, tools in (mcp_keep or {}).items()} if network else {}
        # servers `[codex] allowed_tools` names that Codex lacks (CodexMcp.missing), for `pr-duet check` to name
        self.mcp_missing: list[str] = []
        # the `-c` value that installs and trusts the pr-duet pre-run hook for every call (pr_duet.hook.codex_config)
        self.hooks = hooks
        # where the hook records the commands it lets through (pr_duet.hook, --log); read by as_the_hook_saw
        self.hook_log: Path | None = None

    def _flags(self, out_dir: Path) -> list[str]:
        # No child agents: Codex spawns them by default (features.multi_agent), and a child's commands never
        # appear in the parent's stream, so nothing of what it ran could be scanned.
        flags = [
            "--json",
            "-o",
            str(out_dir / "doc.json"),
            "--output-schema",
            str(out_dir / "schema.json"),
            "-c",
            f"model_reasoning_effort={self.effort}",
            "-c",
            "features.multi_agent=false",
            "-c",
            "features.multi_agent_v2=false",
        ]
        # On `exec resume` as well: a server left on would start again with the resumed session.
        flags += mcp_off_flags(self.mcp_servers, self.mcp_keep)
        if self.network:
            flags += ["-c", "sandbox_workspace_write.network_access=true"]
        else:
            # Hosted web search needs no command network: a configured web_search="live" would browse from here
            flags += ["-c", 'web_search="disabled"']
        if self.model:
            flags += ["-m", self.model]
        if self.hooks:
            flags += ["-c", self.hooks]
        return flags

    @property
    def mcp_tools(self) -> list[str]:
        """The MCP tools this Codex can call, as `mcp__<server>__<tool>`: the hook's and the backstop's allowlist."""
        return [f"mcp__{server}__{tool}" for server, tools in sorted(self.mcp_keep.items()) for tool in tools]

    def start(self, brief: str, schema: dict, out_dir: Path) -> Result:
        cmd = [self.binary, "exec", "--sandbox", self.sandbox, *self._flags(out_dir), "-"]
        return self._call(cmd, brief, schema, out_dir)

    def resume(self, session_id: str, brief: str, schema: dict, out_dir: Path) -> Result:
        # `exec resume` rejects --sandbox after `resume`, so it goes right after `exec`.
        cmd = [self.binary, "exec", "--sandbox", self.sandbox, "resume", session_id, *self._flags(out_dir), "-"]
        return self._call(cmd, brief, schema, out_dir)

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

    def _call(self, cmd: list[str], brief: str, schema: dict, out_dir: Path) -> Result:
        write_brief(out_dir, brief)
        (out_dir / "schema.json").write_text(json.dumps(schema), encoding="utf-8", errors="replace")
        (out_dir / "doc.json").unlink(missing_ok=True)
        t0 = time.monotonic()
        raw_path = out_dir / "raw.jsonl"
        try:
            rc, out, err = self._invoke(cmd, brief)
        except RunnerTimeout as e:
            raw_path.write_text(e.stdout, encoding="utf-8", errors="replace")
            e.commands, e.tools, _ = _ran(parse_jsonl(e.stdout))
            e.refused = codex_refusals(e.stderr)
            raise
        raw_path.write_text(out, encoding="utf-8", errors="replace")
        events = parse_jsonl(out)
        commands, tools, text = _ran(events)
        refused = codex_refusals(err)
        # An `error` event alone is no failure: Codex also emits one for a stream error it retries and recovers
        # from ("Reconnecting..."), then completes the turn and exits 0. A failed turn, a non-zero exit, or an
        # error the stream never got past (no turn.completed) is one, named by the last error it reported.
        failed = next((e for e in reversed(events) if e.get("type") == "turn.failed"), None)
        error = next((e for e in reversed(events) if e.get("type") == "error"), None)
        if failed is not None:
            raise RunnerError(
                f"codex turn failed: {(failed.get('error') or {}).get('message', '')}", commands, tools, refused
            )
        if rc != 0:
            why = error.get("message", "") if error is not None else (err or out).strip()[:500]
            raise RunnerError(f"codex exited {rc}: {why}", commands, tools, refused)
        if error is not None and not any(e.get("type") == "turn.completed" for e in events):
            raise RunnerError(f"codex error: {error.get('message', '')}", commands, tools, refused)
        started = next((e for e in events if e.get("type") == "thread.started"), None)
        if started is None:
            raise RunnerError("codex produced no thread.started event; output was not --json", commands, tools, refused)
        doc = None
        out_file = out_dir / "doc.json"
        if out_file.exists() and out_file.read_text(encoding="utf-8", errors="replace").strip():
            try:
                loaded = json.loads(out_file.read_text(encoding="utf-8", errors="replace"))
                doc = loaded if isinstance(loaded, dict) else None
            except json.JSONDecodeError:
                doc = None
        if doc is None:
            doc = extract_json(text)
        thread = str(started.get("thread_id", ""))
        return Result(
            session_id=thread,
            doc=doc,
            raw_path=raw_path,
            seconds=elapsed(t0),
            commands=commands,
            text=text,
            tools=tools,
            refused=refused,
            model=session_model(thread, self.env),
        )


# a thread id as Codex spells it, so it can go into a glob pattern as it is
_THREAD_ID = re.compile(r"[A-Za-z0-9-]+")


def session_model(thread: str, env: dict) -> str:
    """The model the session ran its last turn on, from its rollout file under $CODEX_HOME (~/.codex), since the
    --json stream names none. "" when there is no such file or it names no model."""
    if not _THREAD_ID.fullmatch(thread):
        return ""
    home = env.get("CODEX_HOME") or (env.get("HOME") and str(Path(env["HOME"]) / ".codex"))
    if not home:
        return ""
    model = ""
    for path in sorted(Path(home).glob(f"sessions/*/*/*/rollout-*-{thread}.jsonl")):
        try:
            events = parse_jsonl(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        for e in events:
            payload = e.get("payload")
            if e.get("type") == "turn_context" and isinstance(payload, dict) and isinstance(payload.get("model"), str):
                model = payload["model"] or model
    return model


def _ran(events: list[dict]) -> tuple[list[str], list[str], str]:
    """The commands and the tool calls (MCP, and child-agent `collab_tool_call`) of every item that started (one
    that the watchdog cut off mid-way has still run; an item is counted once, by id, whatever its events), and
    the last completed agent message, from a complete or a cut-off stream."""
    commands: list[str] = []
    tools: list[str] = []
    text = ""
    seen: set[str] = set()
    for e in events:
        item = e.get("item") or {}
        kind = e.get("type")
        if kind not in ("item.started", "item.updated", "item.completed"):
            continue
        if item.get("type") == "agent_message":
            if kind == "item.completed":
                text = str(item.get("text", ""))
            continue
        key = str(item.get("id") or id(item))
        if key in seen:
            continue
        seen.add(key)
        if item.get("type") == "command_execution":
            commands.append(str(item.get("command", "")))
        elif item.get("type") == "mcp_tool_call":
            # Same spelling as Claude's MCP tool names so _check_commands sees one kind of entry.
            tools.append(f"mcp__{item.get('server', '')}__{item.get('tool', '')}")
        elif item.get("type") == "collab_tool_call":
            # Delegation is switched off on the command line; one that shows up all the same ran commands this
            # stream does not hold. Reported as a tool call, which _check_commands rejects for Codex.
            tools.append(f"collab__{item.get('tool') or item.get('name') or 'agent'}")
        elif item.get("type") == "web_search":
            # hosted search, part of a review with the network on; _check_commands rejects it air-gapped
            tools.append("web_search")
    return commands, tools, text


# Codex (0.166) redacts secret-shaped text in the command of every item of its --json stream, with these rules
# in this order (the regexes and replacements are in its binary); the hook sees the command before that. A cut
# can take a backslash that escaped a quote, so the command left in the stream may not parse as the one that ran.
REDACTED = "[REDACTED_SECRET]"
_REDACTIONS = (
    (re.compile(r"sk-[A-Za-z0-9]{20,}"), REDACTED),
    (re.compile(r"(?i:\bBearer)[ \t]+[A-Za-z0-9._~+/-]{16,}=*"), "Bearer " + REDACTED),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), REDACTED),
    (re.compile(r"(?i)\b(api[_-]?key|token|secret|password)\b(\s*[:=]\s*)([\"']?)[^\s\"']{8,}"), r"\1\2\3" + REDACTED),
)
# the stream shows a shell command as the argv Codex ran, `<shell> -lc <command>`, joined by the Rust shlex crate
_SHELL_PREFIX = re.compile(r"[^\s'\"]+ -l?c ")
_SHLEX_BARE = frozenset("+-./:@]_" + string.ascii_letters + string.digits)


def _redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def _shlex_chunk(word: str) -> tuple[int, str]:
    """How long a prefix of `word` one quoting covers, and which: bare, single or double (shlex 1.3
    quoting_strategy, which picks the first that fits the whole chunk). A leading ^ goes in single quotes."""
    bare, single, double = 1, 2, 4
    ok, i = bare | single | double, 0
    if word[0] == "^":
        ok, i = single, 1
    while i < len(word):
        c, cur = word[i], ok
        if ord(c) >= 0x80 or c not in _SHLEX_BARE:
            cur &= ~bare
        if c in "'^\\":
            cur &= ~single
        if c in "`$!^":
            cur &= ~double
        if not cur:
            break
        ok, i = cur, i + 1
    return i, "bare" if ok & bare else "single" if ok & single else "double"


def _shlex_quote(word: str) -> str:
    """One word quoted as Codex's shlex::try_join quotes it."""
    if not word:
        return "''"
    out: list[str] = []
    while word:
        n, how = _shlex_chunk(word)
        chunk, word = word[:n], word[n:]
        if how == "bare" and not word and not out:
            return chunk
        if how == "bare":
            out.append(chunk)
        elif how == "single":
            out.append(f"'{chunk}'")
        else:
            out.append('"' + re.sub(r'([$`"\\])', r"\\\1", chunk) + '"')
    return "".join(out)


def as_the_hook_saw(commands: list[str], log: Path | None) -> list[str]:
    """The commands of a Codex call with each one Codex redacted put back as the pre-run hook let it through:
    a command the hook recorded in `log` (pr_duet.hook, --log) that, wrapped and redacted as the stream shows
    commands, is exactly the redacted one. Every command in the log passed the hook's check, the transcript
    scan's own. A redacted command with no such match is left as it is and scanned that way, so a hook that never
    ran, or a Codex that redacts or quotes otherwise, fails closed as before."""
    if log is None or not any(REDACTED in c for c in commands):
        return commands
    try:
        lines = log.read_text(encoding="utf-8").splitlines()
    except OSError:
        return commands
    seen: list[str] = []
    for line in lines:
        try:
            command = json.loads(line)["command"]
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(command, str):
            seen.append(command)

    def original(shown: str) -> str:
        prefix = _SHELL_PREFIX.match(shown)
        for command in seen:
            if _redact(command) == shown or (prefix and _redact(prefix.group(0) + _shlex_quote(command)) == shown):
                return command
        return shown

    return [original(c) if REDACTED in c else c for c in commands]


# the only names `-c mcp_servers.<name>.enabled=false` can spell as a bare TOML key
_MCP_NAME = re.compile(r"[A-Za-z0-9_-]+")

# Plugins bring MCP servers that ~/.codex/config.toml never defines (code-review, playwright, figma, ...), and a
# `-c mcp_servers.<name>.enabled=false` on such a name makes a table with no transport, which Codex refuses to load
# ("invalid transport in `mcp_servers.<name>`"); rebuilding the table instead would put a stdio server's env, tokens
# included, on the command line. Plugins off drops every server of theirs at once; apps (connectors) go too, since
# their calls act on the user's accounts outside the sandbox. An unknown feature key is ignored without a word, so
# codex_mcp_servers checks the result rather than trusting it.
MCP_SOURCES_OFF = ("-c", "features.plugins=false", "-c", "features.apps=false")


def mcp_off_flags(names: list[str], keep: dict[str, list[str]] | None = None) -> list[str]:
    """The `-c` overrides that keep every MCP server off but the kept ones: plugins and apps, then each named
    server, then each kept server limited to its tools (`enabled_tools`, a TOML array of the exact names)."""
    flags = list(MCP_SOURCES_OFF)
    for name in names:
        flags += ["-c", f"mcp_servers.{name}.enabled=false"]
    for server, tools in sorted((keep or {}).items()):
        flags += ["-c", f"mcp_servers.{server}.enabled_tools={json.dumps(sorted(tools))}"]
    return flags


def _mcp_query(
    binary: str, args: list[str], overrides: list[str], env: dict | None, cwd: Path | None, run: RunFn, what: str
):
    # `codex mcp list|get` loads the same configuration, overrides included, as `exec` and starts no model session
    cmd = [binary, "mcp", *args, "--json", *overrides]
    try:
        rc, out, err = run(cmd, cwd or Path.cwd(), base_env(env), "", 60)
    except RunnerError as e:
        raise RunnerError(f"codex: {what} ({e})") from None
    if rc != 0:
        # Codex spreads one cause over several lines ("Caused by: invalid transport in `mcp_servers.x`")
        raise RunnerError(f"codex: {what}: {' '.join((err or out).split())[:300]}")
    try:
        return json.loads(out)
    except ValueError:
        raise RunnerError(f"codex: {what}: `codex mcp {args[0]} --json` returned {out.strip()[:200]!r}") from None


def _mcp_listing(
    binary: str, overrides: list[str], env: dict | None, cwd: Path | None, run: RunFn, what: str
) -> list[dict]:
    servers = _mcp_query(binary, ["list"], overrides, env, cwd, run, what)
    if not isinstance(servers, list) or not all(isinstance(s, dict) and "name" in s for s in servers):
        raise RunnerError(f"codex: {what}: `codex mcp list --json` returned {json.dumps(servers)[:200]!r}")
    return servers


@dataclass(frozen=True)
class CodexMcp:
    """What a run does with Codex's MCP servers: `off` are switched off by name, `keep` stay on with only the
    listed tools, and `missing` are servers `[codex] allowed_tools` names that Codex has not configured (or has
    off), so their tools are not there. `pr-duet check` reports the missing ones."""

    off: list[str] = field(default_factory=list)
    keep: dict[str, list[str]] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)


def codex_mcp_servers(
    binary: str = "codex",
    env: dict | None = None,
    *,
    cwd: Path | None = None,
    run: RunFn | None = None,
    allowed: list[str] | None = None,
) -> CodexMcp:
    """Which MCP servers Codex would still start with plugins and apps off, from `codex mcp list --json`: each one
    `allowed` (`[codex] allowed_tools`, exact `mcp__<server>__<tool>` names) names is kept with only those tools,
    and every other is disabled by name (`-c mcp_servers.<name>.enabled=false`; an empty `mcp_servers={}`
    override merges into the table and disables nothing). A server listed `enabled: false` needs no override and
    is not kept. The full set of overrides is then listed again, and anything but every other server reported
    `enabled: false` fails closed; so does a kept server whose `codex mcp get --json` does not report exactly the
    allowed tools as its `enabled_tools` (`list` does not report them), and anything but a clean answer: the run
    must not start with a server or a tool it cannot switch off."""
    run = run or run_with_watchdog
    wanted: dict[str, list[str]] = {}
    for rule in allowed or []:
        parsed = codex_mcp_rule(rule)
        if parsed is None:  # config.validate refuses these; a caller that skipped it is refused here
            raise RunnerError(f"codex: {rule!r} is not an exact MCP tool name (mcp__<server>__<tool>)")
        wanted.setdefault(parsed[0], [])
        if parsed[1] not in wanted[parsed[0]]:
            wanted[parsed[0]].append(parsed[1])
    servers = _mcp_listing(binary, list(MCP_SOURCES_OFF), env, cwd, run, "cannot list the MCP servers to disable")
    enabled = {str(s["name"]) for s in servers if s.get("enabled") is not False}
    keep = {server: sorted(tools) for server, tools in wanted.items() if server in enabled}
    missing = sorted(set(wanted) - set(keep))
    names = sorted(enabled - set(keep))
    for name in names:
        if not _MCP_NAME.fullmatch(name):  # a quoted key is not relied on: refuse rather than guess
            raise RunnerError(
                f"codex: the MCP server {name!r} cannot be disabled by name; "
                "rename it in ~/.codex/config.toml or remove it"
            )
    flags = mcp_off_flags(names, keep)
    after = _mcp_listing(binary, flags, env, cwd, run, "cannot disable the MCP servers")
    live = sorted(str(s["name"]) for s in after if s.get("enabled") is not False and s["name"] not in keep)
    if live:
        raise RunnerError(
            f"codex: the MCP servers {', '.join(live)} stay enabled whatever pr-duet overrides; "
            "disable them in ~/.codex/config.toml or the plugin that provides them"
        )
    for server, tools in keep.items():
        got = _mcp_query(binary, ["get", server], flags, env, cwd, run, f"cannot limit the MCP server {server}")
        on = got.get("enabled_tools") if isinstance(got, dict) else None
        if not isinstance(on, list) or sorted(map(str, on)) != tools:
            raise RunnerError(
                f"codex: the MCP server {server} does not take pr-duet's tool limit (enabled_tools {on!r}, "
                f"wanted {tools}); remove it from [codex] allowed_tools"
            )
    return CodexMcp(off=names, keep=keep, missing=missing)
