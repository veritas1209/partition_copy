"""Windows 저장소 조회와 네이티브 디스크 I/O. 실제 변경은 GUI 최종 확인 후에만 호출된다."""

import base64
import ctypes
from ctypes import wintypes
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

from .engine import (Reporter, check_cancel, copy_bytes, copy_manifest, read_gpt,
                     relocate_gpt, scan_files, verify_manifest_unchanged, write_all)
from .models import CopyError, Disk, Partition, MIB, allocate_partitions, validate_pair

SCRIPT = Path(__file__).with_name("storage.ps1")


def is_admin():
    return os.name == "nt" and bool(ctypes.windll.shell32.IsUserAnAdmin())


def powershell(body, timeout=60):
    if os.name != "nt":
        raise CopyError("실제 디스크 작업은 Windows에서만 지원합니다. --demo로 실행할 수 있습니다.")
    script = SCRIPT.read_text(encoding="utf-8") + "\ntry {\n" + body + "\n} catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }"
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    exe = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe")
    env = os.environ.copy()
    env["PARTITION_COPY_APP_DRIVE"] = Path(__file__).drive.upper()
    try:
        result = subprocess.run([exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                                capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=env)
    except subprocess.TimeoutExpired as exc:
        raise CopyError("Windows 디스크 명령의 제한 시간을 초과했습니다. 작업이 중단되었으며 대상 상태를 확인해야 합니다.") from exc
    except OSError as exc:
        raise CopyError(f"PowerShell을 실행할 수 없습니다: {exc}") from exc
    if result.returncode:
        raise CopyError("Windows 저장소 명령 실패:\n" + (result.stderr.strip() or result.stdout.strip())[-3500:])
    return result.stdout.lstrip("\ufeff").strip()


def ps_value(value):
    payload = base64.b64encode(json.dumps(value, ensure_ascii=True).encode("utf-8")).decode("ascii")
    return f"([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{payload}')) | ConvertFrom-Json)"


def disk_identity(disk):
    return dict(number=disk.number, path=disk.path, serial=disk.serial, size=disk.size, sector_size=disk.sector_size)


class WindowsBackend:
    demo = False

    def discover(self):
        rows = json.loads(powershell("Get-CopyDisks"))
        if isinstance(rows, dict):
            rows = [rows]
        disks = []
        for row in rows or []:
            row["partitions"] = tuple(Partition(**{**p, "access_paths": tuple(p.get("access_paths") or [])})
                                      for p in row.get("partitions") or [])
            disks.append(Disk(**row))
        return [d for d in disks if d.eligible]

    def revalidate(self, source, target, mode, check_layout=True):
        current = {d.number: d for d in self.discover()}
        for old in (source, target):
            fresh = current.get(old.number)
            if fresh is None or old.fingerprint != fresh.fingerprint:
                raise CopyError("장치가 분리되었거나 디스크 번호가 바뀌었습니다. 다시 선택해 주세요.")
            if check_layout and [(p.offset, p.size) for p in old.partitions] != [(p.offset, p.size) for p in fresh.partitions]:
                raise CopyError("선택 후 파티션 구성이 변경되었습니다. 새로고침해 주세요.")
        validate_pair(current[source.number], current[target.number], mode)

    def run(self, source, target, mode, verify, cancel, emit):
        if not is_admin():
            raise CopyError("실제 디스크 복사는 관리자 권한이 필요합니다. '관리자 권한 재실행'을 눌러 주세요.")
        validate_pair(source, target, mode)
        self.revalidate(source, target, mode)
        check_cancel(cancel)
        if mode == "sector":
            self._sector(source, target, verify, cancel, emit)
        else:
            self._files(source, target, verify, cancel, emit)

    def _sector(self, source, target, verify, cancel, emit):
        emit("log", "모든 원본/대상 볼륨을 잠급니다. 열려 있는 파일이 있으면 작업을 중단합니다.")
        with ExitStack() as stack:
            for disk in (source, target):
                paths = set()
                for p in disk.partitions:
                    paths.update(a.rstrip("\\") for a in p.access_paths if a.startswith("\\\\?\\Volume{"))
                    if p.volume_path:
                        paths.add(p.volume_path.rstrip("\\"))
                    elif p.root:
                        paths.add("\\\\.\\" + p.root[:2])
                for path in sorted(paths):
                    stack.enter_context(VolumeLock(path))
            src = stack.enter_context(NativeDisk(source.number))
            dst = stack.enter_context(NativeDisk(target.number, writable=True))
            if source.style == "GPT":
                read_gpt(src, source.sector_size, source.size)
            self.revalidate(source, target, "sector")
            check_cancel(cancel)
            emit("log", f"섹터 복제 시작: 디스크 {source.number} → 디스크 {target.number}")
            # 더 큰 대상에 남아 있는 이전 GPT 백업 헤더를 제거한다.
            if target.size > source.size:
                tail = min(MIB, target.size - source.size)
                tail -= tail % target.sector_size
                if tail:
                    dst.seek(target.size - tail)
                    write_all(dst, b"\0" * tail)
            copy_bytes(src, dst, source.size, cancel, emit, verify)
            if source.style == "GPT" and target.size > source.size:
                check_cancel(cancel)
                emit("log", "큰 대상 디스크의 끝으로 GPT 백업 헤더를 이동합니다. 파티션 크기는 유지됩니다.")
                relocate_gpt(dst, source.sector_size, source.size, target.size)
            dst.flush()
        # 같은 GUID/MBR 서명 복제에 따른 Windows 충돌을 숨기지 않는다.
        emit("log", "복제 완료. 두 디스크의 ID가 같으므로 원본을 분리한 뒤 대상을 다시 연결하세요.")
        emit("log", "부팅 가능 여부는 원본 구성과 PC 펌웨어에 따라 달라집니다. 추가 용량은 미할당 상태입니다.")

    def _files(self, source, target, verify, cancel, emit):
        emit("log", "대상을 변경하기 전에 모든 원본 파일을 검사합니다.")
        manifests = [scan_files(p.volume_path or p.root, cancel, emit) for p in source.partitions]
        parts = tuple(Partition(**{**p.__dict__, "used": max(p.used, m.size)})
                      for p, m in zip(source.partitions, manifests))
        sizes = allocate_partitions(parts, target.size)
        self.revalidate(source, target, "files")
        check_cancel(cancel)
        emit("log", "대상 파티션을 지우고 원본과 같은 MBR/GPT 형식으로 생성합니다.")
        plan = [{"size": size, "filesystem": p.filesystem.upper(), "label": p.label}
                for p, size in zip(parts, sizes)]
        body = f"""
$srcExpected = {ps_value(disk_identity(source))}
$dstExpected = {ps_value(disk_identity(target))}
$plan = @({ps_value(plan)})
$null = Assert-CopyDisk $srcExpected $false
$d = Assert-CopyDisk $dstExpected $true
$d | Clear-Disk -RemoveData -RemoveOEM -Confirm:$false -ErrorAction Stop
$null = Initialize-Disk -Number $dstExpected.number -PartitionStyle {source.style} -ErrorAction Stop
$created = @(foreach ($item in $plan) {{
    $null = Assert-CopyDisk $srcExpected $false
    $null = Assert-CopyDisk $dstExpected $true
    $p = New-Partition -DiskNumber $dstExpected.number -Size ([long]$item.size) -AssignDriveLetter -ErrorAction Stop
    $v = $p | Format-Volume -FileSystem $item.filesystem -NewFileSystemLabel ([string]$item.label) -Force -Confirm:$false -ErrorAction Stop
    [pscustomobject]@{{ root = ([string]$p.DriveLetter + ':\\'); number = [int]$p.PartitionNumber; volume_path = [string]$v.Path }}
}})
ConvertTo-Json -InputObject $created -Compress
"""
        destinations = json.loads(powershell(body, timeout=600))
        if len(destinations) != len(manifests):
            raise CopyError("생성된 대상 파티션 수가 일치하지 않습니다.")
        check_cancel(cancel)
        self.revalidate(source, target, "files", check_layout=False)
        report = Reporter(emit, sum(m.size for m in manifests), "파일 복사 및 검증 중" if verify else "파일 복사 중")
        for manifest, dest in zip(manifests, destinations):
            # 드라이브 문자가 다른 장치로 바뀌었으면 쓰기 전에 중단한다.
            def guard(dest=dest, manifest=manifest):
                native = NativeDisk.volume_disk_number(dest["volume_path"] or dest["root"])
                if native != target.number:
                    raise CopyError("대상 드라이브의 디스크 번호가 변경되었습니다.")
                if NativeDisk.volume_disk_number(str(manifest.root)) != source.number:
                    raise CopyError("원본 드라이브의 디스크 번호가 변경되었습니다.")
            copy_manifest(manifest, dest["volume_path"] or dest["root"], cancel, emit, report, verify, guard)
            verify_manifest_unchanged(manifest, cancel, emit)
        report.advance(0, True)
        emit("log", "데이터 파티션 재생성과 파일 복사가 완료되었습니다.")


if os.name == "nt":
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                      ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    kernel.DeviceIoControl.restype = wintypes.BOOL
    kernel.SetFilePointerEx.argtypes = [wintypes.HANDLE, ctypes.c_longlong, ctypes.POINTER(ctypes.c_longlong), wintypes.DWORD]
    kernel.SetFilePointerEx.restype = wintypes.BOOL
    for name in ("ReadFile", "WriteFile"):
        getattr(kernel, name).argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        getattr(kernel, name).restype = wintypes.BOOL
    kernel.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    kernel.FlushFileBuffers.restype = wintypes.BOOL


def wincheck(ok, action):
    if not ok:
        raise CopyError(f"{action}: {ctypes.WinError(ctypes.get_last_error())}")


class NativeDisk:
    def __init__(self, number=None, writable=False, path=None):
        if os.name != "nt":
            raise CopyError("Windows 전용 기능입니다.")
        self.path = path or rf"\\.\PhysicalDrive{int(number)}"
        access = 0x80000000 | (0x40000000 if writable else 0)
        self.handle = kernel.CreateFileW(self.path, access, 3, None, 3, 0, None)
        if self.handle == ctypes.c_void_p(-1).value:
            raise CopyError(f"장치 열기 실패 ({self.path}): {ctypes.WinError(ctypes.get_last_error())}")
        self.writable = writable

    def __enter__(self):
        return self

    def __exit__(self, *_):
        kernel.CloseHandle(self.handle)

    def control(self, code, output=None):
        returned = wintypes.DWORD()
        wincheck(kernel.DeviceIoControl(self.handle, code, None, 0, output,
                                       ctypes.sizeof(output) if output is not None else 0,
                                       ctypes.byref(returned), None), "장치 제어 실패")
        return returned.value

    def seek(self, offset):
        wincheck(kernel.SetFilePointerEx(self.handle, offset, None, 0), "장치 위치 이동 실패")

    def read(self, length):
        buffer = ctypes.create_string_buffer(length)
        count = wintypes.DWORD()
        wincheck(kernel.ReadFile(self.handle, buffer, length, ctypes.byref(count), None), "장치 읽기 실패")
        return buffer.raw[:count.value]

    def write(self, data):
        buffer = ctypes.create_string_buffer(bytes(data))
        count = wintypes.DWORD()
        wincheck(kernel.WriteFile(self.handle, buffer, len(data), ctypes.byref(count), None), "장치 쓰기 실패")
        return count.value

    def flush(self):
        if self.writable:
            wincheck(kernel.FlushFileBuffers(self.handle), "장치 기록 확정 실패")

    @staticmethod
    def volume_disk_number(root):
        # IOCTL_STORAGE_GET_DEVICE_NUMBER: STORAGE_DEVICE_NUMBER의 두 번째 DWORD.
        path = root.rstrip("\\") if root.startswith("\\\\?\\Volume{") else "\\\\.\\" + root[:2]
        with NativeDisk(path=path) as volume:
            output = ctypes.create_string_buffer(12)
            volume.control(0x002D1080, output)
            return struct_unpack_disk(output.raw)


def struct_unpack_disk(data):
    import struct
    return struct.unpack_from("<I", data, 4)[0]


class VolumeLock(NativeDisk):
    def __init__(self, path):
        super().__init__(path=path, writable=True)
        try:
            self.control(0x00090018)  # FSCTL_LOCK_VOLUME
            self.control(0x00090020)  # FSCTL_DISMOUNT_VOLUME
        except Exception:
            kernel.CloseHandle(self.handle)
            raise CopyError(f"볼륨 잠금 실패: {path}\n탐색기와 이 장치를 사용하는 프로그램을 모두 닫아 주세요.")

    def __exit__(self, *_):
        try:
            self.control(0x0009001C)  # FSCTL_UNLOCK_VOLUME
        finally:
            super().__exit__()


def relaunch_as_admin(demo=False):
    if os.name != "nt":
        raise CopyError("Windows 전용 기능입니다.")
    args = [str(Path(__file__).resolve().parents[1] / "main.py")]
    if demo:
        args.append("--demo")
    shell = ctypes.windll.shell32.ShellExecuteW
    shell.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                      wintypes.LPCWSTR, ctypes.c_int]
    shell.restype = ctypes.c_ssize_t
    result = shell(None, "runas", sys.executable, subprocess.list2cmdline(args), str(Path(args[0]).parent), 1)
    if result <= 32:
        raise CopyError("관리자 권한 실행이 취소되었거나 실패했습니다.")
