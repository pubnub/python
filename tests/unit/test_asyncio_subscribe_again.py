"""Subscribing again to what is already subscribed leaves the long poll of the default `PubNubAsyncio` client alone.

A connected client used to cancel its long poll and send the same request again. The tests run the real engine and the
real request handler against a server on the loopback address that answers as each test says.
"""
import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from pubnub.callbacks import SubscribeCallback
from pubnub.enums import PNOperationType, PNReconnectionPolicy, PNStatusCategory
from pubnub.event_engine import effects
from pubnub.pubnub_asyncio import PubNubAsyncio
from tests.helper import pnconf_copy

CONNECTED = PNStatusCategory.PNConnectedCategory
SUBSCRIPTION_CHANGED = PNStatusCategory.PNSubscriptionChangedCategory


class Server:
    """Answers a subscribe from timetoken 0 at once, and holds every other one until `deliver` is called.

    `answers` has the HTTP status for the first subscribes, in order, HANG for one that is held, or NO_CURSOR for a
    200 that does not say where to go on.
    """

    HANG = 'hang'
    NO_CURSOR = 'no cursor'

    def __init__(self, answers):
        self.answers = list(answers)
        self.subscribes = []
        self.heartbeats = []
        self.leaves = []
        self.held = []

    async def serve(self, reader, writer):
        try:
            while request_line := await reader.readline():
                while (await reader.readline()).strip():
                    pass
                status, answer = await self.answer(request_line.decode().split(' ')[1])
                body = json.dumps(answer).encode()
                writer.write(f'HTTP/1.1 {status} Any\r\nContent-Length: {len(body)}\r\n\r\n'.encode() + body)
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    async def answer(self, target):
        url = urlsplit(target)
        query = parse_qs(url.query)
        names = {
            'channels': set(unquote(url.path.split('/')[-2]).split(',')) - {''},
            'groups': set(query.get('channel-group', [''])[0].split(',')) - {''},
        }
        if url.path.endswith('/heartbeat'):
            self.heartbeats.append(names)
        elif url.path.endswith('/leave'):
            self.leaves.append(names)
        elif url.path.startswith('/v2/subscribe/'):
            return await self.answer_subscribe({**names, 'timetoken': query.get('tt', ['0'])[0]})
        return 200, {'status': 200}

    async def answer_subscribe(self, request):
        self.subscribes.append(request)
        from_now = request['timetoken'] == '0'
        status = self.answers.pop(0) if self.answers else 200 if from_now else self.HANG
        if status == self.HANG:
            self.held.append(asyncio.get_running_loop().create_future())
            return 200, self.messages_body([await self.held[-1]])
        if status == self.NO_CURSOR:
            return 200, {}
        return status, self.messages_body([])

    def messages_body(self, messages):
        return {'t': {'t': str(100 + len(self.subscribes)), 'r': 1}, 'm': messages}

    def has_long_poll(self):
        return bool(self.held) and not self.held[-1].done()

    def deliver(self, text, channel='my_channel'):
        """Answers the newest long poll with a message."""
        self.held[-1].set_result({'a': '1', 'f': 0, 'i': 'someone', 'k': 'sub', 'c': channel, 'b': channel, 'd': text,
                                  'p': {'t': '100', 'r': 1}})

    def close(self):
        for held in self.held:
            held.cancel()


class Listener(SubscribeCallback):
    def __init__(self):
        self.statuses = []
        self.messages = []

    def status(self, pubnub, status):
        self.statuses.append(status.category)

    def message(self, pubnub, message):
        self.messages.append(message.message)

    def presence(self, pubnub, presence):
        pass


class RaisingListener(Listener):
    """Raises once, when it is told of a status of this category or of a message."""

    def __init__(self, raises_on):
        super().__init__()
        self.raises_on = raises_on

    def raise_once(self, event):
        if event == self.raises_on:
            self.raises_on = None
            raise ValueError('a mistake in the app')

    def status(self, pubnub, status):
        self.raise_once(status.category)

    def message(self, pubnub, message):
        self.raise_once('message')


class Client:
    def __init__(self, pubnub, server):
        self.pubnub = pubnub
        self.server = server
        self.listener = Listener()
        pubnub.add_listener(self.listener)

    def subscribe(self, channels=(), groups=(), presence=False, timetoken=0):
        builder = self.pubnub.subscribe().channels(list(channels)).channel_groups(list(groups))
        if presence:
            builder.with_presence()
        builder.with_timetoken(timetoken).execute()

    async def has_subscribed(self, *calls):
        """Subscribes with each of `calls` in turn, and waits for the long poll that follows."""
        for count, call in enumerate(calls, start=2):  # the first one sends two: from timetoken 0, and the long poll
            self.subscribe(**call)
            await self.has_sent(subscribes=count)

    async def has_received(self, messages):
        for _ in range(200):
            if self.listener.messages == messages:
                break
            await asyncio.sleep(0.01)
        assert self.listener.messages == messages

    async def has_sent(self, subscribes):
        """Waits until this many subscribes were sent, and sees that no more follow."""
        for _ in range(200):
            if len(self.server.subscribes) >= subscribes:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        assert len(self.server.subscribes) == subscribes, self.server.subscribes


