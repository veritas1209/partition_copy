"""파일/이미지에서도 시험 가능한 복사 엔진. Windows API 의존성은 별도 모듈에 둔다."""

import hashlib
import math
import os
from pathlib import Path
import shutil
import stat
import struct
import threading
import time
import zlib
from dataclasses import dataclass

from .models import Cancelled, CopyError, MIB

CHUNK = 4 * MIB
SKIP_ROOT = {"system volume information", "$recycle.bin"}


def check_cancel(cancel: threading.Event):
    if cancel.is_set():
        raise Cancelled("작업을 중지했습니다. 대상에는 일부 데이터만 남아 있을 수 있습니다.")


class Reporter:
    def __init__(self, emit, total, phase="복사 중"):
        self.emit, self.total, self.phase = emit, total, phase
        self.done = 0
        self.started = self.last = time.monotonic()

    def advance(self, count, force=False):
        self.done += count
        now = time.monotonic()
        if force or now - self.last >= 0.12:
            elapsed = max(now - self.started, 0.001)
            speed = self.done / elapsed
            self.emit("progress", {"done": self.done, "total": self.total,
                                   "speed": speed, "eta": max(0, self.total - self.done) / speed if speed else None,
                                   "phase": self.phase})
            self.last = now


def write_all(stream, data):
    view = memoryview(data)
    while view:
        written = stream.write(view)
        if not written:
            raise CopyError("대상 장치에 데이터를 기록하지 못했습니다.")
        view = view[written:]


def copy_bytes(source, target, size, cancel, emit, verify=True):
    """정해진 바이트만 복사하고 선택적으로 대상 전체를 SHA-256으로 다시 읽는다."""
    source.seek(0)
    target.seek(0)
    report = Reporter(emit, size)
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        check_cancel(cancel)
        block = source.read(min(CHUNK, remaining))
        if not block:
            raise CopyError("원본 장치에서 예상보다 일찍 데이터가 끝났습니다.")
        write_all(target, block)
        digest.update(block)
        remaining -= len(block)
        report.advance(len(block))
    target.flush()
    report.advance(0, True)
    if verify:
        emit("log", "대상 데이터를 다시 읽어 SHA-256을 검증합니다.")
        target.seek(0)
        check = hashlib.sha256()
        report = Reporter(emit, size, "검증 중")
        remaining = size
        while remaining:
            check_cancel(cancel)
            block = target.read(min(CHUNK, remaining))
            if not block:
                raise CopyError("검증 중 대상 데이터를 읽지 못했습니다.")
            check.update(block)
            remaining -= len(block)
            report.advance(len(block))
        if digest.digest() != check.digest():
            raise CopyError("SHA-256이 일치하지 않습니다. 대상 장치를 사용하지 마세요.")
        report.advance(0, True)
        emit("log", "SHA-256 일치: 복사된 모든 섹터가 원본과 같습니다.")


def gpt_header(data, sector):
    if len(data) != sector or data[:8] != b"EFI PART":
        raise CopyError("유효한 GPT 헤더를 찾지 못했습니다.")
    size = struct.unpack_from("<I", data, 12)[0]
    if not 92 <= size <= sector:
        raise CopyError("GPT 헤더 크기가 잘못되었습니다.")
    expected = struct.unpack_from("<I", data, 16)[0]
    temp = bytearray(data[:size])
    struct.pack_into("<I", temp, 16, 0)
    if zlib.crc32(temp) & 0xFFFFFFFF != expected:
        raise CopyError("GPT 헤더 CRC가 손상되었습니다. 원본을 먼저 점검해 주세요.")
    return size


