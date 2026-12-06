import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from conftest import FakeGhRun as FakeRun
from pr_duet.forge import (
    EVENTS,
    TOKEN_VARS,
    ForgeError,
    Gh,
    GhError,
    PRComment,
    PRInfo,
    Target,
    account,
    build_payload,
    can_write,
    has_marker,
    head_now,
    marker,
    parse_remote,
    parse_target,
    post_review,
    pr_comments,
    pr_info,
    reviewer_env,
    thread_resolution,
    token_var,
    trust_host,
)


def gh_with(responses, env=None) -> tuple[Gh, FakeRun]:
    run = FakeRun(responses)
    # a private HOME per test keeps every gh call away from the user's real gh configuration
    return Gh(binary="gh", env=env or {"HOME": tempfile.mkdtemp(prefix="pr-duet-test-home-")}, run=run), run


@pytest.mark.parametrize(
    "url, expected",
    [
        ("git@github.com:me/pr-duet.git", ("github.com", "me", "pr-duet")),
        ("git@github.com-work:acme-corp/app.git", ("github.com", "acme-corp", "app")),
        ("https://github.com/acme-corp/app", ("github.com", "acme-corp", "app")),
        ("ssh://git@github.com/o/r.git", ("github.com", "o", "r")),
        ("https://ghe.example.com/o/r.git", ("ghe.example.com", "o", "r")),
        ("git@GitHub.com-WORK:o/r.git", ("github.com", "o", "r")),
        ("https://GitHub.COM/o/r.git", ("github.com", "o", "r")),
        ("ssh://git@github.com-work/o/r.git", ("github.com", "o", "r")),
        # Enterprise hosts that only share the text prefix keep their own name
        ("https://github.comcast.com/o/r.git", ("github.comcast.com", "o", "r")),
        ("git@github.comcast.com:o/r.git", ("github.comcast.com", "o", "r")),
        ("https://GitHub.Company.com/o/r", ("github.company.com", "o", "r")),
        ("git@github.company.com:o/r.git", ("github.company.com", "o", "r")),
        ("https://github.com-foo.example.com/o/r.git", ("github.com-foo.example.com", "o", "r")),
        ("ssh://git@github.com-foo.example.com/o/r.git", ("github.com-foo.example.com", "o", "r")),
    ],
)
def test_parse_remote(url, expected):
    assert parse_remote(url) == expected


def test_parse_target_url_and_number():
    t = parse_target("https://github.com/acme/app/pull/42", None)
    assert t == Target("github.com", "acme", "app", 42)
    assert t.slug == "acme/app"
    assert t.url == "https://github.com/acme/app/pull/42"
    assert parse_target("https://github.com/o/r/pull/5/files", None).number == 5
    assert parse_target("https://github.com/o/r/pull/5#issuecomment-1", None).number == 5
    assert parse_target("https://github.com/o/r/pull/5?diff=unified", None).number == 5
    assert parse_target("12", "git@github.com-work:acme-corp/app.git") == Target("github.com", "acme-corp", "app", 12)
    assert parse_target("12", "git@github.comcast.com:o/r.git") == Target("github.comcast.com", "o", "r", 12)
    assert parse_target("#12", "git@github.com:o/r.git").number == 12


@pytest.mark.parametrize(
    "arg, origin",
    [
        ("12", None),
        ("abc", "git@github.com:o/r.git"),
        ("https://github.com/o/r/issues/3", None),
        ("https://github.com/o/r", None),
    ],
)
def test_parse_target_rejects(arg, origin):
    with pytest.raises(ForgeError):
        parse_target(arg, origin)


def test_gh_raises_on_failure():
    gh, run = gh_with({"api x": (1, "", "HTTP 404: Not Found")})
    with pytest.raises(ForgeError, match="HTTP 404"):
        gh("api", "x")
    assert run.calls[0][0][0] == "gh"


def test_gh_error_keeps_what_gh_printed_apart_from_the_command_line():
    # The command line names the PR: a check for a status must read gh's own text, not the whole message.
    gh, _ = gh_with({"api repos/o/r/pulls/1422/reviews": (1, "", 'gh: Forbidden (HTTP 403)\n{"message":"x"}')})
    with pytest.raises(GhError) as info:
        gh("api", "repos/o/r/pulls/1422/reviews")
    e = info.value
    assert (
        e.output.startswith("gh: Forbidden")
        and e.status == 403
        and e.cmd[1:3] == ["api", "repos/o/r/pulls/1422/reviews"]
    )
    assert str(e) == 'gh api repos/o/r/pulls/1422/reviews failed: gh: Forbidden (HTTP 403)\n{"message":"x"}'
    gh, _ = gh_with({"api x": (1, "", "network is unreachable")})
    with pytest.raises(GhError) as info:
        gh("api", "x")
    assert info.value.status is None


