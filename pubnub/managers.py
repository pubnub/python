import logging
from abc import abstractmethod, ABCMeta

import base64
import binascii
import random
import threading

from cbor2 import loads

from pubnub import utils
from pubnub.enums import PNStatusCategory, PNReconnectionPolicy
from pubnub.models.consumer.common import PNStatus
from pubnub.models.server.subscribe import SubscribeEnvelope
from pubnub.dtos import SubscribeOperation, UnsubscribeOperation
from pubnub.callbacks import SubscribeCallback, ReconnectionCallback
from pubnub.models.subscription_item import SubscriptionItem
from pubnub.errors import PNERR_INVALID_ACCESS_TOKEN
from pubnub.exceptions import PubNubException

logger = logging.getLogger("pubnub")


class BasePathManager(object):
    MAX_SUBDOMAIN = 20
    DEFAULT_SUBDOMAIN = "pubsub"
    DEFAULT_BASE_PATH = "pubnub.com"

    def __init__(self, initial_config):
        self.config = initial_config
        self._current_subdomain = 1

    def get_base_path(self):
        if self.config.origin:
            return self.config.origin
        else:
            return "%s.%s" % (BasePathManager.DEFAULT_SUBDOMAIN, BasePathManager.DEFAULT_BASE_PATH)


class ReconnectionManager:
    def __init__(self, pubnub):
        self._pubnub = pubnub
        self._callback = None
        self._timer = None
        self._timer_interval = None
        self._connection_errors = 0
        self._delay_waited = 0
        # start_polling() and the time poll callbacks run on different threads in the native client.
        self._delay_lock = threading.Lock()

    def set_reconnection_listener(self, reconnection_callback):
        assert isinstance(reconnection_callback, ReconnectionCallback)
        self._callback = reconnection_callback

    def _recalculate_interval(self):
        """Set the wait before the next time poll.

        The reconnection policy decides the delay. While presence heartbeats are enabled, the client polls at
        least once per heartbeat interval during a longer delay (see retry_wait), so it notices a restored
        connection in time to send a heartbeat. The waits of a delay add up to it, so the time until the client
        gives up stays that of the policy: the last wait is only as long as what is left of the delay. Every wait
        gets its own jitter, which counts as waited time once its poll has failed.
        """
        with self._delay_lock:
            delay = base_reconnection_delay(self._pubnub.config, self._connection_errors)
            wait = min(retry_wait(self._pubnub.config, delay), max(delay - self._delay_waited, 0))
            self._timer_interval = wait + retry_jitter()

    def _reset_outage(self):
        """Count the next outage from its first delay, whatever the last one left behind."""
        with self._delay_lock:
            self._delay_waited = 0
            self._connection_errors = 0

    def _register_failed_poll(self):
        """Count a failed poll towards the retry limit once the waits of the current delay add up to it.

        A delay that is waited in one piece is over after its poll, whatever the waited time holds, so that every
        failed poll counts when the wait is not capped.
        """
        with self._delay_lock:
            delay = base_reconnection_delay(self._pubnub.config, self._connection_errors)
            self._delay_waited += self._timer_interval or 0
            if retry_wait(self._pubnub.config, delay) >= delay or self._delay_waited >= delay:
                self._delay_waited = 0
                self._connection_errors += 1

    def _retry_limit_reached(self):
        user_limit = self._pubnub.config.maximum_reconnection_retries
        policy = self._pubnub.config.reconnect_policy

        if user_limit == 0 or policy == PNReconnectionPolicy.NONE:
            return True
        elif user_limit == -1:
            return False

        policy_limit = (LinearDelay.MAX_RETRIES if policy == PNReconnectionPolicy.LINEAR
                        else ExponentialDelay.MAX_RETRIES)
        if user_limit is not None:
            return self._connection_errors >= user_limit
        return self._connection_errors > policy_limit

    @abstractmethod
    def start_polling(self):
        pass

    def _stop_heartbeat_timer(self):
        if self._timer is not None:
            self._timer.stop()
            self._timer = None


MIN_CAPPED_RETRY_WAIT = 2