@asynccontextmanager
async def client_of(answers=(), **settings):
    server = Server(answers)
    listening = await asyncio.start_server(server.serve, '127.0.0.1', 0)
    config = pnconf_copy()
    config.enable_subscribe = True
    config.ssl = False
    config.origin = '127.0.0.1:%d' % listening.sockets[0].getsockname()[1]
    for name, value in settings.items():
        setattr(config, name, value)
    client = Client(PubNubAsyncio(config), server)
    try:
        yield client
    finally:
        await client.pubnub.stop()
        server.close()
        listening.close()
        await listening.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize('before, again', [
    pytest.param([{'channels': ['a']}], {'channels': ['a']}, id='channel'),
    pytest.param([{'groups': ['g']}], {'groups': ['g']}, id='group'),
    pytest.param([{'channels': ['a'], 'presence': True}], {'channels': ['a'], 'presence': True}, id='presence'),
    pytest.param([{'groups': ['g'], 'presence': True}], {'groups': ['g'], 'presence': True}, id='group presence'),
    pytest.param([{'channels': ['a'], 'presence': True}], {'channels': ['a']}, id='without its presence'),
    pytest.param([{'channels': ['a', 'b'], 'groups': ['g']}], {'channels': ['b']}, id='one of several'),
    pytest.param([{'channels': ['a'], 'presence': True}, {'channels': ['b']}], {'channels': ['b']},
                 id='beside a channel with presence'),
])
async def test_subscribing_to_nothing_new_leaves_the_long_poll_alone(before, again):
    async with client_of() as client:
        await client.has_subscribed(*before)
        sent = len(client.server.subscribes)
        client.listener.statuses.clear()

        client.subscribe(**again)

        await client.has_sent(subscribes=sent)
        assert client.listener.statuses == [SUBSCRIPTION_CHANGED]
        client.server.deliver('on the same long poll')
        await client.has_received(['on the same long poll'])


@pytest.mark.asyncio
@pytest.mark.parametrize('before, again, channels, groups', [
    pytest.param({'channels': ['a']}, {'channels': ['b']}, {'a', 'b'}, set(), id='channel'),
    pytest.param({'groups': ['g']}, {'groups': ['h']}, set(), {'g', 'h'}, id='group'),
    pytest.param({'channels': ['a']}, {'channels': ['a'], 'presence': True}, {'a', 'a-pnpres'}, set(), id='presence'),
    pytest.param({'groups': ['g']}, {'groups': ['g'], 'presence': True}, set(), {'g', 'g-pnpres'},
                 id='group presence'),
    pytest.param({'channels': ['a']}, {'channels': ['a', 'b']}, {'a', 'b'}, set(), id='part of several'),
    pytest.param({'channels': ['a']}, {'groups': ['a']}, {'a'}, {'a'}, id='group named as the channel'),
])
async def test_subscribing_to_something_new_replaces_the_long_poll(before, again, channels, groups):
    async with client_of() as client:
        await client.has_subscribed(before)

        client.subscribe(**again)

        await client.has_sent(subscribes=3)
        assert client.server.subscribes[-1] == {'channels': channels, 'groups': groups, 'timetoken': '101'}
        assert client.listener.statuses == [CONNECTED, SUBSCRIPTION_CHANGED]


@pytest.mark.asyncio
async def test_a_timetoken_replaces_the_long_poll():
    async with client_of() as client:
        await client.has_subscribed({'channels': ['a']})

        client.subscribe(['a'], timetoken=50)

        await client.has_sent(subscribes=3)
        assert client.server.subscribes[-1] == {'channels': {'a'}, 'groups': set(), 'timetoken': '50'}


def subscription_to(client, *channels):
    """A subscription object for one channel or a set for several, and the list that gets its messages."""
    parts = [client.pubnub.channel(channel).subscription() for channel in channels]
    subscription = parts[0] if len(parts) == 1 else client.pubnub.subscription_set(parts)
    messages = []
    subscription.on_message = lambda message: messages.append(message.message)
    return subscription, messages


@pytest.mark.asyncio
@pytest.mark.parametrize('channels', [['a'], ['a', 'b']], ids=['object', 'set'])
async def test_a_second_subscription_object_shares_the_long_poll(channels):
    async with client_of() as client:
        first, to_first = subscription_to(client, *channels)
        second, to_second = subscription_to(client, *channels)
        first.subscribe()
        await client.has_sent(subscribes=2)

        second.subscribe()
        await client.has_sent(subscribes=2)
        client.server.deliver('to both', channel='a')
        await client.has_received(['to both'])
        assert (to_first, to_second) == (['to both'], ['to both'])

        first.unsubscribe()
        await client.has_sent(subscribes=3)  # the third is the long poll after the message
        assert client.server.leaves == []
        client.server.deliver('to the second', channel='a')
        await client.has_received(['to both', 'to the second'])
        assert (to_first, to_second) == (['to both'], ['to both', 'to the second'])

        second.unsubscribe()
        await client.has_sent(subscribes=4)
        assert client.server.leaves == [{'channels': set(channels), 'groups': set()}]


