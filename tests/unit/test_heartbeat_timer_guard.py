from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from pubnub.pnconfiguration import PNConfiguration
from pubnub.pubnub import NativeSubscriptionManager
from pubnub.pubnub_asyncio import AsyncioSubscriptionManager

CASES = [
    pytest.param(False, 10, False, id='flag-off'),
    pytest.param(True, 0, False, id='zero-interval'),
    pytest.param(True, -1, False, id='negative-interval'),
    pytest.param(False, 0, False, id='flag-off-zero-interval'),
    pytest.param(True, 10, True, id='flag-on-valid-interval'),
]


def make_config(enabled, interval):
    config = PNConfiguration()
    config.enable_presence_heartbeat = enabled
    config.heartbeat_interval = interval
    # heartbeat_interval assignment enables heartbeats for a positive interval; restore the case under test
    config.enable_presence_heartbeat = enabled
    return config


def make_manager(cls, config):
    manager = cls.__new__(cls)
    manager._pubnub = SimpleNamespace(config=config, event_loop=MagicMock())
    manager._should_stop = False
    manager._stop_heartbeat_timer = MagicMock()
    manager._perform_heartbeat_loop = MagicMock()
    manager._heartbeat_periodic_callback = None
    manager._heartbeat_run_tasks = set()
    return manager


@pytest.mark.parametrize('enabled, interval, starts', CASES)
def test_sync_register_heartbeat_timer(enabled, interval, starts):
    manager = make_manager(NativeSubscriptionManager, make_config(enabled, interval))

    with patch('pubnub.pubnub.NativePeriodicCallback') as periodic:
        manager._register_heartbeat_timer()

    manager._stop_heartbeat_timer.assert_called_once()
    assert periodic.called is starts
    assert manager._perform_heartbeat_loop.called is starts
    if starts:
        periodic.return_value.start.assert_called_once()
        assert periodic.call_args.args[1] == interval


@pytest.mark.parametrize('enabled, interval, starts', CASES)
def test_asyncio_register_heartbeat_timer(enabled, interval, starts):
    manager = make_manager(AsyncioSubscriptionManager, make_config(enabled, interval))

    with patch('pubnub.pubnub_asyncio.AsyncioPeriodicCallback') as periodic:
        manager._register_heartbeat_timer()

    manager._stop_heartbeat_timer.assert_called_once()
    assert periodic.called is starts
    if starts:
        periodic.return_value.start.assert_called_once()
        assert periodic.call_args.args[1] == interval * 1000


def test_sync_reconnect_registers_timer_through_the_guard():
    manager = make_manager(NativeSubscriptionManager, make_config(False, 10))
    manager._start_subscribe_loop = MagicMock()

    with patch('pubnub.pubnub.NativePeriodicCallback') as periodic:
        manager.reconnect()

    manager._start_subscribe_loop.assert_called_once()
    assert not periodic.called


def test_sync_register_stops_previous_timer_when_disabled():
    manager = make_manager(NativeSubscriptionManager, make_config(False, 10))

    with patch('pubnub.pubnub.NativePeriodicCallback'):
        manager._register_heartbeat_timer()

    manager._stop_heartbeat_timer.assert_called_once()
