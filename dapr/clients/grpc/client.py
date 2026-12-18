# -*- coding: utf-8 -*-

"""
Copyright 2023 The Dapr Authors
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

import logging
import socket
import threading
import time
import weakref
from typing import Any, BinaryIO, Callable, Dict, List, Optional, Sequence, Text, Tuple, Union
from urllib.parse import urlencode
from warnings import warn

import grpc  # type: ignore
from google.protobuf.any_pb2 import Any as GrpcAny
from google.protobuf.duration_pb2 import Duration as GrpcDuration
from google.protobuf.empty_pb2 import Empty as GrpcEmpty
from google.protobuf.message import Message as GrpcMessage
from google.protobuf.struct_pb2 import Struct as GrpcStruct
from grpc import (  # type: ignore
    RpcError,
    StatusCode,
    StreamStreamClientInterceptor,
    StreamUnaryClientInterceptor,
    UnaryStreamClientInterceptor,
    UnaryUnaryClientInterceptor,
)
from typing_extensions import Self

from dapr.clients.exceptions import DaprGrpcError, DaprInternalError
from dapr.clients.grpc import conversation
from dapr.clients.grpc._binarystore import (
    DEFAULT_CHUNK_SIZE,
    BinaryFileResponse,
    _BinaryFileUpload,
    resolve_timeout,
    validate_names,
)
from dapr.clients.grpc._crypto import DecryptOptions, EncryptOptions
from dapr.clients.grpc._helpers import (
    MetadataTuple,
    convert_dict_to_grpc_dict_of_any,
    convert_value_to_struct,
    set_default_grpc_dns_resolver,
    to_bytes,
    validateNotBlankString,
    validateNotNone,
)
from dapr.clients.grpc._jobs import Job
from dapr.clients.grpc._request import (
    BindingRequest,
    BulkPublishEntry,
    DecryptRequestIterator,
    EncryptRequestIterator,
    InvokeMethodRequest,
    TransactionalStateOperation,
    to_bulk_publish_entries,
)
from dapr.clients.grpc._response import (
    BindingResponse,
    BulkPublishResponse,
    BulkPublishResponseFailedEntry,
    BulkStateItem,
    BulkStatesResponse,
    ConfigurationResponse,
    ConfigurationWatcher,
    DaprResponse,
    DecryptResponse,
    EncryptResponse,
    GetBulkSecretResponse,
    GetMetadataResponse,
    GetSecretResponse,
    InvokeMethodResponse,
    MetadataMCPServer,
    QueryResponse,
    QueryResponseItem,
    RegisteredComponents,
    StateResponse,
    TopicEventResponse,
    TryLockResponse,
    UnlockResponse,
    UnlockResponseStatus,
)
from dapr.clients.grpc._state import Consistency, StateItem, StateOptions
from dapr.clients.grpc.interceptors import DaprClientInterceptor, DaprClientTimeoutInterceptor
from dapr.clients.grpc.subscription import StreamInactiveError, Subscription
from dapr.clients.health import DaprHealth
from dapr.clients.retry import RetryPolicy
from dapr.common.pubsub.subscription import StreamCancelledError
from dapr.conf import settings
from dapr.conf.helpers import GrpcEndpoint
from dapr.proto import api_service_v1, api_v1, common_v1
from dapr.proto.runtime.v1 import binarystore_pb2 as binary_v1
from dapr.version import __version__

logger = logging.getLogger(__name__)

SUBSCRIPTION_CLOSE_TIMEOUT_SECONDS = 5
SUBSCRIPTION_RECONNECT_BACKOFF_SECONDS = 5


class DaprGrpcClient:
    """The convenient layer implementation of Dapr gRPC APIs.

    This provides the wrappers and helpers to allows developers to use Dapr runtime gRPC API
    easily and consistently.

    Examples:

        >>> from dapr.clients import DaprClient
        >>> d = DaprClient()
        >>> resp = d.invoke_method('callee', 'method', b'data')

    With context manager and custom message size limit:

        >>> from dapr.clients import DaprClient
        >>> MAX = 64 * 1024 * 1024 # 64MB
        >>> with DaprClient(max_grpc_message_length=MAX) as d:
        ...     resp = d.invoke_method('callee', 'method', b'data')
    """

    def __init__(
        self,
        address: Optional[str] = None,
        interceptors: Optional[
            List[
                Union[
                    UnaryUnaryClientInterceptor,
                    UnaryStreamClientInterceptor,
                    StreamUnaryClientInterceptor,
                    StreamStreamClientInterceptor,
                ]
            ]
        ] = None,
        max_grpc_message_length: Optional[int] = None,
        retry_policy: Optional[RetryPolicy] = None,
    ):
        """Connects to Dapr Runtime and initializes gRPC client stub.

        Args:
            address (str, optional): Dapr Runtime gRPC endpoint address.
            interceptors (list of UnaryUnaryClientInterceptor or
                UnaryStreamClientInterceptor or
                StreamUnaryClientInterceptor or
                StreamStreamClientInterceptor, optional): gRPC interceptors.
            max_grpc_message_length (int, optional): The maximum grpc send and receive
                message length in bytes. When omitted, the env var
                ``DAPR_GRPC_MAX_INBOUND_MESSAGE_SIZE_BYTES`` is consulted to set the
                receive limit (matches the Java SDK property of the same name).
            retry_policy (RetryPolicy optional): Specifies retry behaviour
        """
        # Active configuration subscriptions, keyed by (store_name, id returned to the caller).
        self._config_watchers: Dict[Tuple[str, str], ConfigurationWatcher] = {}
        self._config_watchers_lock = threading.Lock()
        DaprHealth.wait_for_sidecar()
        self.retry_policy = retry_policy or RetryPolicy()

        useragent = f'dapr-sdk-python/{__version__}'
        options = [('grpc.primary_user_agent', useragent)]
        if max_grpc_message_length:
            options.append(('grpc.max_send_message_length', max_grpc_message_length))  # type: ignore
            options.append(('grpc.max_receive_message_length', max_grpc_message_length))  # type: ignore
        elif settings.DAPR_GRPC_MAX_INBOUND_MESSAGE_SIZE_BYTES:
            options.append(
                (
                    'grpc.max_receive_message_length',
                    settings.DAPR_GRPC_MAX_INBOUND_MESSAGE_SIZE_BYTES,
                )  # type: ignore
            )

        if not address:
            address = settings.DAPR_GRPC_ENDPOINT or (
                f'{settings.DAPR_RUNTIME_HOST}:{settings.DAPR_GRPC_PORT}'
            )

        try:
            self._uri = GrpcEndpoint(address)
        except ValueError as error:
            raise DaprInternalError(f'{error}') from error

        set_default_grpc_dns_resolver()

        if self._uri.tls:
            self._channel = grpc.secure_channel(  # type: ignore
                self._uri.endpoint,
                self.get_credentials(),
                options=options,
            )
        else:
            self._channel = grpc.insecure_channel(  # type: ignore
                self._uri.endpoint,
                options=options,
            )

        self._channel = grpc.intercept_channel(self._channel, DaprClientTimeoutInterceptor())  # type: ignore

        if settings.DAPR_API_TOKEN:
            api_token_interceptor = DaprClientInterceptor(
                [
                    ('dapr-api-token', settings.DAPR_API_TOKEN),
                ]
            )
            self._channel = grpc.intercept_channel(  # type: ignore
                self._channel, api_token_interceptor
            )
        if interceptors:
            self._channel = grpc.intercept_channel(  # type: ignore
                self._channel, *interceptors
            )

        self._stub = api_service_v1.DaprStub(self._channel)

    @staticmethod
    def get_credentials():
        # This method is used (overwritten) from tests
        # to return credentials for self-signed certificates
        return grpc.ssl_channel_credentials()  # type: ignore

    def close(self):
        """Closes Dapr runtime gRPC channel."""
        watchers = self._take_config_watchers()
        for watcher in watchers:
            watcher.request_stop()
            watcher.cancel_stream()
        # Closing the channel ends any stream the watchers could not cancel themselves.
        if hasattr(self, '_channel') and self._channel:
            self._channel.close()
        for watcher in watchers:
            watcher.join()

    def _take_config_watchers(self) -> List[ConfigurationWatcher]:
        lock = getattr(self, '_config_watchers_lock', None)
        if lock is None:
            return []
        with lock:
            watchers = list(self._config_watchers.values())
            self._config_watchers = {}
        return watchers

    def __del__(self):
        self.close()

    def __enter__(self) -> Self:  # type: ignore
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    @staticmethod
    def _get_http_extension(
        http_verb: str, http_querystring: Optional[MetadataTuple] = None
    ) -> common_v1.HTTPExtension:  # type: ignore
        verb = common_v1.HTTPExtension.Verb.Value(http_verb)  # type: ignore
        http_ext = common_v1.HTTPExtension(verb=verb)
        if http_querystring is not None and len(http_querystring):
            http_ext.querystring = urlencode(http_querystring)
        return http_ext

    def invoke_method(
        self,
        app_id: str,
        method_name: str,
        data: Union[bytes, str, GrpcMessage] = '',
        content_type: Optional[str] = None,
        metadata: Optional[MetadataTuple] = None,
        http_verb: Optional[str] = None,
        http_querystring: Optional[MetadataTuple] = None,
        timeout: Optional[int] = None,
    ) -> InvokeMethodResponse:
        """Invokes the target service to call method.

        This can invoke the specified target service to call method with bytes array data or
        custom protocol buffer message. If your callee application uses http appcallback,
        http_verb and http_querystring must be specified. Otherwise, Dapr runtime will return
        error.

        The example calls `callee` service with bytes data, which implements grpc appcallback:

            from dapr.clients import DaprClient

            with DaprClient() as d:
                resp = d.invoke_method(
                    app_id='callee',
                    method_name='method',
                    data=b'message',
                    content_type='text/plain',
                )

                # resp.content includes the content in bytes.
                # resp.content_type specifies the content type of resp.content.
                # Thus, resp.content can be deserialized properly.

        When sending custom protocol buffer message object, it doesn't requires content_type:

            from dapr.clients import DaprClient

            req_data = dapr_example_v1.CustomRequestMessage(data='custom')

            with DaprClient() as d:
                resp = d.invoke_method(
                    app_id='callee',
                    method_name='method',
                    data=req_data,
                )
                # Create protocol buffer object
                resp_data = dapr_example_v1.CustomResponseMessage()
                # Deserialize to resp_data
                resp.unpack(resp_data)

        The example calls `callee` service which implements http appcallback:

            from dapr.clients import DaprClient

            with DaprClient() as d:
                resp = d.invoke_method(
                    app_id='callee',
                    method_name='method',
                    data=b'message',
                    content_type='text/plain',
                    http_verb='POST',
                    http_querystring=(
                        ('key1', 'value1'),
                    ),
                )

                # resp.content includes the content in bytes.
                # resp.content_type specifies the content type of resp.content.
                # Thus, resp.content can be deserialized properly.

        Args:
            app_id (str): the callee app id
            method (str): the method name which is called
            data (bytes or :obj:`google.protobuf.message.Message`, optional): bytes
                or Message for data which will be sent to app id
            metadata (tuple, optional, DEPRECATED): gRPC custom metadata
            http_verb (str, optional): http method verb to call HTTP callee application
            http_querystring (tuple, optional): the tuple to represent query string
            timeout (int, optional): request timeout in seconds

        Returns:
            :class:`InvokeMethodResponse` object returned from callee
        """
        warn(
            'invoke_method with protocol gRPC is deprecated. Use gRPC proxying instead.',
            DeprecationWarning,
            stacklevel=2,
        )
        if metadata is not None:
            warn(
                'metadata argument is deprecated. Dapr already intercepts API token headers '
                'and this is not needed.',
                DeprecationWarning,
                stacklevel=2,
            )

        req_data = InvokeMethodRequest(data, content_type)
        http_ext = None
        if http_verb:
            http_ext = self._get_http_extension(http_verb, http_querystring)

        content_type = ''
        if req_data.content_type:
            content_type = req_data.content_type
        req = api_v1.InvokeServiceRequest(
            id=app_id,
            message=common_v1.InvokeRequest(
                method=method_name,
                data=req_data.proto,
                content_type=content_type,
                http_extension=http_ext,
            ),
        )

        response, call = self.retry_policy.run_rpc(
            self._stub.InvokeService.with_call, req, metadata=metadata, timeout=timeout
        )

        resp_data = InvokeMethodResponse(response.data, response.content_type)
        resp_data.headers = call.initial_metadata()  # type: ignore
        return resp_data

    def invoke_binding(
        self,
        binding_name: str,
        operation: str,
        data: Union[bytes, str] = '',
        binding_metadata: Dict[str, str] = {},
        metadata: Optional[MetadataTuple] = None,
    ) -> BindingResponse:
        """Invokes the output binding with the specified operation.

        The data field takes any JSON serializable value and acts as the
        payload to be sent to the output binding. The metadata field is an
        array of key/value pairs and allows you to set binding specific metadata
        for each call. The operation field tells the Dapr binding which operation
        it should perform.

        The example calls output `binding` service with bytes data:

            from dapr.clients import DaprClient

            with DaprClient() as d:
                resp = d.invoke_binding(
                    binding_name = 'kafkaBinding',
                    operation = 'create',
                    data = b'message',
                )
                # resp.data includes the response data in bytes.

        Args:
            binding_name (str): the name of the binding as defined in the components
            operation (str): the operation to perform on the binding
            data (bytes or str, optional): bytes or str for data which will sent to the binding
            binding_metadata (dict, optional): Dapr metadata for output binding
            metadata (tuple, optional, DEPRECATED): gRPC custom metadata

        Returns:
            :class:`InvokeBindingResponse` object returned from binding
        """
        if metadata is not None:
            warn(
                'metadata argument is deprecated. Dapr already intercepts API token headers '
                'and this is not needed.',
                DeprecationWarning,
                stacklevel=2,
            )

        req_data = BindingRequest(data, binding_metadata)

        req = api_v1.InvokeBindingRequest(
            name=binding_name,
            data=req_data.data,
            metadata=req_data.binding_metadata,
            operation=operation,
        )

        response, call = self.retry_policy.run_rpc(
            self._stub.InvokeBinding.with_call, req, metadata=metadata
        )
        return BindingResponse(response.data, dict(response.metadata), call.initial_metadata())

    def publish_event(
        self,
        pubsub_name: str,
        topic_name: str,
        data: Union[bytes, str],
        publish_metadata: Dict[str, str] = {},
        metadata: Optional[MetadataTuple] = None,
        data_content_type: Optional[str] = None,
    ) -> DaprResponse:
        """Publish to a given topic.
        This publishes an event with bytes array or str data to a specified topic and
        specified pubsub component. The str data is encoded into bytes with default
        charset of utf-8. Custom metadata can be passed with the metadata field which
        will be passed on a gRPC metadata.

        The example publishes a byte array event to a topic:

            from dapr.clients import DaprClient
            with DaprClient() as d:
                resp = d.publish_event(
                    pubsub_name='pubsub_1',
                    topic_name='TOPIC_A',
                    data=b'message',
                    publish_metadata={'ttlInSeconds': '100', 'rawPayload': 'false'},
                )
                # resp.headers includes the gRPC initial metadata.

        Args:
            pubsub_name (str): the name of the pubsub component
            topic_name (str): the topic name to publish to
            data (bytes or str): bytes or str for data
            publish_metadata (Dict[str, str], optional): Dapr metadata per Pub/Sub message
            metadata (tuple, optional, DEPRECATED): gRPC custom metadata
            data_content_type: (str, optional): content type of the data payload

        Returns:
            :class:`DaprResponse` gRPC metadata returned from callee
        """
        if metadata is not None:
            warn(
                'metadata argument is deprecated. Dapr already intercepts API token headers '
                'and this is not needed.',
                DeprecationWarning,
                stacklevel=2,
            )

        if not isinstance(data, bytes) and not isinstance(data, str):
            raise ValueError(f'invalid type for data {type(data)}')

        req_data: bytes
        if isinstance(data, bytes):
            req_data = data
        else:
            if isinstance(data, str):
                req_data = data.encode('utf-8')

        content_type = ''
        if data_content_type:
            content_type = data_content_type
        req = api_v1.PublishEventRequest(
            pubsub_name=pubsub_name,
            topic=topic_name,
            data=req_data,
            data_content_type=content_type,
            metadata=publish_metadata,
        )

        try:
            # response is google.protobuf.Empty
            _, call = self.retry_policy.run_rpc(
                self._stub.PublishEvent.with_call, req, metadata=metadata
            )
        except RpcError as err:
            raise DaprGrpcError(err) from err

        return DaprResponse(call.initial_metadata())

    def publish_events(
        self,
        pubsub_name: str,
        topic_name: str,
        data: Sequence[Union[bytes, str, BulkPublishEntry]],
        publish_metadata: Dict[str, str] = {},
        data_content_type: Optional[str] = None,
    ) -> BulkPublishResponse:
        """Bulk publish multiple events to a given topic.
        This publishes multiple events to a specified topic and pubsub component.
        Each event can be bytes, str, or a :class:`BulkPublishEntry`. The str data is
        encoded into bytes with default charset of utf-8. Use :class:`BulkPublishEntry`
        to set metadata, a content type, or an entry ID on a single event.

        ``publish_metadata`` is sent with the request and also copied onto every entry, so
        keys such as ``ttlInSeconds`` apply to each event. Entry metadata overrides it.

        The example publishes multiple string events to a topic:

            from dapr.clients import DaprClient
            with DaprClient() as d:
                resp = d.publish_events(
                    pubsub_name='pubsub_1',
                    topic_name='TOPIC_A',
                    data=['message1', 'message2', 'message3'],
                    data_content_type='text/plain',
                )
                # resp.failed_entries includes any entries that failed to publish.

        The example sets a partition key on each event:

            from dapr.clients import BulkPublishEntry, DaprClient
            with DaprClient() as d:
                resp = d.publish_events(
                    pubsub_name='pubsub_1',
                    topic_name='TOPIC_A',
                    data=[
                        BulkPublishEntry(event='{"n": 1}', metadata={'partitionKey': 'a'}),
                        BulkPublishEntry(event='{"n": 2}', metadata={'partitionKey': 'b'}),
                    ],
                    data_content_type='application/json',
                )

        Args:
            pubsub_name (str): the name of the pubsub component
            topic_name (str): the topic name to publish to
            data (Sequence[Union[bytes, str, BulkPublishEntry]]): sequence of events to
                publish; each event must be bytes, str, or BulkPublishEntry
            publish_metadata (Dict[str, str], optional): Dapr metadata for the
                bulk publish request, applied to every entry
            data_content_type (str, optional): content type of the event data, used for
                entries that set no content type of their own

        Returns:
            :class:`BulkPublishResponse` with any failed entries
        """
        entries = to_bulk_publish_entries(data, publish_metadata, data_content_type)

        req = api_v1.BulkPublishRequest(
            pubsub_name=pubsub_name,
            topic=topic_name,
            entries=entries,
            metadata=publish_metadata,
        )

        try:
            response, call = self.retry_policy.run_rpc(self._stub.BulkPublishEvent.with_call, req)
        except RpcError as err:
            if err.code() == StatusCode.UNIMPLEMENTED:
                try:
                    response, call = self.retry_policy.run_rpc(
                        self._stub.BulkPublishEventAlpha1.with_call, req
                    )
                except RpcError as err2:
                    raise DaprGrpcError(err2) from err2
            else:
                raise DaprGrpcError(err) from err

        failed_entries = [
            BulkPublishResponseFailedEntry(
                entry_id=entry.entry_id,
                error=entry.error,
            )
            for entry in response.failedEntries
        ]

        return BulkPublishResponse(
            failed_entries=failed_entries,
            headers=call.initial_metadata(),
        )

    def subscribe(
        self,
        pubsub_name: str,
        topic: str,
        metadata: Optional[MetadataTuple] = None,
        dead_letter_topic: Optional[str] = None,
    ) -> Subscription:
        """
        Subscribe to a topic with a bidirectional stream

        Args:
            pubsub_name (str): The name of the pubsub component.
            topic (str): The name of the topic.
            metadata (Optional[MetadataTuple]): Additional metadata for the subscription.
            dead_letter_topic (Optional[str]): Name of the dead-letter topic.

        Returns:
            Subscription: The Subscription object managing the stream.
        """
        subscription = Subscription(self._stub, pubsub_name, topic, metadata, dead_letter_topic)
        subscription.start()
        return subscription

    def subscribe_with_handler(
        self,
        pubsub_name: str,
        topic: str,
        handler_fn: Callable[..., TopicEventResponse],
        metadata: Optional[MetadataTuple] = None,
        dead_letter_topic: Optional[str] = None,
    ) -> Callable:
        """
        Subscribe to a topic with a bidirectional stream and a message handler function

        Args:
            pubsub_name (str): The name of the pubsub component.
            topic (str): The name of the topic.
            handler_fn (Callable[..., TopicEventResponse]): The function to call when a message is received.
            metadata (Optional[MetadataTuple]): Additional metadata for the subscription.
            dead_letter_topic (Optional[str]): Name of the dead-letter topic.

        Returns:
            Callable: Closes the subscription and waits up to SUBSCRIPTION_CLOSE_TIMEOUT_SECONDS
                for the handler thread to stop.
        """
        subscription = self.subscribe(pubsub_name, topic, metadata, dead_letter_topic)
        closed = threading.Event()

        def stream_messages(sub):
            while True:
                try:
                    for message in sub:
                        if message:
                            # Process the message
                            try:
                                response = handler_fn(message)
                            except Exception:
                                logger.exception('Subscription handler failed, retrying message')
                                subscription.respond_retry(message)
                                continue
                            if response:
                                subscription.respond(message, response.status)
                        else:
                            # No message received
                            continue

                except (StreamInactiveError, StreamCancelledError):
                    pass
                except Exception:
                    logger.warning(
                        'Subscription stream failed, reconnecting in %s seconds',
                        SUBSCRIPTION_RECONNECT_BACKOFF_SECONDS,
                        exc_info=True,
                    )
                    closed.wait(SUBSCRIPTION_RECONNECT_BACKOFF_SECONDS)
                if closed.is_set():
                    break
                # Reconnect via the subscription's own reconnect logic (which waits for the
                # sidecar to be healthy).
                try:
                    sub.reconnect_stream()
                except Exception:
                    # Sidecar still unavailable — back off before retrying
                    logger.warning(
                        'Subscription reconnect failed, retrying in %s seconds',
                        SUBSCRIPTION_RECONNECT_BACKOFF_SECONDS,
                        exc_info=True,
                    )
                    closed.wait(SUBSCRIPTION_RECONNECT_BACKOFF_SECONDS)

        def close_subscription():
            closed.set()
            subscription.close()
            if threading.current_thread() is not streaming_thread:
                streaming_thread.join(timeout=SUBSCRIPTION_CLOSE_TIMEOUT_SECONDS)
                if streaming_thread.is_alive():
                    logger.warning(
                        'Subscription handler thread still running %ss after close',
                        SUBSCRIPTION_CLOSE_TIMEOUT_SECONDS,
                    )

        streaming_thread = threading.Thread(target=stream_messages, args=(subscription,))
        streaming_thread.start()

        return close_subscription

    def get_state(
        self,
        store_name: str,
        key: str,
        state_metadata: Optional[Dict[str, str]] = dict(),
        metadata: Optional[MetadataTuple] = None,
        consistency: Optional[Consistency] = None,
    ) -> StateResponse:
        """Gets value from a statestore with a key

        The example gets value from a statestore:
            from dapr.clients import DaprClient
            with DaprClient() as d:
                resp = d.get_state(
                    store_name='state_store',
                    key='key_1',
                    state_metadata={"metakey": "metavalue"},
                )

        Args:
            store_name (str): the state store name to get from
            key (str): the key of the key-value pair to be gotten
            state_metadata (Dict[str, str], optional): Dapr metadata for state request
            metadata (tuple, optional, DEPRECATED): gRPC custom metadata
            consistency (Consistency, optional): read consistency to request from the
                state store. Defaults to the store's own default.

        Returns:
            :class:`StateResponse` gRPC metadata returned from callee
            and value obtained from the state store

        Raises:
            ValueError: if store_name is empty or consistency is not a Consistency value.
        """
        if metadata is not None:
            warn(
                'metadata argument is deprecated. Dapr already intercepts API token headers '
                'and this is not needed.',
                DeprecationWarning,
                stacklevel=2,
            )

        if not store_name or len(store_name) == 0 or len(store_name.strip()) == 0:
            raise ValueError('State store name cannot be empty')
        if consistency is not None and not isinstance(consistency, Consistency):
            raise ValueError('consistency must be a Consistency value, e.g. Consistency.strong')
        req = api_v1.GetStateRequest(
            store_name=store_name,
            key=key,
            metadata=state_metadata,
            consistency=(consistency or Consistency.unspecified).value,
        )
        try:
            response, call = self.retry_policy.run_rpc(
                self._stub.GetState.with_call, req, metadata=metadata
            )
            return StateResponse(
                data=response.data, etag=response.etag, headers=call.initial_metadata()
            )
        except RpcError as err:
            raise DaprGrpcError(err) from err

    def get_bulk_state(
        self,
        store_name: str,
        keys: Sequence[str],
        parallelism: int = 1,
        states_metadata: Optional[Dict[str, str]] = dict(),
        metadata: Optional[MetadataTuple] = None,
    ) -> BulkStatesResponse:
        """Gets values from a statestore with keys

        The example gets value from a statestore:
            from dapr.clients import DaprClient
            with DaprClient() as d:
                resp = d.get_bulk_state(
                    store_name='state_store',
                    keys=['key_1', 'key_2'],
                    parallelism=2,
                    states_metadata={"metakey": "metavalue"},
                )

        Args:
            store_name (str): the state store name to get from
            keys (Sequence[str]): the keys to be retrieved
            parallelism (int): number of items to be retrieved in parallel
            states_metadata (Dict[str, str], optional): Dapr metadata for state request
            metadata (tuple, optional, DEPRECATED): gRPC custom metadata

        Returns:
            :class:`BulkStatesResponse` gRPC metadata returned from callee
            and value obtained from the state store
        """
        if metadata is not None:
            warn(
                'metadata argument is deprecated. Dapr already intercepts API token headers '
                'and this is not needed.',
                DeprecationWarning,
                stacklevel=2,
            )

        if not store_name or len(store_name) == 0 or len(store_name.strip()) == 0:
            raise ValueError('State store name cannot be empty')
        req = api_v1.GetBulkStateRequest(
            store_name=store_name, keys=keys, parallelism=parallelism, metadata=states_metadata
        )

        try:
            response, call = self.retry_policy.run_rpc(
                self._stub.GetBulkState.with_call, req, metadata=metadata
            )
        except RpcError as err:
            raise DaprGrpcError(err) from err

        items = []
        for item in response.items:
            items.append(
                BulkStateItem(key=item.key, data=item.data, etag=item.etag, error=item.error)
            )
        return BulkStatesResponse(items=items, headers=call.initial_metadata())

    def query_state(
        self, store_name: str, query: str, states_metadata: Optional[Dict[str, str]] = dict()
    ) -> QueryResponse:
        """Queries a statestore with a query

        For details on supported queries see https://docs.dapr.io/

        This example queries a statestore:
            from dapr.clients import DaprClient

            query = '''
            {
                "filter": {
                    "EQ": { "state": "CA" }
                },
                "sort": [
                    {
                        "key": "person.id",
                        "order": "DESC"
                    }
                ]
            }
            '''

            with DaprClient() as d:
                resp = d.query_state(
                    store_name='state_store',
                    query=query,
                    states_metadata={"metakey": "metavalue"},
                )

        Args:
            store_name (str): the state store name to query
            query (str): the query to be executed
            states_metadata (Dict[str, str], optional): custom metadata for state request

        Returns:
            :class:`QueryStateResponse` gRPC metadata returned from callee,
                pagination token and results of the query
        """
        warn(
            'The State Store Query API is an Alpha version and is subject to change.',
            UserWarning,
            stacklevel=2,
        )

        if not store_name or len(store_name) == 0 or len(store_name.strip()) == 0:
            raise ValueError('State store name cannot be empty')
        req = api_v1.QueryStateRequest(store_name=store_name, query=query, metadata=states_metadata)

        try:
            response, call = self.retry_policy.run_rpc(self._stub.QueryStateAlpha1.with_call, req)
        except RpcError as err:
            raise DaprGrpcError(err) from err

        results = []
        for item in response.results:
            results.append(
                QueryResponseItem(key=item.key, value=item.data, etag=item.etag, error=item.error)
            )

        return QueryResponse(
            token=response.token,
            results=results,
            metadata=response.metadata,
            headers=call.initial_metadata(),
        )

    def save_state(
        self,
        store_name: str,
        key: str,
        value: Union[bytes, str],
        etag: Optional[str] = None,
        options: Optional[StateOptions] = None,
        state_metadata: Optional[Dict[str, str]] = dict(),
        metadata: Optional[MetadataTuple] = None,
    ) -> DaprResponse:
        """Saves key-value pairs to a statestore

        This saves a value to the statestore with a given key and state store name.
        Options for request can be passed with the options field and custom
        metadata can be passed with metadata field.

        The example saves states to a statestore:
            from dapr.clients import DaprClient
            with DaprClient() as d:
                resp = d.save_state(
                    store_name='state_store',
                    key='key1',
                    value='value1',
                    etag='etag',
                    state_metadata={"metakey": "metavalue"},
                )

        Args:
            store_name (str): the state store name to save to
            key (str): the key to be saved
            value (bytes or str): the value to be saved
            etag (str, optional): the etag to save with
            options (StateOptions, optional): custom options
                for concurrency and consistency
            state_metadata (Dict[str, str], optional): Dapr metadata for state request
            metadata (tuple, optional, DEPRECATED): gRPC custom metadata

        Returns:
            :class:`DaprResponse` gRPC metadata returned from callee

        Raises:
            ValueError: value is not bytes or str
            ValueError: store_name is empty
        """
        if metadata is not None:
            warn(
                'metadata argument is deprecated. Dapr already intercepts API token headers '
                'and this is not needed.',
                DeprecationWarning,
                stacklevel=2,
            )

        if not isinstance(value, (bytes, str)):
            raise ValueError(f'invalid type for data {type(value)}')

        req_value = value

        if not store_name or len(store_name) == 0 or len(store_name.strip()) == 0:
            raise ValueError('State store name cannot be empty')

        if options is None:
            state_options = None
        else:
            state_options = options.get_proto()

        state = common_v1.StateItem(
            key=key,
            value=to_bytes(req_value),
            etag=common_v1.Etag(value=etag) if etag is not None else None,
            options=state_options,
            metadata=state_metadata,
        )

        req = api_v1.SaveStateRequest(store_name=store_name, states=[state])
        try:
            _, call = self.retry_policy.run_rpc(
                self._stub.SaveState.with_call, req, metadata=metadata
            )
            return DaprResponse(headers=call.initial_metadata())
        except RpcError as err:
            raise DaprGrpcError(err) from err

    def save_bulk_state(
        self, store_name: str, states: List[StateItem], metadata: Optional[MetadataTuple] = None
    ) -> DaprResponse:
        """Saves state items to a statestore

        This saves a given state item into the statestore specified by store_name.

        The example saves states to a statestore:
            from dapr.clients import DaprClient
            with DaprClient() as d:
                resp = d.save_bulk_state(
                    store_name='state_store',
                    states=[StateItem(key='key1', value='value1'),
                        StateItem(key='key2', value='value2', etag='etag'),],
                )

        Args:
            store_name (str): the state store name to save to
            states (List[StateItem]): list of states to save
            metadata (tuple, optional): gRPC custom metadata

        Returns:
            :class:`DaprResponse` gRPC metadata returned from callee

        Raises:
            ValueError: states is empty
            ValueError: store_name is empty
        """
        if metadata is not None:
            warn(
                'metadata argument is deprecated. Dapr already intercepts API token headers '
                'and this is not needed.',
                DeprecationWarning,
                stacklevel=2,
            )

        if not states or len(states) == 0:
            raise ValueError('States to be saved cannot be empty')

        if not store_name or len(store_name) == 0 or len(store_name.strip()) == 0:
            raise ValueError('State store name cannot be empty')

        req_states = [
            common_v1.StateItem(
                key=i.key,
                value=to_bytes(i.value),
                etag=common_v1.Etag(value=i.etag) if i.etag is not None else None,
                options=i.options,
                metadata=i.metadata,
            )
            for i in states
        ]

        req = api_v1.SaveStateRequest(store_name=store_name, states=req_states)

        try:
            _, call = self.retry_policy.run_rpc(
                self._stub.SaveState.with_call, req, metadata=metadata
            )
            return DaprResponse(headers=call.initial_metadata())
        except RpcError as err:
            raise DaprGrpcError(err) from err

    def execute_state_transaction(
        self,
        store_name: str,
        operations: Sequence[TransactionalStateOperation],
        transactional_metadata: Optional[Dict[str, str]] = dict(),
        metadata: Optional[MetadataTuple] = None,
    ) -> DaprResponse:
        """Saves or deletes key-value pairs to a statestore as a transaction

        This saves or deletes key-values to the statestore as part of a single transaction,
        transaction_metadata is used for the transaction operation, while metadata is used
        for the GRPC call.

        The example saves states to a statestore:
            from dapr.clients import DaprClient
            with DaprClient() as d:
                resp = d.execute_state_transaction(
                    store_name='state_store',
                    operations=[
                        TransactionalStateOperation(key=key, data=value),
                        TransactionalStateOperation(key=another_key, data=another_value),
                        TransactionalStateOperation(
                            operation_type=TransactionOperationType.delete,
                            key=key_to_delete),
                    ],
                    transactional_metadata={"header1": "value1"},
                )

        Args:
            store_name (str): the state store name to save to
            operations (Sequence[TransactionalStateOperation]): the transaction operations
            transactional_metadata (Dict[str, str], optional): Dapr metadata for transaction
            metadata (tuple, optional, DEPRECATED): gRPC custom metadata

        Returns:
            :class:`DaprResponse` gRPC metadata returned from callee
        """
        if metadata is not None:
            warn(
                'metadata argument is deprecated. Dapr already intercepts API token headers '
                'and this is not needed.',
                DeprecationWarning,
                stacklevel=2,
            )

        if not store_name or len(store_name) == 0 or len(store_name.strip()) == 0:
            raise ValueError('State store name cannot be empty')
        req_ops = [
            api_v1.TransactionalStateOperation(
                operationType=o.operation_type.value,
                request=common_v1.StateItem(
                    key=o.key,
                    value=to_bytes(o.data) if o.data is not None else to_bytes(''),
                    etag=common_v1.Etag(value=o.etag) if o.etag is not None else None,
                    metadata=o.metadata,
                ),
            )
            for o in operations
        ]

        req = api_v1.ExecuteStateTransactionRequest(
            storeName=store_name, operations=req_ops, metadata=transactional_metadata
        )

        try:
            _, call = self.retry_policy.run_rpc(
                self._stub.ExecuteStateTransaction.with_call, req, metadata=metadata
            )
            return DaprResponse(headers=call.initial_metadata())
        except RpcError as err:
            raise DaprGrpcError(err) from err

    def delete_state(
        self,
        store_name: str,
        key: str,
        etag: Optional[str] = None,
        options: Optional[StateOptions] = None,
        state_metadata: Optional[Dict[str, str]] = dict(),
        metadata: Optional[MetadataTuple] = None,
    ) -> DaprResponse:
        """Deletes key-value pairs from a statestore

        This deletes a value from the statestore with a given key and state store name.
        Options for request can be passed with the options field and custom
        metadata can be passed with metadata field.

        The example deletes states from a statestore:
            from dapr.clients import DaprClient
            with DaprClient() as d:
                resp = d.delete_state(
                    store_name='state_store',
                    key='key1',
                    etag='etag',
                    state_metadata={"header1": "value1"},
                )

        Args:
            store_name (str): the state store name to delete from
            key (str): the key of the key-value pair to delete
            etag (str, optional): the etag to delete with
            options (StateOptions, optional): custom options
                for concurrency and consistency
            state_metadata (Dict[str, str], optional): Dapr metadata for state request
            metadata (tuple, optional, DEPRECATED): gRPC custom metadata

        Returns:
            :class:`DaprResponse` gRPC metadata returned from callee
        """
        if metadata is not None:
            warn(
                'metadata argument is deprecated. Dapr already intercepts API token '
                'headers and this is not needed.',
                DeprecationWarning,
                stacklevel=2,
            )

        if not store_name or len(store_name) == 0 or len(store_name.strip()) == 0:
            raise ValueError('State store name cannot be empty')

        if options is None:
            state_options = None
        else:
            state_options = options.get_proto()

        etag_object = common_v1.Etag(value=etag) if etag is not None else None
        req = api_v1.DeleteStateRequest(
            store_name=store_name,
            key=key,
            etag=etag_object,
            options=state_options,
            metadata=state_metadata,
        )

        try:
            _, call = self.retry_policy.run_rpc(
                self._stub.DeleteState.with_call, req, metadata=metadata
            )
            return DaprResponse(headers=call.initial_metadata())
        except RpcError as err:
            raise DaprGrpcError(err) from err

    def get_secret(
        self,
        store_name: str,
        key: str,
        secret_metadata: Optional[Dict[str, str]] = {},
        metadata: Optional[MetadataTuple] = None,
    ) -> GetSecretResponse:
        """Get secret with a given key.

        This gets a secret from secret store with a given key and secret store name.
        Metadata for request can be passed with the secret_metadata field and custom
        metadata can be passed with metadata field.


        The example gets a secret from secret store:

            from dapr.clients import DaprClient

            with DaprClient() as d:
                resp = d.get_secret(
                    store_name='secretstoreA',
                    key='keyA',
                    secret_metadata={'header1', 'value1'}
                )

                # resp.headers includes the gRPC initial metadata.
                # resp.trailers includes that gRPC trailing metadata.

        Args:
            store_name (str): store name to get secret from
            key (str): str for key
            secret_metadata (Dict[str, str], Optional): Dapr metadata for secrets request
            metadata (MetadataTuple, optional, DEPRECATED): gRPC custom metadata

        Returns:
            :class:`GetSecretResponse` object with the secret and metadata returned from callee
        """
        if metadata is not None:
            warn(
                'metadata argument is deprecated. Dapr already intercepts API token '
                'headers and this is not needed.',
                DeprecationWarning,
                stacklevel=2,
            )

        req = api_v1.GetSecretRequest(store_name=store_name, key=key, metadata=secret_metadata)

        response, call = self.retry_policy.run_rpc(
            self._stub.GetSecret.with_call, req, metadata=metadata
        )

        return GetSecretResponse(secret=response.data, headers=call.initial_metadata())

    def get_bulk_secret(
        self,
        store_name: str,
        secret_metadata: Optional[Dict[str, str]] = {},
        metadata: Optional[MetadataTuple] = None,
    ) -> GetBulkSecretResponse:
        """Get all granted secrets.

        This gets all granted secrets from secret store.
        Metadata for request can be passed with the secret_metadata field.


        The example gets all secrets from secret store:

            from dapr.clients import DaprClient

            with DaprClient() as d:
                resp = d.get_bulk_secret(
                    store_name='secretstoreA',
                    secret_metadata={'header1', 'value1'}
                )

                # resp.headers includes the gRPC initial metadata.
                # resp.trailers includes that gRPC trailing metadata.

        Args:
            store_name (str): store name to get secret from
            secret_metadata (Dict[str, Dict[str, str]], Optional): Dapr metadata of secrets request
            metadata (MetadataTuple, optional, DEPRECATED): gRPC custom metadata

        Returns:
            :class:`GetBulkSecretResponse` object with secrets and metadata returned from callee
        """
        if metadata is not None:
            warn(
                'metadata argument is deprecated. Dapr already intercepts API token '
                'headers and this is not needed.',
                DeprecationWarning,
                stacklevel=2,
            )

        req = api_v1.GetBulkSecretRequest(store_name=store_name, metadata=secret_metadata)

        response, call = self.retry_policy.run_rpc(
            self._stub.GetBulkSecret.with_call, req, metadata=metadata
        )

        secrets_map = {}
        for key in response.data.keys():
            secret_response = response.data[key]
            secrets_submap = {}
            for subkey in secret_response.secrets.keys():
                secrets_submap[subkey] = secret_response.secrets[subkey]
            secrets_map[key] = secrets_submap

        return GetBulkSecretResponse(secrets=secrets_map, headers=call.initial_metadata())

    def get_configuration(
        self, store_name: str, keys: List[str], config_metadata: Optional[Dict[str, str]] = dict()
    ) -> ConfigurationResponse:
        """Gets value from a config store with a key

        The example gets value from a config store:
            from dapr.clients import DaprClient
            with DaprClient() as d:
                resp = d.get_configuration(
                    store_name='state_store'
                    keys=['key_1'],
                    config_metadata={"metakey": "metavalue"}
                )

        Args:
            store_name (str): the state store name to get from
            keys (List[str]): the keys of the key-value pairs to be gotten
            config_metadata (Dict[str, str], optional): Dapr metadata for configuration

        Returns:
            :class:`ConfigurationResponse` gRPC metadata returned from callee
            and value obtained from the config store
        """
        if not store_name or len(store_name) == 0 or len(store_name.strip()) == 0:
            raise ValueError('Config store name cannot be empty to get the configuration')
        req = api_v1.GetConfigurationRequest(
            store_name=store_name, keys=keys, metadata=config_metadata
        )
        response, call = self.retry_policy.run_rpc(self._stub.GetConfiguration.with_call, req)
        return ConfigurationResponse(items=response.items, headers=call.initial_metadata())

    def subscribe_configuration(
        self,
        store_name: str,
        keys: List[str],
        handler: Callable[[Text, ConfigurationResponse], None],
        config_metadata: Optional[Dict[str, str]] = dict(),
    ) -> Text:
        """Gets changed value from a config store with a key

        The example gets value from a config store:
            from dapr.clients import DaprClient
            with DaprClient() as d:
                resp = d.subscribe_configuration(
                    store_name='state_store'
                    keys=['key_1'],
                    handler=handler,
                    config_metadata={"metakey": "metavalue"}
                )

        Args:
            store_name (str): the state store name to get from
            keys (str array): the keys of the key-value pairs to be gotten
            handler(func (key, ConfigurationResponse)): the callback function to be called
            config_metadata (Dict[str, str], optional): Dapr metadata for configuration

        If the stream breaks or the sidecar closes it (for example when daprd restarts), the
        client subscribes again with backoff until the subscription is unsubscribed through
        this client, or this client is closed. The handler keeps receiving the id returned
        here. Only unsubscribe through the client that subscribed (or close that client): if
        an UnsubscribeConfiguration for the id is sent any other way, for example through a
        different client, the stream ends as if the sidecar had restarted and this client
        subscribes again.

        Returns:
            id (str): subscription id, which can be used to unsubscribe later
        """

        if not store_name or len(store_name) == 0 or len(store_name.strip()) == 0:
            raise ValueError('Config store name cannot be empty to get the configuration')

        configWatcher = ConfigurationWatcher(on_exit=self._config_watcher_exit_callback())
        id = configWatcher.watch_configuration(
            self._stub, store_name, keys, handler, config_metadata
        )
        if id:
            with self._config_watchers_lock:
                # A watcher that already gave up has nothing left to unsubscribe.
                if not configWatcher.exited:
                    self._config_watchers[(store_name, id)] = configWatcher
        return id

    def _config_watcher_exit_callback(self) -> Callable[[ConfigurationWatcher], None]:
        # Hold the client weakly so a running watcher does not keep an unclosed client alive.
        client_ref = weakref.ref(self)

        def on_exit(watcher: ConfigurationWatcher) -> None:
            client = client_ref()
            if client is not None:
                client._forget_config_watcher(watcher)

        return on_exit

    def _forget_config_watcher(self, watcher: ConfigurationWatcher) -> None:
        """Drops a watcher from _config_watchers once its thread has exited."""
        key = (watcher.store_name or '', watcher.subscription_id)
        with self._config_watchers_lock:
            if self._config_watchers.get(key) is watcher:
                del self._config_watchers[key]

    def unsubscribe_configuration(self, store_name: str, id: str) -> bool:
        """Unsubscribes from configuration changes.

        If the subscription was re-established after the stream broke (for example after a
        sidecar restart), the sidecar knows it under a new id; that id is used here, so the id
        returned by subscribe_configuration stays valid. If the watcher is between streams
        (waiting to reconnect), there is nothing to remove on the sidecar: the watcher is
        stopped locally and True is returned without calling the sidecar.

        Unsubscribe through the client that subscribed. The subscription is re-established
        whenever its stream ends without this client having unsubscribed, so an
        UnsubscribeConfiguration sent through another client only ends the current stream
        and this client subscribes again.

        Known limitation: when gRPC client instrumentation (for example OpenTelemetry, which
        the workflow extension enables on import) wraps the stream, it can't be cancelled from
        the client. If this is called while a reconnect is still waiting for the sidecar's
        first response, the watcher thread stays blocked until that response arrives and then
        exits without subscribing again. close() is not affected, because closing the channel
        ends the stream.

        Args:
            store_name (str): the state store name to unsubscribe from
            id (str): the subscription id to unsubscribe

        Returns:
            bool: True if unsubscribed successfully, False otherwise
        """
        with self._config_watchers_lock:
            watcher = self._config_watchers.pop((store_name, id), None)
        if watcher is None:
            return self._send_unsubscribe_configuration(store_name, id)
        watcher.request_stop()
        server_id = watcher.live_stream_id()
        try:
            if server_id is None:
                # Between streams (waiting to reconnect) the sidecar has no subscription to
                # remove, so stopping the watcher is all there is to do.
                return True
            return self._send_unsubscribe_configuration(store_name, server_id)
        finally:
            watcher.stop()

    def _send_unsubscribe_configuration(self, store_name: str, id: str) -> bool:
        req = api_v1.UnsubscribeConfigurationRequest(store_name=store_name, id=id)
        response: api_v1.UnsubscribeConfigurationResponse = self._stub.UnsubscribeConfiguration(req)
        return response.ok

    def try_lock(
        self, store_name: str, resource_id: str, lock_owner: str, expiry_in_seconds: int
    ) -> TryLockResponse:
        """Tries to get a lock with an expiry.

        You can use the result of this operation directly on an `if` statement:

            if client.try_lock(store_name, resource_id, first_client_id, expiry_s):
                # lock acquired successfully...

        You can also inspect the response's `success` attribute:

                response = client.try_lock(store_name, resource_id, first_client_id, expiry_s)
                if response.success:
                    # lock acquired successfully...

        Finally, you can use this response with a `with` statement, and have the lock
        be automatically unlocked after the with-statement scope ends

            with client.try_lock(store_name, resource_id, first_client_id, expiry_s) as lock:
                if lock:
                    # lock acquired successfully...
            # Lock automatically unlocked at this point, no need to call client->unlock(...)

        Args:
            store_name (str): the lock store name, e.g. `redis`.
            resource_id (str): the lock key. e.g. `order_id_111`.
                                It stands for "which resource I want to protect".
            lock_owner (str):  indicates the identifier of lock owner.
            expiry_in_seconds (int): The length of time (in seconds) for which this lock
                will be held and after which it expires.

        Returns:
            :class:`TryLockResponse`: With the result of the try-lock operation.
        """
        # Warnings and input validation
        warn(
            'The Distributed Lock API is an Alpha version and is subject to change.',
            UserWarning,
            stacklevel=2,
        )
        validateNotBlankString(
            store_name=store_name, resource_id=resource_id, lock_owner=lock_owner
        )
        if not expiry_in_seconds or expiry_in_seconds < 1:
            raise ValueError('expiry_in_seconds must be a positive number')
        # Actual tryLock invocation
        req = api_v1.TryLockRequest(
            store_name=store_name,
            resource_id=resource_id,
            lock_owner=lock_owner,
            expiry_in_seconds=expiry_in_seconds,
        )
        response, call = self.retry_policy.run_rpc(self._stub.TryLockAlpha1.with_call, req)
        return TryLockResponse(
            success=response.success,
            client=self,
            store_name=store_name,
            resource_id=resource_id,
            lock_owner=lock_owner,
            headers=call.initial_metadata(),
        )

    def unlock(self, store_name: str, resource_id: str, lock_owner: str) -> UnlockResponse:
        """Unlocks a lock.

        Args:
            store_name (str): the lock store name, e.g. `redis`.
            resource_id (str): the lock key. e.g. `order_id_111`.
                                It stands for "which resource I want to protect".
            lock_owner (str):  indicates the identifier of lock owner.
            metadata (tuple, optional, DEPRECATED): gRPC custom metadata

        Returns:
            :class:`UnlockResponseStatus`: Status of the request,
                `UnlockResponseStatus.success` if it was successful of some other
                status otherwise.
        """
        # Warnings and input validation
        warn(
            'The Distributed Lock API is an Alpha version and is subject to change.',
            UserWarning,
            stacklevel=2,
        )
        validateNotBlankString(
            store_name=store_name, resource_id=resource_id, lock_owner=lock_owner
        )
        # Actual unlocking invocation
        req = api_v1.UnlockRequest(
            store_name=store_name, resource_id=resource_id, lock_owner=lock_owner
        )
        response, call = self.retry_policy.run_rpc(self._stub.UnlockAlpha1.with_call, req)

        return UnlockResponse(
            status=UnlockResponseStatus(response.status), headers=call.initial_metadata()
        )

    def set_binary_file_alpha1(
        self,
        store_name: str,
        file_name: str,
        data: Union[bytes, BinaryIO],
        *,
        overwrite: bool = False,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        timeout: Optional[float] = None,
    ) -> DaprResponse:
        """Upload bytes or a binary reader to a binary store (Dapr 1.19 alpha).

        The reader is consumed from its current position and remains open. Uploads
        are not automatically retried, even when a retry policy is configured.

        Args:
            store_name (str): Binary-store component name.
            file_name (str): File name, including any component-supported prefix.
            data (bytes or BinaryIO): Bytes or a reader returning binary chunks.
            overwrite (bool): Replace an existing file; defaults to False.
            chunk_size (int): Maximum upload chunk size in bytes; defaults to 32 KiB.
            timeout (float, optional): Deadline for the complete transfer in seconds.
                When omitted, uses DAPR_API_TIMEOUT_SECONDS if configured.

        Returns:
            DaprResponse: Successful completion and response headers.

        Raises:
            TypeError: If an argument or reader result has an invalid type.
            ValueError: If names are blank or chunk_size is not positive.
            DaprGrpcError: If the runtime rejects or fails the upload.
            OSError: If reading the caller's input fails.
        """
        warn(
            'The Binary Store API is an Alpha version and is subject to change.',
            UserWarning,
            stacklevel=2,
        )
        source = _BinaryFileUpload(store_name, file_name, data, overwrite, chunk_size)
        call = self._stub.SetBinaryFileAlpha1.future(iter(source), timeout=resolve_timeout(timeout))
        try:
            call.result()
            return DaprResponse(headers=call.initial_metadata())
        except RpcError as error:
            if source.error is not None:
                raise source.error from error
            raise DaprGrpcError(error) from error
        finally:
            source.stop()
            call.cancel()

    def get_binary_file_alpha1(
        self, store_name: str, file_name: str, *, timeout: Optional[float] = None
    ) -> BinaryFileResponse:
        """Stream a binary file from Dapr 1.19's alpha Binary Store API.

        Iterate over the response for bounded-memory consumption, or call read()
        to buffer the remaining file. Use a context manager or close() on early
        exit. RPC errors are raised while consuming the response. The deadline
        covers the whole transfer, including time spent consuming it; an omitted
        timeout uses DAPR_API_TIMEOUT_SECONDS when configured. Downloads are not
        automatically retried. Blank names raise ValueError and runtime failures
        raise DaprGrpcError.
        """
        warn(
            'The Binary Store API is an Alpha version and is subject to change.',
            UserWarning,
            stacklevel=2,
        )
        validate_names(store_name, file_name)
        request = binary_v1.GetBinaryFileRequestAlpha1(
            component_name=store_name, file_name=file_name
        )
        return BinaryFileResponse(
            self._stub.GetBinaryFileAlpha1(request, timeout=resolve_timeout(timeout))
        )

    def delete_binary_file_alpha1(
        self, store_name: str, file_name: str, *, timeout: Optional[float] = None
    ) -> DaprResponse:
        """Delete a binary file using Dapr 1.19's alpha Binary Store API.

        Returns DaprResponse with response headers. Blank names raise ValueError;
        server failures raise DaprGrpcError, preserving the component's missing-file
        behavior. No SDK retry is performed. The optional timeout is in seconds and
        otherwise uses DAPR_API_TIMEOUT_SECONDS when configured.
        """
        warn(
            'The Binary Store API is an Alpha version and is subject to change.',
            UserWarning,
            stacklevel=2,
        )
        validate_names(store_name, file_name)
        request = binary_v1.DeleteBinaryFileRequestAlpha1(
            component_name=store_name, file_name=file_name
        )
        try:
            _, call = self._stub.DeleteBinaryFileAlpha1.with_call(
                request, timeout=resolve_timeout(timeout)
            )
        except RpcError as error:
            raise DaprGrpcError(error) from error
        return DaprResponse(headers=call.initial_metadata())

    def encrypt(self, data: Union[str, bytes], options: EncryptOptions):
        """Encrypt a stream data with given options.

        The encrypt API encrypts a stream data with the given options.

        Example:
            from dapr.clients import DaprClient
            from dapr.clients.grpc._crypto import EncryptOptions

            with DaprClient() as d:
                options = EncryptOptions(
                    component_name='crypto_component',
                    key_name='symmetric-key-256',
                    key_wrap_algorithm='A256KW',
                )
                resp = d.encrypt(
                    data='hello dapr',
                    options=options,
                )
                encrypted_data = resp.read()

        Args:
            data (Union[str, bytes]): Data to be encrypted.
            options (EncryptOptions): Encryption options.

        Returns:
            Readable stream of `api_v1.EncryptResponse`.

        Raises:
            ValueError: If component_name, key_name, or key_wrap_algorithm is empty.
        """
        # Warnings and input validation
        warn(
            'The Encrypt API is an Alpha version and is subject to change.',
            UserWarning,
            stacklevel=2,
        )
        validateNotBlankString(
            component_name=options.component_name,
            key_name=options.key_name,
            key_wrap_algorithm=options.key_wrap_algorithm,
        )

        req_iterator = EncryptRequestIterator(data, options)
        resp_stream = self._stub.EncryptAlpha1(req_iterator)
        return EncryptResponse(resp_stream)

    def decrypt(self, data: Union[str, bytes], options: DecryptOptions):
        """Decrypt a stream data with given options.

        The decrypt API decrypts a stream data with the given options.

        Example:
            from dapr.clients import DaprClient
            from dapr.clients.grpc._crypto import DecryptOptions

            with DaprClient() as d:
                options = DecryptOptions(
                    component_name='crypto_component',
                    key_name='crypto_key',
                )
                resp = d.decrypt(
                    data='hello dapr',
                    options=options,
                )
                decrypted_data = resp.read()

        Args:
            data (Union[str, bytes]): Data to be decrypted.
            options (DecryptOptions): Decryption options.

        Returns:
            Readable stream of `api_v1.DecryptResponse`.

        Raises:
            ValueError: If component_name is empty.
        """
        # Warnings and input validation
        warn(
            'The Decrypt API is an Alpha version and is subject to change.',
            UserWarning,
            stacklevel=2,
        )
        validateNotBlankString(
            component_name=options.component_name,
        )

        req_iterator = DecryptRequestIterator(data, options)
        resp_stream = self._stub.DecryptAlpha1(req_iterator)
        return DecryptResponse(resp_stream)

    def converse_alpha1(
        self,
        name: str,
        inputs: List[conversation.ConversationInput],
        *,
        context_id: Optional[str] = None,
        parameters: Optional[Dict[str, Any]] = None,
        metadata: Optional[Dict[str, str]] = None,
        scrub_pii: Optional[bool] = None,
        temperature: Optional[float] = None,
    ) -> conversation.ConversationResponseAlpha1:
        """Invoke an LLM using the conversation API (Alpha).

        Args:
            name: Name of the LLM component to invoke
            inputs: List of conversation inputs
            context_id: Optional ID for continuing an existing chat
            parameters: Optional custom parameters for the request (raw Python values or GrpcAny objects)
            metadata: Optional metadata for the component
            scrub_pii: Optional flag to scrub PII from inputs and outputs
            temperature: Optional temperature setting for the LLM to optimize for creativity or predictability

        Returns:
            ConversationResponse containing the conversation results

        Raises:
            DaprGrpcError: If the Dapr runtime returns an error
        """

        inputs_pb = [
            api_v1.ConversationInput(content=inp.content, role=inp.role, scrubPII=inp.scrub_pii)
            for inp in inputs
        ]

        # Convert raw Python parameters to GrpcAny objects
        converted_parameters = convert_dict_to_grpc_dict_of_any(parameters)

        request = api_v1.ConversationRequest(
            name=name,
            inputs=inputs_pb,
            contextID=context_id,
            parameters=converted_parameters,
            metadata=metadata or {},
            scrubPII=scrub_pii,
            temperature=temperature,
        )

        try:
            response, call = self.retry_policy.run_rpc(self._stub.ConverseAlpha1.with_call, request)

            outputs = [
                conversation.ConversationResultAlpha1(
                    result=output.result, parameters=output.parameters
                )
                for output in response.outputs
            ]

            return conversation.ConversationResponseAlpha1(
                context_id=response.contextID, outputs=outputs
            )
        except RpcError as err:
            raise DaprGrpcError(err) from err

    def converse_alpha2(
        self,
        name: str,
        inputs: List[conversation.ConversationInputAlpha2],
        *,
        context_id: Optional[str] = None,
        parameters: Optional[Dict[str, Union[GrpcAny, Any]]] = None,
        metadata: Optional[Dict[str, str]] = None,
        scrub_pii: Optional[bool] = None,
        temperature: Optional[float] = None,
        tools: Optional[List[conversation.ConversationTools]] = None,
        tool_choice: Optional[str] = None,
        response_format: Optional[GrpcStruct] = None,
        prompt_cache_retention: Optional[GrpcDuration] = None,
    ) -> conversation.ConversationResponseAlpha2:
        """Invoke an LLM using the conversation API (Alpha2) with tool calling support.

        Args:
            name: Name of the LLM component to invoke
            inputs: List of Alpha2 conversation inputs with sophisticated message types
            context_id: Optional ID for continuing an existing chat
            parameters: Optional custom parameters for the request (raw Python values or GrpcAny objects)
            metadata: Optional metadata for the component
            scrub_pii: Optional flag to scrub PII from inputs and outputs
            temperature: Optional temperature setting for the LLM to optimize for creativity or predictability
            tools: Optional list of tools available for the LLM to call
            tool_choice: Optional control over which tools can be called ('none', 'auto', 'required', or specific tool name)
            response_format: Optional response format (google.protobuf.struct_pb2.Struct, ex: json_schema for structured output)
            prompt_cache_retention: Optional retention for prompt cache (google.protobuf.duration_pb2.Duration)

        Returns:
            ConversationResponseAlpha2 containing the conversation results with choices and tool calls

        Raises:
            DaprGrpcError: If the Dapr runtime returns an error
        """

        # Convert inputs to proto format
        inputs_pb = []
        for inp in inputs:
            proto_input = api_v1.ConversationInputAlpha2()
            if inp.scrub_pii is not None:
                proto_input.scrub_pii = inp.scrub_pii

            for message in inp.messages:
                proto_input.messages.append(message.to_proto())

            inputs_pb.append(proto_input)

        # Convert tools to proto format
        tools_pb = []
        if tools:
            for tool in tools:
                proto_tool = api_v1.ConversationTools()
                if tool.function:
                    proto_tool.function.name = tool.function.name
                    if tool.function.description:
                        proto_tool.function.description = tool.function.description
                    if tool.function.parameters:
                        # we only keep type, properties and required
                        proto_tool.function.parameters.CopyFrom(
                            convert_value_to_struct(tool.function.parameters)
                        )
                tools_pb.append(proto_tool)

        # Convert raw Python parameters to GrpcAny objects
        converted_parameters = convert_dict_to_grpc_dict_of_any(parameters)

        # Build the request
        request = api_v1.ConversationRequestAlpha2(
            name=name,
            inputs=inputs_pb,
            parameters=converted_parameters,
            metadata=metadata or {},
            tools=tools_pb,
        )

        if context_id is not None:
            request.context_id = context_id
        if scrub_pii is not None:
            request.scrub_pii = scrub_pii
        if temperature is not None:
            request.temperature = temperature
        if tool_choice is not None:
            request.tool_choice = tool_choice
        if response_format is not None and hasattr(request, 'response_format'):
            request.response_format.CopyFrom(response_format)
        if prompt_cache_retention is not None and hasattr(request, 'prompt_cache_retention'):
            request.prompt_cache_retention.CopyFrom(prompt_cache_retention)

        try:
            response, call = self.retry_policy.run_rpc(self._stub.ConverseAlpha2.with_call, request)

            # Convert response to our format
            outputs = conversation._get_outputs_from_grpc_response(response)

            return conversation.ConversationResponseAlpha2(
                context_id=response.context_id, outputs=outputs
            )
        except RpcError as err:
            raise DaprGrpcError(err) from err

    def schedule_job(self, job: Job, overwrite: bool = False) -> DaprResponse:
        """Schedules a job to be triggered at a specified time or interval.

        Calls the stable ScheduleJob RPC and falls back to ScheduleJobAlpha1 when
        the sidecar predates the stable Jobs API.

        Args:
            job (Job): The job to schedule. Must have a name and either schedule or due_time.
            overwrite (bool): If true, allows this job to overwrite an existing job with the same name.

        Returns:
            DaprResponse: Empty response indicating successful scheduling.

        Raises:
            ValueError: If job name is empty or both schedule and due_time are missing.
            DaprGrpcError: If the Dapr runtime returns an error.
        """
        validateNotBlankString(job_name=job.name)

        if not job.schedule and not job.due_time:
            raise ValueError('Job must have either schedule or due_time specified')

        job_proto = job._get_proto()
        request = api_v1.ScheduleJobRequest(job=job_proto, overwrite=overwrite)

        try:
            _, call = self.retry_policy.run_rpc(self._stub.ScheduleJob.with_call, request)
        except RpcError as err:
            if err.code() == StatusCode.UNIMPLEMENTED:
                try:
                    _, call = self.retry_policy.run_rpc(
                        self._stub.ScheduleJobAlpha1.with_call, request
                    )
                except RpcError as err2:
                    raise DaprGrpcError(err2) from err2
            else:
                raise DaprGrpcError(err) from err
        return DaprResponse(headers=call.initial_metadata())

    def schedule_job_alpha1(self, job: Job, overwrite: bool = False) -> DaprResponse:
        """Deprecated: use :meth:`schedule_job`.

        The Jobs API graduated to stable in Dapr 1.18; this Alpha1 alias remains
        for backwards compatibility and forwards to :meth:`schedule_job`.
        """
        warn(
            'schedule_job_alpha1 is deprecated; use schedule_job instead.',
            DeprecationWarning,
            stacklevel=2,
        )
        return self.schedule_job(job, overwrite)

    def get_job(self, name: str) -> Job:
        """Gets a scheduled job by name.

        Calls the stable GetJob RPC and falls back to GetJobAlpha1 when the
        sidecar predates the stable Jobs API.

        Args:
            name (str): The name of the job to retrieve.

        Returns:
            Job: The job details retrieved from the scheduler.

        Raises:
            ValueError: If job name is empty.
            DaprGrpcError: If the Dapr runtime returns an error.
        """
        validateNotBlankString(job_name=name)

        request = api_v1.GetJobRequest(name=name)

        try:
            response, _ = self.retry_policy.run_rpc(self._stub.GetJob.with_call, request)
        except RpcError as err:
            if err.code() == StatusCode.UNIMPLEMENTED:
                try:
                    response, _ = self.retry_policy.run_rpc(
                        self._stub.GetJobAlpha1.with_call, request
                    )
                except RpcError as err2:
                    raise DaprGrpcError(err2) from err2
            else:
                raise DaprGrpcError(err) from err
        return Job._from_proto(response.job)

    def get_job_alpha1(self, name: str) -> Job:
        """Deprecated: use :meth:`get_job`.

        The Jobs API graduated to stable in Dapr 1.18; this Alpha1 alias remains
        for backwards compatibility and forwards to :meth:`get_job`.
        """
        warn(
            'get_job_alpha1 is deprecated; use get_job instead.',
            DeprecationWarning,
            stacklevel=2,
        )
        return self.get_job(name)

    def delete_job(self, name: str) -> DaprResponse:
        """Deletes a scheduled job by name.

        Calls the stable DeleteJob RPC and falls back to DeleteJobAlpha1 when the
        sidecar predates the stable Jobs API.

        Args:
            name (str): The name of the job to delete.

        Returns:
            DaprResponse: Empty response indicating successful deletion.

        Raises:
            ValueError: If job name is empty.
            DaprGrpcError: If the Dapr runtime returns an error.
        """
        validateNotBlankString(job_name=name)

        request = api_v1.DeleteJobRequest(name=name)

        try:
            _, call = self.retry_policy.run_rpc(self._stub.DeleteJob.with_call, request)
        except RpcError as err:
            if err.code() == StatusCode.UNIMPLEMENTED:
                try:
                    _, call = self.retry_policy.run_rpc(
                        self._stub.DeleteJobAlpha1.with_call, request
                    )
                except RpcError as err2:
                    raise DaprGrpcError(err2) from err2
            else:
                raise DaprGrpcError(err) from err
        return DaprResponse(headers=call.initial_metadata())

    def delete_job_alpha1(self, name: str) -> DaprResponse:
        """Deprecated: use :meth:`delete_job`.

        The Jobs API graduated to stable in Dapr 1.18; this Alpha1 alias remains
        for backwards compatibility and forwards to :meth:`delete_job`.
        """
        warn(
            'delete_job_alpha1 is deprecated; use delete_job instead.',
            DeprecationWarning,
            stacklevel=2,
        )
        return self.delete_job(name)

    def wait(self, timeout_s: float):
        """Waits for sidecar to be available within the timeout.

        It checks if sidecar socket is available within the given timeout.

        The example gets a secret from secret store:

            from dapr.clients import DaprClient

            with DaprClient() as d:
                d.wait(1) # waits for 1 second.
                # Sidecar is available after this.

        Args:
            timeout_s (float): timeout in seconds
        """
        warn(
            'The wait method is deprecated. A health check is now done automatically on client '
            'initialization.',
            DeprecationWarning,
            stacklevel=2,
        )
        start = time.time()
        while True:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(timeout_s)
                try:
                    s.connect((self._uri.hostname, self._uri.port_as_int))
                    return
                except Exception as e:
                    remaining = (start + timeout_s) - time.time()
                    if remaining < 0:
                        raise e
                    time.sleep(min(1, remaining))

    # ---
    def get_metadata(self) -> GetMetadataResponse:
        """Returns information about the sidecar allowing for runtime
        discoverability.

        The metadata API returns a list of the components loaded,
        the activated actors (if present) and attributes with information
        attached.

        Each loaded component provides its name, type and version and also
        information about supported features in the form of component
        capabilities.
        """
        try:
            _resp, call = self.retry_policy.run_rpc(self._stub.GetMetadata.with_call, GrpcEmpty())
        except RpcError as err:
            raise DaprGrpcError(err) from err

        response: api_v1.GetMetadataResponse = _resp  # type alias
        # Convert to more pythonic formats
        active_actors_count = {
            type_count.type: type_count.count for type_count in response.active_actors_count
        }
        registered_components = [
            RegisteredComponents(
                name=i.name, type=i.type, version=i.version, capabilities=i.capabilities
            )
            for i in response.registered_components
        ]
        extended_metadata = dict(response.extended_metadata.items())
        mcp_servers = [MetadataMCPServer(name=s.name) for s in response.mcp_servers]

        return GetMetadataResponse(
            application_id=response.id,
            active_actors_count=active_actors_count,
            registered_components=registered_components,
            extended_metadata=extended_metadata,
            headers=call.initial_metadata(),
            mcp_servers=mcp_servers,
        )

    def set_metadata(self, attributeName: str, attributeValue: str) -> DaprResponse:
        """Adds a custom (extended) metadata attribute to the Dapr sidecar
        information stored by the Metadata endpoint.

        The metadata API allows you to store additional attribute information
        in the format of key-value pairs. These are ephemeral in-memory and
        are not persisted if a sidecar is reloaded. This information should
        be added at the time of a sidecar creation, for example, after the
        application has started.

        Args:
            attributeName (str): Custom attribute name. This is they key name
                                 in the key-value pair.
            attributeValue (str): Custom attribute value we want to store.
        """
        # input validation
        validateNotBlankString(attributeName=attributeName)
        # Type-checking should catch this but better safe at run-time than sorry.
        validateNotNone(attributeValue=attributeValue)
        # Actual invocation
        req = api_v1.SetMetadataRequest(key=attributeName, value=attributeValue)
        _, call = self.retry_policy.run_rpc(self._stub.SetMetadata.with_call, req)

        return DaprResponse(call.initial_metadata())

    def shutdown(self) -> DaprResponse:
        """Shutdown the sidecar.

        This will ask the sidecar to gracefully shutdown.

        The example shutdown the sidecar:

            from dapr.clients import DaprClient

            with DaprClient() as d:
                resp = d.shutdown()

        Returns:
            :class:`DaprResponse` gRPC metadata returned from callee
        """

        _, call = self.retry_policy.run_rpc(self._stub.Shutdown.with_call, GrpcEmpty())

        return DaprResponse(call.initial_metadata())