PR_JSON = {
    "number": 7,
    "title": "Fix retry",
    "body": None,
    "author": {"login": "someone"},
    "headRefOid": "a" * 40,
    "baseRefOid": "b" * 40,
    "baseRefName": "master",
    "headRefName": "fix/retry",
    "url": "https://github.com/o/r/pull/7",
    "state": "OPEN",
    "isDraft": False,
}


def test_pr_info_handles_null_body():
    gh, run = gh_with({"pr view 7 --repo github.com/o/r --json": (0, json.dumps(PR_JSON), "")})
    info = pr_info(gh, Target("github.com", "o", "r", 7))
    assert info == PRInfo(
        7,
        "Fix retry",
        "",
        "someone",
        "a" * 40,
        "b" * 40,
        "master",
        "fix/retry",
        "https://github.com/o/r/pull/7",
        "OPEN",
        False,
    )


def test_pr_info_non_json_raises_forge_error():
    gh, _ = gh_with({"pr view 7 --repo github.com/o/r --json": (0, "not json", "")})
    with pytest.raises(ForgeError, match="non-JSON"):
        pr_info(gh, Target("github.com", "o", "r", 7))


def test_account_pins_the_users_token_for_the_duration():
    # the active gh account is global state anything on the machine may switch mid-run (a `gh auth switch`
    # in another terminal 404ed the post step of a live run), so the run never reads or changes it: it
    # takes the user's token from gh's store and every call carries it
    gh, run = gh_with({"auth token --hostname github.com --user me": (0, "tok-me\n", ""), "api x": (0, "", "")})
    with account(gh, "me"):
        gh("api", "x")
        assert gh.env["GH_TOKEN"] == "tok-me"
    assert run.tokens() == ["tok-me"]
    assert run.switches() == [] and not any(c[1:3] == ["api", "user"] for c, _ in run.calls)
    assert "GH_TOKEN" not in gh.env


def test_account_uses_the_enterprise_variable_for_another_host():
    gh, run = gh_with({"auth token --hostname ghe.example.com --user me": (0, "tok\n", "")})
    with account(gh, "me", "ghe.example.com"):
        assert gh.env["GH_ENTERPRISE_TOKEN"] == "tok" and "GH_TOKEN" not in gh.env
    assert "GH_ENTERPRISE_TOKEN" not in gh.env


def test_account_skips_when_a_token_is_exported():
    for user in ("me", None):
        gh, run = gh_with({}, env={"GH_TOKEN": "x"})
        with account(gh, user) as pinned:
            assert pinned is None
        assert run.calls == [] and gh.env["GH_TOKEN"] == "x"


@pytest.mark.parametrize("host, var", [("github.com", "GH_TOKEN"), ("ghe.example.com", "GH_ENTERPRISE_TOKEN")])
def test_account_without_a_user_pins_the_active_account_once(host, var):
    # no [gh_accounts] entry and no default: the active account's token is read once and pinned, so a
    # `gh auth switch` later in the run cannot move the post to another account
    gh, run = gh_with({f"auth token --hostname {host}": (0, "tok-active\n", ""), "api x": (0, "", "")})
    with account(gh, None, host) as pinned:
        assert pinned is None and gh.env[var] == "tok-active"
        gh("api", "x")
        gh("api", "x")
    assert [c[1:] for c, _ in run.calls].count(["auth", "token", "--hostname", host]) == 1
    assert not any("--user" in c for c, _ in run.calls) and run.switches() == []
    assert var not in gh.env


def test_account_without_a_user_fails_fast_when_gh_has_no_login():
    gh, _ = gh_with({"auth token": (1, "", "no oauth token found for github.com")})
    with pytest.raises(ForgeError, match="no account logged in to github.com.*gh auth login"):
        with account(gh, None):
            pass
    assert "GH_TOKEN" not in gh.env