def retry_wait(config, delay):
    """Return the wait, without jitter, before the next retry of a delay of the reconnection policy.

    While presence heartbeats are enabled, the wait is at most one heartbeat interval, so that a retry is made in
    time for a heartbeat once the connection is back. A heartbeat interval shorter than MIN_CAPPED_RETRY_WAIT
    counts as that long: the retries of many clients must not get faster than the first delay of the default
    policy. The caller repeats the wait until the waits add up to the delay, and only then counts a failure.
    """
    heartbeat_interval = config.heartbeat_interval
    if not config.enable_presence_heartbeat or not heartbeat_interval or heartbeat_interval <= 0:
        return delay
    return min(delay, max(heartbeat_interval, MIN_CAPPED_RETRY_WAIT))


def retry_jitter():
    # Retry jitter, not security.
    return round(random.random(), 3)  # nosec B311  # noqa: S311


class LinearDelay:
    INTERVAL = 2
    MAX_RETRIES = 10

    @classmethod
    def base(cls, attempt: int, delay=None):
        return delay if delay is not None else cls.INTERVAL

    @classmethod
    def calculate(cls, attempt: int, delay=None):
        return cls.base(attempt, delay) + retry_jitter()


class ExponentialDelay:
    MIN_DELAY = 2
    MAX_RETRIES = 6
    MIN_BACKOFF = 2
    MAX_BACKOFF = 150

    @classmethod
    def base(cls, attempt: int, minimum_delay=None, maximum_delay=None):
        min_delay = minimum_delay if minimum_delay is not None else cls.MIN_DELAY
        max_backoff = maximum_delay if maximum_delay is not None else cls.MAX_BACKOFF
        return min(max_backoff, min_delay * (2 ** attempt))

    @classmethod
    def calculate(cls, attempt: int, minimum_delay=None, maximum_delay=None) -> float:
        return cls.base(attempt, minimum_delay, maximum_delay) + retry_jitter()


def base_reconnection_delay(config, attempts):
    """Return the delay, without jitter, that the reconnection policy of the configuration sets after `attempts`."""
    if config.reconnect_policy == PNReconnectionPolicy.LINEAR:
        return LinearDelay.base(attempts, delay=config.reconnection_interval)
    return ExponentialDelay.base(attempts, minimum_delay=config.reconnection_interval,
                                 maximum_delay=config.maximum_reconnection_interval)


def reconnection_delay(config, attempts):
    """Return the delay of the reconnection policy of the configuration, with jitter."""
    return base_reconnection_delay(config, attempts) + retry_jitter()


class StateManager:
    def __init__(self):
        self._channels = {}
        self._groups = {}
        self._presence_channels = {}
        self._presence_groups = {}

    def is_empty(self):
        return len(self._channels) == 0 and len(self._groups) == 0 and\
            len(self._presence_channels) == 0 and len(self._presence_groups) == 0

    def subscribed_to_the_only_channel(self):
        return len(self._channels) == 1 and len(self._groups) == 0 and\
            len(self._presence_channels) == 0 and len(self._presence_groups) == 0

    def prepare_channel_list(self, include_presence):
        return StateManager._prepare_membership_list(
            self._channels, self._presence_channels, include_presence)

    def prepare_channel_group_list(self, include_presence):
        return StateManager._prepare_membership_list(
            self._groups, self._presence_groups, include_presence)

    def adapt_subscribe_builder(self, subscribe_operation):
        for channel in subscribe_operation.channels:
            self._channels[channel] = SubscriptionItem(name=channel)

            if subscribe_operation.presence_enabled:
                self._presence_channels[channel] = SubscriptionItem(name=channel)

        for group in subscribe_operation.channel_groups:
            self._groups[group] = SubscriptionItem(name=group)

            if subscribe_operation.presence_enabled:
                self._presence_groups[group] = SubscriptionItem(name=group)

    def adapt_unsubscribe_builder(self, unsubscribe_operation):
        for channel in unsubscribe_operation.channels:
            self._channels.pop(channel, None)
            if channel in self._presence_channels:
                self._presence_channels.pop(channel, None)

        for group in unsubscribe_operation.channel_groups:
            self._groups.pop(group)
            if group in self._presence_groups:
                self._presence_groups.pop(group)

    def adapt_state_builder(self, state_operation):
        for channel in state_operation.channels:
            subscribed_channel = self._channels.get(channel)

            if subscribed_channel is not None:
                subscribed_channel.state = state_operation.state

        for group in state_operation.channel_groups:
            subscribed_group = self._channels.get(group)

            if subscribed_group is not None:
                subscribed_group.state = state_operation.state

    def state_payload(self):
        state = {}

        for channel in self._channels.values():
            if channel.state is not None:
                state[channel.name] = channel.state

        for group in self._groups.values():
            if group.state is not None:
                state[group.name] = group.state

        return state

    @staticmethod
    def _prepare_membership_list(data_storage, presence_storage, include_presence):
        response = []

        for item in data_storage.values():
            response.append(item.name)

        if include_presence:
            for item in presence_storage.values():
                response.append(item.name + "-pnpres")

        return response


