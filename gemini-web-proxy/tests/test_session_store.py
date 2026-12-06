"""50 轮自动重置 / 会话持久化。"""

import sqlite3
import pytest

from app.session_store import SessionRecord, SessionStore, normalize_browser_conversation_url


async def test_new_session_empty(store: SessionStore):
    rec = await store.get("group:1")
    assert rec.session_key == "group:1"
    assert not rec.has_web_session
    assert rec.turn_count == 0
    assert not await store.should_reset(rec)


async def test_save_and_reload(store: SessionStore):
    rec = await store.get("direct:42")
    rec.cid = "c1"
    rec.rid = "r1"
    rec.rcid = "rc1"
    rec.turn_count = 2
    await store.save(rec)
    again = await store.get("direct:42")
    assert again.cid == "c1"
    assert again.has_web_session
    assert again.turn_count == 2


async def test_max_turns_reset(store: SessionStore):
    """max_turns=3（conftest），到 3 轮应归档并清空指针。"""
    rec = await store.get("group:x")
    for i in range(3):
        rec.cid = f"c{i}"
        rec.rid = "r"
        rec.rcid = "rc"
        rec.turn_count = i + 1
        await store.save(rec)
        rec = await store.get("group:x")
    assert rec.turn_count == 3
    assert await store.should_reset(rec)
    reset = await store.archive_and_reset(rec, reason="max_turns")
    assert reset.cid == ""
    assert reset.turn_count == 0
    assert not reset.has_web_session
    # 再查一次，仍是新会话
    after = await store.get("group:x")
    assert after.turn_count == 0
    assert not after.has_web_session


async def test_manual_reset(store: SessionStore):
    rec = await store.get("s1")
    rec.cid = "xxx"
    rec.turn_count = 10
    await store.save(rec)
    await store.archive_and_reset(rec, reason="manual")
    after = await store.get("s1")
    assert after.cid == ""
    assert after.turn_count == 0


async def test_strict_url_collision_is_atomic_retired_and_releases_only_loser(store):
    import asyncio
    url = "https://gemini.google.com/app/shared"
    first = await store.get("sess:alpha:one")
    second = await store.get("sess:beta:two")
    await store.record_browser_send(first.session_key, "m1", awaiting_url=True)
    await store.record_browser_send(second.session_key, "m2", awaiting_url=True)
    results = await asyncio.gather(
        store.bind_strict_browser_url(first, url, "m1"),
        store.bind_strict_browser_url(second, url, "m2"),
    )
    assert sorted(results) == [False, True]
    loser = second if results[0] else first
    winner = first if results[0] else second
    loser_id = "m2" if results[0] else "m1"
    assert await store.browser_send_state(loser.session_key, loser_id) == (True, False)
    assert not (await store.get(loser.session_key)).cid
    assert await store.browser_url_conflicted(winner.session_key, url)
    restored = SessionStore(store.path)
    try:
        assert await restored.browser_url_conflicted(winner.session_key, url)
    finally:
        restored.close()


async def test_legacy_duplicates_are_retired_even_after_first_is_archived(store):
    url = "https://gemini.google.com/app/legacy"
    first = await store.get("sess:beta:one")
    second = await store.get("sess:beta:two")
    first.cid = second.cid = url
    await store.save(first)
    await store.save(second)
    assert await store.browser_url_conflicted(first.session_key, url)
    await store.archive_and_reset(first, reason="browser_url_conflict")
    assert await store.browser_url_conflicted(second.session_key, url)
    assert (await store.get(second.session_key)).cid == url


async def test_distinct_sessions_sharing_url_conflict_regardless_of_prefix(store):
    url = "https://gemini.google.com/app/shared-any"
    ordinary = await store.get("legacy-session")
    ordinary.cid = url
    await store.save(ordinary)
    other = await store.get("sess:alpha:one")
    assert not await store.bind_strict_browser_url(other, url, "m1")
    assert await store.browser_url_conflicted("legacy-session", url)
    assert (await store.get(ordinary.session_key)).cid == url


async def test_collision_clears_only_the_colliding_request_pending_flag(store):
    url = "https://gemini.google.com/app/in-use"
    owner = await store.get("sess:beta:owner")
    owner.cid = url
    await store.save(owner)
    other = await store.get("sess:alpha:other")
    await store.record_browser_send(other.session_key, "first", awaiting_url=True)
    await store.record_browser_send(other.session_key, "second", awaiting_url=True)
    assert not await store.bind_strict_browser_url(other, url, "first")
    rows = store._conn.execute(
        "SELECT request_id, awaiting_url FROM browser_sends WHERE session_key = ? ORDER BY request_id",
        (other.session_key,),
    ).fetchall()
    assert [(row[0], row[1]) for row in rows] == [("first", 0), ("second", 1)]


async def test_migrates_legacy_receipts_without_replaying_them(tmp_path):
    db = tmp_path / "legacy.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE browser_sends (session_key TEXT, request_id TEXT, awaiting_url INTEGER, "
            "PRIMARY KEY (session_key, request_id))"
        )
        conn.execute("INSERT INTO browser_sends VALUES ('sess:route:session', 'legacy', 1)")
    store = SessionStore(db)
    key = "sess:route:session"
    try:
        [legacy] = await store.browser_pending_sends(key)
        assert (legacy.request_id, legacy.claimed_at, legacy.target_id) == ("legacy", 0, "")
        await store.expire_browser_send(key, "legacy")
        assert await store.browser_send_state(key, "legacy") == (True, False)
        assert not await store.record_browser_send(key, "legacy", awaiting_url=True, target_id="old")

        assert await store.record_browser_send(key, "new", awaiting_url=True, target_id="target-42")
        [pending] = await store.browser_pending_sends(key)
        assert pending.claimed_at > 0 and pending.target_id == "target-42"
        await store.release_browser_send(key, "new")
        assert await store.browser_send_state(key, "new") == (False, False)
        assert await store.record_browser_send(key, "new", awaiting_url=True, target_id="target-43")
    finally:
        store.close()

    reopened = SessionStore(db)
    try:
        [pending] = await reopened.browser_pending_sends(key)
        assert pending.target_id == "target-43"
        assert await reopened.browser_send_state(key, "legacy") == (True, True)
    finally:
        reopened.close()


