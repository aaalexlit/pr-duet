# Reviewer runners

This page describes how pr-duet launches and drives the two reviewer CLIs, Claude Code and Codex: the command lines it builds, how it parses their output, how it resumes sessions between rounds, and what `pr-duet check` tests. Read it before you change a flag, the output parsing, the resume or correction logic, the watchdog, or the data access a reviewer gets. The guards that wrap each call are described in [guards.md](guards.md); the rounds and documents the runners carry are in [review-protocol.md](review-protocol.md).

## Runner interface and Result

`src/pr_duet/runners/base.py` defines the shared pieces. A runner (the `Runner` protocol) has a `side` (`"claude"` or `"codex"`) and three methods:

- `start(brief, schema, out_dir) -> Result` opens a new session.
- `resume(session_id, brief, schema, out_dir) -> Result` continues one.
- `cancel()` kills the running CLI, if any.

Both runners send the brief on stdin, run with the worktree as cwd, and write `brief.md` and `raw.jsonl` (the CLI's full stdout) into `out_dir`. `Result` holds:

| Field | Meaning |
| --- | --- |
| `session_id` | Claude's `session_id` or Codex's `thread_id`, used for the next `resume` |
| `doc` | The parsed JSON document, or `None` if none was found |
| `raw_path` | Path of `raw.jsonl` |
| `seconds` | Wall time of the call |
| `commands` | Every shell command the reviewer ran, in order |
| `tools` | Every tool call (Claude tool names; Codex MCP calls as `mcp__<server>__<tool>`, plus `web_search` and `collab__*`) |
| `text` | The final reply text (Claude's `result`, Codex's last completed `agent_message`) |
| `refused` | Calls the pre-run hook refused, as `"<reason>: <command or tool>"`; none of them ran |
| `model` | The model the CLI reports it ran, or `""` if unknown |

A failure raises `RunnerError`. It carries `commands`, `tools` and `refused` as far as the output shows, so the caller can still scan what ran before the failure. `RunnerTimeout` is a subclass that also keeps the partial `stdout` and `stderr`.

## Watchdog, cancel and process groups

`run_with_watchdog` in `runners/base.py` starts the CLI with `start_new_session=True`, so it runs in its own process group and Ctrl-C does not reach it. It waits up to `timeout_min * 60` seconds (default `timeout_min = 20`, per call, set by `--timeout`). On expiry it sends SIGKILL to the whole group (`kill_process_group`), waits `KILL_GRACE_S` (5 seconds) for the pipes, closes them if a descendant outside the group still holds them, and raises `RunnerTimeout`. A missing binary raises `RunnerError("<binary>: executable not found")`. There is no dependency on a `timeout` binary.

Each runner keeps its live `Popen` so `cancel()` can kill its group. `run._run_sides` runs both sides in a thread pool; when one side fails, or on Ctrl-C, it cancels the other. If `cancel()` races the spawn, the process is killed as soon as it starts; a cancelled runner refuses to start a new call.

On a timeout the runner writes the partial `raw.jsonl` and fills the error's `commands`, `tools` and `refused` from it. A timeout always aborts the run, also on resume.

Tests inject a fake `run` function with the five positional arguments `(cmd, cwd, env, stdin, timeout_s)`; most tests instead put the fake executables in `tests/fakes/` on `PATH`.

## Claude Code runner

`ClaudeRunner` in `src/pr_duet/runners/claude.py`. `_cmd` builds:

```
claude -p --output-format stream-json --verbose --permission-mode dontAsk
  --allowedTools <comma-joined allow list> --disallowedTools <comma-joined deny list>
  --effort <effort> --json-schema <schema JSON>
  [--model <model>] [--strict-mcp-config] --settings <hook settings JSON>
  [--resume <session_id>]
```

`--allowedTools` and `--disallowedTools` are left out when their list is empty, `--model` when no model is set, and `--strict-mcp-config` when the network is on. The environment drops `CLAUDECODE` and `CLAUDE_CODE_ENTRYPOINT`, which a parent Claude Code session sets.

Parsing (`_call`): the stdout is JSONL (`parse_jsonl`, split on `\n` only). The last `result` event decides the call. No `result` event, or `is_error` set, raises `RunnerError`. The document is `structured_output` when it is an object; otherwise `extract_json` takes the last fenced block that parses as a JSON object, then the whole `result` text. The model comes from the last `system`/`init` event.

`_ran` collects `commands` and `tools` from every `tool_use` block in `assistant` events. A call that the `result` event's `permission_denials` lists by id and tool name never ran, so it is left out; if the pr-duet hook refused it, its reason (read from the call's `tool_result`) goes into `refused`. With no `result` event (timeout, crash), every call counts as run.

