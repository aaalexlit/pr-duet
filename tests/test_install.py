import io
import os
from pathlib import Path

import pytest

from pr_duet.cli import main
from pr_duet.install import MARKER, package_skills

ROOT = Path(__file__).parent.parent
NAMES = ["pr-duet", "pr-duet-loop"]


@pytest.fixture
def claude(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(d))
    return d


def run(*args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    rc = main(["install-skills", *args], out=out, err=err)
    return rc, out.getvalue(), err.getvalue()


def test_the_package_ships_both_skills_and_the_repo_root_links_to_them():
    assert sorted(p.name for p in package_skills().iterdir() if (p / "SKILL.md").is_file()) == NAMES
    assert (ROOT / "skills").resolve() == package_skills()  # tests, CLAUDE.md and docs keep using skills/...


def test_copies_each_skill_into_claude_config_dir(claude):
    rc, out, err = run()
    assert rc == 0, err
    for name in NAMES:
        t = claude / "skills" / name
        assert not t.is_symlink() and t.is_dir()
        assert (t / "SKILL.md").read_text() == (package_skills() / name / "SKILL.md").read_text()
        assert (t / MARKER).is_file()
        assert f"{name}: copied to {t}" in out
    assert len(out.splitlines()) == 2
    assert not list((claude / "skills").glob(".*pr-duet-tmp"))


def test_without_claude_config_dir_it_installs_under_home(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    rc, _, err = run()
    assert rc == 0, err
    assert (tmp_path / "home" / ".claude" / "skills" / "pr-duet" / "SKILL.md").is_file()


def test_a_rerun_overwrites_its_own_copy(claude):
    assert run()[0] == 0
    stale = claude / "skills" / "pr-duet" / "SKILL.md"
    stale.write_text("old version")
    (claude / "skills" / "pr-duet" / "leftover.md").write_text("from an older release")
    rc, _, err = run()
    assert rc == 0, err
    assert stale.read_text() == (package_skills() / "pr-duet" / "SKILL.md").read_text()
    assert not (claude / "skills" / "pr-duet" / "leftover.md").exists()


def test_link_points_at_the_installed_package(claude):
    rc, out, err = run("--link")
    assert rc == 0, err
    for name in NAMES:
        t = claude / "skills" / name
        assert t.is_symlink()
        assert Path(os.readlink(t)) == package_skills() / name
        assert f"{name}: linked {t} -> {package_skills() / name}" in out


def test_link_and_copy_replace_each_other(claude):
    assert run("--link")[0] == 0
    rc, _, err = run()  # its own link is not foreign
    assert rc == 0, err
    assert not (claude / "skills" / "pr-duet").is_symlink()
    rc, _, err = run("--link")
    assert rc == 0, err
    assert (claude / "skills" / "pr-duet").is_symlink()


def test_a_link_into_another_pr_duet_clone_counts_as_ours(claude, tmp_path):
    # a manual `ln -sfn <clone>/skills/pr-duet ~/.claude/skills/pr-duet` from before install-skills existed
    other = tmp_path / "old-clone" / "skills"
    for name in NAMES:
        (other / name).mkdir(parents=True)
        (other / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: old\n---\nold body\n")
        (claude / "skills").mkdir(parents=True, exist_ok=True)
        (claude / "skills" / name).symlink_to(other / name)
    rc, _, err = run()
    assert rc == 0, err
    assert (claude / "skills" / "pr-duet" / MARKER).is_file()
    assert (other / "pr-duet" / "SKILL.md").read_text().endswith("old body\n")  # the link was replaced, not followed


@pytest.mark.parametrize("kind", ["dir", "file", "link elsewhere", "dangling link", "dir named like ours"])
def test_refuses_what_it_did_not_write_and_changes_nothing(claude, tmp_path, kind):
    skills = claude / "skills"
    skills.mkdir(parents=True)
    t = skills / "pr-duet-loop"
    if kind == "dir":
        t.mkdir()
        (t / "SKILL.md").write_text("mine")
    elif kind == "file":
        t.write_text("mine")
    elif kind == "link elsewhere":
        (tmp_path / "elsewhere").mkdir()
        t.symlink_to(tmp_path / "elsewhere")
    elif kind == "dangling link":
        t.symlink_to(tmp_path / "gone" / "skills" / "pr-duet-loop")
    else:  # a skills/pr-duet-loop dir whose SKILL.md names another skill
        d = tmp_path / "x" / "skills" / "pr-duet-loop"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text("---\nname: something-else\n---\n")
        t.symlink_to(d)
    before = os.readlink(t) if t.is_symlink() else None
    for args in ((), ("--link",), ("--uninstall",)):
        rc, out, err = run(*args)
        assert rc == 1
        assert str(t) in err and "nothing changed" in err
        assert out == ""
        assert not (skills / "pr-duet").exists()  # the other skill is not written either
    if before is not None:
        assert os.readlink(t) == before
    elif kind == "dir":
        assert (t / "SKILL.md").read_text() == "mine"
    else:
        assert t.read_text() == "mine"


def test_uninstall_removes_copies_and_links_and_nothing_else(claude):
    skills = claude / "skills"
    skills.mkdir(parents=True)
    (skills / "someone-elses").mkdir()
    assert run()[0] == 0
    rc, out, err = run("--uninstall")
    assert rc == 0, err
    assert sorted(p.name for p in skills.iterdir()) == ["someone-elses"]
    assert "pr-duet: removed" in out and "pr-duet-loop: removed" in out
    assert run("--link")[0] == 0
    assert run("--uninstall")[0] == 0
    assert sorted(p.name for p in skills.iterdir()) == ["someone-elses"]
    for name in NAMES:
        assert (package_skills() / name / "SKILL.md").is_file()  # removing a link never touches its target
    rc, out, _ = run("--uninstall")
    assert rc == 0 and "pr-duet: not installed at" in out


def test_link_and_uninstall_together_are_a_usage_error(claude, capsys):
    assert main(["install-skills", "--link", "--uninstall"]) == 2
    assert not claude.exists()


def test_a_broken_config_does_not_block_it(claude, tmp_path, monkeypatch):
    (tmp_path / "xdg" / "pr-duet").mkdir(parents=True)
    (tmp_path / "xdg" / "pr-duet" / "config.toml").write_text("not = [valid toml")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    rc, _, err = run()
    assert rc == 0, err