async def test_normalized_aliases_are_exclusive_and_a_binding_cannot_change(store):
    base = "https://gemini.google.com/app/abc"
    legacy = base + "/?source=history#reply"
    assert normalize_browser_conversation_url(legacy) == base
    assert normalize_browser_conversation_url("https://gemini.google.com/app/") == ""
    assert normalize_browser_conversation_url("https://gemini.google.com.evil/app/abc") == ""
    owner = await store.get("sess:route:owner")
    stale_owner = await store.get(owner.session_key)
    owner.cid = legacy
    await store.save(owner)
    assert not await store.bind_strict_browser_url(stale_owner, base + "-different", "other")
    assert (await store.get(owner.session_key)).cid == legacy
    assert await store.bind_strict_browser_url(owner, base + "#new-hash", "canonical-alias")
    assert (await store.get(owner.session_key)).cid == legacy

    other = await store.get("sess:route:other")
    assert not await store.bind_strict_browser_url(other, legacy, "collision")
    assert not (await store.get(other.session_key)).cid
    assert await store.browser_url_conflicted(owner.session_key, legacy)


async def test_missing_rebind_is_durable_and_retires_only_old_url(store):
    key = "sess:beta:stale"
    old = "https://gemini.google.com/app/old-id"
    new = "https://gemini.google.com/app/replacement"
    rec = await store.get(key)
    rec.cid = rec.rid = rec.rcid = old + "/?from=history"
    rec.turn_count = 9
    await store.save(rec)
    await store.record_browser_send(key, "prior-message", awaiting_url=False)

    assert not await store.prepare_missing_browser_rebind(rec, new)
    assert (await store.get(key)).cid == rec.cid
    assert await store.prepare_missing_browser_rebind(rec, old)
    assert not rec.cid and rec.turn_count == 0
    assert await store.browser_send_state(key, "prior-message") == (True, False)

    reopened = SessionStore(store.path)
    try:
        assert await reopened.has_missing_browser_rebind(key)
        [archived] = reopened._conn.execute(
            "SELECT cid, turn_count, reason FROM session_archive WHERE session_key = ?", (key,),
        ).fetchall()
        assert tuple(archived) == (old + "/?from=history", 9, "browser_conversation_missing")
        current = await reopened.get(key)
        await reopened.record_browser_send(key, "replacement", awaiting_url=True, target_id="replacement-target")
        assert not await reopened.bind_strict_browser_url(current, old, "replacement")
        assert await reopened.browser_send_state(key, "replacement") == (True, True)
        assert await reopened.bind_strict_browser_url(current, new, "replacement")
        assert await reopened.browser_send_state(key, "replacement") == (True, False)
        assert await reopened.prepare_missing_browser_rebind(current, new)
        assert not (await reopened.get(key)).cid
        other = await reopened.get("sess:beta:other")
        assert not await reopened.bind_strict_browser_url(other, old, "other")
    finally:
        reopened.close()


async def test_missing_rebind_leaves_pending_send_and_old_binding_intact(store):
    key = "sess:beta:pending"
    rec = await store.get(key)
    rec.cid = "https://gemini.google.com/app/original"
    await store.save(rec)
    await store.record_browser_send(key, "pending", awaiting_url=True, target_id="target")

    assert not await store.prepare_missing_browser_rebind(rec, rec.cid)
    assert not await store.has_missing_browser_rebind(key)
    assert await store.browser_send_state(key, "pending") == (True, True)
    assert (await store.get(key)).cid == rec.cid


async def test_rebind_limit_expires_and_preserves_current_binding(store, monkeypatch):
    import app.session_store as session_store

    clock = [1000.0]
    monkeypatch.setattr(session_store.time, "time", lambda: clock[0])
    key = "sess:alpha:limit"
    rec = await store.get(key)
    rec.cid = "https://gemini.google.com/app/one"
    await store.save(rec)
    for name in ("two", "three"):
        assert await store.prepare_missing_browser_rebind(rec, rec.cid)
        assert await store.bind_strict_browser_url(rec, f"https://gemini.google.com/app/{name}", name)
    with pytest.raises(session_store.BrowserRebindCooldownError):
        await store.prepare_missing_browser_rebind(rec, rec.cid)
    assert (await store.get(key)).cid.endswith("/three")
    assert store._conn.execute("SELECT COUNT(*) FROM session_archive").fetchone()[0] == 2
    clock[0] += 120
    assert await store.prepare_missing_browser_rebind(rec, rec.cid)


async def test_missing_rebind_state_tracks_reset_not_conflict(store):
    key = "sess:alpha:reset"
    rec = await store.get(key)
    rec.cid = "https://gemini.google.com/app/original-reset"
    await store.save(rec)
    assert await store.prepare_missing_browser_rebind(rec, rec.cid)
    with store._conn:
        store._conn.execute(
            "INSERT INTO session_archive (session_key, archived_at, reason) VALUES (?, 1, 'browser_url_conflict')", (key,),
        )
    assert await store.has_missing_browser_rebind(key)
    await store.archive_and_reset(rec, reason="manual")
    assert not await store.has_missing_browser_rebind(key)
