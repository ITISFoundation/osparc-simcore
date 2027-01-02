# pylint: disable=redefined-outer-name

import logging
import os
import stat
from collections.abc import Callable
from pathlib import Path

import pytest
from simcore_service_dynamic_sidecar.modules.outputs._signature import (
    PortSignatureCache,
    scan_port_directory,
)


def _warning_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno == logging.WARNING]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads chmod-000 files anyway")
async def test_unreadable_file_gets_new_random_digest_each_scan(create_port_dir, caplog: pytest.LogCaptureFixture):
    port = create_port_dir("port")
    unreadable = port / "f.bin"
    unreadable.write_bytes(b"content")
    unreadable.chmod(0)

    cache = PortSignatureCache()
    caplog.set_level(logging.WARNING)
    try:
        digest_first = await scan_port_directory(port, cache)
        digest_second = await scan_port_directory(port, cache)
    finally:
        unreadable.chmod(0o600)

    assert digest_first != digest_second
    assert "f.bin" in caplog.text
    assert Path("f.bin") not in cache.files


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads chmod-000 files anyway")
async def test_unreadable_file_logs_one_warning_with_context(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path], caplog: pytest.LogCaptureFixture
):
    port = create_port_dir("port")
    unreadable = create_fixed_mtime_file(port / "f.bin", b"content")
    unreadable.chmod(0)

    caplog.set_level(logging.WARNING)
    try:
        await scan_port_directory(port, PortSignatureCache())
    finally:
        unreadable.chmod(0o600)

    assert len(_warning_records(caplog)) == 1
    assert str(unreadable) in caplog.text
    assert '"relative_path": "f.bin"' in caplog.text
    assert '"operation": "hash"' in caplog.text
    assert '"mode": "0o0"' in caplog.text
    assert "PermissionError" in caplog.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists chmod-000 directories anyway")
async def test_unreadable_directory_gets_new_random_digest_each_scan(
    create_port_dir,
    caplog: pytest.LogCaptureFixture,
):
    port = create_port_dir("port")
    locked = port / "locked"
    locked.mkdir()
    (locked / "f.bin").write_bytes(b"content")
    locked.chmod(0)

    caplog.set_level(logging.WARNING)
    try:
        digest_first = await scan_port_directory(port, PortSignatureCache())
        digest_second = await scan_port_directory(port, PortSignatureCache())
    finally:
        locked.chmod(0o755)

    assert digest_first != digest_second
    assert "locked" in caplog.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists chmod-000 directories anyway")
async def test_unlistable_directory_logs_one_warning_with_list_operation(
    create_port_dir, caplog: pytest.LogCaptureFixture
):
    port = create_port_dir("port")
    locked = port / "locked"
    locked.mkdir()
    (locked / "f.bin").write_bytes(b"content")
    locked.chmod(0)

    caplog.set_level(logging.WARNING)
    try:
        await scan_port_directory(port, PortSignatureCache())
    finally:
        locked.chmod(0o755)

    assert len(_warning_records(caplog)) == 1
    assert '"operation": "list"' in caplog.text
    assert '"relative_path": "locked"' in caplog.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root stats entries in chmod-444 directories anyway")
async def test_unstatable_child_gets_new_random_digest_and_is_not_cached(
    create_port_dir,
    caplog: pytest.LogCaptureFixture,
):
    port = create_port_dir("port")
    unsearchable = port / "locked"
    unsearchable.mkdir()
    hidden = unsearchable / "f.bin"
    hidden.write_bytes(b"one")
    unsearchable.chmod(0o444)

    cache = PortSignatureCache()
    caplog.set_level(logging.WARNING)
    try:
        digest_first = await scan_port_directory(port, cache)

        unsearchable.chmod(0o755)
        hidden.write_bytes(b"a longer replacement")
        unsearchable.chmod(0o444)

        digest_second = await scan_port_directory(port, cache)
    finally:
        unsearchable.chmod(0o755)

    assert digest_first != digest_second
    assert "f.bin" in caplog.text
    assert cache.files == {}


