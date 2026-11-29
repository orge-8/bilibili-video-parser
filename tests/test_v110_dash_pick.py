"""v1.1.0 dash 流选择回归。

实测基准（2026-10-28，`BV1fq4y1u7nC` / cid=445292108，匿名）：

    accept_quality     = [112, 80, 64, 32, 16]   ← 声称含 1080P+
    dash.video 实际     = id=32 (852×480, avc1/hvc1/av01) + id=16 (640×360)
    → 匿名最高只有 480P，且**接口自己不报错**

所以 `_pick_dash_stream` 的核心职责不是"挑一条流"，而是
**把那个不存在的降级信号补出来**。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bili_video  # noqa: E402


def _v(qn, codecs, w, h, bw, url="https://upos-sz-mirrorcos.bilivideo.com/x.m4s"):
    return {"id": qn, "codecs": codecs, "width": w, "height": h,
            "bandwidth": bw, "baseUrl": url}


class TestPickDashStream:
    def test_picks_highest_qn(self):
        dash = {"video": [
            _v(16, "avc1.64001E", 640, 360, 340_000),
            _v(32, "avc1.64001F", 852, 480, 490_000),
            _v(64, "avc1.640028", 1280, 720, 1_200_000),
        ]}
        stream, degraded, reason = bili_video._pick_dash_stream(dash, 80)
        assert stream["id"] == 64
        assert degraded is True, "请求 80 只拿到 64，必须标降级"
        assert "480" not in reason or "720" in reason
        assert "SESSDATA" in reason, "降级原因必须指向可操作的解法"

    def test_no_degrade_when_satisfied(self):
        dash = {"video": [_v(80, "avc1.640032", 1920, 1080, 2_500_000)]}
        stream, degraded, reason = bili_video._pick_dash_stream(dash, 80)
        assert stream["id"] == 80
        assert degraded is False and reason == ""

    def test_prefers_avc1_within_same_qn(self):
        """同 qn 下 avc1 优先 —— ffmpeg 对 av01/hvc1 的解码器不一定齐。"""
        dash = {"video": [
            _v(80, "av01.0.08M.08", 1920, 1080, 2_100_000),
            _v(80, "hvc1.1.6.L120.90", 1920, 1080, 2_200_000),
            _v(80, "avc1.640032", 1920, 1080, 1_900_000),
        ]}
        stream, _, _ = bili_video._pick_dash_stream(dash, 80)
        assert stream["codecs"].startswith("avc1"), (
            f"选中 {stream['codecs']}，应优先 avc1")

    def test_qn_priority_beats_codec(self):
        """qn 高于 codec 偏好：1080P 只有 hevc 也要选它，不能为 avc1 降到 720P。"""
        dash = {"video": [
            _v(80, "hvc1.1.6.L120.90", 1920, 1080, 2_200_000),
            _v(64, "avc1.640028", 1280, 720, 1_200_000),
        ]}
        stream, _, _ = bili_video._pick_dash_stream(dash, 80)
        assert stream["id"] == 80, "为 codec 偏好牺牲了清晰度等级"

    def test_empty_dash(self):
        stream, degraded, reason = bili_video._pick_dash_stream({}, 80)
        assert stream is None and degraded is True and reason

    def test_reason_mentions_accept_quality_mismatch(self):
        """接口声称有 1080P+ 但实际没有 —— 这是匿名态最典型的形态。"""
        dash = {
            "video": [_v(32, "avc1.64001F", 852, 480, 490_000)],
            "accept_quality": [112, 80, 64, 32, 16],
        }
        _, degraded, reason = bili_video._pick_dash_stream(dash, 80)
        assert degraded is True
        assert "qn=112" in reason, f"未指出接口声称的最高 qn：{reason}"


class TestMediaHostWhitelist:
    def test_bilivideo_allowed(self):
        """v1.1.0 新增：dash 流全在 .bilivideo.com 上，不加会把自己拦死。"""
        for host in ("upos-sz-mirrorcos.bilivideo.com",
                     "upos-sz-mirrorhw.bilivideo.com",
                     "upos-sz-estgoss.bilivideo.com"):
            assert bili_video._is_media_host(f"https://{host}/upgcxcode/x.m4s")

    def test_old_hosts_still_allowed(self):
        assert bili_video._is_media_host("https://i0.hdslb.com/bfs/x.jpg")
        assert bili_video._is_media_host("https://api.bilibili.com/x/y")

    def test_lookalike_hosts_rejected(self):
        """边界安全：`evilbilivideo.com` 不能被后缀匹配放行。

        v1.3.1 起这条断言针对 `_is_trusted_media_host`（重定向目标 / 字幕 /
        雪碧图 / 封面仍走严格 allowlist）。dash 流起始地址改由
        `_is_media_host` 判「是否内网」，不再限制域名——B 站会下发 PCDN 节点。
        """
        for host in ("evilbilivideo.com", "bilivideo.com.evil.cn",
                     "notbilivideo.com"):
            assert not bili_video._is_trusted_media_host(f"https://{host}/x.m4s"), host

    def test_plain_host_allowed(self):
        assert bili_video._is_media_host("https://bilivideo.com/x.m4s")
