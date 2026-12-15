"""Minimal ELF reader for DT_NEEDED and DT_SONAME (T-187).

Pure standard library so the installer can run it without readelf, patchelf or
any other host helper. Handles 32/64-bit, little/big endian, and ET_DYN/ET_EXEC.
"""

import struct
from pathlib import Path


class ElfError(Exception):
    """The file is not a readable ELF object."""


PT_LOAD = 1
PT_DYNAMIC = 2
DT_NULL = 0
DT_NEEDED = 1
DT_STRTAB = 5
DT_STRSZ = 10
DT_SONAME = 14


def _unpack(data, offset, fmt):
    try:
        return struct.unpack_from(fmt, data, offset)
    except struct.error as exc:
        raise ElfError("truncated ELF: %s" % exc)


def read(path):
    """{'needed': [...], 'soname': str|None, 'class': 32|64} for an ELF file."""
    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ElfError("%s: %s" % (path, exc))
    if len(data) < 52 or data[:4] != b"\x7fELF":
        raise ElfError("not an ELF file: %s" % path)
    elf_class = data[4]
    elf_data = data[5]
    if elf_data not in (1, 2):
        raise ElfError("unknown ELF byte order: %s" % path)
    endian = "<" if elf_data == 1 else ">"
    if elf_class == 2:
        phoff = _unpack(data, 32, endian + "Q")[0]
        phentsize = _unpack(data, 54, endian + "H")[0]
        phnum = _unpack(data, 56, endian + "H")[0]
        ph_fmt = endian + "IIQQQQQQ"
    elif elf_class == 1:
        phoff = _unpack(data, 28, endian + "I")[0]
        phentsize = _unpack(data, 42, endian + "H")[0]
        phnum = _unpack(data, 44, endian + "H")[0]
        ph_fmt = endian + "IIIIIIII"
    else:
        raise ElfError("unknown ELF class: %s" % path)

    loads, dynamic = [], None
    for index in range(phnum):
        offset = phoff + index * phentsize
        values = _unpack(data, offset, ph_fmt)
        p_type = values[0]
        if elf_class == 2:
            p_offset, p_vaddr, p_filesz = values[2], values[3], values[5]
        else:
            p_offset, p_vaddr, p_filesz = values[1], values[2], values[4]
        if p_type == PT_LOAD:
            loads.append((p_vaddr, p_offset, p_filesz))
        elif p_type == PT_DYNAMIC:
            dynamic = (p_offset, p_filesz)
    if dynamic is None:
        return {"needed": [], "soname": None, "class": elf_class * 32}

    def file_offset(vaddr):
        for vaddr0, offset0, size in loads:
            if vaddr0 <= vaddr < vaddr0 + size:
                return offset0 + (vaddr - vaddr0)
        raise ElfError("address not mapped: %s" % path)

    dyn_fmt = endian + ("qQ" if elf_class == 2 else "iI")
    entries = []
    offset, size = dynamic
    for index in range(size // struct.calcsize(dyn_fmt)):
        tag, value = _unpack(data, offset + index * struct.calcsize(dyn_fmt), dyn_fmt)
        if tag == DT_NULL:
            break
        entries.append((tag, value))
    strtab = strsize = None
    for tag, value in entries:
        if tag == DT_STRTAB:
            strtab = file_offset(value)
        elif tag == DT_STRSZ:
            strsize = value
    if strtab is None:
        return {"needed": [], "soname": None, "class": elf_class * 32}
    end = strtab + (strsize if strsize is not None else len(data) - strtab)

    def string(offset_in_table):
        start = strtab + offset_in_table
        if not strtab <= start < end:
            return None
        stop = data.find(b"\x00", start, end)
        if stop < 0:
            return None
        return data[start:stop].decode("utf-8", "replace")

    needed, soname = [], None
    for tag, value in entries:
        if tag == DT_NEEDED:
            name = string(value)
            if name:
                needed.append(name)
        elif tag == DT_SONAME:
            soname = string(value)
    return {"needed": needed, "soname": soname, "class": elf_class * 32}


def needed(path):
    return read(path)["needed"]


def soname(path):
    return read(path)["soname"]


def is_elf(path):
    try:
        read(path)
        return True
    except ElfError:
        return False
