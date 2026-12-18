# -*- coding: utf-8 -*-
"""v2.1.0 回归测试：托盘「握手拆分」子菜单。

运行：python tests/test_v21.py
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import github_accelerator as ga  # noqa: E402
import tray  # noqa: E402
from handshake import SPLIT_STRATEGIES  # noqa: E402


class SplitMenuItems(unittest.TestCase):
    def test_covers_every_strategy(self):
        """子菜单必须覆盖 handshake 里定义的全部策略，新增策略时不会漏在托盘之外。"""
        keys = [key for key, _label, _checked in tray.SPLIT_MENU]
        self.assertEqual(sorted(keys), sorted(SPLIT_STRATEGIES))

    def test_only_current_is_checked(self):
        for current in SPLIT_STRATEGIES:
            items = tray.split_menu_items(current)
            checked = [menu_id for menu_id, _label, is_checked in items if is_checked]
            self.assertEqual(checked, [tray.ID_SPLIT[current]])

    def test_unknown_current_checks_nothing(self):
        self.assertFalse(any(checked for _id, _label, checked in tray.split_menu_items("")))

    def test_ids_are_unique_and_mapped_back(self):
        ids = [tray.ID_SPLIT[key] for key in SPLIT_STRATEGIES]
        self.assertEqual(len(ids), len(set(ids)))
        for key in SPLIT_STRATEGIES:
            self.assertEqual(tray._SPLIT_BY_ID[tray.ID_SPLIT[key]], key)

    def test_labels_are_short_enough_for_tray(self):
        # 托盘菜单不换行：过长会被系统截断、看不出区别
        for _key, menu_id, label in tray.SPLIT_MENU:
            self.assertLessEqual(len(label), 20, f"托盘菜单项过长：{label}")
            self.assertTrue(menu_id >= 1005)


class TrayIconCallbacks(unittest.TestCase):
    def test_split_callbacks_are_optional(self):
        """旧调用方式（不传 on_split / split_strategy）不能崩，子菜单只是都不打勾。"""
        icon = tray.TrayIcon("icon.ico", "tip", on_show=lambda: None, on_toggle=lambda: None,
                             on_quit=lambda: None, is_on=lambda: False)
        self.assertIsNone(icon.on_split)
        self.assertIsNone(icon.split_strategy)

    def test_split_callbacks_are_kept(self):
        seen = []
        icon = tray.TrayIcon("icon.ico", "tip", on_show=lambda: None, on_toggle=lambda: None,
                             on_quit=lambda: None, is_on=lambda: False,
                             on_split=seen.append, split_strategy=lambda: "sni")
        self.assertEqual(icon.split_strategy(), "sni")
        # 模拟菜单回调：选中 sni 的菜单项
        icon.on_split("sni")
        self.assertEqual(seen, ["sni"])


class FakeUser32:
    """把托盘用到的几个 Win32 调用换成内存记录，不需要真的弹菜单。"""

    def __init__(self, choose: int):
        self.choose = choose
        self.menus: dict[str, list[tuple[int, object, str]]] = {}
        self.destroyed: list[str] = []
        self._seq = 0

    def CreatePopupMenu(self) -> str:
        self._seq += 1
        handle = f"menu{self._seq}"
        self.menus[handle] = []
        return handle

    def AppendMenuW(self, menu, flags, item, text) -> bool:
        self.menus[menu].append((int(flags), item, text))
        return True

    def DestroyMenu(self, menu) -> None:
        self.destroyed.append(menu)

    def GetCursorPos(self, _ref) -> bool:
        return True

    def SetForegroundWindow(self, _hwnd) -> bool:
        return True

    def PostMessageW(self, _hwnd, _msg, _wparam, _lparam) -> bool:
        return True

    def TrackPopupMenu(self, *_args) -> int:
        return self.choose


class TrayMenuStructure(unittest.TestCase):
    """真的走一遍 _show_menu：校验「握手拆分」是子菜单、当前策略打勾、点击后回调正确策略键。"""

    def _build(self, current: str, choose: int):
        seen = []
        icon = tray.TrayIcon("icon.ico", "tip", on_show=lambda: None, on_toggle=lambda: None,
                             on_quit=lambda: None, is_on=lambda: False,
                             on_split=seen.append, split_strategy=lambda: current)
        icon.hwnd = 1
        fake = FakeUser32(choose)
        original = tray.user32
        tray.user32 = fake
        try:
            icon._show_menu()
        finally:
            tray.user32 = original
        return fake, seen

    def test_split_submenu_is_checked_and_dispatched(self):
        fake, seen = self._build("sni", tray.ID_SPLIT["sni"])
        parent = fake.menus["menu1"]
        popup = [item for item in parent if int(item[0]) & tray.MF_POPUP]
        self.assertEqual(len(popup), 1)
        self.assertEqual(popup[0][2], "握手拆分")
        sub_items = fake.menus[popup[0][1]]
        checked = [text for flags, _item, text in sub_items if flags & tray.MF_CHECKED]
        self.assertEqual(checked, ["按 SNI 域名边界切分"])
        self.assertEqual(seen, ["sni"])

    def test_choosing_classic_dispatches_classic(self):
        fake, seen = self._build("multi", tray.ID_SPLIT["classic"])
        self.assertEqual(seen, ["classic"])
        # 只销毁父菜单：子菜单挂在其下，会随父菜单一起释放（重复销毁同一菜单是未定义行为）
        self.assertEqual(fake.destroyed, ["menu1"])


class SplitSettingWiring(unittest.TestCase):
    def test_menu_ids_do_not_collide_with_existing_commands(self):
        reserved = {tray.ID_SHOW, tray.ID_TOGGLE, tray.ID_QUIT, tray.ID_RETEST}
        self.assertFalse(reserved & set(tray.ID_SPLIT.values()))

    def test_runtime_setting_is_what_gui_switches(self):
        """界面 / 托盘改的是主程序的运行期设置：改完 ga.SPLIT_STRATEGY 立即反映到探测与转发。"""
        original = ga.SPLIT_STRATEGY
        try:
            ga.SPLIT_STRATEGY = "multi"
            self.assertEqual(tray.split_menu_items(ga.SPLIT_STRATEGY)[2][2], True)
        finally:
            ga.SPLIT_STRATEGY = original


if __name__ == "__main__":
    unittest.main()
