from unittest.mock import MagicMock, patch

import pytest

from pubnub.enums import PNReconnectionPolicy
from pubnub.managers import ReconnectionManager, LinearDelay, ExponentialDelay
from pubnub.pnconfiguration import PNConfiguration
from pubnub.pubnub import NativeReconnectionManager, PubNub


def make_pubnub(**overrides):
    config = PNConfiguration()
    config.subscribe_key = "test"
    config.publish_key = "test"
    config.uuid = "test"
    for key, value in overrides.items():
        setattr(config, key, value)
    return PubNub(config)


def make_pubnub_with_heartbeat(heartbeat_interval, presence_timeout=30, **overrides):
    pubnub = make_pubnub(enable_presence_heartbeat=True, **overrides)
    pubnub.config.set_presence_timeout_with_custom_interval(presence_timeout, heartbeat_interval)
    return pubnub


def assert_delay_in_range(actual, expected_base):
    assert expected_base <= actual < expected_base + 1


def waits_until_retry_limit(manager):
    """Fail every time poll and return the wait before each one, grouped by the retry it belongs to."""
    waits = []
    while not manager._retry_limit_reached():
        retry = manager._connection_errors
        waits.append([])
        while manager._connection_errors == retry:
            manager._recalculate_interval()
            waits[-1].append(manager._timer_interval)
            manager._register_failed_poll()
    return waits


# ---------------------------------------------------------------------------
# LinearDelay.calculate
# ---------------------------------------------------------------------------

class TestLinearDelayCalculate:
    def test_default_delay(self):
        with patch('pubnub.managers.random.random', return_value=0.5):
            result = LinearDelay.calculate(attempt=0)
        assert result == 2.5

    def test_custom_delay(self):
        with patch('pubnub.managers.random.random', return_value=0.5):
            result = LinearDelay.calculate(attempt=0, delay=5)
        assert result == 5.5

    def test_delay_none_uses_default(self):
        with patch('pubnub.managers.random.random', return_value=0.5):
            result = LinearDelay.calculate(attempt=3, delay=None)
        assert result == 2.5

    def test_delay_is_constant_across_attempts(self):
        with patch('pubnub.managers.random.random', return_value=0.0):
            for attempt in range(10):
                result = LinearDelay.calculate(attempt=attempt, delay=3)
                assert result == 3.0


# ---------------------------------------------------------------------------
# ExponentialDelay.calculate
# ---------------------------------------------------------------------------

class TestExponentialDelayCalculate:
    def test_default_delays(self):
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert ExponentialDelay.calculate(attempt=0) == 2.0
            assert ExponentialDelay.calculate(attempt=1) == 4.0
            assert ExponentialDelay.calculate(attempt=2) == 8.0
            assert ExponentialDelay.calculate(attempt=3) == 16.0
            assert ExponentialDelay.calculate(attempt=4) == 32.0
            assert ExponentialDelay.calculate(attempt=5) == 64.0
            assert ExponentialDelay.calculate(attempt=6) == 128.0

    def test_default_max_backoff_cap(self):
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert ExponentialDelay.calculate(attempt=7) == 150.0
            assert ExponentialDelay.calculate(attempt=10) == 150.0

    def test_custom_minimum_delay(self):
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert ExponentialDelay.calculate(attempt=0, minimum_delay=3) == 3.0
            assert ExponentialDelay.calculate(attempt=1, minimum_delay=3) == 6.0
            assert ExponentialDelay.calculate(attempt=2, minimum_delay=3) == 12.0

    def test_custom_maximum_delay(self):
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert ExponentialDelay.calculate(attempt=0, maximum_delay=10) == 2.0
            assert ExponentialDelay.calculate(attempt=3, maximum_delay=10) == 10.0
            assert ExponentialDelay.calculate(attempt=5, maximum_delay=10) == 10.0

    def test_custom_minimum_and_maximum_delay(self):
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert ExponentialDelay.calculate(attempt=0, minimum_delay=1, maximum_delay=20) == 1.0
            assert ExponentialDelay.calculate(attempt=1, minimum_delay=1, maximum_delay=20) == 2.0
            assert ExponentialDelay.calculate(attempt=4, minimum_delay=1, maximum_delay=20) == 16.0
            assert ExponentialDelay.calculate(attempt=5, minimum_delay=1, maximum_delay=20) == 20.0

    def test_none_values_use_defaults(self):
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert ExponentialDelay.calculate(attempt=0, minimum_delay=None, maximum_delay=None) == 2.0

    def test_jitter_added(self):
        with patch('pubnub.managers.random.random', return_value=0.123):
            result = ExponentialDelay.calculate(attempt=0)
        assert result == 2.123


