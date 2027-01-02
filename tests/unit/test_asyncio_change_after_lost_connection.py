"""A change of the channels after a lost connection connects the default `PubNubAsyncio` client again, without a gap.

Once the client has given up, adding or removing a channel is what makes it connect again. It used to start from a new
timetoken, so messages published since the loss were skipped, and it never reported that it was connected again. The
tests run the real engine and the real request handler against a server on the loopback address that keeps messages.
"""
import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from pubnub.callbacks import SubscribeCallback
from pubnub.enums import PNReconnectionPolicy, PNStatusCategory
from pubnub.event_engine import effects
from pubnub.pubnub_asyncio import PubNubAsyncio
from tests.helper import copy_and_update, pnconf_copy

ACKNOWLEDGMENT = PNStatusCategory.PNAcknowledgmentCategory
CONNECTED = PNStatusCategory.PNConnectedCategory
CONNECTION_ERROR = PNStatusCategory.PNConnectionErrorCategory
DISCONNECTED = PNStatusCategory.PNDisconnectedCategory
SUBSCRIPTION_CHANGED = PNStatusCategory.PNSubscriptionChangedCategory
UNEXPECTED_DISCONNECT = PNStatusCategory.PNUnexpectedDisconnectCategory


class Server:
    """Keeps what is published, and gives it to a subscribe that starts from an earlier timetoken.

    A subscribe from timetoken 0 gets the present timetoken and no messages. One that has nothing to get yet is held.
    While the server is down, it answers every subscribe with 500, also those that it holds.
    """

    def __init__(self):
        self.down = False
        self.timetoken = 100
        self.published = []
        self.subscribes = []
        self.changed = asyncio.Condition()

    async def publish(self, channel, text):
        async with self.changed:
            self.timetoken += 1
            self.published.append({'a': '1', 'f': 0, 'i': 'someone', 'k': 'sub', 'c': channel, 'd': text,
                                   'p': {'t': str(self.timetoken), 'r': 1}})
            self.changed.notify_all()

    async def set_down(self, down):
        async with self.changed:
            self.down = down
            self.changed.notify_all()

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
        if not url.path.startswith('/v2/subscribe/'):
            return 200, {'status': 200}
        channels = set(unquote(url.path.split('/')[-2]).split(','))
        start = int(parse_qs(url.query).get('tt', ['0'])[0])
        self.subscribes.append(channels)

        def messages():
            return [message for message in self.published
                    if start and message['c'] in channels and int(message['p']['t']) > start]

        async with self.changed:
            await self.changed.wait_for(lambda: self.down or not start or messages())
            if self.down:
                return 500, {'status': 500, 'error': True, 'message': 'Any'}
            return 200, {'t': {'t': str(self.timetoken), 'r': 1}, 'm': messages()}


class Listener(SubscribeCallback):
    def __init__(self):
        self.statuses = []
        self.messages = []

    def status(self, pubnub, status):
        if status.category != ACKNOWLEDGMENT:  # the answer to a leave, which can come before or after the others
            self.statuses.append(status.category)

    def message(self, pubnub, message):
        self.messages.append(message.message)

    def presence(self, pubnub, presence):
        pass


class Client:
    def __init__(self, pubnub, server):
        self.pubnub = pubnub
        self.server = server
        self.listener = Listener()
        pubnub.add_listener(self.listener)

    def subscribe(self, *channels, timetoken=0):
        self.pubnub.subscribe().channels(list(channels)).with_timetoken(timetoken).execute()

    def unsubscribe(self, *channels):
        self.pubnub.unsubscribe().channels(list(channels)).execute()

    async def has_connected(self):
        """Connects to the channels a and b, and receives a message."""
        self.subscribe('a', 'b')
        await self.reports([CONNECTED])
        await self.server.publish('a', 'before')
        await self.receives(['before'])

    async def has_lost_its_connection(self, retries=0):
        """Connects, and loses the connection for good."""
        await self.has_connected()
        await self.server.set_down(True)
        await self.reports([CONNECTED, UNEXPECTED_DISCONNECT] + retries * [UNEXPECTED_DISCONNECT])
        self.server.subscribes.clear()

    async def reports(self, statuses):
        await settles_at(lambda: self.listener.statuses, statuses)

    async def receives(self, messages):
        await settles_at(lambda: self.listener.messages, messages)


