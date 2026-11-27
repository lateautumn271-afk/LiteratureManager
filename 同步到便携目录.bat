@echo off
rem ============================================================
rem  LiteratureManager 便携目录同步（一键入口）
rem  用法：把程序目录 dist\LiteratureManager 增量镜像到便携目录
rem        robocopy /MIR 只复制有变化的文件，并删除源中已不存在的旧程序文件；
rem        config / data / cache / logs / reports / backups / temp 七个用户数据
rem        目录与运行锁 .litman.lock 永不触碰。
rem  用法示例：
rem        同步到便携目录.bat F:\PapersBack\LiteratureManager
rem        同步到便携目录.bat F:\PapersBack\LiteratureManager --dry-run
rem        同步到便携目录.bat            （交互输入目标目录）
rem ============================================================
setlocal

for /f "tokens=2 delims=:" %%a in ('chcp') do set "OLDCP=%%a"
set "OLDCP=%OLDCP: =%"
chcp 936 >nul 2>&1

set "TARGET=%~1"
if "%TARGET%"=="" goto :ask

:run
if not exist "%~dp0tools\sync_portable_dist.ps1" (
    echo [错误] 找不到 tools\sync_portable_dist.ps1，请确认本文件与 tools 目录在同一层。
    set "RC=1"
    goto :done
)

if /i "%~2"=="--dry-run" goto :dryrun
if /i "%~2"=="-dryrun" goto :dryrun
if /i "%~2"=="/l" goto :dryrun

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\sync_portable_dist.ps1" -Target "%TARGET%"
set "RC=%ERRORLEVEL%"
goto :report

:dryrun
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\sync_portable_dist.ps1" -Target "%TARGET%" -DryRun
set "RC=%ERRORLEVEL%"
goto :report

:ask
echo.
echo   LiteratureManager 便携目录同步
echo   把 dist\LiteratureManager 镜像到便携目录（只更新程序文件，用户数据不动）
echo   提示：先加 --dry-run 可只预演、不改磁盘
echo.
set "TARGET="
set /p "TARGET=请输入便携目录路径（例如 F:\PapersBack\LiteratureManager）: "
if "%TARGET%"=="" (
    echo [错误] 未提供目标目录，已取消。
    set "RC=1"
    goto :done
)
goto :run

:report
echo.
if "%RC%"=="0" (
    echo [完成] 程序文件已同步到 "%TARGET%"，用户数据目录未触碰。
) else (
    echo [失败] 同步未成功，退出码 %RC%。请查看上面的输出。
)

:done
if not "%OLDCP%"=="" chcp %OLDCP% >nul 2>&1
endlocal & exit /b %RC%
