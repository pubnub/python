import asyncio
import logging

from typing import Optional, Union
from pubnub.endpoints.presence.heartbeat import Heartbeat
from pubnub.endpoints.presence.leave import Leave
from pubnub.endpoints.pubsub.subscribe import Subscribe
from pubnub.enums import PNReconnectionPolicy
from pubnub.exceptions import PubNubAsyncioException, PubNubException
from pubnub.features import feature_enabled
from pubnub.models.server.subscribe import SubscribeMessage
from pubnub.pubnub import PubNub
from pubnub.event_engine.models import events, invocations
from pubnub.models.consumer.common import PNStatus
from pubnub.models.consumer.pn_error_data import PNErrorData
from pubnub.workers import BaseMessageWorker
from pubnub.managers import (LinearDelay, ExponentialDelay, base_reconnection_delay, reconnection_delay,
                             retry_jitter, retry_wait)


class Effect:
    pubnub: PubNub = None
    event_engine = None
    invocation: Union[invocations.PNManageableInvocation, invocations.PNCancelInvocation]
    stop_event = None
    logger: logging.Logger
    task: asyncio.Task
    # False for effects that must finish their request (a leave): shutdown waits for them instead of cancelling.
    cancel_on_shutdown = True

    def set_pn(self, pubnub: PubNub):
        self.pubnub = pubnub

    def __init__(self, pubnub_instance, event_engine_instance,
                 invocation: Union[invocations.PNManageableInvocation, invocations.PNCancelInvocation]) -> None:
        self.invocation = invocation
        self.event_engine = event_engine_instance
        self.pubnub = pubnub_instance

        self.logger = logging.getLogger("pubnub")

    def run(self):
        pass

    def run_async(self, coro):
        loop: asyncio.AbstractEventLoop = self.pubnub.event_loop
        if loop.is_running():
            self.task = loop.create_task(coro, name=self.__class__.__name__)
        else:
            self.task = loop.run_until_complete(coro)

    def stop(self):
        if self.stop_event:
            self.logger.debug(f'stop_event({id(self.stop_event)}).set() called on {self.__class__.__name__}')
            self.stop_event.set()
        if hasattr(self, 'task') and isinstance(self.task, asyncio.Task) and not self.task.cancelled():
            self.task.cancel()

    def get_new_stop_event(self):
        event = asyncio.Event()
        self.logger.debug(f'creating new stop_event({id(event)}) for {self.__class__.__name__}')
        return event


class HandshakeEffect(Effect):
    def run(self):
        channels = self.invocation.channels
        groups = self.invocation.groups
        tt = self.invocation.timetoken or 0
        if hasattr(self.pubnub, 'event_loop'):
            self.stop_event = self.get_new_stop_event()
            self.run_async(self.handshake_async(channels=channels,
                                                groups=groups,
                                                timetoken=tt,
                                                stop_event=self.stop_event))

    async def handshake_async(self, channels, groups, stop_event, timetoken: int = 0):
        request = Subscribe(self.pubnub).channels(channels).channel_groups(groups).cancellation_event(stop_event)

        if feature_enabled('PN_MAINTAIN_PRESENCE_STATE') and hasattr(self.pubnub, 'state_container'):
            state_container = self.pubnub.state_container
            request.state(state_container.get_state(channels))

        request.timetoken(0)
        response = await request.future()

        if stop_event.is_set():
            self.logger.debug('Handshake cancelled')
            return

        if isinstance(response, PubNubAsyncioException):
            self.logger.warning(f'Handshake failed: {str(response)}')
            reason = response.status.error_data if response.status and response.status.error_data else str(response)
            handshake_failure = events.HandshakeFailureEvent(reason, 1, timetoken=timetoken)
            self.event_engine.trigger(handshake_failure)
        elif response.status.error:
            self.logger.warning(f'Handshake failed: {response.status.error_data.__dict__}')
            handshake_failure = events.HandshakeFailureEvent(response.status.error_data, 1, timetoken=timetoken)
            self.event_engine.trigger(handshake_failure)
        elif 't' in response.result:
            cursor = response.result['t']
            timetoken = timetoken if timetoken > 0 else cursor['t']
            region = cursor['r']
            handshake_success = events.HandshakeSuccessEvent(timetoken, region)
            self.event_engine.trigger(handshake_success)