# ---------------------------------------------------------------------------
# ReconnectionManager._recalculate_interval
# ---------------------------------------------------------------------------

class TestRecalculateInterval:
    def test_linear_default_interval(self):
        pubnub = make_pubnub(reconnect_policy=PNReconnectionPolicy.LINEAR)
        manager = ReconnectionManager(pubnub)
        manager._connection_errors = 5
        manager._recalculate_interval()
        assert_delay_in_range(manager._timer_interval, 2)

    def test_linear_custom_interval(self):
        pubnub = make_pubnub(reconnect_policy=PNReconnectionPolicy.LINEAR, reconnection_interval=7)
        manager = ReconnectionManager(pubnub)
        manager._connection_errors = 0
        manager._recalculate_interval()
        assert_delay_in_range(manager._timer_interval, 7)

    def test_exponential_default_interval(self):
        pubnub = make_pubnub(reconnect_policy=PNReconnectionPolicy.EXPONENTIAL)
        manager = ReconnectionManager(pubnub)
        manager._connection_errors = 3
        manager._recalculate_interval()
        assert_delay_in_range(manager._timer_interval, 16)

    def test_exponential_custom_minimum(self):
        pubnub = make_pubnub(reconnect_policy=PNReconnectionPolicy.EXPONENTIAL, reconnection_interval=3)
        manager = ReconnectionManager(pubnub)
        manager._connection_errors = 0
        manager._recalculate_interval()
        assert_delay_in_range(manager._timer_interval, 3)

    def test_exponential_custom_maximum(self):
        pubnub = make_pubnub(reconnect_policy=PNReconnectionPolicy.EXPONENTIAL,
                             maximum_reconnection_interval=20)
        manager = ReconnectionManager(pubnub)
        manager._connection_errors = 5
        manager._recalculate_interval()
        assert_delay_in_range(manager._timer_interval, 20)

    def test_exponential_custom_minimum_and_maximum(self):
        pubnub = make_pubnub(reconnect_policy=PNReconnectionPolicy.EXPONENTIAL,
                             reconnection_interval=1, maximum_reconnection_interval=10)
        manager = ReconnectionManager(pubnub)

        manager._connection_errors = 0
        manager._recalculate_interval()
        assert_delay_in_range(manager._timer_interval, 1)

        manager._connection_errors = 3
        manager._recalculate_interval()
        assert_delay_in_range(manager._timer_interval, 8)

        manager._connection_errors = 5
        manager._recalculate_interval()
        assert_delay_in_range(manager._timer_interval, 10)


# ---------------------------------------------------------------------------
# ReconnectionManager._retry_limit_reached
# ---------------------------------------------------------------------------

