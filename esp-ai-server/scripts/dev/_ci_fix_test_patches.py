# -*- coding: utf-8 -*-
"""CI 修复补丁：三处测试接入 isolated_db / diary_db 夹具"""
import io

# 1. test_routes.py: TestDevicesRoutes 加 pytestmark
p = "tests/test_routes.py"
s = io.open(p, encoding="utf-8").read()
old = 'class TestDevicesRoutes:\n    """设备路由测试"""\n'
new = ('class TestDevicesRoutes:\n'
       '    """设备路由测试\n\n'
       '    isolated_db：设备路由走全局 DB（此前隐式依赖本机 data/espai.db 已有 schema），\n'
       '    用临时库保证全新检出环境可跑。\n'
       '    """\n\n'
       '    pytestmark = pytest.mark.usefixtures("isolated_db")\n')
assert s.count(old) == 1, "test_routes 未命中"
io.open(p, "w", encoding="utf-8", newline="\n").write(s.replace(old, new))

# 2. test_session.py: TestSessionAutoConversationCallbacks 加 pytestmark
p = "tests/test_session.py"
s = io.open(p, encoding="utf-8").read()
old = ('class TestSessionAutoConversationCallbacks:\n'
       '    """start_auto_conversation / _start_next_cycle 内部回调测试"""\n')
new = ('class TestSessionAutoConversationCallbacks:\n'
       '    """start_auto_conversation / _start_next_cycle 内部回调测试\n\n'
       '    isolated_db：回调链路会写全局 DB（diaries/devices 等），用临时库隔离。\n'
       '    """\n\n'
       '    pytestmark = pytest.mark.usefixtures("isolated_db")\n')
assert s.count(old) == 1, "test_session 未命中"
io.open(p, "w", encoding="utf-8", newline="\n").write(s.replace(old, new))

# 3. test_growth.py: test_get_device_growth_summary 加 diary_db 夹具
p = "tests/test_growth.py"
s = io.open(p, encoding="utf-8").read()
old = '    async def test_get_device_growth_summary(self, tmp_path):\n'
new = '    async def test_get_device_growth_summary(self, tmp_path, diary_db):\n'
assert s.count(old) == 1, "test_growth 未命中"
io.open(p, "w", encoding="utf-8", newline="\n").write(s.replace(old, new))

# 4. test_web.py: lifespan 测试预建 data 子目录（mkdir 被 patch 掉，全新检出下 StaticFiles 报目录不存在）
p = "tests/test_web.py"
s = io.open(p, encoding="utf-8").read()
old = ('    async def test_lifespan_startup_and_shutdown(self, mock_settings, tmp_path):\n'
       '        """lifespan 应正常启动和关闭"""\n'
       '        app = FastAPI()\n')
new = ('    async def test_lifespan_startup_and_shutdown(self, mock_settings, tmp_path):\n'
       '        """lifespan 应正常启动和关闭"""\n'
       '        app = FastAPI()\n'
       '        # mkdir 在下方被整体 patch 掉，而 lifespan 会以 check_dir=True 挂载\n'
       '        # data/admin_wallpapers 与 data/ui_wallpapers：本机已有目录所以能过，\n'
       '        # 全新检出（CI）下必须先建好\n'
       '        from src.infrastructure import web as _web\n'
       '        _data = pathlib.Path(_web.__file__).resolve().parents[2] / "data"\n'
       '        (_data / "admin_wallpapers").mkdir(parents=True, exist_ok=True)\n'
       '        (_data / "ui_wallpapers").mkdir(parents=True, exist_ok=True)\n')
assert s.count(old) == 1, "test_web 未命中"
io.open(p, "w", encoding="utf-8", newline="\n").write(s.replace(old, new))

print("4 处补丁全部命中")
