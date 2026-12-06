"""攒段队列。"""

import asyncio

from app.debouncer import Debouncer
from app.config import DebounceConfig


async def test_disabled_pass_through():
    d = Debouncer(DebounceConfig(enabled=False, prefixes=["group:"]))
    assert not d.applies("group:1")
    assert not d.applies("anything")


async def test_applies_prefix():
    d = Debouncer(DebounceConfig(enabled=True, prefixes=["group:"]))
    assert d.applies("group:123")
    assert not d.applies("direct:1")


async def test_combine_last_gets_text():
    cfg = DebounceConfig(enabled=True, wait_sec=0.1, max_sec=0.5, earlier_policy="empty")
    d = Debouncer(cfg)
    r1 = await d.submit("group:1", "第一条")
    r2 = await d.submit("group:1", "第二条")
    await d.wait(r1, timeout=2)
    await d.wait(r2, timeout=2)
    assert r2.is_last
    assert "第一条" in r2.combined_text
    assert "第二条" in r2.combined_text
    if cfg.earlier_policy == "empty":
        assert r1.skipped


async def test_wait_policy_earlier_also_gets_combined():
    cfg = DebounceConfig(enabled=True, wait_sec=0.1, max_sec=0.5, earlier_policy="wait")
    d = Debouncer(cfg)
    r1 = await d.submit("group:2", "A")
    r2 = await d.submit("group:2", "B")
    await d.wait(r1, timeout=2)
    await d.wait(r2, timeout=2)
    assert not r1.skipped
    assert r1.combined_text == r2.combined_text
