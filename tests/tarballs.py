"""Repository archives made for the tests, shaped like GitHub's: gzipped tar, one top directory."""

from __future__ import annotations

import io
import tarfile
from collections.abc import Mapping

TOP = "Red1-26-ci-repair-playground-f1ace1c"


def make_tarball(
    files: Mapping[str, str | bytes],
    *,
    top: str = TOP,
    extra: tuple[tarfile.TarInfo, ...] = (),
    executable: tuple[str, ...] = (),
) -> bytes:
    """An archive with ``files`` (path: content) below ``top``, then the ``extra`` members as
    they are (links, devices, odd names), with no content."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.PAX_FORMAT) as archive:
        archive.addfile(_directory(top))
        directories: set[str] = set()
        for path, content in files.items():
            parts = path.split("/")
            for depth in range(1, len(parts)):
                directory = "/".join(parts[:depth])
                if directory not in directories:
                    directories.add(directory)
                    archive.addfile(_directory(f"{top}/{directory}"))
            data = content.encode() if isinstance(content, str) else content
            info = tarfile.TarInfo(f"{top}/{path}")
            info.size = len(data)
            info.mode = 0o755 if path in executable else 0o664
            archive.addfile(info, io.BytesIO(data))
        for info in extra:
            archive.addfile(info)
    return buffer.getvalue()


def member(name: str, kind: bytes, linkname: str = "") -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    return info


def _directory(name: str) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    info.mode = 0o775
    return info
