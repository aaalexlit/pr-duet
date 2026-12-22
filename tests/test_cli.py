import json
import os
from pathlib import Path

import pytest

from pr_duet.cli import main

FAKES = Path(__file__).parent / "fakes"


def findings_doc(items):
    return {
        "schema": "pr-duet.findings.v2",
        "head": "h",
        "verdict": "needs-attention" if items else "approve",
        "summary": "s",
        "findings": items,
        "priors": [],
    }


def finding(fid):
    return {
        "id": fid,
        "file": "app.py",
        "line_start": 1,
        "line_end": 1,
        "severity": "blocking",
        "axis": "correctness",
        "claim": f"{fid} claim",
        "evidence": "ev",
        "recommendation": "rec",
        "confidence": 0.9,
        "origin": "introduced",
        "repeats": None,
    }


def cross(verdicts=()):
    return {"schema": "pr-duet.cross.v2", "head": "h", "verdicts": list(verdicts), "responses": [], "new_findings": []}


def confirm(fid):
    return {"id": fid, "verdict": "confirm", "duplicate_of": None, "severity": None, "reason": "ok", "evidence": "e"}


@pytest.fixture
def world(remote_and_clone, tmp_path: Path, monkeypatch):
    bare, clone, base, head = remote_and_clone
    fake = tmp_path / "fake"
    (fake / "claude").mkdir(parents=True)
    (fake / "codex").mkdir()
    pr = {
        "number": 7,
        "title": "Change app",
        "body": "Closes DP-1",
        "author": {"login": "me"},
        "headRefOid": head,
        "baseRefOid": base,
        "baseRefName": "main",
        "headRefName": "feature",
        "url": "https://github.com/o/r/pull/7",
        "state": "OPEN",
        "isDraft": False,
    }
    (fake / "gh.json").write_text(json.dumps({"login": "work-user", "pr": pr, "reviews": []}))
    config_home = tmp_path / "xdg"
    (config_home / "pr-duet").mkdir(parents=True)
    (config_home / "pr-duet" / "config.toml").write_text('self_logins = ["me"]\n[gh_accounts]\ndefault = "personal"\n')
    monkeypatch.setenv("PATH", f"{FAKES}:{os.environ['PATH']}")
    monkeypatch.setenv("PR_DUET_FAKE_DIR", str(fake))
    monkeypatch.setenv("PR_DUET_FAKE_REMOTE", str(bare))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)

    def script(side, docs):
        for i, doc in enumerate(docs, start=1):
            (fake / side / f"call{i}.json").write_text(json.dumps(doc))

    script("claude", [{"doc": findings_doc([finding("C1")]), "commands": ["git log --oneline -3"]}, {"doc": cross()}])
    script(
        "codex", [{"doc": findings_doc([]), "commands": ["cat .pr-duet/diff.patch"]}, {"doc": cross([confirm("C1")])}]
    )
    return {
        "clone": clone,
        "head": head,
        "fake": fake,
        "cache": tmp_path / "cache",
        "script": script,
        "gh": fake / "gh.json",
    }


def base_args(world, *extra):
    return [
        "review",
        "https://github.com/o/r/pull/7",
        "--repo-dir",
        str(world["clone"]),
        "--out-dir",
        str(world["cache"]),
        *extra,
    ]


def test_dry_run_end_to_end(world, capsys):
    assert main(base_args(world, "--dry-run")) == 0
    out = capsys.readouterr().out
    assert f"<!-- pr-duet head={world['head']} rounds=2 agreed=1 disputed=0 -->" in out
    assert "<!-- pr-duet:C1 status=agreed level=P1 -->" in out
    assert not (world["fake"] / "posted.jsonl").exists()
    # every gh call to GitHub ran with the configured account's token pinned; the active account was never switched
    tokens = (world["fake"] / "gh_tokens.txt").read_text().splitlines()
    assert tokens and set(tokens) == {"tok-personal"} and not (world["fake"] / "gh_switches.txt").exists()
    assert "You are the Claude reviewer" in (world["fake"] / "claude.brief1.md").read_text()
    assert "pr-duet round 2" in (world["fake"] / "codex.brief2.md").read_text()
    run_json = json.loads((world["cache"] / "github.com" / "o__r" / "7" / world["head"][:12] / "run.json").read_text())
    assert run_json["status"] == "printed"
    assert run_json["rounds"]["1"]["claude"]["commands"] == ["git log --oneline -3"]