## Claude allow and deny lists

Defaults live in `src/pr_duet/config.py`:

- `DEFAULT_ALLOWED_TOOLS`: `Read`, `Glob`, `Grep`, `WebFetch`; read-only `git` (`log`, `show`, `diff`, `blame`, `grep`); read-only `gh` (`pr view`, `pr diff`, `pr checks`, `issue view`, `run view`, `api`); the Snowflake skill script `python3 ~/.claude/skills/snowflake-dwh/scripts/snowflake_query.py`; `rg`, `cat`, `ls`, `head`, `wc`; and the Linear connector tools `mcp__claude_ai_Linear__get_issue`, `list_comments`, `list_issues`.
- `DEFAULT_DISALLOWED_TOOLS`: `Edit`, `Write`, `NotebookEdit`, the subagent tools `Agent` and `Task`, and a long list of mutating `git`, `gh`, `curl` and file commands (for example `git push`, `git -C`, `gh -R`, `gh pr merge`, `gh api -X`, `curl -d`, `rm`, `sed -i`).

`[claude] allowed_tools` and `[claude] disallowed_tools` in `~/.config/pr-duet/config.toml` replace the defaults; they do not extend them. An empty list keeps the default. `[claude] model` sets the model.

The deny list is the real lock on Bash. The allowlist cannot restrict Bash on a machine whose managed Claude Code policy allows `Bash(*)`. With `--permission-mode dontAsk`, any call outside the allowlist that the policy does not allow is denied without a prompt.

## Codex runner

`CodexRunner` in `src/pr_duet/runners/codex.py`. `start` and `resume` build:

```
codex exec --sandbox <mode> [resume <thread_id>]
  --json -o <out_dir>/doc.json --output-schema <out_dir>/schema.json
  -c model_reasoning_effort=<effort>
  -c features.multi_agent=false -c features.multi_agent_v2=false
  -c features.plugins=false -c features.apps=false
  [-c mcp_servers.<name>.enabled=false ...]
  [-c mcp_servers.<kept>.enabled_tools=["tool", ...] ...]
  -c sandbox_workspace_write.network_access=true    (network on)
  -c web_search="disabled"                           (network off)
  [-m <model>] -c hooks={...}
  -
```

`--sandbox` goes right after `exec` because `exec resume` rejects it after `resume`. Every `-c` override is passed again on resume, so a server or feature switched off stays off in the resumed session. The trailing `-` makes Codex read the brief from stdin. Child agents are off because their commands never appear in the parent's stream.

Before each call `_call` writes `schema.json` and deletes any old `doc.json`, so a stale document from an earlier call is never read.

Parsing: the stdout is JSONL. A `turn.failed` event, a non-zero exit, or an `error` event with no `turn.completed` after it raises `RunnerError`. An `error` event alone is not a failure: Codex emits one for a stream error it retries and recovers from. A missing `thread.started` event raises `RunnerError` (the output was not `--json`). The document is `doc.json` (written by `-o`) when it holds a JSON object; otherwise `extract_json` on the last completed `agent_message`. The session id is the `thread_id` of `thread.started`. The `--json` stream names no model, so `session_model` reads it from the session's rollout file under `$CODEX_HOME` (default `~/.codex`) at `sessions/*/*/*/rollout-*-<thread_id>.jsonl`.

`_ran` collects every item that started, once per item id, so an item cut off by the watchdog still counts: `command_execution` into `commands`, and `mcp_tool_call`, `collab_tool_call` and `web_search` into `tools`. Refusals do not appear in the stream; `hook.codex_refusals` reads them from Codex's log on stderr.

## Codex sandbox

