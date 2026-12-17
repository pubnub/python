import asyncio
from unittest.mock import MagicMock, patch

import pytest

from pubnub.enums import PNReconnectionPolicy, PNStatusCategory
from pubnub.pnconfiguration import PNConfiguration
from pubnub.pubnub_asyncio import AsyncioReconnectionManager, PubNubAsyncio


def make_pubnub():
    config = PNConfiguration()
    config.subscribe_key = 'demo'
    config.publish_key = 'demo'
    config.user_id = 'reconnect-test'
    config.reconnect_policy = PNReconnectionPolicy.EXPONENTIAL
    return PubNubAsyncio(config)


@pytest.mark.asyncio
async def test_failed_time_poll_is_not_treated_as_network_back():
    """The real request_future returns (not raises) a failed request, so a failed poll must not reconnect."""
    pubnub = make_pubnub()
    pubnub._subscription_manager = MagicMock()
    manager = AsyncioReconnectionManager(pubnub)
    manager._callback = MagicMock()

    async def network_down(*args, **kwargs):
        raise asyncio.TimeoutError()

    async def no_sleep(_):
        return None

    try:
        with patch.object(pubnub._request_handler, 'async_request', side_effect=network_down), \
                patch('pubnub.pubnub_asyncio.asyncio.sleep', no_sleep):
            await asyncio.wait_for(manager._register_heartbeat_timer(), timeout=5)
    finally:
        await pubnub.stop()

    # network stayed down: no reconnect, back-off grew, retry limit reached and disconnect announced
    manager._callback.on_reconnect.assert_not_called()
    assert manager._connection_errors > 1
    announced = pubnub._subscription_manager._listener_manager.announce_status.call_args.args[0]
    assert announced.category == PNStatusCategory.PNDisconnectedCategory


@pytest.mark.asyncio
async def test_successful_time_poll_reconnects():
    pubnub = make_pubnub()
    pubnub._subscription_manager = MagicMock()
    manager = AsyncioReconnectionManager(pubnub)
    manager._callback = MagicMock()
    manager._connection_errors = 3

    async def no_sleep(_):
        return None

    envelope = MagicMock()
    envelope.is_error.return_value = False
    envelope.status.is_error.return_value = False

    async def future():
        return envelope

    time_call = MagicMock()
    time_call.future = future

    try:
        with patch.object(pubnub, 'time', return_value=time_call), \
                patch('pubnub.pubnub_asyncio.asyncio.sleep', no_sleep):
            await asyncio.wait_for(manager._register_heartbeat_timer(), timeout=5)
    finally:
        await pubnub.stop()

    manager._callback.on_reconnect.assert_called_once()
    assert manager._connection_errors == 0


@pytest.mark.asyncio
async def test_cancelled_time_poll_ends_task_without_reconnect_or_failure():
    pubnub = make_pubnub()
    pubnub._subscription_manager = MagicMock()
    manager = AsyncioReconnectionManager(pubnub)
    manager._callback = MagicMock()

    async def no_sleep(_):
        return None

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError()

    try:
        with patch.object(pubnub._request_handler, 'async_request', side_effect=cancelled), \
                patch('pubnub.pubnub_asyncio.asyncio.sleep', no_sleep):
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(manager._register_heartbeat_timer(), timeout=5)
    finally:
        await pubnub.stop()

    manager._callback.on_reconnect.assert_not_called()
    assert manager._connection_errors == 0
    pubnub._subscription_manager._listener_manager.announce_status.assert_not_called()


@pytest.mark.asyncio
async def test_reconnection_waits_back_off_until_retry_limit():
    pubnub = make_pubnub()
    pubnub._subscription_manager = MagicMock()
    manager = AsyncioReconnectionManager(pubnub)
    manager._callback = MagicMock()
    sleeps = []

    async def record_sleep(delay):
        sleeps.append(delay)

    async def network_down(*args, **kwargs):
        raise asyncio.TimeoutError()

    try:
        with patch.object(pubnub._request_handler, 'async_request', side_effect=network_down), \
                patch('pubnub.pubnub_asyncio.asyncio.sleep', record_sleep):
            await asyncio.wait_for(manager._register_heartbeat_timer(), timeout=5)
    finally:
        await pubnub.stop()

    # 2, 4, 8, ... 128 s plus up to 1 s jitter, then give up after 7 failed checks
    assert [int(delay) for delay in sleeps] == [2, 4, 8, 16, 32, 64, 128]
    assert all(0 <= delay - int(delay) < 1 for delay in sleeps)
    manager._callback.on_reconnect.assert_not_called()
    pubnub._subscription_manager._listener_manager.announce_status.assert_called_once()
