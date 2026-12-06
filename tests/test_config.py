from pathlib import Path

import pytest

from pr_duet.config import (
    AIRGAP_DISALLOWED_TOOLS,
    DEFAULT_ALLOWED_TOOLS,
    DEFAULT_CODEX_ALLOWED_TOOLS,
    DEFAULT_DISALLOWED_TOOLS,
    Config,
    RepoLink,
    apply_overrides,
    config_path,
    gh_user_for,
    load_config,
    repo_link_for,
)


def test_defaults_when_file_missing(tmp_path: Path):
    cfg = load_config(tmp_path / "absent.toml")
    assert cfg == Config()
    assert cfg.max_rounds == 4
    assert cfg.min_confidence == 0.5
    assert cfg.timeout_min == 20
    assert cfg.effort == "high"
    assert cfg.network is True
    assert (cfg.style_own, cfg.style_others) == ("full", "facts")
    assert cfg.claude_allowed_tools == DEFAULT_ALLOWED_TOOLS
    assert "Bash(gh api:*)" in DEFAULT_ALLOWED_TOOLS
    assert cfg.claude_disallowed_tools == DEFAULT_DISALLOWED_TOOLS
    assert (
        "Edit" in DEFAULT_DISALLOWED_TOOLS
        and "Bash(git push:*)" in DEFAULT_DISALLOWED_TOOLS
        and "Bash(gh api -X:*)" in DEFAULT_DISALLOWED_TOOLS
    )
    assert AIRGAP_DISALLOWED_TOOLS == ["Bash", "WebFetch", "WebSearch"]


def test_default_deny_list_covers_host_persistent_mutations_and_subagents():
    for tool in (
        "Bash(git config:*)",
        "Bash(git remote:*)",
        "Bash(git update-ref:*)",
        "Bash(git symbolic-ref:*)",
        "Bash(git notes:*)",
        "Bash(git replace:*)",
    ):
        assert tool in DEFAULT_DISALLOWED_TOOLS
    for tool in ("Bash(gh extension:*)", "Bash(gh alias:*)", "Bash(gh config:*)"):
        assert tool in DEFAULT_DISALLOWED_TOOLS
    # branch and tag rewrite refs in the user's clone; the listing forms stay allowed
    for tool in (
        "Bash(git branch -f:*)",
        "Bash(git branch -m:*)",
        "Bash(git branch -M:*)",
        "Bash(git branch -c:*)",
        "Bash(git branch -C:*)",
        "Bash(git branch --delete:*)",
        "Bash(git branch --move:*)",
        "Bash(git branch --copy:*)",
        "Bash(git branch --force:*)",
        "Bash(git branch -u:*)",
        "Bash(git branch --set-upstream-to:*)",
        "Bash(git branch --unset-upstream:*)",
        "Bash(git branch --edit-description:*)",
        "Bash(git tag:*)",
    ):
        assert tool in DEFAULT_DISALLOWED_TOOLS
    # gh takes -R/--repo before the command group, where the `gh pr merge:*` prefix rules do not see it
    for tool in ("Bash(gh -R:*)", "Bash(gh --repo:*)", "Bash(gh --repo=:*)"):
        assert tool in DEFAULT_DISALLOWED_TOOLS
    assert "Agent" in DEFAULT_DISALLOWED_TOOLS and "Task" in DEFAULT_DISALLOWED_TOOLS
    # gh writes outside the pr/issue/repo basics, and whole groups the reviewers have no read-only use for
    for tool in (
        "Bash(gh pr update-branch:*)",
        "Bash(gh pr lock:*)",
        "Bash(gh pr unlock:*)",
        "Bash(gh pr reopen:*)",
        "Bash(gh co:*)",
        "Bash(gh issue develop:*)",
        "Bash(gh issue pin:*)",
        "Bash(gh issue unpin:*)",
        "Bash(gh issue lock:*)",
        "Bash(gh issue unlock:*)",
        "Bash(gh issue reopen:*)",
        "Bash(gh issue transfer:*)",
        "Bash(gh repo set-default:*)",
        "Bash(gh repo deploy-key:*)",
        "Bash(gh repo autolink:*)",
        "Bash(gh repo archive:*)",
        "Bash(gh repo unarchive:*)",
        "Bash(gh repo rename:*)",
        "Bash(gh repo fork:*)",
        "Bash(gh repo sync:*)",
        "Bash(gh repo create:*)",
        "Bash(gh repo clone:*)",
        "Bash(gh run download:*)",
        "Bash(gh run delete:*)",
        "Bash(gh cache delete:*)",
        "Bash(gh workflow enable:*)",
        "Bash(gh workflow disable:*)",
        "Bash(gh project:*)",
        "Bash(gh codespace:*)",
        "Bash(gh label:*)",
        "Bash(gh gist:*)",
        "Bash(gh ssh-key:*)",
        "Bash(gh gpg-key:*)",
    ):
        assert tool in DEFAULT_DISALLOWED_TOOLS