def read_gpt(stream, sector, source_size):
    stream.seek(0)
    mbr = stream.read(sector)
    if (len(mbr) != sector or mbr[510:512] != b"\x55\xaa" or
            [mbr[446 + i * 16 + 4] for i in range(4)] != [0xEE, 0, 0, 0]):
        raise CopyError("표준 보호 MBR이 필요합니다. 하이브리드 GPT는 지원하지 않습니다.")
    stream.seek(sector)
    header = bytearray(stream.read(sector))
    gpt_header(header, sector)
    current, backup, first, last = struct.unpack_from("<QQQQ", header, 24)
    table_lba, count, entry_size, crc = struct.unpack_from("<QIII", header, 72)
    if current != 1 or backup >= source_size // sector or first > last or last >= backup:
        raise CopyError("GPT 위치 정보가 유효하지 않습니다.")
    length = count * entry_size
    if not count or entry_size < 128 or entry_size % 128 or length > 16 * MIB:
        raise CopyError("지원하지 않는 GPT 파티션 테이블입니다.")
    if table_lba < 2 or (table_lba * sector + length) > first * sector:
        raise CopyError("GPT 파티션 테이블 위치가 잘못되었습니다.")
    stream.seek(table_lba * sector)
    table = stream.read(length)
    if len(table) != length or zlib.crc32(table) & 0xFFFFFFFF != crc:
        raise CopyError("GPT 파티션 테이블 CRC가 일치하지 않습니다.")
    for index in range(count):
        entry = table[index * entry_size:(index + 1) * entry_size]
        if entry[:16] != b"\0" * 16:
            start, end = struct.unpack_from("<QQ", entry, 32)
            if start < first or start > end or end > last:
                raise CopyError("GPT 파티션 범위가 디스크 영역을 벗어납니다.")
    stream.seek(backup * sector)
    backup_header = stream.read(sector)
    gpt_header(backup_header, sector)
    if (struct.unpack_from("<QQ", backup_header, 24) != (backup, 1) or
            backup_header[40:72] != header[40:72] or
            backup_header[80:92] != header[80:92]):
        raise CopyError("주 GPT와 보조 GPT 정보가 다릅니다.")
    backup_table = struct.unpack_from("<Q", backup_header, 72)[0]
    if backup_table <= last or backup_table * sector + length > backup * sector:
        raise CopyError("보조 GPT 테이블 위치가 유효하지 않습니다.")
    stream.seek(backup_table * sector)
    if stream.read(length) != table:
        raise CopyError("주 GPT와 보조 GPT 파티션 테이블이 다릅니다.")
    return header, table


def relocate_gpt(stream, sector, source_size, target_size):
    """큰 대상의 끝으로 보조 GPT를 이동. 파티션 크기/고유 ID는 유지한다."""
    if target_size == source_size:
        return
    header, table = read_gpt(stream, sector, source_size)
    header_size = gpt_header(header, sector)
    end_lba = target_size // sector - 1
    table_sectors = math.ceil(len(table) / sector)
    last_usable = end_lba - table_sectors - 1
    struct.pack_into("<Q", header, 32, end_lba)
    struct.pack_into("<Q", header, 48, last_usable)

    def checksum(h):
        struct.pack_into("<I", h, 16, 0)
        struct.pack_into("<I", h, 16, zlib.crc32(h[:header_size]) & 0xFFFFFFFF)

    checksum(header)
    backup = bytearray(header)
    struct.pack_into("<QQ", backup, 24, end_lba, 1)
    struct.pack_into("<Q", backup, 72, end_lba - table_sectors)
    checksum(backup)
    stream.seek(0)
    mbr = bytearray(stream.read(sector))
    if len(mbr) != sector or mbr[510:512] != b"\x55\xaa" or mbr[450] != 0xEE:
        raise CopyError("보호 MBR을 확인하지 못했습니다.")
    struct.pack_into("<I", mbr, 458, min(end_lba, 0xFFFFFFFF))
    writes = [(0, mbr), (sector, header),
              ((end_lba - table_sectors) * sector, table.ljust(table_sectors * sector, b"\0")),
              (end_lba * sector, backup)]
    for offset, data in writes:
        stream.seek(offset)
        write_all(stream, data)
    stream.flush()
    # 변경된 GPT 메타데이터도 즉시 재검증한다.
    for offset, expected in writes:
        stream.seek(offset)
        if stream.read(len(expected)) != expected:
            raise CopyError("GPT 메타데이터 기록 후 검증에 실패했습니다.")
    read_gpt(stream, sector, target_size)


@dataclass(frozen=True)
class FileEntry:
    relative: Path
    size: int
    mtime_ns: int


@dataclass
class Manifest:
    root: Path
    directories: list[Path]
    files: list[FileEntry]

    @property
    def size(self):
        return sum(f.size for f in self.files)