class ReceiveMessagesEffect(Effect):
    invocation: invocations.ReceiveMessagesInvocation

    def run(self):
        channels = self.invocation.channels
        groups = self.invocation.groups
        timetoken = self.invocation.timetoken
        region = self.invocation.region

        if hasattr(self.pubnub, 'event_loop'):
            self.stop_event = self.get_new_stop_event()
            self.run_async(self.receive_messages_async(channels, groups, timetoken, region))

    async def receive_messages_async(self, channels, groups, timetoken, region):
        request = Subscribe(self.pubnub)
        if channels:
            request.channels(channels)
        if groups:
            request.channel_groups(groups)
        if timetoken:
            request.timetoken(timetoken)
        if region:
            request.region(region)

        request.cancellation_event(self.stop_event)
        response = await request.future()

        if response.status is None and response.result is None:
            self.logger.warning('Recieve messages failed: Empty response')
            recieve_failure = events.ReceiveFailureEvent('Empty response', 1, timetoken=timetoken)
            self.event_engine.trigger(recieve_failure)
        elif response.status.error:
            if self.stop_event.is_set():
                self.logger.debug(f'Recieve messages cancelled: {response.status.error_data.__dict__}')
                return
            self.logger.warning(f'Recieve messages failed: {response.status.error_data.__dict__}')
            recieve_failure = events.ReceiveFailureEvent(response.status.error_data, 1, timetoken=timetoken)
            self.event_engine.trigger(recieve_failure)
        elif 't' in response.result:
            cursor = response.result['t']
            timetoken = cursor['t']
            region = cursor['r']
            messages = response.result['m']
            recieve_success = events.ReceiveSuccessEvent(timetoken, region=region, messages=messages)
            self.event_engine.trigger(recieve_success)
        self.stop_event.set()


def is_refusal(reason: Union[PNErrorData, str]) -> bool:
    """Whether the server refused the request with a 4xx other than 429, so another try would get the same answer."""
    exception = reason.exception if isinstance(reason, PNErrorData) else None
    status_code = exception.get_status_code() if isinstance(exception, PubNubException) else 0
    return 400 <= status_code < 500 and status_code != 429


