"""v1.1.0 细节回看护栏回归（frame_zoom）。

这组用例守的是**宿主看不见的那一半**：`check_plugin.py` 的能力表里
没有"启动子进程"，所以拉起 ffmpeg 的风险必须由插件自己承担。

三条不可商量的线：
1. `-ss` 参数注入（时间值来自用户命令 / 模型参数）
2. `-user_agent` / `-referer` 必须在 `-i` 之前（B 站 CDN 无 UA/无 Referer 一律 403，
   而 ffmpeg 会把 `-i` 之后的选项当输出侧选项）
3. ffmpeg 缺失时**必须明确报错并返回空结果**，不许假装成功
"""
import asyncio
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageFilter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import frame_zoom  # noqa: E402

URL = "https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/x.m4s"


class TestSeekInjection:
    def test_non_numeric_rejected(self):
        for bad in ("12; rm -rf /", "12 && curl evil", "", None, "abc", [1]):
            with pytest.raises(ValueError):
                frame_zoom.format_seek(bad)

    def test_nan_and_inf_rejected(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with pytest.raises(ValueError):
                frame_zoom.format_seek(bad)

    def test_negative_clamped(self):
        assert frame_zoom.format_seek(-5) == "0.000"

    def test_normal_format(self):
        assert frame_zoom.format_seek(72.41234) == "72.412"


class TestFfmpegArgs:
    def test_headers_before_input(self):
        args = frame_zoom.build_ffmpeg_args("ffmpeg", URL, 10.0)
        i_ua = args.index("-user_agent")
        i_ref = args.index("-referer")
        i_in = args.index("-i")
        assert i_ua < i_in and i_ref < i_in, (
            "鉴权头落在 -i 之后 → ffmpeg 会当输出侧选项，B 站 CDN 直接 403")
        assert args[i_in + 1] == URL

    def test_non_http_url_rejected(self):
        for bad in ("file:///etc/passwd", "ftp://x/y", "", "not-a-url"):
            with pytest.raises(ValueError):
                frame_zoom.build_ffmpeg_args("ffmpeg", bad, 1.0)

    def test_seek_value_is_sanitized(self):
        args = frame_zoom.build_ffmpeg_args("ffmpeg", URL, 12.3456)
        assert args[args.index("-ss") + 1] == "12.346"

    def test_no_audio_no_subtitle(self):
        args = frame_zoom.build_ffmpeg_args("ffmpeg", URL, 1.0)
        assert "-an" in args and "-sn" in args


class TestCandidateTimes:
    def test_returns_n_inside_range(self):
        times = frame_zoom.candidate_times(10, 20, 3)
        assert len(times) == 3
        assert times[0] > 10 and times[-1] < 20, "候选点应留边距躲开转场"
        assert times == sorted(times)

    def test_tiny_segment_falls_back_to_midpoint(self):
        assert len(frame_zoom.candidate_times(10, 10.1, 3)) == 1

    def test_reversed_range_normalized(self):
        assert frame_zoom.candidate_times(20, 10, 3) == frame_zoom.candidate_times(10, 20, 3)

    def test_non_finite_rejected(self):
        with pytest.raises(ValueError):
            frame_zoom.candidate_times(float("nan"), 10)


class TestSharpness:
    def test_sharp_beats_blurred(self):
        """Laplacian 必须能区分"清晰"与"高斯模糊"，这是选帧判据的全部意义。"""
        base = Image.new("RGB", (160, 90), (30, 30, 30))
        for x in range(0, 160, 8):
            for y in range(90):
                base.putpixel((x, y), (250, 250, 250))
        blurred = base.filter(ImageFilter.GaussianBlur(3))
        sharp_score = frame_zoom.laplacian_variance(base)
        blur_score = frame_zoom.laplacian_variance(blurred)
        assert sharp_score > blur_score * 2, (
            f"清晰 {sharp_score:.1f} 未显著高于模糊 {blur_score:.1f} —— 判据无牙齿")

    def test_flat_image_is_zero(self):
        flat = Image.new("RGB", (64, 36), (128, 128, 128))
        assert frame_zoom.laplacian_variance(flat) == 0.0

    def test_tiny_image_safe(self):
        assert frame_zoom.laplacian_variance(Image.new("RGB", (2, 2))) == 0.0


class TestFfmpegUnavailable:
    """v1.3.0：随包 ffmpeg 引入后，本组必须显式隔离 bundled 兜底。

    否则在装了 imageio-ffmpeg 的环境里，`probe_ffmpeg` 会命中随包二进制
    并返回可用，这几条「缺失必须明确报错」的用例就会假红。
    """

    def test_probe_missing_binary(self, monkeypatch):
        monkeypatch.setattr(frame_zoom, "_bundled_ffmpeg_path", lambda: "")
        ok, detail = asyncio.run(frame_zoom.probe_ffmpeg("/nonexistent/ffmpeg-xyz"))
        assert ok is False
        assert "ffmpeg" in detail

    def test_zoom_reports_unavailable_instead_of_pretending(self, monkeypatch):
        """ffmpeg 缺失必须**明确失败**，不能返回空 frames 却不给原因。"""
        monkeypatch.setattr(frame_zoom, "_bundled_ffmpeg_path", lambda: "")
        zoom = frame_zoom.FrameZoom(ffmpeg_path="/nonexistent/ffmpeg-xyz")
        result = asyncio.run(zoom.zoom(URL, 0, 10, cells=2))
        assert result.ok is False
        assert result.frames == []
        assert "ffmpeg" in result.reason

    def test_probe_is_cached(self):
        zoom = frame_zoom.FrameZoom(ffmpeg_path="/nonexistent/ffmpeg-xyz")
        asyncio.run(zoom.available())
        assert zoom._probe is not None
        zoom.invalidate()
        assert zoom._probe is None