@pytest.mark.parametrize(
    "text,match",
    [
        ("min_confidence = 90\n", r"min_confidence must be a number between 0 and 1, got 90"),
        ("min_confidence = -0.1\n", r"min_confidence must be a number between 0 and 1"),
        ('min_confidence = "0.5"\n', r"min_confidence must be a number between 0 and 1"),
        ("min_confidence = nan\n", r"min_confidence must be a number between 0 and 1"),
        ("min_confidence = true\n", r"min_confidence must be a number between 0 and 1"),
        ("max_rounds = 0\n", r"max_rounds must be a whole number of at least 1"),
        ("max_rounds = 2.5\n", r"max_rounds must be a whole number of at least 1"),
        ("timeout_min = 0\n", r"timeout_min must be a number above 0"),
        ("max_refusals = -1\n", r"max_refusals must be a whole number of at least 0"),
        ("max_refusals = 2.5\n", r"max_refusals must be a whole number of at least 0"),
        ("max_refusals = true\n", r"max_refusals must be a whole number of at least 0"),
        ('effort = "max"\n', r"effort must be one of low, medium, high, xhigh"),
        ('network = "false"\n', r"network must be true or false"),
        ('self_logins = "me"\n', r"self_logins must be a list of strings"),
        ('style_own = "terse"\n', r"style_own must be one of facts, full, got 'terse'"),
        ("style_others = 1\n", r"style_others must be one of facts, full"),
    ],
)
def test_out_of_range_settings_are_value_errors(tmp_path: Path, text, match):
    p = tmp_path / "c.toml"
    p.write_text(text)
    with pytest.raises(ValueError, match=match):
        load_config(p)


def test_boundary_settings_pass(tmp_path: Path):
    p = tmp_path / "c.toml"
    p.write_text("min_confidence = 1\nmax_rounds = 1\ntimeout_min = 0.5\nmax_refusals = 0\n")
    cfg = load_config(p)
    assert cfg.min_confidence == 1 and cfg.max_rounds == 1 and cfg.timeout_min == 0.5 and cfg.max_refusals == 0
    assert load_config(tmp_path / "none.toml").min_confidence == 0.5


def test_style_keys_load(tmp_path: Path):
    p = tmp_path / "c.toml"
    p.write_text('style_own = "facts"\nstyle_others = "full"\n')
    cfg = load_config(p)
    assert (cfg.style_own, cfg.style_others) == ("facts", "full")


def test_overrides_are_validated():
    with pytest.raises(ValueError, match=r"min_confidence must be a number between 0 and 1, got 90.0"):
        apply_overrides(Config(), min_confidence=90.0)
    with pytest.raises(ValueError, match=r"max_rounds must be a whole number of at least 1"):
        apply_overrides(Config(), max_rounds=0)
    assert apply_overrides(Config(), min_confidence=0.0).min_confidence == 0.0


def test_loads_every_key(config_file: Path):
    cfg = load_config(config_file)
    assert cfg.self_logins == ["me", "me-work"]
    assert cfg.max_rounds == 3
    assert cfg.min_confidence == 0.6
    assert cfg.timeout_min == 5
    assert cfg.effort == "medium"
    assert cfg.network is False
    assert cfg.gh_accounts == {"default": "me", "work-org": "me-work"}
    assert cfg.claude_model == "claude-x"
    assert cfg.claude_allowed_tools == ["Read", "Bash(git log:*)"]
    assert cfg.claude_disallowed_tools == ["Edit", "Bash(rm:*)"]
    assert cfg.codex_model == "gpt-x"
    assert cfg.codex_sandbox == "danger-full-access"
    assert cfg.repos == {"work-org/thing": RepoLink("~/src/thing", [".env", ".claude"])}


