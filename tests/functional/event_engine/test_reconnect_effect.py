import asyncio
import random
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pubnub.enums import PNReconnectionPolicy
from pubnub.event_engine.effects import (ReconnectEffect, HeartbeatDelayedEffect, ReceiveReconnectEffect,
                                         HandshakeReconnectEffect)
from pubnub.event_engine.models import events, invocations
from pubnub.exceptions import PubNubAsyncioException
from pubnub.event_engine.models.states import UnsubscribedState, ReceiveReconnectingState, PNContext
from pubnub.event_engine.statemachine import StateMachine
from pubnub.managers import LinearDelay, ExponentialDelay


class FakeConfig:
    def __init__(self, **kwargs):
        self.reconnect_policy = PNReconnectionPolicy.EXPONENTIAL
        self.reconnection_interval = None
        self.maximum_reconnection_interval = None
        self.maximum_reconnection_retries = None
        self.enable_presence_heartbeat = False
        self.heartbeat_interval = 280
        for key, value in kwargs.items():
            setattr(self, key, value)


class FakePN:
    def __init__(self, **config_kwargs):
        self.config = FakeConfig(**config_kwargs)


def make_reconnect_effect(effect_cls, **config_kwargs):
    pn = FakePN(**config_kwargs)
    engine = StateMachine(UnsubscribedState)
    invocation = invocations.HandshakeReconnectInvocation(['ch'])
    return effect_cls(pn, engine, invocation)


# ---------------------------------------------------------------------------
# ReconnectEffect.calculate_reconnection_delay
# ---------------------------------------------------------------------------

class TestReconnectEffectDelay:
    def test_exponential_default(self):
        effect = make_reconnect_effect(ReconnectEffect)
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert effect.calculate_reconnection_delay(0) == 2.0
            assert effect.calculate_reconnection_delay(3) == 16.0

    def test_exponential_custom_minimum(self):
        effect = make_reconnect_effect(ReconnectEffect, reconnection_interval=3)
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert effect.calculate_reconnection_delay(0) == 3.0
            assert effect.calculate_reconnection_delay(1) == 6.0
            assert effect.calculate_reconnection_delay(2) == 12.0

    def test_exponential_custom_maximum(self):
        effect = make_reconnect_effect(ReconnectEffect, maximum_reconnection_interval=20)
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert effect.calculate_reconnection_delay(5) == 20.0

    def test_exponential_custom_minimum_and_maximum(self):
        effect = make_reconnect_effect(ReconnectEffect,
                                       reconnection_interval=1, maximum_reconnection_interval=10)
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert effect.calculate_reconnection_delay(0) == 1.0
            assert effect.calculate_reconnection_delay(3) == 8.0
            assert effect.calculate_reconnection_delay(5) == 10.0

    def test_linear_default(self):
        effect = make_reconnect_effect(ReconnectEffect,
                                       reconnect_policy=PNReconnectionPolicy.LINEAR)
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert effect.calculate_reconnection_delay(0) == 2.0
            assert effect.calculate_reconnection_delay(5) == 2.0

    def test_linear_custom_delay(self):
        effect = make_reconnect_effect(ReconnectEffect,
                                       reconnect_policy=PNReconnectionPolicy.LINEAR,
                                       reconnection_interval=5)
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert effect.calculate_reconnection_delay(0) == 5.0
            assert effect.calculate_reconnection_delay(5) == 5.0


# ---------------------------------------------------------------------------
# ReconnectEffect._should_give_up
# ---------------------------------------------------------------------------

