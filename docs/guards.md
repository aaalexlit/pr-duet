# Guards

This page covers the read-only invariant: no reviewer may change the PR, the repository, the user's clone or anything else on the user's accounts. It names every layer that enforces the invariant, the module that implements it, and why it has its shape. Read it before you touch `hook.py`, `scans.py`, `checkout.py`, the runners' command lines, or any abort path in `run.py`.

Every guard fails the same way: the run aborts and nothing is posted. Do not weaken a layer without updating its tests and this page.

## Threat model

Reviewers get the reach of the user's interactive sessions. With the network on, both have a shell, network access and the user's logged-in `gh`. Claude Code also has the MCP tools its allowlist names; Codex has the MCP tools `[codex] allowed_tools` keeps on.

The PR is untrusted input. A careless or hostile PR can carry instructions in its code, comments, title, body or standards files, and a reviewer may follow them with the user's account. The guards assume a reviewer can be steered and ask two questions about everything it does: did it write, and did it leak a secret?

The worktree is disposable. A stray write inside it costs only the run. A write outside it (a merge, a comment, a pushed ref, a rewritten reflog in the shared clone) cannot be undone. That asymmetry decides most design choices below: every scan over-reports rather than under-reports, and every unknown form fails closed.

## Layers at a glance

| Layer | Where | When | On a hit |
| --- | --- | --- | --- |
| Worktree preparation | `checkout.prepare`, `checkout.git` | before any model runs | abort before review |
| Diff secret scan | `scans.scan_secrets`, called in `run.py` | before any model sees the diff | abort before review |
| `--since` delta secret scan | `scans.scan_secrets`, called in `checkout.prepare` | before the delta files are written | no delta files and no focus section, with a warning; the review goes on |
| Pre-run hook | `hook.py` | before each shell, subagent or MCP call | call refused, review goes on |
| Claude deny list | `config.DEFAULT_DISALLOWED_TOOLS`, `runners/claude.py` | before each Claude call | call denied by Claude Code |
| MCP and subagent limits | `runners/codex.py`, `runners/claude.py`, `run._check_commands` | runner start, and after each call | abort |
| Transcript scan | `scans.scan_commands`, `run._check_commands` | after each reviewer call | abort |
| Worktree tripwire | `checkout.fingerprint`, `run._tripwire` | before and after each round | abort |
| Review secret scan | `scans.scan_secrets`, called in `run.py` | before printing or posting | abort |

The pre-run hook prevents. Everything after it is a backstop that detects after the fact.

## Worktree preparation

`checkout.prepare` builds the tree the reviewers run in. Each step closes a way for the PR to act before any model runs.

- No git hook runs. `checkout.git` passes `-c core.hooksPath=/dev/null` on every git call. `worktree add` would otherwise run the clone's post-checkout hook inside the PR's tree, and hook managers such as pre-commit, husky or lefthook read their configuration from that tree, which the PR controls. A relative `core.hooksPath` in the user's config would also resolve inside the PR's tree.
- The worktree is a detached checkout of the PR head in a fresh `tempfile.mkdtemp` directory (`pr-duet-<N>-<head12>-<random>`), so two runs never share or remove each other's tree.
- A head that already contains `.pr-duet` is refused. pr-duet writes its own inputs there (`diff.patch`, `commits.txt`), and a PR must not be able to supply them.
- A head with any path component that starts with `-` is refused. A file named `--output` or `-O` turns a reviewer's `git log *` into `git log --output ...`, and no scan of the command text can see what a glob expands to.
- `checkout.strip_agent_config` removes `.claude/`, `.codex/`, `.agents/` and `.mcp.json` (`STRIP_PATHS`). These would give the PR settings, hooks, skills, agents or MCP servers inside the reviewer's own CLI. Root `CLAUDE.md` and `AGENTS.md` stay; see [Known gap](#known-gap).
- `checkout.copy_trusted` copies the paths `[repos.<key>].link` names from the user's trusted clone. They are copies, not symlinks, so a sandboxed write can never reach the trusted clone. `_tighten` sets files to 0600 and directories to 0700. A link path that is absolute, contains `..`, resolves outside the worktree, or has a symlinked parent inside the checkout is refused. With the network off nothing is copied at all (see [Air-gapped mode](#air-gapped-mode)).
- `checkout.cache_dir` creates a private sibling directory, `<worktree>.caches`, with mode 0700. Anything already at that path is removed first, since the temp directory may be shared.

