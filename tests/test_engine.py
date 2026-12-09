import io
from pathlib import Path
import struct
import tempfile
import threading
import unittest
import zlib

from partition_copy.demo import DemoBackend
from partition_copy.engine import (Reporter, copy_bytes, copy_manifest, gpt_header, read_gpt,
                                   relocate_gpt, scan_files, verify_manifest_unchanged)
from partition_copy.models import Cancelled, CopyError, MIB


def quiet(*_):
    pass


def gpt_fixture(sector=512, size=8 * MIB):
    end = size // sector - 1
    count, entry_size = 128, 128
    table = bytearray(count * entry_size)
    table[:16] = bytes.fromhex("a2a0d0ebe5b9334487c068b6b72699c7")
    table[16:32] = bytes(range(16))
    struct.pack_into("<QQ", table, 32, 2 * MIB // sector, 4 * MIB // sector - 1)
    blocks = len(table) // sector
    header = bytearray(sector)
    header[:8] = b"EFI PART"
    struct.pack_into("<IIII", header, 8, 0x10000, 92, 0, 0)
    struct.pack_into("<QQQQ", header, 24, 1, end, 2 + blocks, end - blocks - 1)
    header[56:72] = bytes(range(16))
    struct.pack_into("<QIII", header, 72, 2, count, entry_size, zlib.crc32(table) & 0xFFFFFFFF)

    def crc(h):
        struct.pack_into("<I", h, 16, 0)
        struct.pack_into("<I", h, 16, zlib.crc32(h[:92]) & 0xFFFFFFFF)

    crc(header)
    backup = bytearray(header)
    struct.pack_into("<QQ", backup, 24, end, 1)
    struct.pack_into("<Q", backup, 72, end - blocks)
    crc(backup)
    image = bytearray(size)
    image[450] = 0xEE
    struct.pack_into("<II", image, 454, 1, min(end, 0xFFFFFFFF))
    image[510:512] = b"\x55\xaa"
    image[sector:sector * 2] = header
    image[sector * 2:sector * 2 + len(table)] = table
    image[(end - blocks) * sector:(end - blocks) * sector + len(table)] = table
    image[end * sector:(end + 1) * sector] = backup
    image[2 * MIB:2 * MIB + 1024] = bytes(range(256)) * 4
    return bytes(image)


class SectorTests(unittest.TestCase):
    def setUp(self):
        self.cancel = threading.Event()

    def test_copy_and_verify_preserves_target_tail(self):
        data = bytes(range(256)) * 40001
        dst = io.BytesIO(b"x" * (len(data) + 1024))
        events = []
        copy_bytes(io.BytesIO(data), dst, len(data), self.cancel, lambda *e: events.append(e))
        self.assertEqual(dst.getvalue(), data + b"x" * 1024)
        self.assertTrue(any("SHA-256 일치" in str(e) for e in events))

    def test_partial_writes(self):
        class Partial(io.BytesIO):
            def write(self, data):
                return super().write(data[:17])
        dst = Partial()
        copy_bytes(io.BytesIO(b"abcd" * 100), dst, 400, self.cancel, quiet)
        self.assertEqual(dst.getvalue(), b"abcd" * 100)

    def test_short_source_is_error(self):
        with self.assertRaises(CopyError):
            copy_bytes(io.BytesIO(b"a"), io.BytesIO(), 10, self.cancel, quiet)

    def test_cancel_before_any_write(self):
        self.cancel.set()
        dst = io.BytesIO(b"original target")
        with self.assertRaises(Cancelled):
            copy_bytes(io.BytesIO(b"12345"), dst, 5, self.cancel, quiet)
        self.assertEqual(dst.getvalue(), b"original target")

    def test_corruption_is_detected(self):
        class Corrupt(io.BytesIO):
            def read(self, n=-1):
                data = super().read(n)
                return b"!" + data[1:] if data else data
        with self.assertRaisesRegex(CopyError, "SHA-256"):
            copy_bytes(io.BytesIO(b"abcd"), Corrupt(), 4, self.cancel, quiet)

    def test_gpt_relocation_512_and_4096(self):
        for sector in (512, 4096):
            with self.subTest(sector=sector):
                original = gpt_fixture(sector)
                dst = io.BytesIO(original + b"\0" * (4 * MIB))
                relocate_gpt(dst, sector, 8 * MIB, 12 * MIB)
                header, table = read_gpt(dst, sector, 12 * MIB)
                end = 12 * MIB // sector - 1
                self.assertEqual(struct.unpack_from("<Q", header, 32)[0], end)
                dst.seek(end * sector)
                backup = dst.read(sector)
                self.assertEqual(gpt_header(backup, sector), 92)
                self.assertEqual(struct.unpack_from("<QQ", backup, 24), (end, 1))
                dst.seek(struct.unpack_from("<Q", backup, 72)[0] * sector)
                self.assertEqual(dst.read(len(table)), table)
                self.assertEqual(dst.getvalue()[2 * MIB:3 * MIB], original[2 * MIB:3 * MIB])
                self.assertEqual(struct.unpack_from("<I", dst.getvalue(), 458)[0], end)

    def test_gpt_crc_error_before_relocation(self):
        data = bytearray(gpt_fixture())
        data[512 + 56] ^= 1
        dst = io.BytesIO(data + b"\0" * MIB)
        before = dst.getvalue()
        with self.assertRaisesRegex(CopyError, "CRC"):
            relocate_gpt(dst, 512, 8 * MIB, 9 * MIB)
        self.assertEqual(dst.getvalue(), before)

    def test_gpt_table_corruption(self):
        data = bytearray(gpt_fixture())
        data[1024] ^= 1
        with self.assertRaisesRegex(CopyError, "CRC"):
            read_gpt(io.BytesIO(data), 512, len(data))

    def test_gpt_backup_corruption_is_rejected(self):
        data = bytearray(gpt_fixture())
        data[-512 + 56] ^= 1
        with self.assertRaisesRegex(CopyError, "CRC"):
            read_gpt(io.BytesIO(data), 512, len(data))

    def test_hybrid_gpt_is_rejected_before_relocation_writes(self):
        data = bytearray(gpt_fixture())
        data[466] = 7
        dst = io.BytesIO(data + b"\0" * MIB)
        before = dst.getvalue()
        with self.assertRaisesRegex(CopyError, "하이브리드"):
            relocate_gpt(dst, 512, 8 * MIB, 9 * MIB)
        self.assertEqual(dst.getvalue(), before)


class FileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source, self.target = self.base / "source", self.base / "target"
        self.source.mkdir()
        self.target.mkdir()
        self.cancel = threading.Event()

    def scan(self):
        return scan_files(self.source, self.cancel, quiet)

    def test_unicode_empty_hidden_and_nested_files(self):
        (self.source / "빈 폴더").mkdir()
        (self.source / "자료").mkdir()
        (self.source / "자료" / "한글.txt").write_text("안녕하세요\n", encoding="utf-8")
        (self.source / ".hidden").write_bytes(b"hidden")
        (self.source / "zero.txt").touch()
        manifest = self.scan()
        copy_manifest(manifest, self.target, self.cancel, quiet, Reporter(quiet, manifest.size))
        self.assertEqual((self.target / "자료" / "한글.txt").read_text(encoding="utf-8"), "안녕하세요\n")
        self.assertTrue((self.target / "빈 폴더").is_dir())
        self.assertEqual((self.target / ".hidden").read_bytes(), b"hidden")
        self.assertEqual((self.target / "zero.txt").stat().st_size, 0)

    def test_scan_excludes_only_windows_root_metadata(self):
        (self.source / "$RECYCLE.BIN").mkdir()
        (self.source / "$RECYCLE.BIN" / "old").write_text("old")
        (self.source / "other").mkdir()
        (self.source / "other" / "$RECYCLE.BIN").write_text("keep")
        self.assertEqual([str(f.relative) for f in self.scan().files], [str(Path("other/$RECYCLE.BIN"))])

    def test_changed_source_is_rejected_before_copy(self):
        f = self.source / "file"
        f.write_text("a")
        manifest = self.scan()
        f.write_text("changed")
        with self.assertRaisesRegex(CopyError, "원본이 변경"):
            copy_manifest(manifest, self.target, self.cancel, quiet, Reporter(quiet, manifest.size))
        self.assertFalse((self.target / "file").exists())

    def test_existing_file_is_never_silently_overwritten(self):
        (self.source / "file").write_bytes(b"new")
        (self.target / "file").write_bytes(b"keep")
        manifest = self.scan()
        with self.assertRaises(FileExistsError):
            copy_manifest(manifest, self.target, self.cancel, quiet, Reporter(quiet, manifest.size))
        self.assertEqual((self.target / "file").read_bytes(), b"keep")

    def test_overlapping_paths_rejected(self):
        nested = self.source / "destination"
        nested.mkdir()
        manifest = self.scan()
        with self.assertRaises(CopyError):
            copy_manifest(manifest, nested, self.cancel, quiet, Reporter(quiet, 0))

    def test_file_added_during_copy_is_detected(self):
        manifest = self.scan()
        (self.source / "new").touch()
        with self.assertRaises(CopyError):
            verify_manifest_unchanged(manifest, self.cancel, quiet)

    def test_symbolic_links_rejected(self):
        try:
            (self.source / "link").symlink_to(self.target, target_is_directory=True)
        except OSError:
            self.skipTest("Windows 심볼릭 링크 생성 권한 없음")
        with self.assertRaisesRegex(CopyError, "링크"):
            self.scan()

    def test_destination_guard_runs_before_writing(self):
        (self.source / "file").write_text("content")
        manifest = self.scan()
        def guard():
            raise CopyError("device changed")
        with self.assertRaisesRegex(CopyError, "device changed"):
            copy_manifest(manifest, self.target, self.cancel, quiet, Reporter(quiet, manifest.size), guard=guard)
        self.assertEqual(list(self.target.iterdir()), [])


class DemoIntegrationTests(unittest.TestCase):
    def test_both_modes_use_only_owned_temporary_files(self):
        demo = DemoBackend()
        self.addCleanup(demo.close)
        source, target = demo.discover()
        demo.run(source, target, "sector", True, threading.Event(), quiet)
        with open(target.path, "rb") as stream:
            self.assertEqual(Path(source.path).read_bytes(), stream.read(source.size))
        demo.run(source, target, "files", True, threading.Event(), quiet)
        src = Path(source.partitions[0].root)
        dst = Path(target.partitions[0].root)
        for path in src.rglob("*"):
            match = dst / path.relative_to(src)
            self.assertTrue(match.exists())
            if path.is_file():
                self.assertEqual(path.read_bytes(), match.read_bytes())


if __name__ == "__main__":
    unittest.main()
