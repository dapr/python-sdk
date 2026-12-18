# -*- coding: utf-8 -*-

"""
Copyright 2026 The Dapr Authors
Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at
    http://www.apache.org/licenses/LICENSE-2.0
Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
"""

import json
import threading
import time
from concurrent import futures
from typing import Any, Callable, Dict, List, Optional, Tuple

import grpc
from google.protobuf import empty_pb2, struct_pb2
from google.protobuf.any_pb2 import Any as GrpcAny
from google.protobuf.message import Message
from google.rpc import code_pb2, status_pb2
from grpc_status import rpc_status

from dapr.clients.grpc._helpers import to_bytes
from dapr.proto import api_service_v1, api_v1, appcallback_v1, common_v1
from dapr.proto.common.v1.common_pb2 import ConfigurationItem
from tests.clients.certs import GrpcCerts
from tests.clients.fake_http_server import FakeHttpServer


class FakeDaprSidecar(api_service_v1.DaprServicer):
    def __init__(self, grpc_port: int = 0, http_port: int = 0):
        """Ports default to 0 so the OS picks free ones. start()/start_secure() replace
        grpc_port and http_port with the ports actually bound."""
        self.grpc_port = grpc_port
        self.http_port = http_port
        self._grpc_server = grpc.server(futures.ThreadPoolExecutor(max_workers=10))
        # Serves the healthcheck endpoint. Created in start()/start_secure() so that no
        # socket is open until the sidecar is started.
        self._http_server: Optional[FakeHttpServer] = None
        self._secure = False
        self._stopped = False
        api_service_v1.add_DaprServicer_to_server(self, self._grpc_server)
        self.store = {}
        self.last_get_state_consistency = None
        self.transaction_operation_metadata: Dict[str, Dict[str, str]] = {}
        self.shutdown_received = False
        self.locks_to_owner = {}  # (store_name, resource_id) -> lock_owner
        self.metadata: Dict[str, str] = {}
        self.runtime_version = '1.19.0'
        self.jobs: Dict[str, api_v1.Job] = {}
        self.job_overwrites: Dict[str, bool] = {}
        # When True the stable Job RPCs return UNIMPLEMENTED so the client must
        # fall back to the *Alpha1 RPCs (emulates a pre-1.18 sidecar).
        self.jobs_alpha_only = False
        self._next_exception = None
        # When set, the next BulkPublishEvent call returns this many entries as failed.
        self._bulk_publish_fail_next: Optional[Tuple[int, str]] = None
        # When True, the next BulkPublishEvent (stable) call returns UNIMPLEMENTED; Alpha1 is unchanged.
        self._bulk_publish_stable_unimplemented_next: bool = False
        # Every BulkPublishEvent/BulkPublishEventAlpha1 request, in call order, so tests can
        # assert on the entries the client built.
        self.bulk_publish_requests: List[api_v1.BulkPublishRequest] = []
        # Unary actor RPCs record (rpc_name, request) tuples and use actor_state as backing store.
        self.actor_requests: List[Tuple[str, Message]] = []
        self.actor_state: Dict[Tuple[str, str, str], bytes] = {}
        # SubscribeActorEventsAlpha1: one plan is consumed per stream connection. Each plan is a
        # dict with 'rounds' (lists of SubscribeActorEventsResponseAlpha1 pushed per round, the
        # server reads one correlated reply per pushed message before the next round) and 'end'
        # ('abort' simulates a sidecar drop, 'eof' closes cleanly, 'hold' keeps the stream open
        # until the client goes away). 'gate' delays the first round, 'unanswered' get no replies.
        self.actor_stream_plans: List[Dict[str, Any]] = []
        self.actor_stream_initials: List[api_v1.SubscribeActorEventsRequestInitialAlpha1] = []
        self.actor_stream_replies: List[api_v1.SubscribeActorEventsRequestAlpha1] = []
        # SubscribeConfigurationAlpha1: one plan is consumed per stream connection. Each plan is a
        # dict with 'id' (subscription id sent in the first response), 'updates' (list of
        # {key: value} dicts pushed after the first response), and 'end' ('abort' fails the
        # stream with 'code' (default UNAVAILABLE), 'eof' closes cleanly, 'hold' keeps the stream
        # open until the id is unsubscribed or the client goes away). 'reject' fails the call with
        # that status code before any response is sent. 'wait' (a threading.Event) delays the
        # 'end' behaviour until the event is set. 'wait_before_id' (a threading.Event) keeps the
        # stream open without sending anything, not even the id, until the event is set or the
        # client goes away.
        self.config_stream_plans: List[Dict[str, Any]] = []
        self.config_subscribe_requests: List[api_v1.SubscribeConfigurationRequest] = []
        self.config_unsubscribe_requests: List[api_v1.UnsubscribeConfigurationRequest] = []
        self._config_unsubscribed: set = set()
        # Ids of SubscribeConfigurationAlpha1 streams that are open; like daprd,
        # UnsubscribeConfiguration returns ok=False for any other id.
        self._config_active_ids: set = set()
        self._config_lock = threading.Lock()
        # GetConfiguration: when config_values is set, it returns those values (for the
        # requested keys, or all of them if no keys are given) instead of the default
        # 'value' for every key; config_get_error makes it fail with that status code.
        self.config_values: Optional[Dict[str, str]] = None
        self.config_get_error: Optional[grpc.StatusCode] = None
        self.config_get_requests: List[api_v1.GetConfigurationRequest] = []
        # SubscribeTopicEventsAlpha1: one status code is popped per stream connection, which then
        # fails right after the initial response (OK ends it cleanly). IDs of acked events are
        # recorded in order, and with the response status in topic_stream_responses.
        self.topic_stream_failures: List[grpc.StatusCode] = []
        self.topic_stream_acks: List[str] = []
        self.topic_stream_responses: List[Tuple[str, int]] = []

    def set_bulk_publish_unimplemented_on_stable_next(self) -> None:
        """Make the next BulkPublishEvent (stable) call return UNIMPLEMENTED.

        BulkPublishEventAlpha1 is unchanged, so clients can fall back to Alpha1 and succeed.
        Useful for testing the UNIMPLEMENTED fallback path in publish_events.
        """
        self._bulk_publish_stable_unimplemented_next = True

    def set_bulk_publish_failed_entries_on_next_call(
        self, failed_entry_count: int = 1, error_message: str = 'simulated failure'
    ) -> None:
        """Configure the next BulkPublishEvent/BulkPublishEventAlpha1 call to return failed entries.

        The first failed_entry_count entries from the request will be reported as failed.
        Useful for testing BulkPublishResponse with non-empty failed_entries.
        """
        self._bulk_publish_fail_next = (failed_entry_count, error_message)

    def start(self):
        self._start(self._grpc_server.add_insecure_port, secure=False)

    def start_secure(self):
        self._secure = True
        try:
            GrpcCerts.create_certificates()
            with open(GrpcCerts.get_pk_path(), 'rb') as private_key_file:
                private_key_content = private_key_file.read()
            with open(GrpcCerts.get_cert_path(), 'rb') as certificate_chain_file:
                certificate_chain_content = certificate_chain_file.read()
            credentials = grpc.ssl_server_credentials(
                [(private_key_content, certificate_chain_content)]
            )
        except BaseException:
            self._shutdown()
            raise

        self._start(lambda address: self._grpc_server.add_secure_port(address, credentials), True)

    def _start(self, add_port: Callable[[str], int], secure: bool) -> None:
        """Bind and start the gRPC server, then the HTTP server. If any step fails,
        release everything that was opened and re-raise, so a failed setUpClass (after
        which unittest skips tearDownClass) does not leave a listening socket behind."""
        try:
            bound_port = add_port(f'[::]:{self.grpc_port}')
            if not bound_port:
                # Older grpc versions return 0 instead of raising when the bind fails.
                raise RuntimeError(f'Failed to bind to address [::]:{self.grpc_port}')
            self.grpc_port = bound_port
            self._grpc_server.start()

            self._http_server = FakeHttpServer(self.http_port)
            self.http_port = self._http_server.get_port()
            if secure:
                self._http_server.start_secure()
            else:
                self._http_server.start()
        except BaseException:
            self._shutdown()
            raise

    def stop(self):
        self._shutdown()

    def stop_secure(self):
        self._shutdown()

    def _shutdown(self) -> None:
        """Release the HTTP socket, the gRPC server and any generated certificates.
        Safe to call more than once."""
        if self._stopped:
            return
        self._stopped = True
        try:
            if self._http_server is not None:
                self._http_server.shutdown_server()
        finally:
            self._grpc_server.stop(None)
            if self._secure:
                GrpcCerts.delete_certificates()

    def raise_exception_on_next_call(self, exception):
        """
        Raise an exception on the next call to the server.
        Useful for testing error handling.
        @param exception:
        """
        self._next_exception = exception

    def check_for_exception(self, context):
        """
        Check if an exception was raised on the last call to the server.
        Useful for testing error handling.
        @return: The raised exception, or None if no exception was raised.
        """

        exception = self._next_exception
        self._next_exception = None

        if exception is None:
            return None

        context.abort_with_status(rpc_status.to_status(exception))

    def InvokeService(self, request, context) -> common_v1.InvokeResponse:
        headers = ()
        trailers = ()

        for k, v in context.invocation_metadata():
            headers = headers + (('h' + k, v),)
            trailers = trailers + (('t' + k, v),)

        resp = GrpcAny()
        content_type = ''

        if request.message.method == 'bytes':
            resp.value = request.message.data.value
            content_type = request.message.content_type
        else:
            resp = request.message.data

        context.send_initial_metadata(headers)
        context.set_trailing_metadata(trailers)

        return common_v1.InvokeResponse(data=resp, content_type=content_type)

    def InvokeBinding(self, request, context) -> api_v1.InvokeBindingResponse:
        headers = ()
        trailers = ()

        for k, v in request.metadata.items():
            headers = headers + (('h' + k, v),)
            trailers = trailers + (('t' + k, v),)

        resp_data = b'INVALID'
        metadata = {}

        if request.operation == 'create':
            resp_data = request.data
            metadata = request.metadata

        context.send_initial_metadata(headers)
        context.set_trailing_metadata(trailers)

        return api_v1.InvokeBindingResponse(data=resp_data, metadata=metadata)

    def PublishEvent(self, request, context):
        self.check_for_exception(context)

        headers = ()
        trailers = ()
        if request.topic:
            headers = headers + (('htopic', request.topic),)
            trailers = trailers + (('ttopic', request.topic),)
        if request.data:
            headers = headers + (('hdata', request.data),)
            trailers = trailers + (('hdata', request.data),)
        if request.data_content_type:
            headers = headers + (('data_content_type', request.data_content_type),)
            trailers = trailers + (('data_content_type', request.data_content_type),)
        if request.metadata['rawPayload']:
            headers = headers + (('metadata_raw_payload', request.metadata['rawPayload']),)
        if request.metadata['ttlInSeconds']:
            headers = headers + (('metadata_ttl_in_seconds', request.metadata['ttlInSeconds']),)

        context.send_initial_metadata(headers)
        context.set_trailing_metadata(trailers)
        return empty_pb2.Empty()

    def _bulk_publish_response(self, request) -> api_v1.BulkPublishResponse:
        self.bulk_publish_requests.append(request)
        if not self._bulk_publish_fail_next or not request.entries:
            return api_v1.BulkPublishResponse()
        count, error_message = self._bulk_publish_fail_next
        self._bulk_publish_fail_next = None
        failed = [
            api_v1.BulkPublishResponseFailedEntry(
                entry_id=entry.entry_id,
                error=error_message,
            )
            for entry in request.entries[:count]
        ]
        return api_v1.BulkPublishResponse(failedEntries=failed)

    def BulkPublishEvent(self, request, context):
        if self._bulk_publish_stable_unimplemented_next:
            self._bulk_publish_stable_unimplemented_next = False
            context.abort_with_status(
                rpc_status.to_status(
                    status_pb2.Status(
                        code=code_pb2.UNIMPLEMENTED,
                        message='BulkPublishEvent not implemented',
                    )
                )
            )
        self.check_for_exception(context)
        return self._bulk_publish_response(request)

    def BulkPublishEventAlpha1(self, request, context):
        self.check_for_exception(context)
        return self._bulk_publish_response(request)

    def SubscribeTopicEventsAlpha1(self, request_iterator, context):
        for request in request_iterator:
            if request.HasField('initial_request'):
                yield api_v1.SubscribeTopicEventsResponseAlpha1(
                    initial_response=api_v1.SubscribeTopicEventsResponseInitialAlpha1()
                )
                break

        if self.topic_stream_failures:
            failure_code = self.topic_stream_failures.pop(0)
            if failure_code == grpc.StatusCode.OK:
                return
            context.abort(failure_code, 'Simulated stream failure')

        extensions = struct_pb2.Struct()
        extensions.update({'field1': 'value1', 'field2': 42, 'field3': True})

        msg1 = appcallback_v1.TopicEventRequest(
            id='111',
            topic='TOPIC_A',
            data=b'hello2',
            source='app1',
            data_content_type='text/plain',
            type='com.example.type2',
            pubsub_name='pubsub',
            spec_version='1.0',
            extensions=extensions,
        )
        yield api_v1.SubscribeTopicEventsResponseAlpha1(event_message=msg1)

        for request in request_iterator:
            if request.HasField('event_processed'):
                self.topic_stream_acks.append(request.event_processed.id)
                self.topic_stream_responses.append(
                    (request.event_processed.id, request.event_processed.status.status)
                )
                break

        msg2 = appcallback_v1.TopicEventRequest(
            id='222',
            topic='TOPIC_A',
            data=b'{"a": 1}',
            source='app1',
            data_content_type='application/json',
            type='com.example.type2',
            pubsub_name='pubsub',
            spec_version='1.0',
            extensions=extensions,
        )
        yield api_v1.SubscribeTopicEventsResponseAlpha1(event_message=msg2)

        for request in request_iterator:
            if request.HasField('event_processed'):
                self.topic_stream_acks.append(request.event_processed.id)
                self.topic_stream_responses.append(
                    (request.event_processed.id, request.event_processed.status.status)
                )
                break

        # On the third message simulate a disconnection
        context.abort_with_status(
            rpc_status.to_status(
                status_pb2.Status(code=code_pb2.UNAVAILABLE, message='Simulated disconnection')
            )
        )

    def SubscribeActorEventsAlpha1(self, request_iterator, context):
        first = next(request_iterator)
        if not first.HasField('initial_request'):
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, 'expected initial_request')
        self.actor_stream_initials.append(first.initial_request)

        plan = self.actor_stream_plans.pop(0) if self.actor_stream_plans else {}
        if plan.get('reject') is not None:
            context.abort(plan['reject'], 'rejected by test plan')
        if plan.get('eof_before_ack'):
            # Close the stream cleanly without acking the registration,
            # simulating daprd dropping the stream mid-handshake.
            return

        yield api_v1.SubscribeActorEventsResponseAlpha1(
            initial_response=api_v1.SubscribeActorEventsResponseInitialAlpha1()
        )
        gate = plan.get('gate')
        if gate is not None:
            gate.wait(timeout=10)
        for round_messages in plan.get('rounds', []):
            for message in round_messages:
                yield message
            for _ in round_messages:
                self.actor_stream_replies.append(next(request_iterator))
        for message in plan.get('unanswered', []):
            yield message

        end_behavior = plan.get('end', 'hold')
        if end_behavior == 'abort':
            context.abort_with_status(
                rpc_status.to_status(
                    status_pb2.Status(code=code_pb2.UNAVAILABLE, message='Simulated disconnection')
                )
            )
        elif end_behavior == 'hold':
            # Drain late replies until the client cancels or closes the stream.
            for request in request_iterator:
                self.actor_stream_replies.append(request)

    def InvokeActor(self, request, context):
        self.check_for_exception(context)
        self.actor_requests.append(('InvokeActor', request))
        return api_v1.InvokeActorResponse(data=request.data)

    def GetActorState(self, request, context):
        self.check_for_exception(context)
        self.actor_requests.append(('GetActorState', request))
        key = (request.actor_type, request.actor_id, request.key)
        return api_v1.GetActorStateResponse(data=self.actor_state.get(key, b''))

    def ExecuteActorStateTransaction(self, request, context):
        self.check_for_exception(context)
        self.actor_requests.append(('ExecuteActorStateTransaction', request))
        for operation in request.operations:
            key = (request.actor_type, request.actor_id, operation.key)
            if operation.operationType == 'delete':
                self.actor_state.pop(key, None)
            else:
                self.actor_state[key] = operation.value.value
        return empty_pb2.Empty()

    def RegisterActorReminder(self, request, context):
        self.check_for_exception(context)
        self.actor_requests.append(('RegisterActorReminder', request))
        return empty_pb2.Empty()

    def UnregisterActorReminder(self, request, context):
        self.check_for_exception(context)
        self.actor_requests.append(('UnregisterActorReminder', request))
        return empty_pb2.Empty()

    def RegisterActorTimer(self, request, context):
        self.check_for_exception(context)
        self.actor_requests.append(('RegisterActorTimer', request))
        return empty_pb2.Empty()

    def UnregisterActorTimer(self, request, context):
        self.check_for_exception(context)
        self.actor_requests.append(('UnregisterActorTimer', request))
        return empty_pb2.Empty()

    def SaveState(self, request, context):
        self.check_for_exception(context)

        headers = ()
        trailers = ()
        for state in request.states:
            data = state.value
            if state.metadata['capitalize']:
                data = to_bytes(data.decode('utf-8').capitalize())
            if state.HasField('etag'):
                self.store[state.key] = (data, state.etag.value)
            else:
                self.store[state.key] = (data, 'ETAG_WAS_NONE')

        context.send_initial_metadata(headers)
        context.set_trailing_metadata(trailers)
        return empty_pb2.Empty()

    def ExecuteStateTransaction(self, request, context):
        self.check_for_exception(context)

        headers = ()
        trailers = ()
        self.transaction_operation_metadata = {}
        for operation in request.operations:
            self.transaction_operation_metadata[operation.request.key] = dict(
                operation.request.metadata
            )
            if operation.operationType == 'delete':
                del self.store[operation.request.key]
            else:
                etag = 'ETAG_WAS_NONE'
                if operation.request.HasField('etag'):
                    etag = operation.request.etag.value
                self.store[operation.request.key] = (operation.request.value, etag)

        context.send_initial_metadata(headers)
        context.set_trailing_metadata(trailers)
        return empty_pb2.Empty()

    def GetState(self, request, context):
        self.check_for_exception(context)
        self.last_get_state_consistency = request.consistency

        key = request.key
        if key not in self.store:
            return empty_pb2.Empty()
        else:
            data, etag = self.store[key]
            if request.metadata['upper']:
                data = to_bytes(data.decode('utf-8').upper())
            return api_v1.GetStateResponse(data=data, etag=etag)

    def GetBulkState(self, request, context):
        self.check_for_exception(context)

        items = []
        for key in request.keys:
            req = api_v1.GetStateRequest(store_name=request.store_name, key=key)
            res = self.GetState(req, context)
            data = res.data
            etag = res.etag
            if request.metadata['upper']:
                data = to_bytes(data.decode('utf-8').upper())
            items.append(api_v1.BulkStateItem(key=key, etag=etag, data=data))
        return api_v1.GetBulkStateResponse(items=items)

    def DeleteState(self, request, context):
        self.check_for_exception(context)

        headers = ()
        trailers = ()
        key = request.key
        if key in self.store:
            del self.store[key]
        else:
            if request.metadata['must_delete']:
                raise ValueError('delete failed')

        context.send_initial_metadata(headers)
        context.set_trailing_metadata(trailers)
        return empty_pb2.Empty()

    def GetSecret(self, request, context) -> api_v1.GetSecretResponse:
        headers = ()
        trailers = ()

        key = request.key

        headers = headers + (('keyh', key),)
        trailers = trailers + (('keyt', key),)

        resp = {key: 'val'}

        context.send_initial_metadata(headers)
        context.set_trailing_metadata(trailers)

        return api_v1.GetSecretResponse(data=resp)

    def GetBulkSecret(self, request, context) -> api_v1.GetBulkSecretResponse:
        headers = ()
        trailers = ()

        headers = headers + (('keyh', 'bulk'),)
        trailers = trailers + (('keyt', 'bulk'),)

        resp = {'keya': api_v1.SecretResponse(secrets={'keyb': 'val'})}

        context.send_initial_metadata(headers)
        context.set_trailing_metadata(trailers)

        return api_v1.GetBulkSecretResponse(data=resp)

    def GetConfiguration(self, request, context):
        with self._config_lock:
            self.config_get_requests.append(request)
            values = None if self.config_values is None else dict(self.config_values)
            get_error = self.config_get_error
        if get_error is not None:
            context.abort(get_error, 'GetConfiguration failed by test setting')
        items = dict()
        if values is not None:
            for key, value in values.items():
                if not request.keys or key in request.keys:
                    items[key] = ConfigurationItem(value=value, version='2')
            return api_v1.GetConfigurationResponse(items=items)
        for key in request.keys:
            items[str(key)] = ConfigurationItem(value='value', version='1.5.0')
        return api_v1.GetConfigurationResponse(items=items)

    def SubscribeConfiguration(self, request, context):
        items = []
        for key in request.keys:
            item = {'key': key, 'value': 'value', 'version': '1.5.0', 'metadata': {}}
            items.append(item)
        response = {items: items}
        responses = []
        responses.append(response)
        return api_v1.SubscribeConfigurationResponse(responses=responses)

    def SubscribeConfigurationAlpha1(self, request, context):
        with self._config_lock:
            self.config_subscribe_requests.append(request)
            plan = self.config_stream_plans.pop(0) if self.config_stream_plans else {}
        if plan.get('reject') is not None:
            context.abort(plan['reject'], 'rejected by test plan')
        sub_id = plan.get('id', 'sub-id')
        id_gate = plan.get('wait_before_id')
        if id_gate is not None:
            while not id_gate.is_set():
                if not context.is_active():
                    return
                id_gate.wait(0.01)
        with self._config_lock:
            self._config_active_ids.add(sub_id)
        try:
            yield api_v1.SubscribeConfigurationResponse(id=sub_id)
            for update in plan.get('updates', []):
                items = {
                    key: ConfigurationItem(value=value, version='1')
                    for key, value in update.items()
                }
                yield api_v1.SubscribeConfigurationResponse(id=sub_id, items=items)

            gate = plan.get('wait')
            if gate is not None:
                # Hold the stream open until the test sets this threading.Event.
                gate.wait(timeout=10)
            end_behavior = plan.get('end', 'hold')
            if end_behavior == 'abort':
                context.abort(
                    plan.get('code', grpc.StatusCode.UNAVAILABLE), 'simulated disconnection'
                )
            elif end_behavior == 'hold':
                while context.is_active():
                    with self._config_lock:
                        if sub_id in self._config_unsubscribed:
                            return
                    time.sleep(0.01)
        finally:
            with self._config_lock:
                self._config_active_ids.discard(sub_id)

    def UnsubscribeConfiguration(self, request, context):
        with self._config_lock:
            self.config_unsubscribe_requests.append(request)
            if request.id not in self._config_active_ids:
                return api_v1.UnsubscribeConfigurationResponse(
                    ok=False, message=f'subscription {request.id} does not exist'
                )
            self._config_active_ids.discard(request.id)
            self._config_unsubscribed.add(request.id)
        return api_v1.UnsubscribeConfigurationResponse(ok=True)

    def QueryStateAlpha1(self, request, context):
        self.check_for_exception(context)

        items = [
            api_v1.QueryStateItem(key=str(key), data=bytes('value of ' + str(key), 'UTF-8'))
            for key in range(1, 11)
        ]
        query = json.loads(request.query)

        tokenIndex = 1
        if 'page' in query:
            if 'token' in query['page']:
                # For testing purposes, we return a token that is the same as the key
                tokenIndex = int(query['page']['token'])
                items = items[tokenIndex - 1 :]
            if 'limit' in query['page']:
                limit = int(query['page']['limit'])
                if len(items) > limit:
                    items = items[:limit]
                tokenIndex = tokenIndex + len(items)

        return api_v1.QueryStateResponse(results=items, token=str(tokenIndex))

    def TryLockAlpha1(self, request: api_v1.TryLockRequest, context):
        lock_id = (request.store_name, request.resource_id)

        if lock_id not in self.locks_to_owner:
            self.locks_to_owner[lock_id] = request.lock_owner
            return api_v1.TryLockResponse(success=True)
        else:
            # Lock already acquired
            return api_v1.TryLockResponse(success=False)

    def UnlockAlpha1(self, request: api_v1.UnlockRequest, context):
        lock_id = (request.store_name, request.resource_id)

        if lock_id not in self.locks_to_owner:
            return api_v1.UnlockResponse(status=api_v1.UnlockResponse.Status.LOCK_DOES_NOT_EXIST)
        elif self.locks_to_owner[lock_id] == request.lock_owner:
            del self.locks_to_owner[lock_id]
            return api_v1.UnlockResponse(status=api_v1.UnlockResponse.Status.SUCCESS)
        else:
            return api_v1.UnlockResponse(status=api_v1.UnlockResponse.Status.LOCK_BELONGS_TO_OTHERS)

    def EncryptAlpha1(self, requests: api_v1.EncryptRequest, context):
        for req in requests:
            # mock encrypt operation by uppercasing the data
            req.payload.data = req.payload.data.upper()
            yield api_v1.EncryptResponse(payload=req.payload)

    def DecryptAlpha1(self, requests: api_v1.DecryptRequest, context):
        for req in requests:
            # mock decrypt operation by lowercasing the data
            req.payload.data = req.payload.data.lower()
            yield api_v1.DecryptResponse(payload=req.payload)

    def GetMetadata(self, request, context):
        self.check_for_exception(context)

        return api_v1.GetMetadataResponse(
            id='myapp',
            active_actors_count=[
                api_v1.ActiveActorsCount(
                    type='Nichelle Nichols',
                    count=1,
                ),
            ],
            registered_components=[
                api_v1.RegisteredComponents(
                    name='lockstore',
                    type='lock.redis',
                    version='',
                    # Missing capabilities definition,
                ),
                api_v1.RegisteredComponents(
                    name='pubsub', type='pubsub.redis', version='v1', capabilities=[]
                ),
                api_v1.RegisteredComponents(
                    name='statestore',
                    type='state.redis',
                    version='v1',
                    capabilities=[
                        'ETAG',
                        'TRANSACTIONAL',
                        'ACTOR',
                    ],
                ),
            ],
            extended_metadata=self.metadata,
            runtime_version=self.runtime_version,
        )

    def ConverseAlpha1(self, request, context):
        """Mock implementation of the ConverseAlpha1 endpoint."""
        self.check_for_exception(context)

        # Echo back the input messages as outputs
        outputs = []
        for input in request.inputs:
            result = f'Response to: {input.content}'
            outputs.append(api_v1.ConversationResult(result=result, parameters={}))

        return api_v1.ConversationResponse(contextID=request.contextID, outputs=outputs)

    def ConverseAlpha2(self, request, context):
        """Mock implementation of the ConverseAlpha2 endpoint."""
        self.check_for_exception(context)

        # Process inputs and create responses with choices structure
        outputs = []
        for input_idx, input in enumerate(request.inputs):
            choices = []

            # Process each message in the input
            for msg_idx, message in enumerate(input.messages):
                response_content = ''
                tool_calls = []

                # Extract content based on message type
                if message.HasField('of_user'):
                    if message.of_user.content:
                        response_content = f'Response to user: {message.of_user.content[0].text}'
                elif message.HasField('of_system'):
                    if message.of_system.content:
                        response_content = (
                            f'System acknowledged: {message.of_system.content[0].text}'
                        )
                elif message.HasField('of_assistant'):
                    if message.of_assistant.content:
                        response_content = (
                            f'Assistant continued: {message.of_assistant.content[0].text}'
                        )
                elif message.HasField('of_developer'):
                    if message.of_developer.content:
                        response_content = (
                            f'Developer note processed: {message.of_developer.content[0].text}'
                        )
                elif message.HasField('of_tool'):
                    if message.of_tool.content:
                        response_content = (
                            f'Tool result processed: {message.of_tool.content[0].text}'
                        )

                # Check if tools are available and simulate tool calling
                if request.tools and response_content and 'weather' in response_content.lower():
                    # Simulate a tool call for weather requests
                    for tool in request.tools:
                        if tool.function and 'weather' in tool.function.name.lower():
                            tool_call = api_v1.ConversationToolCalls(
                                id=f'call_{input_idx}_{msg_idx}',
                                function=api_v1.ConversationToolCallsOfFunction(
                                    name=tool.function.name,
                                    arguments='{"location": "San Francisco", "unit": "celsius"}',
                                ),
                            )
                            tool_calls.append(tool_call)
                            response_content = "I'll check the weather for you."
                            break

                # Create result message
                result_message = api_v1.ConversationResultMessage(
                    content=response_content, tool_calls=tool_calls
                )

                # Create choice
                finish_reason = 'tool_calls' if tool_calls else 'stop'
                choice = api_v1.ConversationResultChoices(
                    finish_reason=finish_reason, index=msg_idx, message=result_message
                )
                choices.append(choice)

            # Create result for this input
            result = api_v1.ConversationResultAlpha2(choices=choices)
            if hasattr(result, 'model'):
                result.model = 'test-llm'
            if hasattr(result, 'usage'):
                try:
                    usage_cls = getattr(api_v1, 'ConversationResultAlpha2CompletionUsage', None)
                    if usage_cls is not None:
                        u = usage_cls(
                            completion_tokens=10,
                            prompt_tokens=5,
                            total_tokens=15,
                        )
                        result.usage.CopyFrom(u)
                except Exception:
                    pass
            outputs.append(result)

        return api_v1.ConversationResponseAlpha2(
            context_id=request.context_id if request.HasField('context_id') else None,
            outputs=outputs,
        )

    def _reject_if_alpha_only(self, context):
        """Aborts with UNIMPLEMENTED when emulating a pre-1.18 sidecar."""
        if self.jobs_alpha_only:
            context.abort(grpc.StatusCode.UNIMPLEMENTED, 'stable Jobs API not implemented')

    def _schedule_job(self, request, context):
        self.check_for_exception(context)

        if not request.job.name:
            raise ValueError('Job name is required')

        if not request.job.schedule and not request.job.due_time:
            raise ValueError('Schedule is empty')

        self.jobs[request.job.name] = request.job
        self.job_overwrites[request.job.name] = request.overwrite

        return api_v1.ScheduleJobResponse()

    def _get_job(self, request, context):
        self.check_for_exception(context)

        if not request.name:
            raise ValueError('Job name is required')

        if request.name not in self.jobs:
            raise Exception(f'Job "{request.name}" not found')

        return api_v1.GetJobResponse(job=self.jobs[request.name])

    def _delete_job(self, request, context):
        self.check_for_exception(context)

        if not request.name:
            raise ValueError('Job name is required')

        if request.name in self.jobs:
            del self.jobs[request.name]

        return api_v1.DeleteJobResponse()

    def ScheduleJob(self, request, context):
        self._reject_if_alpha_only(context)
        return self._schedule_job(request, context)

    def GetJob(self, request, context):
        self._reject_if_alpha_only(context)
        return self._get_job(request, context)

    def DeleteJob(self, request, context):
        self._reject_if_alpha_only(context)
        return self._delete_job(request, context)

    def ScheduleJobAlpha1(self, request, context):
        return self._schedule_job(request, context)

    def GetJobAlpha1(self, request, context):
        return self._get_job(request, context)

    def DeleteJobAlpha1(self, request, context):
        return self._delete_job(request, context)

    def SetMetadata(self, request: api_v1.SetMetadataRequest, context):
        self.metadata[request.key] = request.value
        return empty_pb2.Empty()

    def Shutdown(self, request, context):
        self.shutdown_received = True
        return empty_pb2.Empty()
