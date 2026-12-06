"""
    .. module:: test_nocloudisobuilder
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Tests for the in-process NoCloud ISO9660 + Joliet builder.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import struct

from typing import Dict, Tuple

from ccai import testbase

from ccai.provisioning.cloudinit.nocloudisobuilder import (
    SECTOR_SIZE,
    build_iso_image,
    build_nocloud_iso,
)


def _read_tree(image: bytes, descriptor_sector: int) -> Tuple[str, Dict[str, bytes]]:
    """
        Read a volume descriptor's label and its flat root directory.
    """
    desc = image[descriptor_sector * SECTOR_SIZE:(descriptor_sector + 1) * SECTOR_SIZE]
    joliet = desc[0] == 2
    assert desc[1:6] == b"CD001"
    if joliet:
        assert desc[88:91] == b"%/E"
        label = desc[40:72].decode("utf-16-be").rstrip(" ")
    else:
        label = desc[40:72].decode("ascii").rstrip(" ")
    root = desc[156:190]
    extent = struct.unpack("<I", root[2:6])[0]
    size = struct.unpack("<I", root[10:14])[0]
    data = image[extent * SECTOR_SIZE:extent * SECTOR_SIZE + size]

    files: Dict[str, bytes] = {}
    offset = 0
    while offset < len(data):
        length = data[offset]
        if length == 0:
            offset = (offset // SECTOR_SIZE + 1) * SECTOR_SIZE
            continue
        record = data[offset:offset + length]
        ident = record[33:33 + record[32]]
        if ident not in (b"\x00", b"\x01"):
            assert record[25] & 2 == 0
            name = ident.decode("utf-16-be") if joliet else ident.decode("ascii")
            file_extent = struct.unpack("<I", record[2:6])[0]
            file_size = struct.unpack("<I", record[10:14])[0]
            assert struct.unpack(">I", record[6:10])[0] == file_extent
            files[name] = image[file_extent * SECTOR_SIZE:file_extent * SECTOR_SIZE + file_size]
        offset += length
    return label, files


def test_nocloud_iso_joliet_tree_carries_real_names_and_content() -> None:
    """
        The Joliet tree holds user-data/meta-data/network-config verbatim
        under the cidata label; the primary tree holds 8.3 names.
    """
    image = build_nocloud_iso(user_data="#cloud-config\nhostname: node\n",
                              meta_data="instance-id: i-1\n",
                              network_config="version: 2\n")
    assert len(image) % SECTOR_SIZE == 0
    assert image[18 * SECTOR_SIZE:18 * SECTOR_SIZE + 6] == b"\xffCD001"

    label, files = _read_tree(image, 17)
    assert label == "cidata"
    assert files == {
        "user-data;1": b"#cloud-config\nhostname: node\n",
        "meta-data;1": b"instance-id: i-1\n",
        "network-config;1": b"version: 2\n",
    }

    label, files = _read_tree(image, 16)
    assert label == "cidata"
    assert sorted(files) == ["META_DAT.;1", "NETWORK_.;1", "USER_DAT.;1"]
    assert files["USER_DAT.;1"] == b"#cloud-config\nhostname: node\n"
    return


def test_iso_image_is_deterministic_and_handles_collisions_and_large_files() -> None:
    """
        Equal inputs give identical bytes; colliding 8.3 names stay unique;
        a file larger than a sector is stored whole.
    """
    big = bytes(range(256)) * 40
    files = {"vendor-data-a": "a", "vendor-data-b": "b", "blob.bin": big, "empty": ""}
    first = build_iso_image(files=files)
    assert first == build_iso_image(files=dict(reversed(list(files.items()))))

    _label, primary = _read_tree(first, 16)
    assert len(primary) == 4
    _label, joliet = _read_tree(first, 17)
    assert joliet["blob.bin;1"] == big
    assert joliet["empty;1"] == b""
    assert joliet["vendor-data-a;1"] == b"a"
    return


def test_iso_image_rejects_unrepresentable_names() -> None:
    """
        Nested paths and over-long names are refused rather than mangled.
    """
    with testbase.raises(ValueError):
        build_iso_image(files={"dir/user-data": "x"})
    with testbase.raises(ValueError):
        build_iso_image(files={"n" * 65: "x"})
    with testbase.raises(ValueError):
        build_iso_image(files={"user-data": "x"}, volume_label="")
    return