@pytest.mark.parametrize(
    "exported, host, pinned",
    [
        ("GH_TOKEN", "ghe.example.com", "GH_ENTERPRISE_TOKEN"),
        ("GITHUB_TOKEN", "ghe.example.com", "GH_ENTERPRISE_TOKEN"),
        ("GH_ENTERPRISE_TOKEN", "github.com", "GH_TOKEN"),
        ("GH_ENTERPRISE_TOKEN", "acme.ghe.com", "GH_TOKEN"),
    ],
)
def test_account_pins_the_user_when_the_exported_token_is_for_another_host(exported, host, pinned):
    # gh reads GH_TOKEN/GITHUB_TOKEN for github.com and ghe.com subdomains only, GH_ENTERPRISE_TOKEN for an
    # Enterprise Server host only (`gh help environment`): a token exported for one says nothing about the other,
    # and skipping the pin left the run on whichever account gh had active for the PR's host
    gh, run = gh_with({f"auth token --hostname {host} --user me": (0, "tok-me\n", "")}, env={exported: "x"})
    with account(gh, "me", host) as user:
        assert user == "me" and gh.env[pinned] == "tok-me" and gh.env[exported] == "x"
    assert pinned not in gh.env and gh.env[exported] == "x"


@pytest.mark.parametrize(
    "exported, host",
    [
        ("GH_ENTERPRISE_TOKEN", "ghe.example.com"),
        ("GITHUB_ENTERPRISE_TOKEN", "ghe.example.com"),
        ("GH_TOKEN", "acme.ghe.com"),
    ],
)
def test_account_skips_when_the_exported_token_is_for_the_host(exported, host):
    gh, run = gh_with({}, env={exported: "x"})
    with account(gh, "me", host) as user:
        assert user is None
    assert run.calls == []


def test_token_var_and_host_case():
    assert [token_var(h) for h in ("github.com", "acme.ghe.com", "ghe.example.com")] == [
        "GH_TOKEN",
        "GH_TOKEN",
        "GH_ENTERPRISE_TOKEN",
    ]
    # gh takes a host in any letter case; the token variable is chosen from the lower-case one
    assert parse_target("https://GitHub.com/o/r/pull/1", None).host == "github.com"
    assert parse_remote("git@GitHub.com:o/r.git")[0] == "github.com"
    assert parse_target("https://GHE.Example.com/o/r/pull/1", None).host == "ghe.example.com"


def test_account_fails_fast_without_a_token_for_the_user():
    gh, run = gh_with({"auth token": (1, "", "no oauth token found for me")})
    with pytest.raises(ForgeError, match="no token for me on github.com.*gh auth login"):
        with account(gh, "me"):
            pass
    gh, run = gh_with({"auth token": (0, "\n", "")})
    with pytest.raises(ForgeError, match="no token for me"):
        with account(gh, "me"):
            pass
    assert "GH_TOKEN" not in gh.env


def test_account_yields_the_user_it_pinned():
    gh, _ = gh_with({"auth token --hostname github.com --user me": (0, "tok-me\n", "")})
    with account(gh, "me") as pinned:
        assert pinned == "me"
    gh, _ = gh_with({}, env={"GH_TOKEN": "x"})
    with account(gh, "me") as pinned:
        assert pinned is None


def _reviewer_env_for(tmp_path: Path, host: str = "github.com"):
    gh, _ = gh_with(
        {f"auth token --hostname {host} --user me": (0, "tok-me\n", "")},
        env={"HOME": str(tmp_path / "home"), "PATH": "/usr/bin:/bin"},
    )
    with account(gh, "me", host):
        return reviewer_env(gh, "me", host, tmp_path / "caches")


def test_reviewer_env_keeps_the_token_out_of_the_environment(tmp_path: Path):
    # The reviewers run commands of their own and PR code: an `env`, or a test that dumps its environment,
    # would hand the token to the model. gh finds it in a private config dir naming the run's account instead.
    (tmp_path / "caches").mkdir()
    env = _reviewer_env_for(tmp_path)
    assert "GH_TOKEN" not in env and env["PATH"] == "/usr/bin:/bin"
    cfg = Path(env["GH_CONFIG_DIR"])
    assert cfg.parent == tmp_path / "caches" and cfg.name.startswith("gh-")
    hosts = (cfg / "hosts.yml").read_text()
    assert '"tok-me"' in hosts and '"user": "me"' in hosts
    assert cfg.stat().st_mode & 0o777 == 0o700 and (cfg / "hosts.yml").stat().st_mode & 0o777 == 0o600
    (tmp_path / "ghe" / "caches").mkdir(parents=True)
    env = _reviewer_env_for(tmp_path / "ghe", "ghe.example.com")
    assert (
        "GH_ENTERPRISE_TOKEN" not in env
        and '"ghe.example.com"' in (Path(env["GH_CONFIG_DIR"]) / "hosts.yml").read_text()
    )


