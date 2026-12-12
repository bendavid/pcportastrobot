"""Regressions for the Linux runtime physics patches. No game dump required."""

import hashlib
import importlib.util
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "patch_game", Path(__file__).resolve().parents[1] / "Tools/linux/patch_game.py")
game = importlib.util.module_from_spec(spec)
spec.loader.exec_module(game)


def put(buf, offset, data):
    buf[offset:offset + len(data)] = data


def fixture():
    """Two fake load segments with different VA/file biases and room for a helper."""
    buf = bytearray(0x3000)
    put(buf, 0, b"\x7fELF\x02\x01")
    struct.pack_into("<H", buf, 18, 62)
    struct.pack_into("<Q", buf, 32, 64)
    struct.pack_into("<HH", buf, 54, 56, 2)
    struct.pack_into("<IIQQQQQQ", buf, 64, 1, 5, 0x1000, 0x401000, 0, 0xc00, 0xc00, 4096)
    struct.pack_into("<IIQQQQQQ", buf, 120, 1, 4, 0x2000, 0x506000, 0, 0x1000, 0x1000, 4096)
    for pos, store in zip((0x1100, 0x1200), game.BOARD_STORES):
        put(buf, pos - len(game.BOARD_FORCE), game.BOARD_FORCE + game.BOARD_DT + game.BOARD_SOLVE)
        put(buf, pos + 0x9f, store)
    struct.pack_into("<f", buf, 0x2010, 1 / 60)
    put(buf, 0x1400, game.CLOTH.start + game.CLOTH.load)
    put(buf, 0x1400 + 78, b"\x31\xf6")
    return buf


