"""`PubNubAsyncio.stop()` cancels in-flight subscribe requests before it closes the session.

Before the fix `stop()` only closed the HTTP session. The subscribe long-poll task stayed in flight, so the session
closed under it: httpx raised `ReadError` (logged as "Recieve messages failed ... ReadError"), and when the loop was
closed right after, asyncio reported "Task was destroyed but it is pending!" (GitHub issue #212).
"""
import asyncio
import gc
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from pubnub.dtos import UnsubscribeOperation
from pubnub.endpoints.pubsub.subscribe import Subscribe as RealSubscribe
from pubnub.enums import PNStatusCategory
from pubnub.event_engine.dispatcher import Dispatcher
from pubnub.event_engine.models import invocations, states
from pubnub.event_engine.statemachine import StateMachine
from pubnub.exceptions import PubNubAsyncioException
from pubnub.managers import SubscriptionManager
from pubnub.pubnub_asyncio import (AsyncioSubscriptionManager, PubNubAsyncio, _wait_for_tasks)
from tests.helper import pnconf_copy as _pnconf_copy


def pnconf_copy():
    config = _pnconf_copy()
    config.enable_subscribe = True
    return config


class FakeSubscribe:
    """Stands in for the Subscribe endpoint.

    The first request (the handshake) succeeds right away. Every next request (the long-poll) hangs until it is
    cancelled, the way a real long-poll does. `hung` and `cancelled` record what happened to those requests.
    """

    requests = 0
    hung = []
    cancelled = []

    def __init__(self, pubnub):
        self._pubnub = pubnub

    def __getattr__(self, name):
        # channels(), channel_groups(), timetoken(), region(), state(), cancellation_event() are all chainable
        return lambda *args, **kwargs: self

    async def future(self):
        FakeSubscribe.requests += 1
        if FakeSubscribe.requests == 1:
            return SimpleNamespace(status=SimpleNamespace(error=False), result={'t': {'t': '1', 'r': 1}, 'm': []})

        current = asyncio.current_task()
        FakeSubscribe.hung.append(current)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            FakeSubscribe.cancelled.append(current)
            raise


def cancelled_envelope():
    """What the real request returns for a cancelled request: an error, not a raised CancelledError."""
    return PubNubAsyncioException(
        result=None,
        status=SimpleNamespace(error=True, category=PNStatusCategory.PNCancelledCategory,
                               is_error=lambda: True,
                               error_data=SimpleNamespace(exception='cancelled', information='cancelled')))


class SwallowingSubscribe(FakeSubscribe):
    """Like the real request: a cancelled request is not raised but returned as a cancelled-status error."""

    async def future(self):
        try:
            return await super().future()
        except asyncio.CancelledError:
            return cancelled_envelope()


class FakeHeartbeat:
    """Stands in for the Heartbeat endpoint: hangs like a slow request until it is cancelled."""

    def __init__(self, pubnub):
        pass

    def __getattr__(self, name):
        return lambda *args, **kwargs: self

    async def future(self):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return cancelled_envelope()


@pytest.fixture(autouse=True)
def fake_subscribe():
    FakeSubscribe.requests = 0
    FakeSubscribe.hung = []
    FakeSubscribe.cancelled = []
    with patch('pubnub.event_engine.effects.Subscribe', FakeSubscribe), \
            patch('pubnub.event_engine.effects.Heartbeat', FakeHeartbeat):
        yield


async def start_subscription(pubnub, channels=('my_channel',)):
    """Subscribes and lets the engine reach the receiving state, with the long-poll in flight."""
    pubnub.subscribe().channels(list(channels)).execute()
    for _ in range(20):
        await asyncio.sleep(0)
        if FakeSubscribe.hung:
            return
    raise AssertionError('the subscribe long-poll never started')


def other_tasks():
    return [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]


@pytest.mark.asyncio
async def test_stop_cancels_the_in_flight_subscribe_long_poll():
    pubnub = PubNubAsyncio(pnconf_copy())
    await start_subscription(pubnub)
    long_poll = FakeSubscribe.hung[0]
    assert not long_poll.done()

    await pubnub.stop()

    assert long_poll.done()
    assert long_poll in FakeSubscribe.cancelled