def _exported_env_for(tmp_path: Path, parent: Path | None, host: str = "github.com"):
    # tokens the user exported: nothing pinned, so no user to name
    gh, _ = gh_with(
        {},
        env={
            "HOME": str(tmp_path / "home"),
            "PATH": "/usr/bin:/bin",
            "GITHUB_TOKEN": "tok-gh2",
            "GH_ENTERPRISE_TOKEN": "tok-ghe",
            "GITHUB_ENTERPRISE_TOKEN": "tok-ghe2",
        },
    )
    with account(gh, None, host):
        return reviewer_env(gh, None, host, parent)


def test_reviewer_env_moves_an_exported_token_out_of_the_environment(tmp_path: Path):
    # GITHUB_TOKEN exported in the shell is the token gh uses for github.com: it goes into the config dir, with
    # no user named, and no token variable of any host stays in the environment
    (tmp_path / "caches").mkdir()
    env = _exported_env_for(tmp_path, tmp_path / "caches")
    assert not set(TOKEN_VARS) & set(env) and env["PATH"] == "/usr/bin:/bin"
    hosts = (Path(env["GH_CONFIG_DIR"]) / "hosts.yml").read_text()
    assert hosts == '"github.com":\n    "oauth_token": "tok-gh2"\n'
    env = _exported_env_for(tmp_path, tmp_path / "caches", "ghe.example.com")
    assert '"tok-ghe"' in (Path(env["GH_CONFIG_DIR"]) / "hosts.yml").read_text()
    # air-gapped (no parent): no token anywhere, and no config dir
    env = _exported_env_for(tmp_path, None)
    assert not set(TOKEN_VARS) & set(env) and "GH_CONFIG_DIR" not in env
    assert len(list((tmp_path / "caches").glob("gh-*"))) == 2


@pytest.mark.skipif(shutil.which("gh") is None, reason="gh not installed")
def test_reviewer_env_is_read_by_the_real_gh(tmp_path: Path):
    # the real gh, with a private HOME and config dir: it never sees the user's own configuration or keyring
    (tmp_path / "caches").mkdir()
    env = _reviewer_env_for(tmp_path)
    env["PATH"] = os.environ["PATH"]
    out = subprocess.run(["gh", "auth", "token", "--hostname", "github.com"], env=env, capture_output=True, text=True)
    assert (out.returncode, out.stdout.strip()) == (0, "tok-me")
    env = _exported_env_for(tmp_path, tmp_path / "caches")  # a hosts.yml naming no user
    env["PATH"] = os.environ["PATH"]
    out = subprocess.run(["gh", "auth", "token", "--hostname", "github.com"], env=env, capture_output=True, text=True)
    assert (out.returncode, out.stdout.strip()) == (0, "tok-gh2")


def test_account_unpins_on_error():
    gh, run = gh_with({"auth token": (0, "tok\n", "")})
    with pytest.raises(RuntimeError):
        with account(gh, "me"):
            raise RuntimeError("boom")
    assert "GH_TOKEN" not in gh.env


def test_trust_host_reads_gh_s_store_for_any_host_but_github_com():
    # a PR URL anyone can hand the user picks the host every gh call goes to, and gh sends an exported Enterprise
    # token to any host: only a host gh's store holds a login for is used, and no Enterprise variable stays
    exported = {"GH_TOKEN": "a", "GITHUB_TOKEN": "b", "GH_ENTERPRISE_TOKEN": "c", "GITHUB_ENTERPRISE_TOKEN": "d"}
    gh, run = gh_with({}, env=dict(exported))
    trust_host(gh, "github.com")
    assert run.calls == [] and gh.env == {"GH_TOKEN": "a", "GITHUB_TOKEN": "b"}
    gh, run = gh_with({"auth token --hostname ghe.example.com": (0, "tok\n", "")}, env=dict(exported))
    trust_host(gh, "ghe.example.com")
    assert [c for c, _ in run.calls] == [["gh", "auth", "token", "--hostname", "ghe.example.com"]]
    assert not set(TOKEN_VARS) & set(run.envs[0]) and "GH_ENTERPRISE_TOKEN" not in gh.env
    gh, run = gh_with({"auth token": (1, "", "no oauth token found for evil.example")}, env=dict(exported))
    with pytest.raises(ForgeError, match="not logged in to evil.example.*gh auth login --hostname evil.example"):
        trust_host(gh, "evil.example")
    assert len(run.calls) == 1 and not set(TOKEN_VARS) & set(run.envs[0])