class PhysicsPatchTests(unittest.TestCase):
    def test_board_uses_virtual_addresses_and_changes_only_the_two_impulses(self):
        buf = fixture()
        before = buf.copy()
        self.assertEqual(game.jumpboard(buf), "applied")
        self.assertEqual(game.jumpboard(buf), "already applied")
        for pos in (0x1100, 0x1200):
            self.assertEqual(buf[pos:pos + 4], bytes.fromhex("c5f2590d"))
            disp, = struct.unpack_from("<i", buf, pos + 4)
            self.assertEqual(0x400000 + pos + 8 + disp, 0x506010)
            put(buf, pos, game.BOARD_DT)
        self.assertEqual(buf, before)

    def test_unknown_or_ambiguous_board_does_not_patch_either_copy(self):
        for pos in (0x1200, 0x1208, 0x129f, 0x2010, 0x2020):
            with self.subTest(pos=pos):
                buf = fixture()
                put(buf, pos, struct.pack("<f", 1 / 60) if pos == 0x2020 else bytes(4))
                before = buf.copy()
                self.assertEqual(game.jumpboard(buf), "skipped")
                self.assertEqual(buf, before)

    def test_unsupported_loop_is_untouched(self):
        buf = fixture()
        before = buf.copy()
        self.assertEqual(game.adaptive_substeps(buf, game.CLOTH), "skipped")
        self.assertEqual(buf, before)

    @patch.object(game.SubstepLoop, "matches", return_value=True)
    def test_cloth_call_and_segment_extent_are_idempotent(self, _):
        buf = fixture()
        self.assertEqual(game.adaptive_substeps(buf, game.CLOTH), "applied")
        after = buf.copy()
        self.assertEqual(game.adaptive_substeps(buf, game.CLOTH), "already applied")
        self.assertEqual(buf, after)
        self.assertEqual(buf[0x140a], 0xe8)
        disp, = struct.unpack_from("<i", buf, 0x140b)
        self.assertEqual(0x140f + disp, 0x1c00)
        self.assertEqual(buf[0x1400 + 78:0x1400 + 80], b"\x66\x90")
        code = game.elf_segments(buf)[0]
        self.assertEqual(code.size, code.memsz)
        self.assertEqual(buf[0x1c00:code.end], game.CLOTH.helper())
        self.assertEqual(len(buf), 0x3000)

    def test_two_loops_can_share_a_segment_and_detect_a_damaged_helper(self):
        buf = fixture()
        struct.pack_into("<QQ", buf, 64 + 32, 0xf00, 0xf00)
        buf[0x1000:0x1f00] = bytes(0xf00)
        # Give each synthetic loop its own valid digest. The relative fields
        # are initially zero, as they are after normalization.
        loops = []
        for pos, loop in ((0x1000, game.CLOTH), (0x15a0, game.SOFT_BODY)):
            put(buf, pos, loop.start + loop.load)
            put(buf, pos + loop.counter, loop.clear)
            digest = hashlib.sha256(buf[pos:pos + loop.size]).hexdigest()
            loops.append(loop._replace(digest=digest))
        for loop in loops:
            self.assertEqual(game.adaptive_substeps(buf, loop), "applied")
        after = buf.copy()
        for loop in loops:
            self.assertEqual(game.adaptive_substeps(buf, loop), "already applied")
        self.assertEqual(buf, after)
        self.assertEqual(buf[0x1f00:game.elf_segments(buf)[0].end],
                         game.CLOTH.helper() + game.SOFT_BODY.helper())
        buf[0x1f00] ^= 1
        self.assertEqual(game.adaptive_substeps(buf, loops[0]), "skipped")
        self.assertEqual(game.adaptive_substeps(buf, loops[1]), "already applied")

    @patch.object(game.SubstepLoop, "matches", return_value=True)
    def test_cloth_refuses_unsafe_padding_or_unrecognized_edits(self, _):
        for pos, data in (
            (0x1c00, b"x"), (64 + 40, struct.pack("<Q", 0xc01)),  # data or BSS
            (120 + 16, struct.pack("<Q", 0x401c00)),  # overlapping virtual address
            (120 + 8, struct.pack("<Q", 0x1c01)),  # overlapping file range
            (64 + 32, struct.pack("<QQ", 0xff0, 0xff0)),  # new page required
            (0x140a, b"x"), (0x1400 + 78, b"x"),
        ):
            with self.subTest(pos=pos):
                buf = fixture()
                put(buf, pos, data)
                before = buf.copy()
                self.assertEqual(game.adaptive_substeps(buf, game.CLOTH), "skipped")
                self.assertEqual(buf, before)

    @unittest.skipUnless(platform.system() == "Linux" and platform.machine() == "x86_64"
                         and shutil.which("cc"), "native helper test needs Linux x86-64 and cc")
    def test_native_divisor_and_initial_index(self):
        for loop, offset, index in ((game.CLOTH, "0x7c0", "%esi"), (game.SOFT_BODY, "0x280", "%r14d")):
            with self.subTest(index=index):
                self.run_native_helper(loop, offset, index)

    def run_native_helper(self, loop, offset, index):
        # Invoke the actual helper with the register and stack inputs used by
        # each solver. Check both return values, including a slow-to-fast change.
        code = ",".join(map(str, loop.helper()))
        source = r"""
            extern float steps(int n, float *dt, int *index);
            __asm__(".text\nsteps:\n"
                    "push %r14\npush %rbx\npush %rbp\nlea DT_OFFSET(%rsi),%rbp\nmov %edi,%eax\n"
                    "call 1f\nmov INDEX_REG,(%rdx)\npop %rbp\npop %rbx\npop %r14\nret\n"
                    "1: .byte HELPER_BYTES\n");
            int main(void) {
                if (!__builtin_cpu_supports("avx")) return 77;
                const int fps[] = {30, 45, 60, 90, 112, 144, 15, 60};
                for (int n = 1; n <= 24; ++n) {
                    for (int i = 0; i < 8; ++i) {
                        _Alignas(16) float dt[4] = {1.0f / fps[i]};
                        int index;
                        int m = (60 * n + fps[i] - 1) / fps[i];
                        if (m < n) m = n;
                        if (m > 3 * n) m = 3 * n;
                        if (steps(n, dt, &index) != m || index != n - m) return 1;
                    }
                }
            }
        """.replace("HELPER_BYTES", code).replace("DT_OFFSET", offset).replace("INDEX_REG", index)
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "steps"
            subprocess.run(["cc", "-x", "c", "-", "-o", exe], input=source, text=True, check=True)
            result = subprocess.run([exe])
            if result.returncode == 77:
                self.skipTest("AVX unavailable")
            self.assertEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
