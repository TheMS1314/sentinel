from app.loadtest.wait_trace import summarize


def test_windows_require_complete_round_trip_and_deduplicate_consecutive_drops():
    admitted = bytearray([1] * 80)
    admitted[40:42] = b"\0\0"
    wal = (1, 1, 0, 0, 0)
    lock = (1, 0, 1, 0, 0)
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
