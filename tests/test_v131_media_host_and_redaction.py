"""v1.3.1 媒体域准入重构 + 日志脱敏回归。

三件事挤在同一个版本里，都是「真机上表现不对」倒逼出来的：

1. **媒体域从 allowlist 改为内网拦截**。B 站 playurl 会下发 PCDN 边缘节点
   （2026-11-28 真机：`mv0bw83m.edge.mountaintoys.cn` → 175.47.x.x 移动段），
   静态枚举四个 B 站后缀会把正常视频判死，表现为同一视频时好时坏。
2. **备流不再被短路**。旧实现「主用流不过白名单 → 直接 return None」，
   而备流筛选写在 return 之后，等于永远执行不到（真机 280ms 即失败）。
3. **ffmpeg 日志脱敏**。stderr 里 `Error opening input file <URL>` 会把
   upsig（CDN 签名）、buvid（设备指纹）、mid（UID）原样带进日志。
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bili_video  # noqa: E402
import frame_zoom  # noqa: E402
from bili_video import BiliVideoClient, _is_media_host, redact_secrets  # noqa: E402


class TestMediaHostAdmission:
    """准入规则：拒绝内网/保留地址，公网目标放行。"""

    @pytest.mark.parametrize("url", [
        "https://cn-gddg-ct-01-10.bilivideo.com/x.m4s",
        "https://i0.hdslb.com/bfs/x.jpg",
        "https://upos-sz-mirrorcos.bilivideo.com/a.m4s",
        # 真机 PCDN 节点——这是本版要放行的核心对象
        "https://mv0bw83m.edge.mountaintoys.cn/x.m4s?deadline=1",
        "https://evil.example.com/x.jpg",
        "https://175.47.10.20/x.m4s",            # 公网字面 IP（构造值）
    ])
    def test_public_targets_allowed(self, url):
        assert _is_media_host(url) is True

    @pytest.mark.parametrize("url", [
        "http://127.0.0.1/x", "http://127.1.2.3/x",
        "http://10.0.0.5/x", "http://172.16.3.4/x", "http://192.168.1.1/x",
        "http://169.254.169.254/latest/meta-data/",   # 云元数据
        "http://100.64.0.1/x",                        # RFC 6598 CGNAT
        "http://0.0.0.0/x",
        "http://[::1]/x", "http://[fe80::1]/x", "http://[fc00::1]/x",
    ])
    def test_internal_targets_rejected(self, url):
        assert _is_media_host(url) is False

    @pytest.mark.parametrize("url", [
        "http://localhost/x", "http://foo.local/x",
        "http://svc.internal/x", "http://box.localdomain/x",
    ])
    def test_local_names_rejected(self, url):
        assert _is_media_host(url) is False

    @pytest.mark.parametrize("url", [
        "", "not-a-url", "ftp://i0.hdslb.com/x.jpg", "file:///etc/passwd",
    ])
    def test_non_http_rejected(self, url):
        assert _is_media_host(url) is False


class TestTrustedMediaHost:
    """`_is_trusted_media_host` 守的是**重定向目标**，必须比准入更严。

    两个函数的分工是本版最容易退化的一处：如果重定向也用宽准入，
    一次 302 就能把请求带出 B 站系（原有 F-001 防线归零）。
    """

    def test_bili_hosts_trusted(self):
        assert bili_video._is_trusted_media_host("https://i0.hdslb.com/x.jpg")
        assert bili_video._is_trusted_media_host(
            "https://cn-gddg-ct-01-10.bilivideo.com/x.m4s")

    def test_pcdn_allowed_for_access_but_not_for_redirect(self):
        """PCDN 节点：可以直接访问，但**不能**作为重定向目标。"""
        pcdn = "https://mv0bw83m.edge.mountaintoys.cn/x.m4s"
        assert _is_media_host(pcdn) is True
        assert bili_video._is_trusted_media_host(pcdn) is False

    def test_lookalike_rejected(self):
        for host in ("evilbilivideo.com", "bilivideo.com.evil.cn"):
            assert bili_video._is_trusted_media_host(f"https://{host}/x") is False


def _playurl_payload(base_url: str, backups: list[str]) -> dict:
    return {
        "code": 0,
        "data": {
            "accept_quality": [80, 32],
            "dash": {
                "video": [{
                    "id": 80, "baseUrl": base_url, "backupUrl": backups,
                    "width": 1920, "height": 1080, "bandwidth": 2000000,
                    "codecs": "avc1.640028",
                }],
            },
        },
    }


def _client_with(payload: dict, monkeypatch) -> BiliVideoClient:
    client = BiliVideoClient()

    async def fake_get_json(url, params=None):
        return payload

    monkeypatch.setattr(client, "_get_json", fake_get_json)
    return client


class TestBackupStreamFallback:
    """主用流被拒时必须继续看备流，而不是当场放弃。"""

    def test_falls_back_to_backup_when_primary_rejected(self, monkeypatch):
        payload = _playurl_payload(
            "http://10.0.0.9/bad.m4s",                      # 内网，必拒
            ["https://cn-gddg-ct-01-10.bilivideo.com/ok.m4s"],
        )
        client = _client_with(payload, monkeypatch)
        play = __import__("asyncio").run(
            client.get_playurl({"bvid": "BV1xx411c7XZ", "cid": 1}, 80))
        assert play is not None, "主用流被拒时不应整条链失败"
        assert "bilivideo.com" in play["url"]
        assert play["backup_urls"] == []

    def test_all_rejected_reports_security_policy(self, monkeypatch):
        payload = _playurl_payload("http://10.0.0.9/a.m4s", ["http://192.168.0.2/b.m4s"])
        client = _client_with(payload, monkeypatch)
        play = __import__("asyncio").run(
            client.get_playurl({"bvid": "BV1xx411c7XZ", "cid": 1}, 80))
        assert play is None
        # 文案必须能区分「被安全策略拒」和「视频下架」
        assert "安全策略" in client.last_playurl_error

    def test_primary_kept_when_valid_and_one_backup(self, monkeypatch):
        payload = _playurl_payload(
            "https://cn-gddg-ct-01-10.bilivideo.com/a.m4s",
            ["https://upos-sz-mirrorcos.bilivideo.com/b.m4s",
             "https://i0.hdslb.com/c.m4s"],
        )
        client = _client_with(payload, monkeypatch)
        play = __import__("asyncio").run(
            client.get_playurl({"bvid": "BV1xx411c7XZ", "cid": 1}, 80))
        assert "cn-gddg-ct-01-10" in play["url"]
        assert len(play["backup_urls"]) == 1  # 只留 1 条，防最坏耗时叠加


class TestRedactSecretsExtension:
    """v1.3.1 补的关键词：播放地址里的签名与标识参数。"""

    def test_masks_playurl_signature_params(self):
        # 值一律用构造的假值：真实抓包里的签名/指纹/UID 不进仓库
        raw = ("https://x.bilivideo.com/a.m4s?upsig=fake0upsig0value&buvid=FAKEBVID-INFOC"
               "&mid=10000000001&trid=faketrid01&uipk=5")
        out = redact_secrets(raw)
        for secret in ("fake0upsig0value", "FAKEBVID", "10000000001", "faketrid01"):
            assert secret not in out
        for key in ("upsig", "buvid", "mid", "trid", "uipk"):
            assert key in out, "键名要保留，否则排障时看不出漏了什么"

    def test_does_not_break_amid(self):
        """左边界断言：`amid=` 不能被当成 `mid=` 误脱敏。"""
        out = redact_secrets("amid=hello")
        assert "hello" in out


class TestFfmpegLogRedaction:
    """ffmpeg stderr 净化：抹 URL、脱键值、折叠空白、截断。"""

    def test_strips_stream_url(self):
        raw = ("Error opening input file https://cn-gddg-ct-01-10.bilivideo.com/"
               "43992155489.m4s?e=fakee&upsig=fake0upsig0value"
               "&deadline=1795880238. | Error opening input files: "
               "Server returned 5XX Server Error reply")
        out = frame_zoom.redact_log_text(raw)
        assert "<stream-url>" in out
        assert "bilivideo.com" not in out
        assert "fake0upsig0value" not in out
        # 真正的诊断信息要留下
        assert "5XX" in out

    def test_masks_bare_kv_without_url(self):
        out = frame_zoom.redact_log_text(
            "buvid=FAKEBVID-INFOC mid=10000000001 upsig=fake0upsig0value")
        assert "FAKEBVID" not in out
        assert "10000000001" not in out and "fake0upsig0value" not in out
        assert "buvid" in out and "mid" in out

    def test_collapses_newlines_and_truncates(self):
        out = frame_zoom.redact_log_text("line1\n  line2\n\nline3")
        assert "\n" not in out
        assert out == "line1 line2 line3"

        long_out = frame_zoom.redact_log_text("x" * 5000)
        assert len(long_out) == frame_zoom._LOG_MAX_LEN

    def test_empty_input_safe(self):
        assert frame_zoom.redact_log_text("") == ""
        assert frame_zoom.redact_log_text(None) == ""
