"""UI와 복사 엔진이 함께 사용하는 데이터 및 안전 검사."""

from dataclasses import dataclass, field

MIB = 1024 * 1024
GIB = 1024 * MIB
BASIC_DATA = "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"


class CopyError(Exception):
    """사용자에게 설명할 수 있는 작업 오류."""


class Cancelled(CopyError):
    pass


@dataclass(frozen=True)
class Partition:
    number: int
    size: int
    offset: int = 0
    filesystem: str = ""
    label: str = ""
    root: str = ""
    volume_path: str = ""
    used: int = 0
    kind: str = ""
    protected: bool = False
    access_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class Disk:
    number: int
    name: str
    size: int
    style: str
    serial: str
    path: str
    bus: str = "USB"
    sector_size: int = 512
    system: bool = False
    readonly: bool = False
    offline: bool = False
    partitions: tuple[Partition, ...] = field(default_factory=tuple)
    demo: bool = False

    @property
    def fingerprint(self):
        # 파티션을 재생성하면 바뀌는 GPT GUID는 장치 식별에 사용하지 않는다.
        return (self.number, self.path, self.serial, self.size, self.sector_size)

    @property
    def eligible(self):
        return (self.demo or self.bus in {"USB", "SD", "MMC"}) and not (
            self.system or self.offline or any(p.protected for p in self.partitions)
        )

    @property
    def title(self):
        letters = ", ".join(p.root.rstrip("\\/") for p in self.partitions if p.root)
        return f"디스크 {self.number} · {self.name} · {human_size(self.size)}" + (
            f"  [{letters}]" if letters and not self.demo else ""
        )


def human_size(value: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:,.1f} {unit}" if unit != "B" else f"{value:,.0f} B"
        value /= 1024
    return ""


def validate_pair(source: Disk, target: Disk, mode: str):
    if mode not in {"sector", "files"}:
        raise CopyError("알 수 없는 복사 모드입니다.")
    if source.demo != target.demo:
        raise CopyError("데모 장치와 실제 장치를 함께 사용할 수 없습니다.")
    if not source.eligible or not target.eligible:
        raise CopyError("시스템·부팅·페이지 파일 디스크 또는 오프라인 장치는 사용할 수 없습니다.")
    if source.number == target.number or source.path == target.path:
        raise CopyError("원본과 대상은 서로 다른 디스크여야 합니다.")
    if not source.path or not target.path:
        raise CopyError("장치 경로를 확인할 수 없어 안전하게 진행할 수 없습니다.")
    if target.readonly:
        raise CopyError("대상 디스크의 쓰기 방지를 먼저 해제해 주세요.")
    if source.size <= 0 or target.size <= 0:
        raise CopyError("디스크 용량을 확인할 수 없습니다.")
    if mode == "sector":
        if target.size < source.size:
            raise CopyError("섹터 복제는 대상 디스크가 원본 이상 크기여야 합니다.")
        if source.sector_size != target.sector_size:
            raise CopyError("섹터 복제는 두 디스크의 논리 섹터 크기가 같아야 합니다.")
        if source.style not in {"GPT", "MBR"}:
            raise CopyError("MBR 또는 GPT로 초기화된 원본이 필요합니다.")
    elif not source.demo:
        validate_smart_source(source)


def validate_smart_source(source: Disk):
    if source.style not in {"MBR", "GPT"} or not source.partitions:
        raise CopyError("파일 복사에는 MBR/GPT 데이터 파티션이 필요합니다.")
    if source.style == "MBR" and len(source.partitions) > 4:
        raise CopyError("확장/논리 MBR 파티션은 섹터 복제를 사용해 주세요.")
    for p in source.partitions:
        if p.filesystem.upper() not in {"NTFS", "EXFAT", "FAT32"} or not p.root:
            raise CopyError(f"파티션 {p.number}: 마운트된 NTFS/exFAT/FAT32 데이터 볼륨이 필요합니다.")
        kind = p.kind.strip("{}").lower()
        valid = kind == BASIC_DATA if source.style == "GPT" else kind in {"7", "11", "12"}
        if not valid or p.protected:
            raise CopyError("EFI·복구·확장 파티션이 포함된 디스크는 섹터 복제를 사용해 주세요.")


def allocate_partitions(parts: tuple[Partition, ...], disk_size: int) -> list[int]:
    """파일 사용량 + 여유를 확보한 뒤 원본 크기 비율로 남은 공간을 분배한다."""
    available = (disk_size - 64 * MIB) // MIB
    minimum = [max(64, (p.used * 115 // 100 + 32 * MIB + MIB - 1) // MIB) for p in parts]
    caps = [32767 if p.filesystem.upper() == "FAT32" else available for p in parts]
    if not parts or any(m > c for m, c in zip(minimum, caps)) or sum(minimum) > available:
        raise CopyError("대상 용량이 부족합니다. 사용량에 15%와 파티션별 여유 공간이 필요합니다. FAT32는 32 GiB 미만만 생성합니다.")
    sizes = minimum[:]
    remaining = available - sum(sizes)
    active = {i for i in range(len(parts)) if sizes[i] < caps[i]}
    while remaining and active:
        weight = sum(parts[i].size for i in active) or len(active)
        shares = {i: max(1, remaining * (parts[i].size or 1) // weight) for i in active}
        for i in sorted(active):
            extra = min(shares[i], caps[i] - sizes[i], remaining)
            sizes[i] += extra
            remaining -= extra
        active = {i for i in active if sizes[i] < caps[i]}
    return [s * MIB for s in sizes]