@pytest.mark.skipif(os.geteuid() == 0, reason="root stats entries in chmod-444 directories anyway")
async def test_unstatable_child_logs_one_warning_with_stat_operation(create_port_dir, caplog: pytest.LogCaptureFixture):
    port = create_port_dir("port")
    unsearchable = port / "locked"
    unsearchable.mkdir()
    hidden = unsearchable / "f.bin"
    hidden.write_bytes(b"one")
    unsearchable.chmod(0o444)

    caplog.set_level(logging.WARNING)
    try:
        await scan_port_directory(port, PortSignatureCache())
    finally:
        unsearchable.chmod(0o755)

    assert len(_warning_records(caplog)) == 1
    assert '"operation": "stat"' in caplog.text
    assert '"relative_path": "locked/f.bin"' in caplog.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists chmod-000 directories anyway")
async def test_unlistable_root_gets_new_random_digest_each_scan(
    create_port_dir,
    caplog: pytest.LogCaptureFixture,
):
    port = create_port_dir("port")
    (port / "f.bin").write_bytes(b"content")
    port.chmod(0)

    caplog.set_level(logging.WARNING)
    try:
        digest_first = await scan_port_directory(port, PortSignatureCache())
        digest_second = await scan_port_directory(port, PortSignatureCache())
    finally:
        port.chmod(0o755)

    assert digest_first != digest_second
    assert "port" in caplog.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads chmod-000 files anyway")
async def test_unreadable_non_utf8_file_logs_escaped_name_and_gets_random_digests(
    create_port_dir, caplog: pytest.LogCaptureFixture
):
    port = create_port_dir("port")
    unreadable = port / os.fsdecode(b"\x80.bin")
    unreadable.write_bytes(b"content")
    unreadable.chmod(0)

    caplog.set_level(logging.WARNING)
    try:
        digest_first = await scan_port_directory(port, PortSignatureCache())
        assert len(_warning_records(caplog)) == 1
        assert "\\x80.bin" in caplog.text
        caplog.clear()
        digest_second = await scan_port_directory(port, PortSignatureCache())
        assert len(_warning_records(caplog)) == 1
        assert "\\x80.bin" in caplog.text
    finally:
        unreadable.chmod(0o600)

    assert digest_first != digest_second


@pytest.mark.skipif(os.geteuid() == 0, reason="root stats entries in chmod-444 directories anyway")
async def test_unstatable_non_utf8_child_logs_escaped_name_and_gets_random_digests(
    create_port_dir, caplog: pytest.LogCaptureFixture
):
    port = create_port_dir("port")
    locked = port / "locked"
    locked.mkdir()
    (locked / os.fsdecode(b"\xff.bin")).write_bytes(b"content")
    locked.chmod(0o444)

    caplog.set_level(logging.WARNING)
    try:
        digest_first = await scan_port_directory(port, PortSignatureCache())
        assert len(_warning_records(caplog)) == 1
        assert "\\xff.bin" in caplog.text
        caplog.clear()
        digest_second = await scan_port_directory(port, PortSignatureCache())
        assert len(_warning_records(caplog)) == 1
        assert "\\xff.bin" in caplog.text
    finally:
        locked.chmod(0o755)

    assert digest_first != digest_second


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists chmod-000 directories anyway")
async def test_unlistable_non_utf8_directory_logs_escaped_name_and_gets_random_digests(
    create_port_dir, caplog: pytest.LogCaptureFixture
):
    port = create_port_dir("port")
    locked = port / os.fsdecode(b"\xffdir")
    locked.mkdir()
    (locked / "f.bin").write_bytes(b"content")
    locked.chmod(0)

    caplog.set_level(logging.WARNING)
    try:
        digest_first = await scan_port_directory(port, PortSignatureCache())
        assert len(_warning_records(caplog)) == 1
        assert "\\xffdir" in caplog.text
        caplog.clear()
        digest_second = await scan_port_directory(port, PortSignatureCache())
        assert len(_warning_records(caplog)) == 1
        assert "\\xffdir" in caplog.text
    finally:
        locked.chmod(0o755)

    assert digest_first != digest_second


@pytest.mark.skipif(os.geteuid() == 0, reason="root stats entries in chmod-444 directories anyway")
async def test_unstatable_child_logs_parent_mode_and_omits_its_own_fields(
    create_port_dir, caplog: pytest.LogCaptureFixture
):
    port = create_port_dir("port")
    locked = port / "locked"
    locked.mkdir()
    (locked / "f.bin").write_bytes(b"content")
    locked.chmod(0o444)

    caplog.set_level(logging.WARNING)
    try:
        await scan_port_directory(port, PortSignatureCache())
    finally:
        locked.chmod(0o755)

    assert len(_warning_records(caplog)) == 1
    assert '"parent_mode": "0o444"' in caplog.text
    assert '"mode": ' not in caplog.text
    assert '"is_symlink"' not in caplog.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads chmod-000 files anyway")