@pytest.mark.asyncio
async def test_stop_leaves_no_pending_tasks_behind():
    pubnub = PubNubAsyncio(pnconf_copy())
    await start_subscription(pubnub)

    await pubnub.stop()

    assert other_tasks() == []


@pytest.mark.asyncio
async def test_stop_closes_the_session_only_after_the_long_poll_ended():
    pubnub = PubNubAsyncio(pnconf_copy())
    await start_subscription(pubnub)
    long_poll = FakeSubscribe.hung[0]
    states_at_close = []

    async def close_session():
        states_at_close.append(long_poll.done())

    pubnub._request_handler.close_session = close_session

    await pubnub.stop()

    assert states_at_close == [True]


@pytest.mark.asyncio
async def test_stop_logs_no_error_and_no_receive_failure(caplog):
    pubnub = PubNubAsyncio(pnconf_copy())
    await start_subscription(pubnub)

    with caplog.at_level(logging.DEBUG, logger='pubnub'):
        await pubnub.stop()
        await asyncio.sleep(0)

    problems = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert problems == []


@pytest.mark.asyncio
async def test_stop_disables_both_engines():
    pubnub = PubNubAsyncio(pnconf_copy())
    manager = pubnub._subscription_manager
    await start_subscription(pubnub)

    await pubnub.stop()

    assert manager.event_engine._enabled is False
    assert manager.presence_engine._enabled is False
    assert manager.event_engine.get_dispatcher()._managed_effects == {}


@pytest.mark.asyncio
async def test_stop_while_the_handshake_is_in_flight():
    async def hanging_handshake(self):
        FakeSubscribe.hung.append(asyncio.current_task())
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            FakeSubscribe.cancelled.append(asyncio.current_task())
            raise

    pubnub = PubNubAsyncio(pnconf_copy())
    with patch.object(FakeSubscribe, 'future', hanging_handshake):
        await start_subscription(pubnub)
        handshake = FakeSubscribe.hung[0]

        await pubnub.stop()

    assert handshake.done()
    assert other_tasks() == []


@pytest.mark.asyncio
async def test_stop_cancels_presence_effects():
    config = pnconf_copy()
    config.enable_presence_heartbeat = True
    config.set_presence_timeout_with_custom_interval(30, 10)
    pubnub = PubNubAsyncio(config)
    await start_subscription(pubnub)
    manager = pubnub._subscription_manager
    presence_effects = list(manager.presence_engine.get_dispatcher()._managed_effects.values())
    presence_tasks = [e.task for e in presence_effects if isinstance(getattr(e, 'task', None), asyncio.Task)]
    assert presence_tasks, 'expected the presence engine to run an effect'

    await pubnub.stop()

    assert all(task.done() for task in presence_tasks)
    assert other_tasks() == []


@pytest.mark.asyncio
async def test_stop_is_idempotent():
    pubnub = PubNubAsyncio(pnconf_copy())
    await start_subscription(pubnub)

    await pubnub.stop()
    await pubnub.stop()

    assert other_tasks() == []


@pytest.mark.asyncio
async def test_stop_without_a_subscription_manager():
    config = pnconf_copy()
    config.enable_subscribe = False
    pubnub = PubNubAsyncio(config)
    assert not pubnub._subscription_manager

    await pubnub.stop()


@pytest.mark.asyncio
async def test_stop_before_any_subscribe():
    pubnub = PubNubAsyncio(pnconf_copy())

    await pubnub.stop()

    assert other_tasks() == []


@pytest.mark.asyncio
async def test_stop_with_a_custom_manager_that_has_no_stopped_tasks():
    class MinimalManager(SubscriptionManager):
        def reconnect(self):
            pass

        def _stop_subscribe_loop(self):
            pass

        def _stop_heartbeat_timer(self):
            pass

        def _set_consumer_event(self):
            pass

        def __init__(self, pubnub):
            self.stopped = False

        def stop(self):
            self.stopped = True

    pubnub = PubNubAsyncio(pnconf_copy(), subscription_manager=MinimalManager)

    await pubnub.stop()

    assert pubnub._subscription_manager.stopped