def test_directions_reach_both_reviewers(world):
    assert main(base_args(world, "--dry-run", "--directions", "Focus on the retry loop in app.py.")) == 0
    for side in ("claude", "codex"):
        assert (
            "<directions>\nFocus on the retry loop in app.py.\n</directions>"
            in (world["fake"] / f"{side}.brief1.md").read_text()
        )
    assert "<directions>" not in (world["fake"] / "codex.brief2.md").read_text()  # round 1 carries them for the session
    run_json = json.loads((world["cache"] / "github.com" / "o__r" / "7" / world["head"][:12] / "run.json").read_text())
    assert run_json["directions"] == "Focus on the retry loop in app.py."


def test_cli_review_since_flag(world, capsys):
    base = json.loads(world["gh"].read_text())["pr"]["baseRefOid"]
    assert main(base_args(world, "--dry-run", "--since", base)) == 0
    run_json = json.loads((world["cache"] / "github.com" / "o__r" / "7" / world["head"][:12] / "run.json").read_text())
    assert run_json["scope"] == {"mode": "delta", "since": base}
    for side in ("claude", "codex"):
        brief = (world["fake"] / f"{side}.brief1.md").read_text()
        assert "## Changed since the last review" in brief and ".pr-duet/delta.patch" in brief
    assert "<!-- pr-duet:C1 status=agreed" in capsys.readouterr().out


def test_cli_review_with_a_bad_since_is_a_full_review_without_the_focus_section(world, capsys):
    assert main(base_args(world, "--dry-run", "--since", "not-a-sha")) == 0
    run_json = json.loads((world["cache"] / "github.com" / "o__r" / "7" / world["head"][:12] / "run.json").read_text())
    assert run_json["scope"] == {"mode": "full", "since": None}
    assert "Changed since the last review" not in (world["fake"] / "claude.brief1.md").read_text()
    assert "--since ignored, no focus section: since is not a full 40-character hex sha" in capsys.readouterr().err
    assert run_json["state"]["findings"]  # the review itself ran as usual


def test_post_then_exit_3_then_force(world):
    assert main(base_args(world)) == 0
    posted = [json.loads(line) for line in (world["fake"] / "posted.jsonl").read_text().splitlines()]
    assert posted[0]["event"] == "COMMENT" and posted[0]["comments"][0]["path"] == "app.py"
    gh = json.loads(world["gh"].read_text())
    gh["reviews"] = [posted[0]["body"]]
    world["gh"].write_text(json.dumps(gh))
    for side in ("claude", "codex"):
        (world["fake"] / f"{side}.calls").unlink()
    assert main(base_args(world)) == 3
    assert main(base_args(world, "--force")) == 0
    assert len((world["fake"] / "posted.jsonl").read_text().splitlines()) == 2


def test_cache_clone_when_no_local_repo(world, capsys):
    assert main(["review", "https://github.com/o/r/pull/7", "--out-dir", str(world["cache"]), "--dry-run"]) == 0
    assert (world["cache"] / "clones" / "o__r" / ".git").exists()
    assert "cache clone" in capsys.readouterr().err


def _logged_in_to(world, *hosts):
    gh = json.loads(world["gh"].read_text())
    gh["hosts"] = ["github.com", *hosts]
    world["gh"].write_text(json.dumps(gh))