async def settles_at(read, expected):
    """Waits until `read` gives what is expected, and sees that it stays so."""
    for _ in range(200):
        if read() == expected:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert read() == expected


@asynccontextmanager
async def client_of(**settings):
    server = Server()
    listening = await asyncio.start_server(server.serve, '127.0.0.1', 0)
    origin = '127.0.0.1:%d' % listening.sockets[0].getsockname()[1]
    config = copy_and_update(pnconf_copy(), **{'enable_subscribe': True, 'ssl': False, 'origin': origin,
                                               'reconnect_policy': PNReconnectionPolicy.NONE, **settings})
    client = Client(PubNubAsyncio(config), server)
    try:
        yield client
    finally:
        await client.pubnub.stop()
        await server.set_down(True)  # answers what is still held
        listening.close()
        await listening.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize('change, channels', [
    pytest.param(lambda client: client.subscribe('c'), {'a', 'b', 'c'}, id='adding'),
    pytest.param(lambda client: client.unsubscribe('b'), {'a'}, id='removing'),
    pytest.param(lambda client: client.subscribe('a'), {'a', 'b'}, id='subscribing again'),
])
async def test_change_connects_again_and_delivers_what_was_missed(change, channels):
    async with client_of() as client:
        await client.has_lost_its_connection()
        await client.server.set_down(False)
        await client.server.publish('a', 'missed')

        change(client)

        await client.receives(['before', 'missed'])
        await client.reports([CONNECTED, UNEXPECTED_DISCONNECT, CONNECTED])
        assert all(asked_for == channels for asked_for in client.server.subscribes)


@pytest.mark.asyncio
async def test_second_change_before_it_is_connected_again_loses_nothing():
    async with client_of() as client:
        await client.has_lost_its_connection()
        await client.server.set_down(False)
        await client.server.publish('a', 'missed')

        client.subscribe('c')
        client.subscribe('d')

        await client.receives(['before', 'missed'])
        await client.reports([CONNECTED, UNEXPECTED_DISCONNECT, SUBSCRIPTION_CHANGED, CONNECTED])
        assert client.server.subscribes[-1] == {'a', 'b', 'c', 'd'}


@pytest.mark.asyncio
async def test_change_after_one_that_could_not_connect_loses_nothing():
    async with client_of() as client:
        await client.has_lost_its_connection()
        client.subscribe('c')
        await client.reports([CONNECTED, UNEXPECTED_DISCONNECT, CONNECTION_ERROR])
        await client.server.set_down(False)
        await client.server.publish('a', 'missed')

        client.subscribe('d')

        await client.receives(['before', 'missed'])
        await client.reports([CONNECTED, UNEXPECTED_DISCONNECT, CONNECTION_ERROR, SUBSCRIPTION_CHANGED, CONNECTED])
        assert client.server.subscribes[-1] == {'a', 'b', 'c', 'd'}


@asynccontextmanager
async def client_that_retries_its_new_connection():
    """A client that lost its connection, subscribed to c as well, and waits to try that again."""
    with patch.object(effects, 'reconnection_delay', lambda config, attempts: 0.2):
        async with client_of(reconnect_policy=PNReconnectionPolicy.LINEAR, maximum_reconnection_retries=1) as client:
            await client.has_lost_its_connection(retries=1)
            client.subscribe('c')
            await settles_at(lambda: len(client.server.subscribes), 1)
            await client.server.set_down(False)
            yield client


@pytest.mark.asyncio
async def test_retry_of_the_new_connection_loses_nothing():
    async with client_that_retries_its_new_connection() as client:
        await client.server.publish('a', 'missed')

        await client.receives(['before', 'missed'])
        await client.reports([CONNECTED] + 2 * [UNEXPECTED_DISCONNECT] + [CONNECTED])


@pytest.mark.asyncio
async def test_change_while_the_new_connection_is_retried_loses_nothing():
    async with client_that_retries_its_new_connection() as client:
        await client.server.publish('a', 'missed')

        client.subscribe('d')

        await client.receives(['before', 'missed'])
        await client.reports([CONNECTED] + 2 * [UNEXPECTED_DISCONNECT] + [SUBSCRIPTION_CHANGED, CONNECTED])
        assert client.server.subscribes[-1] == {'a', 'b', 'c', 'd'}


