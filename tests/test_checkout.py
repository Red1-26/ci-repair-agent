"""Tests for checking out a repository from its archive, against hostile archives too."""

from __future__ import annotations

import io
import os
import stat
import tarfile
from pathlib import Path

import pytest
from pydantic import SecretStr

from ci_agent import checkout as checkout_module
from ci_agent.checkout import (
    CheckoutError,
    extract_tarball,
    fetch_checkout,
    temporary_directory,
)
from ci_agent.github import GitHubClient
from fake_github import REPOSITORY, TOKEN, FakeGitHub
from tarballs import TOP, make_tarball, member

SHA = "f1ace1cf16dfbad8096f9d2156082416a26683ea"
FILES = {
    "pyproject.toml": '[project]\nname = "invoicer"\n',
    "src/invoicer/__init__.py": "",
    "src/invoicer/catalog.py": "CODES = ['A']\n",
    "tests/test_catalog.py": "def test_codes():\n    pass\n",
}


def test_the_files_are_written_without_the_top_directory(tmp_path: Path) -> None:
    checkout = extract_tarball(make_tarball(FILES), tmp_path)
    assert checkout.root == tmp_path.resolve()
    assert checkout.files == len(FILES)
    assert checkout.skipped == ()
    for path, content in FILES.items():
        assert (tmp_path / path).read_text() == content
    assert not (tmp_path / TOP).exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_the_files_are_readable_by_the_containers_user(tmp_path: Path) -> None:
    extract_tarball(make_tarball(FILES, executable=("tests/test_catalog.py",)), tmp_path)
    assert stat.S_IMODE((tmp_path / "src").stat().st_mode) == 0o755
    assert stat.S_IMODE((tmp_path / "src/invoicer/catalog.py").stat().st_mode) == 0o644
    assert stat.S_IMODE((tmp_path / "tests/test_catalog.py").stat().st_mode) == 0o755


@pytest.mark.parametrize(
    ("kind", "linkname"),
    [
        (tarfile.SYMTYPE, "/etc/passwd"),
        (tarfile.SYMTYPE, "../../outside"),
        (tarfile.SYMTYPE, "pyproject.toml"),
        (tarfile.LNKTYPE, f"{TOP}/pyproject.toml"),
        (tarfile.CHRTYPE, ""),
        (tarfile.FIFOTYPE, ""),
    ],
)
def test_links_and_special_files_are_left_out(tmp_path: Path, kind: bytes, linkname: str) -> None:
    archive = make_tarball(FILES, extra=(member(f"{TOP}/odd", kind, linkname),))
    checkout = extract_tarball(archive, tmp_path)
    assert checkout.skipped == ("odd",)
    assert not (tmp_path / "odd").exists()
    assert not (tmp_path / "odd").is_symlink()


@pytest.mark.parametrize(
    "name",
    ["a:b.txt", "CON", "nul.txt", "back\\slash.py", "trailing.", "trailing ", "x/../../../evil"],
)
def test_names_that_cannot_be_written_safely_are_left_out(tmp_path: Path, name: str) -> None:
    checkout = extract_tarball(make_tarball({**FILES, name: "x"}), tmp_path)
    assert name in checkout.skipped
    assert checkout.files == len(FILES)
    assert not (tmp_path.parent / "evil").exists()


def test_a_name_that_differs_only_by_case_is_left_out(tmp_path: Path) -> None:
    checkout = extract_tarball(make_tarball({"README.md": "a", "readme.md": "b"}), tmp_path)
    assert checkout.skipped == ("readme.md",)
    assert (tmp_path / "README.md").read_text() == "a"


@pytest.mark.parametrize("name", ["../evil", "/etc/evil"])
def test_a_member_outside_the_archive_is_refused(tmp_path: Path, name: str) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo(name)
        archive.addfile(info, io.BytesIO(b""))
    with pytest.raises(CheckoutError, match="outside the archive"):
        extract_tarball(buffer.getvalue(), tmp_path)


def test_an_archive_with_two_top_directories_is_refused(tmp_path: Path) -> None:
    archive = make_tarball(FILES, extra=(member("other/file", tarfile.REGTYPE),))
    with pytest.raises(CheckoutError, match="more than one top directory"):
        extract_tarball(archive, tmp_path)


def test_too_many_files_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checkout_module, "MAX_FILES", 3)
    with pytest.raises(CheckoutError, match="more than 3 files"):
        extract_tarball(make_tarball(FILES), tmp_path)


def test_a_file_too_large_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checkout_module, "MAX_FILE_BYTES", 10)
    with pytest.raises(CheckoutError, match="larger than 10 bytes"):
        extract_tarball(make_tarball(FILES), tmp_path)


def test_an_archive_too_large_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checkout_module, "MAX_TOTAL_BYTES", 30)
    with pytest.raises(CheckoutError, match="archive is larger than 30 bytes"):
        extract_tarball(make_tarball(FILES), tmp_path)


def test_the_destination_must_be_empty(tmp_path: Path) -> None:
    (tmp_path / "there").write_text("x")
    with pytest.raises(CheckoutError, match="not an empty directory"):
        extract_tarball(make_tarball(FILES), tmp_path)


@pytest.mark.parametrize("data", [b"", b"not a tarball", b"\x1f\x8b\x08\x00broken"])
def test_an_unreadable_archive_is_refused(tmp_path: Path, data: bytes) -> None:
    with pytest.raises(CheckoutError, match="cannot be read"):
        extract_tarball(data, tmp_path)


def test_an_empty_archive_is_refused(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz"):
        pass
    with pytest.raises(CheckoutError, match="empty"):
        extract_tarball(buffer.getvalue(), tmp_path)


def test_a_temporary_directory_is_removed_with_its_read_only_files() -> None:
    with temporary_directory() as directory:
        (directory / "sub").mkdir()
        locked = directory / "sub" / "locked.txt"
        locked.write_text("x")
        locked.chmod(stat.S_IREAD)
        assert directory.name.startswith("ci-agent-")
    assert not directory.exists()


def test_the_checkout_is_fetched_from_github(tmp_path: Path) -> None:
    fake = FakeGitHub(tarballs={SHA: make_tarball(FILES)})
    with GitHubClient(SecretStr(TOKEN), transport=fake.transport()) as github:
        checkout = fetch_checkout(github, REPOSITORY, SHA, tmp_path)
    assert checkout.files == len(FILES)
    to_api, to_storage = fake.requests
    assert to_api.url.path == f"/repos/{REPOSITORY}/tarball/{SHA}"
    assert "authorization" not in to_storage.headers
