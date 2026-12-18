@echo off
rem Build the portable GitHubAccelerator.exe (single file, no console window, with icon and version info).
rem For the full release (portable EXE + one-click installer + SHA256), use:  .venv\Scripts\python.exe make_release.py
rem Requires Python 3.10+ for Windows (https://www.python.org/downloads/windows/) with the "tcl/tk" component.
cd /d "%~dp0"
if not exist .venv (
    py -3 -m venv .venv || python -m venv .venv
)
".venv\Scripts\python.exe" -m pip install -q pyinstaller -i https://pypi.tuna.tsinghua.edu.cn/simple
".venv\Scripts\python.exe" tools\make_icon.py
if not exist version_info.txt (
    echo 缺少 version_info.txt，请先运行 .venv\Scripts\python.exe make_release.py 生成并完整构建
    pause
    exit /b 1
)
".venv\Scripts\pyinstaller.exe" --noconfirm --onefile --noconsole --clean --name GitHubAccelerator --icon assets\app.ico --version-file version_info.txt --add-data "assets\app.ico;assets" github_accelerator.py
echo.
echo Done. Output: dist\GitHubAccelerator.exe
pause