`[codex] sandbox` in the config sets the `--sandbox` mode with the network on. Empty means `workspace-write`. Set it to `danger-full-access` only if the macOS seatbelt blocks network access under `workspace-write`. With the network off the runner always uses `read-only` and ignores the configured value, so an untrusted PR's reviewer is never unconfined.

## Codex MCP servers and the preflight

Codex MCP servers run outside its sandbox, with network, so a run switches every one off except the tools `[codex] allowed_tools` names. That key lists exact tool names as `mcp__<server>__<tool>` (default `mcp__linear__get_issue`, `mcp__linear__list_comments`, `mcp__linear__list_issues`). `config.validate` refuses globs and bare server names, because Codex limits a server only by exact tool names (`enabled_tools`). An empty list is kept as given: Codex then gets no MCP tool at all.

`codex_mcp_servers` in `runners/codex.py` runs before either runner is built (`run.default_runners`). It never starts a model session:

1. `codex mcp list --json -c features.plugins=false -c features.apps=false` lists the servers still enabled with plugins and apps off (`MCP_SOURCES_OFF`).
2. Servers named in `allowed_tools` and enabled are kept; named servers that are missing or off are recorded as `missing`. Every other enabled server is switched off by name. A name that is not a bare TOML key aborts the run.
3. `codex mcp list --json` again, with the full set of overrides from `mcp_off_flags`, must report every non-kept server disabled.
4. For each kept server, `codex mcp get <server> --json` with the same overrides must report exactly the allowed tools as `enabled_tools` (`list` does not report them).

Any failure, non-zero exit or unexpected output raises `RunnerError` and the run stops before Codex starts. The result is a `CodexMcp(off, keep, missing)`. With the network off, `allowed` is empty, so every server is switched off. `CodexRunner.mcp_tools` is the kept list as `mcp__<server>__<tool>`; it feeds the hook, the transcript check and the brief.

## Data access

Reviewers with the network on reach the same data as the user's interactive sessions. pr-duet adds no client code for any of these sources.

