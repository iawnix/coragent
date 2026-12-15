"""Safe payload storage for registered Artifacts.

Callers provide an Artifact ID. The store persists the payload and returns
its verified location, digest, and size for the Artifact Store manifest.
Research notes only reference these materials; they do not own their metadata.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import mimetypes
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
from typing import BinaryIO

from research_agent.foundation.path_safety import PathSafetyError, lexical_path, path_has_symlink


_ARTIFACT_ID = re.compile(r"^art_[1-9][0-9]*$")
_CHUNK_SIZE = 1024 * 1024


class ArtifactPayloadError(ValueError):
    """Raised when a physical Artifact payload is unsafe or inconsistent."""


@dataclass(frozen=True)
class PayloadReceipt:
    """Verified physical metadata returned by a payload write/read."""

    artifact_id: str
    location: str
    sha256: str
    size_bytes: int
    media_type: str

    def as_dict(self) -> dict[str, object]:
        return {
            "artifact_id": self.artifact_id,
            "location": self.location,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "media_type": self.media_type,
        }


class PayloadStore:
    """Store one immutable payload under ``root/<artifact_id>/payload``.

    The store does not write a manifest beside the payload.  Keeping metadata
    in two places would create a second Artifact registry; the caller commits
    the returned receipt through Research State instead.
    """

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = lexical_path(root)
        if path_has_symlink(self.root):
            raise ArtifactPayloadError(f"artifact payload root contains a symbolic link: {self.root}")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)

    def _open_artifact_dir_fd(self, artifact_id: str, *, create: bool = True) -> tuple[int, Path]:
        """Safely open (and optionally create) ``root/<artifact_id>`` without following symlinks."""
        if path_has_symlink(self.root):
            raise ArtifactPayloadError(f"artifact payload root contains a symbolic link: {self.root}")
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            root_fd = os.open(self.root, dir_flags)
        except OSError as exc:
            raise ArtifactPayloadError(f"artifact payload root is unsafe or inaccessible: {self.root}: {exc}") from exc
        try:
            if create:
                try:
                    os.mkdir(artifact_id, 0o700, dir_fd=root_fd)
                except FileExistsError:
                    pass
            try:
                art_fd = os.open(artifact_id, dir_flags, dir_fd=root_fd)
            except FileNotFoundError as exc:
                raise ArtifactPayloadError(f"artifact payload does not exist: {self._payload_path(artifact_id)}") from exc
            except OSError as exc:
                raise ArtifactPayloadError(
                    f"artifact directory contains a symbolic link or is not a directory: {self.root / artifact_id}"
                ) from exc
        finally:
            os.close(root_fd)
        return art_fd, self.root / artifact_id

    @staticmethod
    def _open_regular_readonly(path: Path, *, dir_fd: int | None = None, label: str = "payload") -> int:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(path if dir_fd is None else path.name, flags, dir_fd=dir_fd)
        except FileNotFoundError as exc:
            raise ArtifactPayloadError(f"{label} does not exist: {path}") from exc
        except OSError as exc:
            raise ArtifactPayloadError(f"cannot open {label}: {path}: {exc}") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ArtifactPayloadError(f"{label} must be a regular file: {path}")
            if hasattr(os, "set_blocking"):
                os.set_blocking(fd, True)
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _write_stream_into_dir(
        self,
        artifact_id: str,
        art_fd: int,
        stream: BinaryIO,
        *,
        media_type: str | None = None,
        expected_sha256: str | None = None,
        source_name: str | os.PathLike[str] | None = None,
    ) -> PayloadReceipt:
        destination = self._payload_path(artifact_id)
        temp_name = f".payload.{os.urandom(12).hex()}.tmp"
        out_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(temp_name, out_flags, 0o600, dir_fd=art_fd)
        temp_created = True
        try:
            hasher = hashlib.sha256()
            size = 0
            with os.fdopen(descriptor, "wb") as output_handle:
                descriptor = -1
                while chunk := stream.read(_CHUNK_SIZE):
                    hasher.update(chunk)
                    output_handle.write(chunk)
                    size += len(chunk)
                output_handle.flush()
                os.fsync(output_handle.fileno())
            digest = f"sha256:{hasher.hexdigest()}"
            self._check_expected_digest(expected_sha256, digest)
            try:
                existing_st = os.lstat("payload", dir_fd=art_fd)
            except FileNotFoundError:
                existing_st = None
            if existing_st is not None:
                return self._verify_existing_in_dir(artifact_id, art_fd, digest, size, media_type, source_name)
            os.replace(temp_name, "payload", src_dir_fd=art_fd, dst_dir_fd=art_fd)
            temp_created = False
            os.fsync(art_fd)
            return self._receipt(artifact_id, destination, digest, size, media_type, source_name)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            if temp_created:
                try:
                    os.unlink(temp_name, dir_fd=art_fd)
                except FileNotFoundError:
                    pass

    def put_stream(
        self,
        artifact_id: str,
        stream: BinaryIO,
        *,
        media_type: str | None = None,
        expected_sha256: str | None = None,
        source_name: str | os.PathLike[str] | None = None,
    ) -> PayloadReceipt:
        self._validate_id(artifact_id)
        art_fd, _ = self._open_artifact_dir_fd(artifact_id, create=True)
        try:
            return self._write_stream_into_dir(
                artifact_id,
                art_fd,
                stream,
                media_type=media_type,
                expected_sha256=expected_sha256,
                source_name=source_name,
            )
        finally:
            os.close(art_fd)

    def put_file(
        self,
        artifact_id: str,
        source: str | os.PathLike[str],
        *,
        media_type: str | None = None,
        expected_sha256: str | None = None,
    ) -> PayloadReceipt:
        self._validate_id(artifact_id)
        source_path = lexical_path(source)
        if path_has_symlink(source_path):
            raise ArtifactPayloadError(f"payload source contains a symbolic link: {source_path}")
        in_fd = self._open_regular_readonly(source_path, label="payload source")
        try:
            art_fd, _ = self._open_artifact_dir_fd(artifact_id, create=True)
        except BaseException:
            os.close(in_fd)
            raise
        try:
            with os.fdopen(in_fd, "rb") as input_handle:
                in_fd = -1
                return self._write_stream_into_dir(
                    artifact_id,
                    art_fd,
                    input_handle,
                    media_type=media_type,
                    expected_sha256=expected_sha256,
                    source_name=source_path,
                )
        finally:
            if in_fd >= 0:
                os.close(in_fd)
            os.close(art_fd)

    def put_bytes(
        self,
        artifact_id: str,
        payload: bytes,
        *,
        media_type: str = "application/octet-stream",
        expected_sha256: str | None = None,
    ) -> PayloadReceipt:
        self._validate_id(artifact_id)
        if not isinstance(payload, bytes):
            raise ArtifactPayloadError("payload must be bytes")
        digest = _digest_bytes(payload)
        self._check_expected_digest(expected_sha256, digest)
        art_fd, _ = self._open_artifact_dir_fd(artifact_id, create=True)
        destination = self._payload_path(artifact_id)
        try:
            try:
                existing_st = os.lstat("payload", dir_fd=art_fd)
            except FileNotFoundError:
                existing_st = None
            if existing_st is not None:
                return self._verify_existing_in_dir(artifact_id, art_fd, digest, len(payload), media_type, None)
            temp_name = f".payload.{os.urandom(12).hex()}.tmp"
            out_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(temp_name, out_flags, 0o600, dir_fd=art_fd)
            temp_created = True
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    descriptor = -1
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_name, "payload", src_dir_fd=art_fd, dst_dir_fd=art_fd)
                temp_created = False
                os.fsync(art_fd)
            finally:
                if descriptor >= 0:
                    os.close(descriptor)
                if temp_created:
                    try:
                        os.unlink(temp_name, dir_fd=art_fd)
                    except FileNotFoundError:
                        pass
            return self._receipt(artifact_id, destination, digest, len(payload), media_type, None)
        finally:
            os.close(art_fd)

    def read_bytes(self, artifact_id: str, *, max_bytes: int | None = None) -> bytes:
        self._validate_id(artifact_id)
        if max_bytes is not None and (not isinstance(max_bytes, int) or max_bytes < 0):
            raise ArtifactPayloadError("max_bytes must be a non-negative integer or null")
        art_fd, _ = self._open_artifact_dir_fd(artifact_id, create=False)
        try:
            fd = self._open_regular_readonly(self._payload_path(artifact_id), dir_fd=art_fd, label="artifact payload")
        finally:
            os.close(art_fd)
        with os.fdopen(fd, "rb") as handle:
            return handle.read() if max_bytes is None else handle.read(max_bytes)

    def read_slice(self, artifact_id: str, *, offset: int = 0, limit: int = 16000) -> tuple[bytes, str, int]:
        """Verify full payload digest with bounded memory and return ``(slice_bytes, sha256, size_bytes)``."""
        self._validate_id(artifact_id)
        if not isinstance(offset, int) or offset < 0:
            raise ArtifactPayloadError("offset must be a non-negative integer")
        if not isinstance(limit, int) or limit < 0:
            raise ArtifactPayloadError("limit must be a non-negative integer")
        art_fd, _ = self._open_artifact_dir_fd(artifact_id, create=False)
        try:
            fd = self._open_regular_readonly(self._payload_path(artifact_id), dir_fd=art_fd, label="artifact payload")
        finally:
            os.close(art_fd)
        digest = hashlib.sha256()
        size = 0
        end = offset + limit
        captured = bytearray()
        with os.fdopen(fd, "rb") as handle:
            while chunk := handle.read(_CHUNK_SIZE):
                chunk_start = size
                chunk_end = size + len(chunk)
                digest.update(chunk)
                if limit > 0 and chunk_end > offset and chunk_start < end:
                    lo = max(0, offset - chunk_start)
                    hi = min(len(chunk), end - chunk_start)
                    captured.extend(chunk[lo:hi])
                size = chunk_end
        return bytes(captured), "sha256:" + digest.hexdigest(), size

    def receipt(
        self,
        artifact_id: str,
        *,
        media_type: str | None = None,
        source_name: str | os.PathLike[str] | None = None,
    ) -> PayloadReceipt:
        self._validate_id(artifact_id)
        path = self._payload_path(artifact_id)
        art_fd, _ = self._open_artifact_dir_fd(artifact_id, create=False)
        try:
            fd = self._open_regular_readonly(path, dir_fd=art_fd, label="artifact payload")
        finally:
            os.close(art_fd)
        with os.fdopen(fd, "rb") as handle:
            digest, size = _digest_stream(handle)
        return self._receipt(artifact_id, path, digest, size, media_type, source_name)

    def _payload_path(self, artifact_id: str) -> Path:
        return self.root / artifact_id / "payload"

    def _receipt(
        self,
        artifact_id: str,
        path: Path,
        digest: str,
        size: int,
        media_type: str | None,
        source_name: str | os.PathLike[str] | None,
    ) -> PayloadReceipt:
        selected_type = media_type or (mimetypes.guess_type(str(source_name))[0] if source_name else None)
        return PayloadReceipt(
            artifact_id=artifact_id,
            location=str(path),
            sha256=digest,
            size_bytes=size,
            media_type=selected_type or "application/octet-stream",
        )

    def _verify_existing_in_dir(
        self,
        artifact_id: str,
        art_fd: int,
        digest: str,
        size: int,
        media_type: str | None,
        source_name: str | os.PathLike[str] | None,
    ) -> PayloadReceipt:
        path = self._payload_path(artifact_id)
        fd = self._open_regular_readonly(path, dir_fd=art_fd, label="artifact payload")
        with os.fdopen(fd, "rb") as handle:
            existing_digest, existing_size = _digest_stream(handle)
        if existing_digest != digest or existing_size != size:
            raise ArtifactPayloadError(f"artifact payload already exists with different content: {artifact_id}")
        return self._receipt(artifact_id, path, existing_digest, existing_size, media_type, source_name)

    def _validate_payload(self, path: Path) -> None:
        if path_has_symlink(path):
            raise ArtifactPayloadError(f"artifact payload contains a symbolic link: {path}")
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError as exc:
            raise ArtifactPayloadError(f"artifact payload does not exist: {path}") from exc
        if not stat.S_ISREG(mode):
            raise ArtifactPayloadError(f"artifact payload must be a regular file: {path}")

    @staticmethod
    def _validate_id(artifact_id: str) -> None:
        if not isinstance(artifact_id, str) or not _ARTIFACT_ID.fullmatch(artifact_id):
            raise ArtifactPayloadError("artifact_id has an invalid format")

    @staticmethod
    def _check_expected_digest(expected: str | None, actual: str) -> None:
        if expected is not None and expected != actual:
            raise ArtifactPayloadError(f"artifact digest mismatch: expected {expected}, got {actual}")

    @staticmethod
    def _replace_regular(temporary: str, destination: Path) -> None:
        if destination.is_symlink():
            raise ArtifactPayloadError(f"refusing to replace symbolic link: {destination}")
        if destination.exists() and not destination.is_file():
            raise ArtifactPayloadError(f"payload destination must be a regular file: {destination}")
        os.replace(temporary, destination)
        destination.chmod(0o600)


def _digest_bytes(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _digest_path(path: Path) -> tuple[str, int]:
    with path.open("rb") as handle:
        return _digest_stream(handle)


def _digest_stream(handle: BinaryIO) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    while chunk := handle.read(_CHUNK_SIZE):
        digest.update(chunk)
        size += len(chunk)
    return "sha256:" + digest.hexdigest(), size


__all__ = ["ArtifactPayloadError", "PayloadReceipt", "PayloadStore"]
