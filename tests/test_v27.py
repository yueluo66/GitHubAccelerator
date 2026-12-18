# -*- coding: utf-8 -*-
"""v2.7.0 回归测试：安装程序（installer.py）与发版脚本（make_release.py）。

这两块以前只在打包时人工确认：安装包少带文件、注册表写错版本、静默安装失败不留日志，
都要等用户安装时才发现。这里全部用临时目录和替身把流程跑一遍，不写真实注册表、
不创建真实快捷方式、不联网：

    python -m unittest tests.test_v27 -v
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config  # noqa: E402
import installer  # noqa: E402
import make_release  # noqa: E402


class FakeKey:
    """winreg 键的替身：只实现 `with ... as key` 需要的上下文协议。"""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class InstallerInstall(unittest.TestCase):
    """install()：复制 payload、建快捷方式、写卸载项；全程不碰真实系统。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_v27_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.payload = os.path.join(self.tmp, "payload")
        os.makedirs(self.payload)
        for name in installer.PAYLOAD_FILES:
            with open(os.path.join(self.payload, name), "wb") as fh:
                fh.write(b"payload:" + name.encode("utf-8"))
        self.install_dir = os.path.join(self.tmp, "installed")
        self.lnk_calls: list = []
        self.reg_calls: list = []
        for patcher in (
            mock.patch.object(installer, "payload_dir", return_value=self.payload),
            mock.patch.object(installer, "_make_lnk",
                              side_effect=lambda *a, **kw: self.lnk_calls.append((a, kw))),
            mock.patch.object(installer, "_register_uninstall",
                              side_effect=lambda *a: self.reg_calls.append(a)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_payload_dir_uses_pyinstaller_temp_dir(self):
        with mock.patch.object(sys, "_MEIPASS", self.tmp, create=True):
            self.assertEqual(installer.payload_dir(), os.path.join(self.tmp, "payload"))

    def test_payload_icon_lives_under_payload_assets(self):
        self.assertEqual(installer.payload_icon(),
                         os.path.join(self.payload, "assets", "app.ico"))

    def test_install_copies_every_payload_file(self):
        exe = installer.install(self.install_dir, desktop=False, start_menu=False)
        self.assertEqual(exe, os.path.join(os.path.abspath(self.install_dir), "GitHubAccelerator.exe"))
        for name in installer.PAYLOAD_FILES:
            path = os.path.join(self.install_dir, name)
            self.assertTrue(os.path.isfile(path), name)
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), b"payload:" + name.encode("utf-8"))
        self.assertEqual(self.lnk_calls, [])
        self.assertEqual(self.reg_calls, [(os.path.abspath(self.install_dir), exe)])

    def test_install_creates_desktop_and_start_menu_shortcuts(self):
        exe = installer.install(self.install_dir, desktop=True, start_menu=True)
        self.assertEqual(len(self.lnk_calls), 3)
        desktop_args, desktop_kw = self.lnk_calls[0]
        self.assertEqual(desktop_args, (installer.DESKTOP_LNK, exe))
        self.assertIn("v" + installer.APP_VERSION, desktop_kw["desc"])
        uninstall_args, uninstall_kw = self.lnk_calls[2]
        self.assertTrue(uninstall_args[0].startswith(installer.START_MENU_DIR))
        self.assertTrue(uninstall_args[0].endswith("卸载 " + installer.APP_NAME + ".lnk"))
        self.assertEqual(uninstall_kw["args"], "--uninstall")

    def test_install_without_desktop_still_creates_start_menu(self):
        installer.install(self.install_dir, desktop=False, start_menu=True)
        self.assertEqual(len(self.lnk_calls), 2)
        self.assertTrue(all(a[0].startswith(installer.START_MENU_DIR) for a, _kw in self.lnk_calls))

    def test_install_rejects_incomplete_payload(self):
        os.remove(os.path.join(self.payload, "README.md"))
        with self.assertRaises(RuntimeError) as cm:
            installer.install(self.install_dir)
        self.assertIn("安装包不完整", str(cm.exception))
        self.assertIn("README.md", str(cm.exception))
        self.assertFalse(os.path.exists(self.install_dir), "缺文件时不应先创建安装目录")

    def test_install_stops_running_copy_before_overwrite(self):
        os.makedirs(self.install_dir)
        with open(os.path.join(self.install_dir, "GitHubAccelerator.exe"), "wb") as fh:
            fh.write(b"old")
        with mock.patch.object(installer.subprocess, "run") as run, \
                mock.patch.object(installer.time, "sleep"):
            run.return_value = mock.Mock(returncode=1)
            installer.install(self.install_dir, desktop=False, start_menu=False)
        script = run.call_args.args[0][-1]
        self.assertIn("Stop-Process", script)


