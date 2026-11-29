"""v1.3.2 单点回看回归：`from == to` 必须落在那一秒上。

真机（2026-11-28 22:08）暴露的矛盾：用户说「只取 2:40 的」，模型传的参数完全正确
（`from=160, to=160`），返回的却是 `02:40~03:40`，三帧落在 02:45 / 03:05 / 03:35
——没有一帧是 2:40。

两处根因：
1. `plugin._zoom_window` 把 `from == to` 当成「没给结束时间」，走 `begin + max_span`
   分支补满 60 秒窗口；
2. `frame_zoom.zoom` 的 `cells` 是固定值，1 秒跨度内也取 3 帧，内容几乎相同
   （真机那次第 2、3 帧描述逐字一致），白付取帧与 VLM 描述。

这里守三条不可退化的线：
- 单点请求的跨度必须小（不是整窗），且落在片长内；
- `end=None` 的原有语义（补满一个窗）不能被顺手改掉；
- 跨度不足以支撑 N 个看点时，取帧数必须收敛。
"""
import asyncio
import sys
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import frame_zoom  # noqa: E402
import plugin as plugin_module  # noqa: E402

URL = "https://example.bilivideo.com/x.m4s"


def _window(start, end, duration=221.0, max_span=60.0):
    """直接调 `_zoom_window`（实例方法但只用 self.config.zoom）。"""

    class _Cfg:
        window_max_sec = max_span

    class _Self:
        config = type("C", (), {"zoom": _Cfg()})()

    return plugin_module.BilibiliVideoParserPlugin._zoom_window(
        _Self(), {"duration": duration}, start, end)


class TestPointWindow:
    def test_from_equals_to_yields_tiny_span(self):
        begin, finish = _window(160.0, 160.0)
        assert begin == 160.0
        assert finish - begin == pytest.approx(plugin_module._POINT_SPAN_SEC)
        assert finish <= 161.0, "单点不能被扩成整窗"

    def test_to_before_from_treated_as_point(self):
        """`to < from` 同样是「就要这一秒」，不能变成 60 秒。"""
        begin, finish = _window(160.0, 150.0)
        assert finish - begin == pytest.approx(plugin_module._POINT_SPAN_SEC)

    def test_none_end_still_fills_window(self):
        """`end=None` 的语义保持不变：补满一个窗长。"""
        begin, finish = _window(100.0, None, max_span=30.0)
        assert (begin, finish) == (100.0, 130.0)

    def test_span_capped_by_max_window(self):
        begin, finish = _window(10.0, 200.0, max_span=30.0)
        assert finish - begin == pytest.approx(30.0)

    def test_normal_window_untouched(self):
        begin, finish = _window(156.0, 166.0)
        assert (begin, finish) == (156.0, 166.0)

    def test_point_near_tail_stays_in_range(self):
        """片尾附近单点：不能越过 duration，也不能退化成零跨度。"""
        begin, finish = _window(220.9, 220.9, duration=221.0)
        assert begin <= finish <= 221.0
        assert finish > begin

    def test_point_beyond_duration_clamped(self):
        begin, finish = _window(500.0, 500.0, duration=221.0)
        assert begin <= finish <= 221.0
        assert finish > begin


def _jpeg_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (64, 36), (12, 120, 200)).save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture
def fake_ffmpeg(monkeypatch):
    """让取帧恒成功，并记录被请求的时刻。"""
    got: list[float] = []

    async def fake_run(args, timeout):
        got.append(float(args[args.index("-ss") + 1]))
        return _jpeg_bytes()

    monkeypatch.setattr(frame_zoom, "_run_ffmpeg", fake_run)
    return got


class TestCellsConvergence:
    """跨度不支持 N 个看点时，取帧数必须收敛。"""

    def _zoom(self):
        zoom = frame_zoom.FrameZoom(ffmpeg_path="/fake/ffmpeg")
        zoom._probe = (True, "fake ffmpeg")   # 跳过真实探测
        return zoom

    def test_point_span_takes_single_frame(self, fake_ffmpeg):
        result = asyncio.run(self._zoom().zoom(URL, 160.0, 160.2, cells=3))
        assert result.ok is True
        assert len(result.frames) == 1, "0.2 秒跨度取 3 帧只会得到 3 张重复图"

    def test_wide_span_keeps_requested_cells(self, fake_ffmpeg):
        result = asyncio.run(self._zoom().zoom(URL, 150.0, 160.0, cells=3))
        assert len(result.frames) == 3

    def test_one_and_a_half_second_takes_one(self, fake_ffmpeg):
        """int(1.5) == 1 → 只取 1 帧（跨度不足以支撑 2 个看点）。"""
        result = asyncio.run(self._zoom().zoom(URL, 160.0, 161.5, cells=3))
        assert len(result.frames) == 1

    def test_cells_never_exceeds_six(self, fake_ffmpeg):
        result = asyncio.run(self._zoom().zoom(URL, 100.0, 160.0, cells=99))
        assert len(result.frames) == 6