class ListenerManager:
    def __init__(self, pubnub_instance):
        self._pubnub = pubnub_instance
        self._listeners = []

    def add_listener(self, listener):
        assert isinstance(listener, SubscribeCallback)
        self._listeners.append(listener)

    def remove_listener(self, listener):
        assert isinstance(listener, SubscribeCallback)
        self._listeners.remove(listener)

    def announce_status(self, status):
        for callback in self._listeners:
            callback.status(self._pubnub, status)

    def announce_message(self, message):
        for callback in self._listeners:
            callback.message(self._pubnub, message)

    def announce_signal(self, signal):
        for callback in self._listeners:
            callback.signal(self._pubnub, signal)

    def announce_channel(self, channel):
        for callback in self._listeners:
            callback.channel(self._pubnub, channel)

    def announce_uuid(self, uuid):
        for callback in self._listeners:
            callback.uuid(self._pubnub, uuid)

    def announce_membership(self, membership):
        for callback in self._listeners:
            callback.membership(self._pubnub, membership)

    def announce_message_action(self, message_action):
        for callback in self._listeners:
            callback.message_action(self._pubnub, message_action)

    def announce_presence(self, presence):
        for callback in self._listeners:
            callback.presence(self._pubnub, presence)

    def announce_file_message(self, file_message):
        for callback in self._listeners:
            callback.file(self._pubnub, file_message)


class SubscriptionManager:
    __metaclass__ = ABCMeta

    HEARTBEAT_INTERVAL_MULTIPLIER = 1000

    def __init__(self, pubnub_instance):
        self._pubnub = pubnub_instance
        self._subscription_status_announced = False

        self._subscription_state = StateManager()
        self._listener_manager = ListenerManager(self._pubnub)
        self._timetoken = 0
        self._region = None

        self._should_stop = False

        self._subscribe_request_task = None
        self._heartbeat_call = None

    @abstractmethod
    def _start_worker(self):
        pass

    @abstractmethod
    def _set_consumer_event(self):
        pass

    @abstractmethod
    def _message_queue_put(self, message):
        pass

    @abstractmethod
    def _start_subscribe_loop(self):
        pass

    @abstractmethod
    def _stop_subscribe_loop(self):
        pass

    @abstractmethod
    def _stop_heartbeat_timer(self):
        pass

    @abstractmethod
    def _perform_heartbeat_loop(self):
        pass

    @abstractmethod
    def _send_leave(self, unsubscribe_operation):
        pass

    def add_listener(self, listener):
        self._listener_manager.add_listener(listener)

    def remove_listener(self, listener):
        self._listener_manager.remove_listener(listener)

    def get_subscribed_channels(self):
        return self._subscription_state.prepare_channel_list(False)

    def get_subscribed_channel_groups(self):
        return self._subscription_state.prepare_channel_group_list(False)

    def unsubscribe_all(self):
        self.adapt_unsubscribe_builder(UnsubscribeOperation(
            channels=self._subscription_state.prepare_channel_list(False),
            channel_groups=self._subscription_state.prepare_channel_group_list(False)
        ))

    def adapt_subscribe_builder(self, subscribe_operation):
        assert isinstance(subscribe_operation, SubscribeOperation)
        self._subscription_state.adapt_subscribe_builder(subscribe_operation)
        self._subscription_status_announced = False

        if subscribe_operation.timetoken is not None:
            self._timetoken = subscribe_operation.timetoken

        self.reconnect()

    def adapt_unsubscribe_builder(self, unsubscribe_operation):
        assert isinstance(unsubscribe_operation, UnsubscribeOperation)

        self._subscription_state.adapt_unsubscribe_builder(unsubscribe_operation)

        if not self._pubnub.config.suppress_leave_events:
            self._send_leave(unsubscribe_operation)

        if self._subscription_state.is_empty():
            self._region = None
            self._timetoken = 0
        self.reconnect()

    def adapt_state_builder(self, state_operation):
        self._subscription_state.adapt_state_builder(state_operation)
        self.reconnect()

    @abstractmethod
    def reconnect(self):
        pass

    def stop(self):
        self._should_stop = True
        self._stop_subscribe_loop()
        self._stop_heartbeat_timer()
        self._set_consumer_event()

    def take_stopped_tasks(self):
        """Return the asyncio tasks cancelled by `stop()`, so an async caller can wait for them."""
        return []

    def _handle_endpoint_call(self, raw_result, status):
        assert isinstance(status, PNStatus)

        if not self._subscription_status_announced:
            pn_status = PNStatus()
            pn_status.category = PNStatusCategory.PNConnectedCategory
            pn_status.status_code = status.status_code
            pn_status.auth_key = status.auth_key
            pn_status.operation = status.operation
            pn_status.client_request = status.client_request
            pn_status.origin = status.origin
            pn_status.tls_enabled = status.tls_enabled
            pn_status.affected_channels = status.affected_channels
            pn_status.affected_groups = status.affected_groups

            self._subscription_status_announced = True
            self._listener_manager.announce_status(pn_status)

        result = SubscribeEnvelope.from_json(raw_result)
        only_channel = self._subscription_state.subscribed_to_the_only_channel()
        if result.messages is not None and len(result.messages) > 0:
            for message in result.messages:
                if only_channel:
                    message.only_channel_subscription = True
                self._message_queue_put(message)

        self._timetoken = int(result.metadata.timetoken)
        self._region = int(result.metadata.region)

    # TODO: make abstract
    def _register_heartbeat_timer(self):
        self._stop_heartbeat_timer()

    def get_custom_params(self):
        return {}


