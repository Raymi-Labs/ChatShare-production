"""Chrome Pool 四级活跃度 + relay_manager 单测。"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

# 直接从源码目录 import，不依赖安装
_RUNTIME = Path(__file__).resolve().parents[1] / "runtime"
sys.path.insert(0, str(_RUNTIME))

from chrome_pool import ChromePool, ChromeSlot  # noqa: E402
import relay_manager  # noqa: E402


# ---------------------------------------------------------------------------
# 辅助：构造最小 config
# ---------------------------------------------------------------------------

def _minimal_config(tmp_path: Path) -> dict:
    return {
        "profiles_dir": str(tmp_path / "profiles"),
        "state_dir": str(tmp_path / "state"),
        "chrome_bin": "/usr/bin/google-chrome",
        "accounts": {
            "acc-1": {"proxy": "", "version": 0, "origin": "https://chatgpt.com/"},
            "acc-2": {"proxy": "", "version": 0, "origin": "https://chatgpt.com/"},
        },
        "max_active": 2,
        "warm_ttl": 7200,
    }


# ---------------------------------------------------------------------------
# 场景 1: ChromeSlot 包含 last_evicted 字段，默认 0.0
# ---------------------------------------------------------------------------

def test_chrome_slot_has_last_evicted(tmp_path):
    slot = ChromeSlot(
        account_id="acc-1",
        cdp_port=9300,
        proxy="",
        profile_dir=tmp_path / "acc-1",
    )
    assert slot.last_evicted == 0.0


# ---------------------------------------------------------------------------
# 场景 2: LRU 驱逐后 last_evicted 被更新为近期时间戳
# ---------------------------------------------------------------------------

def test_lru_eviction_sets_last_evicted(tmp_path):
    cfg = _minimal_config(tmp_path)
    cfg["max_active"] = 1
    pool = ChromePool(cfg)

    fake_time = 1_700_000_000.0

    async def run():
        with patch("chrome_pool.time") as mock_time:
            mock_time.time.return_value = fake_time
            mock_time.monotonic = time.monotonic
            mock_time.sleep = time.sleep

            # 给 acc-1 创建 slot 并假装它有活跃进程
            slot1 = pool._get_or_create_slot("acc-1")
            mock_proc = MagicMock()
            mock_proc.poll.return_value = None
            slot1.process = mock_proc
            slot1.last_active = fake_time - 8000  # older than warm_ttl, falls out of within_ttl

            # 给 acc-2 触发 _start_chrome，会驱逐 acc-1
            slot2 = pool._get_or_create_slot("acc-2")

            with patch.object(pool, "_probe_cdp", return_value=True), \
                 patch.object(pool, "_spawn", return_value=MagicMock(poll=lambda: None)):
                # _start_chrome 内部会 evict lru (slot1) 再启动 slot2
                await pool._start_chrome(slot2)

            assert slot1.last_evicted == fake_time

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 场景 3: ensure_warm → process=None + checkpoint 新鲜 → L2（返回 None，启动后台任务）
# ---------------------------------------------------------------------------

def test_ensure_warm_l2_fresh_checkpoint(tmp_path):
    cfg = _minimal_config(tmp_path)
    pool = ChromePool(cfg)

    async def run():
        with patch.object(pool, "checkpoint_fresh", return_value=True), \
             patch.object(pool, "_start_chrome") as mock_start:
            result = await pool.ensure_warm("acc-1")
        assert result is None
        mock_start.assert_not_called()
        slot = pool._slots["acc-1"]
        assert slot.warmup_task is not None

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 场景 4: ensure_warm → process=None + checkpoint 陈旧 → L3（同步启动，mock 返回 True）
# ---------------------------------------------------------------------------

def test_ensure_warm_l3_stale_checkpoint(tmp_path):
    cfg = _minimal_config(tmp_path)
    pool = ChromePool(cfg)

    async def run():
        with patch.object(pool, "checkpoint_fresh", return_value=False), \
             patch.object(pool, "_start_chrome", return_value=True) as mock_start:
            result = await pool.ensure_warm("acc-1")
        assert result == pool._slots["acc-1"].cdp_port
        mock_start.assert_called_once()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 场景 5: relay_manager.wait_ready 在进程提前退出时返回 False
# ---------------------------------------------------------------------------

def test_relay_wait_ready_process_exited():
    proc = MagicMock()
    proc.poll.return_value = 1  # 已退出
    result = relay_manager.wait_ready(proc, local_port=19999, timeout=0.3)
    assert result is False


# ---------------------------------------------------------------------------
# 场景 6: 活跃 slot 数量恒 ≤ max_active（超过时触发 LRU）
# ---------------------------------------------------------------------------

def test_active_slots_bounded_by_max_active(tmp_path):
    cfg = _minimal_config(tmp_path)
    cfg["max_active"] = 2
    cfg["accounts"] = {
        f"acc-{i}": {"proxy": "", "version": 0, "origin": "https://chatgpt.com/"}
        for i in range(4)
    }
    pool = ChromePool(cfg)

    async def run():
        # 给 acc-0 和 acc-1 创建假活跃进程
        for i in range(2):
            slot = pool._get_or_create_slot(f"acc-{i}")
            mock_proc = MagicMock()
            mock_proc.poll.return_value = None
            slot.process = mock_proc
            slot.last_active = time.time() - (i * 10)  # acc-0 最新，acc-1 更旧

        # 尝试启动 acc-2，应驱逐 LRU（acc-1）
        slot2 = pool._get_or_create_slot("acc-2")
        with patch.object(pool, "_probe_cdp", return_value=True), \
             patch.object(pool, "_spawn", return_value=MagicMock(poll=lambda: None)):
            await pool._start_chrome(slot2)

        active = [
            s for s in pool._slots.values()
            if s.process is not None and s.process.poll() is None
        ]
        assert len(active) <= cfg["max_active"]

    asyncio.run(run())
