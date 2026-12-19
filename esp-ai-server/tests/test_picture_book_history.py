"""绘本"先播历史、找不到再生成"的入口逻辑。

覆盖三件事：
1. 主题匹配（用户点名的书能不能找出来，不相干的主题不能被误当成命中）；
2. "要新的"意图识别（重新生成 vs 再听一遍）；
3. 播放脚本里翻页等的是"真播完"信号，不是按字数估算。
"""
from __future__ import annotations

import pytest

from src.plugins.picture_book import book as book_mod
from src.plugins.picture_book import plugin as pb

BOOKS = [
    {"slug": "bk_1217_045715", "title": "小熊的蜂蜜罐", "topic": "小熊 蜂蜜",
     "page_count": 4},
    {"slug": "bk_1217_043000", "title": "小猫找月亮", "topic": "小猫 月亮",
     "page_count": 5},
]


class TestMatchHistory:
    def test_exact_keyword_hits(self):
        assert pb._pick_history_book(BOOKS, "小熊")["slug"] == "bk_1217_045715"
        assert pb._pick_history_book(BOOKS, "月亮")["slug"] == "bk_1217_043000"

    def test_sentence_with_keyword_hits(self):
        """整句里带主角名也要能命中（用户就是这么说话的）。"""
        assert pb._pick_history_book(
            BOOKS, "讲个小熊的绘本")["slug"] == "bk_1217_045715"
        assert pb._pick_history_book(
            BOOKS, "我想听小猫找月亮")["slug"] == "bk_1217_043000"

    def test_unrelated_topic_misses(self):
        """没听过的主题必须返回 None —— 否则会拿一本不相干的书糊弄用户。"""
        assert pb._pick_history_book(BOOKS, "恐龙") is None
        assert pb._pick_history_book(BOOKS, "宇宙飞船") is None

    def test_empty_topic_plays_latest(self):
        """没指定主题 = 放最近做的那本。"""
        assert pb._pick_history_book(BOOKS, "")["slug"] == "bk_1217_045715"
        assert pb._pick_history_book(BOOKS, "随便讲个")["slug"] == "bk_1217_045715"

    def test_no_history(self):
        assert pb._pick_history_book([], "小熊") is None

    def test_untitled_legacy_book_still_listed(self):
        """老格式没有 .json：标题可能为空，不能因此崩或误命中。"""
        legacy = [{"slug": "bk_1216_200000", "title": "", "topic": ""}]
        assert pb._pick_history_book(legacy, "小熊") is None
        assert pb._pick_history_book(legacy, "")["slug"] == "bk_1216_200000"


class TestNewIntent:
    @pytest.mark.parametrize("topic", [
        "重新生成一个", "给我编个新的", "换一个", "再来一本小熊的", "重做一本",
    ])
    def test_explicit_new(self, topic):
        assert pb._wants_new_book(topic) is True

    @pytest.mark.parametrize("topic", [
        "讲个小熊的故事", "我想听小猫", "再讲一遍", "有没有睡前故事", "",
    ])
    def test_replay_is_not_new(self, topic):
        assert pb._wants_new_book(topic) is False


class TestPlayerScript:
    def _script(self) -> str:
        return book_mod.build_script(
            {"title": "小熊的蜂蜜罐", "pages": [
                {"text": "小熊出发了。", "bg": 0x101A2B, "image_url": "",
                 "image_data_path": "/sdcard/books/x_p1.b64"},
            ]}, "http://esp.zlovey.top", "bk_x")

    def test_page_turn_waits_for_real_audio_end(self):
        """翻页必须问服务端"播完了吗"，不能再按字数 nap 估时。"""
        script = self._script()
        assert "picture_book_page_audio" in script
        assert "nap(" not in script
        assert "ai.tts(" not in script

    def test_announces_finish(self):
        """最后一页之后要明确播"读完了"，不能静默回桌面。"""
        assert "读完啦" in self._script()

    def test_keeps_images_for_replay(self):
        """不能再像旧版那样播完就删插画——历史绘本重放要靠它们。"""
        script = self._script()
        assert "drop_files" not in script
        assert "drop_orphan_files" in script
