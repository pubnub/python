import asyncio
from queue import Queue
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pubnub.callbacks import SubscribeCallback
from pubnub.managers import ListenerManager
from pubnub.models.consumer.objects_v2.channel import PNChannelMetadataResult
from pubnub.models.consumer.objects_v2.memberships import PNMembershipResult
from pubnub.models.consumer.objects_v2.uuid import PNUUIDMetadataResult
from pubnub.models.consumer.pubsub import PNMessageActionResult
from pubnub.models.server.subscribe import SubscribeMessage
from pubnub.models.subscription import PNSubscriptionRegistryCallback
from pubnub.pubnub import NativeSubscribeMessageWorker
from pubnub.pubnub_asyncio import AsyncioSubscribeMessageWorker
from pubnub.workers import BaseMessageWorker


class RecordingListenerManager:
    def __init__(self):
        self.announced = []

    def announce_channel(self, result):
        self.announced.append(('channel', result))

    def announce_uuid(self, result):
        self.announced.append(('uuid', result))

    def announce_membership(self, result):
        self.announced.append(('membership', result))

    def announce_message_action(self, result):
        self.announced.append(('message_action', result))


def make_worker():
    worker = BaseMessageWorker(SimpleNamespace(config=SimpleNamespace(cipher_key=None)))
    worker._listener_manager = RecordingListenerManager()
    return worker


def envelope(channel, payload, message_type, subscription=None):
    json_input = {
        'c': channel,
        'd': payload,
        'f': 0,
        'i': 'publisher-1',
        'k': 'sub-key',
        'p': {'t': '17000000000000000', 'r': 1},
        'e': message_type,
    }
    if subscription is not None:
        json_input['b'] = subscription
    return SubscribeMessage.from_json(json_input)


def message_listeners(client):
    manager = ListenerManager(client)
    failing = Mock(spec=SubscribeCallback)
    failing.message.side_effect = [ValueError('invalid application data'), None]
    healthy = Mock(spec=SubscribeCallback)
    manager.add_listener(failing)
    manager.add_listener(healthy)
    return manager, failing, healthy


@pytest.mark.timeout(5)
def test_native_worker_continues_after_listener_error(caplog):
    client = SimpleNamespace(config=SimpleNamespace(cipher_key=None))
    manager, failing, healthy = message_listeners(client)
    queue = Queue()
    stopped = Event()
    queue.put(envelope('room', 'first', 0))
    queue.put(envelope('room', 'second', 0))

    def stop_after_second_message(_, result):
        if result.message == 'second':
            stopped.set()

    healthy.message.side_effect = stop_after_second_message

    NativeSubscribeMessageWorker(client, manager, queue, stopped).run()

    assert queue.unfinished_tasks == 0
    assert any(record.exc_info and record.exc_info[0] is ValueError for record in caplog.records)
    assert failing.message.call_count == 2
    assert [call.args[1].message for call in healthy.message.call_args_list] == ['first', 'second']


def test_registry_isolates_each_listener_and_subscription_emitter():
    client = object()
    event = object()
    callback = Mock(spec=SubscribeCallback)
    callback.channel.side_effect = ValueError('listener failed')
    emitter = Mock()
    emitter.channel_metadata.side_effect = ValueError('emitter failed')
    healthy = Mock(spec=SubscribeCallback)
    registry = Mock()
    registry.get_all_listeners.return_value = [callback, emitter, healthy]

    PNSubscriptionRegistryCallback(registry).channel(client, event)

    emitter.channel_metadata.assert_called_once_with(event)
    healthy.channel.assert_called_once_with(client, event)


def test_listener_cancellation_propagates():
    manager = ListenerManager(object())
    callback = Mock(spec=SubscribeCallback)
    callback.message.side_effect = asyncio.CancelledError()
    manager.add_listener(callback)

    with pytest.raises(asyncio.CancelledError):
        manager.announce_message(object())


@pytest.mark.asyncio
async def test_asyncio_worker_continues_after_listener_error():
    client = SimpleNamespace(config=SimpleNamespace(cipher_key=None))
    manager, failing, healthy = message_listeners(client)
    queue = asyncio.Queue()
    queue.put_nowait(envelope('room', 'first', 0))
    queue.put_nowait(envelope('room', 'second', 0))
    worker = asyncio.create_task(AsyncioSubscribeMessageWorker(client, manager, queue, None).run())
    try:
        await asyncio.wait_for(queue.join(), timeout=1)
    finally:
        worker.cancel()
        await worker

    assert failing.message.call_count == 2
    assert [call.args[1].message for call in healthy.message.call_args_list] == ['first', 'second']


def action_payload(event):
    return {
        'source': 'actions',
        'version': '1.0',
        'event': event,
        'data': {
            'type': 'reaction',
            'value': 'smiley_face',
            'messageTimetoken': '16999999999999999',
            'actionTimetoken': '17000000000000000',
            'uuid': 'user-1',
        },
    }


def test_message_action_event_kind_added():
    worker = make_worker()

    worker._process_incoming_payload(envelope('ch1', action_payload('added'), BaseMessageWorker.TYPE_MESSAGE_ACTION))

    kind, result = worker._listener_manager.announced[0]
    assert kind == 'message_action'
    assert isinstance(result, PNMessageActionResult)
    assert result.event == 'added'
    assert result.type == 'reaction'
    assert result.value == 'smiley_face'
    assert result.channel == 'ch1'


def test_message_action_event_kind_removed():
    worker = make_worker()

    worker._process_incoming_payload(envelope('ch1', action_payload('removed'), BaseMessageWorker.TYPE_MESSAGE_ACTION))

    _, result = worker._listener_manager.announced[0]
    assert result.event == 'removed'


def test_message_action_result_defaults_event_to_none():
    result = PNMessageActionResult(action_payload('added')['data'])

    assert result.event is None


def test_app_context_results_carry_channel_and_subscription():
    worker = make_worker()
    cases = [
        ('channel', PNChannelMetadataResult),
        ('uuid', PNUUIDMetadataResult),
        ('membership', PNMembershipResult),
    ]

    for object_type, result_class in cases:
        payload = {'source': 'objects', 'version': '2.0', 'event': 'set', 'type': object_type, 'data': {'id': 'x'}}
        worker._process_incoming_payload(envelope('ch1', payload, BaseMessageWorker.TYPE_OBJECT))
        worker._process_incoming_payload(envelope('ch2', payload, BaseMessageWorker.TYPE_OBJECT,
                                                  subscription='group1'))

    announced = worker._listener_manager.announced
    assert [kind for kind, _ in announced] == ['channel', 'channel', 'uuid', 'uuid', 'membership', 'membership']
    for index, (_, result_class) in enumerate(cases):
        direct = announced[index * 2][1]
        via_group = announced[index * 2 + 1][1]
        assert isinstance(direct, result_class)
        assert direct.event == 'set'
        assert direct.channel == 'ch1'
        assert direct.subscription is None
        assert via_group.channel == 'ch2'
        assert via_group.subscription == 'group1'


def test_app_context_result_constructors_accept_channel_and_subscription():
    for result_class in (PNChannelMetadataResult, PNUUIDMetadataResult, PNMembershipResult):
        legacy = result_class('set', {'id': 'x'})
        assert legacy.event == 'set'
        assert legacy.data == {'id': 'x'}
        assert legacy.channel is None
        assert legacy.subscription is None

        result = result_class(event='delete', data={'id': 'y'}, channel='ch1', subscription='group1')
        assert result.event == 'delete'
        assert result.data == {'id': 'y'}
        assert result.channel == 'ch1'
        assert result.subscription == 'group1'
