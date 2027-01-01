"""Heartbeats of the default asyncio client name every channel and group that is subscribed at the time.

Only the channels and groups of the first subscribe used to be in a heartbeat. The user was shown as gone from those
that were added later, although their messages still arrived, and unsubscribing from one of them could raise an error.
"""
import asyncio
from urllib.parse import unquote

import pytest
import pytest_asyncio

from pubnub.enums import PNOperationType, PNReconnectionPolicy, PNStatusCategory
from pubnub.event_engine.models import events
from pubnub.models.envelopes import AsyncioEnvelope
from pubnub.pubnub_asyncio import PubNubAsyncio
from pubnub.request_handlers.base import BaseRequestHandler
from tests.helper import pnconf_copy


class RecordingRequestHandler(BaseRequestHandler):
    """Records the channels and groups of each heartbeat and leave request, and sends nothing.

    A leave succeeds and a subscribe request stays open. `heartbeat_outcome` says what a heartbeat does.
    """

    _connector = None

    def __init__(self, pubnub):
        self.heartbeats = []
        self.leaves = []
        self.heartbeat_outcome = 'succeeds'

    async def close_session(self):
        pass

    async def async_request(self, options_func, cancellation_event):
        options = options_func()
        options.merge_params_in({})

        if options.operation_type == PNOperationType.PNHeartbeatOperation:
            self.heartbeats.append(self.channels_and_groups(options))
            if self.heartbeat_outcome == 'fails':
                raise options.create_exception(PNStatusCategory.PNNetworkIssuesCategory, None, None,
                                               ConnectionError('no network'))
            if self.heartbeat_outcome == 'stays open':
                await asyncio.Event().wait()
        elif options.operation_type == PNOperationType.PNUnsubscribeOperation:
            self.leaves.append(self.channels_and_groups(options))
        else:
            await asyncio.Event().wait()

        status = options.create_status(PNStatusCategory.PNAcknowledgmentCategory, {'status': 200}, None, None)
        return AsyncioEnvelope(result=options.create_response({'status': 200}), status=status)

    @staticmethod
    def channels_and_groups(options):
        """Both as they are in the request, such as ('a,b', 'g'). A request with only groups has ',' for channels."""
        return unquote(options.path.split('/')[-2]), unquote(options.params.get('channel-group', ''))


async def wait_until(condition):
    async def poll():
        while not condition():
            await asyncio.sleep(0.001)

    await asyncio.wait_for(poll(), timeout=5)


@pytest_asyncio.fixture
async def start_client():
    clients = []

    def start(heartbeat_interval=None):
        config = pnconf_copy()
        config.enable_subscribe = True
        if heartbeat_interval:
            config.set_presence_timeout_with_custom_interval(300, heartbeat_interval)
        clients.append(PubNubAsyncio(config, custom_request_handler=RecordingRequestHandler))
        return clients[-1]

    yield start
    for client in clients:
        await client.stop()


# What brings the heartbeat engine to each state in which it has channels and that an app can reach, and keeps it there:
# the outcome of the heartbeats, and the reconnection policy.
ENGINE_STATES = {
    'HeartbeatingState': ('stays open', PNReconnectionPolicy.EXPONENTIAL),
    'HeartbeatCooldownState': ('succeeds', PNReconnectionPolicy.EXPONENTIAL),
    'HeartbeatReconnectingState': ('fails', PNReconnectionPolicy.EXPONENTIAL),
    'HeartbeatFailedState': ('fails', PNReconnectionPolicy.NONE),
}


def start_client_for_state(start_client, state):
    pubnub = start_client(heartbeat_interval=100)
    pubnub._request_handler.heartbeat_outcome, pubnub.config.reconnect_policy = ENGINE_STATES[state]
    return pubnub


async def wait_for_state(pubnub, state):
    engine = pubnub._subscription_manager.presence_engine
    await wait_until(lambda: pubnub._request_handler.heartbeats and engine.get_state_name() == state)


async def next_heartbeat(pubnub):
    heartbeats = pubnub._request_handler.heartbeats
    heartbeats.clear()
    await wait_until(lambda: heartbeats)
    return heartbeats[0]