class InstallerRegistry(unittest.TestCase):
    """卸载注册表项：版本号、卸载命令、估计大小。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_v27_reg_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_register_uninstall_writes_expected_values(self):
        target = os.path.join(self.tmp, "app")
        os.makedirs(target)
        with open(os.path.join(target, "big.bin"), "wb") as fh:
            fh.truncate(3 * 1024 * 1024)
        exe = os.path.join(target, "GitHubAccelerator.exe")
        calls: list = []
        with mock.patch.object(installer.winreg, "CreateKeyEx", return_value=FakeKey()) as create, \
                mock.patch.object(installer.winreg, "SetValueEx",
                                  side_effect=lambda key, name, _res, vtype, value:
                                  calls.append((name, vtype, value))):
            installer._register_uninstall(target, exe)
        create.assert_called_once_with(installer.winreg.HKEY_CURRENT_USER, installer.UNINSTALL_KEY,
                                       0, installer.winreg.KEY_WRITE)
        values = {name: value for name, _vtype, value in calls}
        self.assertEqual(values["DisplayName"], installer.APP_NAME)
        self.assertEqual(values["DisplayVersion"], installer.APP_VERSION)
        self.assertEqual(values["InstallLocation"], target)
        self.assertEqual(values["UninstallString"], f'"{exe}" --uninstall')
        self.assertEqual(values["QuietUninstallString"], f'"{exe}" --uninstall --silent')
        self.assertEqual(values["NoModify"], 1)
        self.assertEqual(values["NoRepair"], 1)
        self.assertEqual(values["EstimatedSize"], 3072, "3 MB 的文件应记为 3072 KB")
        self.assertRegex(str(values["InstallDate"]), r"^\d{8}$")

    def test_installed_version_returns_none_when_key_missing(self):
        with mock.patch.object(installer.winreg, "OpenKey", side_effect=OSError("not found")):
            self.assertIsNone(installer.installed_version())

    def test_installed_version_reads_display_version(self):
        with mock.patch.object(installer.winreg, "OpenKey", return_value=FakeKey()), \
                mock.patch.object(installer.winreg, "QueryValueEx",
                                  return_value=("1.2.3", installer.winreg.REG_SZ)):
            self.assertEqual(installer.installed_version(), "1.2.3")


class InstallerShortcut(unittest.TestCase):
    """_make_lnk：参数经环境变量传给 PowerShell，失败要报错。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_v27_lnk_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_make_lnk_passes_values_through_environment(self):
        lnk = os.path.join(self.tmp, "menu", "app.lnk")
        os.makedirs(os.path.dirname(lnk))
        with open(lnk, "wb"):
            pass
        with mock.patch.object(installer.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0)
            installer._make_lnk(lnk, r"C:\Apps\GitHubAccelerator.exe",
                                args="--uninstall", icon="app.ico", desc="测试")
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["LNK_PATH"], lnk)
        self.assertEqual(env["LNK_TARGET"], r"C:\Apps\GitHubAccelerator.exe")
        self.assertEqual(env["LNK_ARGS"], "--uninstall")
        self.assertEqual(env["LNK_ICON"], "app.ico")
        self.assertEqual(env["LNK_DESC"], "测试")
        self.assertEqual(env["LNK_WORKDIR"], r"C:\Apps")

    def test_make_lnk_raises_when_powershell_fails(self):
        lnk = os.path.join(self.tmp, "app.lnk")
        with mock.patch.object(installer.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=1)
            with self.assertRaises(RuntimeError) as cm:
                installer._make_lnk(lnk, r"C:\Apps\GitHubAccelerator.exe")
        self.assertIn("创建快捷方式失败", str(cm.exception))