class TestRetryLimitReached:
    def test_none_policy_always_reached(self):
        pubnub = make_pubnub(reconnect_policy=PNReconnectionPolicy.NONE)
        manager = ReconnectionManager(pubnub)
        assert manager._retry_limit_reached() is True

    def test_zero_retries_always_reached(self):
        pubnub = make_pubnub(reconnect_policy=PNReconnectionPolicy.LINEAR, maximum_reconnection_retries=0)
        manager = ReconnectionManager(pubnub)
        assert manager._retry_limit_reached() is True

    def test_unlimited_retries(self):
        pubnub = make_pubnub(reconnect_policy=PNReconnectionPolicy.LINEAR, maximum_reconnection_retries=-1)
        manager = ReconnectionManager(pubnub)
        manager._connection_errors = 9999
        assert manager._retry_limit_reached() is False

    def test_linear_default_limit(self):
        pubnub = make_pubnub(reconnect_policy=PNReconnectionPolicy.LINEAR)
        manager = ReconnectionManager(pubnub)
        manager._connection_errors = LinearDelay.MAX_RETRIES
        assert manager._retry_limit_reached() is False
        manager._connection_errors = LinearDelay.MAX_RETRIES + 1
        assert manager._retry_limit_reached() is True

    def test_exponential_default_limit(self):
        pubnub = make_pubnub(reconnect_policy=PNReconnectionPolicy.EXPONENTIAL)
        manager = ReconnectionManager(pubnub)
        manager._connection_errors = ExponentialDelay.MAX_RETRIES
        assert manager._retry_limit_reached() is False
        manager._connection_errors = ExponentialDelay.MAX_RETRIES + 1
        assert manager._retry_limit_reached() is True

    def test_user_limit_respected_when_higher_than_policy(self):
        pubnub = make_pubnub(reconnect_policy=PNReconnectionPolicy.EXPONENTIAL,
                             maximum_reconnection_retries=20)
        manager = ReconnectionManager(pubnub)
        manager._connection_errors = ExponentialDelay.MAX_RETRIES + 1
        assert manager._retry_limit_reached() is False
        manager._connection_errors = 20
        assert manager._retry_limit_reached() is True

    def test_user_limit_respected_when_lower_than_policy(self):
        pubnub = make_pubnub(reconnect_policy=PNReconnectionPolicy.LINEAR,
                             maximum_reconnection_retries=3)
        manager = ReconnectionManager(pubnub)
        manager._connection_errors = 2
        assert manager._retry_limit_reached() is False
        manager._connection_errors = 3
        assert manager._retry_limit_reached() is True


# ---------------------------------------------------------------------------
# ReconnectionManager with presence heartbeats enabled
# ---------------------------------------------------------------------------

class TestRecalculateIntervalWithPresenceHeartbeat:
    def test_wait_never_exceeds_heartbeat_interval(self):
        manager = ReconnectionManager(make_pubnub_with_heartbeat(10))
        waits = waits_until_retry_limit(manager)
        assert max(wait for retry in waits for wait in retry) <= 10

    def test_delay_longer_than_heartbeat_interval_is_split_into_equal_polls(self):
        manager = ReconnectionManager(make_pubnub_with_heartbeat(10))
        with patch('pubnub.managers.random.random', return_value=0.0):
            waits = waits_until_retry_limit(manager)
        assert waits[:5] == [[2.0], [4.0], [8.0], [8.0, 8.0], [8.0, 8.0, 8.0, 8.0]]

    def test_time_and_retries_until_the_limit_are_unchanged(self):
        with patch('pubnub.managers.random.random', return_value=0.0):
            with_heartbeat = waits_until_retry_limit(ReconnectionManager(make_pubnub_with_heartbeat(10)))
            without_heartbeat = waits_until_retry_limit(ReconnectionManager(make_pubnub()))
        assert [sum(retry) for retry in without_heartbeat] == [2.0, 4.0, 8.0, 16.0, 32.0, 64.0, 128.0]
        assert [sum(retry) for retry in with_heartbeat] == pytest.approx([sum(retry) for retry in without_heartbeat])

    def test_jitter_is_kept(self):
        manager = ReconnectionManager(make_pubnub_with_heartbeat(10))
        manager._connection_errors = 3
        with patch('pubnub.managers.random.random', return_value=0.5):
            manager._recalculate_interval()
        assert manager._timer_interval == 8.25

    def test_heartbeat_disabled_keeps_policy_delay(self):
        pubnub = make_pubnub()
        pubnub.config.set_presence_timeout_with_custom_interval(30, 10)
        manager = ReconnectionManager(pubnub)
        with patch('pubnub.managers.random.random', return_value=0.0):
            waits = waits_until_retry_limit(manager)
        assert waits == [[2.0], [4.0], [8.0], [16.0], [32.0], [64.0], [128.0]]

    def test_default_heartbeat_interval_keeps_policy_delay(self):
        manager = ReconnectionManager(make_pubnub(enable_presence_heartbeat=True))
        with patch('pubnub.managers.random.random', return_value=0.0):
            waits = waits_until_retry_limit(manager)
        assert waits == [[2.0], [4.0], [8.0], [16.0], [32.0], [64.0], [128.0]]

    def test_non_positive_heartbeat_interval_keeps_policy_delay(self):
        for heartbeat_interval in (0, -0.5):
            manager = ReconnectionManager(make_pubnub_with_heartbeat(heartbeat_interval))
            manager._connection_errors = 3
            with patch('pubnub.managers.random.random', return_value=0.0):
                manager._recalculate_interval()
            assert manager._timer_interval == 16.0

    def test_lower_maximum_reconnection_interval_wins(self):
        manager = ReconnectionManager(make_pubnub_with_heartbeat(10, maximum_reconnection_interval=5))
        with patch('pubnub.managers.random.random', return_value=0.0):
            waits = waits_until_retry_limit(manager)
        assert waits == [[2.0], [4.0], [5.0], [5.0], [5.0], [5.0], [5.0]]

    def test_linear_interval_longer_than_heartbeat_interval_is_split(self):
        manager = ReconnectionManager(make_pubnub_with_heartbeat(
            10, reconnect_policy=PNReconnectionPolicy.LINEAR, reconnection_interval=25))
        with patch('pubnub.managers.random.random', return_value=0.5):
            manager._recalculate_interval()
        assert manager._timer_interval == 8.5

    def test_linear_default_interval_is_unchanged(self):
        manager = ReconnectionManager(make_pubnub_with_heartbeat(10, reconnect_policy=PNReconnectionPolicy.LINEAR))
        with patch('pubnub.managers.random.random', return_value=0.0):
            waits = waits_until_retry_limit(manager)
        assert waits == [[2.0]] * (LinearDelay.MAX_RETRIES + 1)


