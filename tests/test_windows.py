"""Windows Storage 연결은 조회/가짜 장치로 검사한다. 실제 포맷은 실행하지 않는다."""

import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from partition_copy.models import BASIC_DATA, GIB, MIB, Disk, Partition
from partition_copy.windows import WindowsBackend, powershell, ps_value


class StorageFlowTests(unittest.TestCase):
    def test_smart_flow_generates_script_and_copies_to_created_volume(self):
        with tempfile.TemporaryDirectory() as folder:
            # GitHub Windows의 RUNNER~1 같은 8.3 임시 경로를 실제 경로로 통일한다.
            base = Path(folder).resolve()
            src, dst = base / "source", base / "destination"
            src.mkdir()
            dst.mkdir()
            (src / "한글.txt").write_text("내용\n", encoding="utf-8")
            p = Partition(1, GIB, filesystem="NTFS", label="'; dangerous label", root=str(src),
                          volume_path=str(src), used=MIB, kind=BASIC_DATA)
            source = Disk(1, "source", 2 * GIB, "GPT", "source-serial", "source-path", partitions=(p,))
            target = Disk(2, "target", 3 * GIB, "RAW", "target-serial", "target-path")
            backend = WindowsBackend()
            self.script = ""
            def fake_ps(body, **_):
                self.script = body
                return json.dumps([{"root": "Z:\\", "volume_path": str(dst), "number": 1}])
            def device_number(root):
                return 1 if Path(root) == src else 2
            with patch.object(backend, "revalidate"), patch("partition_copy.windows.powershell", side_effect=fake_ps), patch(
                    "partition_copy.windows.NativeDisk.volume_disk_number", side_effect=device_number):
                backend._files(source, target, True, threading.Event(), lambda *_: None)
            self.assertEqual((dst / "한글.txt").read_text(encoding="utf-8"), "내용\n")
            self.assertIn("Assert-CopyDisk", self.script)
            self.assertNotIn("dangerous label", self.script)
            if os.name == "nt":
                # 생성된 포맷 스크립트는 구문만 분석하고 실행하지 않는다.
                parse = f"""
$tokens = $null
$parseErrors = $null
$text = {ps_value(self.script)}
$null = [System.Management.Automation.Language.Parser]::ParseInput($text, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count) {{ throw ($parseErrors | Out-String) }}
'parse-ok'
"""
                self.assertEqual(powershell(parse), "parse-ok")

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell 테스트")
    def test_powershell_discovery_with_mock_devices(self):
        # 같은 이름의 함수로 외부 명령을 대체해 실제 디스크 조회도 하지 않는다.
        script = r"""
function Get-CimInstance { [pscustomobject]@{ Name = 'C:\pagefile.sys' } }
function Get-Disk {
  [pscustomobject]@{
    Number=4; FriendlyName='Fake USB'; Size=17179869184; PartitionStyle='GPT'
    SerialNumber='serial-4'; Path='fake-device-4'; BusType='USB'; LogicalSectorSize=512
    IsBoot=$false; IsSystem=$false; IsReadOnly=$false; IsOffline=$false
  }
}
function Get-Partition {
  [pscustomobject]@{
    PartitionNumber=1; Size=16000000000; Offset=1048576; DriveLetter='E'
    GptType='{ebd0a0a2-b9e5-4433-87c0-68b6b72699c7}'
    IsBoot=$false; IsSystem=$false; AccessPaths=@('E:\', '\\?\Volume{fake}\')
  }
}
function Get-Volume {
  process { [pscustomobject]@{ FileSystemType='NTFS'; FileSystemLabel='DATA'; Path='\\?\Volume{fake}\'; Size=16000000000; SizeRemaining=15000000000 } }
}
Get-CopyDisks
"""
        rows = json.loads(powershell(script))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["number"], 4)
        self.assertEqual(rows[0]["partitions"][0]["filesystem"], "NTFS")
        self.assertEqual(rows[0]["partitions"][0]["used"], 1_000_000_000)
        self.assertFalse(rows[0]["partitions"][0]["protected"])

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell 테스트")
    def test_powershell_safety_rejects_system_disk_without_modification(self):
        script = """
function Get-Disk {
  [pscustomobject]@{ Number=0; IsSystem=$true; IsBoot=$true; IsOffline=$false; BusType='USB' }
}
$expected = [pscustomobject]@{number=0;path='fake';serial='fake';size=100;sector_size=512}
try { $null = Assert-CopyDisk $expected $true; throw 'expected-rejection-missing' }
catch { if ($_.Exception.Message -eq 'expected-rejection-missing') { throw }; 'blocked' }
"""
        self.assertEqual(powershell(script), "blocked")


if __name__ == "__main__":
    unittest.main()