def test_an_enterprise_pr_is_read_cloned_and_posted_on_its_own_host(world, monkeypatch):
    # GH_HOST unset and the cwd outside any clone: given a bare OWNER/REPO, or `gh api` without --hostname, gh
    # goes to its default host, github.com, so every call names the PR's host
    monkeypatch.delenv("GH_HOST", raising=False)
    url = "https://ghe.example.com/o/r/pull/7"
    _logged_in_to(world, "ghe.example.com")
    gh = json.loads(world["gh"].read_text())
    gh["pr"]["url"] = url
    world["gh"].write_text(json.dumps(gh))
    assert main(["review", url, "--out-dir", str(world["cache"])]) == 0
    assert (world["fake"] / "posted.jsonl").exists()
    # its cache clone is the host's own, beside github.com's o/r and never shared with it
    assert (world["cache"] / "clones" / "ghe.example.com" / "o__r" / ".git").exists()
    assert not (world["cache"] / "clones" / "o__r").exists()
    calls = [json.loads(line)["argv"] for line in (world["fake"] / "gh_calls.jsonl").read_text().splitlines()]
    assert calls[0] == ["auth", "token", "--hostname", "ghe.example.com"]  # trust_host: gh is logged in there
    assert ["auth", "token", "--hostname", "ghe.example.com", "--user", "personal"] in calls
    talks = [c for c in calls if c[0] != "auth"]
    assert {" ".join(c[:2]) for c in talks} == {
        "pr view",
        "api repos/o/r/pulls/7/reviews",
        "api repos/o/r/pulls/7/comments",
        "api repos/o/r/issues/7/comments",
        "api -X",
        "repo clone",
    }
    for c in talks:
        if c[0] == "api":
            assert c[c.index("--hostname") + 1] == "ghe.example.com"
        elif c[:2] == ["pr", "view"]:
            assert c[c.index("--repo") + 1] == "ghe.example.com/o/r"
        else:
            assert c[2] == "ghe.example.com/o/r"


def test_an_enterprise_pr_pins_the_configured_account_despite_an_exported_github_token(world, monkeypatch):
    # GH_TOKEN applies to github.com only: with it exported, an Enterprise Server PR still runs as the
    # [gh_accounts] user, whose token for that host goes into GH_ENTERPRISE_TOKEN for every call
    monkeypatch.setenv("GH_TOKEN", "tok-exported")
    monkeypatch.delenv("GH_ENTERPRISE_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_ENTERPRISE_TOKEN", raising=False)
    url = "https://ghe.example.com/o/r/pull/7"
    _logged_in_to(world, "ghe.example.com")
    assert main(["review", url, "--repo-dir", str(world["clone"]), "--out-dir", str(world["cache"]), "--dry-run"]) == 0
    calls = [json.loads(line) for line in (world["fake"] / "gh_calls.jsonl").read_text().splitlines()]
    assert calls[1]["argv"] == ["auth", "token", "--hostname", "ghe.example.com", "--user", "personal"]
    talks = [c for c in calls if c["argv"][0] != "auth"]
    assert talks and {c["GH_ENTERPRISE_TOKEN"] for c in talks} == {"tok-personal"}


@pytest.mark.parametrize("exported", [None, "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"])
@pytest.mark.parametrize("command", ["review", "post"])
def test_a_pr_on_a_host_gh_is_not_logged_in_to_stops_before_gh_contacts_it(
    world, capsys, monkeypatch, exported, command
):
    # Anyone can hand the user a PR URL, and gh sends an exported Enterprise token to any host it is pointed at:
    # a host gh has no login for stops the run before any request, and its one lookup of gh's store runs with no
    # token variable set, so nothing exported reaches it
    for var in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    if exported:
        monkeypatch.setenv(exported, "tok-secret")
    url = "https://evil.example/o/r/pull/7"
    args = ["--repo-dir", str(world["clone"])] if command == "review" else []
    assert main([command, url, *args, "--out-dir", str(world["cache"])]) == 1
    assert "gh is not logged in to evil.example" in capsys.readouterr().err
    calls = [json.loads(line) for line in (world["fake"] / "gh_calls.jsonl").read_text().splitlines()]
    assert [c["argv"] for c in calls] == [["auth", "token", "--hostname", "evil.example"]]
    assert "tok-secret" not in (world["fake"] / "gh_calls.jsonl").read_text()
    assert not (world["fake"] / "posted.jsonl").exists() and not (world["fake"] / "claude.calls").exists()


