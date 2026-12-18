# -*- coding: utf-8 -*-

"""
Copyright 2021 The Dapr Authors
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

import asyncio
import json
import socket
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import MagicMock, patch

from google.rpc import code_pb2, status_pb2
from grpc import StatusCode

from dapr.clients import DaprClient
from dapr.clients.exceptions import DaprGrpcError
from dapr.clients.grpc import client as grpc_client
from dapr.clients.grpc import conversation
from dapr.clients.grpc import subscription as subscription_module
from dapr.clients.grpc._crypto import DecryptOptions, EncryptOptions
from dapr.clients.grpc._helpers import to_bytes
from dapr.clients.grpc._jobs import Job
from dapr.clients.grpc._request import (
    BulkPublishEntry,
    TransactionalStateOperation,
    TransactionOperationType,
)
from dapr.clients.grpc._response import (
    ConfigurationItem,
    ConfigurationResponse,
    ConfigurationWatcher,
    DaprResponse,
    TopicEventResponse,
    UnlockResponseStatus,
)
from dapr.clients.grpc._state import Concurrency, Consistency, StateItem, StateOptions
from dapr.clients.grpc.client import DaprGrpcClient
from dapr.clients.grpc.subscription import (
    MAX_RECONNECT_ATTEMPTS,
    StreamInactiveError,
    StreamReconnectError,
)
from dapr.clients.health import DaprHealth
from dapr.conf import settings
from dapr.proto import common_v1

from .fake_dapr_server import FakeDaprSidecar
from .fake_http_server import point_settings_at_http_port


class DaprGrpcClientTests(unittest.TestCase):
    grpc_port: int  # set in setUpClass from the port the fake sidecar bound
    http_port: int
    scheme = ''
    error = None

    @classmethod
    def setUpClass(cls):
        cls._fake_dapr_server = FakeDaprSidecar()
        cls.addClassCleanup(cls._fake_dapr_server.stop)
        cls._fake_dapr_server.start()
        cls.grpc_port = cls._fake_dapr_server.grpc_port
        cls.http_port = cls._fake_dapr_server.http_port
        point_settings_at_http_port(cls, cls.http_port)

    def test_http_extension(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        # Test POST verb without querystring
        ext = dapr._get_http_extension('POST')
        self.assertEqual(common_v1.HTTPExtension.Verb.POST, ext.verb)

        # Test Non-supported http verb
        with self.assertRaises(ValueError):
            ext = dapr._get_http_extension('')

        # Test POST verb with querystring
        qs = (
            ('query1', 'string1'),
            ('query2', 'string2'),
            ('query1', 'string 3'),
        )
        ext = dapr._get_http_extension('POST', qs)

        self.assertEqual(common_v1.HTTPExtension.Verb.POST, ext.verb)
        self.assertEqual('query1=string1&query2=string2&query1=string+3', ext.querystring)

    def test_invoke_method_bytes_data(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        resp = dapr.invoke_method(
            app_id='targetId',
            method_name='bytes',
            data=b'haha',
            content_type='text/plain',
            metadata=(
                ('key1', 'value1'),
                ('key2', 'value2'),
            ),
            http_verb='PUT',
        )

        self.assertEqual(b'haha', resp.data)
        self.assertEqual('text/plain', resp.content_type)
        self.assertEqual(3, len(resp.headers))
        self.assertEqual(['value1'], resp.headers['hkey1'])

    def test_invoke_method_no_data(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        resp = dapr.invoke_method(
            app_id='targetId',
            method_name='bytes',
            content_type='text/plain',
            metadata=(
                ('key1', 'value1'),
                ('key2', 'value2'),
            ),
            http_verb='PUT',
        )

        self.assertEqual(b'', resp.data)
        self.assertEqual('text/plain', resp.content_type)
        self.assertEqual(3, len(resp.headers))
        self.assertEqual(['value1'], resp.headers['hkey1'])

    def test_invoke_method_async(self):
        dapr = DaprClient(f'{self.scheme}localhost:{self.grpc_port}')
        dapr.invocation_client = None  # force to use grpc client

        with self.assertRaises(NotImplementedError):
            loop = asyncio.new_event_loop()
            loop.run_until_complete(
                dapr.invoke_method_async(
                    app_id='targetId',
                    method_name='bytes',
                    data=b'haha',
                    content_type='text/plain',
                    metadata=(
                        ('key1', 'value1'),
                        ('key2', 'value2'),
                    ),
                    http_verb='PUT',
                )
            )

    def test_invoke_method_proto_data(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        req = common_v1.StateItem(key='test')
        resp = dapr.invoke_method(
            app_id='targetId',
            method_name='proto',
            data=req,
            metadata=(
                ('key1', 'value1'),
                ('key2', 'value2'),
            ),
        )

        self.assertEqual(3, len(resp.headers))
        self.assertEqual(['value1'], resp.headers['hkey1'])
        self.assertTrue(resp.is_proto())

        # unpack to new protobuf object
        new_resp = common_v1.StateItem()
        resp.unpack(new_resp)
        self.assertEqual('test', new_resp.key)

    def test_invoke_binding_bytes_data(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        resp = dapr.invoke_binding(
            binding_name='binding',
            operation='create',
            data=b'haha',
            binding_metadata={
                'key1': 'value1',
                'key2': 'value2',
            },
        )

        self.assertEqual(b'haha', resp.data)
        self.assertEqual({'key1': 'value1', 'key2': 'value2'}, resp.binding_metadata)
        self.assertEqual(2, len(resp.headers))
        self.assertEqual(['value1'], resp.headers['hkey1'])

    def test_invoke_binding_no_metadata(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        resp = dapr.invoke_binding(
            binding_name='binding',
            operation='create',
            data=b'haha',
        )

        self.assertEqual(b'haha', resp.data)
        self.assertEqual({}, resp.binding_metadata)
        self.assertEqual(0, len(resp.headers))

    def test_invoke_binding_no_data(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        resp = dapr.invoke_binding(
            binding_name='binding',
            operation='create',
        )

        self.assertEqual(b'', resp.data)
        self.assertEqual({}, resp.binding_metadata)
        self.assertEqual(0, len(resp.headers))

    def test_invoke_binding_no_create(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        resp = dapr.invoke_binding(
            binding_name='binding',
            operation='delete',
            data=b'haha',
        )

        self.assertEqual(b'INVALID', resp.data)
        self.assertEqual({}, resp.binding_metadata)
        self.assertEqual(0, len(resp.headers))

    def test_publish_event(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        resp = dapr.publish_event(pubsub_name='pubsub', topic_name='example', data=b'test_data')

        self.assertEqual(2, len(resp.headers))
        self.assertEqual(['test_data'], resp.headers['hdata'])

        self._fake_dapr_server.raise_exception_on_next_call(
            status_pb2.Status(code=code_pb2.INVALID_ARGUMENT, message='my invalid argument message')
        )
        with self.assertRaises(DaprGrpcError):
            dapr.publish_event(pubsub_name='pubsub', topic_name='example', data=b'test_data')

    def test_publish_event_with_content_type(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        resp = dapr.publish_event(
            pubsub_name='pubsub',
            topic_name='example',
            data=b'{"foo": "bar"}',
            data_content_type='application/json',
        )

        self.assertEqual(3, len(resp.headers))
        self.assertEqual(['{"foo": "bar"}'], resp.headers['hdata'])
        self.assertEqual(['application/json'], resp.headers['data_content_type'])

    def test_publish_event_with_metadata(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        resp = dapr.publish_event(
            pubsub_name='pubsub',
            topic_name='example',
            data=b'{"foo": "bar"}',
            publish_metadata={'ttlInSeconds': '100', 'rawPayload': 'false'},
        )

        print(resp.headers)
        self.assertEqual(['{"foo": "bar"}'], resp.headers['hdata'])
        self.assertEqual(['false'], resp.headers['metadata_raw_payload'])
        self.assertEqual(['100'], resp.headers['metadata_ttl_in_seconds'])

    def test_publish_error(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        with self.assertRaisesRegex(ValueError, "invalid type for data <class 'int'>"):
            dapr.publish_event(
                pubsub_name='pubsub',
                topic_name='example',
                data=111,
            )

    def test_publish_events_bytes(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        resp = dapr.publish_events(
            pubsub_name='pubsub',
            topic_name='example',
            data=[
                b'{"key": "value1"}',
                b'{"key": "value2"}',
            ],
        )
        self.assertEqual(0, len(resp.failed_entries))

    def test_publish_events_strings(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        resp = dapr.publish_events(
            pubsub_name='pubsub',
            topic_name='example',
            data=['content1', 'content2'],
        )
        self.assertEqual(0, len(resp.failed_entries))

    def test_publish_events_invalid_event_type(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        with self.assertRaisesRegex(TypeError, "invalid type for event <class 'dict'>"):
            dapr.publish_events(
                pubsub_name='pubsub',
                topic_name='example',
                data=[
                    {'entry_id': '1', 'event': 123},
                ],
            )

    def test_publish_events_with_failed_entries(self):
        """Covers BulkPublishResponse with non-empty failed_entries."""
        self._fake_dapr_server.set_bulk_publish_failed_entries_on_next_call(
            failed_entry_count=1, error_message='simulated failure'
        )
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        resp = dapr.publish_events(
            pubsub_name='pubsub',
            topic_name='example',
            data=[b'first', b'second'],
        )
        self.assertEqual(1, len(resp.failed_entries))
        self.assertEqual('simulated failure', resp.failed_entries[0].error)
        self.assertIsNotNone(resp.failed_entries[0].entry_id)

    def test_publish_events_fallback_to_alpha1_when_stable_unimplemented(self):
        """Covers UNIMPLEMENTED -> BulkPublishEventAlpha1 fallback in publish_events."""
        self._fake_dapr_server.set_bulk_publish_unimplemented_on_stable_next()
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        resp = dapr.publish_events(
            pubsub_name='pubsub',
            topic_name='example',
            data=[b'msg1', b'msg2'],
        )
        self.assertEqual(0, len(resp.failed_entries))

    def test_publish_events_raises_on_non_unimplemented_error(self):
        """Covers non-UNIMPLEMENTED RpcError path in publish_events (raises DaprGrpcError)."""
        self._fake_dapr_server.raise_exception_on_next_call(
            status_pb2.Status(code=code_pb2.INTERNAL, message='bulk publish failed')
        )
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        with self.assertRaises(DaprGrpcError):
            dapr.publish_events(
                pubsub_name='pubsub',
                topic_name='example',
                data=[b'msg'],
            )

    def test_publish_events_entry_metadata_is_sent(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        dapr.publish_events(
            pubsub_name='pubsub',
            topic_name='example',
            data=[BulkPublishEntry(event='{"n": 1}', metadata={'partitionKey': 'tenant-a'})],
        )
        entry = self._fake_dapr_server.bulk_publish_requests[-1].entries[0]
        self.assertEqual({'partitionKey': 'tenant-a'}, dict(entry.metadata))
        self.assertEqual(b'{"n": 1}', entry.event)

    def test_publish_events_copies_publish_metadata_to_every_entry(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        dapr.publish_events(
            pubsub_name='pubsub',
            topic_name='example',
            data=['plain', b'raw', BulkPublishEntry(event='wrapped')],
            publish_metadata={'ttlInSeconds': '60'},
        )
        request = self._fake_dapr_server.bulk_publish_requests[-1]
        self.assertEqual({'ttlInSeconds': '60'}, dict(request.metadata))
        self.assertEqual(3, len(request.entries))
        for entry in request.entries:
            self.assertEqual({'ttlInSeconds': '60'}, dict(entry.metadata))

    def test_publish_events_entry_metadata_overrides_publish_metadata(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        dapr.publish_events(
            pubsub_name='pubsub',
            topic_name='example',
            data=[BulkPublishEntry(event='x', metadata={'partitionKey': 'tenant-b'})],
            publish_metadata={'partitionKey': 'default', 'ttlInSeconds': '60'},
        )
        entry = self._fake_dapr_server.bulk_publish_requests[-1].entries[0]
        self.assertEqual({'partitionKey': 'tenant-b', 'ttlInSeconds': '60'}, dict(entry.metadata))

    def test_publish_events_plain_entries_send_no_metadata(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        dapr.publish_events(
            pubsub_name='pubsub',
            topic_name='example',
            data=['plain', BulkPublishEntry(event='wrapped')],
        )
        request = self._fake_dapr_server.bulk_publish_requests[-1]
        for entry in request.entries:
            self.assertEqual({}, dict(entry.metadata))

    def test_publish_events_keeps_caller_entry_id(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        dapr.publish_events(
            pubsub_name='pubsub',
            topic_name='example',
            data=[BulkPublishEntry(event='x', entry_id='my-entry'), BulkPublishEntry(event='y')],
        )
        entries = self._fake_dapr_server.bulk_publish_requests[-1].entries
        self.assertEqual('my-entry', entries[0].entry_id)
        self.assertTrue(entries[1].entry_id)
        self.assertNotEqual('my-entry', entries[1].entry_id)

    def test_publish_events_entry_content_type_overrides_data_content_type(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        dapr.publish_events(
            pubsub_name='pubsub',
            topic_name='example',
            data=[BulkPublishEntry(event='{}', content_type='application/json'), 'plain'],
            data_content_type='text/plain',
        )
        entries = self._fake_dapr_server.bulk_publish_requests[-1].entries
        self.assertEqual('application/json', entries[0].content_type)
        self.assertEqual('text/plain', entries[1].content_type)

    def test_publish_events_entry_without_content_type_uses_type_default(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        dapr.publish_events(
            pubsub_name='pubsub',
            topic_name='example',
            data=[BulkPublishEntry(event=b'raw'), BulkPublishEntry(event='text')],
        )
        entries = self._fake_dapr_server.bulk_publish_requests[-1].entries
        self.assertEqual('application/octet-stream', entries[0].content_type)
        self.assertEqual('text/plain', entries[1].content_type)

    def test_bulk_publish_entry_rejects_invalid_event_type(self):
        with self.assertRaisesRegex(TypeError, "invalid type for event <class 'int'>"):
            BulkPublishEntry(event=123)

    def test_bulk_publish_entry_equality_and_repr(self):
        entry = BulkPublishEntry(
            event='x', metadata={'k': 'v'}, content_type='text/plain', entry_id='e1'
        )
        same = BulkPublishEntry(
            event='x', metadata={'k': 'v'}, content_type='text/plain', entry_id='e1'
        )
        other_id = BulkPublishEntry(
            event='x', metadata={'k': 'v'}, content_type='text/plain', entry_id='e2'
        )
        self.assertEqual(entry, same)
        self.assertNotEqual(entry, other_id)
        self.assertNotEqual(entry, 'x')
        self.assertEqual(
            "BulkPublishEntry(event='x', metadata={'k': 'v'}, "
            "content_type='text/plain', entry_id='e1')",
            repr(entry),
        )

    def test_subscribe_topic(self):
        # The fake server we're using sends two messages and then closes the stream
        # The client should be able to read both messages, handle the stream closure and reconnect
        # which will result in reading the same two messages again.
        # That's why message 3 should be the same as message 1
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        subscription = dapr.subscribe(pubsub_name='pubsub', topic='example')

        # First message - text
        message1 = subscription.next_message()
        subscription.respond_success(message1)

        self.assertEqual('111', message1.id())
        self.assertEqual('app1', message1.source())
        self.assertEqual('com.example.type2', message1.type())
        self.assertEqual('1.0', message1.spec_version())
        self.assertEqual('text/plain', message1.data_content_type())
        self.assertEqual('TOPIC_A', message1.topic())
        self.assertEqual('pubsub', message1.pubsub_name())
        self.assertEqual(b'hello2', message1.raw_data())
        self.assertEqual('text/plain', message1.data_content_type())
        self.assertEqual('hello2', message1.data())

        # Second message - json
        message2 = subscription.next_message()
        subscription.respond_success(message2)

        self.assertEqual('222', message2.id())
        self.assertEqual('app1', message2.source())
        self.assertEqual('com.example.type2', message2.type())
        self.assertEqual('1.0', message2.spec_version())
        self.assertEqual('TOPIC_A', message2.topic())
        self.assertEqual('pubsub', message2.pubsub_name())
        self.assertEqual(b'{"a": 1}', message2.raw_data())
        self.assertEqual('application/json', message2.data_content_type())
        self.assertEqual({'a': 1}, message2.data())

        # On this call the stream is closed with an error. The client reconnects and reads the
        # next message from the new stream. Since we're working with a fake server, the messages
        # will be the same
        message3 = subscription.next_message()
        subscription.respond_success(message3)
        self.assertEqual('111', message3.id())
        self.assertEqual('app1', message3.source())
        self.assertEqual('com.example.type2', message3.type())
        self.assertEqual('1.0', message3.spec_version())
        self.assertEqual('text/plain', message3.data_content_type())
        self.assertEqual('TOPIC_A', message3.topic())
        self.assertEqual('pubsub', message3.pubsub_name())
        self.assertEqual(b'hello2', message3.raw_data())
        self.assertEqual('text/plain', message3.data_content_type())
        self.assertEqual('hello2', message3.data())

        subscription.close()

    def test_subscribe_topic_early_close(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        subscription = dapr.subscribe(pubsub_name='pubsub', topic='example')
        subscription.close()

        with self.assertRaises(StreamInactiveError):
            subscription.next_message()

    def _wait_for_topic_stream_ack(self, event_id: str, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if event_id in self._fake_dapr_server.topic_stream_acks:
                return True
            time.sleep(0.05)
        return False

    def test_subscribe_topic_reads_new_stream_after_transient_error(self):
        for status_code in (StatusCode.UNKNOWN, StatusCode.INTERNAL):
            with self.subTest(status_code=status_code):
                self._fake_dapr_server.topic_stream_failures = [status_code]
                self._fake_dapr_server.topic_stream_acks = []
                dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
                subscription = dapr.subscribe(pubsub_name='pubsub', topic='example')
                try:
                    message = subscription.next_message()
                    self.assertIsNotNone(message)
                    self.assertEqual('111', message.id())

                    subscription.respond_success(message)
                    self.assertTrue(self._wait_for_topic_stream_ack('111'))
                finally:
                    self._fake_dapr_server.topic_stream_failures = []
                    subscription.close()

    def test_subscribe_topic_reconnects_after_server_ends_stream(self):
        self._fake_dapr_server.topic_stream_failures = [StatusCode.OK]
        self._fake_dapr_server.topic_stream_acks = []
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        subscription = dapr.subscribe(pubsub_name='pubsub', topic='example')
        try:
            message = subscription.next_message()
            self.assertEqual('111', message.id())

            subscription.respond_success(message)
            self.assertTrue(self._wait_for_topic_stream_ack('111'))
        finally:
            self._fake_dapr_server.topic_stream_failures = []
            subscription.close()

    def test_subscribe_topic_raises_when_reconnects_keep_failing(self):
        for status_code in (StatusCode.UNKNOWN, StatusCode.OK):
            with self.subTest(status_code=status_code):
                self._fake_dapr_server.topic_stream_failures = [status_code] * 20
                dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
                subscription = dapr.subscribe(pubsub_name='pubsub', topic='example')
                try:
                    with patch.object(
                        subscription_module, '_reconnect_backoff_seconds', return_value=0
                    ) as backoff:
                        with self.assertRaisesRegex(StreamReconnectError, 'reconnect attempts'):
                            subscription.next_message()
                    streams_opened = 1 + MAX_RECONNECT_ATTEMPTS
                    failures_left = len(self._fake_dapr_server.topic_stream_failures)
                    self.assertEqual(20 - streams_opened, failures_left)
                    backoff_attempts = [call.args[0] for call in backoff.call_args_list]
                    self.assertEqual(list(range(1, MAX_RECONNECT_ATTEMPTS)), backoff_attempts)
                finally:
                    self._fake_dapr_server.topic_stream_failures = []
                    subscription.close()

    def test_subscribe_topic_close_interrupts_reconnect_backoff(self):
        self._fake_dapr_server.topic_stream_failures = [StatusCode.UNKNOWN] * 20
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        subscription = dapr.subscribe(pubsub_name='pubsub', topic='example')
        backoff_started = threading.Event()
        errors = []

        def start_backoff(reconnect_attempts):
            backoff_started.set()
            return 30

        def read_message():
            try:
                subscription.next_message()
            except Exception as e:
                errors.append(e)

        reader = threading.Thread(target=read_message)
        try:
            with patch.object(
                subscription_module, '_reconnect_backoff_seconds', side_effect=start_backoff
            ):
                reader.start()
                self.assertTrue(backoff_started.wait(timeout=5))
                subscription.close()
                reader.join(timeout=5)
            self.assertFalse(reader.is_alive())
            self.assertEqual(1, len(errors))
            self.assertIsInstance(errors[0], StreamInactiveError)
        finally:
            self._fake_dapr_server.topic_stream_failures = []
            subscription.close()
            if reader.is_alive():
                reader.join(timeout=5)

    def test_subscribe_topic_with_handler(self):
        # The fake server we're using sends two messages and then closes the stream
        # The client should be able to read both messages, handle the stream closure and reconnect
        # which will result in reading the same two messages again.
        # That's why message 3 should be the same as message 1
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        counter = 0
        close_fn_ready = threading.Event()

        def handler(message):
            nonlocal counter
            if counter == 0:
                self.assertEqual('111', message.id())
                self.assertEqual('app1', message.source())
                self.assertEqual('com.example.type2', message.type())
                self.assertEqual('1.0', message.spec_version())
                self.assertEqual('text/plain', message.data_content_type())
                self.assertEqual('TOPIC_A', message.topic())
                self.assertEqual('pubsub', message.pubsub_name())
                self.assertEqual(b'hello2', message.raw_data())
                self.assertEqual('text/plain', message.data_content_type())
                self.assertEqual('hello2', message.data())
            elif counter == 1:
                self.assertEqual('222', message.id())
                self.assertEqual('app1', message.source())
                self.assertEqual('com.example.type2', message.type())
                self.assertEqual('1.0', message.spec_version())
                self.assertEqual('TOPIC_A', message.topic())
                self.assertEqual('pubsub', message.pubsub_name())
                self.assertEqual(b'{"a": 1}', message.raw_data())
                self.assertEqual('application/json', message.data_content_type())
                self.assertEqual({'a': 1}, message.data())
            elif counter == 2:
                self.assertEqual('111', message.id())
                self.assertEqual('app1', message.source())
                self.assertEqual('com.example.type2', message.type())
                self.assertEqual('1.0', message.spec_version())
                self.assertEqual('text/plain', message.data_content_type())
                self.assertEqual('TOPIC_A', message.topic())
                self.assertEqual('pubsub', message.pubsub_name())
                self.assertEqual(b'hello2', message.raw_data())
                self.assertEqual('text/plain', message.data_content_type())
                self.assertEqual('hello2', message.data())
                # Close from the handler, so the stream always stops at the same point
                close_fn_ready.wait(timeout=5)
                close_fn()

            counter += 1

            return TopicEventResponse('success')

        close_fn = dapr.subscribe_with_handler(
            pubsub_name='pubsub', topic='example', handler_fn=handler
        )
        close_fn_ready.set()

        while counter < 3:
            time.sleep(0.1)  # Use sleep to prevent a busy-wait loop
        close_fn()

    def _start_handler_thread(self, dapr, handler):
        threads_before = set(threading.enumerate())
        close_fn = dapr.subscribe_with_handler(
            pubsub_name='pubsub', topic='example', handler_fn=handler
        )
        streaming_threads = [
            t
            for t in threading.enumerate()
            if t not in threads_before and 'stream_messages' in t.name
        ]
        self.assertEqual(1, len(streaming_threads))
        return close_fn, streaming_threads[0]

    def test_subscribe_topic_with_handler_retries_message_after_handler_error(self):
        self._fake_dapr_server.topic_stream_responses = []
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        handled_ids = []
        close_fn_ready = threading.Event()
        second_message_handled = threading.Event()

        def handler(message):
            handled_ids.append(message.id())
            if len(handled_ids) == 1:
                raise RuntimeError('handler failure')
            close_fn_ready.wait(timeout=5)
            close_fn()
            second_message_handled.set()
            return TopicEventResponse('success')

        with self.assertLogs('dapr.clients.grpc.client', level='ERROR') as logs:
            close_fn, streaming_thread = self._start_handler_thread(dapr, handler)
            close_fn_ready.set()
            self.assertTrue(second_message_handled.wait(timeout=5))
            close_fn()

        self.assertEqual(['111', '222'], handled_ids)
        self.assertEqual(
            [('111', TopicEventResponse('retry').status.value)],
            self._fake_dapr_server.topic_stream_responses,
        )
        self.assertIsNotNone(logs.records[0].exc_info)
        self.assertFalse(streaming_thread.is_alive())

    def test_subscribe_topic_with_handler_keeps_retrying_failed_reconnect(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        handled_ids = []
        third_message_handled = threading.Event()
        health_checks = 0

        def wait_for_sidecar():
            nonlocal health_checks
            health_checks += 1
            if health_checks <= 2:
                raise TimeoutError('sidecar unavailable')

        def handler(message):
            handled_ids.append(message.id())
            if len(handled_ids) == 3:
                third_message_handled.set()
            return TopicEventResponse('success')

        with (
            patch.object(DaprHealth, 'wait_for_sidecar', side_effect=wait_for_sidecar),
            patch.object(grpc_client, 'SUBSCRIPTION_RECONNECT_BACKOFF_SECONDS', 0.01),
        ):
            close_fn, streaming_thread = self._start_handler_thread(dapr, handler)
            try:
                self.assertTrue(third_message_handled.wait(timeout=5))
            finally:
                close_fn()

        self.assertEqual(['111', '222', '111'], handled_ids[:3])
        self.assertGreaterEqual(health_checks, 3)
        self.assertFalse(streaming_thread.is_alive())

    def test_subscribe_topic_with_handler_close_stops_reconnect_backoff(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        with (
            patch.object(
                DaprHealth, 'wait_for_sidecar', side_effect=TimeoutError('sidecar unavailable')
            ) as wait_for_sidecar,
            patch.object(grpc_client, 'SUBSCRIPTION_RECONNECT_BACKOFF_SECONDS', 30),
        ):
            close_fn, streaming_thread = self._start_handler_thread(
                dapr, lambda message: TopicEventResponse('success')
            )
            deadline = time.monotonic() + 5
            while wait_for_sidecar.call_count < 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertGreaterEqual(wait_for_sidecar.call_count, 1)
            time.sleep(0.2)

            started = time.monotonic()
            close_fn()
            elapsed = time.monotonic() - started

        self.assertLess(elapsed, 1)
        self.assertFalse(streaming_thread.is_alive())

    def test_subscribe_topic_with_handler_reconnects_after_stream_error(self):
        for status_code in (StatusCode.CANCELLED, StatusCode.NOT_FOUND):
            with self.subTest(status_code=status_code):
                self._fake_dapr_server.topic_stream_failures = [status_code]
                dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
                message_handled = threading.Event()

                def handler(message):
                    message_handled.set()
                    return TopicEventResponse('success')

                with (
                    patch.object(DaprHealth, 'wait_for_sidecar'),
                    patch.object(grpc_client, 'SUBSCRIPTION_RECONNECT_BACKOFF_SECONDS', 0.01),
                ):
                    close_fn, streaming_thread = self._start_handler_thread(dapr, handler)
                    try:
                        self.assertTrue(message_handled.wait(timeout=5))
                    finally:
                        self._fake_dapr_server.topic_stream_failures = []
                        close_fn()

                self.assertFalse(streaming_thread.is_alive())

    def test_subscribe_topic_with_handler_backs_off_after_stream_error(self):
        self._fake_dapr_server.topic_stream_failures = [StatusCode.NOT_FOUND]
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        message_handled = threading.Event()

        def handler(message):
            message_handled.set()
            return TopicEventResponse('success')

        with (
            patch.object(DaprHealth, 'wait_for_sidecar'),
            patch.object(grpc_client, 'SUBSCRIPTION_RECONNECT_BACKOFF_SECONDS', 30),
        ):
            close_fn, streaming_thread = self._start_handler_thread(dapr, handler)
            try:
                self.assertFalse(message_handled.wait(timeout=0.5))
            finally:
                self._fake_dapr_server.topic_stream_failures = []
                started = time.monotonic()
                close_fn()
                elapsed = time.monotonic() - started

        self.assertLess(elapsed, 1)
        self.assertFalse(streaming_thread.is_alive())

    @patch('dapr.clients.grpc.client.SUBSCRIPTION_CLOSE_TIMEOUT_SECONDS', 0.1)
    def test_subscribe_topic_with_handler_close_warns_when_thread_outlives_timeout(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        handler_started = threading.Event()
        handler_release = threading.Event()

        def handler(message):
            handler_started.set()
            handler_release.wait(timeout=5)
            return TopicEventResponse('success')

        threads_before = set(threading.enumerate())
        close_fn = dapr.subscribe_with_handler(
            pubsub_name='pubsub', topic='example', handler_fn=handler
        )
        streaming_threads = [
            t
            for t in threading.enumerate()
            if t not in threads_before and 'stream_messages' in t.name
        ]
        try:
            self.assertTrue(handler_started.wait(timeout=5))
            with self.assertLogs('dapr.clients.grpc.client', level='WARNING') as logs:
                close_fn()
            self.assertIn('still running', logs.output[0])
        finally:
            handler_release.set()
            for streaming_thread in streaming_threads:
                streaming_thread.join(timeout=5)
        self.assertFalse(any(t.is_alive() for t in streaming_threads))

    @patch.object(settings, 'DAPR_API_TOKEN', 'test-token')
    def test_dapr_api_token_insertion(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        resp = dapr.invoke_method(
            app_id='targetId',
            method_name='bytes',
            data=b'haha',
            content_type='text/plain',
            metadata=(
                ('key1', 'value1'),
                ('key2', 'value2'),
            ),
        )

        self.assertEqual(b'haha', resp.data)
        self.assertEqual('text/plain', resp.content_type)
        self.assertEqual(4, len(resp.headers))
        self.assertEqual(['value1'], resp.headers['hkey1'])
        self.assertEqual(['test-token'], resp.headers['hdapr-api-token'])

    def test_get_state_sends_read_consistency(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        dapr.get_state(store_name='statestore', key='key_1')
        self.assertEqual(
            Consistency.unspecified.value, self._fake_dapr_server.last_get_state_consistency
        )

        with self.assertRaises(ValueError):
            dapr.get_state(store_name='statestore', key='key_1', consistency='strong')

        # unspecified comes last so the recorded value changes back to it.
        for consistency in (Consistency.strong, Consistency.eventual, Consistency.unspecified):
            with self.subTest(consistency=consistency):
                dapr.get_state(store_name='statestore', key='key_1', consistency=consistency)
                self.assertEqual(
                    consistency.value, self._fake_dapr_server.last_get_state_consistency
                )

    def test_get_save_delete_state(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        key = 'key_1'
        value = 'value_1'
        options = StateOptions(
            consistency=Consistency.eventual,
            concurrency=Concurrency.first_write,
        )
        dapr.save_state(
            store_name='statestore',
            key=key,
            value=value,
            etag='fake_etag',
            options=options,
            state_metadata={'capitalize': '1'},
        )

        resp = dapr.get_state(store_name='statestore', key=key)
        self.assertEqual(resp.data, to_bytes(value.capitalize()))
        self.assertEqual(resp.etag, 'fake_etag')

        resp = dapr.get_state(store_name='statestore', key=key, state_metadata={'upper': '1'})
        self.assertEqual(resp.data, to_bytes(value.upper()))
        self.assertEqual(resp.etag, 'fake_etag')

        resp = dapr.get_state(store_name='statestore', key='NotValidKey')
        self.assertEqual(resp.data, b'')
        self.assertEqual(resp.etag, '')

        # Check a DaprGrpcError is raised
        self._fake_dapr_server.raise_exception_on_next_call(
            status_pb2.Status(code=code_pb2.INVALID_ARGUMENT, message='my invalid argument message')
        )
        with self.assertRaises(DaprGrpcError) as context:
            dapr.get_state(store_name='my_statestore', key='key||')

        dapr.delete_state(store_name='statestore', key=key)
        resp = dapr.get_state(store_name='statestore', key=key)
        self.assertEqual(resp.data, b'')
        self.assertEqual(resp.etag, '')

        with self.assertRaises(DaprGrpcError) as context:
            dapr.delete_state(store_name='statestore', key=key, state_metadata={'must_delete': '1'})
        print(context.exception)
        self.assertTrue('delete failed' in str(context.exception))

    def test_get_save_state_etag_none(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        value = 'test'
        no_etag_key = 'no_etag'
        empty_etag_key = 'empty_etag'
        dapr.save_state(
            store_name='statestore',
            key=no_etag_key,
            value=value,
        )

        dapr.save_state(store_name='statestore', key=empty_etag_key, value=value, etag='')

        resp = dapr.get_state(store_name='statestore', key=no_etag_key)
        self.assertEqual(resp.data, to_bytes(value))
        self.assertEqual(resp.etag, 'ETAG_WAS_NONE')

        resp = dapr.get_state(store_name='statestore', key=empty_etag_key)
        self.assertEqual(resp.data, to_bytes(value))
        self.assertEqual(resp.etag, '')

    def test_transaction_then_get_states(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        key = str(uuid.uuid4())
        value = str(uuid.uuid4())
        another_key = str(uuid.uuid4())
        another_value = str(uuid.uuid4())

        dapr.execute_state_transaction(
            store_name='statestore',
            operations=[
                TransactionalStateOperation(
                    key=key, data=value, etag='foo', metadata={'outbox.projection': 'true'}
                ),
                TransactionalStateOperation(key=another_key, data=another_value),
            ],
            transactional_metadata={'metakey': 'metavalue'},
        )

        self.assertEqual(
            self._fake_dapr_server.transaction_operation_metadata[key],
            {'outbox.projection': 'true'},
        )
        self.assertEqual(self._fake_dapr_server.transaction_operation_metadata[another_key], {})

        resp = dapr.get_bulk_state(store_name='statestore', keys=[key, another_key])
        self.assertEqual(resp.items[0].key, key)
        self.assertEqual(resp.items[0].data, to_bytes(value))
        self.assertEqual(resp.items[0].etag, 'foo')
        self.assertEqual(resp.items[1].key, another_key)
        self.assertEqual(resp.items[1].data, to_bytes(another_value))
        self.assertEqual(resp.items[1].etag, 'ETAG_WAS_NONE')

        resp = dapr.get_bulk_state(
            store_name='statestore', keys=[key, another_key], states_metadata={'upper': '1'}
        )
        self.assertEqual(resp.items[0].key, key)
        self.assertEqual(resp.items[0].data, to_bytes(value.upper()))
        self.assertEqual(resp.items[1].key, another_key)
        self.assertEqual(resp.items[1].data, to_bytes(another_value.upper()))

        dapr.execute_state_transaction(
            store_name='statestore',
            operations=[
                TransactionalStateOperation(
                    key=key, operation_type=TransactionOperationType.delete
                ),
                TransactionalStateOperation(
                    key=another_key, operation_type=TransactionOperationType.delete
                ),
            ],
        )
        resp = dapr.get_state(store_name='statestore', key=key)
        self.assertEqual(resp.data, b'')

        resp = dapr.get_state(store_name='statestore', key=another_key)
        self.assertEqual(resp.data, b'')

        self._fake_dapr_server.raise_exception_on_next_call(
            status_pb2.Status(code=code_pb2.INVALID_ARGUMENT, message='my invalid argument message')
        )
        with self.assertRaises(DaprGrpcError):
            dapr.execute_state_transaction(
                store_name='statestore',
                operations=[
                    TransactionalStateOperation(key=key, data=value, etag='foo'),
                    TransactionalStateOperation(key=another_key, data=another_value),
                ],
                transactional_metadata={'metakey': 'metavalue'},
            )

    def test_bulk_save_then_get_states(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        key = str(uuid.uuid4())
        value = str(uuid.uuid4())
        another_key = str(uuid.uuid4())
        another_value = str(uuid.uuid4())

        dapr.save_bulk_state(
            store_name='statestore',
            states=[
                StateItem(key=key, value=value, metadata={'capitalize': '1'}),
                StateItem(key=another_key, value=another_value, etag='1'),
            ],
            metadata=(('metakey', 'metavalue'),),
        )

        resp = dapr.get_bulk_state(store_name='statestore', keys=[key, another_key])
        self.assertEqual(resp.items[0].key, key)
        self.assertEqual(resp.items[0].etag, 'ETAG_WAS_NONE')
        self.assertEqual(resp.items[0].data, to_bytes(value.capitalize()))
        self.assertEqual(resp.items[1].key, another_key)
        self.assertEqual(resp.items[1].data, to_bytes(another_value))
        self.assertEqual(resp.items[1].etag, '1')

        resp = dapr.get_bulk_state(
            store_name='statestore', keys=[key, another_key], states_metadata={'upper': '1'}
        )
        self.assertEqual(resp.items[0].key, key)
        self.assertEqual(resp.items[0].etag, 'ETAG_WAS_NONE')
        self.assertEqual(resp.items[0].data, to_bytes(value.upper()))
        self.assertEqual(resp.items[1].key, another_key)
        self.assertEqual(resp.items[1].etag, '1')
        self.assertEqual(resp.items[1].data, to_bytes(another_value.upper()))

        self._fake_dapr_server.raise_exception_on_next_call(
            status_pb2.Status(code=code_pb2.INVALID_ARGUMENT, message='my invalid argument message')
        )
        with self.assertRaises(DaprGrpcError):
            dapr.save_bulk_state(
                store_name='statestore',
                states=[
                    StateItem(key=key, value=value, metadata={'capitalize': '1'}),
                    StateItem(key=another_key, value=another_value, etag='1'),
                ],
                metadata=(('metakey', 'metavalue'),),
            )

        self._fake_dapr_server.raise_exception_on_next_call(
            status_pb2.Status(code=code_pb2.INVALID_ARGUMENT, message='my invalid argument message')
        )
        with self.assertRaises(DaprGrpcError):
            dapr.get_bulk_state(
                store_name='statestore', keys=[key, another_key], states_metadata={'upper': '1'}
            )

    def test_get_secret(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        key1 = 'key_1'
        resp = dapr.get_secret(
            store_name='store_1',
            key=key1,
            metadata=(
                ('key1', 'value1'),
                ('key2', 'value2'),
            ),
        )

        self.assertEqual(1, len(resp.headers))
        self.assertEqual([key1], resp.headers['keyh'])
        self.assertEqual({key1: 'val'}, resp._secret)

    def test_get_secret_metadata_absent(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        key1 = 'key_1'
        resp = dapr.get_secret(
            store_name='store_1',
            key=key1,
        )

        self.assertEqual(1, len(resp.headers))
        self.assertEqual([key1], resp.headers['keyh'])
        self.assertEqual({key1: 'val'}, resp._secret)

    def test_get_bulk_secret(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        resp = dapr.get_bulk_secret(
            store_name='store_1',
            metadata=(
                ('key1', 'value1'),
                ('key2', 'value2'),
            ),
        )

        self.assertEqual(1, len(resp.headers))
        self.assertEqual(['bulk'], resp.headers['keyh'])
        self.assertEqual({'keya': {'keyb': 'val'}}, resp._secrets)

    def test_get_bulk_secret_metadata_absent(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        resp = dapr.get_bulk_secret(store_name='store_1')

        self.assertEqual(1, len(resp.headers))
        self.assertEqual(['bulk'], resp.headers['keyh'])
        self.assertEqual({'keya': {'keyb': 'val'}}, resp._secrets)

    def test_get_configuration(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        keys = ['k', 'k1']
        value = 'value'
        version = '1.5.0'
        metadata = {}

        resp = dapr.get_configuration(store_name='configurationstore', keys=keys)
        self.assertEqual(len(resp.items), len(keys))
        self.assertIn(keys[0], resp.items)
        item = resp.items[keys[0]]
        self.assertEqual(item.value, value)
        self.assertEqual(item.version, version)
        self.assertEqual(item.metadata, metadata)

        resp = dapr.get_configuration(
            store_name='configurationstore', keys=keys, config_metadata=metadata
        )
        self.assertEqual(len(resp.items), len(keys))
        self.assertIn(keys[0], resp.items)
        item = resp.items[keys[0]]
        self.assertEqual(item.value, value)
        self.assertEqual(item.version, version)
        self.assertEqual(item.metadata, metadata)

    def test_subscribe_configuration(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        def mock_watch(self, stub, store_name, keys, handler, config_metadata):
            handler(
                'id',
                ConfigurationResponse(
                    items={'k': ConfigurationItem(value='test', version='1.7.0')}
                ),
            )
            return 'id'

        def handler(id: str, resp: ConfigurationResponse):
            self.assertEqual(resp.items['k'].value, 'test')
            self.assertEqual(resp.items['k'].version, '1.7.0')

        with patch.object(ConfigurationWatcher, 'watch_configuration', mock_watch):
            dapr.subscribe_configuration(
                store_name='configurationstore', keys=['k'], handler=handler
            )

    def test_unsubscribe_configuration(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        # Like daprd, the fake sidecar answers ok=False for an id it has no subscription for.
        res = dapr.unsubscribe_configuration(store_name='configurationstore', id='k')
        self.assertFalse(res)

    def test_query_state(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        resp = dapr.query_state(
            store_name='statestore',
            query=json.dumps({'filter': {}, 'page': {'limit': 2}}),
        )
        self.assertEqual(resp.results[0].key, '1')
        self.assertEqual(len(resp.results), 2)

        resp = dapr.query_state(
            store_name='statestore',
            query=json.dumps({'filter': {}, 'page': {'limit': 3, 'token': '3'}}),
        )
        self.assertEqual(resp.results[0].key, '3')
        self.assertEqual(len(resp.results), 3)

        self._fake_dapr_server.raise_exception_on_next_call(
            status_pb2.Status(code=code_pb2.INVALID_ARGUMENT, message='my invalid argument message')
        )
        with self.assertRaises(DaprGrpcError):
            dapr.query_state(
                store_name='statestore',
                query=json.dumps({'filter': {}, 'page': {'limit': 3, 'token': '3'}}),
            )

    def test_shutdown(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        dapr.shutdown()
        self.assertTrue(self._fake_dapr_server.shutdown_received)

    def test_wait_ok(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        dapr.wait(0.1)

    def test_wait_timeout(self):
        # First, pick an unused port
        port = 0
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(('', 0))
            port = s.getsockname()[1]
        dapr = DaprGrpcClient(f'localhost:{port}')
        with self.assertRaises(Exception) as context:
            dapr.wait(0.1)
        self.assertIsInstance(context.exception, (ConnectionRefusedError, TimeoutError))

    def test_lock_acquire_success(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        # Lock parameters
        store_name = 'lockstore'
        resource_id = str(uuid.uuid4())
        lock_owner = str(uuid.uuid4())
        expiry_in_seconds = 60

        success = dapr.try_lock(store_name, resource_id, lock_owner, expiry_in_seconds)
        self.assertTrue(success)
        unlock_response = dapr.unlock(store_name, resource_id, lock_owner)
        self.assertEqual(UnlockResponseStatus.success, unlock_response.status)

    def test_lock_release_twice_fails(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        # Lock parameters
        store_name = 'lockstore'
        resource_id = str(uuid.uuid4())
        lock_owner = str(uuid.uuid4())
        expiry_in_seconds = 60

        success = dapr.try_lock(store_name, resource_id, lock_owner, expiry_in_seconds)
        self.assertTrue(success)
        unlock_response = dapr.unlock(store_name, resource_id, lock_owner)
        self.assertEqual(UnlockResponseStatus.success, unlock_response.status)
        # If client tries again it will discover the lock is gone
        unlock_response = dapr.unlock(store_name, resource_id, lock_owner)
        self.assertEqual(UnlockResponseStatus.lock_does_not_exist, unlock_response.status)

    def test_lock_conflict(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        # Lock parameters
        store_name = 'lockstore'
        resource_id = str(uuid.uuid4())
        first_client_id = str(uuid.uuid4())
        second_client_id = str(uuid.uuid4())
        expiry_in_seconds = 60

        # First client succeeds
        success = dapr.try_lock(store_name, resource_id, first_client_id, expiry_in_seconds)
        self.assertTrue(success)
        # Second client tries and fails - resource already acquired
        success = dapr.try_lock(store_name, resource_id, second_client_id, expiry_in_seconds)
        self.assertFalse(success)
        # Second client is a sneaky fellow and tries to release a lock it doesn't own
        unlock_response = dapr.unlock(store_name, resource_id, second_client_id)
        self.assertEqual(UnlockResponseStatus.lock_belongs_to_others, unlock_response.status)
        # First client can stil return the lock as rightful owner
        unlock_response = dapr.unlock(store_name, resource_id, first_client_id)
        self.assertEqual(UnlockResponseStatus.success, unlock_response.status)

    def test_lock_not_previously_acquired(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        unlock_response = dapr.unlock(
            store_name='lockstore', resource_id=str(uuid.uuid4()), lock_owner=str(uuid.uuid4())
        )
        self.assertEqual(UnlockResponseStatus.lock_does_not_exist, unlock_response.status)

    def test_lock_release_twice_fails_with_context_manager(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        # Lock parameters
        store_name = 'lockstore'
        resource_id = str(uuid.uuid4())
        first_client_id = str(uuid.uuid4())
        second_client_id = str(uuid.uuid4())
        expiry = 60

        with dapr.try_lock(store_name, resource_id, first_client_id, expiry) as first_lock:
            self.assertTrue(first_lock.success)
            # If another client tries to acquire the same lock it will fail
            with dapr.try_lock(store_name, resource_id, second_client_id, expiry) as second_lock:
                self.assertFalse(second_lock.success)
        # At this point lock was auto-released
        # If client tries again it will discover the lock is gone
        unlock_response = dapr.unlock(store_name, resource_id, first_client_id)
        self.assertEqual(UnlockResponseStatus.lock_does_not_exist, unlock_response.status)

    def test_lock_are_not_reentrant(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        # Lock parameters
        store_name = 'lockstore'
        resource_id = str(uuid.uuid4())
        client_id = str(uuid.uuid4())
        expiry_in_s = 60

        with dapr.try_lock(store_name, resource_id, client_id, expiry_in_s) as first_attempt:
            self.assertTrue(first_attempt.success)
            # If the same client tries to acquire the same lock again it will fail.
            with dapr.try_lock(store_name, resource_id, client_id, expiry_in_s) as second_attempt:
                self.assertFalse(second_attempt.success)

    def test_lock_input_validation(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        # Sane parameters
        store_name = 'lockstore'
        resource_id = str(uuid.uuid4())
        client_id = str(uuid.uuid4())
        expiry_in_s = 60
        # Invalid inputs for string arguments
        for invalid_input in [None, '', '   ']:
            # store_name
            with self.assertRaises(ValueError):
                with dapr.try_lock(invalid_input, resource_id, client_id, expiry_in_s) as res:
                    self.assertTrue(res.success)
            # resource_id
            with self.assertRaises(ValueError):
                with dapr.try_lock(store_name, invalid_input, client_id, expiry_in_s) as res:
                    self.assertTrue(res.success)
            # client_id
            with self.assertRaises(ValueError):
                with dapr.try_lock(store_name, resource_id, invalid_input, expiry_in_s) as res:
                    self.assertTrue(res.success)
        # Invalid inputs for expiry_in_s
        for invalid_input in [None, -1, 0]:
            with self.assertRaises(ValueError):
                with dapr.try_lock(store_name, resource_id, client_id, invalid_input) as res:
                    self.assertTrue(res.success)

    def test_unlock_input_validation(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        # Sane parameters
        store_name = 'lockstore'
        resource_id = str(uuid.uuid4())
        client_id = str(uuid.uuid4())
        # Invalid inputs for string arguments
        for invalid_input in [None, '', '   ']:
            # store_name
            with self.assertRaises(ValueError):
                dapr.unlock(invalid_input, resource_id, client_id)
            # resource_id
            with self.assertRaises(ValueError):
                dapr.unlock(store_name, invalid_input, client_id)
            # client_id
            with self.assertRaises(ValueError):
                dapr.unlock(store_name, resource_id, invalid_input)

    #
    # Tests for Metadata API
    #

    def test_get_metadata(self):
        with DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}') as dapr:
            response = dapr.get_metadata()

            self.assertIsNotNone(response)

            self.assertEqual(response.application_id, 'myapp')

            actors = response.active_actors_count
            self.assertIsNotNone(actors)
            self.assertTrue(len(actors) > 0)
            for actorType, count in actors.items():
                # Assert both are non-null and non-empty/zero
                self.assertTrue(actorType)
                self.assertTrue(count)

            self.assertIsNotNone(response.registered_components)
            self.assertTrue(len(response.registered_components) > 0)
            components = {c.name: c for c in response.registered_components}
            # common tests for all components
            for c in components.values():
                self.assertTrue(c.name)
                self.assertTrue(c.type)
                self.assertIsNotNone(c.version)
                self.assertIsNotNone(c.capabilities)
            self.assertTrue('ETAG' in components['statestore'].capabilities)

            self.assertIsNotNone(response.extended_metadata)

    def test_set_metadata(self):
        metadata_key = 'test_set_metadata_attempt'
        with DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}') as dapr:
            for metadata_value in [str(i) for i in range(10)]:
                dapr.set_metadata(attributeName=metadata_key, attributeValue=metadata_value)
                response = dapr.get_metadata()
                self.assertIsNotNone(response)
                self.assertIsNotNone(response.extended_metadata)
                self.assertEqual(response.extended_metadata[metadata_key], metadata_value)
            # Empty string and blank strings should be accepted just fine
            # by this API
            for metadata_value in ['', '    ']:
                dapr.set_metadata(attributeName=metadata_key, attributeValue=metadata_value)
                response = dapr.get_metadata()
                self.assertIsNotNone(response)
                self.assertIsNotNone(response.extended_metadata)
                self.assertEqual(response.extended_metadata[metadata_key], metadata_value)

    def test_set_metadata_input_validation(self):
        valid_attr_name = 'attribute name'
        valid_attr_value = 'attribute value'
        # Invalid inputs for string arguments
        with DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}') as dapr:
            for invalid_attr_name in [None, '', '   ']:
                with self.assertRaises(ValueError):
                    dapr.set_metadata(invalid_attr_name, valid_attr_value)
            # We are less strict with attribute values - we just cannot accept None
            for invalid_attr_value in [None]:
                with self.assertRaises(ValueError):
                    dapr.set_metadata(valid_attr_name, invalid_attr_value)

    #
    # Tests for Cryptography API
    #

    def test_encrypt_empty_component_name(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        with self.assertRaises(ValueError) as err:
            options = EncryptOptions(
                component_name='',
                key_name='crypto_key',
                key_wrap_algorithm='RSA',
            )
            dapr.encrypt(
                data='hello dapr',
                options=options,
            )
            self.assertIn('component_name', str(err))

    def test_encrypt_empty_key_name(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        with self.assertRaises(ValueError) as err:
            options = EncryptOptions(
                component_name='crypto_component',
                key_name='',
                key_wrap_algorithm='RSA',
            )
            dapr.encrypt(
                data='hello dapr',
                options=options,
            )
            self.assertIn('key_name', str(err))

    def test_encrypt_empty_key_wrap_algorithm(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        with self.assertRaises(ValueError) as err:
            options = EncryptOptions(
                component_name='crypto_component',
                key_name='crypto_key',
                key_wrap_algorithm='',
            )
            dapr.encrypt(
                data='hello dapr',
                options=options,
            )
            self.assertIn('key_wrap_algorithm', str(err))

    def test_encrypt_string_data_read_all(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        options = EncryptOptions(
            component_name='crypto_component',
            key_name='crypto_key',
            key_wrap_algorithm='RSA',
        )
        resp = dapr.encrypt(
            data='hello dapr',
            options=options,
        )
        self.assertEqual(resp.read(), b'HELLO DAPR')

    def test_encrypt_string_data_read_chunks(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        options = EncryptOptions(
            component_name='crypto_component',
            key_name='crypto_key',
            key_wrap_algorithm='RSA',
        )
        resp = dapr.encrypt(
            data='hello dapr',
            options=options,
        )
        self.assertEqual(resp.read(5), b'HELLO')
        self.assertEqual(resp.read(5), b' DAPR')

    def test_encrypt_file_data_read_all(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        with tempfile.TemporaryFile(mode='w+b') as temp_file:
            temp_file.write(b'hello dapr')
            temp_file.seek(0)

            options = EncryptOptions(
                component_name='crypto_component',
                key_name='crypto_key',
                key_wrap_algorithm='RSA',
            )
            resp = dapr.encrypt(
                data=temp_file.read(),
                options=options,
            )
            self.assertEqual(resp.read(), b'HELLO DAPR')

    def test_encrypt_file_data_read_chunks(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        with tempfile.TemporaryFile(mode='w+b') as temp_file:
            temp_file.write(b'hello dapr')
            temp_file.seek(0)

            options = EncryptOptions(
                component_name='crypto_component',
                key_name='crypto_key',
                key_wrap_algorithm='RSA',
            )
            resp = dapr.encrypt(
                data=temp_file.read(),
                options=options,
            )
            self.assertEqual(resp.read(5), b'HELLO')
            self.assertEqual(resp.read(5), b' DAPR')

    def test_decrypt_empty_component_name(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        with self.assertRaises(ValueError) as err:
            options = DecryptOptions(
                component_name='',
            )
            dapr.decrypt(
                data='HELLO DAPR',
                options=options,
            )
            self.assertIn('component_name', str(err))

    def test_decrypt_string_data_read_all(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        options = DecryptOptions(
            component_name='crypto_component',
        )
        resp = dapr.decrypt(
            data='HELLO DAPR',
            options=options,
        )
        self.assertEqual(resp.read(), b'hello dapr')

    def test_decrypt_string_data_read_chunks(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        options = DecryptOptions(
            component_name='crypto_component',
        )
        resp = dapr.decrypt(
            data='HELLO DAPR',
            options=options,
        )
        self.assertEqual(resp.read(5), b'hello')
        self.assertEqual(resp.read(5), b' dapr')

    def test_decrypt_file_data_read_all(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        with tempfile.TemporaryFile(mode='w+b') as temp_file:
            temp_file.write(b'HELLO DAPR')
            temp_file.seek(0)

            options = DecryptOptions(
                component_name='crypto_component',
            )
            resp = dapr.decrypt(
                data=temp_file.read(),
                options=options,
            )
            self.assertEqual(resp.read(), b'hello dapr')

    def test_decrypt_file_data_read_chunks(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        with tempfile.TemporaryFile(mode='w+b') as temp_file:
            temp_file.write(b'HELLO DAPR')
            temp_file.seek(0)

            options = DecryptOptions(
                component_name='crypto_component',
            )
            resp = dapr.decrypt(
                data=temp_file.read(),
                options=options,
            )
            self.assertEqual(resp.read(5), b'hello')
            self.assertEqual(resp.read(5), b' dapr')

    def test_converse_alpha1_basic(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        inputs = [
            conversation.ConversationInput(content='Hello', role='user'),
            conversation.ConversationInput(content='How are you?', role='user'),
        ]

        response = dapr.converse_alpha1(name='test-llm', inputs=inputs)

        # Check response structure
        self.assertIsNotNone(response)
        self.assertEqual(len(response.outputs), 2)
        self.assertEqual(response.outputs[0].result, 'Response to: Hello')
        self.assertEqual(response.outputs[1].result, 'Response to: How are you?')

    def test_converse_alpha1_with_options(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        inputs = [conversation.ConversationInput(content='Hello', role='user', scrub_pii=True)]

        response = dapr.converse_alpha1(
            name='test-llm',
            inputs=inputs,
            context_id='chat-123',
            temperature=0.7,
            scrub_pii=True,
            metadata={'key': 'value'},
        )

        self.assertIsNotNone(response)
        self.assertEqual(len(response.outputs), 1)
        self.assertEqual(response.outputs[0].result, 'Response to: Hello')

    def test_converse_alpha1_error_handling(self):
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        # Setup server to raise an exception
        self._fake_dapr_server.raise_exception_on_next_call(
            status_pb2.Status(code=code_pb2.INVALID_ARGUMENT, message='Invalid argument')
        )

        inputs = [conversation.ConversationInput(content='Hello', role='user')]

        with self.assertRaises(DaprGrpcError) as context:
            dapr.converse_alpha1(name='test-llm', inputs=inputs)
        self.assertTrue('Invalid argument' in str(context.exception))

    def test_converse_alpha2_basic_user_message(self):
        """Test basic Alpha2 conversation with user messages."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        # Create user message
        user_message = conversation.ConversationMessage(
            of_user=conversation.ConversationMessageOfUser(
                name='TestUser',
                content=[conversation.ConversationMessageContent(text='Hello, how are you?')],
            )
        )

        # Create Alpha2 input
        input_alpha2 = conversation.ConversationInputAlpha2(
            messages=[user_message], scrub_pii=False
        )

        response = dapr.converse_alpha2(name='test-llm', inputs=[input_alpha2])

        # Check response structure
        self.assertIsNotNone(response)
        self.assertEqual(len(response.outputs), 1)
        self.assertEqual(len(response.outputs[0].choices), 1)

        choice = response.outputs[0].choices[0]
        self.assertEqual(choice.finish_reason, 'stop')
        self.assertEqual(choice.index, 0)
        self.assertEqual(choice.message.content, 'Response to user: Hello, how are you?')
        self.assertEqual(len(choice.message.tool_calls), 0)

    def test_converse_alpha2_with_tools_weather_request(self):
        """Test Alpha2 conversation with tool calling for weather requests."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        # Create weather tool
        weather_tool = conversation.ConversationTools(
            function=conversation.ConversationToolsFunction(
                name='get_weather',
                description='Get current weather information',
                parameters={
                    'type': 'object',
                    'properties': {
                        'location': {'type': 'string', 'description': 'Location for weather info'}
                    },
                    'required': ['location'],
                },
            )
        )

        # Create user message asking for weather
        user_message = conversation.ConversationMessage(
            of_user=conversation.ConversationMessageOfUser(
                content=[conversation.ConversationMessageContent(text="What's the weather like?")]
            )
        )

        input_alpha2 = conversation.ConversationInputAlpha2(messages=[user_message])

        response = dapr.converse_alpha2(
            name='test-llm', inputs=[input_alpha2], tools=[weather_tool], tool_choice='auto'
        )

        # Check response structure with tool call
        self.assertIsNotNone(response)
        self.assertEqual(len(response.outputs), 1)
        self.assertEqual(len(response.outputs[0].choices), 1)

        choice = response.outputs[0].choices[0]
        self.assertEqual(choice.finish_reason, 'tool_calls')
        self.assertEqual(choice.index, 0)
        self.assertEqual(choice.message.content, "I'll check the weather for you.")
        self.assertEqual(len(choice.message.tool_calls), 1)

        tool_call = choice.message.tool_calls[0]
        self.assertEqual(tool_call.function.name, 'get_weather')
        self.assertEqual(
            tool_call.function.arguments, '{"location": "San Francisco", "unit": "celsius"}'
        )
        self.assertTrue(tool_call.id.startswith('call_'))

    def test_converse_alpha2_system_message(self):
        """Test Alpha2 conversation with system messages."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        # Create system message
        system_message = conversation.ConversationMessage(
            of_system=conversation.ConversationMessageOfSystem(
                content=[
                    conversation.ConversationMessageContent(text='You are a helpful assistant.')
                ]
            )
        )

        input_alpha2 = conversation.ConversationInputAlpha2(messages=[system_message])

        response = dapr.converse_alpha2(name='test-llm', inputs=[input_alpha2])

        # Check response
        self.assertIsNotNone(response)
        choice = response.outputs[0].choices[0]
        self.assertEqual(
            choice.message.content, 'System acknowledged: You are a helpful assistant.'
        )

    def test_converse_alpha2_developer_message(self):
        """Test Alpha2 conversation with developer messages."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        # Create developer message
        developer_message = conversation.ConversationMessage(
            of_developer=conversation.ConversationMessageOfDeveloper(
                name='DevTeam',
                content=[
                    conversation.ConversationMessageContent(text='Debug: Processing user input')
                ],
            )
        )

        input_alpha2 = conversation.ConversationInputAlpha2(messages=[developer_message])

        response = dapr.converse_alpha2(name='test-llm', inputs=[input_alpha2])

        # Check response
        self.assertIsNotNone(response)
        choice = response.outputs[0].choices[0]
        self.assertEqual(
            choice.message.content, 'Developer note processed: Debug: Processing user input'
        )

    def test_converse_alpha2_tool_message(self):
        """Test Alpha2 conversation with tool messages."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        # Create tool message
        tool_message = conversation.ConversationMessage(
            of_tool=conversation.ConversationMessageOfTool(
                tool_id='call_123',
                name='get_weather',
                content=[
                    conversation.ConversationMessageContent(
                        text='{"temperature": 22, "condition": "sunny"}'
                    )
                ],
            )
        )

        input_alpha2 = conversation.ConversationInputAlpha2(messages=[tool_message])

        response = dapr.converse_alpha2(name='test-llm', inputs=[input_alpha2])

        # Check response
        self.assertIsNotNone(response)
        choice = response.outputs[0].choices[0]
        self.assertEqual(
            choice.message.content,
            'Tool result processed: {"temperature": 22, "condition": "sunny"}',
        )

    def test_converse_alpha2_assistant_message(self):
        """Test Alpha2 conversation with assistant messages."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        # Create assistant message
        assistant_message = conversation.ConversationMessage(
            of_assistant=conversation.ConversationMessageOfAssistant(
                content=[conversation.ConversationMessageContent(text='I understand your request.')]
            )
        )

        input_alpha2 = conversation.ConversationInputAlpha2(messages=[assistant_message])

        response = dapr.converse_alpha2(name='test-llm', inputs=[input_alpha2])

        # Check response
        self.assertIsNotNone(response)
        choice = response.outputs[0].choices[0]
        self.assertEqual(choice.message.content, 'Assistant continued: I understand your request.')

    def test_converse_alpha2_multiple_messages(self):
        """Test Alpha2 conversation with multiple messages in one input."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        # Create multiple messages
        system_message = conversation.ConversationMessage(
            of_system=conversation.ConversationMessageOfSystem(
                content=[conversation.ConversationMessageContent(text='You are helpful.')]
            )
        )

        user_message = conversation.ConversationMessage(
            of_user=conversation.ConversationMessageOfUser(
                content=[conversation.ConversationMessageContent(text='Hello!')]
            )
        )

        input_alpha2 = conversation.ConversationInputAlpha2(messages=[system_message, user_message])

        response = dapr.converse_alpha2(name='test-llm', inputs=[input_alpha2])

        # Check response has choices for both messages
        self.assertIsNotNone(response)
        self.assertEqual(len(response.outputs), 1)
        self.assertEqual(len(response.outputs[0].choices), 2)

        # Check individual responses
        self.assertEqual(
            response.outputs[0].choices[0].message.content, 'System acknowledged: You are helpful.'
        )
        self.assertEqual(response.outputs[0].choices[1].message.content, 'Response to user: Hello!')

    def test_converse_alpha2_with_context_and_options(self):
        """Test Alpha2 conversation with context ID and various options."""
        from google.protobuf.any_pb2 import Any as GrpcAny

        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        user_message = conversation.ConversationMessage(
            of_user=conversation.ConversationMessageOfUser(
                content=[conversation.ConversationMessageContent(text='Continue our conversation')]
            )
        )

        input_alpha2 = conversation.ConversationInputAlpha2(messages=[user_message], scrub_pii=True)

        # Create custom parameters
        params = {'custom_param': GrpcAny(value=b'{"setting": "value"}')}

        response = dapr.converse_alpha2(
            name='test-llm',
            inputs=[input_alpha2],
            context_id='chat-session-123',
            parameters=params,
            metadata={'env': 'test'},
            scrub_pii=True,
            temperature=0.7,
            tool_choice='none',
        )

        # Check response
        self.assertIsNotNone(response)
        self.assertEqual(response.context_id, 'chat-session-123')
        choice = response.outputs[0].choices[0]
        self.assertEqual(choice.message.content, 'Response to user: Continue our conversation')

    def test_converse_alpha2_error_handling(self):
        """Test Alpha2 conversation error handling."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        # Setup server to raise an exception
        self._fake_dapr_server.raise_exception_on_next_call(
            status_pb2.Status(code=code_pb2.INVALID_ARGUMENT, message='Alpha2 Invalid argument')
        )

        user_message = conversation.ConversationMessage(
            of_user=conversation.ConversationMessageOfUser(
                content=[conversation.ConversationMessageContent(text='Test error')]
            )
        )

        input_alpha2 = conversation.ConversationInputAlpha2(messages=[user_message])

        with self.assertRaises(DaprGrpcError) as context:
            dapr.converse_alpha2(name='test-llm', inputs=[input_alpha2])
        self.assertTrue('Alpha2 Invalid argument' in str(context.exception))

    def test_converse_alpha2_tool_choice_specific(self):
        """Test Alpha2 conversation with specific tool choice."""

        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        # Create multiple tools
        weather_tool = conversation.ConversationTools(
            function=conversation.ConversationToolsFunction(
                name='get_weather', description='Get weather information'
            )
        )

        calculator_tool = conversation.ConversationTools(
            function=conversation.ConversationToolsFunction(
                name='calculate', description='Perform calculations'
            )
        )

        user_message = conversation.ConversationMessage(
            of_user=conversation.ConversationMessageOfUser(
                content=[conversation.ConversationMessageContent(text="What's the weather today?")]
            )
        )

        input_alpha2 = conversation.ConversationInputAlpha2(messages=[user_message])

        response = dapr.converse_alpha2(
            name='test-llm',
            inputs=[input_alpha2],
            tools=[weather_tool, calculator_tool],
            tool_choice='get_weather',  # Force specific tool
        )

        # Even though we specified a specific tool, our mock will still trigger
        # based on content matching "weather"
        self.assertIsNotNone(response)
        choice = response.outputs[0].choices[0]
        if 'weather' in choice.message.content.lower():
            self.assertEqual(choice.finish_reason, 'tool_calls')

    #
    # Tests for Jobs API
    #

    def test_schedule_job_success(self):
        """Test successful job scheduling."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        job = Job(name='test-job', schedule='@every 1m')

        # Schedule the job
        response = dapr.schedule_job(job)

        # Verify response type
        self.assertIsInstance(response, DaprResponse)

        # Verify job was stored in fake server
        self.assertIn('test-job', self._fake_dapr_server.jobs)
        stored_job = self._fake_dapr_server.jobs['test-job']
        stored_job_overwrite = self._fake_dapr_server.job_overwrites['test-job']
        self.assertEqual(stored_job.name, 'test-job')
        self.assertEqual(stored_job.schedule, '@every 1m')
        self.assertEqual(stored_job_overwrite, False)
        # Verify data field is always set (even if empty)
        self.assertTrue(stored_job.HasField('data'))

    def test_schedule_job_success_with_overwrite(self):
        """Test successful job scheduling."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        job = Job(name='test-job', schedule='@every 1m')

        # Schedule the job
        response = dapr.schedule_job(job=job, overwrite=True)

        # Verify response type
        self.assertIsInstance(response, DaprResponse)

        # Verify job was stored in fake server
        self.assertIn('test-job', self._fake_dapr_server.jobs)
        stored_job = self._fake_dapr_server.jobs['test-job']
        stored_job_overwrite = self._fake_dapr_server.job_overwrites['test-job']
        self.assertEqual(stored_job.name, 'test-job')
        self.assertEqual(stored_job.schedule, '@every 1m')
        self.assertEqual(stored_job_overwrite, True)
        # Verify data field is always set (even if empty)
        self.assertTrue(stored_job.HasField('data'))

    def test_schedule_job_success_with_data(self):
        """Test successful job scheduling with data payload."""
        from google.protobuf.any_pb2 import Any as GrpcAny

        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        # Create job data
        data = GrpcAny()
        data.value = b'{"message": "Hello from job!", "priority": "high"}'

        job = Job(name='test-job-with-data', schedule='@every 2m', data=data, repeats=3, ttl='10m')

        # Schedule the job
        response = dapr.schedule_job(job)

        # Verify response type
        self.assertIsInstance(response, DaprResponse)

        # Verify job was stored in fake server with all data
        self.assertIn('test-job-with-data', self._fake_dapr_server.jobs)
        stored_job = self._fake_dapr_server.jobs['test-job-with-data']
        stored_job_overwrite = self._fake_dapr_server.job_overwrites['test-job-with-data']
        self.assertEqual(stored_job.name, 'test-job-with-data')
        self.assertEqual(stored_job.schedule, '@every 2m')
        self.assertEqual(stored_job.repeats, 3)
        self.assertEqual(stored_job.ttl, '10m')
        self.assertEqual(stored_job_overwrite, False)
        # Verify data field contains the payload
        self.assertTrue(stored_job.HasField('data'))
        self.assertEqual(
            stored_job.data.value, b'{"message": "Hello from job!", "priority": "high"}'
        )

    def test_schedule_job_validation_error(self):
        """Test validation error in job scheduling."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        # Test empty job name - this should be caught by client validation
        with self.assertRaises(ValueError):
            job = Job(name='', schedule='@every 1m')
            dapr.schedule_job(job)

        # Test missing schedule and due_time - this should be caught by client validation
        with self.assertRaises(ValueError):
            job = Job(name='test-job')
            dapr.schedule_job(job)

    def test_get_job_success(self):
        """Test successful job retrieval."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        # First schedule a job
        original_job = Job(name='test-job', schedule='@every 1m', repeats=5, ttl='1h')
        dapr.schedule_job(original_job)

        # Now retrieve it
        retrieved_job = dapr.get_job('test-job')

        # Verify response
        self.assertIsInstance(retrieved_job, Job)
        self.assertEqual(retrieved_job.name, 'test-job')
        self.assertEqual(retrieved_job.schedule, '@every 1m')
        self.assertEqual(retrieved_job.repeats, 5)
        self.assertEqual(retrieved_job.ttl, '1h')

    def test_get_job_validation_error(self):
        """Test validation error in job retrieval."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        with self.assertRaises(ValueError):
            dapr.get_job('')

    def test_get_job_not_found(self):
        """Test getting a job that doesn't exist."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        with self.assertRaises(DaprGrpcError):
            dapr.get_job('non-existent-job')

    def test_delete_job_success(self):
        """Test successful job deletion."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        # First schedule a job
        job = Job(name='test-job', schedule='@every 1m')
        dapr.schedule_job(job)

        # Verify job exists
        self.assertIn('test-job', self._fake_dapr_server.jobs)

        # Delete the job
        response = dapr.delete_job('test-job')

        # Verify response
        self.assertIsInstance(response, DaprResponse)

        # Verify job was removed from fake server
        self.assertNotIn('test-job', self._fake_dapr_server.jobs)

    def test_delete_job_validation_error(self):
        """Test validation error in job deletion."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        with self.assertRaises(ValueError):
            dapr.delete_job('')

    def test_jobs_error_handling(self):
        """Test error handling for Jobs API using fake server's exception mechanism."""
        from google.rpc import code_pb2, status_pb2

        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')

        # Set up fake server to raise an exception on next call
        error_status = status_pb2.Status(code=code_pb2.INTERNAL, message='Simulated server error')
        self._fake_dapr_server.raise_exception_on_next_call(error_status)

        # Try to schedule a job - should raise DaprGrpcError
        job = Job(name='error-test', schedule='@every 1m')
        with self.assertRaises(DaprGrpcError):
            dapr.schedule_job(job)

    def test_jobs_fall_back_to_alpha_when_stable_unimplemented(self):
        """If the sidecar lacks the stable Job RPCs, the client retries Alpha1."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        self._fake_dapr_server.jobs_alpha_only = True

        try:
            dapr.schedule_job(Job(name='fallback-job', schedule='@every 1m'))
            self.assertIn('fallback-job', self._fake_dapr_server.jobs)

            retrieved = dapr.get_job('fallback-job')
            self.assertEqual(retrieved.name, 'fallback-job')

            dapr.delete_job('fallback-job')
            self.assertNotIn('fallback-job', self._fake_dapr_server.jobs)
        finally:
            self._fake_dapr_server.jobs_alpha_only = False

    def test_job_alpha1_methods_are_deprecated_aliases(self):
        """The *_alpha1 methods still work but emit a DeprecationWarning."""
        dapr = DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}')
        job = Job(name='alpha-alias-job', schedule='@every 1m')

        with self.assertWarns(DeprecationWarning):
            dapr.schedule_job_alpha1(job)
        self.assertIn('alpha-alias-job', self._fake_dapr_server.jobs)

        with self.assertWarns(DeprecationWarning):
            retrieved = dapr.get_job_alpha1('alpha-alias-job')
        self.assertEqual(retrieved.name, 'alpha-alias-job')

        with self.assertWarns(DeprecationWarning):
            dapr.delete_job_alpha1('alpha-alias-job')
        self.assertNotIn('alpha-alias-job', self._fake_dapr_server.jobs)

    def _capture_grpc_channel_options(self, **client_kwargs) -> dict[str, object]:
        with (
            patch('dapr.clients.grpc.client.grpc.secure_channel') as mock_secure,
            patch('dapr.clients.grpc.client.grpc.insecure_channel') as mock_insecure,
            patch(
                'dapr.clients.grpc.client.grpc.intercept_channel',
                side_effect=lambda ch, *_: ch,
            ),
        ):
            mock_secure.return_value = MagicMock(name='secure-channel')
            mock_insecure.return_value = MagicMock(name='insecure-channel')
            DaprGrpcClient(f'{self.scheme}localhost:{self.grpc_port}', **client_kwargs)
            call = mock_insecure.call_args or mock_secure.call_args
            return dict(call.kwargs['options'])

    @patch.object(settings, 'DAPR_GRPC_MAX_INBOUND_MESSAGE_SIZE_BYTES', 0)
    def test_grpc_channel_options_default(self):
        """Without env var or constructor arg, no message size options are set."""
        options = self._capture_grpc_channel_options()
        self.assertNotIn('grpc.max_send_message_length', options)
        self.assertNotIn('grpc.max_receive_message_length', options)
        self.assertIn('grpc.primary_user_agent', options)

    @patch.object(settings, 'DAPR_GRPC_MAX_INBOUND_MESSAGE_SIZE_BYTES', 8 * 1024 * 1024)
    def test_grpc_channel_options_env_var_sets_receive_only(self):
        """DAPR_GRPC_MAX_INBOUND_MESSAGE_SIZE_BYTES sets receive size; send stays at gRPC default."""
        options = self._capture_grpc_channel_options()
        self.assertEqual(options.get('grpc.max_receive_message_length'), 8 * 1024 * 1024)
        self.assertNotIn('grpc.max_send_message_length', options)

    @patch.object(settings, 'DAPR_GRPC_MAX_INBOUND_MESSAGE_SIZE_BYTES', 8 * 1024 * 1024)
    def test_grpc_channel_options_constructor_arg_overrides_env(self):
        """Explicit max_grpc_message_length wins over the env var and sets both send + receive."""
        options = self._capture_grpc_channel_options(max_grpc_message_length=32 * 1024 * 1024)
        self.assertEqual(options.get('grpc.max_send_message_length'), 32 * 1024 * 1024)
        self.assertEqual(options.get('grpc.max_receive_message_length'), 32 * 1024 * 1024)


if __name__ == '__main__':
    unittest.main()