def test_closing_the_loop_after_stop_does_not_leave_a_destroyed_pending_task():
    """The scenario from issue #212: `run_until_complete(pubnub.stop())` followed by `loop.close()`."""
    loop = asyncio.new_event_loop()
    caught = []
    loop.set_exception_handler(lambda _loop, context: caught.append(context))

    async def scenario():
        pubnub = PubNubAsyncio(pnconf_copy(), custom_event_loop=asyncio.get_running_loop())
        await start_subscription(pubnub)
        await pubnub.stop()

    loop.run_until_complete(scenario())
    loop.close()
    gc.collect()

    assert [c for c in caught if 'pending' in c.get('message', '')] == []


def test_subscribe_manager_base_reports_no_stopped_tasks():
    assert SubscriptionManager.take_stopped_tasks(Mock()) == []


@pytest.mark.asyncio
async def test_event_engine_manager_hands_over_the_stopped_tasks_once():
    pubnub = PubNubAsyncio(pnconf_copy())
    manager = pubnub._subscription_manager
    await start_subscription(pubnub)

    manager.stop()
    tasks = manager.take_stopped_tasks()

    assert tasks and all(isinstance(t, asyncio.Task) for t in tasks)
    assert manager.take_stopped_tasks() == []
    await _wait_for_tasks(tasks)
    assert all(t.done() for t in tasks)


@pytest.mark.asyncio
async def test_legacy_asyncio_manager_reports_its_tasks_for_stop():
    pubnub = PubNubAsyncio(pnconf_copy(), subscription_manager=AsyncioSubscriptionManager)
    manager = pubnub._subscription_manager
    started = asyncio.Event()

    async def forever():
        started.set()
        await asyncio.Event().wait()

    manager._subscribe_loop_task = asyncio.ensure_future(forever())
    await started.wait()

    manager.stop()
    tasks = manager.take_stopped_tasks()

    assert manager._subscribe_loop_task in tasks
    await pubnub.stop()
    assert manager._subscribe_loop_task.cancelled()


# Dispatcher / StateMachine


class RecordingEffect:
    def __init__(self, task=None):
        self.task = task
        self.stopped = False

    def stop(self):
        self.stopped = True
        if self.task:
            self.task.cancel()


@pytest.mark.asyncio
async def test_dispatcher_stop_stops_every_managed_effect_and_returns_their_tasks():
    dispatcher = Dispatcher(Mock())
    task = asyncio.ensure_future(asyncio.Event().wait())
    with_task, without_task = RecordingEffect(task), RecordingEffect()
    dispatcher._managed_effects = {'A': with_task, 'B': without_task}

    returned = dispatcher.stop()

    assert returned == [task]
    assert with_task.stopped and without_task.stopped
    assert dispatcher._managed_effects == {}
    await asyncio.wait([task])
    assert task.cancelled()


def test_dispatcher_stop_ignores_effects_that_ran_synchronously():
    dispatcher = Dispatcher(Mock())
    effect = RecordingEffect(task='not a task')  # run_async stores the coroutine result when the loop is not running
    effect.stop = Mock()
    dispatcher._managed_effects = {'A': effect}

    assert dispatcher.stop() == []
    effect.stop.assert_called_once_with()


def test_dispatcher_stop_with_no_effects():
    assert Dispatcher(Mock()).stop() == []


def test_state_machine_shutdown_disables_the_engine_and_returns_the_dispatcher_tasks():
    machine = StateMachine(states.UnsubscribedState)
    machine._dispatcher = Mock()
    machine._dispatcher.stop.return_value = ['task']

    assert machine.shutdown() == ['task']
    assert machine._enabled is False


def test_state_machine_stop_only_disables_the_engine():
    machine = StateMachine(states.UnsubscribedState)
    machine._dispatcher = Mock()

    machine.stop()

    assert machine._enabled is False
    machine._dispatcher.stop.assert_not_called()


@pytest.mark.asyncio
async def test_dispatcher_stop_waits_for_a_leave_effect_instead_of_cancelling_it():
    dispatcher = Dispatcher(Mock())
    task = asyncio.ensure_future(asyncio.sleep(0.01))
    leave = RecordingEffect(task)
    leave.cancel_on_shutdown = False
    dispatcher._managed_effects = {'HeartbeatLeaveInvocation': leave}

    assert dispatcher.stop() == [task]
    assert not leave.stopped
    await asyncio.wait([task])
    assert not task.cancelled()


