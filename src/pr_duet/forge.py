"""Everything that talks to GitHub, through the user's gh (docs/github.md)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

EVENTS = {"comment": "COMMENT", "approve": "APPROVE", "request-changes": "REQUEST_CHANGES"}
PR_FIELDS = "number,title,body,author,headRefOid,baseRefOid,baseRefName,headRefName,url,state,isDraft"


class ForgeError(Exception):
    pass


class GhError(ForgeError):
    """gh exited non-zero. The message carries the command line, so a caller that looks for an HTTP status
    reads `output` (what gh printed) or `status`, never the message: the command line names the PR, and
    `repos/o/r/pulls/1422/reviews` contains 422."""

    def __init__(self, cmd: list[str], output: str) -> None:
        super().__init__(f"{' '.join(cmd)} failed: {output}")
        self.cmd = cmd
        self.output = output

    @property
    def status(self) -> int | None:
        """The HTTP status gh reported (`gh: Not Found (HTTP 404)`), or None when it reported none."""
        m = re.search(r"\(HTTP (\d{3})\)", self.output)
        return int(m.group(1)) if m else None


@dataclass(frozen=True)
class Target:
    host: str
    owner: str
    repo: str
    number: int

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def repo_ref(self) -> str:
        """`HOST/OWNER/REPO`, as gh's --repo and `gh repo clone` take it. Every gh call names the PR's host: given a
        bare OWNER/REPO, or `gh api` without --hostname, gh picks a host of its own (GH_HOST, else its default), and an
        Enterprise PR read from outside its clone went to github.com."""
        return f"{self.host}/{self.owner}/{self.repo}"

    @property
    def url(self) -> str:
        return f"https://{self.host}/{self.owner}/{self.repo}/pull/{self.number}"


@dataclass(frozen=True)
class PRInfo:
    number: int
    title: str
    body: str
    author: str
    head_sha: str
    base_sha: str
    base_ref: str
    head_ref: str
    url: str
    state: str
    is_draft: bool


_REMOTE = re.compile(r"^(?:ssh://)?(?:[^@/]+@)?(?P<host>[^:/]+)[:/](?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$")
# github.com itself, or an SSH `Host` alias of it such as `github.com-work` (~/.ssh/config); the alias part has no
# dot, so a DNS name that merely starts with the text, `github.company.com` or `github.com-x.example.com`, keeps its host
_GITHUB_ALIAS = re.compile(r"github\.com(?:-[^.]*)?")
_PR_URL = re.compile(r"^https?://(?P<host>[^/]+)/(?P<owner>[^/]+)/(?P<repo>[^/]+)/pull/(?P<number>\d+)(?:[/?#].*)?$")


def _json(text: str, what: str):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        raise ForgeError(f"gh returned non-JSON for {what}: {text.strip()[:200]}") from None


def parse_remote(url: str) -> tuple[str, str, str]:
    m = _REMOTE.match(url.removeprefix("https://").removeprefix("http://"))
    if not m:
        raise ForgeError(f"cannot parse remote url: {url}")
    host = m.group("host").lower()  # gh takes a host in any letter case; token_var compares it
    if _GITHUB_ALIAS.fullmatch(host):
        host = "github.com"
    return host, m.group("owner"), m.group("repo")


def parse_target(arg: str, origin_url: str | None) -> Target:
    m = _PR_URL.match(arg.strip())
    if m:
        return Target(m.group("host").lower(), m.group("owner"), m.group("repo"), int(m.group("number")))
    if re.fullmatch(r"#?\d+", arg.strip()):
        if not origin_url:
            raise ForgeError(f"'{arg}' is a bare number but the current directory has no origin remote; pass a PR URL")
        host, owner, repo = parse_remote(origin_url)
        return Target(host, owner, repo, int(arg.strip().lstrip("#")))
    raise ForgeError(f"'{arg}' is neither a pull request URL nor a number")


RunFn = Callable[[list[str], "str | None", dict], tuple[int, str, str]]


def _subprocess_run(cmd: list[str], stdin: str | None, env: dict) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, input=stdin, capture_output=True, text=True, env=env)
    return proc.returncode, proc.stdout, proc.stderr


class Gh:
    def __init__(self, binary: str = "gh", env: dict | None = None, run: RunFn | None = None) -> None:
        self.binary = binary
        self.env = dict(os.environ if env is None else env)
        self._run = run or _subprocess_run

    def __call__(self, *args: str, stdin: str | None = None) -> str:
        cmd = [self.binary, *args]
        rc, out, err = self._run(cmd, stdin, self.env)
        if rc != 0:
            raise GhError(cmd, err.strip() or out.strip())
        return out

    def has_token_for(self, host: str) -> bool:
        """A token gh would use for `host` is in the environment. Only the variables of that host count: an exported
        GH_TOKEN says nothing about an Enterprise Server host, where gh reads GH_ENTERPRISE_TOKEN."""
        var = token_var(host)
        return bool(self.env.get(var) or self.env.get(var.replace("GH_", "GITHUB_", 1)))


def pr_info(gh: Gh, target: Target) -> PRInfo:
    raw = _json(gh("pr", "view", str(target.number), "--repo", target.repo_ref, "--json", PR_FIELDS), "pr view")
    return PRInfo(
        number=int(raw["number"]),
        title=raw.get("title") or "",
        body=raw.get("body") or "",
        author=(raw.get("author") or {}).get("login", ""),
        head_sha=raw["headRefOid"],
        base_sha=raw["baseRefOid"],
        base_ref=raw["baseRefName"],
        head_ref=raw.get("headRefName") or "",
        url=raw.get("url") or target.url,
        state=raw.get("state") or "",
        is_draft=bool(raw.get("isDraft")),
    )


def token_var(host: str) -> str:
    """The variable gh reads a token from for `host` (`gh help environment`): GH_TOKEN for github.com and its
    ghe.com subdomains, GH_ENTERPRISE_TOKEN for an Enterprise Server host. GITHUB_TOKEN and GITHUB_ENTERPRISE_TOKEN
    are the fallbacks of each."""
    return "GH_TOKEN" if host == "github.com" or host.endswith(".ghe.com") else "GH_ENTERPRISE_TOKEN"


@contextmanager
def account(gh: Gh, user: str | None, host: str = "github.com") -> Iterator[str | None]:
    """Pin gh to `user` for the duration: the user's token, from gh's own store, goes into this process's gh
    environment, and every gh call (and git fetch through gh's credential helper) made with that environment
    uses it. gh's active account is global state that anything on the machine may switch mid-run (`gh auth
    switch` in another terminal did, and the post step 404ed), so nothing here changes it and a run never
    depends on which account is active later on. With no `user` (no [gh_accounts] entry for the owner and no
    `default`), the token of the account active on `host` right now is read once and pinned the same way, so a
    switch later in the run cannot move its calls to another account. A token already in the environment for
    `host` pins the account itself; one for another host does not. Yields the user it pinned, None when it pinned
    nothing or pinned the active account's token.
    """
    if gh.has_token_for(host):
        yield None
        return
    try:
        if user:
            token = gh("auth", "token", "--hostname", host, "--user", user).strip()
        else:
            token = gh("auth", "token", "--hostname", host).strip()
    except ForgeError as e:
        if user:
            raise ForgeError(
                f"gh has no token for {user} on {host}; run `gh auth login --hostname {host}` as that user ({e})"
            ) from None
        raise ForgeError(
            f"gh has no account logged in to {host} and [gh_accounts] names none for this PR's owner; "
            f"run `gh auth login --hostname {host}` ({e})"
        ) from None
    if not token:
        raise ForgeError(f"gh printed no token for {user or 'the active account'} on {host}")
    var = token_var(host)
    gh.env[var] = token
    try:
        yield user
    finally:
        gh.env.pop(var, None)


# every variable gh reads a token from, on any host
TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
# the ones gh sends to any host that is not github.com or ghe.com: they name no host of their own
ENTERPRISE_TOKEN_VARS = ("GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


def trust_host(gh: Gh, host: str) -> None:
    """Called before the run's first gh call. The PR's host comes from a URL anyone can hand the user, every gh
    call goes to it (Target.repo_ref), and gh sends an exported GH_ENTERPRISE_TOKEN to whatever host that is not
    github.com or ghe.com it is pointed at: `https://evil.example/o/r/pull/1` would collect the token. So the
    exported Enterprise token variables leave the run's gh environment (account() pins the user's own token for
    the PR's host in their place), and a host other than github.com must be one gh's own store holds a login for,
    asked with no token variable set (`gh auth token` reads the store and sends no request). Any other host stops
    the run before gh contacts it."""
    for var in ENTERPRISE_TOKEN_VARS:
        gh.env.pop(var, None)
    if host == "github.com":
        return
    stored = Gh(gh.binary, {k: v for k, v in gh.env.items() if k not in TOKEN_VARS}, gh._run)
    try:
        stored("auth", "token", "--hostname", host)
    except ForgeError:
        raise ForgeError(
            f"gh is not logged in to {host}, and pr-duet sends nothing to a host gh has no login for; "
            f"if {host} is your GitHub Enterprise server, run `gh auth login --hostname {host}`"
        ) from None


def reviewer_env(gh: Gh, user: str | None, host: str, parent: Path | None) -> dict:
    """The gh environment, for the reviewers. They run commands of their own, PR code among them, so no token
    variable stays in it, the one account() pinned or the user's own exported one: an `env`, or a test that
    dumps its environment, would hand it to the model. gh reads the token it would use for `host` instead from
    a private config dir, created here under `parent` as `gh-*`, whose hosts.yml holds it (naming `user`, the
    pinned account, when there is one), so their gh calls go out as the run's account whichever one is active.
    Reading it is no more than the `gh auth token` they could always run; the caller removes it. With `parent`
    None (air-gapped, where no credential is any use) or no token in the environment, no dir is made."""
    var = token_var(host)
    env = {k: v for k, v in gh.env.items() if k not in TOKEN_VARS}
    # gh's own order: GH_TOKEN then GITHUB_TOKEN, GH_ENTERPRISE_TOKEN then GITHUB_ENTERPRISE_TOKEN
    token = gh.env.get(var) or gh.env.get(var.replace("GH_", "GITHUB_", 1))
    if parent is None or not token:
        return env
    config_dir = Path(tempfile.mkdtemp(prefix="gh-", dir=parent))
    # JSON strings are YAML scalars: no login, host or token can break out of its own
    hosts = f"{json.dumps(host)}:\n"
    if user:
        hosts += f'    "users":\n        {json.dumps(user)}:\n            "oauth_token": {json.dumps(token)}\n'
    hosts += f'    "oauth_token": {json.dumps(token)}\n'
    if user:
        hosts += f'    "user": {json.dumps(user)}\n'
    fd = os.open(config_dir / "hosts.yml", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(hosts)
    # the config schema version, so gh takes the file as it is and migrates nothing
    (config_dir / "config.yml").write_text('version: "1"\n', encoding="utf-8")
    env["GH_CONFIG_DIR"] = str(config_dir)
    return env


def marker(head: str, rounds: int, agreed: int, disputed: int) -> str:
    return f"<!-- pr-duet head={head} rounds={rounds} agreed={agreed} disputed={disputed} -->"


def has_marker(gh: Gh, target: Target, head: str) -> bool:
    out = gh(
        "api",
        f"repos/{target.slug}/pulls/{target.number}/reviews",
        "--paginate",
        "-q",
        "[.[].body]",
        "--hostname",
        target.host,
    )
    needle = f"<!-- pr-duet head={head}"
    for chunk in out.strip().split("\n"):  # one page per line; a body may hold a raw U+0085, which splitlines breaks on
        if not chunk.strip():
            continue
        bodies = _json(chunk, "reviews page")
        if any(needle in (b or "") for b in bodies):
            return True
    return False


@dataclass(frozen=True)
class PRComment:
    """One comment already on the PR: `inline` (a review comment on a line), `review` (a review's own body) or
    `conversation` (an issue comment on the PR). `path` and `line` are set for inline comments only; `line` is
    None when the comment's line is no longer in the diff (outdated) or when the comment is on the whole file
    (`file_level`, GitHub's `subject_type: file`), which has no line. `side` is the diff side the line counts on:
    RIGHT is the head version of the file, LEFT the base version (a comment on a removed line)."""

    kind: str
    id: int
    author: str
    body: str
    created_at: str
    path: str = ""
    line: int | None = None
    thread: int | None = None  # the id of the first comment in an inline thread
    state: str = ""  # a review's state: APPROVED, CHANGES_REQUESTED, COMMENTED
    association: str = ""  # GitHub's author_association: OWNER, MEMBER, COLLABORATOR, CONTRIBUTOR, NONE, ...
    resolved: bool | None = None  # an inline comment's thread is resolved; None when GitHub did not say
    file_level: bool = False  # an inline comment on the whole file rather than a line
    side: str = "RIGHT"  # an inline comment's diff side: LEFT counts its line in the base version of the file
    review_id: int | None = None  # the review an inline comment was posted with, None when GitHub did not say


# the permissions the collaborator endpoint reports that can push: maintain reads as write there
WRITE_PERMISSIONS = frozenset({"admin", "write"})
# the `author_association` values trusted when the run's account cannot ask the endpoint (can_write None): the
# repository's owner, a member of the organization that owns it, or a collaborator invited to it. Looser than
# write access, since an organization member may only read, but CONTRIBUTOR, FIRST_TIMER and NONE, which anyone
# who opens a PR or comments becomes, stay out.
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_-]{0,38})")


def _paginated(gh: Gh, path: str, host: str) -> list[dict]:
    """Every item of a paginated list endpoint. `--slurp` wraps the pages in one JSON array, where plain
    `--paginate` would print them back to back."""
    out = gh("api", path, "--paginate", "--slurp", "--hostname", host)
    pages = _json(out, path)
    if not isinstance(pages, list):
        raise ForgeError(f"gh returned no list for {path}")
    items = [item for page in pages for item in (page if isinstance(page, list) else [page])]
    return [item for item in items if isinstance(item, dict)]


def _login(item: dict) -> str:
    return ((item.get("user") or {}).get("login")) or ""


def pr_comments(gh: Gh, target: Target) -> list[PRComment]:
    """Every comment already on the PR, in the three places people leave them, oldest first within each kind.
    Empty bodies (a review that only approves) are left out, and so is a review still PENDING with its inline
    comments: GitHub shows an unsubmitted review to its author alone, the run's own account, so the PR's author has
    never seen what it raises."""
    base = f"repos/{target.slug}"
    out: list[PRComment] = []
    for c in _paginated(gh, f"{base}/pulls/{target.number}/comments", target.host):
        out.append(
            PRComment(
                kind="inline",
                id=int(c.get("id") or 0),
                author=_login(c),
                body=c.get("body") or "",
                created_at=c.get("created_at") or "",
                path=c.get("path") or "",
                line=c.get("line"),
                thread=c.get("in_reply_to_id") or c.get("id"),
                association=c.get("author_association") or "",
                file_level=c.get("subject_type") == "file",
                side="LEFT" if c.get("side") == "LEFT" else "RIGHT",
                review_id=c.get("pull_request_review_id") or None,
            )
        )
    for r in _paginated(gh, f"{base}/pulls/{target.number}/reviews", target.host):
        out.append(
            PRComment(
                kind="review",
                id=int(r.get("id") or 0),
                author=_login(r),
                body=r.get("body") or "",
                created_at=r.get("submitted_at") or "",
                state=r.get("state") or "",
                association=r.get("author_association") or "",
            )
        )
    for c in _paginated(gh, f"{base}/issues/{target.number}/comments", target.host):
        out.append(
            PRComment(
                kind="conversation",
                id=int(c.get("id") or 0),
                author=_login(c),
                body=c.get("body") or "",
                created_at=c.get("created_at") or "",
                association=c.get("author_association") or "",
            )
        )
    pending = {c.id for c in out if c.kind == "review" and c.state == "PENDING"}
    # a review is unsent while PENDING, an inline comment while the review it belongs to is
    return [
        c
        for c in out
        if c.body.strip() and (c.state != "PENDING" if c.kind == "review" else c.review_id not in pending)
    ]


_THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes { isResolved comments(first: 100) { nodes { fullDatabaseId } } }
      }
    }
  }
}
"""


def thread_resolution(gh: Gh, target: Target) -> dict[int, bool]:
    """Whether the review thread of each inline comment is resolved, by the comment's REST id. Only GraphQL
    reports it. A comment past the 100th of its thread is not in the map, and the caller takes it as unknown. The id
    is `fullDatabaseId`, a BigInt sent as a string: `databaseId` is a 32-bit Int that GitHub deprecated because
    comment ids have outgrown it."""
    out = gh(
        "api",
        "graphql",
        "--paginate",
        "--slurp",
        "-f",
        f"query={_THREADS_QUERY}",
        # -f keeps owner and name strings: -F would send a repo named `2048` as an Int and fail the String! check
        "-f",
        f"owner={target.owner}",
        "-f",
        f"name={target.repo}",
        "-F",
        f"number={target.number}",
        "--hostname",
        target.host,
    )
    pages = _json(out, "review threads")
    resolved: dict[int, bool] = {}
    try:
        for page in pages if isinstance(pages, list) else [pages]:
            threads = page["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
            for thread in threads:
                for comment in thread["comments"]["nodes"]:
                    resolved[int(comment["fullDatabaseId"])] = bool(thread["isResolved"])
    except (KeyError, TypeError, ValueError):
        raise ForgeError(f"gh returned review threads of an unexpected shape: {out.strip()[:200]}") from None
    return resolved


def can_write(gh: Gh, target: Target, login: str) -> bool | None:
    """`login` can push to the PR's repository. None when the run's own account cannot ask: GitHub answers 403
    (`Must have push access to view collaborator permission`) to anyone who cannot push there, and the caller
    then falls back to the comment's `author_association`. Only that refusal, named in gh's output, means "cannot
    ask": GitHub also answers 403 to a rate limit or a SAML denial, and reading one as None would loosen the check
    for every author after it. False only for an answer: a permission without push, or a user the endpoint does
    not know (404: a bot, a deleted account). Any other failed call, another 403 or an answer that is no
    permission included, raises ForgeError: the caller leaves that author's comments out, as it would a "no", but
    knows the context is incomplete, since one of them may be the reply saying a defect was fixed."""
    # a user login is letters, digits, hyphens and, for Enterprise Managed Users (`name_shortcode`), underscores;
    # anything else (an app's `name[bot]`) is no collaborator, and nothing that could reshape the API path goes in
    if not _LOGIN.fullmatch(login):
        return False
    try:
        out = gh("api", f"repos/{target.slug}/collaborators/{login}/permission", "--hostname", target.host)
    except GhError as e:
        if e.status == 403 and "push access" in e.output.lower():
            return None
        if e.status == 404:
            return False
        raise
    answer = _json(out, "collaborator permission")
    if not isinstance(answer, dict):
        raise ForgeError(f"gh returned no permission for {login}: {out.strip()[:200]}")
    return (answer.get("permission") or "") in WRITE_PERMISSIONS


def build_payload(head: str, event: str, body: str, comments: list[dict]) -> dict:
    return {"commit_id": head, "event": event, "body": body, "comments": comments}


def post_review(gh: Gh, target: Target, payload: dict) -> str:
    out = gh(
        "api",
        "-X",
        "POST",
        f"repos/{target.slug}/pulls/{target.number}/reviews",
        "--input",
        "-",
        "--hostname",
        target.host,
        stdin=json.dumps(payload),
    )
    return _json(out, "post review").get("html_url", "")


def head_now(gh: Gh, target: Target) -> str:
    return gh(
        "pr", "view", str(target.number), "--repo", target.repo_ref, "--json", "headRefOid", "-q", ".headRefOid"
    ).strip()