class TestReconnectEffectShouldGiveUp:
    def test_none_policy_gives_up_immediately(self):
        effect = make_reconnect_effect(ReconnectEffect,
                                       reconnect_policy=PNReconnectionPolicy.NONE)
        assert effect._should_give_up(0) is True

    def test_unlimited_retries(self):
        effect = make_reconnect_effect(ReconnectEffect, maximum_reconnection_retries=-1)
        assert effect._should_give_up(9999) is False

    def test_exponential_default_limit(self):
        effect = make_reconnect_effect(ReconnectEffect)
        assert effect._should_give_up(ExponentialDelay.MAX_RETRIES) is False
        assert effect._should_give_up(ExponentialDelay.MAX_RETRIES + 1) is True

    def test_linear_default_limit(self):
        effect = make_reconnect_effect(ReconnectEffect,
                                       reconnect_policy=PNReconnectionPolicy.LINEAR)
        assert effect._should_give_up(LinearDelay.MAX_RETRIES) is False
        assert effect._should_give_up(LinearDelay.MAX_RETRIES + 1) is True

    def test_user_limit_higher_than_policy(self):
        effect = make_reconnect_effect(ReconnectEffect, maximum_reconnection_retries=20)
        assert effect._should_give_up(ExponentialDelay.MAX_RETRIES + 1) is False
        assert effect._should_give_up(20) is False
        assert effect._should_give_up(21) is True

    def test_user_limit_lower_than_policy(self):
        effect = make_reconnect_effect(ReconnectEffect, maximum_reconnection_retries=3)
        assert effect._should_give_up(3) is False
        assert effect._should_give_up(4) is True


# ---------------------------------------------------------------------------
# HeartbeatDelayedEffect.calculate_reconnection_delay
# ---------------------------------------------------------------------------

class TestHeartbeatDelayedEffectDelay:
    def test_exponential_default(self):
        effect = make_reconnect_effect(HeartbeatDelayedEffect)
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert effect.calculate_reconnection_delay(0) == 2.0
            assert effect.calculate_reconnection_delay(3) == 16.0

    def test_exponential_custom_minimum(self):
        effect = make_reconnect_effect(HeartbeatDelayedEffect, reconnection_interval=3)
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert effect.calculate_reconnection_delay(0) == 3.0
            assert effect.calculate_reconnection_delay(1) == 6.0

    def test_exponential_custom_maximum(self):
        effect = make_reconnect_effect(HeartbeatDelayedEffect, maximum_reconnection_interval=20)
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert effect.calculate_reconnection_delay(5) == 20.0

    def test_linear_default(self):
        effect = make_reconnect_effect(HeartbeatDelayedEffect,
                                       reconnect_policy=PNReconnectionPolicy.LINEAR)
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert effect.calculate_reconnection_delay(0) == 2.0

    def test_linear_custom_delay(self):
        effect = make_reconnect_effect(HeartbeatDelayedEffect,
                                       reconnect_policy=PNReconnectionPolicy.LINEAR,
                                       reconnection_interval=5)
        with patch('pubnub.managers.random.random', return_value=0.0):
            assert effect.calculate_reconnection_delay(0) == 5.0


# ---------------------------------------------------------------------------
# HeartbeatDelayedEffect._should_give_up
# ---------------------------------------------------------------------------

class TestHeartbeatDelayedEffectShouldGiveUp:
    def test_none_policy_gives_up_immediately(self):
        effect = make_reconnect_effect(HeartbeatDelayedEffect,
                                       reconnect_policy=PNReconnectionPolicy.NONE)
        assert effect._should_give_up(0) is True

    def test_unlimited_retries(self):
        effect = make_reconnect_effect(HeartbeatDelayedEffect, maximum_reconnection_retries=-1)
        assert effect._should_give_up(9999) is False

    def test_user_limit_higher_than_policy(self):
        effect = make_reconnect_effect(HeartbeatDelayedEffect, maximum_reconnection_retries=20)
        assert effect._should_give_up(ExponentialDelay.MAX_RETRIES + 1) is False
        assert effect._should_give_up(21) is True


# ---------------------------------------------------------------------------
# HeartbeatDelayedEffect.heartbeat
# ---------------------------------------------------------------------------