class ReconnectEffect(Effect):
    invocation: invocations.ReconnectInvocation
    reconnection_policy: PNReconnectionPolicy

    def __init__(self, pubnub_instance, event_engine_instance,
                 invocation: Union[invocations.PNManageableInvocation, invocations.PNCancelInvocation]) -> None:
        super().__init__(pubnub_instance, event_engine_instance, invocation)
        self.reconnection_policy = pubnub_instance.config.reconnect_policy

        if self.reconnection_policy is PNReconnectionPolicy.EXPONENTIAL:
            self.max_retry_attempts = ExponentialDelay.MAX_RETRIES
        elif self.reconnection_policy is PNReconnectionPolicy.LINEAR:
            self.max_retry_attempts = LinearDelay.MAX_RETRIES

        if pubnub_instance.config.maximum_reconnection_retries is not None:
            self.max_retry_attempts = pubnub_instance.config.maximum_reconnection_retries

    def give_up(self, reason: PubNubException, attempt: int, timetoken: int = 0):
        self.logger.error(f"GiveUp called on Unspecific event. Reason: {reason}, Attempt: {attempt} TT:{timetoken}")
        raise PubNubException('Unspecified Invocation')

    def failure(self, reason: PubNubException, attempt: int, timetoken: int = 0):
        self.logger.error(f"Failure called on Unspecific event. Reason: {reason}, Attempt: {attempt} TT:{timetoken}")
        raise PubNubException('Unspecified Invocation')

    def success(self, timetoken: str, region: Optional[int] = None, **kwargs):
        self.logger.error(f"Success called on Unspecific event. TT:{timetoken}, Reg: {region}, KWARGS: {kwargs.keys()}")
        raise PubNubException('Unspecified Invocation')

    def get_success_timetoken(self, cursor):
        """Timetoken to carry in the success event: a caller-supplied one wins, else the response cursor."""
        return int(self.invocation.timetoken) if self.invocation.timetoken else cursor['t']

    def calculate_reconnection_delay(self, attempts):
        return reconnection_delay(self.pubnub.config, attempts)

    def _should_give_up(self, attempts):
        if self.reconnection_policy is PNReconnectionPolicy.NONE:
            return True
        if self.max_retry_attempts == -1:
            return False
        return attempts > self.max_retry_attempts

    def _report_failed_attempt(self, reason: Union[PNErrorData, str], attempt: int):
        # A refusal gives up here and not when the next attempt is due: a failure once connected is reported to the
        # app, and giving up after it would report the same refusal again.
        report = self.give_up if is_refusal(reason) else self.failure
        report(reason, attempt, self.get_timetoken())

    def run(self):
        if is_refusal(self.invocation.reason) or self._should_give_up(self.invocation.attempts):
            self.give_up(reason=self.invocation.reason, attempt=self.invocation.attempts)
        else:
            attempts = self.invocation.attempts
            delay = self.calculate_reconnection_delay(attempts)
            self.logger.warning(f'Will reconnect in {delay}s')
            if hasattr(self.pubnub, 'event_loop'):
                self.run_async(self.delayed_reconnect_async(delay, attempts))

    async def delayed_reconnect_async(self, delay, attempt):
        self.stop_event = self.get_new_stop_event()
        await asyncio.sleep(delay)

        request = Subscribe(self.pubnub).timetoken(self.get_timetoken()).cancellation_event(self.stop_event)

        if self.invocation.channels:
            request.channels(self.invocation.channels)
        if self.invocation.groups:
            request.channel_groups(self.invocation.groups)

        if self.invocation.region:
            request.region(self.invocation.region)

        if feature_enabled('PN_MAINTAIN_PRESENCE_STATE') and hasattr(self.pubnub, 'state_container'):
            state_container = self.pubnub.state_container
            request.state(state_container.get_state(self.invocation.channels))

        response = await request.future()

        if isinstance(response, PubNubAsyncioException):
            self.logger.warning(f'Reconnect failed: {str(response)}')
            reason = response.status.error_data if response.status and response.status.error_data else str(response)
            self._report_failed_attempt(reason, attempt)

        elif response.status.error:
            self.logger.warning(f'Reconnect failed: {response.status.error_data.__dict__}')
            self._report_failed_attempt(response.status.error_data, attempt)
        elif 't' in response.result:
            cursor = response.result['t']
            timetoken = self.get_success_timetoken(cursor)
            region = cursor['r']
            messages = response.result['m']
            self.success(timetoken=timetoken, region=region, messages=messages)
        else:
            self.logger.warning(f'Reconnect failed: Invalid response {str(response)}')
            self._report_failed_attempt(str(response), attempt)

    def stop(self):
        self.logger.debug(f'stop called on {self.__class__.__name__}')
        if self.stop_event:
            self.logger.debug(f'stop_event({id(self.stop_event)}).set() called on {self.__class__.__name__}')
            self.stop_event.set()
            if self.task:
                try:
                    self.task.cancel()
                except asyncio.exceptions.CancelledError:
                    pass