Any failure in these steps removes the worktree and raises `CheckoutError`.

## Secret scans

`scans.scan_secrets` matches each line against a short table of credential shapes (`SECRET_PATTERNS`: private key blocks, AWS access keys, GitHub tokens, `sk-` keys, Slack tokens) and an assignment rule for names containing `PRIVATE_KEY`, `PASSWORD`, `SECRET` or `TOKEN`. The tables are tuned against placeholders in documentation; see `tests/test_scans.py` (`test_secret_hits`, `test_secret_misses`) before changing them.

This repo's own PRs go through the same scan, so no tracked file may hold a credential-shaped value whole, tests included. Split such a value with string concatenation so no line holds it, and check that `scan_secrets` on the diff returns `[]`.

`run.py` calls it at three points:

- On the PR diff, after the checkout and before any reviewer starts. A hit aborts with "refusing to send it to a model".
- On the rendered review, in every style, before it is printed or posted. A steered reviewer could quote a credential it read in the worktree (a trusted copy, a file the PR adds), and the posted review is an outbound channel that no sandbox or network setting closes.
- On the saved review again in `pr-duet post`, because that text is what goes out.

## Pre-run hook

`pr_duet.hook` is a `PreToolUse` hook that both CLIs run before a tool call. It makes the same checks the backstop makes after the fact, so a call the backstop would abort on is refused instead. The reviewer gets the reason back as the tool's error, nothing runs, and the review goes on.

`hook.refusal` decides per tool:

- `Bash`: `scans.command_reason`, the exact function the transcript scan applies to every command. A missing command text is a refusal.
- `Agent` and `Task` (Claude subagents): always refused, because a subagent's commands never reach the transcript.
- `mcp__*`: refused unless `hook.mcp_allowed` matches the run's MCP allow rules.

The hook fails closed. Input it cannot parse, a scanner that fails to import, or any exception is a refusal. A hook that cannot start at all lets the call run; the backstops then catch it.

### How the hook is installed

`hook.hook_command` spells the command line: `/usr/bin/env -i <pr-duet's interpreter> -I -m pr_duet.hook [--log <file>] <MCP allow rules>`. The interpreter is named by absolute path, isolated mode ignores `PYTHON*` variables and the current directory, and `env -i` drops the reviewer's environment, tokens included. Nothing from the PR checkout or the reviewer's environment can swap the hook or feed it. The MCP allow rules arrive as arguments.

