"""Secret scan of the diff and mutating-command scan of reviewer transcripts (docs/guards.md)."""

from __future__ import annotations

import re
import shlex
from typing import Callable

_ASSIGN = re.compile(r"(?i)\w*(?:PRIVATE_KEY|PASSWORD|SECRET|TOKEN)\w*\s*[=:]\s*['\"]?([A-Za-z0-9+/=_\-]{16,})['\"]?")

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private key", re.compile(r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY(?: BLOCK)?-----")),
    ("aws access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    # personal (ghp_), OAuth (gho_, what `gh auth login` stores), user-to-server, server-to-server, refresh
    ("github token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})")),
    ("api key", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}")),
    # real tokens run 40+ characters after the prefix (`xoxb-<id>-<id>-<24 chars>`); a shorter one is a
    # documentation placeholder such as `xoxb-111-222-abc`
    ("slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{30,}")),
]


def scan_secrets(text: str) -> list[str]:
    hits: list[str] = []
    for n, line in enumerate(text.splitlines(), start=1):
        for name, pattern in SECRET_PATTERNS:
            if pattern.search(line):
                hits.append(f"line {n}: {name}")
                break
        else:
            m = _ASSIGN.search(line)
            if m and re.search(r"\d", m.group(1)):
                hits.append(f"line {n}: assignment")
    return hits


# git: an allowlist of subcommands that only read. The worktree shares refs, reflogs, the object store and the
# config with the user's clone, so anything else fails closed: a write the old deny list never named
# (`fetch origin main:main` moves a branch, `reflog expire` plus `gc --prune=now` drops the user's unreachable
# commits, `maintenance start` registers a scheduler job, `credential fill` prints a secret), a user alias
# (`git co`, `git pushf`) and whatever a later git adds. The dual-use subcommands (remote, config, reflog ...)
# are checked form by form in _GIT_READ_FORMS; `fetch` by its arguments in _git_fetch_writes.
_GIT_READ = {
    "log",
    "show",
    "diff",
    "status",
    "blame",
    "annotate",
    "grep",
    "ls-files",
    "ls-tree",
    "cat-file",
    "rev-parse",
    "rev-list",
    "describe",
    "shortlog",
    "name-rev",
    "merge-base",
    "show-ref",
    "for-each-ref",
    "ls-remote",
    "var",
    "version",
    "help",
    "whatchanged",
    "count-objects",
    "check-ignore",
    "check-attr",
    "check-ref-format",
    "check-mailmap",
    "diff-tree",
    "diff-index",
    "diff-files",
    "range-diff",
    "cherry",
    "show-branch",
    "verify-commit",
    "verify-tag",
    "patch-id",
    "stripspace",
    "column",
    "get-tar-commit-id",
}
# Options that make a read subcommand run a program or write a file, so the form fails closed on them: an
# upload-pack of ls-remote, grep's pager (`-O`, alone or in a cluster, with or without a value), the browser of
# help, and `--output`, which every subcommand on git's log or diff machinery takes and which truncates the file
# before anything is printed: the diff family, but also rev-list, shortlog, blame, annotate, reflog and stash.


def _long_opt(name: str) -> str:
    """`--name` in every spelling git's option parser takes: any unambiguous prefix (`--outp` is `--output`),
    bare or with `=value`. A prefix that is ambiguous makes git stop with an error, so denying it costs nothing."""
    return r"--(?:" + "|".join(re.escape(name[:i]) for i in range(len(name), 0, -1)) + r")(?=$|=|\s)"


_GIT_READ_DENY_OPTS = {
    "ls-remote": re.compile(r"^(?:-[a-zA-Z]*u|" + _long_opt("upload-pack") + r")"),
    "grep": re.compile(r"^(?:-[a-zA-Z]*O|" + _long_opt("open-files-in-pager") + r")"),
    "help": re.compile(r"^(?:-[a-zA-Z]*w|" + _long_opt("web") + r")"),
    **{
        s: re.compile(r"^" + _long_opt("output"))
        for s in (
            "log",
            "show",
            "diff",
            "diff-tree",
            "diff-index",
            "diff-files",
            "whatchanged",
            "range-diff",
            "rev-list",
            "shortlog",
            "blame",
            "annotate",
            "reflog",
            "stash",
        )
    },
}
# `-c key=value` and `--config-env=key=VAR` override the clone's config for one command. Only keys that shape the
# output pass; a key that names a program (core.pager beyond cat/less/more, diff.external, a textconv, an ssh or
# credential helper), a refspec or URL (remote.*, fetch.*, url.*), an alias or an include fails closed, and so
# does any key these prefixes never knew. --exec-path=<dir> would run that directory's git-<sub> programs.
_GIT_CONFIG_READ_PREFIXES = (
    "color.",
    "log.",
    "format.",
    "status.",
    "grep.",
    "blame.",
    "user.",
    "i18n.",
    "advice.",
    "column.",
    "pretty.",
    "diff.",
    "versionsort.",
    "core.quotepath",
    "core.abbrev",
    "core.autocrlf",
    "core.eol",
    "core.safecrlf",
    "core.precomposeunicode",
    "core.ignorecase",
)
# the whole pager value, which git hands to a shell: one of these programs with letter flags at most
_GIT_PAGER_VALUE = re.compile(r"^(?:|true|false|(?:cat|less|more)(?: -[A-Za-z]+)*)$")


def _git_config_override_writes(kv: str) -> bool:
    key, _, value = kv.partition("=")
    key = key.lower()
    if key == "core.pager" or key.startswith("pager."):
        return not _GIT_PAGER_VALUE.match(value.strip())
    if key.startswith("diff.") and (
        key == "diff.external" or key.endswith((".command", ".textconv", ".cachetextconv"))
    ):
        return True
    return not key.startswith(_GIT_CONFIG_READ_PREFIXES)


def _git_read_opts_deny(sub: str, rest: list[str]) -> bool:
    """Every word is checked, `--` included and beyond: an option taking a value (`--format --`) can eat the
    end-of-options marker, so a path spelled like a denied option is over-reported rather than trusted. So is
    an unquoted glob that can expand to one (`git log *` beside a file named `--output=x`)."""
    deny = _GIT_READ_DENY_OPTS.get(sub)
    return deny is not None and any(deny.match(a) or _glob_option(a) for a in rest)


# gh: an allowlist of read-only forms, group by group. Any other subcommand, alias (`co` is `pr checkout`) or
# group fails closed, so a write the tables never listed (`pr update-branch`, `issue develop`, `project
# item-add`, `repo set-default`, whatever a later gh adds) cannot pass as unknown.
# Blocked on purpose: `auth token` and `auth status --show-token`/`-t` print a credential into the transcript
# (reported as "gh credential read", not "gh write"),
# `config get` can print oauth_token, `release download`, `run download` and `repo clone` write files outside
# the tripwire's reach, `browse` opens the host's browser.
_GH_READ = {
    "pr": {"view", "list", "diff", "checks", "status"},
    "issue": {"view", "list", "status"},
    "repo": {"view", "list"},
    "run": {"view", "list", "watch"},
    "cache": {"list"},
    "project": {"view", "list", "field-list", "item-list"},
    "codespace": {"view", "list", "logs"},
    "org": {"list"},
    "ruleset": {"view", "list", "check"},
    "search": {"code", "commits", "issues", "prs", "repos"},
    "auth": {"status"},
    "config": {"list"},
    "alias": {"list"},
    "extension": {"list", "browse", "search"},
    "label": {"list"},
    "secret": {"list"},
    "variable": {"list", "get"},
    "release": {"list", "view"},
    "workflow": {"list", "view"},
    "gist": {"list", "view"},
    "ssh-key": {"list"},
    "gpg-key": {"list"},
}
# read-only third words under a subgroup (`gh repo license view mit`)
_GH_READ_NESTED = {
    ("repo", "autolink"): {"list", "view"},
    ("repo", "deploy-key"): {"list"},
    ("repo", "gitignore"): {"list", "view"},
    ("repo", "license"): {"list", "view"},
}
# top-level commands that take only options and filters
_GH_READ_ANY = {"status", "help", "completion", "version"}
# Groups whose forms can print a credential, write or open the host's browser by option (`auth status -t`,
# `config get oauth_token`, `release download`, `pr view --web`): a word from stdin anywhere in them is a write.
# The other groups fix the form by their first two words, so only those two positions matter there.
_GH_FED_ANYWHERE = {
    "release",
    "workflow",
    "secret",
    "variable",
    "auth",
    "label",
    "gist",
    "ssh-key",
    "gpg-key",
    "extension",
    "alias",
    "config",
    "pr",
    "issue",
    "repo",
    "run",
    "project",
    "codespace",
    "ruleset",
    "search",
}
# `-w`/`--web` on a read form (`pr view`, `repo view`, `issue list`, `search code`, ...) opens the host's browser,
# as `browse` does. pflag takes no prefix of a long option, but a short one may sit in a cluster (`-dw` is
# --draft --web). On `run list` alone, `-w` is --workflow.
_GH_WEB_LONG = re.compile(r"^--web(?:$|=)")
_GH_WEB_SHORT = re.compile(r"^-[a-zA-Z]*w")
_GH_SHORT_W_NOT_WEB = {("run", "list")}


def _gh_opens_browser(group: str, sub: str, rest: list[str]) -> bool:
    """Every word is checked, as git's denied options are: a value spelled like `-w` (`--search -wip`) is
    over-reported rather than trusted, and so is `--web` on a form that never had it, or an unquoted glob that
    can expand to it (`gh pr view 7 *` beside a file named `--web`)."""
    short = (group, sub) not in _GH_SHORT_W_NOT_WEB
    return any(_GH_WEB_LONG.match(a) or (short and _GH_WEB_SHORT.match(a)) or _glob_option(a) for a in rest)


def _gh_auth_status_reads(rest: list[str]) -> bool:
    """`gh auth status` passes only with an explicit allowlist of arguments: -a/--active and -h/--hostname with
    its value. Anything else (notably -t/--show-token in any spelling or cluster) fails closed."""
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-a", "--active") or a.startswith("--hostname="):
            i += 1
        elif a in ("-h", "--hostname") and i + 1 < len(rest) and not rest[i + 1].startswith("-"):
            i += 2
        else:
            return False
    return True


_SQL_WRITE = re.compile(
    r"(?i)\b(?:INSERT|UPDATE|DELETE|MERGE|CREATE|ALTER|DROP|GRANT|REVOKE|TRUNCATE|COPY\s+INTO|PUT|REMOVE)\b"
)
# String literals ('' escapes, $$ dollar quotes), quoted identifiers and comments (--, //, /* */), matched in
# one left-to-right pass so a quote inside a comment or a comment marker inside a string is data. An
# unterminated literal or comment matches nothing and stays in the text, where its keywords fail closed.
_SQL_NOISE = re.compile(r"'(?:[^']|'')*'|\$\$.*?\$\$|\"(?:[^\"]|\"\")*\"|--[^\n]*|//[^\n]*|/\*.*?\*/", re.DOTALL)


def _sql_code(sql: str) -> str:
    """The SQL with its literals and comments blanked: only statement tokens are left for the keyword scan."""
    return _SQL_NOISE.sub(" ", sql)


