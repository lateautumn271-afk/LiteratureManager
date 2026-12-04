#Requires -Version 5.1
<#
.SYNOPSIS
  只把 ui\dist 镜像到便携目录的 web\，几秒钟完成，绝不触碰 EXE、_internal 与用户数据。

.DESCRIPTION
  界面改版（样式、文案、图标）不需要重新打包 100 MB 的 EXE：把前端构建产物同步过去即可。
  本脚本先按需在 ui\ 执行 npm run build，然后用 robocopy /MIR 把 ui\dist 镜像到
  <Target>\web，旧文件会被清除，其余一律不动。

  与 sync_portable_dist.ps1 的分工：
    * sync_portable_dist.ps1 —— 程序升级（EXE + _internal），慢，排除 8 个用户目录；
    * sync_portable_web.ps1  —— 界面升级（只有 web\），快，连程序区都不碰。

  安全边界：-Target 必须已经是一个便携目录（含 LiteratureManager.exe），
  这样手滑打错路径也不会把别处的文件夹当成镜像目标。

.PARAMETER Target
  便携目录，例如 F:\PapersBack\LiteratureManager。必填。

.PARAMETER Source
  前端构建产物目录，默认为仓库内的 ui\dist。

.PARAMETER SkipBuild
  跳过 npm run build，直接同步现有 ui\dist（构建已单独跑过时用）。

.PARAMETER DryRun
  预演：只列出将要复制/删除的内容，不改动磁盘任何字节。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File tools\sync_portable_web.ps1 -Target F:\PapersBack\LiteratureManager -DryRun

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File tools\sync_portable_web.ps1 -Target F:\PapersBack\LiteratureManager -SkipBuild
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)][string]$Target,
    [string]$Source = '',
    [switch]$SkipBuild,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

# robocopy 是原生命令，按系统 ANSI 代码页解码其输出，避免中文摘要行乱码
try { [Console]::OutputEncoding = [System.Text.Encoding]::Default } catch { }

$ExeName      = 'LiteratureManager.exe'
$ProtectedDirs = @('config', 'data', 'cache', 'logs', 'reports', 'backups', 'temp', 'themes')

$ExitBadArgs          = 2
$ExitSyncFailed       = 8
$ExitProtectedChanged = 20

function Stop-WithError {
    param([int]$Code, [string]$Message)
    Write-Output ('[失败] ' + $Message)
    exit $Code
}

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

function Get-DirSnapshot {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { return $null }
    $files = @(Get-ChildItem -LiteralPath $Path -Recurse -File -Force -ErrorAction SilentlyContinue)
    [long]$bytes = 0
    foreach ($f in $files) { $bytes = $bytes + $f.Length }
    return [pscustomobject]@{ Files = $files.Count; Bytes = $bytes }
}

# ---------------------------------------------------------------- 参数校验
if ([string]::IsNullOrWhiteSpace($Target)) {
    Stop-WithError $ExitBadArgs '必须提供 -Target 便携目录路径（例如 F:\PapersBack\LiteratureManager）。'
}

if ([string]::IsNullOrWhiteSpace($Source)) {
    $Source = Join-Path -Path $PSScriptRoot -ChildPath '..\ui\dist'
}

try { $dstFull = Get-NormalizedPath $Target }
catch { Stop-WithError $ExitBadArgs ('-Target 路径无法解析：' + $Target) }

if (-not (Test-Path -LiteralPath $dstFull -PathType Container)) {
    Stop-WithError $ExitBadArgs ('-Target 不是已存在的目录：' + $dstFull + '（便携目录需先由打包产物建立）')
}
if (-not (Test-Path -LiteralPath (Join-Path $dstFull $ExeName) -PathType Leaf)) {
    Stop-WithError $ExitBadArgs ('-Target 目录内没有 ' + $ExeName + '，拒绝把这里当作界面同步目标：' + $dstFull)
}

$webFull = Join-Path $dstFull 'web'
$srcFull = ''
if (-not $SkipBuild) {
    $uiDir = Join-Path -Path $PSScriptRoot -ChildPath '..\ui'
    if (-not (Test-Path -LiteralPath $uiDir -PathType Container)) {
        Stop-WithError $ExitBadArgs ('找不到前端工程目录：' + $uiDir)
    }
    $uiDir = Get-NormalizedPath $uiDir
    Write-Output '构建前端（npm run build）...'
    Push-Location -LiteralPath $uiDir
    try {
        & npm run build
        $buildCode = $LASTEXITCODE
    }
    finally {
        Pop-Location
    }
    if ($buildCode -ne 0) {
        Stop-WithError $ExitSyncFailed ('npm run build 失败（exit ' + $buildCode + '），未改动目标目录。')
    }
}