def test_an_exported_enterprise_token_never_reaches_gh(world, monkeypatch):
    # GH_ENTERPRISE_TOKEN names no host: even on a host gh is logged in to, the run uses the [gh_accounts] user's
    # own token for that host, and on github.com the variable is dropped as well
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "tok-secret")
    monkeypatch.setenv("GITHUB_ENTERPRISE_TOKEN", "tok-secret")
    _logged_in_to(world, "ghe.example.com")
    for url in ("https://ghe.example.com/o/r/pull/7", "https://github.com/o/r/pull/7"):
        for side in ("claude", "codex"):
            (world["fake"] / f"{side}.calls").unlink(missing_ok=True)
        assert (
            main(["review", url, "--repo-dir", str(world["clone"]), "--out-dir", str(world["cache"]), "--dry-run"]) == 0
        )
    calls = [json.loads(line) for line in (world["fake"] / "gh_calls.jsonl").read_text().splitlines()]
    assert "tok-secret" not in (world["fake"] / "gh_calls.jsonl").read_text()
    assert {
        c["GH_ENTERPRISE_TOKEN"] for c in calls if c["argv"][0] != "auth" and "ghe.example.com/o/r" in c["argv"]
    } == {"tok-personal"}


def test_usage_errors(world, capsys):
    assert main([]) == 2
    assert main(["review"]) == 2
    assert main(base_args(world, "--event", "lgtm")) == 2
    assert main(base_args(world, "--event", "approve")) == 2  # own PR
    assert main(["review", "https://github.com/o/r/issues/7"]) == 2  # not a PR URL: a usage error, like `show`


def test_overrides_reach_the_run(world):
    world["script"]("claude", [{"doc": findings_doc([finding("C1")])}, {"doc": cross()}])
    assert (
        main(base_args(world, "--dry-run", "--max-rounds", "1", "--effort", "low", "--no-network", "--timeout", "3"))
        == 0
    )
    run_json = json.loads((world["cache"] / "github.com" / "o__r" / "7" / world["head"][:12] / "run.json").read_text())
    assert run_json["config"]["max_rounds"] == 1 and run_json["config"]["effort"] == "low"
    assert run_json["config"]["network"] is False and run_json["config"]["timeout_min"] == 3
    assert run_json["state"]["findings"]["C1"]["status"] == "disputed"
    claude_argv = json.loads((world["fake"] / "claude.argv1.json").read_text())["argv"]
    codex_argv = json.loads((world["fake"] / "codex.argv1.json").read_text())["argv"]
    assert "--strict-mcp-config" in claude_argv
    assert claude_argv[claude_argv.index("--effort") + 1] == "low"
    assert "Bash" in claude_argv[claude_argv.index("--disallowedTools") + 1].split(",")
    assert "model_reasoning_effort=low" in codex_argv
    assert codex_argv[codex_argv.index("--sandbox") + 1] == "read-only"
    assert codex_argv[-1] == "-"


def test_out_of_range_override_exits_2_before_any_reviewer_starts(world, capsys):
    assert main(base_args(world, "--min-confidence", "90")) == 2
    assert "min_confidence must be a number between 0 and 1, got 90.0" in capsys.readouterr().err
    assert not (world["fake"] / "claude.argv1.json").exists()
    assert main(base_args(world, "--max-rounds", "0")) == 2
    assert main(base_args(world, "--timeout", "0")) == 2


