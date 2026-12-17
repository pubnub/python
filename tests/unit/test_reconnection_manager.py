from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pubnub.enums import PNReconnectionPolicy, PNStatusCategory
from pubnub.managers import ReconnectionManager, LinearDelay, ExponentialDelay
from pubnub.pnconfiguration import PNConfiguration
from pubnub.pubnub import NativeReconnectionManager, PubNub
from pubnub.pubnub_asyncio import AsyncioReconnectionManager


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

DEFAULT_DELAYS = [2, 4, 8, 16, 32, 64, 128]


class TestRecalculateIntervalWithPresenceHeartbeat:
    def test_waits_are_one_heartbeat_interval_plus_jitter(self):
        # 7 divides none of the delays, and the jitter is the real one. The last wait of a delay is what is left.
        waits = waits_until_retry_limit(ReconnectionManager(make_pubnub_with_heartbeat(7)))
        for delay, retry in zip(DEFAULT_DELAYS, waits):
            assert all(wait <= min(delay, 7) + 1 for wait in retry)
            assert min(delay, 7) <= retry[0]
            assert delay <= sum(retry) < delay + 1
        assert len({wait for retry in waits[3:] for wait in retry}) > 1

    def test_delay_longer_than_heartbeat_interval_is_polled_once_per_interval(self):
        manager = ReconnectionManager(make_pubnub_with_heartbeat(10))
        with patch('pubnub.managers.random.random', return_value=0.0):
            waits = waits_until_retry_limit(manager)
        # A delay longer than the 10 s heartbeat interval is split into waits of at most 10 s, and the last wait is
        # what is left of it: 16 = 10 + 6, 32 = 3 * 10 + 2, 64 = 6 * 10 + 4, 128 = 12 * 10 + 8.
        assert waits == [[2.0], [4.0], [8.0], [10.0, 6.0], [10.0] * 3 + [2.0], [10.0] * 6 + [4.0], [10.0] * 12 + [8.0]]

    def test_waits_of_a_delay_that_is_not_a_multiple_of_the_interval_add_up_to_it(self):
        manager = ReconnectionManager(make_pubnub_with_heartbeat(7))
        with patch('pubnub.managers.random.random', return_value=0.0):
            waits = waits_until_retry_limit(manager)
        assert [sum(retry) for retry in waits] == DEFAULT_DELAYS
        assert waits[3] == [7.0, 7.0, 2.0]

    def test_retries_until_the_limit_are_unchanged(self):
        with_heartbeat = waits_until_retry_limit(ReconnectionManager(make_pubnub_with_heartbeat(10)))
        without_heartbeat = waits_until_retry_limit(ReconnectionManager(make_pubnub()))
        assert len(with_heartbeat) == len(without_heartbeat) == ExponentialDelay.MAX_RETRIES + 1

    def test_every_wait_gets_its_own_jitter(self):
        manager = ReconnectionManager(make_pubnub_with_heartbeat(10))
        manager._connection_errors = 3
        with patch('pubnub.managers.random.random', side_effect=[0.1, 0.7]):
            manager._recalculate_interval()
            first = manager._timer_interval
            manager._register_failed_poll()
            manager._recalculate_interval()
        # 10.1 s of the 16-second delay are waited, so the second wait is the rest, 5.9 s, plus its own jitter.
        assert first == 10.1
        assert manager._timer_interval == pytest.approx(6.6)
        assert manager._connection_errors == 3

    def test_unlimited_retries_keep_polling_once_per_heartbeat_interval(self):
        manager = ReconnectionManager(make_pubnub_with_heartbeat(10, maximum_reconnection_retries=-1))
        waits = []
        for _ in range(200):
            manager._recalculate_interval()
            waits.append(manager._timer_interval)
            manager._register_failed_poll()
        assert all(wait <= 11 for wait in waits)
        # The last wait of a delay is what is left of it, so most waits are a whole heartbeat interval.
        assert sum(wait >= 10 for wait in waits[3:]) > 0.8 * len(waits[3:])

    def test_heartbeat_interval_below_the_floor_waits_the_floor(self):
        for heartbeat_interval in (0.1, 1):
            manager = ReconnectionManager(make_pubnub_with_heartbeat(heartbeat_interval))
            with patch('pubnub.managers.random.random', return_value=0.0):
                waits = waits_until_retry_limit(manager)
            assert {wait for retry in waits for wait in retry} == {2.0}
            assert sum(len(retry) for retry in waits) == 127

    def test_any_truthy_enable_presence_heartbeat_counts_as_enabled(self):
        manager = ReconnectionManager(make_pubnub_with_heartbeat(10))
        manager._pubnub.config.enable_presence_heartbeat = 1
        manager._connection_errors = 3
        with patch('pubnub.managers.random.random', return_value=0.0):
            manager._recalculate_interval()
        assert manager._timer_interval == 10.0

    def test_heartbeat_disabled_keeps_policy_delay(self):
        pubnub = make_pubnub()
        pubnub.config.set_presence_timeout_with_custom_interval(30, 10)
        # setting the interval enables presence heartbeats, so switch them off for the case under test
        pubnub.config.enable_presence_heartbeat = False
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

    def test_linear_interval_longer_than_heartbeat_interval_is_polled_once_per_interval(self):
        manager = ReconnectionManager(make_pubnub_with_heartbeat(
            10, reconnect_policy=PNReconnectionPolicy.LINEAR, reconnection_interval=25))
        with patch('pubnub.managers.random.random', return_value=0.0):
            waits = waits_until_retry_limit(manager)
        assert waits == [[10.0, 10.0, 5.0]] * (LinearDelay.MAX_RETRIES + 1)

    def test_linear_default_interval_is_unchanged(self):
        manager = ReconnectionManager(make_pubnub_with_heartbeat(10, reconnect_policy=PNReconnectionPolicy.LINEAR))
        with patch('pubnub.managers.random.random', return_value=0.0):
            waits = waits_until_retry_limit(manager)
        assert waits == [[2.0]] * (LinearDelay.MAX_RETRIES + 1)

    def test_retry_limit_is_reached_whatever_the_waited_time_holds(self):
        # A start_polling() on another thread can reset the waited time between a wait and its failed poll.
        for stale in (-1, 0, 5, 10 ** 6):
            manager = ReconnectionManager(make_pubnub_with_heartbeat(10))
            polls = 0
            while not manager._retry_limit_reached():
                manager._recalculate_interval()
                if polls < 5:
                    manager._delay_waited = stale
                manager._register_failed_poll()
                polls += 1
                assert polls < 40

    def test_every_failed_poll_counts_when_the_delay_is_not_capped(self):
        # As without this cap, also when a start_polling() on another thread resets the waited time before the
        # failed poll is counted.
        for pubnub in (make_pubnub(), make_pubnub_with_heartbeat(10, maximum_reconnection_interval=5)):
            manager = ReconnectionManager(pubnub)
            polls = 0
            while not manager._retry_limit_reached():
                manager._recalculate_interval()
                manager._delay_waited = 0
                manager._register_failed_poll()
                polls += 1
                assert polls < 40
            assert polls == ExponentialDelay.MAX_RETRIES + 1


