from dataclasses import replace
import threading
import unittest
from unittest.mock import patch

from partition_copy.models import (BASIC_DATA, CopyError, Disk, GIB, MIB, Partition,
                                    allocate_partitions, validate_pair)
from partition_copy.windows import WindowsBackend, ps_value


def sample(number=1, **kwargs):
    p = Partition(1, 8 * GIB, filesystem="NTFS", root="E:\\", used=GIB, kind=BASIC_DATA)
    disk = Disk(number, "USB", 16 * GIB, "GPT", f"serial-{number}", f"device-{number}", partitions=(p,))
    return replace(disk, **kwargs)


class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.src, self.dst = sample(1), sample(2)

    def test_system_internal_offline_and_pagefile_disks_rejected(self):
        cases = [replace(self.dst, system=True), replace(self.dst, bus="NVMe"),
                 replace(self.dst, offline=True), replace(self.dst, partitions=(replace(self.dst.partitions[0], protected=True),))]
        for disk in cases:
            with self.subTest(disk=disk), self.assertRaises(CopyError):
                validate_pair(self.src, disk, "sector")

    def test_same_disk_readonly_missing_identity_and_smaller_target(self):
        cases = [self.src, replace(self.dst, readonly=True), replace(self.dst, path=""), replace(self.dst, size=GIB)]
        for disk in cases:
            with self.subTest(disk=disk), self.assertRaises(CopyError):
                validate_pair(self.src, disk, "sector")

    def test_incompatible_sector_size_rejected(self):
        with self.assertRaises(CopyError):
            validate_pair(self.src, replace(self.dst, sector_size=4096), "sector")

    def test_efi_and_unmounted_volumes_rejected_for_file_copy(self):
        p = self.src.partitions[0]
        for part in [replace(p, kind="c12a7328-f81f-11d2-ba4b-00a0c93ec93b"), replace(p, root=""), replace(p, filesystem="RAW")]:
            with self.subTest(part=part), self.assertRaises(CopyError):
                validate_pair(replace(self.src, partitions=(part,)), self.dst, "files")

    def test_allocation_can_shrink_two_data_partitions(self):
        parts = (Partition(1, 8 * GIB, filesystem="NTFS", used=GIB),
                 Partition(2, 8 * GIB, filesystem="exFAT", used=2 * GIB))
        result = allocate_partitions(parts, 5 * GIB)
        self.assertEqual(len(result), 2)
        self.assertLessEqual(sum(result), 5 * GIB - 64 * MIB)
        for p, size in zip(parts, result):
            self.assertGreater(size, p.used * 1.15)
            self.assertEqual(size % MIB, 0)

    def test_insufficient_capacity_stops_before_format(self):
        with self.assertRaises(CopyError):
            allocate_partitions(self.src.partitions, 512 * MIB)

    def test_fat32_format_limit_leaves_unallocated_space(self):
        p = Partition(1, 64 * GIB, filesystem="FAT32", used=GIB)
        self.assertLess(allocate_partitions((p,), 64 * GIB)[0], 32 * GIB)

    def test_removed_device_rejected(self):
        backend = WindowsBackend()
        with patch.object(backend, "discover", return_value=[self.src]):
            with self.assertRaisesRegex(CopyError, "분리"):
                backend.revalidate(self.src, self.dst, "sector")

    def test_disk_number_reuse_rejected(self):
        backend = WindowsBackend()
        replaced = replace(self.dst, serial="different-serial", path="different-device")
        with patch.object(backend, "discover", return_value=[self.src, replaced]):
            with self.assertRaises(CopyError):
                backend.revalidate(self.src, self.dst, "sector")

    def test_layout_change_rejected(self):
        backend = WindowsBackend()
        changed = replace(self.dst, partitions=())
        with patch.object(backend, "discover", return_value=[self.src, changed]):
            with self.assertRaisesRegex(CopyError, "파티션"):
                backend.revalidate(self.src, self.dst, "sector")

    def test_non_admin_cannot_reach_any_write_function(self):
        backend = WindowsBackend()
        with patch("partition_copy.windows.is_admin", return_value=False), patch.object(backend, "_sector") as write:
            with self.assertRaisesRegex(CopyError, "관리자"):
                backend.run(self.src, self.dst, "sector", True, threading.Event(), lambda *_: None)
            write.assert_not_called()

    def test_powershell_arguments_encode_untrusted_labels(self):
        code = ps_value({"label": "'; Remove-Item C:\\*; ' 한글"})
        self.assertNotIn("Remove-Item", code)
        self.assertIn("FromBase64String", code)


if __name__ == "__main__":
    unittest.main()