@pytest.mark.asyncio
async def test_subscribing_again_from_a_message_listener_sends_one_long_poll():
    async with client_of() as client:
        first, _ = subscription_to(client, 'a')
        first.on_message = lambda message: client.subscribe(['a'])
        first.subscribe()
        await client.has_sent(subscribes=2)

        client.server.deliver('subscribe again', channel='a')

        await client.has_sent(subscribes=3)
        client.server.deliver('the next one', channel='b')
        await client.has_received(['subscribe again', 'the next one'])


@pytest.mark.asyncio
async def test_subscribing_again_sends_a_heartbeat_at_once_when_heartbeats_are_on():
    async with client_of(heartbeat_interval=100) as client:
        await client.has_subscribed({'channels': ['a']})
        assert len(client.server.heartbeats) == 1

        client.subscribe(['a'])

        await client.has_sent(subscribes=2)
        assert client.server.heartbeats == [{'channels': {'a'}, 'groups': set()}] * 2


@pytest.mark.asyncio
async def test_subscribing_again_during_the_first_request_sends_it_again():
    async with client_of([Server.HANG]) as client:
        client.subscribe(['a'])
        await client.has_sent(subscribes=1)

        client.subscribe(['a'])

        await client.has_sent(subscribes=3)
        assert [request['timetoken'] for request in client.server.subscribes] == ['0', '0', '102']


@pytest.mark.asyncio
@pytest.mark.parametrize('answers', [[500], [200, 500]], ids=['first request', 'long poll'])
async def test_subscribing_again_while_a_retry_waits_sends_a_request(answers):
    with patch.object(effects, 'reconnection_delay', side_effect=[60, 0]):
        async with client_of(answers) as client:
            client.subscribe(['a'])
            await client.has_sent(subscribes=len(answers))

            client.subscribe(['a'])

            await client.has_sent(subscribes=len(answers) + 2)


@pytest.mark.asyncio
@pytest.mark.parametrize('answers', [[500], [200, 500]], ids=['first request', 'long poll'])
async def test_subscribing_again_after_the_connection_has_failed_for_good_sends_a_request(answers):
    async with client_of(answers, reconnect_policy=PNReconnectionPolicy.NONE) as client:
        client.subscribe(['a'])
        await client.has_sent(subscribes=len(answers))

        client.subscribe(['a'])

        await client.has_sent(subscribes=len(answers) + 2)


@pytest.mark.asyncio
@pytest.mark.parametrize('raises_on', [CONNECTED, 'message'], ids=['status', 'message'])
async def test_subscribing_again_after_a_listener_has_raised_brings_messages_back(raises_on):
    async with client_of() as client:
        client.pubnub.add_listener(RaisingListener(raises_on))
        client.subscribe(['a'])
        await asyncio.sleep(0.1)
        if raises_on == 'message':
            client.server.deliver('the listener raises')
            await asyncio.sleep(0.1)
        client.listener.messages.clear()

        client.subscribe(['a'])
        await asyncio.sleep(0.1)

        assert client.server.has_long_poll(), client.server.subscribes
        client.server.deliver('back again')
        await client.has_received(['back again'])


@pytest.mark.asyncio
async def test_subscribing_again_after_an_answer_without_a_cursor_sends_a_request():
    async with client_of([200, Server.NO_CURSOR]) as client:
        await client.has_subscribed({'channels': ['a']})

        client.subscribe(['a'])

        await client.has_sent(subscribes=3)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['channels', 'groups'])
async def test_subscribing_again_drops_what_was_left_while_a_retry_waited(kind):
    with patch.object(effects, 'reconnection_delay', return_value=0.3):
        async with client_of([200, 500, 200]) as client:
            client.subscribe(**{kind: ['a', 'b']})
            await client.has_sent(subscribes=2)
            client.pubnub.unsubscribe_all()
            await client.has_sent(subscribes=4)  # the retry and the long poll after it, which still ask for both

            client.subscribe(**{kind: ['a']})

            await client.has_sent(subscribes=5)
            assert client.server.subscribes[-1][kind] == {'a'}


@pytest.mark.asyncio
async def test_the_status_names_what_is_subscribed():
    async with client_of() as client:
        statuses = []
        client.listener.status = lambda pubnub, status: statuses.append(status)
        await client.has_subscribed({'channels': ['a', 'b'], 'groups': ['g']})

        client.subscribe(['a'])

        assert statuses[-1].category == SUBSCRIPTION_CHANGED
        assert statuses[-1].operation == PNOperationType.PNSubscribeOperation
        assert set(statuses[-1].affected_channels) == {'a', 'b'}
        assert statuses[-1].affected_groups == ['g']


@pytest.mark.asyncio
async def test_subscribing_again_after_stop_reports_nothing():
    async with client_of() as client:
        await client.has_subscribed({'channels': ['a']})
        await client.pubnub.stop()

        client.subscribe(['a'])

        assert client.listener.statuses == [CONNECTED]