class TestTimeUntilGiveUp:
    """The cap on the wait between polls must not move the time at which the client gives up."""

    @staticmethod
    def total_wait(pubnub, jitter):
        with patch('pubnub.managers.random.random', return_value=jitter):
            waits = waits_until_retry_limit(ReconnectionManager(pubnub))
        return sum(sum(retry) for retry in waits), len(waits)

    @pytest.mark.parametrize('policy', [PNReconnectionPolicy.EXPONENTIAL, PNReconnectionPolicy.LINEAR])
    @pytest.mark.parametrize('heartbeat_interval', [0.5, 1, 2, 3, 7, 10, 64, 300])
    def test_time_until_give_up_is_that_of_the_policy(self, policy, heartbeat_interval):
        uncapped, delays = self.total_wait(make_pubnub(reconnect_policy=policy), 0.0)
        capped, capped_delays = self.total_wait(
            make_pubnub_with_heartbeat(heartbeat_interval, reconnect_policy=policy), 0.0)
        assert capped_delays == delays
        assert capped == pytest.approx(uncapped)

    @pytest.mark.parametrize('jitter', [0.5, 0.999])
    @pytest.mark.parametrize('heartbeat_interval', [1, 3, 7, 10])
    def test_jitter_moves_the_time_until_give_up_by_less_than_a_second_per_delay(self, heartbeat_interval, jitter):
        uncapped, delays = self.total_wait(make_pubnub(), jitter)
        capped, _ = self.total_wait(make_pubnub_with_heartbeat(heartbeat_interval), jitter)
        assert abs(capped - uncapped) < delays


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
    def poll(self, manager, outage=float('inf')):
        """Run the time polls on a fake clock until the client reconnects or gives up. Return when each was made."""
        failure, success = MagicMock(), MagicMock()
        failure.is_error.return_value = True
        success.is_error.return_value = False
        clock = 0.0
        poll_times = []
        FakeTimer.created = []

        with patch('pubnub.pubnub.threading.Timer', FakeTimer), \
                patch('pubnub.managers.random.random', return_value=0.0), \
                patch.object(manager._pubnub, 'time') as time_endpoint:
            time_endpoint.return_value.pn_async.side_effect = lambda callback: callback(
                None, failure if clock < outage else success)
            manager.start_polling()
            while FakeTimer.created:
                timer = FakeTimer.created.pop()
                assert FakeTimer.created == []
                clock += timer.interval
                poll_times.append(clock)
                timer.function()

        return poll_times

    def make_manager(self, pubnub):
        manager = NativeReconnectionManager(pubnub)
        manager._callback = MagicMock()
        return manager

    def test_reconnects_within_one_heartbeat_interval_after_network_returns(self):
        for outage in (10, 18, 35, 100):
            manager = self.make_manager(make_pubnub_with_heartbeat(10))
            poll_times = self.poll(manager, outage)
            assert poll_times[-1] - outage <= 10
            manager._callback.on_reconnect.assert_called_once()

    def test_polls_follow_policy_when_heartbeat_disabled(self):
        poll_times = self.poll(self.make_manager(make_pubnub()), 35)
        assert poll_times == [2.0, 6.0, 14.0, 30.0, 62.0]

    def test_polls_with_heartbeat_enabled(self):
        poll_times = self.poll(self.make_manager(make_pubnub_with_heartbeat(10)), 35)
        assert poll_times == [2.0, 6.0, 14.0, 24.0, 30.0, 40.0]

    def test_gives_up_after_the_delays_of_the_policy(self):
        manager = self.make_manager(make_pubnub_with_heartbeat(10))
        poll_times = self.poll(manager)
        assert len(poll_times) == 29
        assert poll_times[-1] == 254.0
        manager._callback.on_reconnect.assert_not_called()

    def test_next_outage_after_giving_up_is_polled_again(self):
        manager = self.make_manager(make_pubnub_with_heartbeat(10))
        first = self.poll(manager)
        assert len(first) == 29
        assert self.poll(manager) == first

    def test_next_outage_starts_a_new_delay(self):
        # The first outage ends 3 seconds into a 4-second delay. The next one must wait that delay in full.
        manager = self.make_manager(make_pubnub_with_heartbeat(3))
        assert self.poll(manager, 4) == [2.0, 5.0]
        assert self.poll(manager) == self.poll(self.make_manager(make_pubnub_with_heartbeat(3)))


