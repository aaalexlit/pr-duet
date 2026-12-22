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


def test_loop_skill_reads_a_clean_review_without_a_table():
    from pr_duet.diff import DiffMap
    from pr_duet.render import RenderMeta, render_review
    from pr_duet.state import ReviewState

    text = (ROOT / "skills" / "pr-duet-loop" / "SKILL.md").read_text()
    assert "`| Level | Count |` table" in text
    assert "its second line starts with `pr-duet found no issues`, reply with every count as 0" in text
    # an unchecked earlier blocker is no clean result, though the counts are all 0
    assert "every line of `review.md` that starts with `Not checked:`" in text
    assert "- Any `Not checked:` line:" in text
    assert text.index("- Any `Not checked:` line:") < text.index("- P0 + P1 + P2 = 0: the PR is clean")
    st = ReviewState(4, 0.5)
    st.end_round(1)
    body = render_review(st, DiffMap(), RenderMeta("a" * 40, 1)).body
    assert "| Level |" not in body and body.splitlines()[1].startswith("pr-duet found no issues")


def test_loop_skill_follows_the_link_of_a_still_open_line_without_evidence():
    text = (ROOT / "skills" / "pr-duet-loop" / "SKILL.md").read_text()
    assert text.count("### Still open from earlier reviews") == 2  # the fix brief and triage
    assert "gh api --hostname <HOST> repos/<owner>/<repo>/pulls/comments/<id>" in text
