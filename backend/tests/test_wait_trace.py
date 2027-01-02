from app.loadtest.wait_trace import FIELDS, summarize


def sample_counts(**counts):
    assert counts.keys() <= set(FIELDS)
    return tuple(counts.get(field, 0) for field in FIELDS)


def test_windows_require_complete_round_trip_and_deduplicate_consecutive_drops():
    admitted = bytearray([1] * 80)
    admitted[40:42] = b"\0\0"
    wal = sample_counts(active=1, wal=1)
    lock = sample_counts(active=1, lock=1, lock_advisory=1)
    result = summarize(
        [
            (0.9, 0.95, 1, lock),
            (1.201, 1.204, 0.2, lock),
            (1.334, 1.338, 0.5, wal),
            (1.401, 1.415, 0.4, lock),
            (1.801, 1.802, 1, wal),
        ],
        1,
        admitted,
        100,
    )
    assert result["drops"] == 2 and result["window_ms"] == 80
    assert result["all"]["samples"] == 3
    assert result["before_drop"]["samples"] == 1
    assert result["before_drop"]["with_activity"]["wal"] == 1
    assert result["nearby_clean"]["with_activity"]["lock"] == 1
    assert result["before_drop"]["observer_wakeup"]["p95_ms"] == 0.5
    assert result["before_drop"]["round_trip"]["p95_ms"] == 4


def test_no_matched_samples_is_not_a_zero_duration():
    result = summarize([], 1, [0, 1, 1], 100)
    for cohort in ("before_drop", "nearby_clean", "all"):
        assert result[cohort]["samples"] == 0
        assert result[cohort]["round_trip"]["p95_ms"] is None


def test_blockers_count_samples_and_require_same_session_for_commit_wal():
    admitted = bytearray([1] * 80)
    admitted[40] = 0
    separate = sample_counts(
        active=5,
        wal=1,
        lock=3,
        lock_advisory=2,
        lock_transactionid=1,
        blocker_seen=2,
        blocker_active=2,
        blocker_commit=1,
        blocker_wal=1,
    )
    same = sample_counts(
        active=2,
        wal=1,
        lock=1,
        lock_tuple=1,
        blocker_seen=1,
        blocker_active=1,
        blocker_commit=1,
        blocker_wal=1,
        blocker_commit_wal=1,
    )
    result = summarize(
        [(1.201, 1.204, 0.2, separate), (1.334, 1.338, 0.5, same)],
        1,
        admitted,
        100,
    )
    assert result["nearby_clean"]["with_activity"] == {
        "active": 1,
        "wal": 1,
        "lock": 1,
        "other_lwlock": 0,
        "no_wait_event": 0,
        "lock_advisory": 1,
        "lock_transactionid": 1,
        "lock_tuple": 0,
        "lock_other": 0,
        "blocker_seen": 1,
        "blocker_commit": 1,
        "blocker_wal": 1,
        "blocker_commit_wal": 0,
        "blocker_idle_tx": 0,
        "blocker_idle_tx_5ms": 0,
        "blocker_active": 1,
    }
    assert result["before_drop"]["with_activity"]["blocker_commit_wal"] == 1
    assert result["before_drop"]["with_activity"]["lock_tuple"] == 1
    assert result["all"]["with_activity"]["blocker_seen"] == 2


def test_idle_blockers_count_samples_and_can_coexist_with_active_blockers():
    admitted = bytearray([1] * 80)
    admitted[40] = 0
    short = sample_counts(
        active=1, lock=1, lock_advisory=1, blocker_seen=1, blocker_idle_tx=1
    )
    mixed = sample_counts(
        active=4,
        lock=3,
        lock_advisory=3,
        blocker_seen=3,
        blocker_idle_tx=2,
        blocker_idle_tx_5ms=1,
        blocker_active=1,
    )
    result = summarize(
        [(1.201, 1.204, 0.2, short), (1.334, 1.338, 0.5, mixed)],
        1,
        admitted,
        100,
    )
    clean = result["nearby_clean"]["with_activity"]
    assert clean["blocker_idle_tx"] == 1
    assert clean["blocker_idle_tx_5ms"] == clean["blocker_active"] == 0
    before = result["before_drop"]["with_activity"]
    assert before["blocker_idle_tx"] == before["blocker_idle_tx_5ms"] == 1
    assert before["blocker_active"] == 1
    assert result["all"]["with_activity"]["blocker_idle_tx"] == 2
