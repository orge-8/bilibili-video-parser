"""关键帧识别（org.mai-mai.bilibili-video-parser）。

官方雪碧图 → Pillow 均匀抽帧 → 一次多图 VLM 调用识别 → 一次文本 LLM 调用合成总结。

VLM/LLM 调用模式复用 qzone-feeds vision.py 的双层超时：
  - 外层 asyncio.wait_for 总闸
  - 内层 call_capability("llm.generate", timeout_ms=...) 覆盖 SDK 默认 30s RPC 超时
"""
import asyncio
import base64
import io
import math

# 双路径导入（Runner 包式加载 / fakehost 平铺加载都可用）
try:
    from .bili_video import redact_secrets
except ImportError:  # pragma: no cover
    from bili_video import redact_secrets

# Pillow 缺失时优雅降级（manifest 已声明，正常环境必装）
try:
    from PIL import Image, ImageStat
    _PIL_OK = True
except Exception:  # pragma: no cover
    Image = None
    ImageStat = None
    _PIL_OK = False


class NoLogger:
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass
    def debug(self, msg): pass


logger = NoLogger()


def set_frame_logger(custom_logger):
    global logger
    logger = custom_logger


# 单帧识别（多图打包一次调用）超时
VISION_TIMEOUT_SEC = 90
VISION_RPC_TIMEOUT_MS = 85_000
# 帧描述合成总结超时
SUMMARY_TIMEOUT_SEC = 60
SUMMARY_RPC_TIMEOUT_MS = 55_000
# 单帧子图最长边（雪碧图格子本身不大，按原格尺寸发即可；超 512 再压）
FRAME_MAX_EDGE = 512
JPEG_QUALITY = 85

# ── 雪碧图真实结构（v1.1.0 修正，2026-10-28 三样本实测） ──────────────
# B 站恒按 img_x_len=10 / img_y_len=10 声明网格，但按 5 秒/帧实际填充，
# 多余槽位是**纯黑（RGB 全 0）**。实测：
#   BV1fq4y1u7nC  91s  → 1 张图/100 槽位/实际 18 格/index 18 项
#   BV1kZHK6VEgZ 129s  → 1 张图/100 槽位/实际 25 格/index 26 项
#   BV1kMxM6FECM 3435s → 7 张图/700 槽位/实际 687 格/index 688 项
# 旧实现把「声明槽位」当索引基数，91s 视频取 4 帧时 3 帧落在补黑区。
_SPRITE_FRAME_INTERVAL_SEC = 5.0
# 格子均值（0~255）低于该值判为补黑空槽。纯黑实测为 0.0，正常画面 ≥ 4
_BLANK_MEAN = 2.0
# 空槽回退时最多往前找几格（index 与实际填充格偶有 off-by-one）
_BLANK_BACKTRACK = 12
# 并发下载雪碧图的上限（长片可能有 7+ 张，串行下载会白等）
_SHEET_FETCH_CONCURRENCY = 3
# 单次最多下载几张雪碧图（原则上 ≤ max_frames，这里只做病态兜底）
_MAX_SHEETS_FETCH = 9

_FRAME_DESC_PROMPT = (
    "以下是同一个B站视频按时间顺序抽取的{n}张关键帧（每张按顺序对应视频的不同时间点）。"
    "{timeline}"
    "请按帧编号逐条简述每帧内容（画面主体/场景/字幕要点/进度变化），每条不超过{max_chars}字，"
    "不要评价，不要输出与帧无关的内容。"
)

_SUMMARY_PROMPT = (
    "下面按时间顺序给出了一个B站视频的关键帧描述。请用2~3句自然口语说清这个视频讲了什么，"
    "像跟人聊天时随口介绍一段视频那样。\n"
    "硬性要求：\n"
    "- 不写标题、不列条目、不用「该视频 / 综上所述 / 整体来看 / 本片」这类书面词；\n"
    "- 涉及「什么时候」必须带上时间码（如 01:12），没有时间码支撑的先后顺序不要臆测；\n"
    "- 画面信息不足就直说哪里没看清（例如「字幕太少，具体情节没太看清」），不要编；\n"
    "- 直接输出这段话，不要加任何前缀。\n\n"
    "视频标题：{title}\nUP主：{owner}\n\n关键帧描述：\n{frames}"
)