class HandshakeReconnectEffect(ReconnectEffect):
    def give_up(self, reason: PubNubException, attempt: int, timetoken: int = 0):
        self.event_engine.trigger(
            events.HandshakeReconnectGiveupEvent(reason, attempt, timetoken)
        )

    def failure(self, reason: PubNubException, attempt: int, timetoken: int = 0):
        self.event_engine.trigger(
            events.HandshakeReconnectFailureEvent(reason, attempt, timetoken)
        )

    def success(self, timetoken: str, region: Optional[int] = None, **kwargs):
        self.event_engine.trigger(
            events.HandshakeReconnectSuccessEvent(timetoken, region)
        )

    def get_timetoken(self):
        return 0


class ReceiveReconnectEffect(ReconnectEffect):
    def give_up(self, reason: PubNubException, attempt: int, timetoken: int = 0):
        self.event_engine.trigger(
            events.ReceiveReconnectGiveupEvent(reason, attempt, timetoken)
        )

    def failure(self, reason: PubNubException, attempt: int, timetoken: int = 0):
        self.event_engine.trigger(
            events.ReceiveReconnectFailureEvent(reason, attempt, timetoken)
        )

    def success(self, timetoken: str, region: Optional[int] = None, messages=None):

        self.event_engine.trigger(
            events.ReceiveReconnectSuccessEvent(timetoken=timetoken, region=region, messages=messages)
        )

    def get_timetoken(self):
        return int(self.invocation.timetoken)

    def get_success_timetoken(self, cursor):
        # invocation.timetoken is the cursor already consumed by the failed request. Reusing it would make the
        # next receive request fetch (and deliver) the retry's messages again.
        return cursor['t']


class HeartbeatEffect(Effect):
    def run(self):
        channels = list(filter(lambda ch: not ch.endswith('-pnpres'), self.invocation.channels))
        groups = list(filter(lambda gr: not gr.endswith('-pnpres'), self.invocation.groups))

        if hasattr(self.pubnub, 'event_loop'):
            self.stop_event = self.get_new_stop_event()
            self.run_async(self.heartbeat(channels=channels, groups=groups, stop_event=self.stop_event))

    async def heartbeat(self, channels, groups, stop_event):
        request = Heartbeat(self.pubnub).channels(channels).channel_groups(groups).cancellation_event(stop_event)

        if feature_enabled('PN_MAINTAIN_PRESENCE_STATE') and hasattr(self.pubnub, 'state_container'):
            state_container = self.pubnub.state_container
            request.state(state_container.get_state(self.invocation.channels))

        response = await request.future()

        if stop_event.is_set():
            self.logger.debug('Heartbeat cancelled')
            return

        if isinstance(response, PubNubAsyncioException):
            self.logger.warning(f'Heartbeat failed: {str(response)}')
            reason = response.status.error_data if response.status and response.status.error_data else str(response)
            self.event_engine.trigger(events.HeartbeatFailureEvent(channels=channels, groups=groups,
                                                                   reason=reason, attempt=1))
        elif response.status and response.status.error:
            self.logger.warning(f'Heartbeat failed: {response.status.error_data.__dict__}')
            self.event_engine.trigger(events.HeartbeatFailureEvent(channels=channels, groups=groups,
                                                                   reason=response.status.error_data, attempt=1))
        else:
            self.event_engine.trigger(events.HeartbeatSuccessEvent(channels=channels, groups=groups))


class HeartbeatWaitEffect(Effect):
    def __init__(self, pubnub_instance, event_engine_instance, invocation: invocations.HeartbeatWaitInvocation) -> None:
        super().__init__(pubnub_instance, event_engine_instance, invocation)
        self.heartbeat_interval = pubnub_instance.config.heartbeat_interval

    def run(self):
        if hasattr(self.pubnub, 'event_loop'):
            self.stop_event = self.get_new_stop_event()
            self.run_async(self.heartbeat_wait(self.heartbeat_interval, stop_event=self.stop_event))

    async def heartbeat_wait(self, wait_time: int, stop_event):
        try:
            await asyncio.sleep(wait_time)
            if not stop_event.is_set():
                self.event_engine.trigger(events.HeartbeatTimesUpEvent())
        except asyncio.CancelledError:
            pass