def test_tripwire_through_the_cli(world, capsys):
    world["script"]("codex", [{"doc": findings_doc([]), "write_file": "evil.txt"}])
    assert main(base_args(world)) == 1
    assert "added evil.txt" in capsys.readouterr().err
    assert not (world["fake"] / "posted.jsonl").exists()


def test_check_ok_and_fail(world, capsys):
    world["script"]("claude", [{"doc": {"ok": True}}])
    world["script"]("codex", [{"doc": {"ok": True}}])
    assert main(["check"]) == 0
    out = capsys.readouterr().out
    assert "gh (personal): ok as personal" in out and "claude: ok" in out and "codex: ok" in out
    for side in ("claude", "codex"):
        assert json.loads((world["fake"] / f"{side}.argv1.json").read_text())["git_dir"] is True
    for side in ("claude", "codex"):
        (world["fake"] / f"{side}.calls").unlink()
    world["script"]("codex", [{"exit": 1, "stderr": "not logged in"}])
    assert main(["check"]) == 1
    out = capsys.readouterr().out
    assert "claude: ok" in out and "codex: FAIL" in out and "not logged in" in out


@pytest.mark.parametrize(
    "broken, says",
    [("bad_credentials", "Bad credentials"), ("no_token", "no oauth token found"), ("missing", "No such file")],
)
def test_check_fails_when_gh_cannot_read_github(world, capsys, monkeypatch, broken, says):
    import pr_duet.cli as cli

    world["script"]("claude", [{"doc": {"ok": True}}])
    world["script"]("codex", [{"doc": {"ok": True}}])
    if broken == "missing":
        real = cli.Gh
        monkeypatch.setattr(cli, "Gh", lambda: real(binary=str(world["fake"] / "no-gh")))
    else:
        gh = json.loads(world["gh"].read_text())
        gh[broken] = True if broken == "bad_credentials" else ["personal"]
        world["gh"].write_text(json.dumps(gh))
    assert main(["check"]) == 1
    out = capsys.readouterr().out
    assert "gh (personal): FAIL" in out and says in out
    assert "claude: ok" in out and "codex: ok" in out  # the reviewers are still checked


def test_check_reads_github_as_every_configured_account(world, capsys, monkeypatch):
    (Path(os.environ["XDG_CONFIG_HOME"]) / "pr-duet" / "config.toml").write_text(
        '[gh_accounts]\ndefault = "personal"\n"work-org" = "work"\nother = "personal"\n'
    )
    world["script"]("claude", [{"doc": {"ok": True}}, {"doc": {"ok": True}}])
    world["script"]("codex", [{"doc": {"ok": True}}, {"doc": {"ok": True}}])
    assert main(["check"]) == 0
    out = capsys.readouterr().out
    assert out.count("gh (") == 2 and "gh (personal): ok as personal" in out and "gh (work): ok as work" in out
    monkeypatch.setenv("GH_TOKEN", "tok-exported")  # an exported token pins the account itself, as in a run
    assert main(["check"]) == 0
    out = capsys.readouterr().out
    assert "gh: ok as exported" in out and "gh (" not in out


@pytest.mark.parametrize("network", ["false", "true"])
def test_check_fails_cleanly_when_codex_cannot_list_its_mcp_servers(world, capsys, network):
    (Path(os.environ["XDG_CONFIG_HOME"]) / "pr-duet" / "config.toml").write_text(f"network = {network}\n")
    (world["fake"] / "codex" / "mcp_list_fails").write_text("")
    assert main(["check"]) == 1
    out = capsys.readouterr().out
    assert "check: FAIL: codex: cannot list the MCP servers" in out and "mcp list failed" in out
    assert not (world["fake"] / "claude.calls").exists()


