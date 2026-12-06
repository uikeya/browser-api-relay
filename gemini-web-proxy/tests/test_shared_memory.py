"""共享记忆读写、去重、裁剪、格式化。"""

from __future__ import annotations

import json
from pathlib import Path

from app.shared_memory import SharedMemory


async def test_add_and_all(tmp_path: Path):
    m = SharedMemory(tmp_path / "sm.json")
    assert await m.add("用户爱吃白米饭", "group:1")
    assert await m.add("用户叫小明", "direct:2")
    entries = await m.all()
    assert len(entries) == 2
    assert entries[0]["content"] == "用户爱吃白米饭"
    assert entries[0]["source_session"] == "group:1"
    assert entries[1]["id"] != entries[0]["id"]


async def test_dedup(tmp_path: Path):
    m = SharedMemory(tmp_path / "sm.json", dedup=True)
    assert await m.add("喜欢猫")
    assert not await m.add("喜欢猫")
    assert not await m.add("  喜欢 猫  ")  # 空白归一化后重复
    assert len(await m.all()) == 1


async def test_max_entries_trim(tmp_path: Path):
    m = SharedMemory(tmp_path / "sm.json", max_entries=3)
    for i in range(5):
        await m.add(f"记忆{i}")
    entries = await m.all()
    assert [e["content"] for e in entries] == ["记忆2", "记忆3", "记忆4"]


async def test_delete(tmp_path: Path):
    m = SharedMemory(tmp_path / "sm.json")
    await m.add("怕辣")
    await m.add("喜欢鲸鱼")
    assert await m.delete("怕辣") == 1
    assert await m.delete("不存在") == 0
    assert [e["content"] for e in await m.all()] == ["喜欢鲸鱼"]


async def test_persist_reload(tmp_path: Path):
    p = tmp_path / "sm.json"
    m1 = SharedMemory(p)
    await m1.add("重启还在")
    m2 = SharedMemory(p)
    assert [e["content"] for e in await m2.all()] == ["重启还在"]


async def test_format_block(tmp_path: Path):
    m = SharedMemory(tmp_path / "sm.json")
    assert m.format_block() == ""
    await m.add("第一条")
    await m.add("第二条")
    block = m.format_block()
    assert block.startswith("[全局长期记忆]")
    assert "第二条" in block
    assert "第一条" in block
    assert block.endswith("[/全局长期记忆]")
    # 最新在前
    assert block.index("第二条") < block.index("第一条")


async def test_empty_content_ignored(tmp_path: Path):
    m = SharedMemory(tmp_path / "sm.json")
    assert not await m.add("   ")
    assert await m.all() == []
