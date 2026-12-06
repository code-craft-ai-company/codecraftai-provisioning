"""
    .. module:: nocloudisobuilder
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: In-process builder for flat ISO9660 + Joliet images such as
               the cloud-init NoCloud ``cidata`` seed.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>

    The builder produces the complete image as bytes, without running an
    external tool (``genisoimage``/``mkisofs``/``xorriso``), so a venue can
    build the seed locally and upload it through whatever primitive its
    client offers (a libvirt volume upload, a Proxmox ``iso`` content
    upload, a Hyper-V host-side write).

    Only a flat root directory is supported, which is all a NoCloud seed
    needs.  The primary ISO9660 tree carries level-1 (8.3, upper case)
    names; the Joliet tree carries the real names (``user-data``,
    ``meta-data``, ``network-config``), which is what Linux ``isofs`` and
    Windows read when Joliet is present.  The output is deterministic: all
    timestamps are fixed, so equal inputs give byte-identical images.
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import struct

from typing import Dict, List, Mapping, Optional, Tuple, Union


SECTOR_SIZE = 2048

#: The NoCloud datasource looks for a filesystem labelled ``cidata``.
NOCLOUD_VOLUME_LABEL = "cidata"

#: Longest Joliet file identifier, in characters.
MAX_JOLIET_NAME = 64

_SYSTEM_AREA_SECTORS = 16
_FIXED_YEAR = 2026
_D_CHARACTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_"
_JOLIET_ESCAPE = b"%/E"
_FORBIDDEN_JOLIET = set("*/:;?\\")


def _both16(value: int) -> bytes:
    return struct.pack("<H", value) + struct.pack(">H", value)


def _both32(value: int) -> bytes:
    return struct.pack("<I", value) + struct.pack(">I", value)


def _record_date() -> bytes:
    # Years since 1900, month, day, hour, minute, second, GMT offset.
    return bytes([_FIXED_YEAR - 1900, 1, 1, 0, 0, 0, 0])


def _volume_date() -> bytes:
    return "{:04d}0101000000".format(_FIXED_YEAR).encode("ascii") + b"00" + b"\x00"


def _unset_date() -> bytes:
    return b"0" * 16 + b"\x00"


def _pad_ascii(value: str, length: int) -> bytes:
    raw = value.encode("ascii")[:length]
    return raw + b" " * (length - len(raw))


def _pad_ucs2(value: str, length: int) -> bytes:
    raw = value.encode("utf-16-be")[:length - (length % 2)]
    padding = b"\x00 " * ((length - len(raw)) // 2)
    rtnval = raw + padding
    if len(rtnval) < length:
        rtnval += b"\x00"
    return rtnval


def _primary_name(name: str, taken: set) -> bytes:
    """
        Map a member name onto a unique ISO9660 level-1 identifier.
    """
    upper = name.upper()
    if "." in upper:
        stem, ext = upper.rsplit(".", 1)
    else:
        stem, ext = upper, ""
    stem = "".join(c if c in _D_CHARACTERS else "_" for c in stem) or "_"
    ext = "".join(c if c in _D_CHARACTERS else "_" for c in ext)[:3]

    base = stem[:8]
    counter = 0
    while True:
        candidate = "{}.{};1".format(base, ext)
        if candidate not in taken:
            break
        counter += 1
        suffix = str(counter)
        base = stem[:8 - len(suffix)] + suffix

    taken.add(candidate)
    rtnval = candidate.encode("ascii")
    return rtnval


def _directory_record(*, identifier: bytes, extent: int, size: int,
                      is_directory: bool) -> bytes:
    length = 33 + len(identifier)
    padding = b"\x00" if len(identifier) % 2 == 0 else b""
    length += len(padding)
    rtnval = (
        bytes([length, 0])
        + _both32(extent)
        + _both32(size)
        + _record_date()
        + bytes([2 if is_directory else 0, 0, 0])
        + _both16(1)
        + bytes([len(identifier)])
        + identifier
        + padding
    )
    return rtnval


def _pack_directory(records: List[bytes]) -> bytes:
    """
        Lay directory records into sectors; a record never spans a sector.
    """
    out = bytearray()
    for record in records:
        used = len(out) % SECTOR_SIZE
        if used + len(record) > SECTOR_SIZE:
            out += b"\x00" * (SECTOR_SIZE - used)
        out += record
    if len(out) % SECTOR_SIZE:
        out += b"\x00" * (SECTOR_SIZE - len(out) % SECTOR_SIZE)
    return bytes(out)


def _sectors_for(size: int) -> int:
    return (size + SECTOR_SIZE - 1) // SECTOR_SIZE


def _path_table(*, root_extent: int, big_endian: bool) -> bytes:
    fmt_extent = ">I" if big_endian else "<I"
    fmt_parent = ">H" if big_endian else "<H"
    rtnval = (bytes([1, 0]) + struct.pack(fmt_extent, root_extent)
              + struct.pack(fmt_parent, 1) + b"\x00\x00")
    return rtnval


def _volume_descriptor(*, joliet: bool, volume_label: str,
                       volume_sectors: int, path_table_size: int,
                       path_l: int, path_m: int, root_record: bytes) -> bytes:
    pad = _pad_ucs2 if joliet else _pad_ascii
    desc = bytearray(SECTOR_SIZE)
    desc[0] = 2 if joliet else 1
    desc[1:6] = b"CD001"
    desc[6] = 1
    desc[8:40] = pad("", 32)
    desc[40:72] = pad(volume_label, 32)
    desc[80:88] = _both32(volume_sectors)
    if joliet:
        desc[88:91] = _JOLIET_ESCAPE
    desc[120:124] = _both16(1)
    desc[124:128] = _both16(1)
    desc[128:132] = _both16(SECTOR_SIZE)
    desc[132:140] = _both32(path_table_size)
    desc[140:144] = struct.pack("<I", path_l)
    desc[148:152] = struct.pack(">I", path_m)
    desc[156:190] = root_record
    desc[190:318] = pad("", 128)
    desc[318:446] = pad("", 128)
    desc[446:574] = pad("", 128)
    desc[574:702] = pad("", 128)
    desc[702:739] = pad("", 37)
    desc[739:776] = pad("", 37)
    desc[776:813] = pad("", 37)
    desc[813:830] = _volume_date()
    desc[830:847] = _volume_date()
    desc[847:864] = _unset_date()
    desc[864:881] = _unset_date()
    desc[881] = 1
    return bytes(desc)


def _check_name(name: str) -> None:
    if not name or name in (".", ".."):
        raise ValueError("ISO member name must be a non-empty file name, got {!r}.".format(name))
    if len(name) > MAX_JOLIET_NAME:
        raise ValueError("ISO member name {!r} is longer than {} characters.".format(
            name, MAX_JOLIET_NAME))
    bad = sorted(set(c for c in name if c in _FORBIDDEN_JOLIET or ord(c) < 32))
    if bad:
        raise ValueError("ISO member name {!r} contains characters a flat Joliet image "
                         "cannot carry: {!r}.".format(name, "".join(bad)))
    if any(ord(c) > 0xFFFF for c in name):
        raise ValueError("ISO member name {!r} is outside the UCS-2 range.".format(name))
    return


def build_iso_image(*, files: Mapping[str, Union[str, bytes]],
                    volume_label: str = NOCLOUD_VOLUME_LABEL) -> bytes:
    """
        Build a flat ISO9660 image with a Joliet tree, in memory.

        :param files: Map of root-directory file name -> contents.  ``str``
                      contents are UTF-8 encoded exactly as given (callers
                      rendering Linux content pass "\\n" line endings).
        :param volume_label: The volume identifier (both trees); at most 32
                             ASCII characters, 16 for the Joliet copy.

        :returns: The complete image bytes (a multiple of 2048 bytes).

        :raises ValueError: When a name or the label cannot be represented.
    """
    if not volume_label or len(volume_label) > 32 or not volume_label.isascii():
        raise ValueError("ISO volume label must be 1-32 ASCII characters, got {!r}.".format(
            volume_label))

    members: List[Tuple[str, bytes]] = []
    for name, content in files.items():
        _check_name(name)
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        members.append((name, data))
    members.sort()

    taken: set = set()
    primary_ids: Dict[str, bytes] = {}
    for name, _data in members:
        primary_ids[name] = _primary_name(name, taken)
    joliet_ids: Dict[str, bytes] = {
        name: (name + ";1").encode("utf-16-be") for name, _data in members
    }

    # Layout: system area, PVD, SVD, terminator, four path tables, then the
    # two root directories and the file data.
    pvd_sector = _SYSTEM_AREA_SECTORS
    svd_sector = pvd_sector + 1
    term_sector = svd_sector + 1
    path_pl, path_pm, path_jl, path_jm = range(term_sector + 1, term_sector + 5)
    path_table_size = len(_path_table(root_extent=0, big_endian=False))

    def _dir_size(ids: Dict[str, bytes]) -> int:
        probe = [_directory_record(identifier=b"\x00", extent=0, size=0, is_directory=True),
                 _directory_record(identifier=b"\x01", extent=0, size=0, is_directory=True)]
        probe.extend(_directory_record(identifier=ident, extent=0, size=0,
                                       is_directory=False)
                     for ident in sorted(ids.values()))
        return len(_pack_directory(probe))

    primary_root = path_jm + 1
    primary_root_size = _dir_size(primary_ids)
    joliet_root = primary_root + primary_root_size // SECTOR_SIZE
    joliet_root_size = _dir_size(joliet_ids)
    next_sector = joliet_root + joliet_root_size // SECTOR_SIZE

    extents: Dict[str, int] = {}
    for name, data in members:
        extents[name] = next_sector
        next_sector += _sectors_for(len(data))
    volume_sectors = next_sector
    sizes = {name: len(data) for name, data in members}

    def _directory(ids: Dict[str, bytes], root_extent: int, root_size: int) -> bytes:
        records = [
            _directory_record(identifier=b"\x00", extent=root_extent, size=root_size,
                              is_directory=True),
            _directory_record(identifier=b"\x01", extent=root_extent, size=root_size,
                              is_directory=True),
        ]
        for name in sorted(ids, key=lambda key: ids[key]):
            records.append(_directory_record(identifier=ids[name], extent=extents[name],
                                             size=sizes[name], is_directory=False))
        return _pack_directory(records)

    image = bytearray(volume_sectors * SECTOR_SIZE)

    def _put(sector: int, payload: bytes) -> None:
        offset = sector * SECTOR_SIZE
        image[offset:offset + len(payload)] = payload
        return

    _put(pvd_sector, _volume_descriptor(
        joliet=False, volume_label=volume_label, volume_sectors=volume_sectors,
        path_table_size=path_table_size, path_l=path_pl, path_m=path_pm,
        root_record=_directory_record(identifier=b"\x00", extent=primary_root,
                                      size=primary_root_size, is_directory=True)))
    _put(svd_sector, _volume_descriptor(
        joliet=True, volume_label=volume_label[:16], volume_sectors=volume_sectors,
        path_table_size=path_table_size, path_l=path_jl, path_m=path_jm,
        root_record=_directory_record(identifier=b"\x00", extent=joliet_root,
                                      size=joliet_root_size, is_directory=True)))
    _put(term_sector, b"\xffCD001\x01")
    _put(path_pl, _path_table(root_extent=primary_root, big_endian=False))
    _put(path_pm, _path_table(root_extent=primary_root, big_endian=True))
    _put(path_jl, _path_table(root_extent=joliet_root, big_endian=False))
    _put(path_jm, _path_table(root_extent=joliet_root, big_endian=True))
    _put(primary_root, _directory(primary_ids, primary_root, primary_root_size))
    _put(joliet_root, _directory(joliet_ids, joliet_root, joliet_root_size))
    for name, data in members:
        _put(extents[name], data)

    rtnval = bytes(image)
    return rtnval


def build_nocloud_iso(*, user_data: str, meta_data: str,
                      network_config: Optional[str] = None,
                      vendor_data: Optional[str] = None,
                      volume_label: str = NOCLOUD_VOLUME_LABEL) -> bytes:
    """
        Build a cloud-init NoCloud seed image (``cidata``).

        :param user_data: The ``user-data`` document (e.g. ``#cloud-config``).
        :param meta_data: The ``meta-data`` document (instance-id, hostname).
        :param network_config: Optional ``network-config`` document.
        :param vendor_data: Optional ``vendor-data`` document.
        :param volume_label: The filesystem label NoCloud searches for.

        :returns: The image bytes, ready to upload or write to a seed volume.
    """
    files: Dict[str, str] = {"user-data": user_data, "meta-data": meta_data}
    if network_config is not None:
        files["network-config"] = network_config
    if vendor_data is not None:
        files["vendor-data"] = vendor_data
    rtnval = build_iso_image(files=files, volume_label=volume_label)
    return rtnval