@pytest.mark.asyncio
async def test_each_heartbeat_names_the_channels_and_groups_that_were_added_later(start_client):
    pubnub = start_client(heartbeat_interval=0.01)
    requests = pubnub._request_handler
    pubnub.subscribe().channels('a').execute()
    await wait_until(lambda: requests.heartbeats)
    assert set(requests.heartbeats) == {('a', '')}

    pubnub.subscribe().channels('b').channel_groups('g').execute()
    requests.heartbeats.clear()
    await wait_until(lambda: len(requests.heartbeats) >= 3)

    assert set(requests.heartbeats) == {('a,b', 'g')}


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ENGINE_STATES)
async def test_subscribing_adds_to_the_next_heartbeat_in_every_state(start_client, state):
    pubnub = start_client_for_state(start_client, state)
    pubnub.subscribe().channels('a').execute()
    await wait_for_state(pubnub, state)

    pubnub.subscribe().channels('b').channel_groups('g').execute()

    assert await next_heartbeat(pubnub) == ('a,b', 'g')


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ENGINE_STATES)
async def test_unsubscribing_from_what_was_added_later_sends_its_leave_in_every_state(start_client, state):
    pubnub = start_client_for_state(start_client, state)
    pubnub.subscribe().channels('a').execute()
    pubnub.subscribe().channels('b').channel_groups('g').execute()
    await wait_for_state(pubnub, state)

    pubnub.unsubscribe().channels('b').channel_groups('g').execute()

    assert await next_heartbeat(pubnub) == ('a', '')
    assert pubnub._request_handler.leaves == [('b', 'g')]


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ENGINE_STATES)
async def test_unsubscribing_from_what_was_added_while_heartbeats_were_off_sends_its_leave(start_client, state):
    pubnub = start_client_for_state(start_client, state)
    pubnub.subscribe().channels('a').execute()
    await wait_for_state(pubnub, state)
    pubnub.config.heartbeat_interval = 0
    pubnub.subscribe().channels('b').channel_groups('g').execute()
    pubnub.config.heartbeat_interval = 100

    pubnub.unsubscribe().channels('b').channel_groups('g').execute()

    assert await next_heartbeat(pubnub) == ('a', '')
    assert pubnub._request_handler.leaves == [('b', 'g')]


@pytest.mark.asyncio
async def test_an_idle_engine_sends_the_leave_of_what_was_added_while_heartbeats_were_off(start_client):
    pubnub = start_client(heartbeat_interval=100)
    pubnub.subscribe().channels('a').execute()
    await wait_for_state(pubnub, 'HeartbeatCooldownState')
    pubnub.config.heartbeat_interval = 0
    pubnub.subscribe().channels('b').channel_groups('g').execute()
    pubnub.config.heartbeat_interval = 100

    pubnub.unsubscribe().channels('a').execute()
    pubnub.unsubscribe().channels('b').channel_groups('g').execute()
    await wait_until(lambda: len(pubnub._request_handler.leaves) == 2)

    assert pubnub._request_handler.leaves == [('a', ''), ('b', 'g')]
    assert pubnub._subscription_manager.presence_engine.get_state_name() == 'HeartbeatInactiveState'


@pytest.mark.asyncio
async def test_an_idle_engine_sends_no_leave_when_leave_events_are_suppressed(start_client):
    pubnub = start_client()
    pubnub.config.suppress_leave_events = True
    pubnub.subscribe().channels('a').execute()
    pubnub.config.heartbeat_interval = 100

    pubnub.unsubscribe().channels('a').execute()
    await asyncio.sleep(0.01)

    assert pubnub._request_handler.leaves == []


@pytest.mark.asyncio
async def test_a_stopped_engine_keeps_up_with_what_is_subscribed(start_client):
    pubnub = start_client(heartbeat_interval=100)
    engine = pubnub._subscription_manager.presence_engine
    pubnub.subscribe().channels('a').execute()
    await wait_for_state(pubnub, 'HeartbeatCooldownState')
    # Nothing in the SDK stops and resumes the engine yet, so the test does. The event lacks the `suppress_leave` that
    # its handlers read, so it is set here.
    disconnect = events.HeartbeatDisconnectEvent(channels=['a'], groups=[])
    disconnect.suppress_leave = True
    engine.trigger(disconnect)
    assert engine.get_state_name() == 'HeartbeatStoppedState'

    pubnub.subscribe().channels(['b', 'c']).channel_groups(['g', 'h']).execute()
    # The engine is not told of what is subscribed while the interval is 0.
    pubnub.config.heartbeat_interval = 0
    pubnub.subscribe().channels('d').channel_groups('i').execute()
    pubnub.config.heartbeat_interval = 100
    pubnub.unsubscribe().channels(['b', 'd']).channel_groups(['g', 'i']).execute()
    engine.trigger(events.HeartbeatReconnectEvent())

    assert await next_heartbeat(pubnub) == ('a,c', 'h')


