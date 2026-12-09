"""실제 디스크 API를 호출하지 않는 데모. 임시 이미지와 폴더로 동일 엔진을 실행한다."""

from pathlib import Path
import shutil
import tempfile

from .engine import Reporter, check_cancel, copy_bytes, copy_manifest, scan_files, verify_manifest_unchanged
from .models import CopyError, Disk, MIB, Partition, validate_pair


class DemoBackend:
    demo = True

    def __init__(self):
        self.temp = tempfile.TemporaryDirectory(prefix="partition_copy_demo_")
        self.root = Path(self.temp.name).resolve()
        self.disks = []
        for number, size, name in [(1, 32 * MIB, "연습용 원본 USB"), (2, 48 * MIB, "연습용 대상 USB")]:
            image = self.root / f"disk{number}.img"
            with image.open("wb") as stream:
                header = bytearray(512)
                header[510:512] = b"\x55\xaa"
                stream.write(header)
                stream.truncate(size)
            folder = self.root / f"files{number}"
            folder.mkdir()
            if number == 1:
                (folder / "과제 자료").mkdir()
                (folder / "빈 폴더").mkdir()
                (folder / "읽어주세요.txt").write_text("파티션 복사 데모입니다. 실제 USB에는 접근하지 않습니다.\n", encoding="utf-8")
                (folder / "과제 자료" / "sample.bin").write_bytes(bytes(range(256)) * (12 * MIB // 256))
                (folder / "과제 자료" / "메모.txt").write_text("2412010 김하진 · Python / Tkinter\n", encoding="utf-8")
                # 이미지도 단순한 0 채움 파일만 비교하지 않도록 패턴을 기록한다.
                with image.open("r+b") as stream:
                    stream.seek(MIB)
                    stream.write(bytes(range(256)) * (4 * MIB // 256))
            partition = Partition(1, size - MIB, offset=MIB, filesystem="exFAT", label="DEMO",
                                  root=str(folder), used=12 * MIB if number == 1 else 0, kind="7")
            self.disks.append(Disk(number, name, size, "MBR", f"DEMO-{number}", str(image),
                                   partitions=(partition,), demo=True))

    def discover(self):
        return list(self.disks)

    def run(self, source, target, mode, verify, cancel, emit):
        validate_pair(source, target, mode)
        # 데모 경로가 자신이 생성한 임시 디렉터리를 벗어나면 진행하지 않는다.
        for disk in (source, target):
            if not Path(disk.path).resolve().is_relative_to(self.root):
                raise CopyError("유효하지 않은 데모 경로입니다.")
        check_cancel(cancel)
        emit("log", "[데모] 임시 이미지/폴더만 사용합니다. 실제 디스크 API는 호출하지 않습니다.")
        if mode == "sector":
            with open(source.path, "rb") as src, open(target.path, "r+b") as dst:
                copy_bytes(src, dst, source.size, cancel, emit, verify)
        else:
            manifest = scan_files(source.partitions[0].root, cancel, emit)
            destination = Path(target.partitions[0].root).resolve()
            if not destination.is_relative_to(self.root) or destination == self.root:
                raise CopyError("데모 대상 경로 검사 실패")
            shutil.rmtree(destination)
            destination.mkdir()
            report = Reporter(emit, manifest.size, "파일 복사 및 검증 중" if verify else "파일 복사 중")
            copy_manifest(manifest, destination, cancel, emit, report, verify)
            verify_manifest_unchanged(manifest, cancel, emit)
            report.advance(0, True)
        emit("log", "[데모] 복사 엔진 실행이 끝났습니다. 실제 파티션 포맷/부팅 검증은 포함하지 않습니다.")

    def close(self):
        self.temp.cleanup()