class TestHeartbeatDelayedEffectHeartbeat:
    async def run_heartbeat(self, attempt, responses, jitter=0.0, stop_on_request=None, **config_kwargs):
        """Run one delayed heartbeat with the given responses and return its waits and the events it triggered."""
        effect = make_reconnect_effect(HeartbeatDelayedEffect, **config_kwargs)
        effect.event_engine = MagicMock()
        effect.invocation = invocations.HeartbeatDelayedHeartbeatInvocation(
            channels=['ch'], groups=[], attempts=attempt, reason=None)
        sleep = AsyncMock()
        request = MagicMock()
        request.channels.return_value = request
        request.channel_groups.return_value = request
        request.cancellation_event.return_value = request
        stop_event = asyncio.Event()
        remaining = iter(responses)

        # A callable, because a mock raises an exception instance that is listed in side_effect.
        def respond():
            if request.future.await_count == stop_on_request:
                stop_event.set()
            return next(remaining)

        request.future = AsyncMock(side_effect=respond)

        jitter_patch = {'wraps': random.random} if jitter is None else {'return_value': jitter}
        with patch('pubnub.event_engine.effects.asyncio.sleep', sleep), \
                patch('pubnub.event_engine.effects.Heartbeat', return_value=request), \
                patch('pubnub.managers.random.random', **jitter_patch):
            await effect.heartbeat(channels=['ch'], groups=[], attempt=attempt, stop_event=stop_event)

        waits = [call.args[0] for call in sleep.await_args_list]
        triggered = [call.args[0] for call in effect.event_engine.trigger.call_args_list]
        return waits, triggered

    @staticmethod
    def failure():
        return PubNubAsyncioException(result=None, status=None)

    @staticmethod
    def success():
        return MagicMock(status=MagicMock(error=False))

    @pytest.mark.asyncio
    async def test_delay_longer_than_heartbeat_interval_retries_once_per_interval(self):
        waits, triggered = await self.run_heartbeat(
            4, [self.failure()] * 4, enable_presence_heartbeat=True, heartbeat_interval=10)
        assert waits == [10.0, 10.0, 10.0, 2.0]
        assert [type(event) for event in triggered] == [events.HeartbeatFailureEvent]
        assert triggered[0].attempt == 4

    @pytest.mark.asyncio
    async def test_waits_are_one_heartbeat_interval_plus_jitter(self):
        # 7 does not divide the 16-second delay, and the jitter is the real one.
        waits, _ = await self.run_heartbeat(
            3, [self.failure()] * 3, jitter=None, enable_presence_heartbeat=True, heartbeat_interval=7)
        assert len(waits) == 3
        assert all(7 <= wait <= 8 for wait in waits[:2])
        assert 16 <= sum(waits) < 17
        assert len(set(waits)) > 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize('heartbeat_interval', [1, 3, 7, 10, 64])
    async def test_waits_add_up_to_the_policy_delay(self, heartbeat_interval):
        # The 64-second delay of the sixth attempt, whatever the heartbeat interval divides.
        waits, triggered = await self.run_heartbeat(
            5, [self.failure()] * 70, enable_presence_heartbeat=True, heartbeat_interval=heartbeat_interval)
        assert sum(waits) == pytest.approx(64)
        assert [type(event) for event in triggered] == [events.HeartbeatFailureEvent]

    @pytest.mark.asyncio
    async def test_heartbeat_success_ends_the_delay(self):
        waits, triggered = await self.run_heartbeat(
            4, [self.failure(), self.success()], enable_presence_heartbeat=True, heartbeat_interval=10)
        assert waits == [10.0, 10.0]
        assert [type(event) for event in triggered] == [events.HeartbeatSuccessEvent]

    @pytest.mark.asyncio
    async def test_stopped_effect_makes_no_further_retry(self):
        waits, _ = await self.run_heartbeat(
            4, [self.failure()] * 4, stop_on_request=1, enable_presence_heartbeat=True, heartbeat_interval=10)
        assert waits == [10.0]

    @pytest.mark.asyncio
    async def test_delay_not_longer_than_heartbeat_interval_is_kept(self):
        waits, triggered = await self.run_heartbeat(
            2, [self.failure()], jitter=0.5, enable_presence_heartbeat=True, heartbeat_interval=10)
        assert waits == [8.5]
        assert [type(event) for event in triggered] == [events.HeartbeatFailureEvent]

    @pytest.mark.asyncio
    async def test_heartbeat_interval_below_the_floor_waits_the_floor(self):
        waits, _ = await self.run_heartbeat(
            2, [self.failure()] * 4, enable_presence_heartbeat=True, heartbeat_interval=0.1)
        assert waits == [2.0, 2.0, 2.0, 2.0]

    @pytest.mark.asyncio
    async def test_any_truthy_enable_presence_heartbeat_counts_as_enabled(self):
        waits, _ = await self.run_heartbeat(
            3, [self.failure()] * 2, enable_presence_heartbeat=1, heartbeat_interval=10)
        assert waits == [10.0, 6.0]

    @pytest.mark.asyncio
    async def test_lower_maximum_reconnection_interval_wins(self):
        waits, _ = await self.run_heartbeat(4, [self.failure()], enable_presence_heartbeat=True, heartbeat_interval=10,
                                            maximum_reconnection_interval=5)
        assert waits == [5.0]

    @pytest.mark.asyncio
    async def test_heartbeat_disabled_keeps_policy_delay(self):
        waits, triggered = await self.run_heartbeat(4, [self.failure()], heartbeat_interval=10)
        assert waits == [32.0]
        assert [type(event) for event in triggered] == [events.HeartbeatFailureEvent]


