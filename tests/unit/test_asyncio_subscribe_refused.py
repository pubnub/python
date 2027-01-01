"""A subscribe that the server refuses with a 4xx is not sent again by the default `PubNubAsyncio` client.

Another try gets the same answer, so the app is told at once. Only 429 asks for a later try. The tests run the real
engine and the real request handlers against a server on the loopback address that answers as each test says.
"""
import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest

from pubnub.callbacks import SubscribeCallback
from pubnub.enums import PNReconnectionPolicy, PNStatusCategory
from pubnub.event_engine import effects
from pubnub.pubnub_asyncio import PubNubAsyncio
from pubnub.request_handlers.async_aiohttp import AsyncAiohttpRequestHandler
from pubnub.request_handlers.async_httpx import AsyncHttpxRequestHandler
from tests.helper import pnconf_copy

CONNECTED = PNStatusCategory.PNConnectedCategory
CONNECTION_ERROR = PNStatusCategory.PNConnectionErrorCategory
UNEXPECTED_DISCONNECT = PNStatusCategory.PNUnexpectedDisconnectCategory
SUBSCRIPTION_CHANGED = PNStatusCategory.PNSubscriptionChangedCategory

OK = 200
HANG = 'hang'
DROP = 'drop'
JSON_ERROR = json.dumps({'status': 400, 'error': True, 'message': 'Any'}).encode()


class Server:
    """Answers the n-th subscribe with the n-th entry of `answers`: a status, or one of these.

    HANG, also after the last entry, is a long poll without a message. DROP closes the connection without an answer.
    """

    def __init__(self, answers, error_body):
        self.answers = answers
        self.error_body = error_body
        self.subscribes = 0
        self.closing = asyncio.Event()

    async def serve(self, reader, writer):
        try:
            while request_line := await reader.readline():
                while (await reader.readline()).strip():
                    pass
                status, body = OK, b'{}'
                if b'/v2/subscribe/' in request_line:
                    answer = self.answers[self.subscribes] if self.subscribes < len(self.answers) else HANG
                    self.subscribes += 1
                    if answer == HANG:
                        await self.closing.wait()
                        return
                    if answer == DROP:
                        return
                    status, body = answer, self.subscribe_body(answer)
                writer.write(f'HTTP/1.1 {status} Any\r\nContent-Length: {len(body)}\r\n\r\n'.encode() + body)
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    def subscribe_body(self, status):
        if status == OK:
            return json.dumps({'t': {'t': str(self.subscribes), 'r': 1}, 'm': []}).encode()
        return self.error_body


class StatusListener(SubscribeCallback):
    def __init__(self):
        self.categories = []

    def status(self, pubnub, status):
        self.categories.append(status.category)

    def message(self, pubnub, message):
        pass

    def presence(self, pubnub, presence):
        pass


class Client:
    """A client that has subscribed to a server, what its listener was told and the delays it would have waited."""

    def __init__(self, pubnub, server):
        self.pubnub = pubnub
        self.server = server
        self.delays = []
        self.listener = StatusListener()
        pubnub.add_listener(self.listener)

    def subscribe(self):
        self.pubnub.subscribe().channels('my_channel').execute()

    async def ends_with(self, subscribes, statuses):
        """Waits until this many subscribes were sent and these statuses reported, and sees that no more follow."""
        for _ in range(200):
            if (self.server.subscribes, self.listener.categories) == (subscribes, statuses):
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)  # a retry has no delay here, so it would be sent by now
        assert (self.server.subscribes, self.listener.categories) == (subscribes, statuses)


@asynccontextmanager
async def client_of(answers, handler=AsyncHttpxRequestHandler, error_body=JSON_ERROR, **settings):
    server = Server(answers, error_body)
    listening = await asyncio.start_server(server.serve, '127.0.0.1', 0)
    config = pnconf_copy()
    config.enable_subscribe = True
    config.ssl = False
    config.origin = '127.0.0.1:%d' % listening.sockets[0].getsockname()[1]
    for name, value in settings.items():
        setattr(config, name, value)
    client = Client(PubNubAsyncio(config, custom_request_handler=handler), server)
    real_delay = effects.reconnection_delay

    def no_delay(*args):
        client.delays.append(real_delay(*args))
        return 0

    with patch.object(effects, 'reconnection_delay', no_delay):
        try:
            yield client
        finally:
            await client.pubnub.stop()
            server.closing.set()
            listening.close()
            await listening.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize('refusal', [403, 404])
async def test_refused_first_subscribe_is_sent_and_reported_once(refusal):
    async with client_of([refusal, OK]) as client:
        client.subscribe()

        await client.ends_with(subscribes=1, statuses=[CONNECTION_ERROR])


