#!/usr/bin/env python3
"""Apply the Astro Bot game patches and write the runtime variants.

The Windows launcher applies byte patches to the relinked AstroBot.exe and
ships one executable per combination. This does the same to the relinked Linux
ELF, so the launcher can select a variant instead of exposing dead switches.

Variants (only those whose patches matched are written):
  AstroBot                          base
  AstroBot-NonRT                    faster lighting (non-tiled renderer)
  AstroBot-SoftAssert               soft command-buffer assert
  AstroBot-Ultrawide                21:9 render aspect
  AstroBot-NonRT-Ultrawide
  AstroBot-NonRT-SoftAssert         soft command-buffer assert
  AstroBot-NonRT-Ultrawide-SoftAssert

Usage: patch_game.py --run Build/RunHybrid [--patches Source/game-patches]
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import struct
import sys
from pathlib import Path
from typing import Iterator, NamedTuple

ROOT = Path(__file__).resolve().parents[2]

GENERATED_VARIANTS = (
    "AstroBot-SoftAssert",
    "AstroBot-NonRT",
    "AstroBot-Ultrawide",
    "AstroBot-NonRT-Ultrawide",
    "AstroBot-NonRT-SoftAssert",
    "AstroBot-NonRT-Ultrawide-SoftAssert",
)

# (name, original hex, patched hex) ported from AstroHybrid.App/Services/GameSetup.cs.
SOFT_ASSERT = (
    "soft command-buffer assert",
    "554889e5488d3ded6fbb07488d0dc47fc2074c8d052299e407be1f000000ba0100000031c0e8660eb6ff85c07402cd42488d3d3c54d20731c0e88235fbffcd4131c05dc3",
    "554889e5eb2a3ded6fbb07488d0dc47fc2074c8d052299e407be1f000000ba0100000031c0e8660eb6ff85c07402cd42488d3d3c54d20731c0e88235fbff909031c05dc3",
)

# Astro Bot's internal render aspect constant: 16:9 -> 21:9-class (3440x1440).
# All occurrences are patched, as the Windows setup does.
ULTRAWIDE = ("ultrawide render aspect", "398ee33f", "8ee31840")


LIGHTING = [
    ("non-tiled lighting", "4584f60f84f10800004531f64c8d3d", "4584f6e9f2080000904531f64c8d3d"),
    ("lighting shaders off", "0fb682a00700008887e4050000", "b80000000090908887e4050000"),
]
CMDBUF_TABLE_16 = "1000000010000000100000001000000010000000100020003000400008000000"
# 32 MiB per render worker (two buffers each): Pro mode overflows 16 MiB in heavy scenes (the gorilla
# level, after a boss), repeatedly, and the soft assert's dropped allocations then reach Kyty's Agc.
CMDBUF_TABLE_32 = "2000000020000000200000002000000020000000100020003000400008000000"
BASE_PATCHES = [
    ("cmdbuf_worker_mib_table", "0700000007000000040000000400000006000000100020003000400008000000", CMDBUF_TABLE_16),
    ("cmdbuf_worker_mib_table_16", "0800000008000000080000000800000008000000100020003000400008000000", CMDBUF_TABLE_16),
    ("cmdbuf_worker_mib_table_32", CMDBUF_TABLE_16, CMDBUF_TABLE_32),
    ("cmdbuf_null_memcpy_guard1", "4531FFEB0F49C1E4024D29E74983E7FC4D897E18488B7318", "4531FFEB2649C1E4024D29E74983E7FC4D897E18488B7318"),
    ("cmdbuf_null_memcpy_guard2", "4531FFEB0F49C1E4024D29E74983E7FC4D897E18488B7328", "4531FFEB5849C1E4024D29E74983E7FC4D897E18488B7328"),
    ("cmdbuf_null_memcpy_guard3", "4531FFEB134A8D04A5000000004929C74983E7FC4D897E18488B7320", "4531FFEB634A8D04A5000000004929C74983E7FC4D897E18488B7320"),
    ("garlic_pool_plus_256mib", "B80000C08748C785", "B80000C09748C785"),
    # The 32 MiB buffers take 160 MiB more of the Garlic pool: +512 MiB in all, 2684 MiB (Pro mode, which
    # adds 392 MiB on its own path, 3076 MiB).
    ("garlic_pool_plus_512mib", "B80000C09748C785", "B80000C0A748C785"),
]


def log(message: str) -> None:
    print(message, flush=True)


def apply_all(buffer: bytearray, name: str, original: bytes, patched: bytes) -> int:
    """Replace every occurrence; return how many were replaced."""
    if len(original) != len(patched):
        raise SystemExit(f"{name}: original and patched lengths differ")
    count = 0
    start = 0
    while True:
        index = buffer.find(original, start)
        if index < 0:
            break
        buffer[index:index + len(original)] = patched
        count += 1
        start = index + len(patched)
    return count


def load_toml_patches(directory: Path, names: list[str]) -> list[tuple[str, bytes, bytes]]:
    # Optional TOML loader requires Python 3.11; normal setup does not call it.
    import tomllib

    patches: list[tuple[str, bytes, bytes]] = []
    for name in names:
        path = directory / f"{name}.toml"
        if not path.is_file():
            continue
        with path.open("rb") as handle:
            data = tomllib.load(handle)
        for entry in data.get("patch", []):
            original = bytes.fromhex(entry["expected"])
            patched = bytes.fromhex(entry["value"])
            if len(original) != len(patched):
                raise SystemExit(f"{path.name}: {entry.get('name')}: length mismatch")
            patches.append((entry.get("name", path.stem), original, patched))
    return patches


# The soft command-buffer assert, found by structure instead of SOFT_ASSERT's bytes, which carry the
# RIP displacements of the build they were taken from (EU 01.018 differs in three: none matched).
# The function: three LEAs (file, condition, message), line 31, the assert handler, `int 0x42`, the
# Japanese message, a log call, `int 0x41`, return 0. The one whose message is the command buffer's
# overflow gets SOFT_ASSERT's two edits: a jump from +4 to the log call (skipping the handler and
# `int 0x42`) and `int 0x41` turned into NOPs, so it logs and returns 0, which the NULL-memcpy
# guards in BASE_PATCHES handle. Exactly one verified match, or nothing is changed.
SOFT_ASSERT_SHAPE = re.compile(
    rb"\x55\x48\x89\xe5\x48\x8d\x3d....\x48\x8d\x0d....\x4c\x8d\x05(....)\xbe\x1f\x00\x00\x00"
    rb"\xba\x01\x00\x00\x00\x31\xc0\xe8....\x85\xc0\x74\x02\xcd\x42\x48\x8d\x3d....\x31\xc0\xe8...."
    rb"\xcd\x41\x31\xc0\x5d\xc3", re.DOTALL)
SOFT_ASSERT_MESSAGE = b"There are too many objects/batches in this scene."


class Segment(NamedTuple):
    header: int
    kind: int
    flags: int
    offset: int
    va: int
    size: int
    memsz: int

    @property
    def end(self) -> int:
        return self.offset + self.size

    def find_all(self, buffer: bytearray, pattern: bytes) -> Iterator[int]:
        pos = buffer.find(pattern, self.offset, self.end)
        while pos >= 0:
            yield pos
            pos = buffer.find(pattern, pos + 1, self.end)


def elf_segments(buffer: bytes | bytearray) -> list[Segment]:
    """Program headers of a little-endian x86-64 ELF."""
    if len(buffer) < 64 or buffer[:6] != b"\x7fELF\x02\x01" or buffer[18:20] != b"\x3e\x00":
        return []
    phoff, = struct.unpack_from("<Q", buffer, 0x20)
    phentsize, phnum = struct.unpack_from("<HH", buffer, 0x36)
    if phentsize < 56 or phoff + phentsize * phnum > len(buffer):
        return []
    segments = []
    for i in range(phnum):
        header = phoff + i * phentsize
        kind, flags, offset, va, _, size, memsz = struct.unpack_from("<IIQQQQQ", buffer, header)
        if offset + size > len(buffer):
            return []
        segments.append(Segment(header, kind, flags, offset, va, size, memsz))
    return segments


def elf_loads(buffer: bytes | bytearray) -> list[tuple[int, int, int]]:
    """(file offset, virtual address, file size) of each PT_LOAD segment of an ELF64."""
    return [(s.offset, s.va, s.size) for s in elf_segments(buffer) if s.kind == 1]


# Both destination-linked LocoRoco boards use ForceY as a one-update impulse.
# Only change its multiplier, leaving the ballistic solve (including the minimum
# speed fallback), subsequent gravity and collision updates on the game clock.
BOARD_FORCE = bytes.fromhex("488b4008 c5fa1088a0060000 498b07")
BOARD_DT = bytes.fromhex("c5f2598884000000")  # vmulss xmm1, xmm1, [rax+0x84]
BOARD_SOLVE = bytes.fromhex("c5f259e1 c4e269b9e3 c5f82eec 7625 c5ca590d")
# Two paths share the destination lookup and solve. One writes velocity
# into the state object, the other through an output pointer.
BOARD_STORE_OFFSET = 0x9f  # from the multiplier
BOARD_STORES = (bytes.fromhex("c5f8114360"), bytes.fromhex("c4c178110424"))


def jumpboard(buffer: bytearray) -> str:
    sites = []
    tick_literals = []
    for s in elf_segments(buffer):
        if s.kind != 1:
            continue
        if s.flags == 4:  # read-only constants
            for pos in s.find_all(buffer, struct.pack("<f", 1 / 60)):
                va = s.va + pos - s.offset
                if va % 4 == 0:
                    tick_literals.append(va)
        elif s.flags == 5:  # read/execute
            for start in s.find_all(buffer, BOARD_FORCE):
                pos = start + len(BOARD_FORCE)
                if buffer.startswith(BOARD_SOLVE, pos + len(BOARD_DT), s.end):
                    sites.append((s, pos))
    if len(sites) != len(BOARD_STORES) or len(tick_literals) != 1:
        return "skipped"
    edits = []
    for (s, pos), store in zip(sites, BOARD_STORES):
        va = s.va + pos - s.offset
        disp = tick_literals[0] - (va + len(BOARD_DT))
        if not -(1 << 31) <= disp < (1 << 31) or not buffer.startswith(store, pos + BOARD_STORE_OFFSET, s.end):
            return "skipped"
        fixed = bytes.fromhex("c5f2590d") + struct.pack("<i", disp)  # vmulss xmm1, xmm1, [rip+disp]
        if buffer.startswith(BOARD_DT, pos):
            edits.append((pos, fixed))
        elif not buffer.startswith(fixed, pos):
            return "skipped"
    if not edits:
        return "already applied"
    for pos, fixed in edits:
        buffer[pos:pos + len(BOARD_DT)] = fixed
    return "applied"


# ApCloth and ApSoftBody both load N into eax, skip nonpositive N, divide
# dt by float(N) and loop while ++index < N. Neither uses index for anything
# else. Set the divisor to M and start at N-M to run M iterations without
# changing the object's configuration or discarding time.
class SubstepLoop(NamedTuple):
    start: bytes         # mov, test, jle to the end of this loop
    load: bytes          # original xmm1 = dt, xmm0 = float(N)
    counter: int         # offset of the zeroing xor
    clear: bytes
    set_index: bytes     # convert M to int, negate and add eax
    relative: tuple[int, ...]
    digest: str

    @property
    def size(self) -> int:
        return len(self.start) + struct.unpack_from("<i", self.start, -4)[0]

    def matches(self, loop: bytearray) -> bool:
        # Check the full loop including uses of the counter, allowing for the
        # two edits (verified separately) and relocated constants and calls.
        load = len(self.start)
        loop[load:load + len(self.load)] = self.load
        loop[self.counter:self.counter + len(self.clear)] = self.clear
        for offset in self.relative:
            loop[offset:offset + 4] = bytes(4)
        return hashlib.sha256(loop).hexdigest() == self.digest

    def helper(self) -> bytes:
        # M = ceil(N * clamp(60 * dt, 1, 3)). xmm2 is dead at both sites.
        # The three constants immediately follow the return instruction.
        tail = bytes.fromhex(
            "c5fa59c2"      # vmulss xmm0, xmm0, xmm2
            "c4e3790ac00a"  # vroundss xmm0, xmm0, xmm0, ceil | suppress precision exception
        ) + self.set_index + b"\xc3"
        return (self.load
                + bytes.fromhex("c5f25915") + struct.pack("<i", len(tail) + 16)  # vmulss xmm2, xmm1, [60]
                + bytes.fromhex("c5ea5f15") + struct.pack("<i", len(tail) + 12)  # vmaxss xmm2, xmm2, [1]
                + bytes.fromhex("c5ea5d15") + struct.pack("<i", len(tail) + 8)   # vminss xmm2, xmm2, [3]
                + tail + struct.pack("<fff", 60, 1, 3))


CLOTH = SubstepLoop(
    start=bytes.fromhex("8b03 85c0 0f8e8b050000"),  # N at [rbx]
    load=bytes.fromhex("c5f8288d40f8ffff c5922ac0"),
    counter=78, clear=bytes.fromhex("31f6"),  # esi
    set_index=bytes.fromhex("c5fa2cf0 f7de 01c6"),
    relative=(0x1b, 0x24, 0x2d, 0x36, 0x3e, 0x9e, 0x12d, 0x14a, 0x189, 0x309, 0x543),
    digest="29ff430a4adf1dce6a605bdcbd87bdd635e53dc1acaf67faef8b3aa7e7167c77",
)
SOFT_BODY = SubstepLoop(
    start=bytes.fromhex("8b4324 85c0 0f8e35090000"),  # N at [rbx+0x24]
    load=bytes.fromhex("c5f8288d80fdffff c4413057c9 c5b22ac0"),
    counter=46, clear=bytes.fromhex("4531f6"),  # r14d
    set_index=bytes.fromhex("c57a2cf0 41f7de 4101c6"),
    relative=(0x21, 0x2a, 0x3a, 0x7f, 0x2a7, 0x2e1, 0x31c, 0x335, 0x355, 0x507, 0x514,
              0x531, 0x53d, 0x545, 0x55a, 0x6bf, 0x8e0),
    digest="20bcb3c79df2207a0c2ebc1a05f56072332ff6fe2596722e7ac9d9ffe9c6bf23",
)

NOPS = {2: b"\x66\x90", 3: bytes.fromhex("0f1f00"), 7: bytes.fromhex("0f1f8000000000"),
        12: bytes.fromhex("660f1f440000") * 2}


def has_code_padding(buffer: bytearray, segments: list[Segment], code: Segment, size: int) -> bool:
    # Only extend into unused zeroes in the last already executable 4 KiB
    # page. Never cover BSS, a different segment or either ELF header table.
    start, va = code.end, code.va + code.size
    if (code.memsz != code.size or start + size > len(buffer) or
            (va - 1) // 4096 != (va + size - 1) // 4096 or any(buffer[start:start + size])):
        return False
    phoff, shoff = struct.unpack_from("<QQ", buffer, 0x20)
    phsize, phnum, shsize, shnum = struct.unpack_from("<HHHH", buffer, 0x36)
    for offset, length in ((phoff, phsize * phnum), (shoff, shsize * shnum)):
        if offset < start + size and start < offset + length:
            return False
    return not any((s.offset < start + size and start < s.end) or
                   (s.va < va + size and va < s.va + s.memsz) for s in segments)


def adaptive_substeps(buffer: bytearray, loop: SubstepLoop) -> str:
    segments = elf_segments(buffer)  # the previous solver may have extended the code segment
    sites = []
    for s in segments:
        if s.kind != 1 or s.flags != 5:  # read/execute PT_LOAD
            continue
        for pos in s.find_all(buffer, loop.start):
            end = pos + loop.size
            if end <= s.end and loop.matches(buffer[pos:end]):
                sites.append((s, pos))
    if len(sites) != 1:
        return "skipped"

    code, pos = sites[0]
    load, counter = pos + len(loop.start), pos + loop.counter
    helper = loop.helper()
    pad = NOPS[len(loop.load) - 5]
    nop = NOPS[len(loop.clear)]
    if buffer[load] == 0xe8:
        target = load + 5 + struct.unpack_from("<i", buffer, load + 1)[0]
        if (pos + loop.size <= target and buffer.startswith(helper, target, code.end) and
                buffer.startswith(pad, load + 5) and buffer.startswith(nop, counter)):
            return "already applied"
        return "skipped"
    if not buffer.startswith(loop.load, load) or not buffer.startswith(loop.clear, counter):
        return "skipped"
    disp = code.end - (load + 5)
    if disp >= 1 << 31 or not has_code_padding(buffer, segments, code, len(helper)):
        return "skipped"

    new_size = code.size + len(helper)
    buffer[code.end:code.end + len(helper)] = helper
    struct.pack_into("<QQ", buffer, code.header + 32, new_size, new_size)
    buffer[load:load + len(loop.load)] = b"\xe8" + struct.pack("<i", disp) + pad
    buffer[counter:counter + len(loop.clear)] = nop
    return "applied"


# PlaySquadron Go attaches a 1 m sphere PriInvisibleCollision (followed_collision_for_objects)
# to the player ship so space debris bounces off it. ControllerShip bullets spawn inside it
# and Bullet::CheckHit sphere-casts (r=0.4 m) from curPos to curPos+50*dt. At 60 fps, frame 1
# starts inside the sphere (ignored) and frame 2 starts at +1.67 m (clear of 1.0+0.4 m); above
# ~76 fps a step lands in the (1.0, 1.4) m shell and Havok reports a fraction=0 initial overlap
# on the ship's own sphere whose outward normal points along +bulletDir, destroying every shot.
# In Bullet::CheckHit's non-attackable hit path, skip initial-overlap hits facing along bulletDir.
BULLET_BG_HEAD = bytes.fromhex(
    "488b95c0fdffff 498d442410 488b8dd0fdffff c5f828b5b0fdffff c5d9efe4"
    "c5f81000 c5f85c02 c5f81009 c5f859d1 c5fa16da c5ea58db c5e9c6d201 c5ea58d3"
)
BULLET_BG_SIZE = 0x103
BULLET_BG_CALL_OFFSET = 0xe6  # `call HitDistanceToBg` inside the 0x103-byte block
BULLET_BG_RELATIVE = (0xb3, 0xcc, 0xe7)
BULLET_BG_DIGEST = "91e0fe0f0309be0168c2ab3230ae0871518c16b5c825030fe1ccf409d601c354"
BULLET_BG_HELPER_PREFIX = (
    bytes.fromhex(
        "c5f857c0"              # vxorps xmm0, xmm0, xmm0
        "c4c1782e442468"        # vucomiss xmm0, DWORD PTR [r12+0x68] (0.0f vs hit->fraction)
        "7232"                  # jb .orig (fraction > 0.0f or NaN)
        "488b85d0fdffff"        # mov rax, QWORD PTR [rbp-0x230] (&bullet->dir)
        "c4c178104c2420"        # vmovups xmm1, XMMWORD PTR [r12+0x20] (hit->normal)
        "c5f05908"              # vmulps xmm1, xmm1, XMMWORD PTR [rax]
        "c5fa16d1"              # vmovshdup xmm2, xmm1
        "c5f258d2"              # vaddss xmm2, xmm1, xmm2
        "c5f1c6c901"            # vshufpd xmm1, xmm1, xmm1, 1
        "c5f258ca"              # vaddss xmm1, xmm1, xmm2 (dot3(normal, dir))
        "c5f82ec8"              # vucomiss xmm1, xmm0 (dot3 vs 0.0f)
        "7609"                  # jbe .orig (dot3 <= 0.0f or NaN)
        "c5fa100506000000"      # vmovss xmm0, DWORD PTR [rip+6] (-1.0f -> perpDist > -1.0f skips hit)
        "c3"                    # ret
    )
)
BULLET_BG_NEG1 = struct.pack("<f", -1.0)


def ship_bullet_overlap(buffer: bytearray) -> str:
    segments = elf_segments(buffer)
    sites = []
    for s in segments:
        if s.kind != 1 or s.flags != 5:  # read/execute PT_LOAD
            continue
        for pos in s.find_all(buffer, BULLET_BG_HEAD):
            end = pos + BULLET_BG_SIZE
            if end > s.end or buffer[pos + BULLET_BG_CALL_OFFSET] != 0xe8:
                continue
            block = bytearray(buffer[pos:end])
            for rel_off in BULLET_BG_RELATIVE:
                block[rel_off:rel_off + 4] = bytes(4)
            if hashlib.sha256(block).hexdigest() == BULLET_BG_DIGEST:
                sites.append((s, pos))
    if len(sites) != 1:
        return "skipped"

    code, pos = sites[0]
    call_pos = pos + BULLET_BG_CALL_OFFSET
    orig_disp, = struct.unpack_from("<i", buffer, call_pos + 1)
    target = call_pos + 5 + orig_disp
    helper_len = len(BULLET_BG_HELPER_PREFIX) + 5 + len(BULLET_BG_NEG1)
    if (pos + BULLET_BG_SIZE <= target <= code.end - helper_len and
            buffer.startswith(BULLET_BG_HELPER_PREFIX, target, code.end) and
            buffer[target + len(BULLET_BG_HELPER_PREFIX)] == 0xe9 and
            buffer.startswith(BULLET_BG_NEG1, target + len(BULLET_BG_HELPER_PREFIX) + 5, code.end)):
        return "already applied"
    if not (code.offset <= target < code.end):
        return "skipped"

    helper_pos = code.end
    call_disp = helper_pos - (call_pos + 5)
    jmp_end = helper_pos + len(BULLET_BG_HELPER_PREFIX) + 5
    jmp_disp = target - jmp_end
    if (not -(1 << 31) <= call_disp < (1 << 31) or
            not -(1 << 31) <= jmp_disp < (1 << 31) or
            not has_code_padding(buffer, segments, code, helper_len)):
        return "skipped"

    helper = BULLET_BG_HELPER_PREFIX + b"\xe9" + struct.pack("<i", jmp_disp) + BULLET_BG_NEG1
    new_size = code.size + len(helper)
    buffer[helper_pos:helper_pos + len(helper)] = helper
    struct.pack_into("<QQ", buffer, code.header + 32, new_size, new_size)
    struct.pack_into("<i", buffer, call_pos + 1, call_disp)
    return "applied"


def soft_assert(buffer: bytearray) -> int:
    """Applies the soft command-buffer assert; returns 1, or 0 when not exactly one site matches."""
    loads = elf_loads(buffer)

    def to_va(offset: int) -> int | None:
        return next((va + offset - fo for fo, va, size in loads if fo <= offset < fo + size), None)

    def to_offset(va: int) -> int | None:
        return next((fo + va - base for fo, base, size in loads if base <= va < base + size), None)

    sites = []
    for match in SOFT_ASSERT_SHAPE.finditer(buffer):
        start = match.start()
        lea_end = to_va(start + 25)  # the message LEA (r8) ends at +25
        if lea_end is None:
            continue
        message = to_offset(lea_end + struct.unpack("<i", match.group(1))[0])
        if message is not None and buffer[message:message + len(SOFT_ASSERT_MESSAGE)] == SOFT_ASSERT_MESSAGE:
            sites.append(start)
    if len(sites) != 1:
        log(f"==   soft command-buffer assert: {len(sites)} verified site(s), need exactly one")
        return 0
    start = sites[0]
    buffer[start + 4:start + 6] = b"\xeb\x2a"     # jmp +0x2a: to the message LEA at +48
    buffer[start + 62:start + 64] = b"\x90\x90"   # int 0x41 -> nop nop
    return 1


def write_atomic(path: Path, data: bytes | bytearray) -> None:
    """Writes by rename: a running game keeps its old file (an in-place rewrite gives it SIGBUS)."""
    temporary = path.with_name(path.name + ".new")
    temporary.write_bytes(data)
    temporary.chmod(0o755)
    temporary.replace(path)


def write_variant(run: Path, base: bytes | bytearray, patches, label: str, written: list[str]) -> bytearray | None:
    buffer = bytearray(base)
    for patch in patches:
        if callable(patch):
            name, count = patch.__name__, patch(buffer)
        else:
            name, original, patched = patch
            count = apply_all(buffer, name, original, patched)
        if count == 0:
            log(f"==   {label}: '{name}' did not match; variant skipped")
            return None
    target = run / f"AstroBot-{label}"
    write_atomic(target, buffer)
    written.append(target.name)
    log(f"==   wrote {target.name}")
    return buffer


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", default=str(ROOT / "Build" / "RunHybrid"))
    parser.add_argument("--patches", default=str(ROOT / "Source" / "game-patches"))
    parser.add_argument("--game", default=str(ROOT / "Game" / "PPSA21567-app"))
    args = parser.parse_args(argv)

    run = Path(args.run).expanduser().resolve()
    base_path = run / "AstroBot"
    if not base_path.is_file():
        raise SystemExit(f"{base_path} is missing; run setup first")

    base = bytearray(base_path.read_bytes())
    # The Windows setup's base patches (AstroHybrid.App/Services/GameSetup.cs): 16 MiB worker command
    # buffers, NULL-memcpy guards (#47, #50, #6, #159) and the Garlic pool +256 MiB (#166); then 32 MiB
    # buffers and +512 MiB here.
    base_changed = False
    for name, original, patched in BASE_PATCHES:
        count = apply_all(base, name, bytes.fromhex(original), bytes.fromhex(patched))
        base_changed |= count > 0
        log(f"==   {name}: {count} match(es)")
    physics = {}
    for key, status in (
        ("locoRocoJumpboard", jumpboard(base)),
        ("adaptiveCloth", adaptive_substeps(base, CLOTH)),
        ("adaptiveSoftBody", adaptive_substeps(base, SOFT_BODY)),
        ("shipBulletOverlap", ship_bullet_overlap(base)),
    ):
        log(f"==   {key}: {status}")
        physics[key] = status != "skipped"
        base_changed |= status == "applied"
    if base_changed:
        write_atomic(base_path, base)
    # The toml patterns are the bare 6-byte JE (17 matches in 01.019.000: patching all of them breaks
    # unrelated branches, e.g. an empty std::function throw at ps_logo). Use the Windows setup's unique
    # patterns (GameSetup.cs FasterLightingPatches) and require exactly one match.
    lighting = [(name, bytes.fromhex(o), bytes.fromhex(n)) for name, o, n in LIGHTING]
    for name, original, _ in lighting:
        if base.count(original) != 1:
            log(f"==   faster lighting: '{name}' found {base.count(original)} times; variant skipped")
            lighting = []
            break
    if not lighting:
        log("== no lighting patches found; only the plain variants will be written")

    written: list[str] = ["AstroBot"]
    features = {
        "titleId": "PPSA21567",
        "version": "",
        "setupAt": dt.datetime.now().isoformat(timespec="seconds"),
        "nonTiledLighting": False,
        "ultrawide": False,
        "softAssert": False,
        **physics,
        "variants": written,
    }

    param = Path(args.game).expanduser() / "sce_sys" / "param.json"
    if param.is_file():
        try:
            features["version"] = json.loads(param.read_text()).get("contentVersion", "")
            features["titleId"] = json.loads(param.read_text()).get("titleId", "PPSA21567")
        except (OSError, ValueError):
            pass

    # Generate the plain ultrawide variant before modifying the base buffer for faster lighting.
    # Only two executable buffers are needed at this point.
    ultra_patch = [(ULTRAWIDE[0], bytes.fromhex(ULTRAWIDE[1]), bytes.fromhex(ULTRAWIDE[2]))]
    if write_variant(run, base, ultra_patch, "Ultrawide", written) is not None:
        features["ultrawide"] = True
    # The default renderer with the soft command-buffer assert: heavy scenes (Pro mode, e.g. the
    # gorilla level) overflow even the 16 MiB worker buffers, and the stock assert ends the game.
    if write_variant(run, base, [soft_assert], "SoftAssert", written) is not None:
        features["softAssert"] = True

    # Faster lighting (non-tiled renderer + GI probes off).
    if lighting:
        nonrt = base  # no later variant needs the unmodified base buffer
        ok = True
        for name, original, patched in lighting:
            if apply_all(nonrt, name, original, patched) == 0:
                log(f"==   faster lighting: '{name}' did not match; variant skipped")
                ok = False
                break
        if ok:
            write_atomic(run / "AstroBot-NonRT", nonrt)
            written.append("AstroBot-NonRT")
            features["nonTiledLighting"] = True
            log("==   wrote AstroBot-NonRT")

    if "AstroBot-NonRT" in written:
        soft_patch = [soft_assert]
        if write_variant(run, nonrt, soft_patch, "NonRT-SoftAssert", written) is not None:
            features["softAssert"] = True
        nonrt_ultra = write_variant(run, nonrt, ultra_patch, "NonRT-Ultrawide", written)
        del nonrt, base
        if nonrt_ultra is not None:
            write_variant(run, nonrt_ultra, soft_patch, "NonRT-Ultrawide-SoftAssert", written)

    # The launcher selects variants by file existence. A previous installation
    # must not leave an old executable selectable if its signature no longer matches.
    for name in GENERATED_VARIANTS:
        if name not in written:
            (run / name).unlink(missing_ok=True)

    features["variants"] = written
    manifest = run / "features.json"
    manifest.write_text(json.dumps(features, indent=2) + "\n", encoding="utf-8")
    log(f"== variants written: {', '.join(written)}")
    log(f"== manifest: {manifest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
