"""细节回看（L3）：playurl 取流 → ffmpeg 远程 seek → 段内多候选取最锐。

与 frame_vision 的分工（不要合并）：

| | frame_vision（L2b） | frame_zoom（L3，本模块） |
|---|---|---|
| 帧来源 | B 站官方雪碧图 | 原始视频流（dash） |
| 时间分辨率 | 固定 5 秒/帧 | 任意时刻 |
| 单帧分辨率 | 480×270 | 480P / 1080P |
| 依赖 | httpx + Pillow | **外加 ffmpeg** |
| 成本 | 免费 | 一次 ~184KB 下载 + 一次解码 |

**安全前提**：`check_plugin.py` 的 `CAPABILITY_MAP` 共 74 项，
**没有"启动子进程"这一能力** —— 拉起 ffmpeg 是宿主完全不可见的行为。
因此下面五条护栏必须自己写死，不能指望宿主兜底：

1. 可执行文件路径只来自配置或 `shutil.which`，**绝不接受消息正文输入**
2. `-ss` 先转 float 再格式化，杜绝参数注入
3. 每个进程超时 + 整体 `wait_for` 总闸
4. stdout 单帧字节上限
5. 并发上限（防同群刷屏把 CPU 打满）

本模块**不出现 `self.ctx`**（插件铁律：非 plugin.py 模块写 `ctx.*` 会导致
静态检查全绿、真机拒绝授权）。所有宿主能力经回调注入。
"""
from __future__ import annotations

import asyncio
import math
import shutil
from dataclasses import dataclass, field

try:  # Pillow 已在 manifest 声明；缺失时优雅降级
    from PIL import Image
    _PIL_OK = True
except Exception:  # pragma: no cover
    Image = None
    _PIL_OK = False

# B 站 CDN 对空 UA / 无 Referer 一律 403（2026-10-28 实测三组均为 403）
BILI_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")
BILI_REFERER = "https://www.bilibili.com"

# 单个 ffmpeg 进程超时（冷启动 + 远程 seek + 解码一帧）
# ⚠️ 实测（2026-10-29，ffmpeg 8.1.2，480P 流）：**单次取帧 9~14 秒**，
# 瓶颈不是解码而是「每次进程都要重新做 TLS 握手 + 连 CDN」。
# 原值 15s 只剩 1 秒余量，网稍慢就必然超时 → 抬到 30s。
FRAME_TIMEOUT_SEC = 30.0
# 整次回看的总预算：并发扇出后再兜一层，防止慢网下无限拖
ZOOM_TOTAL_BUDGET_SEC = 75.0
# 单帧输出字节上限
MAX_FRAME_BYTES = 8 * 1024 * 1024
# 段内候选帧数（比锐度取最锐）
DEFAULT_CANDIDATES = 3
# 并发上限：取帧是**网络受限**而非 CPU 受限（每进程只解 1 帧），
# 实测并发 5 比串行快 2~3 倍。
DEFAULT_CONCURRENCY = 5
# 段内候选点的边距比例（躲开转场起止）
CANDIDATE_MARGIN = 0.25

_FFMPEG_MIN_OK_CODE = 0


class NoLogger:
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass
    def debug(self, msg): pass


logger = NoLogger()


def set_zoom_logger(custom_logger):
    global logger
    logger = custom_logger


@dataclass
class ZoomResult:
    """一次回看的结果。`frames` 为 (绝对秒, JPEG bytes) 列表。"""
    frames: list[tuple[float, bytes]] = field(default_factory=list)
    quality: int = 0
    width: int = 0
    height: int = 0
    degraded: bool = False
    reason: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.frames)


# ── 纯函数（无 IO，可脱机单测） ──────────────────────────────

def candidate_times(start: float, end: float, n: int = DEFAULT_CANDIDATES) -> list[float]:
    """在 [start, end] 内取 n 个候选时刻，两端留边距躲开转场起止。

    段太短（< 0.3s）时退回段中点 —— 3 个几乎相同的时刻没有比较意义。
    """
    start = float(start)
    end = float(end)
    if not (math.isfinite(start) and math.isfinite(end)):
        raise ValueError(f"时间必须是有限数: {start!r}, {end!r}")
    if end < start:
        start, end = end, start
    span = end - start
    n = max(1, int(n))
    if span < 0.3 or n == 1:
        return [start + span / 2]
    pad = min(CANDIDATE_MARGIN * span, span / 3)
    inner = span - pad * 2
    return [start + pad + inner * i / (n - 1) for i in range(n)]


def format_seek(seconds: float) -> str:
    """把秒格式化成 ffmpeg 的 `-ss` 值。

    先 float 再格式化 —— 这是**参数注入的唯一关口**：
    任何非数值输入在这里就抛错，不会被拼进命令行。
    """
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        raise ValueError(f"-ss 参数非法: {seconds!r}") from None
    if not math.isfinite(value):
        raise ValueError(f"-ss 参数非有限数: {seconds!r}")
    if value < 0:
        value = 0.0
    return f"{value:.3f}"


