"""v1.3.0 随包 ffmpeg 兜底回归（frame_zoom）。

这组用例守的是**软依赖的边界**：`imageio-ffmpeg` 在 manifest 里声明为
`python_package`，但宿主
`manifest_validator._validate_python_package_dependencies_against_runtime`
对「未安装且主程序无此约束」的包只 `continue`，既不报错也不阻止加载。
也就是说**装不上是正常分支**，插件必须照常工作、只让 L3 降级。

三条不可商量的线：
1. 缺包 / 包内取路径抛错时，`_bundled_ffmpeg_path()` 返回空串且**不抛**
2. 路径优先级：显式配置 → PATH → 随包二进制（顺序颠倒会让用户自装的
   完整版 ffmpeg 被静默忽略）
3. 三档全空时错误文案必须把三条来源都说清，否则用户照文案操作仍然找不到
"""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import frame_zoom  # noqa: E402


class _FakeProc:
    """最小 subprocess 替身：`probe_ffmpeg` 只用到 returncode 与 communicate。"""

    def __init__(self, returncode: int = 0, out: bytes = b"ffmpeg version 9.0.2-fake"):
        self.returncode = returncode
        self._out = out

    async def communicate(self):
        return self._out, b""


@pytest.fixture
def exec_spy(monkeypatch):
    """记录被 spawn 的可执行文件路径，并让 `-version` 一律成功。"""
    seen: list[str] = []

    async def fake_exec(path, *args, **kwargs):
        seen.append(str(path))
        return _FakeProc()

    monkeypatch.setattr(frame_zoom.asyncio, "create_subprocess_exec", fake_exec)
    return seen


def _probe(path: str = "") -> tuple[bool, str]:
    return asyncio.run(frame_zoom.probe_ffmpeg(path))


class TestBundledPathResolution:
    def test_missing_package_returns_empty(self, monkeypatch):
        """包没装：必须返回空串，不能把 ImportError 抛上去。"""
        monkeypatch.setitem(sys.modules, "imageio_ffmpeg", None)
        assert frame_zoom._bundled_ffmpeg_path() == ""

    def test_get_exe_raising_is_swallowed(self, monkeypatch):
        """包在、但内部取路径失败（二进制缺失等）：同样只能返回空串。"""

        class _Broken:
            @staticmethod
            def get_ffmpeg_exe():
                raise RuntimeError("no binary")

        monkeypatch.setitem(sys.modules, "imageio_ffmpeg", _Broken)
        assert frame_zoom._bundled_ffmpeg_path() == ""

    def test_returns_package_binary(self, monkeypatch):
        class _Ok:
            @staticmethod
            def get_ffmpeg_exe():
                return "/pkg/imageio_ffmpeg/binaries/ffmpeg-win-x86_64-v9.0.2.exe"

        monkeypatch.setitem(sys.modules, "imageio_ffmpeg", _Ok)
        assert frame_zoom._bundled_ffmpeg_path().endswith(
            "ffmpeg-win-x86_64-v9.0.2.exe")


class TestPathPrecedence:
    """三档来源的优先级不可颠倒。"""

    def test_config_wins_over_path_and_bundled(self, monkeypatch, exec_spy):
        monkeypatch.setattr(frame_zoom.shutil, "which", lambda _: "/usr/bin/ffmpeg")
        monkeypatch.setattr(frame_zoom, "_bundled_ffmpeg_path", lambda: "/pkg/ffmpeg.exe")
        assert _probe("C:/ffmpeg/bin/ffmpeg.exe")[0] is True
        assert exec_spy == ["C:/ffmpeg/bin/ffmpeg.exe"]

    def test_path_wins_over_bundled(self, monkeypatch, exec_spy):
        monkeypatch.setattr(frame_zoom.shutil, "which", lambda _: "/usr/bin/ffmpeg")
        monkeypatch.setattr(frame_zoom, "_bundled_ffmpeg_path", lambda: "/pkg/ffmpeg.exe")
        assert _probe("")[0] is True
        assert exec_spy == ["/usr/bin/ffmpeg"]

    def test_bundled_used_when_nothing_else(self, monkeypatch, exec_spy):
        monkeypatch.setattr(frame_zoom.shutil, "which", lambda _: None)
        monkeypatch.setattr(frame_zoom, "_bundled_ffmpeg_path", lambda: "/pkg/ffmpeg.exe")
        ok, detail = _probe("")
        assert ok is True
        assert exec_spy == ["/pkg/ffmpeg.exe"]
        assert "9.0.2" in detail  # 返回的是版本行，不是路径


class TestAllMissing:
    def test_message_names_every_source(self, monkeypatch):
        """文案必须覆盖三条来源——只写「配置或 PATH」会让照做的用户仍然找不到。"""
        monkeypatch.setattr(frame_zoom.shutil, "which", lambda _: None)
        monkeypatch.setattr(frame_zoom, "_bundled_ffmpeg_path", lambda: "")
        ok, detail = _probe("")
        assert ok is False
        assert "PATH" in detail and "imageio-ffmpeg" in detail

    def test_zoom_degrades_not_crashes(self, monkeypatch):
        """软依赖的核心承诺：缺包只让 L3 降级，插件本体不受影响。"""
        monkeypatch.setitem(sys.modules, "imageio_ffmpeg", None)
        monkeypatch.setattr(frame_zoom.shutil, "which", lambda _: None)
        zoom = frame_zoom.FrameZoom(ffmpeg_path="")
        ok, detail = asyncio.run(zoom.available())
        assert ok is False
        assert "ffmpeg" in detail
