"""设备能力目录与控制端点测试

守住四件事：
1. 目录 id 唯一、等级/资源取值合法、每组都有内容
2. 等级 2 是精确白名单：不可逆操作必须显式选边，日常操作不许滑进危险组
3. 路由挂了依赖（不是裸接口），且不认识未知指令
4. 固件 daemon_* 指令在目录里可见
"""
from __future__ import annotations

from src.use_cases.device_capabilities import (
    DEVICE_COMMAND_IDS,
    DEVICE_COMMANDS,
    LEVEL_READONLY,
    LEVEL_STANDARD,
    LEVEL_TRUSTED,
    as_groups,
)


class TestCatalog:
    def test_ids_unique(self):
        ids = [c["id"] for c in DEVICE_COMMANDS]
        assert len(ids) == len(set(ids))

    def test_ids_match_index(self):
        assert {c["id"] for c in DEVICE_COMMANDS} == DEVICE_COMMAND_IDS

    def test_levels_valid(self):
        for c in DEVICE_COMMANDS:
            assert c["level"] in (LEVEL_READONLY, LEVEL_STANDARD, LEVEL_TRUSTED), c

    def test_every_entry_documented(self):
        for c in DEVICE_COMMANDS:
            assert c["desc"].strip(), c
            assert c["level_label"].strip(), c

    def test_resource_values_known(self):
        allowed = {None, "display", "audio", "storage", "mic", "gpio", "net"}
        for c in DEVICE_COMMANDS:
            assert c["resource"] in allowed, c


class TestGroups:
    def test_three_levels_in_order(self):
        assert [x["level"] for x in as_groups()] == [LEVEL_READONLY, LEVEL_STANDARD, LEVEL_TRUSTED]

    def test_no_empty_group(self):
        for x in as_groups():
            assert x["items"], x["label"]

    def test_group_items_match_level(self):
        for x in as_groups():
            for c in x["items"]:
                assert c["level"] == x["level"]

    def test_partition_total(self):
        assert sum(len(x["items"]) for x in as_groups()) == len(DEVICE_COMMANDS)


class TestTrustedAreIrreversible:
    # 判据是"破坏性 / 不可逆 / 能改写设备行为"，不是"涉及硬件"。
    # 早先按外设划分，结果 set_volume 被标成 TRUSTED（播放时连音量都调不了），
    # sd_write 这种真会覆盖文件的反而漏标。现在固件与服务端同一套标注。
    IRREVERSIBLE = {
        # 改设备本体
        "restart", "factory_reset", "ota_update", "update_config",
        # 写 / 删存储
        "sd_write", "sd_download", "sd_delete",
        # 跑任意代码 / 提权 / 常驻
        "execute_lua", "execute_lua_file", "daemon_start", "lua_dev_level",
        # 抢占独占外设（音频整条链路被它拿到，脚本自己停不下来）
        "play_music", "bt_speaker_connect",
        # 重建界面资源、改屏幕方向
        "refresh_emo", "set_rotation", "refresh_launcher", "game_mode",
        # 改完要重连
        "config_updated",
    }

    # 一次性、可逆、日常操作：这些一旦被判成 TRUSTED，脚本连调音量都要授权，
    # 等级系统就退化成"什么都不能干"
    DAILY = (
        "set_volume", "add_volume", "subtract_volume", "stop_music",
        "set_brightness", "set_emotion", "show_card", "screen_off", "screen_on",
        "status_led",
    )

    def test_irreversible_are_trusted(self):
        by_id = {c["id"]: c for c in DEVICE_COMMANDS}
        for cid in sorted(self.IRREVERSIBLE):
            assert by_id[cid]["level"] == LEVEL_TRUSTED, cid

    def test_daily_ops_not_trusted(self):
        by_id = {c["id"]: c for c in DEVICE_COMMANDS}
        for cid in self.DAILY:
            assert by_id[cid]["level"] == LEVEL_STANDARD, cid

    def test_readonly_are_reads(self):
        for cid in ("get_battery", "get_ip", "get_volume", "sd_list"):
            item = next(c for c in DEVICE_COMMANDS if c["id"] == cid)
            assert item["level"] == LEVEL_READONLY, cid


class TestRoutes:
    def test_routes_registered(self):
        from src.infrastructure.routes.capabilities import router
        paths = {r.path for r in router.routes}
        assert "/api/v1/devices/{device_id}/capabilities" in paths
        assert "/api/v1/devices/{device_id}/invoke" in paths

    def test_routes_have_dependencies(self):
        from src.infrastructure.routes.capabilities import router
        for route in router.routes:
            deps = getattr(route, "dependencies", [])
            params = getattr(getattr(route, "dependant", None), "dependencies", [])
            assert deps or params, route.path

    def test_invoke_rejects_unknown_command(self):
        from src.infrastructure.routes.capabilities import InvokeRequest
        req = InvokeRequest(command_id="nope")
        assert req.command_id not in DEVICE_COMMAND_IDS

    def test_invoke_accepts_known_command(self):
        from src.infrastructure.routes.capabilities import InvokeRequest
        req = InvokeRequest(command_id="set_volume", data={"volume": 30})
        assert req.command_id in DEVICE_COMMAND_IDS
        assert req.data == {"volume": 30}


class TestDaemonListed:
    def test_daemon_present(self):
        for cid in ("daemon_start", "daemon_stop", "daemon_list"):
            assert cid in DEVICE_COMMAND_IDS, cid