"""Check that a release tag, pyproject.toml and gorde.__version__ all agree.

uv run python scripts/check_release_version.py v1.2.3
uv run python scripts/check_release_version.py v1.2.3rc1 --github-output "$GITHUB_OUTPUT"

A release that ships a wheel whose version does not match its tag is unrecoverable:
PyPI never lets that filename be reused. This runs before anything is published.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# PEP 440 release segment plus the pre/post/dev suffixes we would plausibly tag.
TAG_RE = re.compile(r"^v(?P<version>\d+\.\d+\.\d+(?:(?:a|b|rc)\d+|\.post\d+|\.dev\d+)?)$")
VERSION_ASSIGN_RE = re.compile(r'^__version__\s*=\s*"(?P<version>[^"]+)"', re.MULTILINE)
PRERELEASE_RE = re.compile(r"(?:a|b|rc)\d+|\.dev\d+")


class VersionMismatch(Exception):
    pass


def pyproject_version(root: Path = ROOT) -> str:
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    return str(data["project"]["version"])


def module_version(root: Path = ROOT) -> str:
    text = (root / "src" / "gorde" / "_version.py").read_text(encoding="utf-8")
    match = VERSION_ASSIGN_RE.search(text)
    if match is None:
        raise VersionMismatch("src/gorde/_version.py has no __version__ assignment")
    return match.group("version")


def version_from_tag(tag: str) -> str:
    match = TAG_RE.match(tag)
    if match is None:
        raise VersionMismatch(f"tag {tag!r} is not vX.Y.Z (optionally rcN, .postN, .devN)")
    return match.group("version")


def is_prerelease(version: str) -> bool:
    return PRERELEASE_RE.search(version) is not None


def check(tag: str, root: Path = ROOT) -> str:
    """Return the version the tag names, or raise if the three sources disagree."""
    version = version_from_tag(tag)
    declared = {
        "pyproject.toml": pyproject_version(root),
        "src/gorde/_version.py": module_version(root),
    }
    wrong = {source: value for source, value in declared.items() if value != version}
    if wrong:
        detail = ", ".join(f"{source} says {value}" for source, value in sorted(wrong.items()))
        raise VersionMismatch(f"tag {tag} means version {version}, but {detail}")
    return version


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", help="the release tag, e.g. v1.2.3")
    parser.add_argument("--github-output", help="path to append version= and prerelease= to")
    args = parser.parse_args(argv)

    try:
        version = check(args.tag)
    except VersionMismatch as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1

    prerelease = is_prerelease(version)
    sys.stdout.write(f"{args.tag} -> {version} (prerelease: {str(prerelease).lower()})\n")
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as handle:
            handle.write(f"version={version}\n")
            handle.write(f"prerelease={str(prerelease).lower()}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