def test_marker_and_has_marker():
    head = "c" * 40
    assert marker(head, 2, 3, 1) == f"<!-- pr-duet head={head} rounds=2 agreed=3 disputed=1 -->"
    bodies = json.dumps([f"<!-- pr-duet head={head} rounds=1 agreed=0 disputed=0 -->\nold", "LGTM"])
    gh, run = gh_with({"api repos/o/r/pulls/7/reviews --paginate": (0, bodies, "")})
    assert has_marker(gh, Target("github.com", "o", "r", 7), head)
    assert not has_marker(gh, Target("github.com", "o", "r", 7), "d" * 40)
    # gh's encoder leaves U+0085 raw: a body holding one must not split its page in two and fail the run
    pages = json.dumps(["nel\x85here"], ensure_ascii=False) + "\n" + bodies + "\n"
    gh, run = gh_with({"api repos/o/r/pulls/7/reviews --paginate": (0, pages, "")})
    assert has_marker(gh, Target("github.com", "o", "r", 7), head)


def test_build_payload_and_post():
    comments = [
        {"path": "a.py", "line": 3, "side": "RIGHT", "body": "x"},
        {"path": "a.py", "line": 9, "start_line": 7, "side": "RIGHT", "start_side": "RIGHT", "body": "y"},
    ]
    payload = build_payload("e" * 40, EVENTS["request-changes"], "body", comments)
    assert payload == {"commit_id": "e" * 40, "event": "REQUEST_CHANGES", "body": "body", "comments": comments}
    gh, run = gh_with(
        {
            "api -X POST repos/o/r/pulls/7/reviews --input -": (
                0,
                json.dumps({"html_url": "https://github.com/o/r/pull/7#pullrequestreview-1"}),
                "",
            )
        }
    )
    assert (
        post_review(gh, Target("github.com", "o", "r", 7), payload)
        == "https://github.com/o/r/pull/7#pullrequestreview-1"
    )
    assert json.loads(run.calls[0][1]) == payload


def test_head_now():
    gh, run = gh_with({"pr view 7 --repo github.com/o/r --json headRefOid": (0, "f" * 40 + "\n", "")})
    assert head_now(gh, Target("github.com", "o", "r", 7)) == "f" * 40


def test_every_call_names_the_pr_s_host():
    # Given a bare OWNER/REPO, or `gh api` without --hostname, gh picks a host of its own (GH_HOST, else its
    # default): an Enterprise PR read from outside its clone went to github.com
    t = Target("ghe.example.com", "o", "r", 7)
    gh, run = gh_with(
        {
            "pr view 7 --repo ghe.example.com/o/r --json headRefOid": (0, "f" * 40 + "\n", ""),
            "pr view 7 --repo ghe.example.com/o/r --json": (0, json.dumps(PR_JSON), ""),
            "api repos/o/r/pulls/7/reviews --paginate": (0, "[]", ""),
            "api -X POST repos/o/r/pulls/7/reviews --input -": (0, "{}", ""),
        }
    )
    pr_info(gh, t)
    head_now(gh, t)
    has_marker(gh, t, "c" * 40)
    post_review(gh, t, build_payload("c" * 40, "COMMENT", "b", []))
    api = [c for c, _ in run.calls if c[1] == "api"]
    assert len(run.calls) == 4 and len(api) == 2
    assert all(c[c.index("--hostname") + 1] == "ghe.example.com" for c in api)
    assert t.repo_ref == "ghe.example.com/o/r"


