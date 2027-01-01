"""Direct game key and tap sequences for the official PC client."""
import ctypes
import json
import re
from contextlib import contextmanager
from f07_input import (
    AfaHotkeys, ArknightsInput, Hotkey, VK_MAP, Point, _INPUT, _KEYBDINPUT,
    INPUT_KEYBOARD, KEYEVENTF_KEYUP, POINTER_FLAG_DOWN, POINTER_FLAG_INRANGE,
    POINTER_FLAG_INCONTACT, POINTER_FLAG_UPDATE, POINTER_FLAG_UP, precise_sleep,
)


def game_settings():
    import winreg
    common, keys = {}, {}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Hypergryph\Arknights") as root:
            for i in range(winreg.QueryInfoKey(root)[1]):
                name, raw, _ = winreg.EnumValue(root, i)
                if not name.startswith(("KEYBOARD_SETTING_V", "common_setting_h")):
                    continue
                data = json.loads(raw.rstrip(b"\0").decode("utf-8-sig") if isinstance(raw, bytes) else raw)
                if name.startswith("common_setting_h"):
                    common = data
                else:
                    def collect(obj):
                        if isinstance(obj, dict):
                            for k, v in obj.items():
                                if k in ("pauseBattle", "releaseSkill", "retreatChar") and isinstance(v, dict):
                                    keys[k] = v.get("keyId")
                                else:
                                    collect(v)
                        elif isinstance(obj, list):
                            for v in obj:
                                collect(v)
                    collect(data)
    except FileNotFoundError:
        pass
    return common, keys


def game_keys(mapping):
    def resolve(name, default):
        label = re.sub(r"^(alpha|key)", "", mapping.get(name, default) or "", flags=re.I).upper()
        if label not in VK_MAP or label in ("F8", "F9", "ESC", "ESCAPE"):
            raise ValueError(f"游戏按键 {name} 无法直接使用，请检查设置或使用外置 AFA")
        return Hotkey("key", VK_MAP[label], label)

    esc = Hotkey("key", 27, "Esc")
    pause = resolve("pauseBattle", "Space")
    skill = resolve("releaseSkill", "E")
    retreat = resolve("retreatChar", "Q")
    if len({pause.code, skill.code, retreat.code}) != 3:
        raise ValueError("游戏暂停、技能和撤退键不能重复")
    return AfaHotkeys(esc, pause, pause, skill, retreat, source="内置操作", step_delay=30)


class DirectInput(ArknightsInput):
    def __init__(self):
        super().__init__(game_keys({}))
        self.wait = precise_sleep
        try:
            self.prepare()
        except (OSError, ValueError) as exc:
            self.settings_error = str(exc)

    def prepare(self):
        self.hotkeys = game_keys(game_settings()[1])
        self.settings_error = ""

    def _check(self):
        if self.guard:
            self.guard()

    def _key(self, key, down):
        ev = _INPUT(type=INPUT_KEYBOARD)
        ev.u.ki = _KEYBDINPUT(wVk=key.code, wScan=self._u32.MapVirtualKeyW(key.code, 0),
                              dwFlags=0 if down else KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
        self._send_input(ev)

    @contextmanager
    def _hold(self, key):
        self._check()
        self._key(key, True)
        try:
            yield
        finally:
            self._key(key, False)

    def pause_battle(self):
        with self._hold(self.hotkeys.press_pause):
            self.wait(0.050)

    def resume_battle(self):
        with self._hold(self.hotkeys.release_pause):
            self.wait(0.050)

    def step_1x(self):
        # AFA's 30ms is the offset of the second key-down, not the duration
        # of the entire gesture. Both releases must happen even after F8.
        pause = self.hotkeys.release_pause
        pressed = False
        try:
            with self._hold(self.hotkeys.press_pause):
                self.wait(self.hotkeys.step_delay / 1000)
                self._check()
                self._key(pause, True)
                pressed = True
                self.wait(0.050)
        finally:
            if pressed:
                self._key(pause, False)

    def _tap(self, point):
        self._check()
        self._last_touch = point
        flags = POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT
        self._inject_touch(point, flags | POINTER_FLAG_DOWN)
        self._down = True
        try:
            self._inject_touch(point, flags | POINTER_FLAG_UPDATE)
            self._inject_touch(point, POINTER_FLAG_UP)
            self._down = False
        finally:
            self.release_touch_if_down()

    def tap_card(self, geom, position):
        if not (0 <= position.x < geom.width and 0 <= position.y < geom.height):
            raise ValueError("卡片坐标超出游戏窗口")
        self._tap(geom.client_to_screen(position))

    def select_action(self, geom, position, skill):
        if not (0 <= position.x < geom.width and 0 <= position.y < geom.height):
            raise ValueError("干员坐标超出游戏窗口")
        target = geom.client_to_screen(position)
        # The original PC sequence alternates two distinct points on the
        # pause button around a tap on the unit, all within the same tick.
        def button(x):
            return geom.client_to_screen(Point(int(geom.width*x), int(geom.height*0.07)))
        self._tap(button(0.94))
        self._tap(target)
        self._tap(button(0.965))
        self.wait(0.050)
        with self._hold(self.hotkeys.pause_skill if skill else self.hotkeys.pause_retreat):
            self.set_cursor_pos(target)
            self.wait(0.050)

    def pause_skill(self):
        raise RuntimeError("内置技能需要目标格子")

    def pause_retreat(self):
        raise RuntimeError("内置撤退需要目标格子")
