"""Tests for wake.py: the two-deadline debounce for direct messages."""

from __future__ import annotations

import pytest

from kohaku_feishu.wake import DebouncePolicy, WakeDecision


class TestDebouncePolicy:
    def test_no_pending_is_idle(self):
        policy = DebouncePolicy()
        assert policy.decide([], now=100.0) == WakeDecision("idle")

    def test_summary_zero_count_is_idle(self):
        policy = DebouncePolicy()
        assert policy.decide_summary(0, 0.0, 0.0, 100.0) == WakeDecision("idle")

    def test_wakes_immediately_when_batch_delay_is_zero(self):
        policy = DebouncePolicy(batch_delay=0.0, max_wait=8.0)
        decision = policy.decide([{"recv": 100.0}], now=100.5)
        assert decision.action == "wake"

    def test_waits_for_quiet_after_newest(self):
        policy = DebouncePolicy(batch_delay=1.5, max_wait=8.0)
        messages = [{"recv": 100.0}, {"recv": 100.2}, {"recv": 100.4}]
        decision = policy.decide(messages, now=101.0)  # 0.6s after newest
        assert decision.action == "wait"
        assert decision.delay == pytest.approx(0.9, abs=1e-9)

    def test_wakes_once_quiet_period_elapsed(self):
        policy = DebouncePolicy(batch_delay=1.5, max_wait=8.0)
        messages = [{"recv": 100.0}, {"recv": 100.4}]
        decision = policy.decide(messages, now=101.9)  # 1.5s after newest
        assert decision.action == "wake"

    def test_max_wait_caps_the_delay_from_first_message(self):
        # A rapid stream: each new message restarts the quiet clock, so only
        # the max_wait cap ends the wait.
        policy = DebouncePolicy(batch_delay=5.0, max_wait=8.0)
        messages = [{"recv": 100.0 + 0.9 * i} for i in range(20)]  # 18s stream
        decision = policy.decide(messages, now=108.1)  # 8.1s after first
        assert decision.action == "wake"

    def test_wait_delay_shrinks_as_max_wait_nears(self):
        policy = DebouncePolicy(batch_delay=10.0, max_wait=8.0)
        messages = [{"recv": 100.0}, {"recv": 100.2}]
        decision = policy.decide(messages, now=105.0)
        assert decision.action == "wait"
        assert decision.delay == pytest.approx(3.0, abs=1e-9)

    def test_uses_ts_when_recv_missing(self):
        policy = DebouncePolicy(batch_delay=1.0, max_wait=5.0)
        messages = [{"ts": 200.0}]
        decision = policy.decide(messages, now=201.5)
        assert decision.action == "wake"

    def test_negative_parameters_rejected(self):
        with pytest.raises(ValueError):
            DebouncePolicy(batch_delay=-1.0)
        with pytest.raises(ValueError):
            DebouncePolicy(max_wait=-1.0)
