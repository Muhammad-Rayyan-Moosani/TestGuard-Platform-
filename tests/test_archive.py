"""Archive tests, including the untrusted-tar cases that matter on the way out."""

import io
import tarfile
from pathlib import Path

import pytest

from testguard.errors import ArchiveError
from testguard.sandbox.archive import (
    build_file_archive,
    build_source_archive,
    extract_archive,
)
from testguard.sandbox.policy import SANDBOX_UID


def members(tar_bytes):
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tar:
        return {m.name: m for m in tar.getmembers()}


def test_packages_project_files(tmp_path: Path):
    (tmp_path / "app.py").write_text("print('hi')")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("x = 1")

    names = members(build_source_archive(tmp_path))

    assert "app.py" in names
    assert "pkg/mod.py" in names


def test_excludes_vcs_and_dependency_directories(tmp_path: Path):
    (tmp_path / "keep.py").write_text("ok")
    for junk in (".git", "node_modules", "__pycache__", ".venv"):
        (tmp_path / junk).mkdir()
        (tmp_path / junk / "junk.txt").write_text("x")

    names = members(build_source_archive(tmp_path))

    assert "keep.py" in names
    assert not any(n.startswith((".git", "node_modules", "__pycache__", ".venv")) for n in names)


def test_git_directory_is_excluded_because_it_can_hold_credentials(tmp_path: Path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[remote]\n url = https://user:token@host/r.git")
    (tmp_path / "a.py").write_text("x")

    assert not any(".git" in n for n in members(build_source_archive(tmp_path)))


def test_files_are_owned_by_the_sandbox_user(tmp_path: Path):
    """Docker extracts as root; without this the sandbox user cannot write."""
    (tmp_path / "a.py").write_text("x")
    info = members(build_source_archive(tmp_path))["a.py"]

    assert info.uid == SANDBOX_UID
    assert info.gid == SANDBOX_UID


def test_setuid_bits_are_stripped(tmp_path: Path):
    target = tmp_path / "suid"
    target.write_text("x")
    target.chmod(0o4755)

    assert members(build_source_archive(tmp_path))["suid"].mode & 0o4000 == 0


def test_symlinks_escaping_the_project_are_dropped(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "secrets.txt"
    outside.write_text("password")
    (project / "leak").symlink_to(outside)
    (project / "ok.py").write_text("x")

    names = members(build_source_archive(project))

    assert "ok.py" in names
    assert "leak" not in names


def test_oversized_projects_are_refused(tmp_path: Path):
    (tmp_path / "big.bin").write_bytes(b"0" * 4096)

    with pytest.raises(ArchiveError, match="upload limit"):
        build_source_archive(tmp_path, max_bytes=1024)


def test_missing_directory_is_an_archive_error(tmp_path: Path):
    with pytest.raises(ArchiveError):
        build_source_archive(tmp_path / "nope")


def test_file_archive_is_executable_and_owned_correctly():
    info = members(build_file_archive("run.sh", "#!/bin/sh\necho hi\n"))["run.sh"]

    assert info.mode & 0o111, "phase scripts have to be executable"
    assert info.uid == SANDBOX_UID


def make_tar(entries) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, payload in entries:
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def test_extract_strips_the_container_path_component(tmp_path: Path):
    tar = make_tar([("results/unit.xml", b"<testsuite/>")])

    written = extract_archive([tar], tmp_path)

    assert (tmp_path / "unit.xml").read_bytes() == b"<testsuite/>"
    assert written == [tmp_path / "unit.xml"]


def test_path_traversal_members_are_ignored(tmp_path: Path):
    """Output tars come from untrusted code, so zip-slip has to be handled."""
    dest = tmp_path / "out"
    tar = make_tar([("results/../../escaped.xml", b"pwned"), ("results/fine.xml", b"ok")])

    extract_archive([tar], dest)

    assert not (tmp_path.parent / "escaped.xml").exists()
    assert not (tmp_path / "escaped.xml").exists()
    assert (dest / "fine.xml").read_bytes() == b"ok"


def test_symlink_members_are_not_recreated_on_extract(tmp_path: Path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        link = tarfile.TarInfo("results/evil")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        tar.addfile(link)

    extract_archive([buf.getvalue()], tmp_path)

    assert not (tmp_path / "evil").exists()
