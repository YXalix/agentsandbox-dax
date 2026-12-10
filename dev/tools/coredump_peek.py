#!/usr/bin/env python3
"""Summarise aarch64 Linux core dumps without binutils: signal, fault address,
registers and file mappings, taken from the ELF notes.

    coredump_peek.py [--regs] CORE [CORE ...]
"""
import struct
import sys
from collections import Counter

NT_PRSTATUS, NT_SIGINFO, NT_FILE = 1, 0x53494749, 0x46494C45
SIGNALS = {4: "SIGILL", 5: "SIGTRAP", 7: "SIGBUS", 11: "SIGSEGV"}


def notes(blob):
    """Yield (type, descriptor) from all PT_NOTE segments."""
    assert blob[:4] == b"\x7fELF" and blob[4] == 2 and blob[5] == 1, "not a little-endian ELF64 core"
    e_phoff = struct.unpack_from("<Q", blob, 0x20)[0]
    e_phentsize, e_phnum = struct.unpack_from("<HH", blob, 0x36)
    for i in range(e_phnum):
        p_type, _, p_offset, _, _, p_filesz = struct.unpack_from("<IIQQQQ", blob, e_phoff + i * e_phentsize)
        if p_type != 4:
            continue
        pos, end = p_offset, p_offset + p_filesz
        while pos < end:
            namesz, descsz, ntype = struct.unpack_from("<III", blob, pos)
            pos += 12
            pos += (namesz + 3) & ~3
            desc = blob[pos:pos + descsz]
            pos += (descsz + 3) & ~3
            yield ntype, desc


def file_mappings(desc):
    """NT_FILE: count, page size, count+1 file offsets, count starts, count ends, names."""
    count, _ = struct.unpack_from("<QQ", desc, 0)
    offsets_at = 16
    starts_at = offsets_at + 8 * (count + 1)
    ends_at = starts_at + 8 * count
    names_at = ends_at + 8 * count
    names = desc[names_at:].split(b"\0")
    return [
        (
            struct.unpack_from("<Q", desc, starts_at + 8 * i)[0],
            struct.unpack_from("<Q", desc, ends_at + 8 * i)[0],
            struct.unpack_from("<Q", desc, offsets_at + 8 * i)[0],
            names[i].decode(errors="replace"),
        )
        for i in range(count)
    ]


def summarize(path):
    regs, siginfo, files = None, None, []
    with open(path, "rb") as f:
        blob = f.read()
    for ntype, desc in notes(blob):
        if ntype == NT_PRSTATUS:
            # elf_prstatus: 112 bytes of head, then user_pt_regs (x0..x30, sp, pc, pstate)
            regs = struct.unpack_from("<34Q", desc, 112)
        elif ntype == NT_SIGINFO:
            siginfo = struct.unpack_from("<iiQQ", desc, 0)
        elif ntype == NT_FILE:
            files = file_mappings(desc)
    return regs, siginfo, files


def describe(files, addr):
    for start, end, file_off, name in files:
        if start <= addr < end:
            return f"{name or '[anon]'}+{addr - start:#x}" + (f" (file {addr - start + file_off:#x})" if name else "")
    return "unmapped"


def pattern(value):
    """Name a value that looks like filler rather than a pointer."""
    low = value & 0xFFFFFFFF
    if value >> 32 == 0 and low != 0 and low != 0xFFFFFFFF:
        return ""
    byte = value & 0xFF
    if value == byte * 0x0101010101010101:
        return f" filler({byte:#04x})"
    return ""


args = [a for a in sys.argv[1:] if not a.startswith("--")]
show_regs = "--regs" in sys.argv
rows = []
for path in args:
    regs, (signo, _, code, addr), files = summarize(path)
    x, sp, pc, pstate = regs[:31], regs[31], regs[32], regs[33]
    rows.append((signo, code, addr, pc, sp, files, x, pstate))

print(f"{len(rows)} cores")
for signo, code, addr, pc, sp, files, x, pstate in rows[:int(sys.argv[sys.argv.index("--regs") + 1]) if "--regs" in sys.argv and sys.argv[-1].isdigit() else 10]:
    print(f"{SIGNALS.get(signo, signo):7} code={code} addr={addr:#x}{pattern(addr)}  pc={pc:#x} [{describe(files, pc)}]")
    if show_regs:
        print("   sp=" + f"{sp:#x} [{describe(files, sp)}]  " + "  ".join(f"x{i}={v:#x}{pattern(v)}" for i, v in enumerate(x)))

print("\nsignals:", dict(Counter(SIGNALS.get(r[0], r[0]) for r in rows)))
print("pc -> ", dict(Counter(describe(r[5], r[3]).split("+")[0] for r in rows)))
print("pc file offsets:", dict(Counter(describe(r[5], r[3]).split("(file ")[-1].rstrip(")") for r in rows).most_common(8)))
print("fault addresses:", dict(Counter(f"{r[2]:#x}{pattern(r[2])}" for r in rows).most_common(8)))