# ── 雪碧图几何与时间轴的纯函数（无 IO，可单独测试） ────────────────

def _grid(shot_meta: dict) -> tuple[int, int]:
    """返回 (img_x_len, img_y_len)，非法值按 10×10 兜底。"""
    x_len = max(1, int(shot_meta.get("img_x_len") or 10))
    y_len = max(1, int(shot_meta.get("img_y_len") or 10))
    return x_len, y_len


def _total_slots(shot_meta: dict, n_sheets: int) -> int:
    """声明槽位总数 = 每图槽位 × 图数。注意这是**声明值**，不是真实帧数。"""
    x_len, y_len = _grid(shot_meta)
    return max(1, x_len * y_len * max(1, int(n_sheets or 1)))


def _real_cell_count(shot_meta: dict, total_slots: int) -> int:
    """真实帧数。优先信 `index` 长度，其次按时长/5s 估，最后退回槽位数。

    这是缺陷 A 的修复核心：索引基数必须是**真实帧数**，
    否则抽样会均匀落在补黑的空槽上（91s 视频 4 帧里 3 帧纯黑）。
    """
    total_slots = max(1, int(total_slots or 1))
    index = shot_meta.get("index") or []
    if index:
        return max(1, min(total_slots, len(index)))
    try:
        duration = float(shot_meta.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration > 0:
        return max(1, min(total_slots, int(math.ceil(
            duration / _SPRITE_FRAME_INTERVAL_SEC))))
    return total_slots


def _pick_cell_indices(real_cells: int, n: int) -> list[int]:
    """在 [0, real_cells) 内均匀选 n 个全局格索引，首尾必含。"""
    real_cells = max(1, int(real_cells))
    n = max(1, min(int(n), real_cells))
    if n <= 1:
        return [0]
    return [round(i * (real_cells - 1) / (n - 1)) for i in range(n)]


def _cell_timestamp(shot_meta: dict, g: int, real_cells: int) -> float:
    """全局格 g 的绝对时间（秒）。index 有就用，超出则在末尾按均值外推。"""
    index = shot_meta.get("index") or []
    if 0 <= g < len(index):
        try:
            return float(index[g])
        except (TypeError, ValueError):
            pass
    try:
        duration = float(shot_meta.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    interval = (duration / real_cells) if (duration > 0 and real_cells > 0) \
        else _SPRITE_FRAME_INTERVAL_SEC
    return g * interval


def _tc(seconds: float) -> str:
    """秒 → mm:ss / h:mm:ss。用于给每帧打可引用的时间码。"""
    try:
        sec = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        sec = 0
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _cell_mean(cell) -> float:
    """格子平均亮度（0~255）。纯黑空槽实测 0.0。"""
    if not _PIL_OK:  # pragma: no cover
        return 255.0
    try:
        stat = ImageStat.Stat(cell)
        return sum(stat.mean) / len(stat.mean)
    except Exception:  # pragma: no cover
        return 255.0


def _extract_frames(sprite_bytes: bytes, shot_meta: dict, max_frames: int,
                    sheet_no: int = 0, wanted: list[int] | None = None,
                    report: dict | None = None) -> list[bytes]:
    """从一张雪碧图抽帧，返回 JPEG bytes 列表。

    - `wanted` 为**全局**格索引（跨图统一编号）；只抽取属于 `sheet_no` 的那些，
      返回值顺序与 `wanted` 中该图的子序列一致。
    - `wanted=None` 时按本图的真实帧数均匀抽 `max_frames` 张（单图场景/兼容旧调用）。
    - 抽到补黑空槽时**向前回退**到最近的可用格（`_BLANK_BACKTRACK` 格内），
      保持返回数量不变 —— 数量变化会让时间码错位。
    - 整张图全为空白时返回 `[]`。
    - `report` 可选：回填 {"blank_shifted": n, "blank_dropped": m} 供调用方记日志。
    """
    if not _PIL_OK:
        raise RuntimeError("Pillow 未安装，无法切帧")
    img = Image.open(io.BytesIO(sprite_bytes))
    x_len, y_len = _grid(shot_meta)
    x_size = int(shot_meta.get("img_x_size") or 160)
    y_size = int(shot_meta.get("img_y_size") or 90)
    # 实际格子尺寸以图为准确认（hdslb 有时返回旧参数）
    cell_w = img.width // x_len if img.width >= x_len else x_size
    cell_h = img.height // y_len if img.height >= y_len else y_size
    per_sheet = x_len * y_len
    if per_sheet <= 0 or cell_w <= 0 or cell_h <= 0:
        raise RuntimeError(f"雪碧图网格参数异常: {shot_meta}")

    sheet_no = max(0, int(sheet_no))
    base = sheet_no * per_sheet
    if wanted is None:
        real = _real_cell_count(shot_meta, per_sheet)
        targets = _pick_cell_indices(real, max_frames)
    else:
        targets = [int(g) for g in wanted]
    local_targets = [g - base for g in targets]
    local_targets = [i for i in local_targets if 0 <= i < per_sheet]

    def crop(local_idx: int):
        row, col = divmod(int(local_idx), x_len)
        box = (col * cell_w, row * cell_h, (col + 1) * cell_w, (row + 1) * cell_h)
        if box[2] > img.width or box[3] > img.height:
            return None
        return img.crop(box)

    def encode(cell) -> bytes:
        if max(cell.width, cell.height) > FRAME_MAX_EDGE:
            scale = FRAME_MAX_EDGE / max(cell.width, cell.height)
            cell = cell.resize((max(1, round(cell.width * scale)),
                                max(1, round(cell.height * scale))))
        buf = io.BytesIO()
        cell.convert("RGB").save(buf, format="JPEG", quality=JPEG_QUALITY)
        return buf.getvalue()

    frames: list[bytes] = []
    shifted = 0
    dropped = 0
    for local in local_targets:
        cell = crop(local)
        if cell is None:
            dropped += 1
            continue
        if _cell_mean(cell) <= _BLANK_MEAN:
            # 缺陷 A 的安全网：index 与实际填充格偶有 off-by-one，
            # 末尾那一格可能是补黑。向前找最近的可用格。
            found = None
            for back in range(1, _BLANK_BACKTRACK + 1):
                probe = crop(local - back)
                if probe is not None and _cell_mean(probe) > _BLANK_MEAN:
                    found = probe
                    break
            if found is None:
                dropped += 1
                continue
            cell = found
            shifted += 1
        frames.append(encode(cell))
    if report is not None:
        report["blank_shifted"] = shifted
        report["blank_dropped"] = dropped
    return frames


def _frames_to_data_urls(frames: list[bytes]) -> list[str]:
    return [f"data:image/jpeg;base64,{base64.b64encode(f).decode('ascii')}" for f in frames]


def _is_timeout(exc: BaseException) -> bool:
    """异常是否属于"超时"。

    ⚠ 不能只判 `asyncio.TimeoutError`：本模块的内层 RPC 超时（`timeout_ms=85000`）
    **先于**外层 `wait_for(90s)` 触发，抛出的是 SDK 的 `RPCError`，其文本形如
    `[E_TIMEOUT] 请求 cap.call 超时 (85000ms)` —— 它**不是** `asyncio.TimeoutError`。
    真机 19:55:13 正是这样：内层超时被通用分支吞成"识别失败"，调用方又把
    `None` 一律说成"VLM 返回空"，于是"超时"被误报成"返回空"，
    把排查方向从"调大超时/换更快模型"带偏到"改提示词/换模型"。
    """
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True
    if "timeout" in type(exc).__name__.lower():
        return True
    msg = str(exc).lower()
    return "timeout" in msg or "e_timeout" in msg or "超时" in msg


class FrameVisionManager:
    """关键帧 VLM 识别 + 宿主总结。任何失败返回 None（链路继续降级）。"""

    def __init__(self, plugin):
        # plugin 提供 self.ctx / self.config / self._resolve_llm_params
        self._plugin = plugin
        # 最近一次失败的具体原因（v1.0.18）：`analyze()` 返回 None 时由调用方读取，
        # 避免调用方只能笼统说一句"未产出结果"。空串表示"没失败过/尚未运行"。
        self.last_failure_reason = ""
        # v1.1.0：本次抽到的各帧绝对时间（秒），供 `_describe_frames` 打时间码。
        # 用实例属性而非函数入参，是为了保住 `_describe_frames(frames, desc_max)`
        # 的两参契约 —— 既有测试会 monkeypatch 这个签名，多传一个参数会 TypeError。
        self._frame_times: list[float] = []

    async def analyze(self, info: dict, shot_meta: dict,
                      client, sprite_urls: list[str]) -> str | None:
        """下载雪碧图 → 抽帧 → VLM 描述 → LLM 总结。返回总结文本或 None。

        v1.1.0 两处修正（真机三样本实测驱动）：
        - **缺陷 A**：索引基数改用**真实帧数**（`index` 长度 / 时长÷5s），
          不再用声明槽位。此前 91s 视频取 4 帧时 3 帧落在补黑空槽上。
        - **缺陷 B**：遍历**全部**雪碧图，不再只取 `sprite_urls[0]`。
          此前 57 分钟视频实际只覆盖前 500s ≈ 8.3 分钟，且无任何降级标记。

        client: bili_video.BiliVideoClient（复用其 download_image）。
        """
        self.last_failure_reason = ""
        self._frame_times = []
        cfg = self._plugin.config.parse
        max_frames = max(1, min(int(cfg.max_frames or 4), 9))
        if not sprite_urls:
            self.last_failure_reason = "没有可用的雪碧图帧"
            return None

        meta = dict(shot_meta or {})
        if not meta.get("duration"):
            meta["duration"] = info.get("duration") or 0
        x_len, y_len = _grid(meta)
        per_sheet = max(1, x_len * y_len)
        n_sheets = len(sprite_urls)
        total_slots = _total_slots(meta, n_sheets)
        real = _real_cell_count(meta, total_slots)
        targets = _pick_cell_indices(real, max_frames)

        # 按所属雪碧图分组，只下载"用得到"的图
        by_sheet: dict[int, list[int]] = {}
        for g in targets:
            sheet_no = min(g // per_sheet, n_sheets - 1)
            by_sheet.setdefault(sheet_no, []).append(g)
        if len(by_sheet) > _MAX_SHEETS_FETCH:
            keep = sorted(by_sheet)[:_MAX_SHEETS_FETCH]
            logger.warning(
                f"需覆盖的雪碧图 {len(by_sheet)} 张超过上限，仅取前 "
                f"{len(keep)} 张（时间轴尾部会缺帧）")
            by_sheet = {k: by_sheet[k] for k in keep}

        sem = asyncio.Semaphore(_SHEET_FETCH_CONCURRENCY)

        async def _fetch(sheet_no: int):
            async with sem:
                try:
                    data = await client.download_image(sprite_urls[sheet_no])
                except Exception as e:  # 单图失败不拖垮整体
                    logger.warning(
                        f"雪碧图下载异常（第 {sheet_no + 1} 张）: {redact_secrets(e)}")
                    return sheet_no, None
                return sheet_no, data

        results = await asyncio.gather(*(_fetch(k) for k in sorted(by_sheet)))
        got = {k: v for k, v in results if v}
        if not got:
            self.last_failure_reason = f"雪碧图下载失败（{len(by_sheet)} 张全失败）"
            logger.warning(
                f"雪碧图下载失败：需要 {len(by_sheet)} 张，全部失败 "
                f"（首张 {str(sprite_urls[0])[:100]}）")
            return None
        if len(got) < len(by_sheet):
            logger.warning(
                f"雪碧图部分下载失败：成功 {sorted(got)} / 需要 {sorted(by_sheet)}")

        frames: list[bytes] = []
        times: list[float] = []
        shifted = dropped = 0
        for sheet_no in sorted(got):
            wanted = by_sheet[sheet_no]
            report: dict = {}
            try:
                part = await asyncio.to_thread(
                    _extract_frames, got[sheet_no], meta, max_frames,
                    sheet_no, wanted, report)
            except Exception as e:
                logger.warning(
                    f"雪碧图切帧失败（第 {sheet_no + 1} 张）: {redact_secrets(e)}")
                continue
            shifted += int(report.get("blank_shifted") or 0)
            dropped += int(report.get("blank_dropped") or 0)
            if len(part) != len(wanted):
                # 丢帧只发生在尾部（越界/整段补黑），从头对齐是对的
                logger.warning(
                    f"雪碧图第 {sheet_no + 1} 张取帧数 {len(part)} ≠ 目标 {len(wanted)}"
                    f"（尾部缺帧，时间码按前 {min(len(part), len(wanted))} 帧对齐）")
            for i, data in enumerate(part):
                frames.append(data)
                times.append(_cell_timestamp(meta, wanted[i], real)
                             if i < len(wanted) else 0.0)

        if not frames:
            self.last_failure_reason = "雪碧图切帧结果为空（全部为空白帧）"
            logger.warning(
                f"雪碧图切帧结果为空：真实帧数 {real}/{total_slots}，"
                f"图 {len(got)}/{n_sheets}，目标索引 {targets}")
            return None

        # 这一行是"看得见"的关键：真实帧数 / 声明槽位 / 实际用了几张图
        logger.info(
            f"雪碧图抽帧：真实帧 {real}/{total_slots}，"
            f"图 {len(got)}/{n_sheets}，取 {len(frames)} 帧"
            + (f"，空槽回退 {shifted} / 丢弃 {dropped}" if (shifted or dropped) else "")
            + f"，索引 {targets}")
        self._frame_times = times

        desc_max = max(40, min(int(cfg.desc_max_chars or 120), 300))
        frame_desc = await self._describe_frames(frames, desc_max)
        if not frame_desc:
            return None
        summary = await self._summarize(info, frame_desc)
        return summary

    async def describe_timed(self, frames: list[bytes], times: list[float],
                             desc_max: int = 120) -> str | None:
        """对外入口：给定帧与各自的绝对时间，产出带时间码的帧描述。

        L3 细节回看复用同一套描述提示词与超时策略，避免出现"两套 prompt
        各说各话"。`_describe_frames` 的入参契约不变（见 `_frame_times` 注释）。
        """
        self.last_failure_reason = ""
        self._frame_times = list(times)
        return await self._describe_frames(frames, desc_max)

    async def _call_llm(self, prompt, llm_kwargs: dict, timeout_sec: float,
                        rpc_timeout_ms: int):
        """双层超时的 llm.generate（外层 wait_for + 内层 timeout_ms 覆盖 RPC 默认）。"""
        ctx = self._plugin.ctx
        call_capability = getattr(ctx, "call_capability", None)
        if callable(call_capability):
            return await asyncio.wait_for(
                call_capability("llm.generate", timeout_ms=rpc_timeout_ms,
                                prompt=prompt, **llm_kwargs),
                timeout=timeout_sec,
            )
        # 老 SDK 兜底
        return await asyncio.wait_for(
            ctx.llm.generate(prompt=prompt, **llm_kwargs),
            timeout=timeout_sec,
        )

    async def _describe_frames(self, frames: list[bytes], desc_max: int) -> str | None:
        """一次多图调用生成帧描述。帧的时间码由 `self._frame_times` 提供。

        v1.1.0：每帧带上绝对时间码。此前只说"按顺序对应不同时间点"，
        模型只能猜时间 —— 总结里的"时间脉络"其实是臆测，无法被引用。
        """
        llm_kwargs = self._plugin._resolve_vision_params()
        if not llm_kwargs and not self._plugin._vision_fallback_ok():
            self.last_failure_reason = "视觉任务/模型均未配置"
            logger.warning("视觉任务/模型均未配置，跳过关键帧识别")
            return None
        # 同为同步 CPU 操作（最多 9 帧 base64），一并丢线程池
        data_urls = await asyncio.to_thread(_frames_to_data_urls, frames)
        times = list(self._frame_times)[:len(data_urls)]
        if len(times) < len(data_urls):
            times += [0.0] * (len(data_urls) - len(times))
        timeline = "各帧对应的视频时间点：" + "、".join(
            f"第{i + 1}帧={_tc(t)}" for i, t in enumerate(times)) + "\n"
        content = [{"type": "text",
                    "text": _FRAME_DESC_PROMPT.format(
                        n=len(data_urls), max_chars=desc_max, timeline=timeline)}]
        for url in data_urls:
            content.append({"type": "image_url", "image_url": {"url": url}})
        prompt = [{"role": "user", "content": content}]
        try:
            result = await self._call_llm(prompt, llm_kwargs,
                                          VISION_TIMEOUT_SEC, VISION_RPC_TIMEOUT_MS)
        except asyncio.TimeoutError:
            self.last_failure_reason = f"帧描述超时（>{VISION_TIMEOUT_SEC}s）"
            logger.warning(f"关键帧识别超时（>{VISION_TIMEOUT_SEC}s）")
            return None
        except Exception as e:
            if _is_timeout(e):
                # 内层 RPC 超时先于外层 wait_for 抛出（见 _is_timeout 注释）
                self.last_failure_reason = (
                    f"帧描述超时（RPC {VISION_RPC_TIMEOUT_MS}ms 内未返回）")
                logger.warning(
                    f"关键帧识别超时（RPC {VISION_RPC_TIMEOUT_MS}ms）: {redact_secrets(e)}")
            else:
                self.last_failure_reason = f"帧描述异常: {redact_secrets(e)}"
                logger.warning(f"关键帧识别失败: {redact_secrets(e)}")
            return None
        text = self._extract_text(result)
        if not text:
            # 1.3.0 响应形态可能变化，空文本时打原文结构辅助定位
            self.last_failure_reason = "VLM 返回空文本（模型未产出内容）"
            try:
                import json as _json
                preview = _json.dumps(result, ensure_ascii=False, default=str)[:300]
            except Exception:
                preview = repr(result)[:300]
            logger.warning(f"关键帧识别返回空文本，响应原文: {preview}")
            return None
        return text

    async def _summarize(self, info: dict, frame_desc: str) -> str | None:
        """帧描述 → 宿主文本模型总结。"""
        llm_kwargs = self._plugin._resolve_summary_params()
        prompt = _SUMMARY_PROMPT.format(
            title=info.get("title") or "",
            owner=info.get("owner") or "",
            frames=frame_desc[:4000],
        )
        try:
            result = await self._call_llm(prompt, llm_kwargs,
                                          SUMMARY_TIMEOUT_SEC, SUMMARY_RPC_TIMEOUT_MS)
        except asyncio.TimeoutError:
            self.last_failure_reason = f"合成总结超时（>{SUMMARY_TIMEOUT_SEC}s）"
            logger.warning(f"关键帧总结超时（>{SUMMARY_TIMEOUT_SEC}s）")
            return None
        except Exception as e:
            if _is_timeout(e):
                self.last_failure_reason = (
                    f"合成总结超时（RPC {SUMMARY_RPC_TIMEOUT_MS}ms 内未返回）")
                logger.warning(
                    f"关键帧总结超时（RPC {SUMMARY_RPC_TIMEOUT_MS}ms）: {redact_secrets(e)}")
            else:
                self.last_failure_reason = f"合成总结异常: {redact_secrets(e)}"
                logger.warning(f"关键帧总结失败: {redact_secrets(e)}")
            return None
        text = self._extract_text(result)
        if not text:
            self.last_failure_reason = "合成总结返回空文本"
        return text

    @staticmethod
    def _extract_text(result) -> str | None:
        """从 llm.generate 响应提取正文（兼容多种字段形态，递归一层）。"""
        if isinstance(result, str) and result.strip():
            return result.strip()
        if not isinstance(result, dict):
            return None
        # Host 统一包装 {success, result}
        if result.get("success") is True and isinstance(
                result.get("result"), (dict, str)):
            inner = FrameVisionManager._extract_text(result["result"])
            if inner:
                return inner
        # OpenAI 风格 choices[0].message.content
        choices = result.get("choices")
        if isinstance(choices, list) and choices:
            msg = choices[0].get("message") if isinstance(
                choices[0], dict) else None
            content = (msg or {}).get("content") if isinstance(msg, dict) else None
            if isinstance(content, str) and content.strip():
                return content.strip()
        for key in ("text", "content", "result", "output", "message",
                    "response", "answer", "data"):
            val = result.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, dict):
                inner = FrameVisionManager._extract_text(val)
                if inner:
                    return inner
        return None