def laplacian_variance(image) -> float:
    """3×3 Laplacian 方差，越大越锐。

    为什么不用"取段中点"或"直方图最接近均值"：模糊不改变颜色分布，
    淡入/对焦中/高斯模糊转场的中间帧，直方图法完全看不出来。
    （思路来自 Pech-Pacheco et al. 2000 的对焦测度；
    同 dsh-video-storyboard 的 `sheet.js:sharpness`，此处用 Pillow 独立实现。）
    """
    if image is None:
        return 0.0
    gray = image.convert("L")
    w, h = gray.size
    if w < 3 or h < 3:
        return 0.0
    px = gray.load()
    acc = 0.0
    acc2 = 0.0
    count = 0
    for y in range(1, h - 1):
        for x in range(1, w - 1):
            v = (-4 * px[x, y] + px[x - 1, y] + px[x + 1, y]
                 + px[x, y - 1] + px[x, y + 1])
            acc += v
            acc2 += v * v
            count += 1
    if count == 0:
        return 0.0
    mean = acc / count
    return acc2 / count - mean * mean


def build_ffmpeg_args(ffmpeg_path: str, stream_url: str, at: float,
                      max_edge: int = 1280, user_agent: str = BILI_UA,
                      referer: str = BILI_REFERER) -> list[str]:
    """构造取一帧的 ffmpeg 参数。

    **顺序不可变**：`-user_agent` / `-referer` 必须在 `-i` 之前，
    否则 ffmpeg 会当成输出侧选项直接报错（且报错文本很容易被误读成网络问题）。
    """
    if not str(stream_url or "").lower().startswith(("http://", "https://")):
        raise ValueError("流地址必须是 http(s)")
    seek = format_seek(at)
    vf = (f"scale='min({int(max_edge)},iw)':'-2'" if max_edge else "scale=iw:ih")
    return [
        str(ffmpeg_path), "-hide_banner", "-v", "error", "-nostdin",
        "-user_agent", str(user_agent),
        "-referer", str(referer),
        "-ss", seek,
        "-i", str(stream_url),
        "-an", "-sn", "-frames:v", "1",
        "-vf", vf,
        "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "3",
        "pipe:1",
    ]


# ── IO 层 ──────────────────────────────────────────────────