@pytest.mark.asyncio
@pytest.mark.parametrize('refusal', [403, 404])
async def test_refused_long_poll_is_sent_and_reported_once(refusal):
    async with client_of([OK, refusal, OK]) as client:
        client.subscribe()

        await client.ends_with(subscribes=2, statuses=[CONNECTED, UNEXPECTED_DISCONNECT])


@pytest.mark.asyncio
@pytest.mark.parametrize('refusal', [403, 404])
async def test_refused_retry_of_the_first_subscribe_is_sent_and_reported_once(refusal):
    async with client_of([500, refusal, OK]) as client:
        client.subscribe()

        await client.ends_with(subscribes=2, statuses=[CONNECTION_ERROR])


@pytest.mark.asyncio
@pytest.mark.parametrize('refusal', [403, 404])
async def test_refused_retry_of_a_long_poll_is_sent_and_reported_once(refusal):
    async with client_of([OK, 500, refusal, OK]) as client:
        client.subscribe()

        await client.ends_with(subscribes=3, statuses=[CONNECTED, UNEXPECTED_DISCONNECT])


@pytest.mark.asyncio
@pytest.mark.parametrize('handler', [AsyncHttpxRequestHandler, AsyncAiohttpRequestHandler])
@pytest.mark.parametrize('encoding', ['utf-8', 'latin-1'])
async def test_refusal_without_a_json_body_is_sent_and_reported_once(handler, encoding):
    page = '<html>Accès refusé</html>'.encode(encoding)
    async with client_of([403, OK], handler=handler, error_body=page) as client:
        client.subscribe()

        await client.ends_with(subscribes=1, statuses=[CONNECTION_ERROR])


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [429, 500, DROP])
@pytest.mark.parametrize('answers_before, statuses', [
    ([], [CONNECTION_ERROR]),
    ([OK], [CONNECTED] + 7 * [UNEXPECTED_DISCONNECT]),
])
async def test_other_failures_are_retried_until_the_policy_gives_up(failure, answers_before, statuses):
    async with client_of(answers_before + 7 * [failure] + [OK]) as client:
        client.subscribe()

        await client.ends_with(subscribes=len(answers_before) + 7, statuses=statuses)
        jitters = [delay - base for delay, base in zip(client.delays, [4, 8, 16, 32, 64, 128])]
        assert len(client.delays) == 6 and all(0 <= jitter <= 1 for jitter in jitters)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [429, 500, DROP])
@pytest.mark.parametrize('answers_before, statuses', [
    ([], [CONNECTED]),
    ([OK], [CONNECTED, UNEXPECTED_DISCONNECT]),
])
async def test_other_failures_end_with_a_retry_that_gets_through(failure, answers_before, statuses):
    async with client_of(answers_before + [failure, failure, OK]) as client:
        client.subscribe()

        # The long poll follows the retry that got through.
        await client.ends_with(subscribes=len(answers_before) + 4, statuses=statuses)


@pytest.mark.asyncio
@pytest.mark.parametrize('answers, statuses, statuses_after', [
    ([403], [CONNECTION_ERROR], [SUBSCRIPTION_CHANGED, CONNECTED]),
    ([OK, 403], [CONNECTED, UNEXPECTED_DISCONNECT], [SUBSCRIPTION_CHANGED]),
])
async def test_subscribing_again_to_the_same_channel_starts_again(answers, statuses, statuses_after):
    async with client_of(answers + [OK]) as client:
        client.subscribe()
        await client.ends_with(subscribes=len(answers), statuses=statuses)

        client.subscribe()

        # The one that is answered, and the long poll after it.
        await client.ends_with(subscribes=len(answers) + 2, statuses=statuses + statuses_after)


@pytest.mark.asyncio
@pytest.mark.parametrize('settings', [
    {'reconnect_policy': PNReconnectionPolicy.NONE},
    {'reconnect_policy': PNReconnectionPolicy.LINEAR, 'maximum_reconnection_retries': 3},
    {'reconnect_policy': PNReconnectionPolicy.EXPONENTIAL, 'maximum_reconnection_retries': -1},
])
@pytest.mark.parametrize('answers, statuses', [
    ([403], [CONNECTION_ERROR]),
    ([OK, 403], [CONNECTED, UNEXPECTED_DISCONNECT]),
])
async def test_refusal_is_final_with_every_reconnection_policy(settings, answers, statuses):
    async with client_of(answers + [OK], **settings) as client:
        client.subscribe()

        await client.ends_with(subscribes=len(answers), statuses=statuses)