try { $srcFull = Get-NormalizedPath $Source }
catch { Stop-WithError $ExitBadArgs ('-Source 路径无法解析：' + $Source) }

if (-not (Test-Path -LiteralPath $srcFull -PathType Container)) {
    Stop-WithError $ExitBadArgs ('-Source 不存在：' + $srcFull + '（请先 npm run build，或去掉 -SkipBuild）')
}
if (-not (Test-Path -LiteralPath (Join-Path $srcFull 'index.html') -PathType Leaf)) {
    Stop-WithError $ExitBadArgs ('-Source 内没有 index.html，看起来不是 Vite 构建产物：' + $srcFull)
}
if ($srcFull -ieq $webFull -or (Test-IsUnderPath $webFull $srcFull) -or (Test-IsUnderPath $srcFull $webFull)) {
    Stop-WithError $ExitBadArgs ('-Source 与目标 web 目录重叠（' + $srcFull + ' / ' + $webFull + '），已拒绝执行。')
}

$modeText = if ($DryRun) { '预演（/L，只读，不改动磁盘）' } else { '实际同步（镜像 web\，清除源中已不存在的旧文件）' }

Write-Output 'LiteratureManager 界面同步（仅 web\）'
Write-Output ('  源目录 : ' + $srcFull)
Write-Output ('  目标   : ' + $webFull)
Write-Output ('  模式   : ' + $modeText)
Write-Output ('  不触碰 : ' + $ExeName + ' / _internal\ / ' + ($ProtectedDirs -join ' / '))
Write-Output ''

# ---------------------------------------------------------------- 前置快照
$before = @{}
foreach ($d in $ProtectedDirs) {
    $before[$d] = Get-DirSnapshot -Path (Join-Path $dstFull $d)
}
$exePath = Join-Path $dstFull $ExeName
$exeBefore = (Get-Item -LiteralPath $exePath).Length

# ---------------------------------------------------------------- 镜像同步
$rcArgs = @($srcFull, $webFull, '/MIR', '/R:2', '/W:1', '/NFL', '/NDL', '/NP')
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

if ($rcCode -ge 8) {
    Write-Output 'robocopy 原始输出（末 20 行）：'
    $tail = if ($rawLines.Count -gt 20) { $rawLines[($rawLines.Count - 20)..($rawLines.Count - 1)] } else { $rawLines }
    foreach ($line in $tail) { Write-Output ('    ' + $line) }
    Write-Output ''
    Stop-WithError $ExitSyncFailed ('robocopy 返回 ' + $rcCode + '（8 及以上为失败）。界面文件可能不完整，请重试。')
}

# ---------------------------------------------------------------- 红线核对
Write-Output '完整性核对（红线）'
$violations = @()
foreach ($d in $ProtectedDirs) {
    $afterSnap = Get-DirSnapshot -Path (Join-Path $dstFull $d)
    $beforeSnap = $before[$d]
    if ($null -eq $beforeSnap -and $null -eq $afterSnap) { continue }
    if ($null -eq $beforeSnap -or $null -eq $afterSnap) {
        $violations = $violations + $d
        continue
    }
    if ($beforeSnap.Files -ne $afterSnap.Files -or $beforeSnap.Bytes -ne $afterSnap.Bytes) {
        $violations = $violations + $d
    }
}
$exeAfter = (Get-Item -LiteralPath $exePath).Length
if ($exeAfter -ne $exeBefore) { $violations = $violations + $ExeName }

if ($violations.Count -gt 0) {
    Stop-WithError $ExitProtectedChanged ('本不该改动的对象发生了变化：' + ($violations -join '、') +
        '。请立即停止使用目标目录并人工核对。')
}

Write-Output ('  ' + $ExeName + ' 与 ' + $ProtectedDirs.Count + ' 个用户数据目录均未改动')
Write-Output ''
if ($DryRun) {
    Write-Output '[完成] 预演结束，磁盘未发生任何改动。'
}
else {
    $webFiles = @(Get-ChildItem -LiteralPath $webFull -Recurse -File -Force -ErrorAction SilentlyContinue)
    [long]$webBytes = 0
    foreach ($f in $webFiles) { $webBytes = $webBytes + $f.Length }
    Write-Output ('[完成] 界面已更新：' + $webFiles.Count + ' 个文件 / ' + $webBytes + ' 字节。刷新窗口（F5）即可看到新版。')
}
exit 0
