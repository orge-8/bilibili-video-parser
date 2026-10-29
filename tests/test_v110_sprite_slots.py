"""v1.1.0 缺陷 A/B 回归 —— 雪碧图「声明槽位 ≠ 实际帧数」。

现场证据（2026-10-28 实测，三个真实视频）：

| BV | 时长 | 返回图片数 | 声明槽位 | 实际有画面 | index 长度 |
|---|---|---|---|---|---|
| BV1fq4y1u7nC | 91s  | 1 | 100 | **18** | 18 |
| BV1kZHK6VEgZ | 129s | 1 | 100 | **25** | 26 |
| BV1kMxM6FECM | 3435s | 7 | 700 | **687** | 688 |

B 站恒按 `img_x_len=10, img_y_len=10` 声明网格，但按 5 秒/帧实际填充，
**多余槽位是纯黑（RGB 全 0）**。

- 缺陷 A：`_extract_frames` 用 `total_cells = img_x_len × img_y_len`（=100）当索引基数，
  91s 视频默认 `max_frames=4` → 索引 `[0,33,66,99]`，**3/4 帧是纯黑**。
- 缺陷 B：`analyze()` 只取 `sprite_urls[0]`，57 分钟视频返回 7 张图，
  实际只覆盖前 500s ≈ 8.3 分钟。

本文件是这两个缺陷的回归门禁，全部断言都看**像素**或**实际下载的图数量**，
不看返回值形状。
"""
import asyncio
import io
import sys
from pathlib import Path

from PIL import Image, ImageStat

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import frame_vision  # noqa: E402


CELL_W, CELL_H = 48, 27
X_LEN = Y_LEN = 10
SLOTS_PER_SHEET = X_LEN * Y_LEN


def _make_sprite(filled, total_slots=SLOTS_PER_SHEET, color=(200, 60, 40)):
    """造一张雪碧图：前 `filled` 格有画面，其余补纯黑（复刻 B 站行为）。"""
    img = Image.new("RGB", (X_LEN * CELL_W, Y_LEN * CELL_H), (0, 0, 0))
    for idx in range(min(filled, total_slots)):
        row, col = divmod(idx, X_LEN)
        if row >= Y_LEN:
            break
        # 每格给一点渐变，避免被当成"重复帧"
        shade = 40 + (idx * 7) % 160
        cell = Image.new("RGB", (CELL_W, CELL_H),
                         (shade, color[1], color[2]))
        img.paste(cell, (col * CELL_W, row * CELL_H))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _shot_meta(filled, duration, n_sheets=1):
    return {
        "img_x_len": X_LEN,
        "img_y_len": Y_LEN,
        "img_x_size": CELL_W,
        "img_y_size": CELL_H,
        # 实测 index 是秒级时间戳列表，首位有重复 0
        "index": [max(0, int(i * 5)) for i in range(filled)],
        "duration": duration,
        "n_sheets": n_sheets,
    }


def _mean(frame_bytes):
    return sum(ImageStat.Stat(
        Image.open(io.BytesIO(frame_bytes)).convert("RGB")).mean) / 3


class TestRealCellCount:
    """`_real_cell_count` 必须优先信 index，其次按时长/5s 估，最后才退回槽位数。"""

    def test_uses_index_length(self):
        meta = _shot_meta(filled=18, duration=91)
        assert frame_vision._real_cell_count(meta, SLOTS_PER_SHEET) == 18

    def test_falls_back_to_duration(self):
        meta = {"duration": 130}
        # 130s / 5s = 26
        assert frame_vision._real_cell_count(meta, SLOTS_PER_SHEET) == 26

    def test_falls_back_to_slots_when_nothing_known(self):
        assert frame_vision._real_cell_count({}, SLOTS_PER_SHEET) == SLOTS_PER_SHEET

    def test_never_exceeds_slots(self):
        meta = _shot_meta(filled=18, duration=91)
        # 多张图时 index 跨图计数，仍不得超过总槽位
        assert frame_vision._real_cell_count(meta, 10) == 10

    def test_multi_sheet_counts_all_slots(self):
        meta = _shot_meta(filled=200, duration=3435, n_sheets=2)
        assert frame_vision._real_cell_count(meta, 2 * SLOTS_PER_SHEET) == 200


