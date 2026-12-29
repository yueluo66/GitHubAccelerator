"""一键构建发布包（在项目 .venv 里运行）：

    .venv\\Scripts\\python.exe make_release.py

做四件事：
  1. 读取 github_accelerator.py 里的版本号（并核对 installer.py 的版本号一致），生成 Windows 版本信息资源
     version_info.txt（程序）与 version_info_setup.txt（安装包）；
  2. 生成应用图标 assets/app.ico（tools/make_icon.py，纯标准库）；
  3. 用 PyInstaller 打包带图标和版本信息的单文件 EXE：dist\\GitHubAccelerator.exe；
  4. 把程序和说明文档打进一站式安装包：dist\\GitHubAccelerator-Setup-<版本>.exe，并生成 dist\\SHA256SUMS.txt。
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
DIST = os.path.join(ROOT, "dist")
ASSETS = os.path.join(ROOT, "assets")
ICON = os.path.join(ASSETS, "app.ico")

VERSION_INFO_TEMPLATE = """# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={vers},
    prodvers={vers},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '080404B0',
        [StringStruct('CompanyName', 'GitHubAccelerator'),
         StringStruct('FileDescription', {description!r}),
         StringStruct('FileVersion', {version!r}),
         StringStruct('InternalName', {internal!r}),
         StringStruct('LegalCopyright', 'Copyright (C) 2026 GitHubAccelerator'),
         StringStruct('OriginalFilename', {filename!r}),
         StringStruct('ProductName', {product!r}),
         StringStruct('ProductVersion', {version!r})])
    ]),
    VarFileInfo([VarStruct('Translation', [0x0804, 1200])])
  ]
)
"""


def read_version(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        match = re.search(r'^\s*APP_VERSION\s*=\s*"([\d.]+)"', fh.read(), re.M)
    if not match:
        raise SystemExit(f"读不到版本号：{path}")
    return match.group(1)


def write_version_file(path: str, version: str, description: str, product: str, internal: str, filename: str) -> None:
    parts = [int(x) for x in (version.split(".") + ["0", "0", "0"])[:3]]
    vers = f"({parts[0]}, {parts[1]}, {parts[2]}, 0)"
    text = VERSION_INFO_TEMPLATE.format(vers=vers, version=version, description=description,
                                        product=product, internal=internal, filename=filename)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def run(cmd: list[str]) -> None:
    print(">>", " ".join(cmd), flush=True)
    result = subprocess.run(cmd, cwd=ROOT)
    if result.returncode != 0:
        raise SystemExit(f"命令失败（退出码 {result.returncode}）")


def sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    version = read_version(os.path.join(ROOT, "config.py"))
    installer_version = read_version(os.path.join(ROOT, "installer.py"))
    if installer_version != version:
        raise SystemExit(f"版本号不一致：config.py={version}，installer.py={installer_version}")
    print(f"版本：v{version}", flush=True)

    os.makedirs(ASSETS, exist_ok=True)
    os.makedirs(DIST, exist_ok=True)
    run([sys.executable, os.path.join(ROOT, "tools", "make_icon.py"), ICON])

    main_version_file = os.path.join(ROOT, "version_info.txt")
    setup_name = f"GitHubAccelerator-Setup-{version}"
    setup_version_file = os.path.join(ROOT, "version_info_setup.txt")
    write_version_file(main_version_file, version, "GitHub 加速器：本地代理优选线路访问 GitHub，并在下载时选择更快的镜像",
                       "GitHub 加速器", "GitHubAccelerator", "GitHubAccelerator.exe")
    write_version_file(setup_version_file, version, "GitHub 加速器 安装程序",
                       "GitHub 加速器 安装程序", setup_name, setup_name + ".exe")

    pyinstaller = [sys.executable, "-m", "PyInstaller", "--noconfirm"]
    # 1) 主程序（带图标、版本资源、内嵌图标文件供窗口使用）
    run(pyinstaller + ["--onefile", "--noconsole", "--clean", "--name", "GitHubAccelerator",
                       "--icon", ICON, "--version-file", main_version_file,
                       "--hidden-import", "tray",
                       "--hidden-import", "downloader_ui",
                       "--hidden-import", "mirrors",
                       "--hidden-import", "transfer",
                       "--hidden-import", "verify",
                       "--hidden-import", "doh",
                       "--hidden-import", "handshake",
                       "--hidden-import", "config",
                       "--hidden-import", "routes",
                       "--hidden-import", "pipe",
                       "--hidden-import", "gui",
                       "--hidden-import", "doctor",
                       "--hidden-import", "updater",
                       "--add-data", f"{ICON}{os.pathsep}assets",
                       os.path.join(ROOT, "github_accelerator.py")])
    app_exe = os.path.join(DIST, "GitHubAccelerator.exe")
    if not os.path.isfile(app_exe):
        raise SystemExit("主程序打包失败：找不到 dist/GitHubAccelerator.exe")

    # 2) 一站式安装包（内嵌主程序、说明文档和图标）
    run(pyinstaller + ["--onefile", "--noconsole", "--clean", "--name", setup_name,
                       "--icon", ICON, "--version-file", setup_version_file,
                       "--add-data", f"{app_exe}{os.pathsep}payload",
                       "--add-data", f"{os.path.join(ROOT, 'README.md')}{os.pathsep}payload",
                       "--add-data", f"{os.path.join(ROOT, 'CHANGELOG.md')}{os.pathsep}payload",
                       "--add-data", f"{os.path.join(ROOT, 'routes.example.txt')}{os.pathsep}payload",
                       "--add-data", f"{os.path.join(ROOT, 'model_sources.example.json')}{os.pathsep}payload",
                       "--add-data", f"{os.path.join(ROOT, 'model_gateway.example.json')}{os.pathsep}payload",
                       "--add-data", f"{ICON}{os.pathsep}payload{os.sep}assets",
                       os.path.join(ROOT, "installer.py")])
    setup_exe = os.path.join(DIST, setup_name + ".exe")
    if not os.path.isfile(setup_exe):
        raise SystemExit(f"安装包打包失败：找不到 dist/{setup_name}.exe")

    # 3) 校验和
    lines = []
    for path in (app_exe, setup_exe):
        lines.append(f"{sha256_of(path)}  {os.path.basename(path)}")
    sums = os.path.join(DIST, "SHA256SUMS.txt")
    with open(sums, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")

    print("\n==== 构建完成 ====")
    print(f"版本：v{version}    时间：{time.strftime('%Y-%m-%d %H:%M:%S')}")
    for path in (app_exe, setup_exe, sums):
        print(f"  {os.path.relpath(path, ROOT):48s} {os.path.getsize(path):>10,d} 字节")
    print("SHA256:")
    for line in lines:
        print("  " + line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