class TokenManager:
    def __init__(self):
        self.token = None

    def set_token(self, token):
        self.token = token

    def get_token(self):
        return self.token

    @classmethod
    def parse_token(cls, token):
        token = cls.unwrap_token(token)

        try:
            return cls._parse_unwrapped_token(token)
        except (KeyError, TypeError, AttributeError, ValueError):
            raise PubNubException(pn_error=PNERR_INVALID_ACCESS_TOKEN,
                                  errormsg="token payload is missing required fields or has the wrong shape")

    @staticmethod
    def _parse_unwrapped_token(token):
        parsed_token = {
            "version": token["v"],
            "timestamp": token["t"],
            "ttl": token["ttl"],
            "authorized_uuid": token.get("uuid"),
            "resources": {},
            "patterns": {},
            "meta": token["meta"]
        }

        perm_type_name_mapping = {
            "res": "resources",
            "pat": "patterns"
        }

        for resource_type in perm_type_name_mapping:
            for resource in token[resource_type]:
                if resource == "uuid":
                    parsed_token[perm_type_name_mapping[resource_type]]["uuids"] = utils.parse_pam_permissions(
                        token[resource_type][resource]
                    )
                elif resource == "grp":
                    parsed_token[perm_type_name_mapping[resource_type]]["groups"] = utils.parse_pam_permissions(
                        token[resource_type][resource]
                    )
                elif resource == "chan":
                    parsed_token[perm_type_name_mapping[resource_type]]["channels"] = utils.parse_pam_permissions(
                        token[resource_type][resource]
                    )

        categories = {}
        for wire_key, category_name in (("chan", "channels"), ("uuid", "uuids")):
            permissions = token.get("cat", {}).get(wire_key)
            if permissions is not None:
                categories[category_name] = {"get": utils.has_get_permission(permissions)}

        if categories:
            parsed_token["categories"] = categories

        return parsed_token

    @staticmethod
    def unwrap_token(token):
        if not isinstance(token, str) or len(token) == 0:
            raise PubNubException(pn_error=PNERR_INVALID_ACCESS_TOKEN, errormsg="token must be a non-empty string")

        token = token.replace("_", "/").replace("-", "+")

        try:
            byte_array = base64.b64decode(token)
        except (binascii.Error, ValueError):
            raise PubNubException(pn_error=PNERR_INVALID_ACCESS_TOKEN, errormsg="token is not valid base64")

        try:
            unwrapped_obj = loads(byte_array)
            decoded_obj = utils.decode_utf8_dict(unwrapped_obj)
        except Exception:
            raise PubNubException(pn_error=PNERR_INVALID_ACCESS_TOKEN)

        if not isinstance(decoded_obj, dict):
            raise PubNubException(pn_error=PNERR_INVALID_ACCESS_TOKEN, errormsg="token payload is not a map")

        return decoded_obj