_CURL_BODY = {
    "-d",
    "--data",
    "--data-raw",
    "--data-binary",
    "--data-urlencode",
    "-F",
    "--form",
    "-T",
    "--upload-file",
    "--json",
    "--data-ascii",
}
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# Shell texts the shell runs later, which the parsed scan never sees as commands: PS4 is expanded, command
# substitutions included, before every command `set -x` traces (bare, in front of a command, exported, declared
# or local; `+=` appends), and so is a variable read as a prompt with bash's `${x@P}`.
_PS4_ASSIGN = re.compile(r"^PS4\+?=")
_PS4_RAW = re.compile(r"(?:^|[\s;&|(])PS4\+?=")
_PROMPT_EXPANSION = re.compile(r"\$\{[^}]*@P\}")
# Environment assignments in front of git or gh (`GIT_PAGER=x git log`, `env GH_BROWSER=x gh pr view 1`), and
# exports of the variables they read. Only variables that shape the output pass, plus a cat/less/more pager and
# a trace to stderr. Everything else fails closed: a program git or gh would run (GIT_EXTERNAL_DIFF,
# GIT_SSH_COMMAND, GH_BROWSER, LESSOPEN, a PATH entry that shadows git itself), a config override
# (GIT_CONFIG_PARAMETERS and GIT_CONFIG_{COUNT,KEY_n,VALUE_n} carry any key, and `fetch.prune` deletes refs on a
# plain fetch), another config file or directory (GIT_CONFIG_GLOBAL, GH_CONFIG_DIR, HOME, XDG_CONFIG_HOME), a
# trace written to a path. An assignment on any other program is that program's business.
_ENV_READ = {
    "LANG",
    "LANGUAGE",
    "TZ",
    "TERM",
    "COLUMNS",
    "LINES",
    "NO_COLOR",
    "CLICOLOR",
    "CLICOLOR_FORCE",
    "FORCE_COLOR",
    "GIT_OPTIONAL_LOCKS",
    "GIT_TERMINAL_PROMPT",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_LITERAL_PATHSPECS",
    "GIT_GLOB_PATHSPECS",
    "GIT_NOGLOB_PATHSPECS",
    "GIT_ICASE_PATHSPECS",
    "GIT_FLUSH",
    "GIT_ADVICE",
    "GIT_NO_REPLACE_OBJECTS",
    "GH_NO_UPDATE_NOTIFIER",
    "GH_PROMPT_DISABLED",
    "GH_FORCE_TTY",
    "GH_DEBUG",
    "GH_REPO",
    "GH_HOST",
    "GLAMOUR_STYLE",
}
_ENV_PAGER = {"PAGER", "GIT_PAGER", "GH_PAGER"}
_ENV_TRACE_VALUE = re.compile(r"^(?:|0|1|2|true|false)$")  # anything else is the file the trace is written to
# Exported, an override outlives the command, so the export is the write, with or without a value (`X=evil;
# export X` exports what was assigned before). The names: everything git and gh read, the loader and shell
# variables that change what runs as git (PATH, LD_*/DYLD_*, BASH_ENV/ENV for every nested `sh -c`), and the
# programs they would start. Other variables are some other program's business (`export PYTHONPATH=src`).
_ENV_EXPORT_DENY = re.compile(
    r"^(?:GIT_|GH_|GITHUB_|XDG_|LD_|DYLD_|SSH_|LESS(?:OPEN|CLOSE|KEY)"
    r"|(?:PAGER|PATH|HOME|GLAMOUR_STYLE|BASH_ENV|ENV|SHELL|EDITOR|VISUAL|BROWSER)(?=$|=))"
)
_EXPORTERS = {"export", "declare", "typeset"}
_SET_ALLEXPORT = re.compile(r"^-[a-zA-Z]*a")  # `set -a`: every assignment after it is exported


def _export_override(a: str) -> bool:
    name, eq, _ = a.partition("=")
    if a.startswith("-") or name in _ENV_READ or not _ENV_EXPORT_DENY.match(a):
        return False
    return not eq or _env_override(a)  # a bare name: whatever was assigned to it is out of view


def _env_override(kv: str) -> bool:
    name, _, value = kv.partition("=")
    if name in _ENV_READ or name.startswith("LC_"):
        return False
    if name in _ENV_PAGER:
        return not _GIT_PAGER_VALUE.match(value.strip())
    if name.startswith("GIT_TRACE"):
        return not _ENV_TRACE_VALUE.match(value)
    return True


def _split_prefix(argv: list[str]) -> tuple[list[str], list[str]]:
    """The environment assignments in front of a command (shell keywords dropped), and the command. zsh's short
    forms put a condition in front of the command they run (`if [[ c ]] cmd`, `while [[ c ]] cmd`): a `[[ ... ]]`
    with words after it is dropped too."""
    assigns: list[str] = []
    while argv:
        if _ENV_ASSIGN.match(argv[0]):
            assigns.append(argv[0])
        elif argv[0] == "[[" and "]]" in argv[1:-1]:
            argv = argv[argv.index("]]", 1) :]
        elif argv[0] not in _SHELL_KEYWORDS:
            break
        argv = argv[1:]
    return assigns, argv


def _name(word: str) -> str:
    """The command name a word runs: its last path component, in lower case, since a case-insensitive file
    system (macOS by default) runs `GH`, `Git` or `/usr/bin/GIT` as gh and git. Subcommands keep their case:
    `git STATUS` and `gh PR` fail. zsh expands `=gh` to gh's path, so a leading `=` goes."""
    return word.lstrip("=").rsplit("/", 1)[-1].lower()


def _mentions(argv: list[str], tool: str) -> bool:
    """Whether git or gh is among the words of argv, a shell string's words included (`sh -c 'git diff'`)."""
    return any(_name(w) == tool for a in argv for w in a.split())


def _env_prefix_reason(assigns: list[str], argv: list[str]) -> str | None:
    """Reason when an assignment in front of the command is one git or gh would act on: the command is git or gh
    itself, or a wrapper or shell with git or gh among its words (`VAR=x env git diff`, `VAR=x sh -c 'git
    diff'`). An assignment on any other program is that program's business."""
    head = _name(argv[0])
    if head in ("git", "gh"):
        tools = [head]
    elif head in _WRAPPERS or _is_shell(head) or head in _C_WRAPPERS or head in ("eval", "find"):
        tools = [t for t in ("git", "gh") if _mentions(argv[1:], t)]
    else:
        return None
    if tools and any(_env_override(a) for a in assigns):
        return f"{tools[0]} environment override"
    return None


# shlex returns every run of these as one token: `&&`, `|&`, `;;`, `(`, `);`, `<(`, `2>&1`'s `>&` ...
# Each one ends a segment, so what follows a pipe, a subshell paren or a process substitution is checked as its
# own command. A redirection is the exception (_REDIRECTION).
_PUNCTUATION = set("();<>|&")
# A bare `{` or `}` word opens or closes a group (`{ gh pr merge 7; }`, `f() { git push; }`) and ends a
# segment too, so the group's body is checked as commands. shlex keeps `${X}` and `{a,b}` as one word.
_BRACES = {"{", "}"}
# Glob characters are marked as well, so that a word whose glob the shell expands (`*`, not `'*'` or `\*`) is
# told apart once shlex has dropped the quotes (_Globbed).
_MARKED = _PUNCTUATION | set("{}*?[")
# A redirection operator: it does not end the command (`> f gh pr merge 7` merges), and the word after it is a
# file, a heredoc delimiter, a here-string or a descriptor, never a command. Its substitutions are still scanned,
# as every other word's are. A process substitution `>(` / `<(` is not one: what follows it is a command.
# shlex returns a separator glued to it as one run (`true;>f`): group 1 is that separator, which still ends a segment.
_REDIRECTION = re.compile(r"(.*?)(?:<<<|<<|>>|<>|>\||[<>]&|&>>?|[<>])")
# Reserved words that stand in front of the command they run and take no operands of their own: the command
# after them is checked as if it stood alone. `for`/`case`/`select`/`function` are followed by a name, not a
# command, and are left alone.
# zsh's precommand modifiers `noglob`, `nocorrect` and `-` stand in front of a command the same way.
_SHELL_KEYWORDS = {
    "if",
    "then",
    "elif",
    "else",
    "fi",
    "while",
    "until",
    "do",
    "done",
    "esac",
    "!",
    "coproc",
    "noglob",
    "nocorrect",
    "-",
}
# Commands that run their operand as a command. Their options vary too much to parse (`timeout -s KILL -k 5 60`,
# `uv run --frozen`), so every suffix of the argument list is checked and the first one headed by a known
# mutating command is the reason. Over-reporting (`timeout 5 echo git push`) is the cheaper error.
_WRAPPERS = {
    "env",
    "command",
    "builtin",
    "sudo",
    "doas",
    "su",
    "nohup",
    "exec",
    "time",
    "timeout",
    "gtimeout",
    "nice",
    "ionice",
    "stdbuf",
    "setsid",
    "caffeinate",
    "unbuffer",
    "chronic",
    "flock",
    "xargs",
    "watch",
    "parallel",
    "hyperfine",
    "ssh",
    "script",
    "strace",
    "ltrace",
    "uv",
    "uvx",
    "poetry",
    "pipenv",
    "pdm",
    "hatch",
    "bundle",
    "npx",
    "npm",
    "pnpm",
    "yarn",
    "conda",
    "direnv",
    "docker",
    "podman",
    "busybox",
    "repeat",
}
# Wrappers that join their operand into one string and hand it to a shell (`watch 'gh pr merge 7'`, `ssh host
# 'gh pr merge 7'`, `sudo -s 'git push'`): every suffix is also rescanned as a shell text.
_SHELL_STRING_WRAPPERS = {"watch", "parallel", "hyperfine", "ssh", "sudo", "su"}
# Shells proper: their `-c` takes the script, and nothing after it is a command of its own. A version suffix
# (`bash5`, `bash-5.2`, `ksh93`) names the same shell.
_SHELL_NAME = re.compile(
    r"(?:sh|r?bash|zsh|dash|(?:m|o|lo|pd)?ksh|ash|posh|yash|t?csh|fish|pwsh|powershell|nu"
    r"|xonsh|elvish)(?:-?\d+(?:\.\d+)*)?"
)
# PowerShell binds its parameters its own way (any case, any prefix, `--` or `/`, -CommandWithArgs, -EncodedCommand,
# Windows PowerShell's first word as -Command), which no reviewer of these PRs has needed: any run of it fails closed
_PWSH = re.compile(r"(?:pwsh|powershell)(?:-?\d+(?:\.\d+)*)?")
# Wrappers that take a `-c` shell string too, which may also be the wrapped command's (`flock f git -c x=y push`)
_C_WRAPPERS = {"flock", "script", "su"}
# Wrappers that start a shell on their stdin when given no command (`sudo -s`, `su`, `ssh host`, `script`)
_LAUNCHERS = {"sudo", "doas", "su", "runuser", "ssh", "script"}
# Programs that run source text given as an argument (`python3 -c`, `node -e`, `perl -e`, `awk 'BEGIN{...}'`):
# their arguments are read like a heredoc body a program reads, with the write commands' patterns only.
_INTERPRETERS = re.compile(
    r"(?:python|pypy)(?:\d+(?:\.\d+)*)?|node(?:js)?|deno|bun|ruby|perl|php|lua(?:jit)?"
    r"|rscript|osascript|[gmn]?awk"
)
# Wrappers that append (or substitute) words read from stdin, which the transcript does not show
_STDIN_FED = {"xargs", "parallel"}
_FIND_EXEC = {"-exec", "-execdir", "-ok", "-okdir"}
# `env -S 'gh pr merge 7'` / `env --split-string=...` / `env -iS ...`: env splits the value into words itself
_ENV_SPLIT_CLUSTER = re.compile(r"^-[0iv]*S(.*)$")
_SHELL_C_FLAG = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")
_SHELL_VALUE_OPTS = {"--rcfile", "--init-file"}


def _is_shell(word: str) -> bool:
    return bool(_SHELL_NAME.fullmatch(_name(word)))


def _script_index(argv: list[str]) -> int | None:
    """Index of the shell text a -c gives the command argv heads (len(argv) when nothing follows), or None when
    it has no -c. A shell reads its options up to its first operand or `--`, and -c makes that operand the
    script: `bash -c -x 'cmd'` runs cmd, while `bash -s -- -c` runs its stdin and `bash x.sh -c` the file. The
    -c of flock, script and su may stand anywhere (`flock f -c cmd`) and its text is the next word."""
    head = _name(argv[0])
    if head in _C_WRAPPERS:
        c = next((i for i, a in enumerate(argv[1:], start=1) if _SHELL_C_FLAG.match(a)), None)
        return None if c is None else c + 1
    if not _is_shell(head):
        return None
    c = False
    i = 1
    while i < len(argv):
        a = argv[i]
        if a in ("--", "-"):
            i += 1
            break
        if len(a) < 2 or a[0] not in "-+":
            break
        if a.startswith("--"):
            i += 2 if a in _SHELL_VALUE_OPTS else 1
            continue
        c = c or (a[0] == "-" and "c" in a)
        # `-o pipefail`, `-eo pipefail`, `+O extglob`: a cluster ending in o or O takes the next word
        i += 2 if a[-1] in "oO" else 1
    return i if c else None