async def test_unreadable_file_logs_parent_mode(
    create_port_dir,
    create_fixed_mtime_file: Callable[[Path, bytes], Path],
    caplog: pytest.LogCaptureFixture,
):
    port = create_port_dir("port")
    unreadable = create_fixed_mtime_file(port / "f.bin", b"content")
    unreadable.chmod(0)
    expected_parent_mode = oct(stat.S_IMODE(port.lstat().st_mode))

    caplog.set_level(logging.WARNING)
    try:
        await scan_port_directory(port, PortSignatureCache())
    finally:
        unreadable.chmod(0o600)

    assert len(_warning_records(caplog)) == 1
    assert f'"parent_mode": "{expected_parent_mode}"' in caplog.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads chmod-000 files anyway")
async def test_link_to_unreadable_target_logs_target_mode(
    tmp_path: Path,
    create_port_dir,
    create_fixed_mtime_file: Callable[[Path, bytes], Path],
    caplog: pytest.LogCaptureFixture,
):
    port = create_port_dir("port")
    target = create_fixed_mtime_file(tmp_path / "target.bin", b"content")
    target.chmod(0)
    (port / "link").symlink_to(target)

    caplog.set_level(logging.WARNING)
    try:
        await scan_port_directory(port, PortSignatureCache())
    finally:
        target.chmod(0o600)

    assert len(_warning_records(caplog)) == 1
    assert '"target_mode": "0o0"' in caplog.text


async def test_file_that_vanishes_at_open_gets_random_digest(
    create_port_dir,
    monkeypatch: pytest.MonkeyPatch,
):
    port = create_port_dir("port")
    (port / "gone.bin").write_bytes(b"content")
    (port / "keep.bin").write_bytes(b"content")

    real_open = Path.open

    def _open(self: Path, *args, **kwargs):
        if self.name == "gone.bin":
            raise FileNotFoundError(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _open)

    cache = PortSignatureCache()
    digest_first = await scan_port_directory(port, cache)
    assert Path("gone.bin") not in cache.files
    assert Path("keep.bin") in cache.files
    digest_second = await scan_port_directory(port, cache)

    assert digest_first != digest_second


async def test_file_that_vanishes_at_open_logs_nothing(
    create_port_dir,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    port = create_port_dir("port")
    (port / "gone.bin").write_bytes(b"content")

    real_open = Path.open

    def _open(self: Path, *args, **kwargs):
        if self.name == "gone.bin":
            raise FileNotFoundError(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _open)

    caplog.set_level(logging.WARNING)
    await scan_port_directory(port, PortSignatureCache())

    assert _warning_records(caplog) == []


async def test_entry_that_vanishes_before_stat_is_excluded(
    create_port_dir,
    create_fixed_mtime_file: Callable[[Path, bytes], Path],
    monkeypatch: pytest.MonkeyPatch,
):
    port = create_port_dir("port")
    create_fixed_mtime_file(port / "f.bin", b"content")
    create_fixed_mtime_file(port / "gone.bin", b"content")

    reference = create_port_dir("reference")
    create_fixed_mtime_file(reference / "f.bin", b"content")

    real_stat = Path.stat

    def _stat(self: Path, **kwargs):
        if self.name == "gone.bin":
            raise FileNotFoundError(self)
        return real_stat(self, **kwargs)

    monkeypatch.setattr(Path, "stat", _stat)

    digest = await scan_port_directory(port, PortSignatureCache())
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest == digest_reference


async def test_entry_that_vanishes_before_stat_logs_nothing(
    create_port_dir,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    port = create_port_dir("port")
    (port / "gone.bin").write_bytes(b"content")

    real_stat = Path.stat

    def _stat(self: Path, **kwargs):
        if self.name == "gone.bin":
            raise FileNotFoundError(self)
        return real_stat(self, **kwargs)

    monkeypatch.setattr(Path, "stat", _stat)

    caplog.set_level(logging.WARNING)
    await scan_port_directory(port, PortSignatureCache())

    assert _warning_records(caplog) == []