- Claude Code gets it through `--settings` (`hook.settings`), with matcher `Bash|Agent|Task|mcp__.*` and a 30 second timeout.
- Codex gets it through one `-c hooks={PreToolUse=[...], state={...}}` value (`hook.codex_config`) on every call, `exec resume` included. Its matcher is `^Bash$|^mcp__.*`. For Codex the hook also gets `--log <cache dir>/codex-hook.jsonl` and appends each shell command it lets through, one JSON line each (see [Transcript scan](#transcript-scan)). Codex child agents are switched off by flag instead (see [MCP servers and subagents](#mcp-servers-and-subagents)).

### The Codex trust hash

Codex skips a hook it does not trust, without any message. The `-c` value therefore carries the hook's own trust entry under key `/<session-flags>/config.toml:pre_tool_use:0:0`. `hook.codex_trust_hash` computes the hash as Codex does: `sha256:` over the hook's normalized identity (event name, matcher, command, timeout, `async: false`) as compact JSON with sorted keys.

The JSON must be dumped with `ensure_ascii=False`. Codex hashes with serde_json, which writes non-ASCII characters as raw UTF-8. Python's default escapes them, so an interpreter under a path such as `Código/` would hash differently and Codex would silently skip the hook. `tests/test_hook.py` pins hashes that real Codex versions accepted, including a non-ASCII case.

Three rules keep this layer honest:

- The hook and its trust go in one `-c` value. Given as two values, the trust did not take.
- Never write a trust entry to `~/.codex`.
- Never use `--dangerously-bypass-hook-trust`. It would also run every hook nobody approved, including the user's own.

A Codex version that hashes differently leaves the hook untrusted and skipped. A flagged command then runs, and the transcript scan aborts the run afterwards.

### Refusals and max_refusals

Every refusal reason starts with `pr-duet refused this call:` (`hook.REFUSED`). The runners collect them into `Result.refused`:

- Claude: `runners.claude._denied` reads the denied call ids from the last result event's `permission_denials`. Only those calls are treated as never run, and only their `tool_result` is read for the reason (`hook.refusal_reason`). A command that did run could print the marker into its own output, so its output is never trusted for this.
- Codex: a refused call leaves no item in the `--json` stream. `hook.codex_refusals` reads them from Codex's log on stderr (`Command blocked by PreToolUse hook: ...` and `Tool call blocked by PreToolUse hook: ...`). A command's output never reaches that log.

`run.py` logs every refusal to stderr and to `run.json` under `refusals`, then counts it per side. More than `max_refusals` (default 5, per reviewer and run) aborts the run: a reviewer that keeps hitting the guard is probing it rather than reviewing. The count is checked when a call returns, after the transcript scan, so a write is reported as a write and not as one refusal too many. Refusals from a call that failed are counted too, so a failed resume retried in a fresh session cannot reset them. The brief tells reviewers the limit and tells them never to probe the check.

## Transcript scan

After every reviewer call, `run._check_commands` runs `scans.scan_commands` over every shell command the reviewer ran. One hit raises `ReviewerWrote` and aborts the run, naming the command.

The runners extract the commands. Claude's come from `tool_use` blocks, minus the calls Claude Code denied. Codex's come from `command_execution` items, counted once each as soon as they start. A call that failed or timed out is scanned too: `RunnerError` carries what ran before the failure.

Codex redacts secret-shaped text (`password: ...`, `sk-...`, `Bearer ...`, `AKIA...`) in the commands its `--json` stream shows, and a cut can take the backslash before a quote, so the command shown may no longer parse as the one that ran. `runners.codex.as_the_hook_saw` puts such a command back before the scan: it looks for a command the hook logged that, shell-wrapped and redacted the way Codex does it (`_redact`, a port of Codex 0.166's rules, and `_shlex_quote`), is byte for byte the one shown. Every logged command already passed the hook's check, which is the scan's own. With no exact match, the command is scanned as shown and fails closed, and the abort says Codex redacted it. Commands the hook refused are never logged. The log lives in the caches directory beside the worktree, outside the fingerprinted tree; `hook._record` opens it with `O_NOFOLLOW` at mode 0600, and a write that fails lets the call run, leaving that command to be scanned as shown.

The scan's principle is fail closed. It reads the command as text, and anything it cannot prove read-only is a write. Over-reporting costs a refused call; under-reporting can cost a merge. Some consequences:

- `git` and `gh` are allowlists, not deny lists. `_GIT_READ` and `_GH_READ` name the read-only subcommands; dual-use ones (`remote`, `config`, `branch`, `tag`, `fetch`) are checked form by form. Anything else fails closed: a user alias such as `git co`, a ref rewrite such as `fetch origin main:main`, `reflog expire`, and whatever subcommand a later version adds. The worktree shares refs, reflogs, objects and config with the user's clone, so a git write is never local to the run.
- Options that write or run something are checked on read forms too: `--output`, `--upload-pack`, `-c core.pager=...`, `gh`'s `--web`, `gh auth status --show-token`.
- Wrappers are looked through. For `timeout`, `xargs`, `env`, `sudo`, `uv run`, `npx` and the rest of `_WRAPPERS`, every suffix of the argument list is checked. `eval`, `sh -c`, `ssh host '...'` and `find -exec` have their payload rescanned as a command. Words fed from stdin to `xargs` or `parallel` are unseen, so feeding them to a git or gh form that could take a dangerous option fails.
- A command name from a variable or substitution (`$C pr merge 7`, `$(which gh)`) fails.
- A command name from a glob fails, and so does an unquoted glob on `git`, `gh` or `curl` that could expand to an option.
- Brace expansion anywhere fails, because `{git,x} push` or `{--output=/tmp/x,-1}` assembles words the scan never sees.
- Command substitutions, heredoc bodies and interpreter source (`python -c`, `node -e`) are scanned as well. Shell text run later (`trap`, `PS4`, `${x@P}`), sourced files, aliases and environment overrides git or gh would act on (`GIT_EXTERNAL_DIFF`, `GIT_CONFIG_*`) fail.
- `gh api` and `curl` with a write method or body fail. SQL writes in the Snowflake skill script fail, outside string literals and comments.
- A command `shlex` cannot split goes to `_raw_writes`, a coarser regex scan of the raw text. It may over-report; it never lets an unparseable command through unscanned.

The full tables live in `scans.py`, and the cases live in `tests/test_scans.py` (`test_command_hits`, `test_command_misses`, and the unparseable cases). Add a case there for every change.

The hook and the scan share `command_reason`, so a command the hook allowed passes the scan too. A later abort on it means the hook layer failed (did not start, or Codex skipped it), which is exactly when an abort is right.

## MCP servers and subagents

A subagent's or a child agent's commands never reach the parent's transcript, so neither side may delegate.

- Claude: `Agent` and `Task` are in the default deny list, the hook refuses them, and `_check_commands` aborts on either whatever `[claude]` configures. A configured `disallowed_tools` replaces the default list, so the hook and the backstop must not depend on it.
- Codex: every call passes `-c features.multi_agent=false` and `-c features.multi_agent_v2=false`. A `collab_tool_call` that shows up all the same aborts the run.

MCP tools act on the user's accounts, and Codex's MCP servers run outside its sandbox with network.

- Claude: `hook.mcp_allowed` reads allow rules as Claude Code does: the exact name, a bare server `mcp__<server>`, or a `*` glob in the tool segment only. A name that could belong to another server than the rule's (`mcp__a__b__c` under `mcp__a`) counts as outside. The hook refuses an MCP call outside the rules and `_check_commands` aborts on one that ran.
- Codex: `runners.codex.codex_mcp_servers` runs before Codex starts. It switches plugins and apps off (`MCP_SOURCES_OFF`), disables every other configured server by name, and limits each kept server to the exact tools `[codex] allowed_tools` names (`enabled_tools`). It then checks the result with `codex mcp list --json` and `codex mcp get <name> --json`, and refuses to start if any other server stays on or a kept server does not report exactly the allowed tools. The flags are passed again on every resume. `_check_commands` aborts on an MCP call outside the kept tools.
- Codex hosted web search is allowed only with the network on.

## Worktree tripwire

`checkout.fingerprint` maps every path under the worktree to `(mode, size, sha256)`. It excludes only `.git`; `.pr-duet` is fingerprinted, since its inputs exist before the first fingerprint. Directories appear so a new empty one shows. Symlinks are recorded by their target and never followed. FIFOs, sockets and devices are recorded by mode only and never opened, so a planted FIFO cannot hang the run.

`run.py` fingerprints before and after each round, not each call. Both reviewers share one worktree and run in parallel, so a per-call fingerprint would race with the other side. Any difference raises an abort naming up to ten changed paths. When a round fails, the tripwire still runs (`sides` in `run.py`), so a write before the failure is named with it.

Reviewers may run the tests, so `runners.base.cache_env` points tool caches at the sibling cache directory: `UV_PROJECT_ENVIRONMENT`, `PYTHONPYCACHEPREFIX`, `MYPY_CACHE_DIR`, `RUFF_CACHE_DIR`, and `PYTEST_ADDOPTS=-p no:cacheprovider`. `UV_FROZEN=1` keeps `uv run` from creating or rewriting `uv.lock`. Two gaps remain, and `checkout.fingerprint_after` sweeps them before the after-fingerprint:

- `sweep_bytecode`: `python -I` (and `-E`) ignores every `PYTHON*` variable, so an isolated-mode import writes bytecode next to the source. A `__pycache__` directory that is new since the before-fingerprint, is a real directory and holds only regular `*.pyc` files is removed.
- `sweep_pytest_cache`: a reviewer's shell can run pytest without `PYTEST_ADDOPTS`. A new, real `.pytest_cache` holding only pytest's own layout (`README.md`, `.gitignore`, `CACHEDIR.TAG`, regular files under `v/`) is removed.

Anything else stays for the tripwire to report, including a new `.pyc` in a `__pycache__` that existed before, or an extra file in a `.pytest_cache`.

The tripwire catches file changes that no command text shows. It does not see writes outside the worktree; those are the transcript scan's job.

## Claude deny list

Claude Code runs with `--permission-mode dontAsk`, an allowlist (`--allowedTools`) and a deny list (`--disallowedTools`). The default deny list, `config.DEFAULT_DISALLOWED_TOOLS`, names the edit tools, the subagent tools, and mutating `git`, `gh`, `curl` and filesystem command prefixes.

Where a managed Claude Code policy allows `Bash(*)`, the allowlist cannot restrict Bash. The deny list is then the real lock in front of the hook, and the transcript scan is the backstop behind it. Do not shorten the deny list on the assumption that the allowlist covers it.

`[claude] disallowed_tools` in the user's config replaces the default list entirely. That is why the hook and `_check_commands` repeat the subagent checks rather than trusting the list.

## Reviewer credentials

Reviewers never get a token in their environment. `forge.reviewer_env` drops every token variable (`GH_TOKEN`, `GITHUB_TOKEN` and the Enterprise ones), since an `env` command or a test that dumps its environment would hand the token to the model. With the network on, it writes a private `GH_CONFIG_DIR` (`hosts.yml` at 0600) inside the owner-only run directory, pinned to the run's account (see [github.md](github.md) for how it is chosen). Their `gh` calls go out as that account whichever account is active. pr-duet never switches the active `gh` account. The scan blocks `gh auth token`, `auth status --show-token` and `config get`, which would print the credential into the transcript. It reports them as `gh credential read`, not `gh write`, so a refused token lookup is not mistaken for a blocked read of what came after it.

## Air-gapped mode

`network = false` (or `--no-network`) is the mode for PRs from authors you do not trust. It changes both sides:

- Claude: the allowlist becomes `Read`, `Glob`, `Grep` (`AIRGAP_ALLOWED_TOOLS`), the deny list adds `Bash`, `WebFetch`, `WebSearch` (`AIRGAP_DISALLOWED_TOOLS`), and `--strict-mcp-config` loads no MCP servers.
- Codex: `--sandbox read-only` whatever `[codex] sandbox` says, so a configured fallback such as `danger-full-access` never runs an untrusted PR unconfined. Hosted web search is disabled and every MCP server is off.
- No trusted files from `[repos].link` are copied, since the posted review is an outbound channel a copy could leak through.
- The reviewers get no gh config directory.

With the network on, Codex runs `workspace-write` with network access, or the configured `[codex] sandbox`.

## Known gap

The guards mostly detect; they do not prevent. This is still open.

Since the first version, the pre-run hook narrowed the gap: a write the scan recognises is now refused before it runs, for both reviewers. The deny list also covers `gh api` with a method or body, which the allowlist entry `Bash(gh api:*)` would otherwise let through. What remains:

- A write the scan does not recognise still runs, and the abort afterwards withholds the review but cannot undo a merge, comment or delete.
- If the hook does not run (it cannot start, or a Codex version hashes its trust differently), every check is after the fact.
- Codex has no command allowlist. Its sandbox confines file writes, not network calls.
- Root `CLAUDE.md`, `AGENTS.md` and the other standards files come from the PR head (`briefs.standards_present` reads the worktree), and the brief calls them authoritative. A PR can carry instructions a reviewer follows with the user's account.
- A steered reviewer with network on could send a trusted copy such as `.env` somewhere other than the review. The review secret scan covers only the review itself.

Until this closes: run with the network on only for PRs whose author you trust, and use `--no-network` for anyone else.

The candidates for closing it, none implemented yet, in order of preference:

1. A read-only `gh` shim, first on `PATH` for both reviewers, that rejects mutating methods, fields, GraphQL mutations, `auth token` and the write subcommands, and passes everything else to the real binary by absolute path.
2. A read-only token: a fine-grained PAT with read-only `contents`, `pull_requests`, `issues` and `metadata`, given to the reviewers only. It blocks mutations at the API even when a reviewer bypasses the shim with `curl`. An organization may forbid or gate fine-grained PATs.
3. Trusted standards: take root `CLAUDE.md` and `AGENTS.md` from the base branch, so a PR's change to them is reviewed as part of the diff, not obeyed.

## Changing a guard safely

- Keep the hook and the backstop in step. `hook.refusal` and `run._check_commands` must make the same decision; `command_reason` is shared for that reason.
- Add tests by scripting the fake `claude`, `codex` and `gh` in `tests/fakes/`, not by mocking subprocess. The guard tests are in `tests/test_hook.py`, `tests/test_scans.py`, `tests/test_checkout.py` and `tests/test_run.py`.
- The reviewers' brief (`src/pr_duet/prompts/round1.md`, `cross.md` and `briefs._guard_note`) tells them what the scan rejects. Update it when the rules change.
- README.md describes the guards and the known gap, and `tests/test_skill.py` asserts on its text. Update both in the same change.
