#Requires -Version 5.1
<#
.SYNOPSIS
  把 dist\LiteratureManager 增量镜像到便携目录，用户数据目录永不触碰。

.DESCRIPTION
  用 Windows 内置 robocopy 做镜像同步（/MIR），解决 _internal/ 逐个文件拷贝慢的问题：
  只复制有变化的文件，并删除目标中源已不存在的程序文件（旧版本残留、改名后的旧 DLL）。

  同时把用户数据目录（config / data / cache / logs / reports / backups / temp / themes）与
  运行态目录（staging_browser / staging_discovery / chrome-profile，以及 .codebuddy /
  .claude / .agents 三个 Agent 技能目录）连同 .litman.lock、unresolved.json、
  chrome-launch.log、.mcp.json 四个运行文件排除在镜像范围外——这些是用户数据与运行态，绝不能被
  "删旧文件" 的逻辑波及。脚本在同步前后各取一次快照，逐目录核对，发现变化即报错退出。
  skills/ 刻意不设保护：它随打包产物一起升级，旧引用文件必须被镜像清掉。

  删除数量以脚本自己的前后快照比对为准，不直接采用 robocopy 的 "多余" 计数——后者会把
  被排除的目录也算进去，容易让人误以为用户数据被动过。

.PARAMETER Source
  程序目录。默认为仓库内的 dist\LiteratureManager，必须包含 LiteratureManager.exe。

.PARAMETER Target
  便携目录，例如 F:\PapersBack\LiteratureManager。必填。