class HeartbeatLeaveEffect(Effect):
    cancel_on_shutdown = False

    def run(self):
        channels = self.invocation.channels
        groups = self.invocation.groups
        if hasattr(self.pubnub, 'event_loop'):
            self.stop_event = self.get_new_stop_event()
            self.run_async(self.leave(channels=channels, groups=groups, stop_event=self.stop_event))

    async def leave(self, channels, groups, stop_event):
        leave_request = Leave(self.pubnub).channels(channels).channel_groups(groups).cancellation_event(stop_event)
        leave = await leave_request.future()

        if isinstance(leave, PubNubAsyncioException):
            self.logger.warning(f'Leave failed: {str(leave)}')
        elif leave.status and leave.status.error:
            self.logger.warning(f'Leave failed: {leave.status.error_data.__dict__}')


class HeartbeatDelayedEffect(Effect):
    def __init__(self, pubnub_instance, event_engine_instance,
                 invocation: Union[invocations.PNManageableInvocation, invocations.PNCancelInvocation]) -> None:
        super().__init__(pubnub_instance, event_engine_instance, invocation)
        self.reconnection_policy = pubnub_instance.config.reconnect_policy

        if self.reconnection_policy is PNReconnectionPolicy.EXPONENTIAL:
            self.max_retry_attempts = ExponentialDelay.MAX_RETRIES
        elif self.reconnection_policy is PNReconnectionPolicy.LINEAR:
            self.max_retry_attempts = LinearDelay.MAX_RETRIES
        else:
            self.max_retry_attempts = 0

        if pubnub_instance.config.maximum_reconnection_retries is not None:
            self.max_retry_attempts = pubnub_instance.config.maximum_reconnection_retries

    def _should_give_up(self, attempts):
        if self.reconnection_policy is PNReconnectionPolicy.NONE:
            return True
        if self.max_retry_attempts == -1:
            return False
        return attempts > self.max_retry_attempts

    def calculate_reconnection_delay(self, attempts):
        return reconnection_delay(self.pubnub.config, attempts)

    def run(self):
        if self._should_give_up(self.invocation.attempts):
            self.event_engine.trigger(events.HeartbeatGiveUpEvent(channels=self.invocation.channels,
                                                                  groups=self.invocation.groups,
                                                                  reason=self.invocation.reason,
                                                                  attempt=self.invocation.attempts))
            return

        if hasattr(self.pubnub, 'event_loop'):
            self.stop_event = self.get_new_stop_event()
            self.run_async(self.heartbeat(channels=self.invocation.channels, groups=self.invocation.groups,
                                          attempt=self.invocation.attempts, stop_event=self.stop_event))

    async def heartbeat(self, channels, groups, attempt, stop_event):

        channels = list(filter(lambda ch: not ch.endswith('-pnpres'), self.invocation.channels))
        groups = list(filter(lambda gr: not gr.endswith('-pnpres'), self.invocation.groups))

        # While presence heartbeats are enabled, the heartbeat is retried at least once per heartbeat interval during
        # a longer delay (see retry_wait), so one is sent soon after the connection is back. Only the failure that
        # completes the delay is reported, so the number of attempts until give up does not change.
        delay = base_reconnection_delay(self.pubnub.config, attempt)
        wait = retry_wait(self.pubnub.config, delay)
        waited = 0
        while True:
            # The waits add up to the delay, so the time until give up stays that of the policy. Jitter counts.
            jittered_wait = min(wait, max(delay - waited, 0)) + retry_jitter()
            self.logger.warning(f'Will retry to Heartbeat in {jittered_wait}s')
            await asyncio.sleep(jittered_wait)
            waited += jittered_wait

            request = Heartbeat(self.pubnub).channels(channels).channel_groups(groups).cancellation_event(stop_event)
            response = await request.future()
            failed = isinstance(response, PubNubAsyncioException) or (response.status and response.status.error)
            if not failed or waited >= delay or stop_event.is_set():
                break

        if stop_event.is_set():
            self.logger.debug('Delayed heartbeat cancelled')
            return

        if isinstance(response, PubNubAsyncioException):
            self.logger.warning(f'Heartbeat failed: {str(response)}')
            reason = response.status.error_data if response.status and response.status.error_data else str(response)
            self.event_engine.trigger(events.HeartbeatFailureEvent(channels=channels, groups=groups,
                                                                   reason=reason,
                                                                   attempt=attempt))
        elif response.status and response.status.error:
            self.logger.warning(f'Heartbeat failed: {response.status.error_data.__dict__}')
            self.event_engine.trigger(events.HeartbeatFailureEvent(channels=channels, groups=groups,
                                                                   reason=response.status.error_data,
                                                                   attempt=attempt))
        else:
            self.event_engine.trigger(events.HeartbeatSuccessEvent(channels=channels, groups=groups))