def test_config_path_prefers_xdg(tmp_path: Path):
    assert config_path({"XDG_CONFIG_HOME": str(tmp_path)}) == tmp_path / "pr-duet" / "config.toml"
    assert config_path({"HOME": str(tmp_path)}) == tmp_path / ".config" / "pr-duet" / "config.toml"


def test_overrides_skip_none(config_file: Path):
    cfg = load_config(config_file)
    out = apply_overrides(cfg, max_rounds=2, effort=None, network=True)
    assert out.max_rounds == 2
    assert out.effort == "medium"
    assert out.network is True
    assert cfg.max_rounds == 3  # original untouched


def test_lookups(config_file: Path):
    cfg = load_config(config_file)
    assert gh_user_for(cfg, "work-org") == "me-work"
    assert gh_user_for(cfg, "someone") == "me"
    assert gh_user_for(Config(), "someone") is None
    assert repo_link_for(cfg, "work-org", "thing") == RepoLink("~/src/thing", [".env", ".claude"])
    assert repo_link_for(cfg, "work-org", "other") is None


def test_lookups_ignore_owner_case(config_file: Path):
    cfg = load_config(config_file)
    assert gh_user_for(cfg, "Work-Org") == "me-work"
    assert repo_link_for(cfg, "WORK-ORG", "Thing") == RepoLink("~/src/thing", [".env", ".claude"])
    mixed = Config(gh_accounts={"Work-Org": "me-work"}, repos={"Work-Org/Thing": RepoLink("~/t", [])})
    assert gh_user_for(mixed, "work-org") == "me-work"
    assert repo_link_for(mixed, "work-org", "thing") == RepoLink("~/t", [])


def test_unknown_key_is_an_error(tmp_path: Path):
    p = tmp_path / "c.toml"
    p.write_text("max_round = 3\n")
    try:
        load_config(p)
    except ValueError as e:
        assert "max_round" in str(e)
    else:
        raise AssertionError("unknown key accepted")


def test_codex_allowed_tools_default_to_linear_reads_and_load(tmp_path: Path):
    assert (
        Config().codex_allowed_tools
        == DEFAULT_CODEX_ALLOWED_TOOLS
        == [
            "mcp__linear__get_issue",
            "mcp__linear__list_comments",
            "mcp__linear__list_issues",
        ]
    )
    p = tmp_path / "c.toml"
    p.write_text('[codex]\nallowed_tools = ["mcp__tableau__list-datasources"]\n')
    assert load_config(p).codex_allowed_tools == ["mcp__tableau__list-datasources"]
    p.write_text("[codex]\nallowed_tools = []\n")  # empty is a choice: no Codex MCP tool at all
    assert load_config(p).codex_allowed_tools == []
    p.write_text('[codex]\nmodel = "m"\n')
    assert load_config(p).codex_allowed_tools == DEFAULT_CODEX_ALLOWED_TOOLS


@pytest.mark.parametrize(
    "tools", ['["mcp__linear__*"]', '["mcp__linear"]', '["mcp__a__b__c"]', '["Bash(ls:*)"]', '"mcp__linear__x"', "[1]"]
)
def test_codex_allowed_tools_take_exact_mcp_names_only(tmp_path: Path, tools):
    p = tmp_path / "c.toml"
    p.write_text(f"[codex]\nallowed_tools = {tools}\n")
    with pytest.raises(ValueError, match=r"\[codex\] allowed_tools must list exact MCP tool names"):
        load_config(p)


@pytest.mark.parametrize(
    "text,match",
    [
        ('claude = "m"\n', r"\[claude\] and \[codex\] must be tables"),
        ("codex = 1\n", r"\[claude\] and \[codex\] must be tables"),
        ('gh_accounts = "x"\n', r"\[gh_accounts\] must be a table of strings"),
        ("[gh_accounts]\na = 1\n", r"\[gh_accounts\] must be a table of strings"),
        ("[repos.x]\nlink = []\n", r"\[repos.x\] needs trusted_clone"),
        ("repos = 3\n", r"\[repos\] must be a table"),
    ],
)
def test_bad_shapes_are_value_errors(tmp_path: Path, text, match):
    p = tmp_path / "c.toml"
    p.write_text(text)
    with pytest.raises(ValueError, match=match):
        load_config(p)
