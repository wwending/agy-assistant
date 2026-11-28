"""Unit tests for QQPairingManager (Pairing Sessions and Blocked Attempts ring buffer)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.channels.qq.pairing import (
    PAIRING_CODE_ALPHABET,
    PAIRING_CODE_LENGTH,
    QQPairingManager,
)


def test_pairing_session_generation_replacement_and_expiry() -> None:
    mono = [100.0]
    wall = [datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)]
    mgr = QQPairingManager(clock=lambda: mono[0], wall_clock=lambda: wall[0])

    assert mgr.get_active_session() is None

    s1 = mgr.start_session(ttl_seconds=300, share_url="https://qun.qq.com/test", qr_svg="<svg/>")
    assert len(s1.code) == PAIRING_CODE_LENGTH
    assert all(ch in PAIRING_CODE_ALPHABET for ch in s1.code)
    assert s1.share_url == "https://qun.qq.com/test"
    assert s1.qr_svg == "<svg/>"
    assert mgr.get_active_session() == s1

    # Starting a new session replaces the prior one (at most 1 active).
    s2 = mgr.start_session(ttl_seconds=120)
    assert mgr.get_active_session() == s2
    assert mgr.consume_code("USER_1", s1.code) is False

    # Advance past expiry: auto-clears and rejects consume.
    mono[0] += 121.0
    assert mgr.get_active_session() is None
    assert mgr.consume_code("USER_1", s2.code) is False


def test_consume_code_formats_and_single_use() -> None:
    mgr = QQPairingManager()

    # Bare code, case-insensitive + whitespace
    s1 = mgr.start_session(code="AB23CD")
    assert mgr.consume_code("USER_A", "wrong") is False
    assert mgr.consume_code("USER_A", "你好") is False
    assert mgr.consume_code("USER_A", "/pair 你好") is False
    assert mgr.consume_code("USER_A", "/pairAB23CD") is False
    assert mgr.consume_code("USER_A", "/pair AB23CD extra") is False
    assert mgr.get_active_session() == s1  # failed attempts don't cancel session

    assert mgr.consume_code("USER_A", "  ab23cd \n") is True
    assert mgr.get_active_session() is None
    # Single-use: cannot consume again.
    assert mgr.consume_code("USER_B", "AB23CD") is False

    # /pair command with arbitrary whitespace
    mgr.start_session(code="XY78ZW")
    assert mgr.consume_code("USER_B", "  /PaIr   \t xy78zw  ") is True
    assert mgr.get_active_session() is None

    # Cancel session clears active code
    s3 = mgr.start_session(code="MN45PQ")
    mgr.cancel_session()
    assert mgr.get_active_session() is None
    assert mgr.consume_code("USER_C", s3.code) is False


def test_consume_friend_add_scene_param() -> None:
    mgr = QQPairingManager()
    mgr.start_session(code="K9M2P4")

    assert mgr.consume_friend_add("USER_1", None) is False
    assert mgr.consume_friend_add("USER_1", "") is False
    assert mgr.consume_friend_add("USER_1", "WRONG1") is False
    assert mgr.consume_friend_add("USER_1", "你好") is False
    assert mgr.get_active_session() is not None

    assert mgr.consume_friend_add("USER_1", " k9m2p4 ") is True
    assert mgr.get_active_session() is None
    assert mgr.consume_friend_add("USER_2", "K9M2P4") is False


def test_blocked_attempts_ring_buffer_ordering_and_cap() -> None:
    t0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
    step = [0]

    def next_wall() -> datetime:
        step[0] += 1
        return t0 + timedelta(seconds=step[0])

    mgr = QQPairingManager(wall_clock=next_wall)

    # Record 25 distinct attempts; buffer must cap at 20 and evict oldest 5.
    for i in range(25):
        mgr.record_blocked_attempt("c2c", f"USER_{i:02d}")

    attempts = mgr.list_blocked_attempts()
    assert len(attempts) == 20
    assert attempts[0].openid == "USER_24"  # newest first
    assert attempts[-1].openid == "USER_05"  # USER_00..USER_04 evicted

    # Repeat attempt on an older entry increments count, preserves first_seen_at, moves to newest.
    prev = next(a for a in attempts if a.openid == "USER_05")
    mgr.record_blocked_attempt("c2c", "USER_05")
    updated_list = mgr.list_blocked_attempts()
    assert updated_list[0].openid == "USER_05"
    assert updated_list[0].count == 2
    assert updated_list[0].first_seen_at == prev.first_seen_at
    assert updated_list[0].last_seen_at > prev.last_seen_at

    # Group attempt tracked separately from c2c with same openid.
    mgr.record_blocked_attempt("group", "GROUP_99")
    assert mgr.list_blocked_attempts()[0].kind == "group"
    assert mgr.list_blocked_attempts()[0].openid == "GROUP_99"

    # Remove specific entry.
    mgr.remove_blocked_attempt("c2c", "USER_05")
    assert all(not (a.kind == "c2c" and a.openid == "USER_05") for a in mgr.list_blocked_attempts())