def is_reparse(path: Path):
    attrs = getattr(path.lstat(), "st_file_attributes", 0)
    return path.is_symlink() or bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def scan_files(root, cancel, emit):
    root = Path(root).resolve(strict=True)
    directories, files = [], []
    pending = [root]
    while pending:
        check_cancel(cancel)
        folder = pending.pop()
        with os.scandir(folder) as entries:
            for entry in sorted(entries, key=lambda item: item.name.casefold()):
                check_cancel(cancel)
                path = Path(entry.path)
                if folder == root and entry.name.casefold() in SKIP_ROOT:
                    emit("log", f"Windows 관리 폴더 제외: {entry.name}")
                    continue
                if is_reparse(path):
                    raise CopyError(f"링크/재분석 지점은 파일 복사에서 지원하지 않습니다: {path}")
                if entry.is_dir(follow_symlinks=False):
                    directories.append(path.relative_to(root))
                    pending.append(path)
                elif entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    # 권한 오류는 대상 포맷 전 스캔 단계에서 발견한다.
                    with path.open("rb") as probe:
                        probe.read(1)
                    files.append(FileEntry(path.relative_to(root), info.st_size, info.st_mtime_ns))
                else:
                    raise CopyError(f"일반 파일이 아닌 항목입니다: {path}")
        emit("scan", len(files))
    return Manifest(root, directories, files)


def copy_manifest(manifest, destination, cancel, emit, report, verify=True, guard=None):
    destination = Path(destination).resolve(strict=True)
    if destination == manifest.root or destination.is_relative_to(manifest.root) or manifest.root.is_relative_to(destination):
        raise CopyError("원본과 대상 경로가 겹칩니다.")
    if guard:
        guard()
    for relative in manifest.directories:
        check_cancel(cancel)
        path = destination
        for component in relative.parts:
            path = path / component
            if path.exists() and is_reparse(path):
                raise CopyError(f"대상에 링크/재분석 지점이 생겼습니다: {path}")
        (destination / relative).mkdir(parents=True, exist_ok=True)
    for item in manifest.files:
        check_cancel(cancel)
        if guard:
            guard()
        src, dst = manifest.root / item.relative, destination / item.relative
        path = destination
        for component in item.relative.parts:
            path = path / component
            if path.exists() and is_reparse(path):
                raise CopyError(f"대상에 링크/재분석 지점이 생겼습니다: {path}")
        # 스캔 뒤 링크로 바뀐 디렉터리를 따라가지 않는다.
        for path in (src, *list(src.parents)[:len(item.relative.parts) - 1]):
            if is_reparse(path):
                raise CopyError(f"스캔 후 링크가 생겼습니다: {path}")
        before = src.stat()
        if (before.st_size, before.st_mtime_ns) != (item.size, item.mtime_ns):
            raise CopyError(f"스캔 후 원본이 변경되었습니다: {item.relative}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        emit("log", f"파일 복사: {item.relative}")
        digest = hashlib.sha256()
        with src.open("rb") as source, dst.open("xb") as target:
            count = 0
            while True:
                check_cancel(cancel)
                block = source.read(CHUNK)
                if not block:
                    break
                write_all(target, block)
                digest.update(block)
                count += len(block)
                report.advance(len(block))
            target.flush()
            os.fsync(target.fileno())
        after = src.stat()
        if count != item.size or (after.st_size, after.st_mtime_ns) != (item.size, item.mtime_ns):
            raise CopyError(f"복사 중 원본 파일이 변경되었습니다: {item.relative}")
        if verify:
            check = hashlib.sha256()
            with dst.open("rb") as target:
                while block := target.read(CHUNK):
                    check_cancel(cancel)
                    check.update(block)
            if check.digest() != digest.digest():
                raise CopyError(f"SHA-256 불일치: {item.relative}")
        shutil.copystat(src, dst)
    for relative in reversed(manifest.directories):
        shutil.copystat(manifest.root / relative, destination / relative)


def verify_manifest_unchanged(manifest, cancel, emit):
    current = scan_files(manifest.root, cancel, emit)
    old = {(str(f.relative), f.size, f.mtime_ns) for f in manifest.files}
    new = {(str(f.relative), f.size, f.mtime_ns) for f in current.files}
    if old != new or set(current.directories) != set(manifest.directories):
        raise CopyError("파일 복사 도중 원본 내용이 변경되었습니다. 원본을 사용하는 프로그램을 닫고 다시 시도해 주세요.")