@pytest.mark.asyncio
async def test_only_the_leave_effect_is_exempt_from_cancelling():
    from pubnub.event_engine import effects

    exempt = [name for name, cls in vars(effects).items()
              if isinstance(cls, type) and issubclass(cls, effects.Effect) and not cls.cancel_on_shutdown]
    assert exempt == ['HeartbeatLeaveEffect']


@pytest.mark.asyncio
async def test_unsubscribing_all_keeps_the_leave_request_that_it_started():
    """`_stop_heartbeat_timer` triggers a leave and disables the presence engine: the leave must still be sent."""
    leaves = []

    class FakeLeave:
        def __init__(self, pubnub):
            pass

        def __getattr__(self, name):
            return lambda *args, **kwargs: self

        async def future(self):
            leaves.append('sent')
            return SimpleNamespace(status=SimpleNamespace(error=False))

    config = pnconf_copy()
    config.enable_presence_heartbeat = True
    config.set_presence_timeout_with_custom_interval(30, 10)
    pubnub = PubNubAsyncio(config)
    manager = pubnub._subscription_manager
    await start_subscription(pubnub)

    with patch('pubnub.event_engine.effects.Leave', FakeLeave):
        manager._stop_heartbeat_timer()
        await asyncio.sleep(0.05)
    await pubnub.stop()

    assert leaves == ['sent']


def test_event_after_shutdown_is_ignored_without_an_error_log(caplog):
    machine = StateMachine(states.UnsubscribedState, name='subscribe')
    machine.shutdown()

    with caplog.at_level(logging.DEBUG, logger='pubnub'):
        result = machine.trigger(Mock(get_name=lambda: 'ANY'))

    assert result is False
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_event_after_stop_without_shutdown_is_still_reported_as_an_error(caplog):
    """`stop()` alone (the presence engine after `_stop_heartbeat_timer`) must not silently swallow new events."""
    machine = StateMachine(states.UnsubscribedState, name='subscribe')
    machine.stop()

    with caplog.at_level(logging.DEBUG, logger='pubnub'):
        result = machine.trigger(Mock(get_name=lambda: 'ANY'))

    assert result is False
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == ['EventEngine is not enabled']


# _wait_for_tasks


@pytest.mark.asyncio
async def test_wait_for_tasks_waits_for_cancelled_tasks():
    task = asyncio.ensure_future(asyncio.Event().wait())
    await asyncio.sleep(0)
    task.cancel()

    await _wait_for_tasks([task])

    assert task.done()


@pytest.mark.asyncio
async def test_wait_for_tasks_ignores_task_failures():
    async def fail():
        raise RuntimeError('boom')

    task = asyncio.ensure_future(fail())

    await _wait_for_tasks([task])

    assert isinstance(task.exception(), RuntimeError)


@pytest.mark.asyncio
async def test_wait_for_tasks_with_nothing_to_wait_for():
    await _wait_for_tasks([])
    done = asyncio.ensure_future(asyncio.sleep(0))
    await done
    await _wait_for_tasks([done])


@pytest.mark.asyncio
async def test_wait_for_tasks_skips_the_current_task():
    async def wait_for_itself():
        # `asyncio.wait_for` runs its coroutine in a new task on Python 3.10 and 3.11, so the current task is
        # looked up inside the coroutine, not outside.
        await _wait_for_tasks([asyncio.current_task()])

    await asyncio.wait_for(wait_for_itself(), timeout=1)


@pytest.mark.asyncio
async def test_wait_for_tasks_gives_up_on_a_task_that_ignores_cancellation():
    release = asyncio.Event()

    async def stubborn():
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass

    task = asyncio.ensure_future(stubborn())
    await asyncio.sleep(0)
    task.cancel()

    await asyncio.wait_for(_wait_for_tasks([task], timeout=0.05), timeout=1)

    try:
        assert not task.done()
    finally:
        release.set()
        await task