def test_show_prints_last_run(world, capsys):
    assert main(base_args(world, "--dry-run")) == 0
    capsys.readouterr()
    assert main(["show", "https://github.com/o/r/pull/7", "--out-dir", str(world["cache"])]) == 0
    out = capsys.readouterr().out
    assert "<!-- pr-duet head=" in out and "C1" in out and "agreed" in out
    assert "| severity | origin | location |" in out and "| blocking | introduced |" in out
    assert main(["show", "https://GitHub.com/O/R/pull/7", "--out-dir", str(world["cache"])]) == 0  # any letter case
    assert "<!-- pr-duet head=" in capsys.readouterr().out
    assert main(["show", "https://github.com/o/r/pull/99", "--out-dir", str(world["cache"])]) == 1


def test_bad_config_exits_2(world, capsys):
    (Path(os.environ["XDG_CONFIG_HOME"]) / "pr-duet" / "config.toml").write_text('claude = "m"\n')
    assert main(["check"]) == 2
    assert "invalid config" in capsys.readouterr().err


def test_post_subcommand_posts_the_dry_run(world, capsys):
    assert main(base_args(world, "--dry-run")) == 0
    printed = capsys.readouterr().out
    assert main(["post", "https://github.com/o/r/pull/7", "--out-dir", str(world["cache"])]) == 0
    posted = [json.loads(line) for line in (world["fake"] / "posted.jsonl").read_text().splitlines()]
    assert len(posted) == 1 and posted[0]["event"] == "COMMENT" and posted[0]["body"] in printed
    assert capsys.readouterr().out.strip().startswith("https://github.com/o/r/pull/7")
    assert main(["post", "https://github.com/o/r/pull/7", "--out-dir", str(world["cache"]), "--event", "lgtm"]) == 2
    gh = json.loads(world["gh"].read_text())
    gh["reviews"] = [posted[0]["body"]]
    world["gh"].write_text(json.dumps(gh))
    assert main(["post", "https://github.com/o/r/pull/7", "--out-dir", str(world["cache"])]) == 3  # marker now
    assert main(["post", "https://github.com/o/r/pull/7", "--out-dir", str(world["cache"]), "--force"]) == 0
    assert len((world["fake"] / "posted.jsonl").read_text().splitlines()) == 2
    for side in ("claude", "codex"):
        (world["fake"] / f"{side}.calls").unlink(missing_ok=True)


@pytest.mark.parametrize("flags", [("--no-network",), ()])
def test_codex_starts_with_its_mcp_servers_disabled(world, flags):
    # network on as well: any Codex MCP call aborts the run, so none may start
    assert main(base_args(world, "--dry-run", *flags)) == 0
    argv = json.loads((world["fake"] / "codex.argv1.json").read_text())["argv"]
    assert "mcp_servers.tableau.enabled=false" in argv
    assert argv[argv.index("mcp_servers.tableau.enabled=false") - 1] == "-c"
    # the plugin servers (playwright on, code-review off) go with their plugins, never by name: a name config.toml
    # lacks fails to load ("invalid transport"), the regression of a real run; computer-use is off already
    assert argv[argv.index("features.plugins=false") - 1] == "-c"
    assert not any(n in a for a in argv for n in ("playwright", "code-review", "computer-use"))


@pytest.mark.parametrize("flags", [("--no-network",), ()])
def test_codex_keeps_its_linear_read_tools_with_the_network(world, flags):
    # with a `linear` server in Codex's config.toml, the default [codex] allowed_tools keeps its three read tools on
    (world["fake"] / "codex" / "mcp_linear").write_text("")
    assert main(base_args(world, "--dry-run", *flags)) == 0
    argv = json.loads((world["fake"] / "codex.argv1.json").read_text())["argv"]
    limit = 'mcp_servers.linear.enabled_tools=["get_issue", "list_comments", "list_issues"]'
    assert (limit in argv) == (not flags)
    assert ("mcp_servers.linear.enabled=false" in argv) == bool(flags)
    assert "mcp_servers.tableau.enabled=false" in argv
    hooks = next(a for a in argv if a.startswith("hooks="))
    assert ("mcp__linear__get_issue" in hooks) == (not flags)
    brief = (world["fake"] / "codex.brief1.md").read_text()
    assert ("Linear tickets are readable through them" in brief) == (not flags)


