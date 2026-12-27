@echo off
chcp 65001 >nul
setlocal

cd /d "%~dp0"
title L1-PC-024 Serial Debug Workstation

echo ============================================================
echo   L1-PC-024 串口调试助手上位机 - 正在启动...
echo ============================================================

set "READY_EXE="
set "READY_ARG="
set "FALLBACK_EXE="
set "FALLBACK_ARG="

rem 1. 优先检查项目本地虚拟环境 .venv
call :probe_exe "%~dp0.venv\Scripts\python.exe"

rem 2. 扫描当前用户与系统安装的 Python 3（优先新版本，零硬编码用户名）
for %%V in (319 318 317 316 315 314 313 312 311 310 39 38) do (
    if not defined READY_EXE (
        call :probe_exe "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe"
    )
)
if not defined READY_EXE (
    for /f "delims=" %%D in ('dir /b /ad /o-n "%LOCALAPPDATA%\Programs\Python\Python3*" 2^>nul') do (
        call :probe_exe "%LOCALAPPDATA%\Programs\Python\%%D\python.exe"
    )
)
for %%V in (319 318 317 316 315 314 313 312 311 310 39 38) do (
    if not defined READY_EXE (
        call :probe_exe "%ProgramFiles%\Python%%V\python.exe"
    )
)

rem 3. 检查 Windows Python Launcher (py -3)
if not defined READY_EXE (
    where py >nul 2>nul
    if not errorlevel 1 call :probe_cmd py -3
)

rem 4. 检查 PATH 中的 python（跳过 WindowsApps 商店占位符，并校验 tkinter 可用）
if not defined READY_EXE (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        echo "%%P" | findstr /i /c:"\WindowsApps\" >nul 2>nul
        if errorlevel 1 call :probe_exe "%%P"
    )
)

set "PY_EXE="
set "PY_ARG="
if defined READY_EXE (
    set "PY_EXE=%READY_EXE%"
    set "PY_ARG=%READY_ARG%"
) else if defined FALLBACK_EXE (
    set "PY_EXE=%FALLBACK_EXE%"
    set "PY_ARG=%FALLBACK_ARG%"
)

if not defined PY_EXE (
    echo.
    echo [错误] 未找到可用的 Python 3 解释器（需包含标准库 tkinter）！
    echo 请安装 Python 3.10+ 并执行：pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)

if defined PY_ARG (
    set "PY_DISPLAY=%PY_EXE% %PY_ARG%"
) else (
    set "PY_DISPLAY=%PY_EXE%"
)

rem --help / -h / /? 参数直接快速退出，不触发 pip 自动安装
if /i "%~1"=="--help" goto :launch
if /i "%~1"=="-h" goto :launch
if "%~1"=="/?" (
    echo [Python] %PY_DISPLAY%
    "%PY_EXE%" %PY_ARG% "%~dp0app.py" --help
    goto :check_exit
)

rem 自动依赖检查与可信源补装（优先本地 wheels\ -> 清华 PyPI -> 阿里云 PyPI -> 官方 PyPI，全程启用 TLS 校验）
"%PY_EXE%" %PY_ARG% -c "import serial, PIL" >nul 2>nul
if not errorlevel 1 goto :launch

set "NEED_PKGS="
"%PY_EXE%" %PY_ARG% -c "import serial" >nul 2>nul
if errorlevel 1 set "NEED_PKGS=pyserial"
"%PY_EXE%" %PY_ARG% -c "import PIL" >nul 2>nul
if errorlevel 1 (
    if defined NEED_PKGS (
        set "NEED_PKGS=%NEED_PKGS%、Pillow"
    ) else (
        set "NEED_PKGS=Pillow"
    )
)

set "PIP_DISABLE_PIP_VERSION_CHECK=1"
set "PIP_OPTS=--no-input --timeout 20 --retries 1"

"%PY_EXE%" %PY_ARG% -m pip --version >nul 2>nul
if errorlevel 1 (
    echo [依赖检查] 缺少依赖：%NEED_PKGS%，且当前 Python 环境未启用 pip，跳过自动安装。
    goto :verify_deps
)

if not exist "%~dp0requirements.txt" (
    echo [依赖检查] 未找到 requirements.txt，跳过自动安装。
    goto :verify_deps
)

set "HAS_WHEELS=0"
if exist "%~dp0wheels\" set "HAS_WHEELS=1"

echo.
echo [依赖检查] 检测到缺少运行依赖：%NEED_PKGS%
echo [版本约束] 严格依据 requirements.txt 安装：
echo   - pyserial^>=3.5,^<4.0
echo   - Pillow^>=10.0.0
echo [可信安装源（全程启用默认 TLS 证书校验）]：
if "%HAS_WHEELS%"=="1" (
    echo   [本地离线] %~dp0wheels\  (--no-index --find-links=wheels^)
)
echo   [Tier 1/3] 清华大学 PyPI 镜像：https://pypi.tuna.tsinghua.edu.cn/simple
echo   [Tier 2/3] 阿里云 PyPI 镜像  ：https://mirrors.aliyun.com/pypi/simple/
echo   [Tier 3/3] 官方 PyPI         ：https://pypi.org/simple
echo.

