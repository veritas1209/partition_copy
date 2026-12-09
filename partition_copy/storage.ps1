# 이 파일은 디스크 조회 함수만 정의한다. 단독 실행으로 디스크를 변경하지 않는다.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)

function Get-CopyPartitions([int]$number) {
    try { Get-Partition -DiskNumber $number -ErrorAction Stop }
    catch {
        # 초기화되지 않았거나 비어 있는 디스크에는 파티션 객체가 없다.
        if ($_.FullyQualifiedErrorId -notlike '*CmdletizationQuery_NotFound*') { throw }
    }
}

function Get-CopyDisks {
    $pageLetters = @(Get-CimInstance Win32_PageFileUsage -ErrorAction Stop | ForEach-Object { $_.Name.Substring(0, 2).ToUpperInvariant() })
    $appLetter = [string]$env:PARTITION_COPY_APP_DRIVE
    $result = @(foreach ($disk in @(Get-Disk -ErrorAction Stop)) {
        if ([string]$disk.BusType -notin @('USB', 'SD', 'MMC')) { continue }
        $partitions = @(foreach ($p in @(Get-CopyPartitions $disk.Number)) {
            $v = $null
            try { $v = $p | Get-Volume -ErrorAction Stop } catch { $v = $null }
            $letter = if ($p.DriveLetter) { [string]$p.DriveLetter + ':' } else { '' }
            # 활성 플래그가 있는 부팅용 USB도 복사할 수 있다. 실제 실행 중인 OS는 차단한다.
            $protected = [bool]($p.IsBoot -or $p.IsSystem -or
                ($letter -and ($letter -eq 'C:' -or $letter -eq $env:SystemDrive -or $letter -eq $appLetter -or $letter -in $pageLetters)))
            [pscustomobject]@{
                number = [int]$p.PartitionNumber; size = [long]$p.Size; offset = [long]$p.Offset
                filesystem = if ($v) { [string]$v.FileSystemType } else { '' }
                label = if ($v) { [string]$v.FileSystemLabel } else { '' }
                root = if ($letter) { $letter + '\' } else { '' }
                volume_path = if ($v) { [string]$v.Path } else { '' }
                used = if ($v) { [long]($v.Size - $v.SizeRemaining) } else { [long]$p.Size }
                kind = if ([string]$disk.PartitionStyle -eq 'GPT') { [string]$p.GptType } else { [string][int]$p.MbrType }
                protected = $protected; access_paths = @($p.AccessPaths)
            }
        })
        [pscustomobject]@{
            number = [int]$disk.Number; name = [string]$disk.FriendlyName
            size = [long]$disk.Size; style = [string]$disk.PartitionStyle
            serial = ([string]$disk.SerialNumber).Trim(); path = [string]$disk.Path
            bus = [string]$disk.BusType; sector_size = [int]$disk.LogicalSectorSize
            system = [bool]($disk.IsBoot -or $disk.IsSystem)
            readonly = [bool]$disk.IsReadOnly; offline = [bool]$disk.IsOffline
            partitions = $partitions
        }
    })
    ConvertTo-Json -InputObject $result -Depth 8 -Compress
}

function Assert-CopyDisk($expected, [bool]$writable) {
    $d = Get-Disk -Number ([int]$expected.number) -ErrorAction Stop
    if ($d.IsBoot -or $d.IsSystem -or $d.IsOffline -or
        [string]$d.BusType -notin @('USB', 'SD', 'MMC') -or
        [string]$d.Path -cne [string]$expected.path -or
        ([string]$d.SerialNumber).Trim() -cne [string]$expected.serial -or
        [long]$d.Size -ne [long]$expected.size -or
        [int]$d.LogicalSectorSize -ne [int]$expected.sector_size -or
        ($writable -and $d.IsReadOnly)) { throw '장치 식별/안전 검사 실패. 디스크를 다시 선택하세요.' }
    $pageLetters = @(Get-CimInstance Win32_PageFileUsage -ErrorAction Stop | ForEach-Object { $_.Name.Substring(0, 2).ToUpperInvariant() })
    foreach ($p in @(Get-CopyPartitions $d.Number)) {
        $letter = if ($p.DriveLetter) { [string]$p.DriveLetter + ':' } else { '' }
        if ($p.IsBoot -or $p.IsSystem -or ($letter -and
            ($letter -eq 'C:' -or $letter -eq $env:SystemDrive -or $letter -eq $env:PARTITION_COPY_APP_DRIVE -or $letter -in $pageLetters))) {
            throw '시스템/페이지 파일/프로그램이 있는 디스크는 변경할 수 없습니다.'
        }
    }
    return $d
}