def test_pr_comments_reads_all_three_kinds_and_skips_empty_bodies():
    t = Target("ghe.example.com", "o", "r", 7)
    inline = [
        {
            "id": 1,
            "user": {"login": "a"},
            "path": "x.py",
            "line": 4,
            "body": "bug",
            "created_at": "t1",
            "author_association": "MEMBER",
        },
        {"id": 2, "user": {"login": "b"}, "path": "x.py", "line": None, "in_reply_to_id": 1, "body": "yes"},
        {"id": 6, "user": {"login": "a"}, "path": "y.py", "line": None, "subject_type": "file", "body": "whole"},
        {
            "id": 7,
            "user": {"login": "a"},
            "path": "y.py",
            "line": 30,
            "side": "LEFT",
            "pull_request_review_id": 4,
            "body": "gone",
        },
    ]
    reviews = [
        {"id": 3, "user": {"login": "a"}, "body": "", "state": "APPROVED"},
        {
            "id": 4,
            "user": None,
            "body": "see above",
            "state": "COMMENTED",
            "submitted_at": "t2",
            "author_association": "NONE",
        },
    ]
    gh, run = gh_with(
        {
            "api repos/o/r/pulls/7/comments --paginate --slurp": (0, json.dumps([inline[:1], inline[1:]]), ""),
            "api repos/o/r/pulls/7/reviews --paginate --slurp": (0, json.dumps([reviews]), ""),
            "api repos/o/r/issues/7/comments --paginate --slurp": (0, json.dumps([[{"id": 5, "body": "hi"}]]), ""),
        }
    )
    got = pr_comments(gh, t)
    assert got == [
        PRComment("inline", 1, "a", "bug", "t1", path="x.py", line=4, thread=1, association="MEMBER"),
        PRComment("inline", 2, "b", "yes", "", path="x.py", line=None, thread=1),
        PRComment("inline", 6, "a", "whole", "", path="y.py", line=None, thread=6, file_level=True),
        PRComment("inline", 7, "a", "gone", "", path="y.py", line=30, thread=7, side="LEFT", review_id=4),
        PRComment("review", 4, "", "see above", "t2", state="COMMENTED", association="NONE"),
        PRComment("conversation", 5, "", "hi", ""),
    ]
    assert all(cmd[cmd.index("--hostname") + 1] == "ghe.example.com" for cmd, _ in run.calls)


def test_pr_comments_leaves_out_a_pending_review_and_its_inline_comments():
    """GitHub returns an unsubmitted review to its author, the run's own account, and nobody else has seen it."""
    t = Target("github.com", "o", "r", 7)
    inline = [
        {"id": 8, "user": {"login": "lead"}, "path": "a.py", "line": 3, "pull_request_review_id": 9, "body": "draft"},
        {"id": 10, "user": {"login": "lead"}, "path": "a.py", "line": 4, "pull_request_review_id": 11, "body": "sent"},
    ]
    reviews = [
        {"id": 9, "user": {"login": "lead"}, "body": "Timeout leaks at a.py:3.", "state": "PENDING"},
        {"id": 11, "user": {"login": "lead"}, "body": "Summary.", "state": "COMMENTED", "submitted_at": "t1"},
        {"id": 8, "user": {"login": "lead"}, "body": "Same id as a draft inline.", "state": "COMMENTED"},
    ]
    gh, _ = gh_with(
        {
            "api repos/o/r/pulls/7/comments --paginate --slurp": (0, json.dumps([inline]), ""),
            "api repos/o/r/pulls/7/reviews --paginate --slurp": (0, json.dumps([reviews]), ""),
            "api repos/o/r/issues/7/comments --paginate --slurp": (0, json.dumps([[{"id": 9, "body": "hi"}]]), ""),
        }
    )
    assert [(c.kind, c.id) for c in pr_comments(gh, t)] == [
        ("inline", 10),
        ("review", 11),
        ("review", 8),
        ("conversation", 9),
    ]


def test_pr_comments_raises_on_a_failed_read():
    gh, _ = gh_with({"api repos/o/r/pulls/7/comments": (1, "", "gh: Forbidden (HTTP 403)")})
    with pytest.raises(ForgeError, match="HTTP 403"):
        pr_comments(gh, Target("github.com", "o", "r", 7))


