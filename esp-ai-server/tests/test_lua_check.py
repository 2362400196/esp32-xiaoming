"""app_factory 的 Lua 离线校验：不能误杀硬件类应用，也不能放过写错的。

背景：guide.md 补上 gpio/i2c/uart/adc 等模块后，模型开始写硬件应用。
这些模块的 `new()` 在设备上返回对象（i2c bus、uart dev…），桩环境里只能
返回空值，紧接着的 `dev:read()` 就是"对 nil 索引"——正确代码会被判错，
模型怎么改都过不了。所以用到设备对象模块时只做语法 + 白名单检查。
"""
from __future__ import annotations

from src.plugins.app_factory import lua_check


UI_APP = """
local lvgl = require("lvgl")
local keys = require("keys")
local delay = require("delay")
local W = lvgl.disp_hor_res()
local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_size(root, W, W)
local t = lvgl.label(root)
lvgl.label_set_text(t, "hi")
while keys.game() do
    local k = keys.poll()
    if k == "a" then lvgl.label_set_text(t, "A") end
    delay.delay_ms(40)
end
"""

I2C_APP = """
local i2c = require("i2c")
local keys = require("keys")
local delay = require("delay")
local lvgl = require("lvgl")
local bus = i2c.new(0, 8, 9, 100000)
local dev = bus:device(0x3C)
local label = lvgl.label(lvgl.scr_act())
while keys.game() do
    local b = dev:read_byte(0x00)
    lvgl.label_set_text(label, tostring(b))
    delay.delay_ms(40)
end
"""


class TestAllowedModules:
    def test_all_registered_modules_pass_whitelist(self):
        for name in sorted(lua_check.ALLOWED_MODULES):
            code = f'local m = require("{name}")\n'
            assert lua_check.check_modules(code) is None, name

    def test_unknown_module_is_rejected(self):
        err = lua_check.check_modules('local x = require("display")\n')
        assert err and "display" in err
        # 提示里要把可用模块列全，模型才知道该换成什么
        assert "lvgl" in err and "i2c" in err

    def test_cannot_require_own_file(self):
        err = lua_check.check_modules('local x = require("helper")\n')
        assert err is not None


class TestVerify:
    def test_ui_app_passes(self):
        assert lua_check.verify(UI_APP) is None

    def test_device_app_not_killed_by_stub(self):
        """i2c 应用在桩环境里跑不了，但必须放行。"""
        assert "i2c" in lua_check.required_modules(I2C_APP)
        assert lua_check.verify(I2C_APP) is None

    def test_syntax_error_still_caught_for_device_app(self):
        broken = I2C_APP.replace("while keys.game() do", "while keys.game() do do")
        err = lua_check.verify(broken)
        assert err and "语法" in err

    def test_unknown_module_still_caught_for_device_app(self):
        bad = I2C_APP.replace('require("i2c")', 'require("i2c2")')
        err = lua_check.verify(bad)
        assert err and "i2c2" in err

    def test_missing_delay_is_caught_for_ui_app(self):
        """纯界面应用没有 delay → 试跑超时（设备上会卡死看门狗）。"""
        code = UI_APP.replace("    delay.delay_ms(40)\n", "")
        err = lua_check.verify(code, frames=5, timeout=5.0)
        assert err is not None


class TestDeviceModulesSet:
    def test_void_modules_still_smoke_run(self):
        """gpio/led/sound 不返回设备对象，应该继续跑桩（能抓到运行期错误）。"""
        for name in ("gpio", "led", "sound"):
            assert name not in lua_check.DEVICE_MODULES

    def test_object_modules_are_skipped(self):
        for name in ("i2c", "uart", "adc", "ledc", "pcnt", "rmt", "mcpwm",
                     "touch", "environmental_sensor", "sci"):
            assert name in lua_check.DEVICE_MODULES