@pytest.mark.asyncio
@pytest.mark.parametrize('changes, statuses', [
    pytest.param([], [CONNECTED, DISCONNECTED], id='retry of the lost connection'),
    pytest.param(['c'], [CONNECTED] + 2 * [UNEXPECTED_DISCONNECT], id='retry of the new connection'),
])
@pytest.mark.parametrize('wait', [
    pytest.param(0, id='at once'),
    pytest.param(0.5, id='once the retries would have run out'),
])
async def test_subscribe_after_unsubscribing_from_everything_during_a_retry_starts_from_now(changes, statuses, wait):
    with patch.object(effects, 'reconnection_delay', lambda config, attempts: 0.2):
        async with client_of(reconnect_policy=PNReconnectionPolicy.LINEAR, maximum_reconnection_retries=1) as client:
            if changes:
                await client.has_lost_its_connection(retries=1)
                client.subscribe(*changes)
            else:
                await client.has_connected()
                await client.server.set_down(True)
            await asyncio.sleep(0.1)  # the request has failed, and its retry waits

            client.pubnub.unsubscribe_all()
            client.server.subscribes.clear()
            await asyncio.sleep(wait)
            await client.reports(statuses)
            assert client.server.subscribes == []
            await client.server.set_down(False)
            await client.server.publish('a', 'published while unsubscribed')
            client.subscribe('a')
            await client.reports(statuses + [CONNECTED])
            await client.server.publish('a', 'after')

            await client.receives(['before', 'after'])
            assert client.server.subscribes[-1] == {'a'}


async def publish_around_a_timetoken(server):
    """Publishes two messages, and returns the timetoken between them."""
    await server.publish('a', 'skipped by the app')
    timetoken = server.timetoken
    await server.publish('a', 'wanted')
    return timetoken


@pytest.mark.asyncio
@pytest.mark.parametrize('earlier_changes', [
    pytest.param([], id='after the loss'),
    pytest.param(['c'], id='before it is connected again'),
])
async def test_timetoken_from_the_app_wins_over_the_kept_one(earlier_changes):
    async with client_of() as client:
        await client.has_lost_its_connection()
        await client.server.set_down(False)
        timetoken = await publish_around_a_timetoken(client.server)

        for channel in earlier_changes:
            client.subscribe(channel)
        client.subscribe('d', timetoken=timetoken)

        await client.receives(['before', 'wanted'])
        await client.reports([CONNECTED, UNEXPECTED_DISCONNECT, CONNECTED])


@pytest.mark.asyncio
async def test_timetoken_from_the_app_wins_after_a_change_that_could_not_connect():
    async with client_of() as client:
        await client.has_lost_its_connection()
        client.subscribe('c')
        await client.reports([CONNECTED, UNEXPECTED_DISCONNECT, CONNECTION_ERROR])
        await client.server.set_down(False)
        timetoken = await publish_around_a_timetoken(client.server)

        client.subscribe('d', timetoken=timetoken)

        await client.receives(['before', 'wanted'])
        await client.reports([CONNECTED, UNEXPECTED_DISCONNECT, CONNECTION_ERROR, CONNECTED])


@pytest.mark.asyncio
async def test_timetoken_from_the_app_wins_while_the_new_connection_is_retried():
    async with client_that_retries_its_new_connection() as client:
        timetoken = await publish_around_a_timetoken(client.server)

        client.subscribe('d', timetoken=timetoken)

        await client.receives(['before', 'wanted'])
        await client.reports([CONNECTED] + 2 * [UNEXPECTED_DISCONNECT] + [CONNECTED])


@pytest.mark.asyncio
async def test_timetoken_from_the_app_is_kept_when_it_subscribes_again_before_it_is_connected():
    async with client_of() as client:
        timetoken = client.server.timetoken
        await client.server.publish('a', 'wanted')

        client.subscribe('a', timetoken=timetoken)
        client.subscribe('b')

        await client.receives(['wanted'])
        await client.reports([SUBSCRIPTION_CHANGED, CONNECTED])


@pytest.mark.asyncio
async def test_last_timetoken_from_the_app_wins_before_it_is_connected():
    async with client_of() as client:
        first = client.server.timetoken
        last = await publish_around_a_timetoken(client.server)

        client.subscribe('a', timetoken=first)
        client.subscribe('b', timetoken=last)

        await client.receives(['wanted'])
        await client.reports([CONNECTED])