class TestExtractFramesSkipsBlank:
    """缺陷 A 核心：抽样不得落在补黑的空槽上。"""

    def test_default_four_frames_all_have_content(self):
        sprite = _make_sprite(filled=18)
        meta = _shot_meta(filled=18, duration=91)
        frames = frame_vision._extract_frames(sprite, meta, 4)
        assert len(frames) == 4, f"应取到 4 帧，实际 {len(frames)}"
        for i, f in enumerate(frames):
            mean = _mean(f)
            assert mean > frame_vision._BLANK_MEAN, (
                f"第 {i} 帧均值 {mean:.2f} ≤ 空白阈值 "
                f"{frame_vision._BLANK_MEAN} —— 抽帧落进了补黑槽位")

    def test_nine_frames_all_have_content(self):
        sprite = _make_sprite(filled=18)
        meta = _shot_meta(filled=18, duration=91)
        frames = frame_vision._extract_frames(sprite, meta, 9)
        assert len(frames) == 9
        assert all(_mean(f) > frame_vision._BLANK_MEAN for f in frames)

    def test_naive_old_index_would_hit_blank(self):
        """反向验证：旧公式（按 100 槽位均匀）确实会踩到空槽。"""
        sprite = _make_sprite(filled=18)
        naive = [round(i * (SLOTS_PER_SHEET - 1) / 3) for i in range(4)]
        assert naive == [0, 33, 66, 99]
        img = Image.open(io.BytesIO(sprite))
        blanks = 0
        for idx in naive:
            row, col = divmod(idx, X_LEN)
            cell = img.crop((col * CELL_W, row * CELL_H,
                             (col + 1) * CELL_W, (row + 1) * CELL_H))
            if sum(ImageStat.Stat(cell.convert("RGB")).mean) / 3 <= frame_vision._BLANK_MEAN:
                blanks += 1
        assert blanks == 3, "旧公式的空帧数量与真机观测不一致，本条反向验证失效"

    def test_all_blank_returns_empty(self):
        sprite = _make_sprite(filled=0)
        meta = _shot_meta(filled=18, duration=91)
        assert frame_vision._extract_frames(sprite, meta, 4) == []


class TestMultiSheetCoverage:
    """缺陷 B：多图时必须覆盖全片，而不是只看第一张。"""

    def test_picks_indices_across_sheets(self):
        indices = frame_vision._pick_cell_indices(687, 4)
        sheets = {i // SLOTS_PER_SHEET for i in indices}
        assert len(indices) == 4
        assert indices[0] == 0 and indices[-1] == 686
        assert len(sheets) > 1, f"4 帧全落在同一张图（sheets={sheets}），覆盖不到全片"

    def test_analyze_downloads_every_needed_sheet(self):
        """188 帧分布在 2 张图上，取 4 帧必须下载 2 张。"""
        filled_a, filled_b = 100, 88
        sprites = [_make_sprite(filled_a), _make_sprite(filled_b)]
        downloaded = []

        class _Client:
            async def download_image(self, url):
                downloaded.append(url)
                n = int(url.rsplit("-", 1)[-1].split(".")[0]) - 1
                return sprites[n] if 0 <= n < len(sprites) else None

        meta = _shot_meta(filled_a + filled_b, duration=940, n_sheets=2)
        urls = ["https://i0.hdslb.com/a-1.jpg", "https://i0.hdslb.com/a-2.jpg"]

        class _Parse:
            max_frames = 4
            desc_max_chars = 100

        class _Config:
            parse = _Parse()

        class _Plugin:
            config = _Config()

            def _resolve_vision_params(self):
                return None

            def _vision_fallback_ok(self):
                return False

        async def go():
            return await frame_vision.FrameVisionManager(_Plugin()).analyze(
                {"title": "t", "owner": "o", "duration": 940}, meta, _Client(), urls)

        result = asyncio.run(go())
        assert result is None  # 视觉参数未配置，必然提前退出
        assert len(downloaded) == 2, (
            f"只下载了 {len(downloaded)} 张图（{downloaded}）—— 未覆盖全部雪碧图")


class TestTimestamps:
    """缺陷 A 的副产品：每帧必须能给出绝对时间码。"""

    def test_timestamp_from_index(self):
        meta = _shot_meta(filled=18, duration=91)
        assert frame_vision._cell_timestamp(meta, 5, 18) == 25.0

    def test_timestamp_extrapolates_beyond_index(self):
        meta = {"duration": 100, "index": [0, 5, 10]}
        t = frame_vision._cell_timestamp(meta, 9, 20)
        assert abs(t - 45.0) < 1e-6, f"外推值 {t} 不符合 9×5s=45s"

    def test_format_time_code(self):
        assert frame_vision._tc(0) == "00:00"
        assert frame_vision._tc(72.4) == "01:12"
        assert frame_vision._tc(3725) == "1:02:05"
