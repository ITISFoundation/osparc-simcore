# pylint: disable=redefined-outer-name

import os
from collections.abc import Callable
from pathlib import Path

from simcore_service_dynamic_sidecar.modules.outputs._signature import (
    PortSignatureCache,
    scan_port_directory,
)


async def test_non_utf8_link_target_is_hashed_by_content(
    tmp_path: Path, create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    target = create_fixed_mtime_file(tmp_path / os.fsdecode(b"target\xff.bin"), b"content")
    (port / "link").symlink_to(target)

    reference = create_port_dir("reference")
    create_fixed_mtime_file(reference / "link", b"content")

    digest = await scan_port_directory(port, PortSignatureCache())
    repeated = await scan_port_directory(port, PortSignatureCache())
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest == repeated
    assert digest == digest_reference


async def test_link_to_file_matches_regular_file_of_same_content(
    tmp_path: Path, create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    outside_file = create_fixed_mtime_file(tmp_path / "outside.bin", b"outside content")
    (port / "link").symlink_to(outside_file)

    reference = create_port_dir("reference")
    create_fixed_mtime_file(reference / "link", b"outside content")

    digest_link = await scan_port_directory(port, PortSignatureCache())
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest_link == digest_reference


async def test_link_target_content_change_changes_digest(
    tmp_path: Path, create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    target = create_fixed_mtime_file(tmp_path / "target.bin", b"one")
    (port / "link").symlink_to(target)

    digest_before = await scan_port_directory(port, PortSignatureCache())

    target.write_bytes(b"a longer replacement")
    digest_after = await scan_port_directory(port, PortSignatureCache())

    assert digest_before != digest_after


async def test_retargeting_link_to_identical_bytes_keeps_digest(
    tmp_path: Path, create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    first_target = create_fixed_mtime_file(tmp_path / "target-a.bin", b"same bytes")
    link = port / "link"
    link.symlink_to(first_target)

    digest_before = await scan_port_directory(port, PortSignatureCache())

    second_target = create_fixed_mtime_file(tmp_path / "target-b.bin", b"same bytes")
    link.unlink()
    link.symlink_to(second_target)
    digest_after = await scan_port_directory(port, PortSignatureCache())

    assert digest_before == digest_after


async def test_link_to_file_cache_validity_uses_target_stat(
    tmp_path: Path, create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    target = create_fixed_mtime_file(tmp_path / "target.bin", b"AAAA")
    link = port / "link"
    link.symlink_to(target)

    cache = PortSignatureCache()
    digest_before = await scan_port_directory(port, cache)

    # rewriting the target leaves the link's own stat untouched
    target.write_bytes(b"BBBB")
    digest_after = await scan_port_directory(port, cache)

    assert digest_before != digest_after


async def test_link_to_directory_hashes_target_under_the_link_path(
    tmp_path: Path, create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    outside_directory = tmp_path / "outside_dir"
    (outside_directory / "nested").mkdir(parents=True)
    create_fixed_mtime_file(outside_directory / "nested" / "f.bin", b"nested content")

    port = create_port_dir("port")
    (port / "data").symlink_to(outside_directory)

    reference = create_port_dir("reference")
    (reference / "data" / "nested").mkdir(parents=True)
    create_fixed_mtime_file(reference / "data" / "nested" / "f.bin", b"nested content")

    digest_link = await scan_port_directory(port, PortSignatureCache())
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest_link == digest_reference


async def test_link_to_directory_content_change_changes_digest(
    tmp_path: Path, create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    outside_directory = tmp_path / "outside_dir"
    outside_directory.mkdir()
    target_file = create_fixed_mtime_file(outside_directory / "f.bin", b"one")

    port = create_port_dir("port")
    (port / "data").symlink_to(outside_directory)

    digest_before = await scan_port_directory(port, PortSignatureCache())

    target_file.write_bytes(b"a longer replacement")
    digest_after = await scan_port_directory(port, PortSignatureCache())

    assert digest_before != digest_after


async def test_link_back_to_port_root_adds_no_content(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    create_fixed_mtime_file(port / "f.bin", b"content")
    (port / "self").symlink_to(port)

    reference = create_port_dir("reference")
    create_fixed_mtime_file(reference / "f.bin", b"content")

    digest_port = await scan_port_directory(port, PortSignatureCache())
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest_port == digest_reference


async def test_cyclic_links_terminate_and_changes_detected(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    (port / "a").mkdir()
    (port / "b").mkdir()
    (port / "a" / "link_b").symlink_to(port / "b")
    (port / "b" / "link_a").symlink_to(port / "a")
    target_file = create_fixed_mtime_file(port / "b" / "f.bin", b"one")

    digest_before = await scan_port_directory(port, PortSignatureCache())

    target_file.write_bytes(b"a longer replacement")
    digest_after = await scan_port_directory(port, PortSignatureCache())

    assert digest_before != digest_after


async def test_each_added_link_to_hashed_directory_changes_digest(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    (port / "data").mkdir()
    create_fixed_mtime_file(port / "data" / "f.bin", b"content")

    digest_plain = await scan_port_directory(port, PortSignatureCache())

    (port / "latest").symlink_to(port / "data")
    digest_one_link = await scan_port_directory(port, PortSignatureCache())

    (port / "second").symlink_to(port / "data")
    digest_two_links = await scan_port_directory(port, PortSignatureCache())

    (port / "second").unlink()
    digest_after_removal = await scan_port_directory(port, PortSignatureCache())

    (port / "latest").unlink()
    digest_after_both_removals = await scan_port_directory(port, PortSignatureCache())

    assert digest_one_link != digest_plain
    assert digest_two_links != digest_one_link
    assert digest_after_removal == digest_one_link
    assert digest_after_both_removals == digest_plain


async def test_directory_link_matches_real_copy_under_both_names(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    (port / "data" / "sub").mkdir(parents=True)
    create_fixed_mtime_file(port / "data" / "f.bin", b"content")
    create_fixed_mtime_file(port / "data" / "sub" / "g.bin", b"nested content")
    (port / "latest").symlink_to(port / "data")

    reference = create_port_dir("reference")
    for name in ("data", "latest"):
        (reference / name / "sub").mkdir(parents=True)
        create_fixed_mtime_file(reference / name / "f.bin", b"content")
        create_fixed_mtime_file(reference / name / "sub" / "g.bin", b"nested content")

    digest_port = await scan_port_directory(port, PortSignatureCache())
    digest_reference = await scan_port_directory(reference, PortSignatureCache())

    assert digest_port == digest_reference


async def test_sibling_directory_link_hashes_content_under_both_paths(
    create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    port = create_port_dir("port")
    (port / "a" / "sub").mkdir(parents=True)
    create_fixed_mtime_file(port / "a" / "sub" / "f.bin", b"content")
    (port / "b").symlink_to(port / "a")

    single_copy = create_port_dir("single_copy")
    (single_copy / "a" / "sub").mkdir(parents=True)
    create_fixed_mtime_file(single_copy / "a" / "sub" / "f.bin", b"content")

    both_copies = create_port_dir("both_copies")
    for name in ("a", "b"):
        (both_copies / name / "sub").mkdir(parents=True)
        create_fixed_mtime_file(both_copies / name / "sub" / "f.bin", b"content")

    digest_port = await scan_port_directory(port, PortSignatureCache())
    digest_single = await scan_port_directory(single_copy, PortSignatureCache())
    digest_both = await scan_port_directory(both_copies, PortSignatureCache())

    assert digest_port == digest_both
    assert digest_port != digest_single


async def test_link_to_ancestor_directory_terminates_scan(create_port_dir):
    port = create_port_dir("port")
    deep = port / "sub" / "deep"
    deep.mkdir(parents=True)
    (deep / "f.bin").write_bytes(b"content")
    (deep / "up").symlink_to(port / "sub")
    (deep / "itself").symlink_to(deep)

    digest = await scan_port_directory(port, PortSignatureCache())
    repeated = await scan_port_directory(port, PortSignatureCache())

    assert digest == repeated


async def test_symlinked_port_root_matches_target_directory_digest(
    tmp_path: Path, create_port_dir, create_fixed_mtime_file: Callable[[Path, bytes], Path]
):
    target = create_port_dir("target")
    create_fixed_mtime_file(target / "f.bin", b"content")
    (target / "sub").mkdir()
    linked_root = tmp_path / "port"
    linked_root.symlink_to(target)

    digest_target = await scan_port_directory(target, PortSignatureCache())
    digest_linked = await scan_port_directory(linked_root, PortSignatureCache())

    assert digest_linked == digest_target