.PARAMETER DryRun
  预演：只统计将要发生的复制与删除，不改动磁盘任何字节。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File tools\sync_portable_dist.ps1 -Target F:\PapersBack\LiteratureManager -DryRun

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File tools\sync_portable_dist.ps1 -Target F:\PapersBack\LiteratureManager
#>
[CmdletBinding()]
param(
    [string]$Source = '',
    [Parameter(Mandatory = $true, Position = 0)][string]$Target,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

# robocopy 是原生命令，按系统 ANSI 代码页解码其输出，避免中文摘要行乱码
try { [Console]::OutputEncoding = [System.Text.Encoding]::Default } catch { }

# 用户数据目录（7 个）+ 运行态目录（6 个）：robocopy /MIR 绝不能删除或覆盖它们。
# 注意 skills 故意不在此列——升级时需要整棵镜像新的 skills/，让它自然同步。
$ProtectedDirs  = @('config', 'data', 'cache', 'logs', 'reports', 'backups', 'temp', 'themes',
                    'staging_browser', 'staging_discovery', 'chrome-profile',
                    '.codebuddy', '.claude', '.agents')
$ProtectedFiles = @('.litman.lock', 'unresolved.json', 'chrome-launch.log', '.mcp.json')
$ExeName        = 'LiteratureManager.exe'

# 退出码约定：0 成功；2 参数错误；8 起为 robocopy 失败；20 为用户数据被改动（红线）
$ExitBadArgs          = 2
$ExitSyncFailed       = 8
$ExitProtectedChanged = 20

function Stop-WithError {
    param([int]$Code, [string]$Message)
    Write-Output ('[失败] ' + $Message)
    exit $Code
}

# 规范化为绝对路径并去掉尾部反斜杠，用于同一路径 / 包含关系比较
function Get-NormalizedPath {
    param([string]$Path)
    $full = [System.IO.Path]::GetFullPath($Path)
    $full = $full.TrimEnd('\', '/')
    if ($full -match '^[A-Za-z]:$') { $full = $full + '\' }
    return $full
}

function Test-IsUnderPath {
    param([string]$Parent, [string]$Child)
    $p = $Parent.TrimEnd('\', '/') + '\'
    return $Child.StartsWith($p, [System.StringComparison]::OrdinalIgnoreCase)
}

# 目录快照：文件数与总字节数，用于判定用户数据是否被触碰
function Get-DirSnapshot {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { return $null }
    $files = @(Get-ChildItem -LiteralPath $Path -Recurse -File -Force -ErrorAction SilentlyContinue)
    [long]$bytes = 0
    foreach ($f in $files) { $bytes = $bytes + $f.Length }
    return [pscustomobject]@{ Files = $files.Count; Bytes = $bytes }
}

# 程序文件清单（相对路径 -> 字节数），排除受保护目录与运行锁文件
function Get-ProgramFileMap {
    param([string]$Root)
    $map = @{}
    if (-not (Test-Path -LiteralPath $Root)) { return $map }
    $prefixLen = $Root.TrimEnd('\', '/').Length
    $files = @(Get-ChildItem -LiteralPath $Root -Recurse -File -Force -ErrorAction SilentlyContinue)
    foreach ($f in $files) {
        $rel = $f.FullName.Substring($prefixLen).TrimStart('\')
        $segments = $rel -split '\\'
        $blocked = $false
        for ($i = 0; $i -lt ($segments.Count - 1); $i++) {
            if ($ProtectedDirs -contains $segments[$i]) { $blocked = $true; break }
        }
        if ($ProtectedFiles -contains $f.Name) { $blocked = $true }
        if (-not $blocked) { $map[$rel] = $f.Length }
    }
    return $map
}

# 从 robocopy 汇总表提取一行统计（英文 Dirs/Files 与中文 目录/文件 两种表头都认）
function Get-RobocopyRow {
    param([string[]]$Lines, [string]$Pattern)
    $regex = '^\s*(?:' + $Pattern + ')\s*[:：]\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s*$'
    foreach ($line in $Lines) {
        if ($line -match $regex) {
            return [pscustomobject]@{
                Total    = [int]$Matches[1]
                Copied   = [int]$Matches[2]
                Skipped  = [int]$Matches[3]
                Mismatch = [int]$Matches[4]
                Failed   = [int]$Matches[5]
                Extras   = [int]$Matches[6]
            }
        }
    }
    return $null
}

# ---------------------------------------------------------------- 参数校验
if ([string]::IsNullOrWhiteSpace($Target)) {
    Stop-WithError $ExitBadArgs '必须提供 -Target 便携目录路径（例如 F:\PapersBack\LiteratureManager）。'
}

if ([string]::IsNullOrWhiteSpace($Source)) {
    $Source = Join-Path -Path $PSScriptRoot -ChildPath '..\dist\LiteratureManager'
}

try { $srcFull = Get-NormalizedPath $Source }
catch { Stop-WithError $ExitBadArgs ('-Source 路径无法解析：' + $Source) }
try { $dstFull = Get-NormalizedPath $Target }
catch { Stop-WithError $ExitBadArgs ('-Target 路径无法解析：' + $Target) }

if (-not (Test-Path -LiteralPath $srcFull)) {
    Stop-WithError $ExitBadArgs ('-Source 不存在：' + $srcFull + '（请先执行打包，或显式指定 -Source）')
}
if (-not (Test-Path -LiteralPath $srcFull -PathType Container)) {
    Stop-WithError $ExitBadArgs ('-Source 不是目录：' + $srcFull)
}
if (-not (Test-Path -LiteralPath (Join-Path $srcFull $ExeName) -PathType Leaf)) {
    Stop-WithError $ExitBadArgs ('-Source 目录内没有 ' + $ExeName + '，看起来不是打包产物：' + $srcFull)
}
if ($srcFull -ieq $dstFull) {
    Stop-WithError $ExitBadArgs ('-Source 与 -Target 解析为同一路径（' + $srcFull + '），已拒绝执行。')
}
if ((Test-IsUnderPath $dstFull $srcFull) -or (Test-IsUnderPath $srcFull $dstFull)) {
    Stop-WithError $ExitBadArgs ('-Source 与 -Target 互为上下级目录（' + $srcFull + ' / ' + $dstFull +
        '），镜像会互相删除对方文件，已拒绝执行。')
}

$modeText = if ($DryRun) { '预演（/L，只读，不改动磁盘）' } else { '实际同步（镜像 + 删除源中已不存在的程序文件）' }

Write-Output 'LiteratureManager 便携目录同步'
Write-Output ('  源目录 : ' + $srcFull)
Write-Output ('  目标   : ' + $dstFull)
Write-Output ('  模式   : ' + $modeText)
Write-Output ('  受保护 : ' + ($ProtectedDirs -join ' / ') + '（用户数据，永不删除或覆盖）')
Write-Output ''

# ---------------------------------------------------------------- 前置快照
$targetExists = Test-Path -LiteralPath $dstFull
$before = @{}
foreach ($d in $ProtectedDirs) {
    $before[$d] = Get-DirSnapshot -Path (Join-Path $dstFull $d)
}
$srcMap = Get-ProgramFileMap -Root $srcFull
$dstBeforeMap = Get-ProgramFileMap -Root $dstFull

$plannedAdded = 0
foreach ($key in $srcMap.Keys) {
    if (-not $dstBeforeMap.ContainsKey($key)) { $plannedAdded = $plannedAdded + 1 }
}
$plannedRemoved = 0
foreach ($key in $dstBeforeMap.Keys) {
    if (-not $srcMap.ContainsKey($key)) { $plannedRemoved = $plannedRemoved + 1 }
}

# 预演且目标尚不存在：robocopy 会顺手建目录，为守住"零改动"，这里只做统计
if ($DryRun -and -not $targetExists) {
    [long]$srcBytes = 0
    foreach ($key in $srcMap.Keys) { $srcBytes = $srcBytes + $srcMap[$key] }
    Write-Output '目标目录尚不存在，预演未调用 robocopy（避免创建目录），磁盘零改动。'
    Write-Output ('  将新建 : ' + $dstFull)
    Write-Output ('  将复制 : ' + $srcMap.Count + ' 个文件，共 ' + $srcBytes + ' 字节')
    Write-Output ('  将保留 : ' + ($ProtectedDirs -join ' / ') + ' 保持不存在（不创建空目录）')
    Write-Output ''
    Write-Output '[完成] 预演结束，磁盘未发生任何改动。'
    exit 0
}

# ---------------------------------------------------------------- 镜像同步
$rcArgs = @($srcFull, $dstFull, '/MIR', '/XD') + $ProtectedDirs + @('/XF') + $ProtectedFiles +
          @('/R:2', '/W:1', '/NFL', '/NDL', '/NP')
if ($DryRun) { $rcArgs = $rcArgs + '/L' }

$rawLines = @()
$rcCode = 0

$previousEap = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try {
    $raw = & robocopy @rcArgs 2>&1
    $rcCode = $LASTEXITCODE
    $rawLines = @($raw | ForEach-Object { [string]$_ })
}
catch {
    $ErrorActionPreference = $previousEap
    Stop-WithError $ExitSyncFailed ('robocopy 无法启动：' + $_.Exception.Message)
}
finally {
    $ErrorActionPreference = $previousEap
}

$dirRow  = Get-RobocopyRow -Lines $rawLines -Pattern 'Dirs?|目录'
$fileRow = Get-RobocopyRow -Lines $rawLines -Pattern 'Files?|文件'

# 同步后再取一次快照，删除/新增以实际前后差异为准
$dstAfterMap = Get-ProgramFileMap -Root $dstFull
$actualAdded = 0
foreach ($key in $dstAfterMap.Keys) {
    if (-not $dstBeforeMap.ContainsKey($key)) { $actualAdded = $actualAdded + 1 }
}
$actualRemoved = 0
foreach ($key in $dstBeforeMap.Keys) {
    if (-not $dstAfterMap.ContainsKey($key)) { $actualRemoved = $actualRemoved + 1 }
}

$copiedFiles = 0
$skippedFiles = 0
$failedFiles = 0
if ($null -ne $fileRow) {
    $copiedFiles = $fileRow.Copied
    $skippedFiles = $fileRow.Skipped
    $failedFiles = $fileRow.Failed
}

if ($DryRun) {
    $updated = $copiedFiles - $plannedAdded
    if ($updated -lt 0) { $updated = 0 }
    Write-Output '同步结果（预演，未改动磁盘）'
    Write-Output ('  robocopy 退出码 : ' + $rcCode + '（0-7 为正常：1 已复制 / 2 有额外项 / 4 需删除）')
    if ($null -ne $dirRow) {
        Write-Output ('  目录            : 总计 ' + $dirRow.Total + '，将建立 ' + $dirRow.Copied + '，已存在 ' + $dirRow.Skipped)
    }
    Write-Output ('  将复制文件      : ' + $copiedFiles + '（新增 ' + $plannedAdded + '，更新 ' + $updated + '，未变 ' + $skippedFiles + '）')
    Write-Output ('  将删除文件      : ' + $plannedRemoved + '（目标中源已不存在的程序文件）')
}
else {
    $updated = $copiedFiles - $actualAdded
    if ($updated -lt 0) { $updated = 0 }
    Write-Output '同步结果'
    Write-Output ('  robocopy 退出码 : ' + $rcCode + '（0-7 为正常：1 已复制 / 2 有额外项 / 4 已删除）')
    if ($null -ne $dirRow) {
        Write-Output ('  目录            : 总计 ' + $dirRow.Total + '，建立 ' + $dirRow.Copied + '，已存在 ' + $dirRow.Skipped)
    }
    Write-Output ('  已复制文件      : ' + $copiedFiles + '（新增 ' + $actualAdded + '，更新 ' + $updated + '，未变 ' + $skippedFiles + '）')
    Write-Output ('  已删除文件      : ' + $actualRemoved + '（目标中源已不存在的程序文件）')
}
if ($failedFiles -gt 0) {
    Write-Output ('  复制失败文件    : ' + $failedFiles + '（见下方 robocopy 输出）')
}
Write-Output ''

if ($rcCode -ge 8) {
    Write-Output 'robocopy 原始输出（末 20 行）：'
    $tail = if ($rawLines.Count -gt 20) { $rawLines[($rawLines.Count - 20)..($rawLines.Count - 1)] } else { $rawLines }
    foreach ($line in $tail) { Write-Output ('    ' + $line) }
    Write-Output ''
    Stop-WithError $ExitSyncFailed ('robocopy 返回 ' + $rcCode + '（8 及以上为失败：8 部分复制失败、16 致命错误）。程序文件可能不完整，请勿直接运行目标目录里的 EXE。')
}

# ---------------------------------------------------------------- 用户数据核对
Write-Output '用户数据目录核对（红线）'
$violations = @()
foreach ($d in $ProtectedDirs) {
    $afterSnap = Get-DirSnapshot -Path (Join-Path $dstFull $d)
    $beforeSnap = $before[$d]

    if ($null -eq $beforeSnap -and $null -eq $afterSnap) {
        Write-Output ('  ' + $d.PadRight(8) + ': 目录不存在（无用户数据，符合预期）')
        continue
    }
    if ($null -eq $beforeSnap -and $null -ne $afterSnap) {
        Write-Output ('  ' + $d.PadRight(8) + ': 同步前不存在，同步后出现 ' + $afterSnap.Files + ' 个文件（异常）')
        $violations = $violations + $d
        continue
    }
    if ($null -ne $beforeSnap -and $null -eq $afterSnap) {
        Write-Output ('  ' + $d.PadRight(8) + ': 同步前存在，同步后消失（严重异常）')
        $violations = $violations + $d
        continue
    }
    if ($beforeSnap.Files -eq $afterSnap.Files -and $beforeSnap.Bytes -eq $afterSnap.Bytes) {
        Write-Output ('  ' + $d.PadRight(8) + ': 未触碰（' + $afterSnap.Files + ' 个文件 / ' + $afterSnap.Bytes + ' 字节，与同步前一致）')
    }
    else {
        Write-Output ('  ' + $d.PadRight(8) + ': 内容发生变化！同步前 ' + $beforeSnap.Files + ' 个文件 / ' +
            $beforeSnap.Bytes + ' 字节，同步后 ' + $afterSnap.Files + ' 个文件 / ' + $afterSnap.Bytes + ' 字节')
        $violations = $violations + $d
    }
}
Write-Output ''

if ($violations.Count -gt 0) {
    Stop-WithError $ExitProtectedChanged ('用户数据目录被改动：' + ($violations -join '、') + '。请立即停止使用目标目录并人工核对。')
}

Write-Output ('[完成] 程序文件已与源目录一致；' + $ProtectedDirs.Count + ' 个用户数据目录全部未触碰。')
if ($DryRun) { Write-Output '（本次为预演，磁盘未发生任何改动。）' }
exit 0