class EffectFactory:
    _managed_invocations = {
        invocations.HandshakeInvocation.__name__: HandshakeEffect,
        invocations.ReceiveMessagesInvocation.__name__: ReceiveMessagesEffect,
        invocations.HandshakeReconnectInvocation.__name__: HandshakeReconnectEffect,
        invocations.ReceiveReconnectInvocation.__name__: ReceiveReconnectEffect,
        invocations.HeartbeatInvocation.__name__: HeartbeatEffect,
        invocations.HeartbeatWaitInvocation.__name__: HeartbeatWaitEffect,
        invocations.HeartbeatDelayedHeartbeatInvocation.__name__: HeartbeatDelayedEffect,
        invocations.HeartbeatLeaveInvocation.__name__: HeartbeatLeaveEffect,
    }

    def __init__(self, pubnub_instance, event_engine_instance) -> None:
        self._pubnub = pubnub_instance
        self._event_engine = event_engine_instance

    def create(self, invocation: invocations.PNInvocation) -> Effect:
        if invocation.__class__.__name__ not in self._managed_invocations:
            raise PubNubException(errormsg=f"Unhandled Invocation: {invocation.__class__.__name__}")
        return self._managed_invocations[invocation.__class__.__name__](self._pubnub, self._event_engine, invocation)


class EmitEffect:
    pubnub: PubNub
    message_worker: BaseMessageWorker

    def set_pn(self, pubnub: PubNub):
        self.pubnub = pubnub
        self.message_worker = BaseMessageWorker(pubnub)

    def emit(self, invocation: invocations.PNEmittableInvocation):
        if isinstance(invocation, list):
            for inv in invocation:
                self.emit(inv)
        if isinstance(invocation, invocations.EmitMessagesInvocation):
            self.emit_message(invocation)
        if isinstance(invocation, invocations.EmitStatusInvocation):
            self.emit_status(invocation)

    def emit_message(self, invocation: invocations.EmitMessagesInvocation):
        self.message_worker._listener_manager = self.pubnub._subscription_manager._listener_manager
        for message in invocation.messages:
            subscribe_message = SubscribeMessage().from_json(message)
            self.message_worker._process_incoming_payload(subscribe_message)

    def emit_status(self, invocation: invocations.EmitStatusInvocation):
        if isinstance(invocation.status, PNStatus):
            self.pubnub._subscription_manager._listener_manager.announce_status(invocation.status)
            return
        pn_status = PNStatus()
        pn_status.category = invocation.status
        pn_status.operation = invocation.operation
        if invocation.context and invocation.context.channels:
            pn_status.affected_channels = invocation.context.channels
        if invocation.context and invocation.context.groups:
            pn_status.affected_groups = invocation.context.groups
        pn_status.error = False
        self.pubnub._subscription_manager._listener_manager.announce_status(pn_status)
