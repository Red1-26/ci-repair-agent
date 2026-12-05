"""The analyzed repository's files at one commit, in a temporary directory (CLAUDE.md, rule 4).

The files come from GitHub's archive of the commit, not from ``git clone``: no git configuration or
hook of the repository comes with them. The archive is untrusted input, so it is not handed to
``tarfile``'s extraction: each member is checked and written by this module. Only directories and
regular files are written; links and special files are left out and listed, and so are names that
cannot be written safely on every OS. Sizes and counts are capped.

The checkout must be readable by the containers' unprivileged user (ADR-0002): directories are
written 0755 and files 0644 (0755 when executable).
"""

from __future__ import annotations

import io
import shutil
import stat
import tarfile
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ci_agent.github import GitHubClient

MAX_FILES = 20_000
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 300 * 1024 * 1024

_DIRECTORY_MODE = 0o755
_FILE_MODE = 0o644
_EXECUTABLE_MODE = 0o755
# Characters and names Windows cannot hold in a file name (the agent also runs on Windows).
_WINDOWS_FORBIDDEN = set('<>:"|?*\\') | {chr(code) for code in range(32)}
_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"{p}{n}" for p in ("COM", "LPT") for n in "123456789"
}


class CheckoutError(Exception):
    """The archive cannot be checked out safely."""


@dataclass(frozen=True)
class Checkout:
    root: Path
    files: int
    #: Members left out: links, special files and names that cannot be written safely.
    skipped: tuple[str, ...]


@contextmanager
def temporary_directory() -> Generator[Path]:
    """A new directory, readable by the containers' user, removed with everything in it on exit."""
    path = Path(tempfile.mkdtemp(prefix="ci-agent-"))
    try:
        path.chmod(_DIRECTORY_MODE)
        yield path
    finally:
        shutil.rmtree(path, onexc=_force_remove)


def fetch_checkout(github: GitHubClient, repository: str, sha: str, destination: Path) -> Checkout:
    """Download the repository at commit ``sha`` and write its files into ``destination``."""
    return extract_tarball(github.tarball(repository, sha), destination)


def extract_tarball(data: bytes, destination: Path) -> Checkout:
    """Write the files of a GitHub archive (gzipped tar, one top directory) into ``destination``,
    which must be an empty directory."""
    root = destination.resolve()
    if not root.is_dir() or any(root.iterdir()):
        raise CheckoutError(f"the destination is not an empty directory: {root}")
    skipped: list[str] = []
    written: set[str] = set()
    files = 0
    total = 0
    top: str | None = None
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            for member in archive:
                parts = PurePosixPath(member.name).parts
                if not parts or parts[0] in ("/", "..", "."):
                    raise CheckoutError(
                        f"an archive member is outside the archive: {member.name!r}"
                    )
                if top is None:
                    top = parts[0]
                elif parts[0] != top:
                    raise CheckoutError("the archive has more than one top directory")
                relative = parts[1:]
                if not relative:
                    continue  # the top directory itself
                name = "/".join(relative)
                if not (member.isdir() or member.isreg()) or not _safe_name(relative):
                    skipped.append(name)
                    continue
                # On a case-insensitive file system, README and readme would be the same file.
                if name.casefold() in written:
                    skipped.append(name)
                    continue
                written.add(name.casefold())
                target = root.joinpath(*relative)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    target.chmod(_DIRECTORY_MODE)
                    continue
                files += 1
                total += member.size
                if files > MAX_FILES:
                    raise CheckoutError(f"the archive has more than {MAX_FILES} files")
                if member.size > MAX_FILE_BYTES:
                    raise CheckoutError(f"{name} is larger than {MAX_FILE_BYTES} bytes")
                if total > MAX_TOTAL_BYTES:
                    raise CheckoutError(f"the archive is larger than {MAX_TOTAL_BYTES} bytes")
                source = archive.extractfile(member)
                if source is None:
                    skipped.append(name)
                    continue
                _make_parents(target, root)
                target.write_bytes(source.read())
                executable = member.mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                target.chmod(_EXECUTABLE_MODE if executable else _FILE_MODE)
    except (tarfile.TarError, EOFError, OSError) as error:
        raise CheckoutError(f"the archive cannot be read: {error}") from None
    if top is None:
        raise CheckoutError("the archive is empty")
    return Checkout(root, files, tuple(skipped))


def _safe_name(parts: tuple[str, ...]) -> bool:
    for part in parts:
        if part in ("", ".", "..") or part != part.rstrip(" ."):
            return False
        if any(character in _WINDOWS_FORBIDDEN for character in part):
            return False
        if part.split(".")[0].upper() in _WINDOWS_RESERVED:
            return False
    return True


def _make_parents(target: Path, root: Path) -> None:
    parent = target.parent
    if not parent.resolve().is_relative_to(root):
        raise CheckoutError(f"an archive member is outside the checkout: {target}")
    for directory in reversed([parent, *parent.parents]):
        if directory.is_relative_to(root) and not directory.exists():
            directory.mkdir()
            directory.chmod(_DIRECTORY_MODE)


def _force_remove(function: object, path: str, error: BaseException) -> None:
    """Remove read-only files too (Windows refuses to delete them)."""
    del function, error
    target = Path(path)
    target.chmod(stat.S_IWRITE | stat.S_IREAD)
    if target.is_dir():
        target.rmdir()
    else:
        target.unlink()
