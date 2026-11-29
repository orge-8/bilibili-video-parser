"""v1.1.0 插件层回归：时间解析、清晰度标签、布尔解析、命令互不抢占。

命令正则那两条是本文件的核心 —— 新增 `/bili zoom` 时最容易踩的坑
不是逻辑写错，而是**旧命令的正则把它吃掉了**（`/bili .+` 会匹配一切）。
"""
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import plugin as P  # noqa: E402


class TestParseTimePoint:
    def test_plain_seconds(self):
        assert P.parse_time_point("90") == 90.0
        assert P.parse_time_point("72.5") == 72.5
        assert P.parse_time_point(30) == 30.0

    def test_mm_ss(self):
        assert P.parse_time_point("1:12") == 72.0
        assert P.parse_time_point("12:30") == 750.0

    def test_hh_mm_ss(self):
        assert P.parse_time_point("1:02:03") == 3723.0

    def test_fullwidth_colon(self):
        assert P.parse_time_point("1：12") == 72.0

    def test_rejects_garbage(self):
        for bad in ("", None, "abc", "1:2:3:4", "-5", "1:-2", "12; rm -rf /"):
            assert P.parse_time_point(bad) is None, bad


class TestParseTimeRange:
    def test_single_point(self):
        assert P.parse_time_range("1:12") == (72.0, None)

    def test_dash_range(self):
        assert P.parse_time_range("12:30-12:35") == (750.0, 755.0)

    def test_tilde_and_cjk_separators(self):
        assert P.parse_time_range("1:12~1:20") == (72.0, 80.0)
        assert P.parse_time_range("90到120") == (90.0, 120.0)

    def test_reversed_normalized(self):
        assert P.parse_time_range("120-90") == (90.0, 120.0)

    def test_invalid_returns_none(self):
        assert P.parse_time_range("abc-def") is None
        assert P.parse_time_range("") is None


class TestQualityLabel:
    @pytest.mark.parametrize("h,expected", [
        (1080, "1080P"), (1440, "1080P"), (720, "720P"),
        (480, "480P"), (360, "360P"), (0, "未知清晰度"),
    ])
    def test_height_mapping(self, h, expected):
        assert P.quality_label(h) == expected

    def test_degraded_suffix(self):
        """未登录被降级时，标签必须让用户一眼看到 —— 这是 Q2 的硬要求。"""
        assert P.quality_label(480, degraded=True) == "480P·未登录"
        assert P.quality_label(1080, degraded=False) == "1080P"


class TestAsBool:
    @pytest.mark.parametrize("value", [True, "true", "True", "1", 1, "yes", "是", "on"])
    def test_truthy(self, value):
        assert P._as_bool(value) is True

    @pytest.mark.parametrize("value", [False, "false", "0", 0, "no", "否", "", None])
    def test_falsy(self, value):
        assert P._as_bool(value) is False

    def test_unknown_falls_back(self):
        assert P._as_bool("maybe", default=True) is True
        assert P._as_bool("maybe", default=False) is False


class TestCommandRegexNoCollision:
    """`/bili zoom …` 必须只被 bili_zoom 命中，`/bili BV…` 只被 bili_parse 命中。"""

    @pytest.mark.parametrize("text", [
        "/bili zoom 1:12", "/bili zoom 12:30-12:35", "／bili zoom 90",
    ])
    def test_zoom_matched_by_zoom_only(self, text):
        assert re.match(P._RE_CMD_BILL_ZOOM, text), f"bili_zoom 未命中 {text}"
        assert re.match(P._RE_CMD_BILI, text) is None, (
            f"bili_parse 也命中了 {text} —— 旧命令会抢走新命令")

    @pytest.mark.parametrize("text", [
        "/bili BV1fq4y1u7nC", "/bili https://www.bilibili.com/video/BV1fq4y1u7nC",
        "/bili av12345",
    ])
    def test_parse_matched_by_parse_only(self, text):
        assert re.match(P._RE_CMD_BILI, text), f"bili_parse 未命中 {text}"
        assert re.match(P._RE_CMD_BILL_ZOOM, text) is None

    def test_zoom_prefix_does_not_leak_into_parse(self):
        """`/bili zoomer` 这种不是 zoom 命令，应回落到普通解析。"""
        assert re.match(P._RE_CMD_BILI, "/bili zoomer") is not None
        assert re.match(P._RE_CMD_BILL_ZOOM, "/bili zoomer") is None


def _window_host(max_sec=60):
    """造一个只带 config 的宿主。

    `BilibiliVideoParserPlugin.config` 是**只读 property**（SDK 从 `_config` 取），
    不能直接赋值；用子类类属性遮蔽它，既能测到方法又不触碰 SDK 生命周期。
    """
    class _Z:
        window_max_sec = max_sec

    class _C:
        zoom = _Z()

    class _Host(P.BilibiliVideoParserPlugin):
        config = _C()

    return _Host.__new__(_Host)


class TestZoomWindow:
    def test_default_span_from_config(self):
        p = _window_host(60)
        begin, finish = p._zoom_window({"duration": 600}, 100, None)
        assert begin == 100 and finish == 160

    def test_clamped_to_duration(self):
        p = _window_host(60)
        begin, finish = p._zoom_window({"duration": 91}, 85, 200)
        assert finish <= 91

    def test_beyond_duration_pulls_back(self):
        p = _window_host(60)
        begin, finish = p._zoom_window({"duration": 91}, 999, None)
        assert begin < 91 and finish <= 91 and finish > begin

    def test_span_capped_by_config(self):
        p = _window_host(10)
        begin, finish = p._zoom_window({"duration": 600}, 100, 400)
        assert finish - begin == 10, "单次回看覆盖时长必须受 window_max_sec 约束"