# ---------------------------------------------------------------------------
# NativeReconnectionManager time polls
# ---------------------------------------------------------------------------

class FakeTimer:
    created = []

    def __init__(self, interval, function):
        self.interval = interval
        self.function = function
        FakeTimer.created.append(self)

    def start(self):
        pass

    def cancel(self):
        pass


class TestNativeReconnectionManagerPolling:
    def poll_until_network_returns(self, pubnub, outage):
        """Run the time polls of an outage on a fake clock and return when each poll was made."""
        manager = NativeReconnectionManager(pubnub)
        manager._callback = MagicMock()
        failure, success = MagicMock(), MagicMock()
        failure.is_error.return_value = True
        success.is_error.return_value = False
        clock = 0.0
        poll_times = []
        FakeTimer.created = []

        with patch('pubnub.pubnub.threading.Timer', FakeTimer), \
                patch('pubnub.managers.random.random', return_value=0.0), \
                patch.object(pubnub, 'time') as time_endpoint:
            time_endpoint.return_value.pn_async.side_effect = lambda callback: callback(
                None, failure if clock < outage else success)
            manager.start_polling()
            while not manager._callback.on_reconnect.called:
                timer = FakeTimer.created.pop()
                assert FakeTimer.created == []
                clock += timer.interval
                poll_times.append(clock)
                timer.function()

        return manager, poll_times

    def test_reconnects_within_one_heartbeat_interval_after_network_returns(self):
        for outage in (10, 18, 35, 100):
            manager, poll_times = self.poll_until_network_returns(make_pubnub_with_heartbeat(10), outage)
            assert poll_times[-1] - outage <= 10
            manager._callback.on_reconnect.assert_called_once()

    def test_polls_follow_policy_when_heartbeat_disabled(self):
        _, poll_times = self.poll_until_network_returns(make_pubnub(), 35)
        assert poll_times == [2.0, 6.0, 14.0, 30.0, 62.0]

    def test_polls_with_heartbeat_enabled(self):
        _, poll_times = self.poll_until_network_returns(make_pubnub_with_heartbeat(10), 35)
        assert poll_times == [2.0, 6.0, 14.0, 22.0, 30.0, 38.0]

    def test_next_outage_starts_a_new_delay(self):
        pubnub = make_pubnub_with_heartbeat(10)
        manager, _ = self.poll_until_network_returns(pubnub, 20)
        assert manager._polls_left_in_delay > 0

        FakeTimer.created = []
        with patch('pubnub.pubnub.threading.Timer', FakeTimer), \
                patch('pubnub.managers.random.random', return_value=0.0):
            manager.start_polling()
        assert FakeTimer.created[0].interval == 4.0
