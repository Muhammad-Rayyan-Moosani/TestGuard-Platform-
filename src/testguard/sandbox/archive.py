"""Moving files in and out of the sandbox as tar streams.

Bind mounts are deliberately not used. Streaming a tar means the sandbox never
shares a filesystem with the host, and it keeps working when TestGuard itself runs
inside a container -- where host paths would not resolve the same way anyway.
"""

from __future__ import annotations

import io
import tarfile
from collections.abc import Iterable, Iterator
from pathlib import Path

from ..errors import ArchiveError
from .policy import SANDBOX_GID, SANDBOX_UID

#: Never shipped into the sandbox: version control, dependency caches, build output.
#: Excluding these is not just about size -- .git in particular can carry
#: credentials in its config.
DEFAULT_EXCLUDES: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".env",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        "dist",
        "build",
        ".next",
        ".nuxt",
        "target",
        ".gradle",
        ".idea",
        ".vscode",
        ".DS_Store",
        ".testguard",
        "artifacts",
    }
)


def _should_skip(path: Path, root: Path, excludes: frozenset[str]) -> bool:
    relative = path.relative_to(root)
    if any(part in excludes for part in relative.parts):
        return True
    if path.is_symlink():
        # A symlink escaping the project would drag unrelated host files into the
        # archive. Links that stay inside the tree are preserved as links.
        try:
            path.resolve(strict=True).relative_to(root.resolve())
        except (ValueError, OSError):
            return True
    return False


def _iter_members(root: Path, excludes: frozenset[str]) -> Iterator[Path]:
    for path in sorted(root.rglob("*")):
        if _should_skip(path, root, excludes):
            continue
        yield path


def build_source_archive(
    source_dir: Path,
    *,
    max_bytes: int = 100 * 1024 * 1024,
    extra_excludes: Iterable[str] = (),
) -> bytes:
    """Package *source_dir* into an uncompressed tar owned by the sandbox user.

    Ownership is rewritten to the unprivileged sandbox uid so the extracted tree is
    writable by the code under test -- Docker extracts as root, and without this
    every project that writes a cache file next to its tests would fail.
    """
    source_dir = source_dir.resolve()
    if not source_dir.is_dir():
        raise ArchiveError(f"{source_dir} is not a directory")

    excludes = DEFAULT_EXCLUDES | frozenset(extra_excludes)
    buffer = io.BytesIO()
    total = 0

    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for path in _iter_members(source_dir, excludes):
            arcname = str(path.relative_to(source_dir))
            try:
                info = tar.gettarinfo(str(path), arcname=arcname)
            except OSError as exc:
                raise ArchiveError(f"could not read {path}: {exc}") from exc

            info.uid, info.gid = SANDBOX_UID, SANDBOX_GID
            info.uname, info.gname = "runner", "runner"
            # Strip setuid/setgid bits; nothing in a project tree needs them and the
            # sandbox mounts are nosuid anyway.
            info.mode &= 0o777

            if info.isreg():
                total += info.size
                if total > max_bytes:
                    raise ArchiveError(
                        f"project exceeds the {max_bytes // (1024 * 1024)}MB upload limit; "
                        "add large paths to your excludes"
                    )
                with path.open("rb") as fh:
                    tar.addfile(info, fh)
            else:
                tar.addfile(info)

    return buffer.getvalue()


def _is_within(base: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(base.resolve())
    except ValueError:
        return False
    return True


def extract_archive(
    stream: Iterable[bytes], dest: Path, *, strip_components: int = 1
) -> list[Path]:
    """Extract a tar stream coming back out of the sandbox.

    The sandbox is where untrusted code runs, so its output tar is untrusted input:
    every member is checked to land inside *dest*, and links and devices are
    dropped rather than recreated.
    """
    dest.mkdir(parents=True, exist_ok=True)
    raw = io.BytesIO(b"".join(stream))
    written: list[Path] = []

    with tarfile.open(fileobj=raw, mode="r|*") as tar:
        for member in tar:
            if not (member.isreg() or member.isdir()):
                continue  # no symlinks, hardlinks, devices or fifos out of the sandbox

            parts = Path(member.name).parts[strip_components:]
            if not parts:
                continue
            target = dest.joinpath(*parts)

            if not _is_within(dest, target):
                continue  # path traversal attempt; ignore the member

            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue

            target.parent.mkdir(parents=True, exist_ok=True)
            extracted = tar.extractfile(member)
            if extracted is None:
                continue
            with target.open("wb") as fh:
                fh.write(extracted.read())
            written.append(target)

    return written


def build_file_archive(name: str, content: str, *, mode: int = 0o755) -> bytes:
    """Package a single file as a tar, for injecting phase scripts into the sandbox.

    Writing the command to a file instead of interpolating it into an ``exec``
    argument keeps arbitrary project commands -- quotes, pipes, newlines and all --
    from being mangled or from escaping into TestGuard's own shell invocation.
    """
    payload = content.encode("utf-8")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        info = tarfile.TarInfo(name=name)
        info.size = len(payload)
        info.mode = mode
        info.uid, info.gid = SANDBOX_UID, SANDBOX_GID
        info.uname, info.gname = "runner", "runner"
        tar.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()
