"""Content-addressed blob storage (ADR 0003 D8).

Files live at ``<root>/<aa>/<bb>/<sha256>``. Writes go to a temporary file in the same
directory tree and are renamed into place, so a crash never leaves a partial blob under
a valid name. Names are validated hex digests, so no caller can escape the root.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import tempfile
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Final, Protocol

_SHA256: Final = re.compile(r"^[0-9a-f]{64}$")


class BlobTooLargeError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class StoredBlob:
    sha256: str
    size: int


class BlobStore(Protocol):
    async def put(self, chunks: AsyncIterator[bytes], *, max_bytes: int) -> StoredBlob: ...

    def read(self, sha256: str) -> bytes:
        """Blocking: call from a worker thread. FileNotFoundError if absent."""
        ...

    def delete(self, sha256: str) -> bool: ...

    def path(self, sha256: str) -> Path: ...


class LocalBlobStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, sha256: str) -> Path:
        if not _SHA256.match(sha256):
            raise ValueError("invalid blob id")
        return self.root / sha256[:2] / sha256[2:4] / sha256

    async def put(self, chunks: AsyncIterator[bytes], *, max_bytes: int) -> StoredBlob:
        # File-system calls run in worker threads so large uploads never block the loop.
        fd, tmp_name = await asyncio.to_thread(self._open_temp)
        tmp = Path(tmp_name)
        digest = hashlib.sha256()
        size = 0
        try:
            with os.fdopen(fd, "wb") as out:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > max_bytes:
                        raise BlobTooLargeError(f"exceeds {max_bytes} bytes")
                    digest.update(chunk)
                    await asyncio.to_thread(out.write, chunk)
                await asyncio.to_thread(_flush_and_sync, out)
            sha = digest.hexdigest()
            await asyncio.to_thread(_commit, tmp, self.path(sha))
            return StoredBlob(sha, size)
        finally:
            await asyncio.to_thread(tmp.unlink, missing_ok=True)

    def _open_temp(self) -> tuple[int, str]:
        tmp_dir = self.root / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        return tempfile.mkstemp(dir=tmp_dir)

    def read(self, sha256: str) -> bytes:
        return self.path(sha256).read_bytes()

    def delete(self, sha256: str) -> bool:
        target = self.path(sha256)
        try:
            target.unlink()
        except FileNotFoundError:
            return False
        return True


def _flush_and_sync(out: BinaryIO) -> None:
    out.flush()
    os.fsync(out.fileno())


def _commit(tmp: Path, final: Path) -> None:
    final.parent.mkdir(parents=True, exist_ok=True)
    os.replace(tmp, final)  # atomic; identical content may already exist
    final.chmod(0o440)