def test_wait_for_tasks_skips_tasks_of_another_loop():
    other_loop = asyncio.new_event_loop()
    foreign = other_loop.create_task(asyncio.sleep(10))

    async def run():
        await asyncio.wait_for(_wait_for_tasks([foreign]), timeout=1)

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(run())
    finally:
        foreign.cancel()
        other_loop.run_until_complete(asyncio.gather(foreign, return_exceptions=True))
        other_loop.close()
        loop.close()


@pytest.mark.asyncio
async def test_stop_closes_the_session_even_if_a_task_never_finishes():
    pubnub = PubNubAsyncio(pnconf_copy())
    stubborn_release = asyncio.Event()

    async def stubborn():
        while not stubborn_release.is_set():
            try:
                await stubborn_release.wait()
            except asyncio.CancelledError:
                pass

    task = asyncio.ensure_future(stubborn())
    await asyncio.sleep(0)
    task.cancel()
    pubnub._subscription_manager.stop = Mock()
    pubnub._subscription_manager.take_stopped_tasks = Mock(return_value=[task])
    pubnub._request_handler.close_session = AsyncMock()

    with patch('pubnub.pubnub_asyncio.STOP_TASKS_TIMEOUT', 0.05):
        await asyncio.wait_for(pubnub.stop(), timeout=1)

    try:
        pubnub._request_handler.close_session.assert_awaited_once()
    finally:
        stubborn_release.set()
        await task