@pytest.mark.asyncio
async def test_subscribing_after_unsubscribing_from_everything_starts_heartbeats_again(start_client):
    pubnub = start_client(heartbeat_interval=0.01)
    requests = pubnub._request_handler
    pubnub.subscribe().channels('a').channel_groups('g').execute()
    await wait_until(lambda: requests.heartbeats)
    pubnub.unsubscribe().channels('a').channel_groups('g').execute()
    requests.heartbeats.clear()

    pubnub.subscribe().channels('c').channel_groups('h').execute()
    await wait_until(lambda: len(requests.heartbeats) >= 3)

    assert set(requests.heartbeats) == {('c', 'h')}


@pytest.mark.asyncio
@pytest.mark.parametrize('policy, retries', [(PNReconnectionPolicy.NONE, None), (PNReconnectionPolicy.EXPONENTIAL, 0)])
async def test_heartbeats_go_on_without_retries_when_everything_is_replaced_at_once(start_client, policy, retries):
    pubnub = start_client(heartbeat_interval=0.01)
    pubnub.config.reconnect_policy = policy
    pubnub.config.maximum_reconnection_retries = retries
    requests = pubnub._request_handler
    pubnub.subscribe().channels('a').execute()
    await wait_for_state(pubnub, 'HeartbeatCooldownState')
    requests.heartbeats.clear()

    pubnub.unsubscribe().channels('a').execute()
    pubnub.subscribe().channels('c').execute()
    await wait_until(lambda: len(requests.heartbeats) >= 3)

    assert set(requests.heartbeats) == {('c', '')}


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ENGINE_STATES)
async def test_unsubscribing_from_everything_ends_the_heartbeats_in_every_state(start_client, state):
    pubnub = start_client_for_state(start_client, state)
    pubnub.subscribe().channels('a').channel_groups('g').execute()
    await wait_for_state(pubnub, state)

    pubnub.unsubscribe().channels('a').execute()
    assert await next_heartbeat(pubnub) == (',', 'g')
    await wait_for_state(pubnub, state)
    pubnub.unsubscribe().channel_groups('g').execute()

    assert pubnub._subscription_manager.presence_engine.get_state_name() == 'HeartbeatInactiveState'
    await wait_until(lambda: len(pubnub._request_handler.leaves) == 2)
    assert pubnub._request_handler.leaves == [('a', ''), (',', 'g')]


@pytest.mark.asyncio
async def test_a_channel_that_is_subscribed_twice_is_in_a_heartbeat_once(start_client):
    pubnub = start_client(heartbeat_interval=100)
    pubnub.subscribe().channels('a').execute()
    await wait_for_state(pubnub, 'HeartbeatCooldownState')

    pubnub.subscribe().channels(['a', 'b']).execute()

    assert await next_heartbeat(pubnub) == ('a,b', '')


@pytest.mark.asyncio
async def test_presence_channels_that_are_added_later_stay_out_of_heartbeats_and_leaves(start_client):
    pubnub = start_client(heartbeat_interval=100)
    pubnub.subscribe().channels('a').execute()
    await wait_for_state(pubnub, 'HeartbeatCooldownState')

    pubnub.subscribe().channels('b').channel_groups('g').with_presence().execute()
    assert await next_heartbeat(pubnub) == ('a,b', 'g')

    pubnub.unsubscribe().channels('b').channel_groups('g').execute()
    assert await next_heartbeat(pubnub) == ('a', '')
    assert pubnub._request_handler.leaves == [('b', 'g')]


@pytest.mark.asyncio
async def test_without_a_heartbeat_interval_only_the_leave_is_sent(start_client):
    pubnub = start_client()
    pubnub.subscribe().channels('a').execute()
    pubnub.subscribe().channels('b').channel_groups('g').execute()

    pubnub.unsubscribe().channels('b').channel_groups('g').execute()
    await wait_until(lambda: pubnub._request_handler.leaves)

    assert pubnub._request_handler.leaves == [('b', 'g')]
    assert pubnub._request_handler.heartbeats == []