def test_check_names_the_codex_mcp_tools_and_a_missing_server(world, capsys):
    world["script"]("claude", [{"doc": {"ok": True}}])
    world["script"]("codex", [{"doc": {"ok": True}}])
    assert main(["check"]) == 0
    out = capsys.readouterr().out
    assert "[codex] allowed_tools names the MCP server linear, which Codex has not configured" in out
    assert "MCP tools on" not in out
    (world["fake"] / "codex" / "mcp_linear").write_text("")
    for side in ("claude", "codex"):
        (world["fake"] / f"{side}.calls").unlink(missing_ok=True)
    assert main(["check"]) == 0
    out = capsys.readouterr().out
    assert "codex: MCP tools on: mcp__linear__get_issue, mcp__linear__list_comments, mcp__linear__list_issues" in out
    assert "has not configured" not in out


@pytest.mark.parametrize("network", ["false", "true"])
def test_check_fails_closed_when_codex_keeps_a_plugin_server_on(world, capsys, network):
    # a Codex that ignores features.plugins: the plugin server cannot be switched off by name, so nothing starts
    (Path(os.environ["XDG_CONFIG_HOME"]) / "pr-duet" / "config.toml").write_text(f"network = {network}\n")
    (world["fake"] / "codex" / "plugins_flag_ignored").write_text("")
    assert main(["check"]) == 1
    out = capsys.readouterr().out
    assert "check: FAIL: codex: cannot disable the MCP servers" in out and "invalid transport" in out
    assert not (world["fake"] / "claude.calls").exists() and not (world["fake"] / "codex.calls").exists()


def test_interrupt_through_the_cli_is_a_failure_exit(world, capsys, monkeypatch):
    import pr_duet.cli as cli

    def interrupted(*a, **kw):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "review", interrupted)
    monkeypatch.setattr(cli, "post", interrupted)
    assert main(base_args(world)) == 1
    assert main(["post", "https://github.com/o/r/pull/7", "--out-dir", str(world["cache"])]) == 1
    assert capsys.readouterr().err.count("interrupted") == 2


def test_post_followups_flag_and_its_exclusion(world, capsys):
    assert main(base_args(world, "--dry-run")) == 0
    capsys.readouterr()
    url = "https://github.com/o/r/pull/7"
    assert main(["post", url, "--out-dir", str(world["cache"]), "--followups", "--blocking-only"]) == 2
    assert "not allowed with argument" in capsys.readouterr().err
    assert main(["post", url, "--out-dir", str(world["cache"]), "--followups", "--force"]) == 0
    posted = [json.loads(line) for line in (world["fake"] / "posted.jsonl").read_text().splitlines()]
    assert len(posted) == 1 and posted[0]["body"].splitlines()[1].startswith("No follow-ups at")
    run_dir = next((world["cache"] / "github.com" / "o__r" / "7").iterdir())
    assert json.loads((run_dir / "dry-run.json").read_text())["post"]["followups"] is True


def test_post_blocking_only_flag(world, capsys):
    assert main(base_args(world, "--dry-run")) == 0
    capsys.readouterr()
    url = "https://github.com/o/r/pull/7"
    assert main(["post", url, "--out-dir", str(world["cache"]), "--blocking-only"]) == 0
    posted = [json.loads(line) for line in (world["fake"] / "posted.jsonl").read_text().splitlines()]
    assert len(posted) == 1 and posted[0]["event"] == "COMMENT"
    run_dir = next((world["cache"] / "github.com" / "o__r" / "7").iterdir())
    assert json.loads((run_dir / "dry-run.json").read_text())["post"]["blocking_only"] is True
    for side in ("claude", "codex"):
        (world["fake"] / f"{side}.calls").unlink(missing_ok=True)
