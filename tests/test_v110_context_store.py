"""v1.1.0 会话上下文落盘（Q4 = 落盘）回归。

三条不可退让的性质：
1. **坏文件不炸**：手改坏 JSON / 半截写入，必须按空处理并继续启动
2. **原子写**：写盘中途失败不能留下半截文件
3. **双收敛**：LRU 容量上限 + TTL 过期，两者都要真的生效
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import video_context  # noqa: E402
from video_context import VideoContextStore  # noqa: E402

REC = {"bvid": "BV1fq4y1u7nC", "cid": 445292108, "page": 1,
       "title": "记忆管理局 概念PV", "duration": 91}


def _store(tmp_path, **kw):
    return VideoContextStore(tmp_path / "video_context.json", **kw)


class TestRoundTrip:
    def test_put_get_persists_across_instances(self, tmp_path):
        s1 = _store(tmp_path)
        s1.put("qq:group:1", REC)
        s1.flush()
        s2 = _store(tmp_path)          # 模拟重启
        got = s2.get("qq:group:1")
        assert got is not None
        assert got["bvid"] == "BV1fq4y1u7nC"
        assert got["cid"] == 445292108

    def test_only_mechanical_fields_stored(self, tmp_path):
        """纪律：不存模型输出、不存聊天内容。"""
        s = _store(tmp_path)
        s.put("k", {**REC, "model_output": "长得像这样的一句话",
                    "raw_message": "用户原话", "evil": "x"})
        s.flush()
        on_disk = json.loads((tmp_path / "video_context.json").read_text("utf-8"))
        stored = on_disk["chats"]["k"]
        assert "model_output" not in stored and "raw_message" not in stored
        assert set(stored) == {"bvid", "cid", "page", "title", "duration",
                               "updated_at"}

    def test_empty_key_ignored(self, tmp_path):
        s = _store(tmp_path)
        s.put("", REC)
        assert len(s) == 0


class TestCorruption:
    def test_broken_json_degrades_to_empty(self, tmp_path):
        p = tmp_path / "video_context.json"
        p.write_text("{ this is not json", encoding="utf-8")
        s = VideoContextStore(p)
        assert len(s) == 0
        # 仍然可写
        s.put("k", REC)
        assert s.get("k")["bvid"] == REC["bvid"]

    def test_wrong_shape_degrades(self, tmp_path):
        p = tmp_path / "video_context.json"
        p.write_text('["a", "b"]', encoding="utf-8")
        assert len(VideoContextStore(p)) == 0

    def test_missing_file_is_fine(self, tmp_path):
        assert len(_store(tmp_path)) == 0

    def test_unwritable_path_does_not_raise(self, tmp_path):
        s = VideoContextStore(tmp_path / "no_such_dir" / "x" / "c.json")
        s.put("k", REC)          # 目录会被自动创建
        assert s.get("k") is not None


class TestConvergence:
    def test_lru_capacity(self, tmp_path):
        s = _store(tmp_path, max_entries=3)
        for i in range(5):
            s.put(f"k{i}", {**REC, "bvid": f"BV{i}"})
        assert len(s) == 3
        assert s.get("k0") is None and s.get("k1") is None
        assert s.get("k4") is not None

    def test_touch_moves_to_newest(self, tmp_path):
        s = _store(tmp_path, max_entries=2)
        s.put("a", REC)
        s.put("b", REC)
        s.put("a", REC)          # a 变最新
        s.put("c", REC)          # 应淘汰 b
        assert s.get("a") is not None
        assert s.get("b") is None

    def test_ttl_expiry_on_get(self, tmp_path):
        s = _store(tmp_path, ttl_sec=1)
        s.put("k", REC)
        assert s.get("k") is not None
        time.sleep(1.05)
        assert s.get("k") is None

    def test_prune_removes_expired(self, tmp_path):
        s = _store(tmp_path, ttl_sec=1)
        s.put("a", REC)
        s.put("b", REC)
        time.sleep(1.05)
        assert s.prune() == 2
        assert len(s) == 0

    def test_expired_dropped_on_load(self, tmp_path):
        p = tmp_path / "video_context.json"
        old = time.time() - 10_000
        p.write_text(json.dumps({"version": 1, "chats": {
            "stale": {**REC, "updated_at": old},
        }}), encoding="utf-8")
        s = VideoContextStore(p, ttl_sec=60)
        assert len(s) == 0