_GIT_VALUE_OPTS = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--exec-path",
    "--super-prefix",
    "--config-env",
    "--attr-source",
}
# Global options that take no value, or carry it after `=`. Anything else before the subcommand is unknown.
_GIT_FLAG_OPTS = {
    "-p",
    "--paginate",
    "-P",
    "--no-pager",
    "--bare",
    "--no-replace-objects",
    "--no-lazy-fetch",
    "--no-optional-locks",
    "--no-advice",
    "--literal-pathspecs",
    "--glob-pathspecs",
    "--noglob-pathspecs",
    "--icase-pathspecs",
    "--html-path",
    "--man-path",
    "--info-path",
}
_GIT_EQ_OPTS = (
    "--git-dir=",
    "--work-tree=",
    "--namespace=",
    "--exec-path=",
    "--super-prefix=",
    "--config-env=",
    "--attr-source=",
    "--list-cmds=",
)
# Subcommands that are writes only in some forms. Their read forms are listed; anything else is a write.
_GIT_READ_FORMS = {
    "remote": {"", "show", "get-url"},
    "notes": {"", "show", "list", "get-ref"},
    "stash": {"list", "show"},
    "config": {
        "get",
        "list",
        "--get",
        "--get-all",
        "--get-regexp",
        "--get-urlmatch",
        "--list",
        "-l",
        "--get-color",
        "--get-colorbool",
    },
    "reflog": {"", "show", "list", "exists"},
    "rerere": {"status", "diff", "remaining"},
    "worktree": {"list"},
    "submodule": {"", "status", "summary"},
    "bundle": {"verify", "list-heads"},
    "sparse-checkout": {"list"},
}
_GLOB = re.compile(r"[*?\[{}]")  # a glob, or a brace expansion, makes words the scan never saw
# `git fetch [remote [branch ...]]` updates only FETCH_HEAD and the remote-tracking refs pr-duet updates itself.
# A destination in a refspec (`main:main`, `+x:y`), a prune, a tag fetch or any other option fails closed.
_GIT_FETCH_READ_FLAGS = {
    "-q",
    "--quiet",
    "-v",
    "--verbose",
    "--all",
    "--no-tags",
    "--dry-run",
    "--progress",
    "--no-progress",
}
_GIT_CONFIG_WRITE_OPTS = {
    "--add",
    "--replace-all",
    "--unset",
    "--unset-all",
    "--rename-section",
    "--remove-section",
    "--edit",
    "-e",
    "set",
    "unset",
    "edit",
    "rename-section",
    "remove-section",
}
_GIT_CONFIG_SCOPE_OPTS = {"--global", "--local", "--system", "--worktree"}
_GIT_CONFIG_SCOPE_VALUE_OPTS = {"-f", "--file", "--blob"}
# Display modifiers only, never an action: with two positionals, `git config --show-scope key value` sets key.
_GIT_CONFIG_DISPLAY_OPTS = {"--show-origin", "--show-scope"}
# `git <sub> --help` is rewritten to `git help <sub>` before the subcommand runs, and `-h` right after the
# subcommand prints its usage. Only the first word after the subcommand counts: later, `--help` may be an
# option's value (`git commit -m --help`). gh reserves `--help` the same way but uses `-h` for hostnames.
_GIT_HELP = {"--help", "-h"}
_GH_HELP = {"--help"}


# `git branch` / `git tag` list only when every argument is a listing option: a delete flag wins over --list
# (`git branch --list -d x` deletes), a bare positional creates, and `--` or any unknown option fails closed.
_GIT_BRANCH_READ_FLAGS = {
    "--list",
    "--all",
    "--remotes",
    "--verbose",
    "--show-current",
    "--ignore-case",
    "--omit-empty",
    "--column",
    "--no-column",
    "--color",
    "--no-color",
    "--abbrev",
    "--no-abbrev",
}
_GIT_BRANCH_READ_CLUSTER = re.compile(r"^-[avrli]+$")  # -a -r -v -vv -l -i and their clusters
_GIT_TAG_READ_FLAGS = {"--list", "--ignore-case", "--column", "--no-column", "--color", "--no-color", "--verify"}
_GIT_TAG_READ_CLUSTER = re.compile(r"^-(?:[li]+|[li]*n\d*|v)$")  # -l -i -n[N] and clusters; -v verifies
# Filters imply listing in git; --sort/--format only decorate it (a positional still creates). These take a
# required value; --abbrev, --column and --color take an optional one, so bare they are flags (above) and
# only their `=` form carries a value.
_GIT_LIST_FILTER_OPTS = {"--contains", "--no-contains", "--merged", "--no-merged", "--points-at"}
_GIT_LIST_VALUE_OPTS = _GIT_LIST_FILTER_OPTS | {"--sort", "--format"}
_GIT_LIST_EQ_OPTS = tuple(o + "=" for o in _GIT_LIST_VALUE_OPTS) + ("--abbrev=", "--column=", "--color=")


def _git_list_only(sub: str, rest: list[str]) -> bool:
    flags, cluster = (
        (_GIT_BRANCH_READ_FLAGS, _GIT_BRANCH_READ_CLUSTER)
        if sub == "branch"
        else (_GIT_TAG_READ_FLAGS, _GIT_TAG_READ_CLUSTER)
    )
    listing = False  # positionals are patterns (or tags to verify) only once a list/filter/verify form appeared
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in _GIT_LIST_VALUE_OPTS:
            listing = listing or a in _GIT_LIST_FILTER_OPTS
            i += 2  # git takes the next word as the value whatever it looks like
            continue
        if a.startswith(_GIT_LIST_EQ_OPTS):
            listing = listing or a.split("=", 1)[0] in _GIT_LIST_FILTER_OPTS
        elif a in flags:
            listing = listing or a in ("--list", "--verify")
        elif cluster.match(a):
            listing = listing or "l" in a or (sub == "tag" and a == "-v")
        elif a.startswith("-") or not listing or _glob_option(a):  # a pattern `*` could expand to `-D`
            return False
        i += 1
    return True


def _git_sub_writes(sub: str, rest: list[str]) -> bool:
    """True when `git <sub> <rest...>` mutates. A read form is recognised only as the first token after the
    subcommand (after config's scope options), so an option value or a later positional can never pass as one;
    any other leading option fails closed as a write."""
    if sub in ("branch", "tag"):
        return not _git_list_only(sub, rest)
    if sub == "config":
        if any(a in _GIT_CONFIG_WRITE_OPTS for a in rest):
            return True
        i = 0
        while i < len(rest) and (
            rest[i] in _GIT_CONFIG_SCOPE_OPTS
            or rest[i] in _GIT_CONFIG_SCOPE_VALUE_OPTS
            or rest[i] in _GIT_CONFIG_DISPLAY_OPTS
            or rest[i].startswith(("--file=", "--blob="))
        ):
            i += 2 if rest[i] in _GIT_CONFIG_SCOPE_VALUE_OPTS else 1
        return i >= len(rest) or rest[i] not in _GIT_READ_FORMS["config"]
    if sub == "fetch":  # a glob could expand to a file named `main:main`, a brace to `--prune`
        return any(
            (a.startswith(("-", "+")) and a not in _GIT_FETCH_READ_FLAGS) or ":" in a or _GLOB.search(a) for a in rest
        )
    if sub == "remote" and rest and rest[0] in ("-v", "--verbose"):
        rest = rest[1:]
    first = rest[0] if rest else ""  # "" = bare `git remote` / `git notes` / `git reflog`, which list
    if sub == "reflog" and first.startswith("-"):  # `git reflog -n 5`: options belong to the implied `show`
        return False
    return first not in _GIT_READ_FORMS[sub]


# Marks a punctuation character that was quoted or escaped, so that after shlex drops the quotes it is still
# told apart from a separator: `curl ';' -X DELETE url` passes `;` to curl, which goes on to the next URL.
_QUOTED = "\x01"
_DIGITS = frozenset("0123456789")
_NAME_CHARS = _DIGITS | frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_")