async def probe_ffmpeg(ffmpeg_path: str = "") -> tuple[bool, str]:
    """探测 ffmpeg 是否可用。返回 (可用, 版本或失败原因)。

    路径来源只有两种：显式配置、PATH。**不接受任何外部输入**。
    """
    path = str(ffmpeg_path or "").strip() or shutil.which("ffmpeg") or ""
    if not path:
        return False, "未找到 ffmpeg（PATH 与配置均为空）"
    try:
        proc = await asyncio.create_subprocess_exec(
            path, "-version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=8.0)
    except FileNotFoundError:
        return False, f"ffmpeg 不存在: {path}"
    except asyncio.TimeoutError:
        return False, f"ffmpeg -version 超时（8s）: {path}"
    except Exception as e:  # pragma: no cover
        return False, f"ffmpeg 探测异常: {e}"
    if proc.returncode != _FFMPEG_MIN_OK_CODE:
        return False, f"ffmpeg -version 退出码 {proc.returncode}: {path}"
    first = (out or b"").decode("utf-8", "replace").splitlines()
    version = first[0][:80] if first else path
    return True, version


async def _run_ffmpeg(args: list[str], timeout: float) -> bytes | None:
    """跑一次 ffmpeg，取 stdout 的单帧字节。任何失败返回 None（不抛）。

    `finally` 里**必须 kill**：外层 `asyncio.wait_for` 超时会以
    `CancelledError`（BaseException，不是 Exception）打断这里，
    不兜住就会留下僵尸子进程，继续占并发信号量与 CPU。
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        logger.warning(f"ffmpeg 不可执行: {args[0]}")
        return None
    except Exception as e:  # pragma: no cover
        logger.warning(f"ffmpeg 启动异常: {e}")
        return None
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning(f"ffmpeg 取帧超时（>{timeout:.0f}s）@ {args[args.index('-ss') + 1]}s")
        return None
    except Exception as e:  # pragma: no cover
        logger.warning(f"ffmpeg 运行异常: {e}")
        return None
    finally:
        # 超时 / 被外层取消 / 正常结束都走这里。已结束的进程 returncode 非 None，
        # 重复 kill 无副作用；仍存活的必须杀掉，否则僵尸进程会一直占并发额度。
        # 注意：这里**不能 await**（finally 处于取消传播路径上，await 会吃掉
        # CancelledError 或再次被打断）；kill 本身是同步调用，够用。
        if proc.returncode is None:
            try:
                proc.kill()
            except Exception:  # pragma: no cover
                pass
    if proc.returncode != 0:
        tail = (err or b"").decode("utf-8", "replace").strip().splitlines()[-2:]
        logger.warning(f"ffmpeg 退出码 {proc.returncode}: {' | '.join(tail)}")
        return None
    if not out:
        logger.warning("ffmpeg 返回空帧（seek 点可能超出片尾）")
        return None
    if len(out) > MAX_FRAME_BYTES:
        logger.warning(f"ffmpeg 输出 {len(out)} 字节超上限 {MAX_FRAME_BYTES}，丢弃")
        return None
    return out


def _decode(image_bytes: bytes):
    if not _PIL_OK:  # pragma: no cover
        return None
    try:
        return Image.open(__import__("io").BytesIO(image_bytes)).convert("RGB")
    except Exception:  # pragma: no cover
        return None


class FrameZoom:
    """细节回看执行器。构造时注入宿主能力，本类不碰 `ctx`。"""

    def __init__(self, *, ffmpeg_path: str = "", logger_fn=None,
                 max_edge: int = 1280, concurrency: int = DEFAULT_CONCURRENCY,
                 candidates: int = DEFAULT_CANDIDATES,
                 total_budget: float = ZOOM_TOTAL_BUDGET_SEC):
        self._ffmpeg_path = str(ffmpeg_path or "")
        self._max_edge = int(max_edge or 1280)
        self._candidates = max(1, min(int(candidates or DEFAULT_CANDIDATES), 5))
        self._sem = asyncio.Semaphore(max(1, int(concurrency or DEFAULT_CONCURRENCY)))
        self._total_budget = max(15.0, float(total_budget or ZOOM_TOTAL_BUDGET_SEC))
        self._probe: tuple[bool, str] | None = None
        if logger_fn is not None:  # pragma: no cover
            set_zoom_logger(logger_fn)

    async def available(self) -> tuple[bool, str]:
        """探测结果缓存到实例上 —— 每次回看都 spawn 一次 `-version` 没必要。"""
        if self._probe is None:
            self._probe = await probe_ffmpeg(self._ffmpeg_path)
        return self._probe

    def invalidate(self) -> None:
        """配置变更后清缓存，让下次 `available()` 重新探测。"""
        self._probe = None

    async def zoom(self, stream_url: str, start: float, end: float,
                   cells: int = 3, quality: int = 0,
                   width: int = 0, height: int = 0,
                   degraded: bool = False, degraded_reason: str = "") -> ZoomResult:
        """在 [start, end] 内取 `cells` 帧，每帧从多个候选里取最锐的一张。"""
        result = ZoomResult(quality=quality, width=width, height=height,
                            degraded=degraded, reason=degraded_reason)
        ok, detail = await self.available()
        if not ok:
            result.reason = f"ffmpeg 不可用：{detail}"
            logger.warning(f"细节回看不可用：{detail}")
            return result

        times = candidate_times(start, end, 1)
        # 每一帧在自己所属的子区段里挑候选点
        cells = max(1, min(int(cells or 1), 6))
        span = max(0.0, float(end) - float(start))
        plan: list[tuple[float, list[float]]] = []
        for i in range(cells):
            seg_start = float(start) + span * i / cells
            seg_end = float(start) + span * (i + 1) / cells
            plan.append((seg_start + (seg_end - seg_start) / 2,
                         candidate_times(seg_start, seg_end, self._candidates)))

        async def _grab(t: float):
            """取一个时刻的单帧 + 算锐度。"""
            async with self._sem:
                try:
                    args = build_ffmpeg_args(self._ffmpeg_path, stream_url,
                                             t, self._max_edge)
                except ValueError as e:
                    logger.warning(f"取帧参数非法: {e}")
                    return None
                data = await _run_ffmpeg(args, FRAME_TIMEOUT_SEC)
            if not data:
                return None
            img = _decode(data)
            score = laplacian_variance(img) if img is not None else 0.0
            return (t, data, score)

        async def _one(cands: list[float]):
            """一格内的多个候选**并发**取，再比锐度取最锐。

            ⚠️ 必须并发：实测单次 ffmpeg 取帧 9~14 秒，瓶颈是每次进程
            重新做 TLS 握手 + 连 CDN，不是解码。串行 3 个候选要 30s+，
            并发后墙钟约等于 1 次（受 `_sem` 上限约束）。
            """
            got = [r for r in await asyncio.gather(*(_grab(t) for t in cands)) if r]
            if not got:
                return None
            t, data, _ = max(got, key=lambda x: x[2])
            return (t, data)

        try:
            picked = await asyncio.wait_for(
                asyncio.gather(*(_one(cs) for _, cs in plan)),
                timeout=self._total_budget,
            )
        except asyncio.TimeoutError:
            # 超预算必须整体放弃（子进程已在 _run_ffmpeg 的 finally 里被 kill）
            result.reason = f"整体取帧超时（>{self._total_budget:.0f}s）"
            logger.warning(
                f"细节回看整体超时：预算 {self._total_budget:.0f}s，"
                f"计划 {cells} 格 × {self._candidates} 候选")
            return result
        result.frames = [p for p in picked if p]
        if not result.frames:
            result.reason = result.reason or "所有候选帧都没取到（流地址可能已过期）"
            logger.warning(f"细节回看无产出：{result.reason}")
            return result
        logger.info(
            f"细节回看：{len(result.frames)}/{cells} 帧，"
            f"qn={quality} {width}x{height}"
            + (f"，降级（{degraded_reason}）" if degraded else ""))
        return result
