from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_skill_frontmatter_and_rules():
    text = (ROOT / "skills" / "pr-duet" / "SKILL.md").read_text()
    head = text.split("---")[1]
    assert "name: pr-duet" in head and "description:" in head
    assert "pr-duet review" in text and "--dry-run" in text and "--yes --event" in text
    assert "never review the diff yourself" in text.lower()
    # free user text reaches the shell only here: double quotes would run its backticks and $(...)
    assert "--directions '<text>'" in text and '--directions "' not in text
    assert "--since <sha>" in text
    assert "`### Pre-existing issues` were already at base" in text
    assert '"is closed" or "is merged"' in text


def test_readme_covers_install_config_and_exit_codes():
    text = (ROOT / "README.md").read_text()
    for needle in (
        "uv tool install",
        "uv tool install git+https://github.com/",
        "pr-duet install-skills",
        "install-skills --link",
        "install-skills --uninstall",
        "uv tool upgrade pr-duet",
        "config.toml",
        "exit 3",
        "--no-network",
        "gh_accounts",
        "trusted_clone",
        "disallowed_tools",
        "already at base",
    ):
        assert needle in text, needle