class InstallerMain(unittest.TestCase):
    """命令行入口：--silent 成功/失败/安装后运行，以及默认走图形向导。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_v27_main_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.target = os.path.join(self.tmp, "target")

    def test_silent_install_passes_flags(self):
        argv = ["installer.py", "--silent", "--dir", self.target, "--no-desktop"]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(installer, "install", return_value="X") as inst:
            self.assertEqual(installer.main(), 0)
        inst.assert_called_once_with(self.target, desktop=False, start_menu=True)

    def test_silent_install_run_flag_launches_app(self):
        argv = ["installer.py", "--silent", "--run"]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(installer, "install", return_value=r"C:\Apps\GitHubAccelerator.exe"), \
                mock.patch.object(installer.subprocess, "Popen") as popen:
            self.assertEqual(installer.main(), 0)
        popen.assert_called_once_with([r"C:\Apps\GitHubAccelerator.exe"], close_fds=True)

    def test_silent_failure_returns_1_and_writes_log(self):
        argv = ["installer.py", "--silent"]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(installer, "install", side_effect=RuntimeError("磁盘已满")), \
                mock.patch.dict(os.environ, {"TEMP": self.tmp}):
            self.assertEqual(installer.main(), 1)
        log = os.path.join(self.tmp, "GitHubAcceleratorSetup", "error.log")
        self.assertTrue(os.path.isfile(log))
        with open(log, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("磁盘已满", text)
        self.assertRegex(text, r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")

    def test_gui_mode_uses_run_gui(self):
        with mock.patch.object(sys, "argv", ["installer.py"]), \
                mock.patch.object(installer, "run_gui", return_value=7) as run_gui:
            self.assertEqual(installer.main(), 7)
        run_gui.assert_called_once_with(None)


class MakeRelease(unittest.TestCase):
    """发版脚本：版本号读取、版本资源生成、摘要计算、版本一致性。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ga_v27_rel_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_read_version_from_python_file(self):
        path = os.path.join(self.tmp, "x.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write('APP_VERSION = "9.8.7"\n')
        self.assertEqual(make_release.read_version(path), "9.8.7")

    def test_read_version_raises_when_missing(self):
        path = os.path.join(self.tmp, "x.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("# 没有版本号\n")
        with self.assertRaises(SystemExit) as cm:
            make_release.read_version(path)
        self.assertIn("读不到版本号", str(cm.exception))

    def test_versions_in_config_and_installer_match(self):
        self.assertEqual(config.APP_VERSION, installer.APP_VERSION)
        self.assertEqual(make_release.read_version(os.path.join(make_release.ROOT, "config.py")),
                         config.APP_VERSION)

    def test_write_version_file_contains_three_part_tuple(self):
        path = os.path.join(self.tmp, "version_info.txt")
        make_release.write_version_file(path, "2.10.1", "说明", "产品", "内部名", "x.exe")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertTrue(text.startswith("# UTF-8"))
        self.assertIn("filevers=(2, 10, 1, 0)", text)
        self.assertIn("prodvers=(2, 10, 1, 0)", text)
        self.assertIn("'2.10.1'", text)
        self.assertIn("'x.exe'", text)

    def test_write_version_file_pads_short_version(self):
        path = os.path.join(self.tmp, "version_info.txt")
        make_release.write_version_file(path, "3", "说明", "产品", "内部名", "x.exe")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("filevers=(3, 0, 0, 0)", text)

    def test_sha256_of_matches_hashlib(self):
        path = os.path.join(self.tmp, "data.bin")
        with open(path, "wb") as fh:
            fh.write(b"abc")
        self.assertEqual(make_release.sha256_of(path), hashlib.sha256(b"abc").hexdigest())

    def test_main_refuses_version_mismatch(self):
        with mock.patch.object(make_release, "read_version", side_effect=["1.0.0", "2.0.0"]):
            with self.assertRaises(SystemExit) as cm:
                make_release.main()
        self.assertIn("版本号不一致", str(cm.exception))


if __name__ == "__main__":
    unittest.main()