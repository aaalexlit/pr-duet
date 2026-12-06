"""`pr-duet install-skills`: the Claude Code skills shipped in the package, copied or linked into Claude's skills dir.

See docs/architecture.md (Skills).
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import TextIO

MARKER = ".installed-by-pr-duet"  # in a copied skill dir: pr-duet wrote it, so a re-run may overwrite it
MARKER_TEXT = "Written by `pr-duet install-skills`; `pr-duet install-skills --uninstall` removes this directory.\n"


def package_skills() -> Path:
    """The skills inside the installed package; with an editable install, the clone's `src/pr_duet/skills`."""
    return Path(__file__).resolve().parent / "skills"


def claude_dir(env: Mapping[str, str]) -> Path:
    configured = env.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".claude"


def skill_names(source: Path) -> list[str]:
    return sorted(p.name for p in source.iterdir() if p.is_dir() and (p / "SKILL.md").is_file())


def _frontmatter_name(skill_dir: Path) -> str | None:
    try:
        lines = (skill_dir / "SKILL.md").read_text().splitlines()
    except OSError:
        return None
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:]:
        if line.strip() == "---":
            return None
        key, _, value = line.partition(":")
        if key.strip() == "name":
            return value.strip()
    return None


def _is_ours(target: Path, name: str, source: Path) -> bool:
    """A link into a pr-duet `skills/<name>` directory (this package's, or another clone's or install's), or a
    directory carrying the marker a copy leaves. Anything else at the path is the user's, and is left alone."""
    if target.is_symlink():
        real = Path(os.path.realpath(target))
        if real == source.resolve():
            return True
        return real.name == name and real.parent.name == "skills" and _frontmatter_name(real) == name
    return target.is_dir() and (target / MARKER).is_file()


def _exists(target: Path) -> bool:
    return target.is_symlink() or target.exists()  # a dangling link still occupies the path


def _remove(target: Path) -> None:
    if target.is_symlink() or not target.is_dir():
        target.unlink()
    else:
        shutil.rmtree(target)


def install_skills(env: Mapping[str, str], *, link: bool, uninstall: bool, out: TextIO, err: TextIO) -> int:
    """Copy (or with `link`, symlink) every packaged skill to `<claude dir>/skills/<name>`, or remove what an earlier
    run put there. Refuses, changing nothing, when any target is something pr-duet did not write."""
    source = package_skills()
    names = skill_names(source) if source.is_dir() else []
    if not names:
        print(f"pr-duet: no skills found in {source}", file=err)
        return 1
    root = claude_dir(env) / "skills"
    targets = {name: root / name for name in names}
    foreign = [t for name, t in targets.items() if _exists(t) and not _is_ours(t, name, source / name)]
    if foreign:
        for t in foreign:
            print(f"pr-duet: {t} exists and was not installed by pr-duet; move it away and run again", file=err)
        print("pr-duet: nothing changed", file=err)
        return 1
    try:
        if uninstall:
            for name, t in targets.items():
                if _exists(t):
                    _remove(t)
                    print(f"{name}: removed {t}", file=out)
                else:
                    print(f"{name}: not installed at {t}", file=out)
            return 0
        root.mkdir(parents=True, exist_ok=True)
        for name, t in targets.items():
            if link:
                if _exists(t):
                    _remove(t)
                t.symlink_to(source / name, target_is_directory=True)
                print(f"{name}: linked {t} -> {source / name}", file=out)
            else:
                _copy(source / name, t)
                print(f"{name}: copied to {t}", file=out)
    except OSError as e:
        print(f"pr-duet: install-skills: {e}", file=err)
        return 1
    return 0


def _copy(src: Path, target: Path) -> None:
    """Copy next to the target first, so a failed copy never leaves a half-written skill without its marker."""
    staging = target.with_name(f".{target.name}.pr-duet-tmp")
    if _exists(staging):
        _remove(staging)
    shutil.copytree(src, staging, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
    (staging / MARKER).write_text(MARKER_TEXT)
    if _exists(target):
        _remove(target)
    staging.rename(target)