# ---------------------------------------------------------------------------
# ReconnectEffect success timetoken
# ---------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, result, error=False):
        self.status = MagicMock(error=error)
        self.result = result


def run_delayed_reconnect(effect_cls, invocation, response):
    pn = FakePN()
    engine = MagicMock()
    effect = effect_cls(pn, engine, invocation)

    request = MagicMock()
    for method in ('timetoken', 'cancellation_event', 'channels', 'channel_groups', 'region', 'state'):
        getattr(request, method).return_value = request
    request.future = AsyncMock(return_value=response)

    with patch('pubnub.event_engine.effects.Subscribe', return_value=request), \
            patch('pubnub.event_engine.effects.asyncio.sleep', new=AsyncMock()):
        asyncio.run(effect.delayed_reconnect_async(0, 1))
    return engine, request


class TestReconnectEffectSuccessTimetoken:
    RESPONSE = {'t': {'t': '200', 'r': 4}, 'm': ['msg']}

    def test_receive_retry_requests_old_and_reports_response_timetoken(self):
        invocation = invocations.ReceiveReconnectInvocation(['ch'], timetoken='100', region=2, attempts=0)
        engine, request = run_delayed_reconnect(ReceiveReconnectEffect, invocation, FakeResponse(self.RESPONSE))

        request.timetoken.assert_called_once_with(100)
        event = engine.trigger.call_args.args[0]
        assert isinstance(event, events.ReceiveReconnectSuccessEvent)
        assert event.timetoken == '200'
        assert event.region == 4
        assert event.messages == ['msg']

    def test_handshake_retry_keeps_caller_timetoken(self):
        invocation = invocations.HandshakeReconnectInvocation(['ch'], timetoken='100', attempts=0)
        engine, request = run_delayed_reconnect(HandshakeReconnectEffect, invocation, FakeResponse(self.RESPONSE))

        request.timetoken.assert_called_once_with(0)
        event = engine.trigger.call_args.args[0]
        assert isinstance(event, events.HandshakeReconnectSuccessEvent)
        assert event.timetoken == 100
        assert event.region == 4

    def test_handshake_retry_without_caller_timetoken_uses_response(self):
        invocation = invocations.HandshakeReconnectInvocation(['ch'], timetoken=0, attempts=0)
        engine, _ = run_delayed_reconnect(HandshakeReconnectEffect, invocation, FakeResponse(self.RESPONSE))

        event = engine.trigger.call_args.args[0]
        assert event.timetoken == '200'


def test_receive_retry_success_makes_next_receive_use_response_timetoken():
    engine = StateMachine(UnsubscribedState)
    engine._invocations = []
    state = ReceiveReconnectingState(PNContext())
    state._context.timetoken = '100'
    state._context.region = 2
    state._context.attempt = 0
    engine._current_state = state
    engine._context = state._context

    with patch.object(engine, 'dispatch_effects'):
        engine.trigger(events.ReceiveReconnectSuccessEvent(timetoken='200', region=4, messages=['msg']))

    receive = [i for i in engine._invocations if isinstance(i, invocations.ReceiveMessagesInvocation)]
    assert len(receive) == 1
    assert receive[0].timetoken == '200'
