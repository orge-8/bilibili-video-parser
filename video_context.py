"""会话上下文存储：「这个群上一次看的是哪个视频」。

为什么需要：`/bili zoom 12:30` 只说时间、不说视频，必须能反查到
上一次解析的 `bvid/cid/page`。跨重启也要在（用户明确要求落盘）。

**只存机械标识**（bvid/cid/page/title/duration/时间戳），
**不存模型输出、不存聊天内容**。这条纪律来自 dsh-video-storyboard 的
`memory.js`：`cache` 回答"这段算过没有"，`memory` 回答"这个片子我看过没有"，
两者都不能把上一次的结论当成事实带进新对话。

失败策略：**读坏即空、写坏只 warn**。持久化是增强，不是主链路的前提。
本模块不依赖 `ctx`（插件铁律：非 plugin.py 模块写 `ctx.*` 会让静态检查
全绿而真机拒绝授权），路径与 logger 均由调用方注入。
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

SCHEMA_VERSION = 1
DEFAULT_MAX_ENTRIES = 64
DEFAULT_TTL_SEC = 7 * 24 * 3600


class _NoLogger:
    def info(self, msg): pass
    def warning(self, msg): pass


class VideoContextStore:
    """按会话键记录"最近解析过的视频"。LRU 容量 + TTL 双收敛。"""

    def __init__(self, path: Path | str | None, *,
                 max_entries: int = DEFAULT_MAX_ENTRIES,
                 ttl_sec: float = DEFAULT_TTL_SEC,
                 logger=None):
        self._path = Path(path) if path else None
        self._max = max(1, int(max_entries or DEFAULT_MAX_ENTRIES))
        # 下限只防 0/负数（TTL=0 会让刚写入就过期），不设业务下限：
        # 调用方（含测试）可能确实需要很短的 TTL
        self._ttl = max(1.0, float(ttl_sec or DEFAULT_TTL_SEC))
        self._log = logger or _NoLogger()
        self._data: dict[str, dict] = {}
        self._dirty = False
        self._writes = 0
        self._load()

    # -- 读写 --

    def _load(self) -> None:
        if self._path is None:
            return
        try:
            if not self._path.exists():
                return
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("根节点不是对象")
            chats = raw.get("chats")
            if not isinstance(chats, dict):
                raise ValueError("chats 不是对象")
            now = time.time()
            kept = {k: v for k, v in chats.items()
                    if isinstance(v, dict) and now - float(v.get("updated_at") or 0) < self._ttl}
            self._data = kept
            self._log.info(f"视频上下文已载入 {len(kept)} 条（原始 {len(chats)} 条）")
        except Exception as e:
            # 坏文件不阻塞启动：清空内存态，下次写入时自然覆盖
            self._log.warning(f"视频上下文读取失败，按空处理: {e}")
            self._data = {}

    def _save(self) -> None:
        if self._path is None or not self._dirty:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"version": SCHEMA_VERSION, "chats": self._data}
            text = json.dumps(payload, ensure_ascii=False, indent=None)
            # 原子替换：进程被杀时不会留下半截 JSON
            fd, tmp = tempfile.mkstemp(dir=str(self._path.parent),
                                       prefix=".video_context.", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(text)
                os.replace(tmp, self._path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            self._dirty = False
            self._writes += 1
        except Exception as e:
            self._log.warning(f"视频上下文写入失败（不影响主链路）: {e}")

    # -- 对外 --

    def put(self, key: str, record: dict) -> None:
        key = str(key or "").strip()
        if not key or not isinstance(record, dict):
            return
        item = {k: record.get(k) for k in
                ("bvid", "cid", "page", "title", "duration")}
        item["updated_at"] = time.time()
        self._data.pop(key, None)      # 重新插入以刷新 LRU 位置
        self._data[key] = item
        now = item["updated_at"]
        # TTL 清理
        self._data = {k: v for k, v in self._data.items()
                      if now - float(v.get("updated_at") or 0) < self._ttl}
        # 容量收敛：丢最旧
        while len(self._data) > self._max:
            oldest = min(self._data, key=lambda k: self._data[k].get("updated_at") or 0)
            self._data.pop(oldest, None)
        self._dirty = True
        # 每 100 次落盘一次之外的写入也落盘：状态很轻，且丢一次就少一次追问能力
        self._save()

    def get(self, key: str) -> dict | None:
        key = str(key or "").strip()
        item = self._data.get(key)
        if not item:
            return None
        if time.time() - float(item.get("updated_at") or 0) >= self._ttl:
            self._data.pop(key, None)
            self._dirty = True
            return None
        return dict(item)

    def prune(self) -> int:
        """显式清理过期项，返回清理条数。"""
        now = time.time()
        before = len(self._data)
        self._data = {k: v for k, v in self._data.items()
                      if now - float(v.get("updated_at") or 0) < self._ttl}
        removed = before - len(self._data)
        if removed:
            self._dirty = True
            self._save()
        return removed

    def flush(self) -> None:
        self._save()

    def __len__(self) -> int:
        return len(self._data)