# ---------------------------------------------------------------------------
# AsyncioReconnectionManager time polls
# ---------------------------------------------------------------------------

class TestAsyncioReconnectionManagerPolling:
    def make_manager(self, heartbeat_interval, time_results):
        """Return a manager whose time calls raise or return the given results, then raise for ever."""
        pubnub = MagicMock()
        pubnub.config = PNConfiguration()
        pubnub.config.enable_presence_heartbeat = True
        pubnub.config.set_presence_timeout_with_custom_interval(30, heartbeat_interval)
        results = iter(time_results)

        def time_call():
            result = next(results, ConnectionError())
            if isinstance(result, Exception):
                raise result
            return result

        pubnub.time.return_value.future = AsyncMock(side_effect=time_call)
        manager = AsyncioReconnectionManager(pubnub)
        manager._callback = MagicMock()
        return manager

    @staticmethod
    def success():
        envelope = MagicMock()
        envelope.is_error.return_value = False
        envelope.status.is_error.return_value = False
        envelope.status.category = PNStatusCategory.PNAcknowledgmentCategory
        return envelope

    async def poll(self, manager):
        sleep = AsyncMock()
        with patch('pubnub.pubnub_asyncio.asyncio.sleep', sleep), \
                patch('pubnub.managers.random.random', return_value=0.0):
            manager.start_polling()
            await manager._task
        return [call.args[0] for call in sleep.await_args_list]

    @pytest.mark.asyncio
    async def test_failed_polls_of_one_delay_count_as_one_failure(self):
        manager = self.make_manager(10, [])
        waits = await self.poll(manager)
        assert waits == [2.0, 4.0, 8.0, 10.0, 6.0] + [10.0] * 3 + [2.0] + [10.0] * 6 + [4.0] + [10.0] * 12 + [8.0]
        assert manager._connection_errors == ExponentialDelay.MAX_RETRIES + 1
        manager._pubnub._subscription_manager._listener_manager.announce_status.assert_called_once()

    @pytest.mark.asyncio
    async def test_next_outage_after_giving_up_is_polled_again(self):
        manager = self.make_manager(10, [])
        first = await self.poll(manager)
        assert len(first) == 29
        assert await self.poll(manager) == first
        assert manager._pubnub._subscription_manager._listener_manager.announce_status.call_count == 2

    @pytest.mark.asyncio
    async def test_next_outage_starts_a_new_delay(self):
        # The first outage ends 3 seconds into a 4-second delay. The next one must wait that delay in full.
        manager = self.make_manager(3, [ConnectionError(), self.success()])
        assert await self.poll(manager) == [2.0, 3.0]
        manager._callback.on_reconnect.assert_called_once()
        assert await self.poll(manager) == await self.poll(self.make_manager(3, []))


# ---------------------------------------------------------------------------
# Native manager: state after a successful time poll
# ---------------------------------------------------------------------------

class TestNativeReconnectionReset:
    def test_successful_poll_resets_the_error_count_so_the_next_outage_starts_at_the_first_delay(self):
        pubnub = make_pubnub()
        manager = NativeReconnectionManager(pubnub)
        manager._callback = MagicMock()
        manager._connection_errors = 4

        manager._call_time_callback(None, MagicMock(**{'is_error.return_value': False}))

        manager._callback.on_reconnect.assert_called_once()
        assert manager._connection_errors == 0
        with patch('pubnub.managers.random.random', return_value=0):
            manager._recalculate_interval()
        assert manager._timer_interval == ExponentialDelay.MIN_DELAY