def warnings_of(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.asyncio
async def test_stop_while_handshake_in_flight_logs_no_failure_when_the_request_reports_cancellation(caplog):
    """The real request turns a cancellation into a returned error: the effect must not report it as a failure."""
    pubnub = PubNubAsyncio(pnconf_copy())
    with patch('pubnub.event_engine.effects.Subscribe', SwallowingSubscribe):
        FakeSubscribe.requests = 1  # skip the instant handshake answer: every request hangs
        with caplog.at_level(logging.DEBUG, logger='pubnub'):
            await start_subscription(pubnub)
            await pubnub.stop()

    assert warnings_of(caplog) == []
    assert other_tasks() == []


@pytest.mark.asyncio
async def test_stop_while_a_presence_heartbeat_is_in_flight_logs_no_failure(caplog):
    config = pnconf_copy()
    config.enable_presence_heartbeat = True
    config.set_presence_timeout_with_custom_interval(30, 10)
    pubnub = PubNubAsyncio(config)
    await start_subscription(pubnub)
    await asyncio.sleep(0.01)

    with caplog.at_level(logging.DEBUG, logger='pubnub'):
        await pubnub.stop()

    assert warnings_of(caplog) == []
    assert other_tasks() == []


@pytest.mark.asyncio
async def test_unsubscribe_and_stop_right_away_still_sends_the_leave():
    """Default config (no presence heartbeat): the leave is sent by the manager and `stop()` waits for it."""
    sent = []

    class SlowLeave:
        def __init__(self, pubnub):
            pass

        def __getattr__(self, name):
            return lambda *args, **kwargs: self

        async def future(self):
            await asyncio.sleep(0.05)
            sent.append('leave')
            return SimpleNamespace(status=SimpleNamespace(category='ack'))

    pubnub = PubNubAsyncio(pnconf_copy())
    manager = pubnub._subscription_manager
    manager._listener_manager.announce_status = Mock()
    await start_subscription(pubnub)

    with patch('pubnub.pubnub_asyncio.Leave', SlowLeave):
        manager.adapt_unsubscribe_builder(UnsubscribeOperation(channels=['my_channel'], channel_groups=[]))
        await pubnub.stop()

    assert sent == ['leave']
    assert manager._leave_tasks == set()
    assert other_tasks() == []


@pytest.mark.asyncio
async def test_cancelling_stop_still_closes_the_session():
    pubnub = PubNubAsyncio(pnconf_copy())
    closed = []

    async def close_session():
        closed.append(True)

    pubnub._request_handler.close_session = close_session
    release = asyncio.Event()

    async def never_finishing_wait(tasks, timeout=None):
        await release.wait()

    with patch('pubnub.pubnub_asyncio._wait_for_tasks', never_finishing_wait):
        stopping = asyncio.ensure_future(pubnub.stop())
        await asyncio.sleep(0.01)
        stopping.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stopping

    assert closed == [True]


@pytest.mark.asyncio
async def test_stop_with_a_manager_that_has_no_take_stopped_tasks():
    class DuckManager:
        stopped = False

        def stop(self):
            self.stopped = True

    pubnub = PubNubAsyncio(pnconf_copy())
    pubnub._subscription_manager = DuckManager()

    await pubnub.stop()

    assert pubnub._subscription_manager.stopped


@pytest.mark.asyncio
async def test_real_http_request_in_flight_is_cancelled_not_broken_by_stop(caplog):
    """No fakes: a real httpx long-poll against a server that never answers, then `stop()`.

    This is the path from issue #212. Closing the session under the request made httpx raise `ReadError`, which
    the SDK logged as "Recieve messages failed". Cancelling first ends the request quietly.
    """
    connections = []

    async def never_answer(reader, writer):
        connections.append(writer)
        try:
            await reader.read()  # request is read, no response is ever written
        finally:
            writer.close()

    server = await asyncio.start_server(never_answer, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    config = pnconf_copy()
    config.origin = f'127.0.0.1:{port}'
    config.ssl = False
    config.request_timeout = 30
    pubnub = PubNubAsyncio(config)

    try:
        with patch('pubnub.event_engine.effects.Subscribe', RealSubscribe), \
                caplog.at_level(logging.DEBUG, logger='pubnub'):
            pubnub.subscribe().channels(['my_channel']).execute()
            for _ in range(200):
                await asyncio.sleep(0.01)
                if connections:
                    break
            assert connections, 'the handshake request never reached the server'

            await pubnub.stop()
            await asyncio.sleep(0.05)
    finally:
        server.close()
        await server.wait_closed()

    bad = [m for m in warnings_of(caplog) if 'ReadError' in m or 'failed' in m or 'exception' in m]
    assert bad == []
    assert other_tasks() == []


def test_invocation_classes_used_by_the_tests_exist():
    assert invocations.ReceiveMessagesInvocation and invocations.HandshakeInvocation


# Legacy AsyncioSubscriptionManager


class HangingRequest:
    """Stands in for the endpoints the legacy manager builds. Every request hangs until it is cancelled."""

    started = []

    def __init__(self, pubnub):
        pass

    def __getattr__(self, name):
        return lambda *args, **kwargs: self

    async def future(self):
        HangingRequest.started.append(self)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return cancelled_envelope()


class HangingHeartbeat(HangingRequest):
    started = []

    async def future(self):
        HangingHeartbeat.started.append(self)
        return await super().future()


async def legacy_pubnub(heartbeat=False):
    config = pnconf_copy()
    if heartbeat:
        config.enable_presence_heartbeat = True
        config.set_presence_timeout_with_custom_interval(30, 10)
        config.heartbeat_interval = 0.02
    pubnub = PubNubAsyncio(config, subscription_manager=AsyncioSubscriptionManager)
    pubnub._subscription_manager._listener_manager.announce_status = Mock()
    return pubnub


@pytest.fixture
def legacy_fakes():
    HangingRequest.started = []
    HangingHeartbeat.started = []
    with patch('pubnub.pubnub_asyncio.Subscribe', HangingRequest), \
            patch('pubnub.pubnub_asyncio.Heartbeat', HangingHeartbeat):
        yield


@pytest.mark.asyncio
async def test_legacy_stop_cancels_an_in_flight_heartbeat_and_announces_nothing(legacy_fakes):
    pubnub = await legacy_pubnub(heartbeat=True)
    manager = pubnub._subscription_manager
    pubnub.subscribe().channels(['my_channel']).execute()
    for _ in range(100):
        await asyncio.sleep(0.01)
        if HangingHeartbeat.started:
            break
    assert HangingHeartbeat.started, 'the heartbeat never started'
    heartbeat = manager._heartbeat_tasks()
    assert heartbeat

    await pubnub.stop()

    assert all(task.done() for task in heartbeat)
    assert manager._heartbeat_tasks() == []
    manager._listener_manager.announce_status.assert_not_called()
    assert other_tasks() == []


@pytest.mark.asyncio
async def test_legacy_stop_leaves_no_task_behind_without_heartbeat(legacy_fakes):
    pubnub = await legacy_pubnub()
    pubnub.subscribe().channels(['my_channel']).execute()
    await asyncio.sleep(0.01)

    await pubnub.stop()

    assert other_tasks() == []
    assert pubnub._subscription_manager._message_worker.done()


@pytest.mark.asyncio
async def test_legacy_stop_waits_for_the_leave_it_did_not_cancel(legacy_fakes):
    sent = []

    class SlowLeave(HangingRequest):
        async def future(self):
            await asyncio.sleep(0.05)
            sent.append('leave')
            return SimpleNamespace(status=SimpleNamespace(category='ack'))

    pubnub = await legacy_pubnub()
    manager = pubnub._subscription_manager
    pubnub.subscribe().channels(['my_channel']).execute()
    await asyncio.sleep(0.01)

    with patch('pubnub.pubnub_asyncio.Leave', SlowLeave):
        manager.adapt_unsubscribe_builder(UnsubscribeOperation(channels=['my_channel'], channel_groups=[]))
        assert len(manager._leave_tasks) == 1
        await pubnub.stop()

    assert sent == ['leave']
    assert manager._leave_tasks == set()
    assert other_tasks() == []


@pytest.mark.asyncio
async def test_legacy_stop_twice(legacy_fakes):
    pubnub = await legacy_pubnub(heartbeat=True)
    pubnub.subscribe().channels(['my_channel']).execute()
    await asyncio.sleep(0.05)

    await pubnub.stop()
    await pubnub.stop()

    assert other_tasks() == []


@pytest.mark.asyncio
async def test_periodic_callback_tracks_its_runs_until_they_finish():
    from pubnub.pubnub_asyncio import AsyncioPeriodicCallback
    release = asyncio.Event()

    async def callback():
        await release.wait()

    periodic = AsyncioPeriodicCallback(callback, 10, asyncio.get_running_loop())
    periodic.start()
    await asyncio.sleep(0.03)
    try:
        runs = periodic.pending_tasks()
        assert runs and not any(run.done() for run in runs)
        periodic.stop()
    finally:
        release.set()
    await asyncio.wait(runs)
    await asyncio.sleep(0)
    assert periodic.pending_tasks() == []


@pytest.mark.asyncio
async def test_legacy_stop_closes_the_session_only_after_every_task_ended(legacy_fakes):
    pubnub = await legacy_pubnub(heartbeat=True)
    manager = pubnub._subscription_manager
    pubnub.subscribe().channels(['my_channel']).execute()
    for _ in range(100):
        await asyncio.sleep(0.01)
        if HangingHeartbeat.started:
            break
    tracked = [t for t in (manager._subscribe_loop_task, manager._message_worker, *manager._heartbeat_tasks()) if t]
    assert len(tracked) >= 3
    done_at_close = []

    async def close_session():
        done_at_close.append([task.done() for task in tracked])

    pubnub._request_handler.close_session = close_session

    await pubnub.stop()

    assert done_at_close == [[True] * len(tracked)]


@pytest.mark.asyncio
async def test_legacy_manager_hands_over_every_task_it_started(legacy_fakes):
    pubnub = await legacy_pubnub(heartbeat=True)
    manager = pubnub._subscription_manager
    pubnub.subscribe().channels(['my_channel']).execute()
    for _ in range(100):
        await asyncio.sleep(0.01)
        if HangingHeartbeat.started:
            break

    class QuickLeave(HangingRequest):
        async def future(self):
            await asyncio.sleep(0.02)
            return SimpleNamespace(status=SimpleNamespace(category='ack'))

    # The patch stays active until the leave task has finished: it builds `Leave` when it runs, not when created.
    with patch('pubnub.pubnub_asyncio.Leave', QuickLeave):
        manager.adapt_unsubscribe_builder(UnsubscribeOperation(channels=['other'], channel_groups=[]))

        manager.stop()
        handed_over = manager.take_stopped_tasks()

        assert manager._message_worker in handed_over
        assert manager._subscribe_loop_task in handed_over
        assert manager._leave_tasks and set(manager._leave_tasks) <= set(handed_over)
        assert set(manager._heartbeat_tasks()) <= set(handed_over)
        await pubnub.stop()

    assert other_tasks() == []