def _prepare_for_lexing(command: str) -> str:
    """Turn every unquoted newline into ';' so each line is its own segment, and mark every quoted or
    escaped punctuation character, brace or glob character with _QUOTED (stripped from the input first, so it
    cannot be forged)."""
    out: list[str] = []
    quote = ""
    i = 0
    command = command.replace(_QUOTED, "")
    while i < len(command):
        ch = command[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < len(command):
                if command[i + 1] in _MARKED:
                    out.append(_QUOTED)
                out.append(ch)
                i += 1
                ch = command[i]
            elif ch == quote:
                quote = ""
            elif ch in _MARKED:
                out.append(_QUOTED)
        elif ch == "\\" and i + 1 < len(command):
            if command[i + 1] in _MARKED:
                out.append(_QUOTED)
            out.append(ch)
            i += 1
            ch = command[i]
        elif ch in "'\"":
            quote = ch
        elif ch == "\n":
            ch = " ; "
        elif ch == "-" and out[-2:] == ["<", "<"] and out[-3:-2] != ["<"]:
            # `<<-` is one operator (strip tabs), so `<<- list` takes `list` as the delimiter, never an argument
            ch = " "
        elif ch in "<>":
            # `2>/dev/null`, `{fd}>/dev/null`: a whole word glued to a redirection that is its descriptor, or the
            # variable to put one in, is not an argument. ASCII only, as bash reads them: `²` or `{é}` is a word.
            j = len(out)
            if out and out[-1] == "}":
                k = j - 1
                while k and out[k - 1] in _NAME_CHARS:
                    k -= 1
                if k < j - 1 and k and out[k - 1] == "{" and out[k] not in _DIGITS:
                    j = k - 1
            else:
                while j and out[j - 1] in _DIGITS:
                    j -= 1
            if j < len(out) and (not j or out[j - 1][-1] in " \t;&|()"):
                del out[j:]
        out.append(ch)
        i += 1
    return "".join(out)


def _segments(command: str, split_braces: bool = True) -> list[list[str]]:
    """The command split into segments. A bare brace opens or closes a group in command position but is an
    argument elsewhere (`curl { -X DELETE url`), so the caller checks the text both ways."""
    return [seg for _, seg in _parse(command, split_braces)[0]]


def _parse(command: str, split_braces: bool = True) -> tuple[list[tuple[str, list[str]]], list[str]]:
    """The segments of _segments, each with the operators in front of it ("" for the first; those of a segment
    left empty, as in `| (`, run together), and the words of its here-strings."""
    lexer = shlex.shlex(_prepare_for_lexing(command), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    tokens = list(lexer)  # raises ValueError on unbalanced quotes
    segments: list[tuple[str, list[str]]] = [("", [])]
    herestrings: list[str] = []
    target = ""
    for tok in tokens:
        # an unquoted run only: a quoted one carries _QUOTED, `''` is empty
        if (tok and set(tok) <= _PUNCTUATION) or (split_braces and tok in _BRACES):
            m = _REDIRECTION.fullmatch(tok)
            target = tok[m.end(1) :] if m else ""
            if not m or m.group(1):
                operator = m.group(1) if m else tok
                if segments[-1][1]:
                    segments.append((operator, []))
                else:
                    segments[-1] = (segments[-1][0] + operator, segments[-1][1])
        elif target:
            if target == "<<<":
                herestrings.append(tok.replace(_QUOTED, ""))
            target = ""
        else:
            word = tok.replace(_QUOTED, "")
            segments[-1][1].append(_Globbed(word) if _UNQUOTED_GLOB.search(tok) else word)
    return [s for s in segments if s[1]], herestrings


# A glob character with no mark in front of it: one the shell expands. Inside double quotes an escaped one keeps
# its backslash in the token (`"\*"`), after the mark.
_UNQUOTED_GLOB = re.compile("(?<!" + _QUOTED + ")(?<!" + _QUOTED + r"\\)[*?\[]")
_GLOB_CHAR = re.compile(r"[*?\[]")


class _Globbed(str):
    """A word with a glob the shell expands to the names of files that match, which the PR ships: `gh pr view 7 *`
    runs `gh pr view 7 --web` beside a file named `--web`. Every other check reads it as the plain word."""


def _glob_option(a: str) -> bool:
    """Whether the word is a glob that can expand to a file named like an option (`*`, `-*`, `--w?b`, `[-]w`):
    the text in front of its first glob character can still start one. `src/*.py`, `.[0]` and `--jq=.[0]`
    cannot, and a quoted `'*.py'` is no glob at all."""
    if not isinstance(a, _Globbed):
        return False
    lead = a[: _GLOB_CHAR.search(a).start()]
    return not lead or (lead[0] == "-" and "=" not in lead)


def _backtick_end(text: str, i: int) -> int:
    """Index of the backtick closing a body that starts at i, or len(text) when it never closes."""
    while i < len(text):
        if text[i] == "\\":
            i += 2
        elif text[i] == "`":
            return i
        else:
            i += 1
    return len(text)


def _paren_end(text: str, i: int) -> int:
    """Index of the `)` closing a `$(` body that starts at i, honouring nested parens, quotes and backticks,
    or len(text) when it never closes."""
    depth = 1
    quote = ""
    while i < len(text):
        ch = text[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "`":
            i = _backtick_end(text, i + 1)
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return len(text)


def _substitutions(text: str, quotes: bool = True) -> list[str]:
    """Bodies of the command substitutions the shell would run in `text`: `$(...)` and `` `...` `` outside
    single quotes (double quotes do not stop them; a backslash does). A nested one is found when its body is
    scanned in turn. An unterminated body runs to the end of the text, so broken syntax is scanned, not skipped.
    With `quotes` off (an unquoted heredoc body) a quote is an ordinary character: `select '$(gh pr merge 7)'`
    in such a body runs the merge."""
    bodies: list[str] = []
    quote = ""
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and quote != "'":
            i += 2
        elif quote == "'":
            quote = "" if ch == "'" else quote
            i += 1
        elif ch == '"' and quotes:
            quote = "" if quote else '"'
            i += 1
        elif ch == "'" and quotes and not quote:
            quote = "'"
            i += 1
        elif ch == "`":
            end = _backtick_end(text, i + 1)
            bodies.append(text[i + 1 : end].replace("\\`", "`"))  # a nested backtick is written escaped
            i = end + 1
        elif text.startswith("$(", i):
            end = _paren_end(text, i + 2)
            bodies.append(text[i + 2 : end])
            i = end + 1
        else:
            i += 1
    return bodies


# `{a,b}` or `{1..3}` in one word, not `${x,,}`: the shell expands it before the command runs. No attempt to
# match the closing brace: `{--output=/tmp/x,-1{}}` expands on the outer pair, which a pair-matching pattern
# misses, and an unbalanced one is over-reported rather than parsed.
_BRACE_EXPANSION = re.compile(r"(?<!\$)\{\S*?(?:,|\.\.)")


def _unquoted(text: str) -> str:
    """The text with every quoted (`'...'`, `"..."`, `$'...'`) or backslash-escaped character replaced by `_`,
    so that a pattern run on it sees only what the shell would expand."""
    out: list[str] = []
    quote = ""
    ansi = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and (quote != "'" or ansi):
            out.append("__")
            i += 2
        elif quote:
            if ch == quote:
                quote, ansi = "", False
            out.append("_")
            i += 1
        elif text.startswith("$'", i):
            quote, ansi = "'", True
            out.append("__")
            i += 2
        elif ch in "'\"":
            quote = ch
            out.append("_")
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _ansi_c_quoted(text: str) -> bool:
    """Whether the text opens an ANSI-C quote: a `$'` outside quotes and not escaped. In single quotes the `$`
    is a literal and the `'` closes them (`rg 'checkout.py$'`), and in double quotes `$'` is two literals.
    Whether a `#` starts a comment, where a quote opens nothing (`# it's`), depends on context this walk does not
    track (`$(true)#`, `${x:-a # }`, backticks), so from the first one that might, any `$'` counts."""
    quote = ""
    ansi = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and (quote != "'" or ansi):
            i += 2
        elif quote:
            if ch == quote:
                quote, ansi = "", False
            i += 1
        elif text.startswith("$'", i):
            return True
        elif ch == "#":
            return "$'" in text[i:]
        else:
            if ch in "'\"":
                quote = ch
            i += 1
    return False


def _brace_expansion(text: str) -> bool:
    """True when the shell would brace-expand a word of the text. The expansion assembles words the scan never
    sees as words (`git log {--output=/tmp/x,-1}` writes a file, `{git,x} push` pushes), so any such word fails
    closed, whatever the command."""
    return bool(_BRACE_EXPANSION.search(_unquoted(text)))


# `<<EOF`, `<<-EOF`, `<<'EOF'`, `<<"EOF"`, `<<\EOF` (not `<<<`): the body runs from the next line to a line that is
# the delimiter (leading tabs dropped with `-`); quoted or backslashed, the shell expands nothing in it.
_HEREDOC = re.compile(r"(?<![<>])<<(-?)[ \t]*(?:'([^'\n]+)'|\"([^\"\n]+)\"|(\\?)([A-Za-z0-9_][A-Za-z0-9_.-]*))")
# Programs whose heredoc body is their own source, never parsed by a shell (`python3 -B - <<'PY'`); an allowlist,
# so anything else, a wrapper in front of the program included, is read as shell.
_PROGRAM_READER = re.compile(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?|node|ruby|perl|cat")


class _HeredocState:
    """Quote and arithmetic state of the heredoc walk, carried from line to line: a quote opened on one line
    (`echo "a`) is still open on the next, where a `<<` is text."""

    def __init__(self) -> None:
        self.quote = ""  # the open quote character, "" when none
        self.ansi = False  # the open quote is `$'...'`, where a backslash escapes
        self.arith = 0  # depth of `((...))`


def _heredoc_ops(line: str, st: _HeredocState) -> list[re.Match[str]]:
    """The heredoc operators of a line that the shell would see: not inside quotes (`$'...'` included), a comment
    or an arithmetic expansion (`$((1<<2))`), where `<<` is text. One in quotes or a comment would otherwise
    swallow the real commands on the following lines into a body that only the coarse patterns read."""
    ops: list[re.Match[str]] = []
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and (st.quote != "'" or st.ansi):
            i += 2
        elif st.quote:
            if ch == st.quote:
                st.quote, st.ansi = "", False
            i += 1
        elif line.startswith("$'", i):
            st.quote, st.ansi = "'", True
            i += 2
        elif ch in "'\"":
            st.quote = ch
            i += 1
        elif line.startswith("((", i):
            st.arith += 1
            i += 2
        elif st.arith and line.startswith("))", i):
            st.arith -= 1
            i += 2
        elif ch == "#" and (i == 0 or line[i - 1] in " \t;&|()<>"):  # a word boundary: the rest is a comment
            break
        elif not st.arith and (m := _HEREDOC.match(line, i)):
            ops.append(m)
            i = m.end()
        else:
            i += 1
    return ops


def _split_heredocs(text: str) -> tuple[str, list[tuple[str, bool, str, str]]]:
    """The text with its heredoc bodies taken out, and the bodies as (body, quoted, the line that reads it, that
    line up to the operator, whose last command is the one the body is fed to).
    Several operators on one line take their bodies in order; an unterminated body runs to the end of the text."""
    lines = text.split("\n")
    kept: list[str] = []
    bodies: list[tuple[str, bool, str, str]] = []
    st = _HeredocState()
    i = 0
    while i < len(lines):
        line = lines[i]
        kept.append(line)
        i += 1
        for m in _heredoc_ops(line, st):
            strip_tabs, delim = m.group(1) == "-", m.group(2) or m.group(3) or m.group(5)
            quoted = bool(m.group(2) or m.group(3) or m.group(4))
            body: list[str] = []
            while i < len(lines):
                candidate = lines[i]
                i += 1
                if (candidate.lstrip("\t") if strip_tabs else candidate) == delim:
                    break
                body.append(candidate)
            bodies.append(("\n".join(body), quoted, line, line[: m.start()]))
    return "\n".join(kept), bodies


def _reads_stdin_shell(commands: list[list[str]]) -> bool:
    """Whether a command runs a shell on its stdin: a shell name anywhere in it (through a wrapper too, `busybox
    sh`) given no -c among its options (_script_index), or a launcher given no command (_stdin_shell)."""
    return any(
        _stdin_shell(c) or any(_is_shell(w) and _script_index(c[k:]) is None for k, w in enumerate(c)) for c in commands
    )


def _stdin_shell(argv: list[str]) -> bool:
    """Whether a command is a shell given no -c, which runs its stdin (or a file named after its options, read
    as stdin all the same: over-reporting `bash x.sh` is the cheaper error), itself, as a launcher given no
    command (`sudo -s`, `ssh host`; a launcher is taken to start one whatever follows) or behind a wrapper,
    every suffix of the wrapper's words checked as _wrapped_reason does. Not behind xargs or parallel, whose
    command gets their arguments, not their stdin."""
    argv = _split_prefix(argv)[1]
    if not argv:
        return False
    head = _name(argv[0])
    if _PWSH.fullmatch(head):
        return True  # `-c -`, `-File -`: any of its forms may read stdin
    if _is_shell(head):
        return _script_index(argv) is None
    if head in _LAUNCHERS:
        return True
    return head in _WRAPPERS and head not in _STDIN_FED and any(_stdin_shell(argv[i:]) for i in range(1, len(argv)))


# A pipe (`|`, `|&`, not `||`) or an output process substitution `>(`: the command after it reads what the one
# before writes. A group or subshell right after it (`| (sh)`, `| { true; sh; }`) passes that stdin on to every
# command in it, so the scan takes everything after the first one as fed, as coarse as the rest.
_FEEDS = re.compile(r"(?<!\|)\|(?!\|)|>\(")


def _fed_reason(segments: list[tuple[str, list[str]]]) -> str | None:
    """A shell that reads its script from a pipe or a process substitution runs text the transcript never shows
    as a command (`echo 'gh pr merge 7' | sh`, `bash <(echo ...)`, `. <(echo ...)`), so it fails closed. An
    interpreter fed a program that way (`git show HEAD:x.py | python3 -`) is left alone, as one run on a file is."""
    fed = False
    prev: list[str] = []
    for operators, seg in segments:
        fed = fed or bool(_FEEDS.search(operators))
        if fed and _stdin_shell(seg):
            return "shell reads its script from a pipe"
        # the `<(` interrupts the segment it is an argument of, which is the one before
        if "<(" in operators and (_stdin_shell(prev) or _split_prefix(prev)[1][:1] == ["."]):
            return "shell runs a process substitution"
        prev = seg
    return None


def _herestring_reason(word: str, segments: list[list[str]]) -> str | None:
    """A here-string is its command's stdin, as a heredoc body is: the script when a shell reads it, and
    otherwise data that the write commands' patterns still read, since a program could hand it to a shell.
    Not the patterns for shell syntax: no shell parses it then (`cat <<< $X`). Its command may be a group, a
    subshell or a loop (`{ bash; } <<< ...`, `done <<< ...`) whose stdin a shell inside it reads, so as for a
    heredoc a stdin shell anywhere in the text makes it a script, which the write commands' patterns read as
    well. Its substitutions are scanned with every other word's."""
    if any(_stdin_shell(seg) for seg in segments):
        r = _reason_text(word, nested=True)
        if r:
            return r
    return "here-string, write pattern matched" if _raw_writes(word, shell=False) else None


def _heredoc_reason(
    body: str, quoted: bool, line: str, reader: str, segments: list[list[str]], nested: bool
) -> str | None:
    """A heredoc body is data to the command on its line, not shell. A substitution in an unquoted body runs in
    the shell before anything else sees it. The body is the script when a shell reads its stdin (`sh <<'EOF'`,
    `bash -s <<EOF`, `timeout 5 bash <<EOF`): one on that line, or, failing closed, anywhere in the text (a
    continuation line or a pipeline can put the shell on another line), or whenever the line does not parse.
    It is SQL when the Snowflake script on its line reads it. Whatever reads it, a program could still hand
    the text to a shell, so the coarse patterns for the write commands read it as well. When the reader is a
    known program (python, node, ruby, perl, cat), not those for shell syntax: no shell parses its body, and a program that hands a shell a command it assembles (`"g" + "h"`) is
    out of any text scan's reach anyway, while `{}`, `.replace('$X')` or `source = ...` are its everyday syntax.
    """
    if not quoted:
        for sub in _substitutions(body, quotes=False):
            r = _reason_text(sub, nested)
            if r:
                return r
    try:
        commands = [c for c in (_split_prefix(seg)[1] for seg in _segments(line)) if c]
        as_shell = _reads_stdin_shell(commands)
    except ValueError:
        commands, as_shell = [], True
    if as_shell or _reads_stdin_shell([c for c in (_split_prefix(seg)[1] for seg in segments) if c]):
        r = _reason_text(body, nested=True)
        if r:
            return r
    if any(_snowflake_script_index(c) is not None for c in commands) and _SQL_WRITE.search(_sql_code(body)):
        return "snowflake write"
    return "heredoc body, write pattern matched" if _raw_writes(body, shell=not _program_reads(reader)) else None


def _program_reads(reader: str) -> bool:
    """Whether the command a heredoc is fed to (the last one before its operator) is a known program, after its
    assignments and keywords. Anything else, a wrapper in front or text that does not parse included, is not."""
    try:
        segments = _segments(reader)
    except ValueError:
        return False
    argv = _split_prefix(segments[-1])[1] if segments else []
    return bool(argv) and bool(_PROGRAM_READER.fullmatch(_name(argv[0])))


def _reason_text(text: str, nested: bool = False) -> str | None:
    """Reason for the first mutating command in a shell text: its segments, then the bodies of its command
    substitutions, which run whatever command they are an argument of (`echo "$(gh pr merge 7)"` merges),
    then its heredoc bodies on their own terms."""
    rest, heredocs = _split_heredocs(text) if "<<" in text else (text, [])
    if "{" in rest and _brace_expansion(rest):
        return "brace expansion"
    if _PROMPT_EXPANSION.search(rest):  # `${x@P}` expands x as a prompt, so `x='$(gh pr merge 7)'` merges
        return "prompt expansion"
    try:
        parsed, herestrings = _parse(rest)
        segments = [seg for _, seg in parsed]
        if any(b in rest for b in _BRACES):
            segments += _segments(rest, split_braces=False)
    except ValueError:  # unbalanced quote: the raw fallback scans the whole text as it is, bodies included
        what = "unparseable nested command" if nested else "unparseable command"
        return f"{what}, write pattern matched" if _raw_writes(text) else None
    for seg in segments:
        r = _reason(seg)
        if r:
            return r
    r = _fed_reason(parsed)
    if r:
        return r
    for word in herestrings:
        r = _herestring_reason(word, segments)
        if r:
            return r
    for body in _substitutions(rest):
        r = _reason_text(body, nested)
        if r:
            return r
    for body, quoted, line, reader in heredocs:
        r = _heredoc_reason(body, quoted, line, reader, segments, nested)
        if r:
            return r
    # ANSI-C quoting: the shell reads `$'a\''` to the second quote, shlex (and the walkers above) to the first,
    # so what follows is a string to one and commands to the other. The raw text is scanned as well.
    if _ansi_c_quoted(rest):
        if _raw_writes(rest):
            return "ANSI-C quoting, write pattern matched"
        # `git pu$'sh'` is `git push` to the shell and `pu$sh` to shlex: read it once more with the quotes plain
        return _reason_text(text.replace("$'", "'"), nested)
    return None


def _strip_prefix(argv: list[str]) -> list[str]:
    while argv and (_ENV_ASSIGN.match(argv[0]) or argv[0] in _SHELL_KEYWORDS):
        argv = argv[1:]
    return argv


def _env_split_reason(argv: list[str]) -> str | None:
    """Reason for what `env -S`/`--split-string` would run: its value, which env splits into words itself,
    followed by the remaining arguments. env also resolves its own escapes (`\\_` is a space, so
    `'gh\\_pr\\_merge\\_7'` is a merge) and `$VAR` expansions; `\\_` is applied, and a value that still holds a
    backslash or a dollar fails closed. None when env is not given that option."""
    for i, a in enumerate(argv[1:], start=1):
        if a in ("-S", "--split-string"):
            value, rest = (argv[i + 1] if i + 1 < len(argv) else ""), argv[i + 2 :]
        elif a.startswith("--split-string="):
            value, rest = a.partition("=")[2], argv[i + 1 :]
        elif m := _ENV_SPLIT_CLUSTER.match(a):
            value, rest = m.group(1), argv[i + 1 :]
        else:
            continue
        value = value.replace("\\_", " ")
        if "\\" in value or "$" in value:
            return "env -S escapes unresolved"
        return _reason_text(" ".join([value, *rest]), nested=True)
    return None


Placeholder = Callable[[str], bool]
# xargs short options that take a value (attached or next word): the value is never the command
_XARGS_VALUE_SHORT = set("nPLsEadRSIJ")
# --eof[=X], --max-lines[=N] and --replace[=R] take an optional value, attached only: never the next word
_XARGS_LONG_VALUE = {"--max-args", "--max-procs", "--max-chars", "--arg-file", "--delimiter", "--process-slot-var"}
_PARALLEL_PLACEHOLDER = re.compile(r"\{[^{}]*\}")  # {} {.} {/} {1} {2.} {#} ...
_POSITIONAL = re.compile(r"\$(?:[0-9@*]|\{[0-9@*])")  # what a nested `sh -c` sees of the words from stdin
# a whole word that is one positional, with the literal quotes a nested text keeps (`sh -c '"$@"'`)
_POSITIONAL_WORD = re.compile(r"^[\"']?\$(?:[0-9@*]|\{[0-9@*][^}]*\})[\"']?$")


def _positional_command(text: str, trailing: int) -> bool:
    """Whether a command of the shell text is a positional parameter that the `trailing` words after the text
    would fill: `$0` takes the first of them, any other needs a second. Unparseable text fails closed."""
    try:
        heads = [seg[0] for seg in _segments(text)]
    except ValueError:
        return trailing > 0
    return any(_POSITIONAL_WORD.match(h) and trailing >= (1 if h in ("$0", "${0}") else 2) for h in heads)


# parallel's value-taking options. The table cannot be complete (the caller checks every later suffix as
# well, so a gap over-reports rather than under-reports); it only places the command start for the
# placeholder-as-command check.
_PARALLEL_VALUE_SHORT = set("jPSadNLnICE")
_PARALLEL_LONG_VALUE = {
    "--jobs",
    "--sshlogin",
    "--arg-file",
    "--results",
    "--joblog",
    "--jl",
    "--delimiter",
    "--colsep",
    "--tmpdir",
    "--env",
    "--retries",
    "--timeout",
    "--delay",
    "--load",
    "--memfree",
    "--block",
    "--block-size",
    "--max-args",
    "--max-lines",
    "--max-replace-args",
    "--basefile",
    "--bf",
    "--transferfile",
    "--tf",
    "--return",
    "--workdir",
    "--wd",
    "--halt",
    "--halt-on-error",
    "--sshloginfile",
    "--slf",
    "--header",
    "--recstart",
    "--recend",
    "--ssh",
    "--tagstring",
    "--termseq",
    "--limit",
    "--id",
    "--rpl",
    "--parens",
    "--seqreplace",
    "--slotreplace",
    "--trim",
    "--filter",
    "--semaphorename",
    "--semaphoretimeout",
    "--sql",
    "--sqlandworker",
    "--sqlmaster",
    "--sqlworker",
    "--template",
    "--compress-program",
    "--decompress-program",
    "--process-slot-var",
    "--nice",
    "--niceload",
}
# not in the table on purpose: --tmux, --tmuxpane, --xapply, --group, --ungroup, --line-buffer, --resume,
# --round-robin, --tee, --cat, --fifo, --controlmaster take no value; --eof and --max-lines take an attached one


def _stdin_command(argv: list[str], head: str) -> tuple[Placeholder | None, int]:
    """Where the command of xargs/parallel starts, and how one of its words names the words from stdin:
    GNU xargs `-I R`, `-IR`, `-i[R]`, `--replace[=R]`, BSD `-J R`; parallel `{}` and its kin (`{.}`, `{1}`,
    `{#}` ...) or `-I R`/`--replace R`. Read from the options only, up to the command: a value-taking option's
    value is skipped, and the command's own words are never read as options. No placeholder: the words from
    stdin are appended."""
    xargs = head == "xargs"
    repl = None
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--":
            i += 1
            break
        if repl is not None and a == repl:
            break  # the replacement string itself, even one spelled like an option (`-I -R -R ...`), is the command
        if a.startswith("--"):
            name, eq, value = a.partition("=")
            if name == "--replace":
                if not eq and not xargs:
                    i += 1
                    value = argv[i] if i < len(argv) else ""
                repl = value or "{}"
            elif name in (_XARGS_LONG_VALUE if xargs else _PARALLEL_LONG_VALUE) and not eq:
                i += 1
        elif a.startswith("-") and len(a) > 1:
            for j, ch in enumerate(a[1:], start=1):
                if xargs and ch == "i":
                    repl = a[j + 1 :] or "{}"
                    break
                if ch in (_XARGS_VALUE_SHORT if xargs else _PARALLEL_VALUE_SHORT):
                    value = a[j + 1 :]
                    if not value:
                        i += 1
                        value = argv[i] if i < len(argv) else ""
                    if ch in "IJ":
                        repl = value
                    break
                if not xargs:
                    break  # parallel does not cluster
                # any other xargs letter is a flag without a value (-0 -r -t -x -p -o)
        else:
            break
        i += 1
    if xargs:
        return ((lambda w: repl in w) if repl else None), i
    return (lambda w: bool(repl and repl in w) or bool(_PARALLEL_PLACEHOLDER.search(w))), i


def _git_sub(argv: list[str]) -> str:
    skip = False
    for a in argv[1:]:
        if skip:
            skip = False
        elif a in _GIT_VALUE_OPTS:
            skip = True
        elif not a.startswith("-"):
            return a
    return ""


def _stdin_fed_reason(
    argv: list[str], placeholder: Placeholder | None, appends: bool = True, command_position: bool = True
) -> str | None:
    """A command under xargs/parallel whose visible words leave room for a write from stdin. The words from
    stdin are appended, or substituted where a placeholder names them, or handed to a nested `sh -c` as its
    positional parameters: `xargs gh`, `xargs git remote`, `xargs gh api`, `xargs curl`, `xargs -I{} git {}`,
    `xargs sh -c 'git "$@"' _` and `xargs -I{} {}` are writes. `command_position` says whether argv[0] can
    be the command at all (a placeholder there is a command from stdin) or is an argument of an earlier word."""
    argv = _strip_prefix(argv)
    sep = next((i for i, a in enumerate(argv) if a.startswith(":::")), len(argv))  # parallel's own inputs
    argv = argv[:sep]
    if not argv:
        return None
    named = placeholder or (lambda w: False)
    head = _name(argv[0])
    # a one-word placeholder as the command, whatever it looks like (a multi-word string is a shell text,
    # checked by its segments; the caller never puts a parsed option such as `-I{}` in command position)
    if command_position and (
        (named(argv[0]) and " " not in argv[0]) or (head == "eval" and any(named(a) for a in argv))
    ):
        return "command from stdin"
    t = _script_index(argv)
    if t is not None:
        if t == len(argv) and appends and not any(named(a) for a in argv):
            return "command from stdin"  # `xargs -0 bash -c`: the appended item is the -c text itself
        try:
            segments = _segments(argv[t] if t < len(argv) else "")
        except ValueError:
            return "unparseable nested command, arguments from stdin"
        for seg in segments:
            r = _stdin_fed_reason(seg, lambda w: named(w) or bool(_POSITIONAL.search(w)), appends=False)
            if r:
                return r
        if _is_shell(head):
            return None
        # for flock/script/su the -c may belong to the wrapped command: go on as for any wrapper
    if head in _WRAPPERS:  # the command is somewhere after the wrapper's options
        for k in range(1, len(argv)):
            r = _stdin_fed_reason(argv[k:], placeholder, appends)
            if r:
                return r
        return None
    appending = appends and not any(named(a) for a in argv)
    if head == "git":
        sub = _git_sub(argv)
        # with no subcommand, or one outside the read allowlist, the words from stdin make a write; so do they
        # for a read subcommand that has a denied option (`xargs git log -1` gets `--output=f` from stdin)
        rest = argv[argv.index(sub) + 1 :] if sub in argv else []
        incomplete = (
            (not sub or sub not in _GIT_READ or sub in _GIT_READ_DENY_OPTS)
            if appending
            else named(sub) or (sub in _GIT_READ_DENY_OPTS and any(named(a) for a in rest))
        )
    elif head == "gh":
        argv = _gh_strip_repo(argv)
        fed_anywhere = argv[1:2] == ["api"] or argv[1:2] and argv[1] in _GH_FED_ANYWHERE  # a method or token flag
        incomplete = (
            (len(argv) < 3 or argv[1].startswith("-") or fed_anywhere)
            if appending
            else any(named(a) for a in (argv[1:] if fed_anywhere else argv[1:3]))
        )
    elif head == "curl":
        incomplete = True  # the method or a payload can come from stdin, even beside a placeholder
    elif (script := _snowflake_script_index(argv)) is not None:
        incomplete = appending or any(named(a) for a in argv[script + 1 :])  # the SQL can come from stdin
        head = "snowflake"
    elif _INTERPRETERS.fullmatch(head):
        # `xargs -0 python3 -c`, `xargs -I{} node -e {}`, `xargs python3 -c 'exec(sys.argv[1])'`: the program text,
        # or words the visible program runs, from stdin; any word from stdin counts (`xargs python3 -m py_compile`
        # over-reports)
        return "program text from stdin" if appending or any(named(a) for a in argv[1:]) else None
    else:
        return None
    return f"{head} write, arguments from stdin" if incomplete else None


def _wrapped_reason(
    argv: list[str], shell_string: bool = False, stdin: tuple[Placeholder | None, int] | None = None
) -> str | None:
    """Reason for the first suffix of a wrapper's argument list that is itself a mutating command: as argv,
    as a shell text when the wrapper hands its operand to a shell, and, when it feeds stdin to its command
    (`stdin` = how the command names those words, and where it starts), with the words from stdin in mind."""
    for i in range(1, len(argv)):
        r = _reason(argv[i:])
        if not r and shell_string:
            r = _reason_text(" ".join(argv[i:]), nested=True)
        if r:
            return r
    if stdin:
        placeholder, start = stdin
        named = placeholder or (lambda w: False)
        # Every suffix is checked, so a gap in the option tables over-reports instead of letting a tool through.
        # A placeholder counts as the command where the parsed options end, or later when no word that could
        # be a command (not an option, a number, punctuation or the placeholder itself) came before it; the
        # parsed options and their values (`-I -R`) are never the command.
        forms = [
            (argv[i:], i == start or (i > start and not any(_command_like(a) and not named(a) for a in argv[1:i])))
            for i in range(1, len(argv))
        ]
        if shell_string:
            try:
                forms += [(seg, True) for seg in _segments(" ".join(argv[start:]))]
            except ValueError:
                return "unparseable nested command, arguments from stdin"
        for form, command_position in forms:
            r = _stdin_fed_reason(form, placeholder, command_position=command_position)
            if r:
                return r
    return None


_NOT_A_COMMAND = re.compile(r"[0-9]+|[^A-Za-z0-9]*")


def _command_like(w: str) -> bool:
    return not w.startswith("-") and not _NOT_A_COMMAND.fullmatch(w)


# curl's value-taking short options, the payload ones (-d -F -T) included
_CURL_VALUE_SHORT = set("oHuAeXmwcbCDEKQrtxyYzUPdFT")


def _curl_short(a: str) -> tuple[str, str] | None:
    """(letter, attached value) of the value-taking option in a short-option word, or None. Booleans cluster in
    front of it and it takes the rest of the word as its value, whatever that holds: `-sSd@f`, `-d'{}'` (which
    the shell hands over as `-d{}`), `-Fbody=@p.json`, `-T/tmp/p`, `-oX` (an output file named X)."""
    if len(a) < 2 or a[0] != "-" or a.startswith("--"):
        return None
    for j, ch in enumerate(a[1:], start=1):
        if ch in _CURL_VALUE_SHORT:
            return ch, a[j + 1 :]
    return None


def _curl_methods(argv: list[str]) -> list[str]:
    """Every HTTP method named by -X/--request in any spelling, upper-cased. curl keeps the last one, so the
    caller flags a non-GET anywhere instead of resolving which one wins: an option value in between
    (`-H -X`) would need curl's whole option table to tell apart, and over-reporting is the cheaper error."""
    out: list[str] = []
    for i, a in enumerate(argv):
        if a in ("-X", "--request"):
            out.append(argv[i + 1].upper() if i + 1 < len(argv) else "")
        elif a.startswith("--request="):
            out.append(a.split("=", 1)[1].upper())
        else:
            short = _curl_short(a)
            if short and short[0] == "X":
                out.append(short[1].upper() if short[1] else (argv[i + 1].upper() if i + 1 < len(argv) else ""))
    return out


_GH_API_BOOL_SHORT = set("i")  # --include: the only shorthand that takes no value (-p is --preview, a value)
_GH_API_VALUE_SHORT = set("XHfFqtp")
_GH_API_LONG_VALUE = {
    "--method": "X",
    "--header": "H",
    "--field": "f",
    "--raw-field": "F",
    "--jq": "q",
    "--template": "t",
    "--input": "input",
    "--preview": "p",
    "--cache": "cache",
    "--hostname": "hostname",
}


def _gh_api_opts(argv: list[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """(shorthand letter, value) for every value-taking option of `gh api`, in pflag's spelling: `-f k=v`,
    `-fk=v`, `-pfk=v` (booleans cluster before it), `--field k=v`, `--field=k=v`; and the positional words
    that are left, the first of which is the endpoint. Everything after `--` is positional."""
    out: list[tuple[str, str]] = []
    positional: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            positional.extend(argv[i + 1 :])
            break
        if a.startswith("--"):
            name, eq, attached = a.partition("=")
            if name in _GH_API_LONG_VALUE:
                out.append((_GH_API_LONG_VALUE[name], attached if eq else (argv[i + 1] if i + 1 < len(argv) else "")))
                i += 1 if eq else 2
                continue
        elif a.startswith("-") and len(a) > 1:
            for j, letter in enumerate(a[1:], start=1):
                if letter in _GH_API_BOOL_SHORT:
                    continue
                if letter in _GH_API_VALUE_SHORT:
                    rest = a[j + 1 :]
                    out.append((letter, rest if rest else (argv[i + 1] if i + 1 < len(argv) else "")))
                    if not rest:
                        i += 1
                break
        else:
            positional.append(a)
        i += 1
    return out, positional


def _gh_api_writes(argv: list[str]) -> bool:
    if any(_glob_option(a) for a in argv):  # `gh api <path> *` beside a file named `-XPOST` or `-fbody=x`
        return True
    opts, positional = _gh_api_opts(argv)
    methods = [v.upper() for k, v in opts if k == "X"]
    if any(m != "GET" for m in methods):  # pflag keeps the last -X: a non-GET anywhere is flagged, not resolved
        return True
    method = methods[-1] if methods else None
    if any(k == "input" for k, _ in opts):
        return True
    # GraphQL is the endpoint word, nothing else: `-p graphql`, `-t graphql` or `--jq graphql` leave a REST
    # request, where fields make gh POST
    graphql = positional[:1] == ["graphql"]
    for k, value in opts:
        if k not in ("f", "F"):
            continue
        if graphql:  # a document from a variable, a substitution or a file could be a mutation
            if re.search(r"\bmutation\b", value) or re.match(r"^[^=]*=@", value) or "$" in value or "`" in value:
                return True
        elif method != "GET":
            return True
    return False


def _curl_writes(argv: list[str]) -> bool:
    if any(_glob_option(a) for a in argv[1:]):  # `curl <url> *` beside a file named `-dx`
        return True
    if any(m not in ("GET", "HEAD") for m in _curl_methods(argv)):
        return True
    for a in argv[1:]:
        if a in _CURL_BODY or a.startswith(tuple(f"{b}=" for b in _CURL_BODY if b.startswith("--"))):
            return True
        short = _curl_short(a)
        if short and short[0] in "dFT":
            return True
    return False


def _gh_strip_repo(argv: list[str]) -> list[str]:
    """`gh -R o/r pr merge 1`: the repo option is accepted before the command group, in every spelling
    (`-R o/r`, `-Ro/r`, `--repo o/r`, `--repo=o/r`). Drop it so the group is looked up where it is."""
    i = 1
    while i < len(argv):
        a = argv[i]
        if a in ("-R", "--repo"):
            if i + 1 >= len(argv):
                break  # dangling option: left in place, where it fails closed
            i += 2
        elif a.startswith("--repo=") or (a.startswith("-R") and len(a) > 2):
            i += 1
        else:
            break
    return argv[:1] + argv[i:]


_NAME_GLOB = re.compile(r"[*?]|\[[^]]*\]")


def _reason(argv: list[str], closes: bool = True) -> str | None:
    full = argv
    assigns, argv = _split_prefix(argv)
    # `PS4='$(gh pr merge 7)'; set -x`: the shell expands PS4, substitutions included, before every traced command
    if any(_PS4_ASSIGN.match(a) for a in assigns + argv[:1]):
        return "prompt override"
    if not argv:
        return None
    # `$C pr merge 7`, `"$HOME/bin/gh" ...`, `$(which gh) ...`: a name the scan cannot read is never allowed. A
    # positional parameter (`$0`, `"$@"`) expands to words that are in view, and is checked where they are: the
    # stdin-fed wrappers' logic, or the words after a shell's -c text. A word with a space is a shell text a
    # wrapper's suffix walk handed over, not a name.
    if ("$" in argv[0] or "`" in argv[0]) and " " not in argv[0] and not _POSITIONAL_WORD.match(argv[0]):
        return "command name from a variable or substitution"
    # `/usr/bin/gi? push` runs whatever the glob matches; `[` and `[[` are the test commands themselves. A quoted
    # one is a literal name: a wrapper's suffix walk reaches `uv run --with 'pkg[extra]'`'s value as a name too.
    if (
        isinstance(argv[0], _Globbed)
        and " " not in argv[0]
        and argv[0] not in ("[", "[[")
        and _NAME_GLOB.search(argv[0])
    ):
        return "command name from a glob"
    r = _command_reason(argv)
    if r:
        return r
    r = _env_prefix_reason(assigns, argv) if assigns else None
    if r:
        return r
    # _split_prefix took the first `]]` as the close of a zsh short-form condition, but a quoted one (`[[ "]]" ]]
    # cmd`) reads the same once lexed: the command after every later one is checked as well, once each (a call
    # on a suffix tries none of its own, which every `]]` here already covers, so the work stays linear).
    if closes and "[[" in full:
        for j in range(full.index("[["), len(full) - 1):
            if full[j] == "]]":
                r = _reason(full[j + 1 :], closes=False)
                if r:
                    return r
    return None


def _command_looks_up(argv: list[str]) -> bool:
    """`command -v x`, `command -V x`, `command -pv x`: the shell prints what x would run and runs nothing, so a
    name it cannot read (`command -v $p`) is no command. Options end at the first operand or at `--`; without
    -v or -V among them, `command` runs its operand like any wrapper. A substitution in an operand is a command
    of its own, which the segment walk checks whatever the head.

    Every option word before the operand must be a literal cluster of p, v and V. A word the shell rewrites
    (`-$v`, `-${v:-p}`, `-[!v]` beside a file named `-p`) can expand to `-p`, which runs the operand: such a
    word is not a lookup, and the wrapper walk checks the operand."""
    lookup = False
    for a in argv[1:]:
        if a in ("--", "-") or not a.startswith("-"):
            return lookup
        if not _COMMAND_LITERAL_OPTS.fullmatch(a):
            return False
        lookup = lookup or "v" in a or "V" in a
    return lookup


_COMMAND_LITERAL_OPTS = re.compile(r"-[pvV]+")


def _command_reason(argv: list[str]) -> str | None:
    head = _name(argv[0])
    if head in _EXPORTERS | {"local", "readonly"} and any(_PS4_ASSIGN.match(a) for a in argv[1:]):
        return "prompt override"
    if (
        head in _EXPORTERS
    ):  # `export GIT_EXTERNAL_DIFF=x`, `export GIT_EXTERNAL_DIFF`: the override outlives the command
        return "environment override" if any(_export_override(a) for a in argv[1:]) else None
    if head == "set" and any(_SET_ALLEXPORT.match(a) or a == "allexport" for a in argv[1:]):
        return "environment override"  # every assignment after it is exported
    # `source f`, `. ./f`: the file can export anything, define a `git` function, alias `gh`. A bare `.` is
    # also an option value a wrapper's suffix walk hands over (`xargs git -C . remote`), so it counts only
    # with a file-looking operand.
    if head == "source" or (head == "." and len(argv) > 1 and ("/" in argv[1] or "." in argv[1])):
        return "sourced file"
    # An alias gives a command a name the scan does not know (`alias x=gh`, then `eval 'x pr merge 7'`, or `x`
    # in bash with expand_aliases), so defining one fails closed; listing them (`alias`, `alias ll`) reads. No
    # option of alias holds a `=`, and a name may start with `-` (`alias -- -x=gh`): any word with one defines.
    if head == "alias":
        return "command alias" if any("=" in a for a in argv[1:]) else None
    # `hash -p /path/gh x` (bash) and `hash x=/path/gh` (zsh) make x run gh
    if head == "hash" and any("=" in a or (a.startswith("-") and "p" in a) for a in argv[1:]):
        return "command path override"
    t = _script_index(argv)
    if t is not None:
        text = argv[t] if t < len(argv) else ""
        r = _reason_text(text, nested=True)
        # `sh -c '$0 pr merge 7' gh`, `sh -c '"$@"' gh pr merge 7`: the command is a positional parameter and
        # the words after the text fill it ($0 takes the first, $1/$@ need a second); with no such words the
        # positionals are a stdin-fed wrapper's, judged there
        if not r and _positional_command(text, len(argv) - (t + 1)):
            r = "command from a positional parameter"
        if r:
            return r
        # for flock/script/su the -c may belong to the wrapped command (`flock f git -c x=y push`): go on below
    if _PWSH.fullmatch(head):
        return "powershell"
    if _is_shell(head):
        # A -c the option walk did not reach, past an option it does not know that took a value (`ksh -R f -c
        # ...`), fails closed: every word after it is read as a script, with the words after it as its
        # positionals. Nothing found, the checks below still apply.
        c = next((i for i, a in enumerate(argv[1:], start=1) if _SHELL_C_FLAG.match(a)), len(argv))
        for j in range(c + 1, len(argv)):
            r = _reason_text(argv[j], nested=True)
            if not r and _positional_command(argv[j], len(argv) - (j + 1)):
                r = "command from a positional parameter"
            if r:
                return r
    if head == "eval":  # eval joins its arguments with spaces and runs the result as a shell text
        return _reason_text(" ".join(argv[1:]), nested=True)
    # `trap 'gh pr merge 7' EXIT` runs its first operand as a shell text later: on exit, on the signal, or before
    # every command for DEBUG. Options (`-p`, `--`) come first.
    if head == "trap":
        ops = argv[1:]
        while ops and ops[0].startswith("-") and ops[0] != "-":
            if ops.pop(0) == "--":
                break
        return _reason_text(ops[0], nested=True) if ops else None
    if head == "env" and (r := _env_split_reason(argv)) is not None:
        return r
    if head == "command" and _command_looks_up(argv):
        return None
    if head in _STDIN_FED:
        return _wrapped_reason(argv, shell_string=head in _SHELL_STRING_WRAPPERS, stdin=_stdin_command(argv, head))
    if head in _WRAPPERS:
        return _wrapped_reason(argv, shell_string=head in _SHELL_STRING_WRAPPERS)
    if head == "find":  # only the words after -exec and its kin are run
        for i, a in enumerate(argv):
            if a in _FIND_EXEC:
                r = _wrapped_reason(argv[i:])
                if r:
                    return r
        return None
    if head == "git":
        sub, sub_i = "", len(argv)
        skip = help_first = False
        known = True  # every global option before --help is recognised, so none can swallow it as a value
        for i, a in enumerate(argv[1:], start=1):
            if skip:
                skip = False
            elif a in ("-c", "--config-env"):
                if i + 1 < len(argv) and _git_config_override_writes(argv[i + 1] if a == "-c" else argv[i + 1] + "=?"):
                    return "git write"
                skip = True
            elif a.startswith("--config-env="):
                if _git_config_override_writes(a[len("--config-env=") :] + "=?"):
                    return "git write"
            elif a.startswith("--exec-path="):
                return "git write"
            elif a in _GIT_VALUE_OPTS:
                skip = True
            elif a == "--help":
                help_first = known
            elif not a.startswith("-"):
                sub, sub_i = a, i
                break
            elif a not in _GIT_FLAG_OPTS and not a.startswith(_GIT_EQ_OPTS):
                known = False
        if help_first or (sub_i + 1 < len(argv) and argv[sub_i + 1] in _GIT_HELP):
            return None
        if not sub:  # `git`, `git --version`: usage or a global option's own output
            return None
        if sub in _GIT_READ_FORMS or sub in ("branch", "tag", "fetch"):
            rest = argv[sub_i + 1 :]
            return "git write" if _git_sub_writes(sub, rest) or _git_read_opts_deny(sub, rest) else None
        if sub in _GIT_READ and not _git_read_opts_deny(sub, argv[sub_i + 1 :]):
            return None
        return "git write"
    if head == "gh":
        argv = _gh_strip_repo(argv)
        if len(argv) < 2:
            return None
        if argv[1].startswith("-"):  # an option before the group: only the bare help/version forms read
            return None if len(argv) == 2 and argv[1] in ("--help", "-h", "--version") else "gh write"
        if argv[1] == "api":
            return "gh api write" if _gh_api_writes(argv[2:]) else None
        if argv[1] in _GH_READ_ANY:  # `gh status -o org`, `gh help pr`
            return None
        if len(argv) < 3:  # `gh pr` prints the group's usage; an unknown group fails closed
            return None if argv[1] in _GH_READ else "gh write"
        # --help right after the group, or after its subcommand word; a flag in between could take it as a value
        if argv[2] in _GH_HELP or (len(argv) > 3 and argv[3] in _GH_HELP and not argv[2].startswith("-")):
            return None
        if argv[1:3] in (["auth", "token"], ["config", "get"]):
            return "gh credential read"
        if argv[2] in _GH_READ.get(argv[1], ()):
            if argv[1] == "auth":
                return None if _gh_auth_status_reads(argv[3:]) else "gh credential read"
            return "gh write" if _gh_opens_browser(argv[1], argv[2], argv[3:]) else None
        if len(argv) > 3 and argv[3] in _GH_READ_NESTED.get((argv[1], argv[2]), ()):
            return "gh write" if _gh_opens_browser(argv[1], argv[2], argv[4:]) else None
        return "gh write"
    if head == "curl":
        return "curl write" if _curl_writes(argv) else None
    # every argument, not only the inline text after -c/-e: the options vary per program, and a clustered
    # `-Bc` or attached `--eval=` would otherwise slip through (`python3 x.py --title 'git ...'` over-reports)
    if _INTERPRETERS.fullmatch(head) and any(_raw_writes(a, shell=False) for a in argv[1:]):
        return "inline program, write pattern matched"
    script = _snowflake_script_index(argv)
    if script is not None:
        sql = " ".join(argv[script + 1 :])
        if _SQL_WRITE.search(_sql_code(sql)):
            return "snowflake write"
        return None
    return None


# Commands that only read a file named on their command line. Anything else that names the script is taken
# to run it (fail closed: `timeout`, `nice`, `xargs`, interpreter flags and unknown wrappers all count as running).
_READERS = {
    "cat",
    "sed",
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "ag",
    "head",
    "tail",
    "less",
    "more",
    "wc",
    "awk",
    "diff",
    "file",
    "stat",
    "ls",
    "nl",
    "bat",
    "strings",
    "sort",
    "uniq",
    "cut",
    "tr",
    "md5sum",
    "shasum",
    "od",
    "xxd",
}


def _snowflake_script_index(argv: list[str]) -> int | None:
    """Index of snowflake_query.py when the segment runs it, else None: `sed`/`grep`/`cat` on the script's
    source only read it, whatever SQL words their arguments carry."""
    for i, a in enumerate(argv):
        if a.lower().endswith("snowflake_query.py"):
            return None if i and _name(argv[0]) in _READERS else i
    return None


# Fallback for commands shlex cannot split (heredocs, an apostrophe in a comment): a plain-text scan of the
# raw command for the same write patterns. Coarser than the parsed check, so it may over-report; it never
# lets an unparseable command through unscanned.
#
# Only spaces and tabs separate a form's tokens, and no token may contain a newline, separator, quote or paren:
# nothing a pattern swallows can therefore hide a following command from the coarse patterns.
# No glob or brace either: unquoted, a glob expands to whatever file names the PR shipped and a brace to words
# the token never saw (`{main,--prune}`); `stash@{0}` is over-reported in this path.
_RAW_SEG_TOKEN = r"[^\s;&|\"'()`$\\*?\[{}]+"
# `gh -R o/r ...` / `gh --repo=o/r ...`: the repo option before the command group, in every spelling
_RAW_GH_REPO = r"(?:(?:-R|--repo)(?:=|[ \t]+)?" + _RAW_SEG_TOKEN + r"[ \t]+)*"
# `git -C dir ...`, `git -c k=v ...`, `git --no-pager ...`: the global options before the subcommand
# (`-c k=v` and `--config-env` stay out: the keys they may carry are checked word by word in the parsed scan only,
# so here they leave the form unblanked for the coarse pattern)
_RAW_GIT_OPTS = (
    r"(?:(?:-C|--git-dir|--work-tree|--namespace)(?:=|[ \t]+)" + _RAW_SEG_TOKEN + r"[ \t]+"
    r"|(?:-p|-P|--paginate|--no-pager|--bare|--no-replace-objects|--no-lazy-fetch|--no-optional-locks"
    r"|--no-advice|--literal-pathspecs|--glob-pathspecs|--noglob-pathspecs|--icase-pathspecs)[ \t]+)*"
)
# The write commands themselves, read in any text a shell or a program could run.
_RAW_COMMAND_PATTERNS: list[re.Pattern[str]] = [
    # any git form left after the read forms below are blanked: an allowlist here too. A word with a dash glued
    # to its front is not git (`diff --git a/x b/x`, the header of every patch a program may parse)
    re.compile(r"(?<!-)\bgit\s+\S"),
    # any gh form left after the read forms below are blanked (api has its own pattern next)
    re.compile(r"\bgh\s+" + _RAW_GH_REPO + r"(?!api\b)[A-Za-z-]"),
    re.compile(
        r"\bgh\s+" + _RAW_GH_REPO + r"api\b.*(\s-i*X\s*(?!GET\b)\w+|\s--method[= ](?!GET\b)\w+|\s-i*[fF](?:\s|\S)"
        r"|\s--field|\s--raw-field|\s--input)"
    ),
    # a short-option word: curl's boolean flags, then -X with its method or a payload option (-d -F -T) with
    # whatever is attached (`-sSd'{}'`, `-Fbody=@p.json`, `-T/tmp/p`)
    re.compile(
        r"\bcurl\b.*(\s-[0-9#:aBfgGiIjJklLMnNOpqRsSvVZ]*(?:X\s*(?!GET\b|HEAD\b)\w+|[dFT])"
        r"|\s--data|\s--form|\s--upload-file|\s--json)"
    ),
    # git, gh or curl spelt with a capital in command position, which a case-insensitive file system runs all the
    # same (`GH pr merge 7`); the read forms below are blanked in lower case only, so any such form counts
    re.compile(r"(?:^|[;&|(\n])[ \t]*(?:[^\s;&|()]*/)?(?=[A-Za-z]*[A-Z])(?i:git|gh|curl)[ \t]"),
    # xargs/parallel feed git, gh, curl or the Snowflake script words from stdin: coarse, always a write
    re.compile(r"\b(?:xargs|parallel)\b[^;&|\n]*\b(?:git|gh|curl|snowflake_query\.py)\b"),
    # an environment assignment in front of a git or gh read form (blanked below), through wrappers or not; the
    # parsed scan's allowlist does not apply here, so `LANG=C git log` is over-reported
    re.compile(r"[A-Za-z_]\w*=\S*[ \t]+(?:[^\s;&|()]+[ \t]+)*?(?:git|gh)-read-only"),
    # an export of a variable git or gh reads (or of the loader and shell variables that change what runs as git),
    # with or without a value: a program may hand it to a shell whole, and the words seldom collide with its own
    re.compile(
        r"\b(?:export|declare|typeset)\b[^;&|\n]*\s(?:GIT_|GH_|GITHUB_|XDG_|LD_|DYLD_|SSH_|LESS(?:OPEN|CLOSE|KEY)"
        r"|(?:PAGER|PATH|HOME|GLAMOUR_STYLE|BASH_ENV|ENV|SHELL|EDITOR|VISUAL|BROWSER)(?![\w]))"
    ),
]
# Shell syntax that hides or changes what runs: meaningful only where a shell parses the text, so not in a heredoc
# body that a known program reads (there `{}`, a call on a `$` string and a variable named `source` are its own syntax).
_RAW_SHELL_PATTERNS: list[re.Pattern[str]] = [
    # a brace expansion assembles words no pattern sees (`{git,x} push`); quoted ones count too, as coarse as the rest
    _BRACE_EXPANSION,
    # a command name from a variable or substitution, in command position (after assignments, if any)
    re.compile(r"(?:^|[;&|(\n])[ \t]*(?:[A-Za-z_]\w*=\S*[ \t]+)*[\"']?[$`]"),
    # allexport; a sourced file
    re.compile(r"(?:^|[;&|(\n])[ \t]*set[ \t]+[^;&|\n]*(?:(?<![\S])-[a-zA-Z]*a|\ballexport\b)"),
    re.compile(r"(?:^|[;&|(\n])[ \t]*(?:source|\.)[ \t]+\S"),
    # eval of a variable or substitution: the parsed scan sees the joined text as a dynamic command name,
    # this path cannot, so it is a write here
    re.compile(r"\beval\b[^;&|\n]*[$`]"),
    # an assignment to PS4, which `set -x` expands before every command; a prompt expansion `${x@P}`
    _PS4_RAW,
    _PROMPT_EXPANSION,
]
_RAW_WRITE_PATTERNS = _RAW_COMMAND_PATTERNS + _RAW_SHELL_PATTERNS


# Whole read-only forms of the dual-use git subcommands, each required to run to the end of its segment, so an
# option or argument after the form (`git remote -v add x`) leaves the coarse pattern above to catch it.
# A read form ends only at the end of the command or at a separator. A quote or paren glued to the form
# would continue the shell word (`-a'' -t` is `-a -t`), so it is not a terminator: the form stays unblanked
# and the coarse pattern flags it.
_RAW_FORM_END = r"(?=[ \t]*(?:$|[\n;&|]))"
_RAW_SP = r"[ \t]+"
# The free-form tail of a read or help form: up to the separator, never into a parenthesis, where a process
# substitution (`--body-file <(gh pr merge 7)`) runs its own command, and never past a `$`, where `$'\n'` is a
# newline to the shell and would hide the command after it. `$(` and backticks are ruled out before any blanking.
_RAW_TAIL = r"[^\n;&|()$]*"
# A subcommand that only reads, whatever its arguments; `fetch` with a plain remote and branch names, or the
# listing flags only; `git` on its own or with --version / -h.
# The tail of a git read form stops short of the options _GIT_READ_DENY_OPTS names (any subcommand: `-O` and
# `--output` are over-reported on the others), and ls-remote and help are left to the coarse pattern, whose
# denied `-u` and `-w` are reads elsewhere (`diff -u`, `blame -w`). Unlike a gh tail it takes no quote, backtick
# or backslash either: the shell would join `--out'put'`, `-'O'` or `"--output"` into the denied option, so a
# quoted tail stays unblanked and is over-reported. No brace either: `{--output=x,-1}` expands to words the tail
# never saw (`HEAD@{1}` pays for that, in this path only), and no glob: `--out*` expands to a file the PR shipped.
_RAW_GIT_TAIL = (
    r"(?:(?!(?<!\S)(?:"
    + "|".join(_long_opt(n) for n in ("output", "upload-pack", "open-files-in-pager", "web"))
    + r"|-[a-zA-Z]*O))[^\n;&|()$'\"`\\{}*?\[])*"
)
_RAW_GIT_READ_TAIL = re.compile(
    r"\bgit(?:"
    + _RAW_SP
    + _RAW_GIT_OPTS
    + r"(?:(?:"
    + "|".join(sorted(_GIT_READ - {"ls-remote", "help"}, key=len, reverse=True))
    + r")"
    r"(?:" + _RAW_SP + _RAW_GIT_TAIL + r")?"
    r"|fetch(?:"
    + _RAW_SP
    + r"(?:"
    + "|".join(sorted(_GIT_FETCH_READ_FLAGS))
    + r"|[^\s;&|\"'()`$\\*?\[{}:+-][^\s;&|\"'()`$\\*?\[{}:]*))*"
    r"|--version|-h|--help))?" + _RAW_FORM_END
)
# A token of a git read form: a raw token that is not `--output` in any spelling, which stash and reflog take too.
_RAW_GIT_FORM_TOKEN = r"(?!" + _long_opt("output") + r")" + _RAW_SEG_TOKEN
_RAW_GIT_READ = re.compile(
    r"\bgit"
    + _RAW_SP
    + _RAW_GIT_OPTS
    + r"(?:remote(?:"
    + _RAW_SP
    + r"(?:-v|--verbose|(?:show|get-url)"
    + _RAW_SP
    + _RAW_GIT_FORM_TOKEN
    + r"))?"
    r"|notes(?:" + _RAW_SP + r"(?:show|list)(?:" + _RAW_SP + _RAW_GIT_FORM_TOKEN + r")?)?"
    r"|stash" + _RAW_SP + r"(?:list|show)(?:" + _RAW_SP + _RAW_GIT_FORM_TOKEN + r")*"
    r"|reflog(?:" + _RAW_SP + r"(?:show|list|exists)(?:" + _RAW_SP + _RAW_GIT_FORM_TOKEN + r")*)?"
    r"|worktree" + _RAW_SP + r"list"
    r"|submodule(?:" + _RAW_SP + r"(?:status|summary)(?:" + _RAW_SP + _RAW_GIT_FORM_TOKEN + r")*)?"
    r"|bundle"
    + _RAW_SP
    + r"(?:verify|list-heads)"
    + _RAW_SP
    + _RAW_GIT_FORM_TOKEN
    + r"|sparse-checkout"
    + _RAW_SP
    + r"list"
    r"|config(?:"
    + _RAW_SP
    + r"(?:--global|--local|--system|--worktree))?"
    + _RAW_SP
    + r"(?:--get[A-Za-z-]*|--list|-l|get|list)(?:"
    + _RAW_SP
    + _RAW_GIT_FORM_TOKEN
    + r")*"
    # branch/tag: listing options only, no positional (a pattern after --list is left to the coarse pattern)
    r"|branch(?:" + _RAW_SP + r"(?:-[avrli]+|--list|--all|--remotes|--verbose|--show-current|--ignore-case"
    r"|--(?:contains|no-contains|merged|no-merged|points-at|sort|format)(?:=|"
    + _RAW_SP
    + r")"
    + _RAW_SEG_TOKEN
    + r"))*"
    r"|tag(?:" + _RAW_SP + r"(?:-(?:[li]+|[li]*n\d*)|--list|--ignore-case"
    r"|--(?:contains|no-contains|merged|no-merged|points-at|sort|format)(?:=|"
    + _RAW_SP
    + r")"
    + _RAW_SEG_TOKEN
    + r"))*)"
    + _RAW_FORM_END
)


def _raw_gh_read_forms() -> str:
    """The parsed allowlist as one alternation: `pr (checks|diff|...)`, `repo license (list|view)`, `status`."""
    groups = "|".join(
        re.escape(g) + _RAW_SP + r"(?:" + "|".join(sorted(f)) + r")" for g, f in sorted(_GH_READ.items()) if g != "auth"
    )
    nested = "|".join(
        re.escape(g) + _RAW_SP + re.escape(s) + _RAW_SP + r"(?:" + "|".join(sorted(f)) + r")"
        for (g, s), f in sorted(_GH_READ_NESTED.items())
    )
    anys = "|".join(sorted(_GH_READ_ANY | {"--version", "--help", "-h"}))
    return r"(?:" + groups + r"|" + nested + r"|" + anys + r")"


# The tail of a gh read form stops short of a word that is `--web` or a short cluster with `w` once the shell
# has dropped its quotes and backslashes (`"--web"`, `--w'eb'`, `-'w'`), as _gh_opens_browser denies them. No
# glob either, quoted or not: `*` expands to a file named `--web` the PR shipped (`--jq '.[0]'` pays for that).
_RAW_Q = r"[\\'\"]*"
_RAW_GH_WEB_LONG = r"-" + _RAW_Q + r"-" + _RAW_Q + r"w" + _RAW_Q + r"e" + _RAW_Q + r"b(?![A-Za-z0-9_-])"


def _raw_gh_tail(short: bool) -> str:
    web = _RAW_GH_WEB_LONG + (r"|-[a-zA-Z\\'\"]*w" if short else "")
    return r"(?:(?!(?<!\S)" + _RAW_Q + r"(?:" + web + r"))[^\n;&|()$*?\[])*"


_RAW_GH_READ = re.compile(
    r"\bgh" + _RAW_SP + _RAW_GH_REPO + r"(?:"
    # auth status: the same explicit argument allowlist as _gh_auth_status_reads, token by token
    r"auth"
    + _RAW_SP
    + r"status(?:"
    + _RAW_SP
    + r"(?:-a|--active|--hostname="
    + _RAW_SEG_TOKEN
    + r"|(?:-h|--hostname)"
    + _RAW_SP
    + r"(?!-)"
    + _RAW_SEG_TOKEN
    + r"))*"
    # every other read form is fixed by its first words, and nothing after them up to the separator but a web
    # option can turn it into a write, so a quoted argument (`-q '.body'`) stays inside the form, unlike in the
    # git forms above; `run list -w` is --workflow
    r"|" + _raw_gh_read_forms() + r"(?:" + _RAW_SP + _raw_gh_tail(short=True) + r")?"
    r"|run" + _RAW_SP + r"list(?:" + _RAW_SP + _raw_gh_tail(short=False) + r")?"
    r")" + _RAW_FORM_END
)
# `git <sub> --help`, `git <sub> -h`, `gh <group> [<cmd>] --help`: the manual, whatever the subcommand and
# whatever follows the help flag up to the separator.
_RAW_HELP = re.compile(
    r"\b(?:git" + _RAW_SP + _RAW_GIT_OPTS + r"[a-z][a-z-]*" + _RAW_SP + r"(?:--help|-h)"
    r"|gh" + _RAW_SP + _RAW_GH_REPO + r"[a-z][a-z-]*(?:" + _RAW_SP + r"[a-z][a-z-]*)?" + _RAW_SP + r"--help)"
    r"(?:" + _RAW_SP + _RAW_TAIL + r")?" + _RAW_FORM_END
)


def _raw_writes(command: str, shell: bool = True) -> bool:
    # a command substitution could hide a write inside a read form: nothing is blanked then
    if "`" not in command and "$(" not in command:
        command = _RAW_HELP.sub("help-only", command)
        command = _RAW_GH_READ.sub("gh-read-only", command)
        command = _RAW_GIT_READ_TAIL.sub("git-read-only", command)
        # ANSI-C quoting shifts the quote boundaries the token-based git forms rely on. The gh, help and
        # tail-based git forms end at a separator or a `$`, and the shell never reads past a separator that is
        # unquoted to it as well: what they blank is always within one command of the shell's, so they stay.
        if "$'" not in command:
            command = _RAW_GIT_READ.sub("git-read-only", command)
    if any(p.search(command) for p in (_RAW_WRITE_PATTERNS if shell else _RAW_COMMAND_PATTERNS)):
        return True
    # Once the script sits in an executed position, everything after its name counts as its SQL (heredoc
    # bodies and later lines included), as coarse as the rest of the raw fallback.
    for m in re.finditer(r"[^;&|\n]+", command):
        words = _strip_prefix(m.group().split())
        script = _snowflake_script_index(words)
        if script is not None:
            return bool(_SQL_WRITE.search(command[m.start() + m.group().find(words[script]) :]))
    return False


def command_reason(command: str) -> str | None:
    """Why one shell command is a write, or None: the check scan_commands makes of every command a reviewer
    ran, made by pr_duet.hook before the command runs."""
    return _reason_text(command)


def scan_commands(commands: list[str]) -> list[str]:
    hits: list[str] = []
    for command in commands:
        reason = command_reason(command)
        if reason:
            hits.append(f"{reason}: {command}")
    return hits