@pytest.mark.parametrize(
    "login, response, expected",
    [
        ("admin-user", (0, '{"permission": "admin"}', ""), True),
        ("writer", (0, '{"permission": "write"}', ""), True),
        ("octocat_acme", (0, '{"permission": "write"}', ""), True),  # an Enterprise Managed User
        ("reader", (0, '{"permission": "read"}', ""), False),
        ("nobody", (0, '{"permission": "none"}', ""), False),
        ("gone", (1, "", "gh: Not Found (HTTP 404)"), False),
        # GitHub answers 403 to an account that cannot push there: not a "no", but "cannot ask"
        ("someone", (1, "", "gh: Must have push access to view collaborator permission. (HTTP 403)"), None),
    ],
)
def test_can_write_answers(login, response, expected):
    gh, run = gh_with({f"api repos/o/r/collaborators/{login}/permission": response})
    assert can_write(gh, Target("github.com", "o", "r", 7), login) is expected


@pytest.mark.parametrize(
    "login, response",
    [
        ("odd", (0, "[]", "")),
        ("garbled", (0, "not json", "")),
        # any other 403 is a failed call, not that refusal: it must not loosen the check for every later author,
        # and it is no "no" either, so the caller knows the comments it leaves out are unchecked
        ("limited", (1, "", "gh: API rate limit exceeded for user ID 1. (HTTP 403)")),
        ("saml", (1, "", "gh: Resource protected by organization SAML enforcement. (HTTP 403)")),
        ("bare", (1, "", "gh: Forbidden (HTTP 403)")),
        ("broken", (1, "", "gh: Something went wrong (HTTP 502)")),
    ],
)
def test_can_write_raises_when_the_check_fails(login, response):
    gh, run = gh_with({f"api repos/o/r/collaborators/{login}/permission": response})
    with pytest.raises(ForgeError):
        can_write(gh, Target("github.com", "o", "r", 7), login)


@pytest.mark.parametrize("login", ["", "coderabbitai[bot]", "../../user", "a/b", "-dash"])
def test_can_write_asks_nothing_for_a_login_that_is_no_user(login):
    gh, run = gh_with({})
    assert can_write(gh, Target("github.com", "o", "r", 7), login) is False
    assert run.calls == []


def test_thread_resolution_maps_each_comment_to_its_thread():
    def page(*threads):
        nodes = [
            {"isResolved": r, "comments": {"nodes": [{"fullDatabaseId": str(i)} for i in ids]}} for r, ids in threads
        ]
        return {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": nodes}}}}}

    gh, run = gh_with({"api graphql": (0, json.dumps([page((True, [1, 2])), page((False, [3]))]), "")})
    assert thread_resolution(gh, Target("ghe.example.com", "o", "r", 7)) == {1: True, 2: True, 3: False}
    cmd = run.calls[0][0]
    assert cmd[cmd.index("--hostname") + 1] == "ghe.example.com"
    assert {"owner=o", "name=r", "number=7"} <= set(cmd) and "--paginate" in cmd and "--slurp" in cmd


def test_thread_resolution_reads_ids_past_32_bits():
    # today's comment ids pass 2^31: the query asks for the BigInt `fullDatabaseId`, not the deprecated Int
    big = 4460645011
    page = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": [{"isResolved": True, "comments": {"nodes": [{"fullDatabaseId": str(big)}]}}]
                    }
                }
            }
        }
    }
    gh, run = gh_with({"api graphql": (0, json.dumps([page]), "")})
    assert thread_resolution(gh, Target("github.com", "o", "r", 7)) == {big: True}
    query = next(a for a in run.calls[0][0] if a.startswith("query="))
    assert "fullDatabaseId" in query and "{ databaseId" not in query


def test_thread_resolution_sends_owner_and_name_as_strings():
    gh, run = gh_with({"api graphql": (0, "[]", "")})
    thread_resolution(gh, Target("github.com", "1984", "2048", 7))
    cmd = run.calls[0][0]
    # -F would turn an all-digit name into an Int, which the String! variable rejects
    assert cmd[cmd.index("owner=1984") - 1] == "-f" and cmd[cmd.index("name=2048") - 1] == "-f"
    assert cmd[cmd.index("number=7") - 1] == "-F"


@pytest.mark.parametrize("out", ['[{"errors": [{"message": "x"}]}]', '[{"data": {"repository": null}}]', "nope"])
def test_thread_resolution_raises_on_an_unexpected_answer(out):
    gh, _ = gh_with({"api graphql": (0, out, "")})
    with pytest.raises(ForgeError):
        thread_resolution(gh, Target("github.com", "o", "r", 7))