set "USER_CHOICE="
set /p "USER_CHOICE=是否确认从上述可信源安装缺失依赖？[Y=确认安装 / N=跳过并降级启动]: "
if /i "%USER_CHOICE%"=="Y" goto :do_install
if /i "%USER_CHOICE%"=="YES" goto :do_install

echo [提示] 已跳过自动依赖安装，将以兼容降级模式继续启动（VIRTUAL-MCU 可用）。
goto :verify_deps

:do_install
if not "%HAS_WHEELS%"=="1" goto :tier1_tsinghua
echo.
echo [离线安装] 检测到本地 wheels\ 目录，优先执行离线安装...
"%PY_EXE%" %PY_ARG% -m pip install %PIP_OPTS% --no-index --find-links="%~dp0wheels" -r "%~dp0requirements.txt"
if not errorlevel 1 (
    "%PY_EXE%" %PY_ARG% -c "import serial, PIL" >nul 2>nul
    if not errorlevel 1 goto :install_success
)
echo [提示] 本地 wheels 离线安装未完全满足依赖，转为尝试正规 HTTPS PyPI 源...

:tier1_tsinghua
echo.
echo [Tier 1/3] 尝试从清华大学 PyPI 镜像安装（https://pypi.tuna.tsinghua.edu.cn/simple）...
"%PY_EXE%" %PY_ARG% -m pip install %PIP_OPTS% -r "%~dp0requirements.txt" -i https://pypi.tuna.tsinghua.edu.cn/simple
if not errorlevel 1 (
    "%PY_EXE%" %PY_ARG% -c "import serial, PIL" >nul 2>nul
    if not errorlevel 1 goto :install_success
)

:tier2_aliyun
echo.
echo [Tier 2/3] 清华镜像未成功，回退阿里云 PyPI 镜像安装（https://mirrors.aliyun.com/pypi/simple/）...
"%PY_EXE%" %PY_ARG% -m pip install %PIP_OPTS% -r "%~dp0requirements.txt" -i https://mirrors.aliyun.com/pypi/simple/
if not errorlevel 1 (
    "%PY_EXE%" %PY_ARG% -c "import serial, PIL" >nul 2>nul
    if not errorlevel 1 goto :install_success
)

:tier3_pypi
echo.
echo [Tier 3/3] 阿里云镜像未成功，最终回退官方 PyPI 安装（https://pypi.org/simple）...
"%PY_EXE%" %PY_ARG% -m pip install %PIP_OPTS% -r "%~dp0requirements.txt" -i https://pypi.org/simple
if not errorlevel 1 (
    "%PY_EXE%" %PY_ARG% -c "import serial, PIL" >nul 2>nul
    if not errorlevel 1 goto :install_success
)

echo [警告] 依赖自动安装未完成（可能处于离线环境或网络受限）。
goto :verify_deps

:install_success
echo.
echo [依赖检查] 全部运行依赖安装成功！

:verify_deps
set "MISS_LIST="
"%PY_EXE%" %PY_ARG% -c "import serial" >nul 2>nul
if errorlevel 1 set "MISS_LIST=pyserial"
"%PY_EXE%" %PY_ARG% -c "import PIL" >nul 2>nul
if not errorlevel 1 goto :verify_report
if defined MISS_LIST (
    set "MISS_LIST=%MISS_LIST%、Pillow"
) else (
    set "MISS_LIST=Pillow"
)

:verify_report
if defined MISS_LIST (
    echo.
    echo [提示] 仍缺少依赖：%MISS_LIST%（可能处于离线环境或用户跳过安装）。
    echo [提示] 将以降级模式启动（内置 VIRTUAL-MCU 仿真模式仍可正常使用）。
) else (
    echo.
    echo [依赖检查] 全部运行依赖均已就绪！
)

:launch
echo [Python] %PY_DISPLAY%
"%PY_EXE%" %PY_ARG% "%~dp0app.py" %*
goto :check_exit

:probe_exe
if defined READY_EXE goto :eof
if not exist "%~1" goto :eof
"%~1" -c "import sys, tkinter; raise SystemExit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul
if errorlevel 1 goto :eof
if not defined FALLBACK_EXE (
    set "FALLBACK_EXE=%~1"
    set "FALLBACK_ARG="
)
"%~1" -c "import serial, PIL" >nul 2>nul
if errorlevel 1 goto :eof
set "READY_EXE=%~1"
set "READY_ARG="
goto :eof

:probe_cmd
if defined READY_EXE goto :eof
"%~1" %~2 -c "import sys, tkinter; raise SystemExit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul
if errorlevel 1 goto :eof
if not defined FALLBACK_EXE (
    set "FALLBACK_EXE=%~1"
    set "FALLBACK_ARG=%~2"
)
"%~1" %~2 -c "import serial, PIL" >nul 2>nul
if errorlevel 1 goto :eof
set "READY_EXE=%~1"
set "READY_ARG=%~2"
goto :eof

:check_exit
set "EXIT_CODE=%ERRORLEVEL%"
if "%EXIT_CODE%"=="0" exit /b 0
echo.
echo [异常退出] 程序返回错误码: %EXIT_CODE%
echo 排查提示：请确认已安装依赖 pyserial 与 Pillow：
if defined PY_ARG (
    echo   %PY_EXE% %PY_ARG% -m pip install -r requirements.txt
) else (
    echo   "%PY_EXE%" -m pip install -r requirements.txt
)
echo.
pause
exit /b %EXIT_CODE%