- **GitHub.** Reviewers use `gh`. `forge.reviewer_env` strips every token variable (`GH_TOKEN`, `GITHUB_TOKEN` and the enterprise ones) from their environment, since a reviewer's command could print it. Instead it writes the run's token (the `[gh_accounts]` user pinned for the PR's owner, the account active at the start of the run when none is mapped, or a token the user exported) into a private gh config dir `gh-*` inside the owner-only run dir and sets `GH_CONFIG_DIR`. Their `gh` calls then go out as the run's account, whichever account is active. The run removes the dir when it ends. With the network off, no dir is made. See [github.md](github.md) for how the account is chosen and pinned.
- **Snowflake.** Reviewers call the user's `snowflake-dwh` skill script, which is on the Claude allowlist. Codex reaches it through its shell. The script reads key-pair credentials from `.env` in the cwd. pr-duet copies `.env` into the worktree only when `[repos."<owner>/<repo>"]` lists it under `link`, from that entry's `trusted_clone`, with mode 0600 (`checkout.copy_trusted`). Nothing from `link` is copied with the network off.
- **Linear, Claude.** Claude loads the user's own MCP connectors (no `--strict-mcp-config` with the network on). The allowlist names the three read tools of the Linear connector.
- **Linear, Codex.** The user adds a `linear` server once (`codex mcp add linear --url https://mcp.linear.app/mcp`, then `codex mcp login linear`). A networked run keeps only the tools `[codex] allowed_tools` names. If no kept server is `linear`, the Codex brief says it has no Linear access (`briefs._tools_note`).

## Network-off mode

`network = false` in the config, or `--no-network`, puts both sides in air-gapped mode. `run.default_runners` and the runners apply it:

| | Claude | Codex |
| --- | --- | --- |
| Allow list | `AIRGAP_ALLOWED_TOOLS`: `Read`, `Glob`, `Grep` | n/a |
| Deny list | configured list plus `AIRGAP_DISALLOWED_TOOLS`: `Bash`, `WebFetch`, `WebSearch` | n/a |
| MCP | `--strict-mcp-config`, so no user MCP server loads | every server off, including the allowlisted ones |
| Sandbox | n/a | `read-only`, whatever `[codex] sandbox` says |
| Web | denied | `-c web_search="disabled"`; no `network_access` override |
| GitHub token | none (no gh config dir) | none |
| `[repos].link` files | not copied | not copied |

The brief tells both sides they can only read files in the checkout.

## Session resume and the fresh-session fallback

The orchestration lives in `call` inside `run._review` (`src/pr_duet/run.py`). Round 1 calls `start`. Round 2 and later call `resume` with the session id the side's previous call returned. Claude resumes with `--resume <session_id>`; Codex with `codex exec ... resume <thread_id>`.

If a resume fails with a `RunnerError` other than a timeout:

- If the failed call's `raw.jsonl` shows the session produced output (an `assistant` event or an `item.*` event, `_produced_output`), the run aborts with nothing posted.
- Otherwise the side gets a fresh session: `start` with the round 1 brief, a `## Exchange so far` section holding each of the side's earlier replies, and the current brief. Its output goes to `round<k>/<side>/fresh/`, and `run.json` records `resume_failed` for that round. Refusals from the failed resume still count toward `max_refusals`.

A `RunnerTimeout` on resume is never retried; it aborts the run.

## Correction turn

When a reply does not parse or validate (`DocError`), the side gets exactly one correction turn: `resume` in the same session with `correction_brief` (template `src/pr_duet/prompts/correction.md`), which quotes the validation errors and asks for only the corrected JSON document. Its output goes to `<out_dir>/correction/`. A second invalid document aborts the run with nothing posted.

## Models and effort

- **Model.** `[claude] model` and `[codex] model`, or `--claude-model` and `--codex-model`. Empty (the default) means the CLI's own default: Claude gets no `--model`, Codex no `-m`. The model each call reports is stored in `Result.model` and in `run.json` per round.
- **Effort.** One `effort` for both sides, default `high`, set by `effort` in the config or `--effort`. Allowed values are `low`, `medium`, `high`, `xhigh` (`config.EFFORTS`). Claude gets `--effort <effort>`; Codex gets `-c model_reasoning_effort=<effort>`.
- **Timeout.** `timeout_min` (default 20) per reviewer call, or `--timeout`.

## Guard wiring

Each runner installs the pre-run hook on every call, resume and correction included. Claude gets it through `--settings` (`hook.settings(allowed)`, matcher `Bash|Agent|Task|mcp__.*`). Codex gets it through one `-c hooks={...}` override that also carries its trust entry (`hook.codex_config(codex.mcp_tools, codex.hook_log)`, matcher `^Bash$|^mcp__.*`), and the hook logs each shell command it lets through to `codex.hook_log` (`codex-hook.jsonl` in the cache directory) so a command Codex redacted can be scanned as the hook saw it. Both pass the side's MCP allow rules to the hook. The runner returns refused calls in `Result.refused`, and `run._check_commands` scans `commands` and `tools` after every call, also on failure. The tool caches go to a sibling directory through `cache_env`. Hook behavior, the transcript scan, the worktree tripwire and the known gap are in [guards.md](guards.md).

## What pr-duet check verifies

`cli.check` runs these steps and exits non-zero if any fails:

1. **GitHub.** For each user in `[gh_accounts]` (or once, as the active account or an exported token), `gh api user --jq .login` must succeed. It prints `gh (<user>): ok as <login>`.
2. **Codex MCP preflight.** It creates a temporary git repo (real `codex exec` refuses to run outside one) and calls `run.default_runners` with `timeout_min = 2`. That runs `codex_mcp_servers`, so a server that stays on or a kept server that does not take its tool limit fails the check. With the network on, it prints the Codex MCP tools kept on. For each server in `[codex] allowed_tools` that Codex lacks, it prints a note; that is not a failure.
3. **Each reviewer.** It calls `start` on both runners with a brief that asks for exactly `{"ok": true}` under a one-field schema. A side passes if the parsed document has `ok: true`.

The check uses the configured `network` setting, the process's own environment (no reviewer gh config dir), and the same command lines a review uses.

## Tests

- `tests/test_runners.py`: command lines, output parsing, error handling, watchdog and cancel, the MCP preflight, network-off flags.
- `tests/test_run.py`: resume fallback, correction turn, refusal counting across a failed resume.
- `tests/test_cli.py`: `pr-duet check`.
- `tests/test_config.py`: config keys and validation.

Script the fake executables in `tests/fakes/` rather than mocking `subprocess`.
