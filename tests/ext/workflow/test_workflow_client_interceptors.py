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

Tests for user-supplied gRPC client interceptors on the sync and async workflow clients.

A fake sidecar runs on a real gRPC server, so the interceptors and the metadata they add
cross the wire.
"""

import unittest
from collections import namedtuple
from concurrent import futures
from typing import Any, Callable, Optional
from unittest import mock

import grpc
from grpc import aio as grpc_aio

import dapr.ext.workflow._durabletask.internal.orchestrator_service_pb2_grpc as stubs
import dapr.ext.workflow._durabletask.internal.protos as pb
from dapr.aio.clients.grpc.interceptors import DaprClientTimeoutInterceptorAsync
from dapr.clients.grpc.interceptors import DaprClientTimeoutInterceptor
from dapr.conf import settings
from dapr.ext.workflow import DaprWorkflowClient
from dapr.ext.workflow.aio import DaprWorkflowClient as AsyncDaprWorkflowClient

INSTANCE_ID = 'instance001'
HEADER_KEY = 'x-test-header'
HEADER_VALUE = 'from-interceptor'
START_INSTANCE_METHOD = '/TaskHubSidecarService/StartInstance'
RAISE_EVENT_METHOD = '/TaskHubSidecarService/RaiseEvent'
API_TIMEOUT_SECONDS = 30.0
# gRPC rounds the deadline up when it encodes it on the wire, so the sidecar can see slightly
# more than the client's timeout (about 0.1s in CI). Without a deadline it would see far more.
DEADLINE_TOLERANCE_SECONDS = 1.0


class _CallDetails(
    namedtuple(
        '_CallDetails',
        ['method', 'timeout', 'metadata', 'credentials', 'wait_for_ready', 'compression'],
    ),
    grpc.ClientCallDetails,
):
    pass


class _CallDetailsAsync(
    namedtuple(
        '_CallDetailsAsync',
        ['method', 'timeout', 'metadata', 'credentials', 'wait_for_ready'],
    ),
    grpc_aio.ClientCallDetails,
):
    pass


def _method_name(method: str | bytes) -> str:
    return method.decode() if isinstance(method, bytes) else method


def _metadata_with_header(metadata: Optional[Any]) -> list[tuple[str, str]]:
    metadata_with_header = list(metadata or ())
    metadata_with_header.append((HEADER_KEY, HEADER_VALUE))
    return metadata_with_header


class _RecordingInterceptor(grpc.UnaryUnaryClientInterceptor):
    """Records the method of every unary call and adds a header to it."""

    def __init__(self) -> None:
        self.methods: list[str] = []

    def intercept_unary_unary(
        self, continuation: Callable[..., Any], client_call_details: Any, request: Any
    ) -> Any:
        self.methods.append(_method_name(client_call_details.method))
        call_details_with_header = _CallDetails(
            client_call_details.method,
            client_call_details.timeout,
            _metadata_with_header(client_call_details.metadata),
            client_call_details.credentials,
            client_call_details.wait_for_ready,
            getattr(client_call_details, 'compression', None),
        )
        return continuation(call_details_with_header, request)


class _RecordingInterceptorAsync(grpc_aio.UnaryUnaryClientInterceptor):
    """Records the method of every unary call and adds a header to it."""

    def __init__(self) -> None:
        self.methods: list[str] = []

    async def intercept_unary_unary(
        self, continuation: Callable[..., Any], client_call_details: Any, request: Any
    ) -> Any:
        self.methods.append(_method_name(client_call_details.method))
        call_details_with_header = _CallDetailsAsync(
            client_call_details.method,
            client_call_details.timeout,
            _metadata_with_header(client_call_details.metadata),
            client_call_details.credentials,
            client_call_details.wait_for_ready,
        )
        return await continuation(call_details_with_header, request)


class _RecordingSidecar(stubs.TaskHubSidecarServiceServicer):
    """Records the header and deadline each call arrives with."""

    def __init__(self) -> None:
        self.headers: dict[str, Optional[str]] = {}
        self.time_remaining: dict[str, Optional[float]] = {}

    def _record(self, method: str, context: grpc.ServicerContext) -> None:
        received_metadata = dict(context.invocation_metadata())
        self.headers[method] = received_metadata.get(HEADER_KEY)
        self.time_remaining[method] = context.time_remaining()

    def StartInstance(  # noqa: N802
        self, request: pb.CreateInstanceRequest, context: grpc.ServicerContext
    ) -> pb.CreateInstanceResponse:
        self._record('StartInstance', context)
        return pb.CreateInstanceResponse(instanceId=request.instanceId)

    def RaiseEvent(  # noqa: N802
        self, request: pb.RaiseEventRequest, context: grpc.ServicerContext
    ) -> pb.RaiseEventResponse:
        self._record('RaiseEvent', context)
        return pb.RaiseEventResponse()


class _SidecarTestMixin:
    """Starts a fake sidecar on a free local port for each test."""

    def start_sidecar(self) -> tuple[_RecordingSidecar, str]:
        sidecar = _RecordingSidecar()
        server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
        stubs.add_TaskHubSidecarServiceServicer_to_server(sidecar, server)
        port = server.add_insecure_port('127.0.0.1:0')
        server.start()
        self.addCleanup(server.stop, None)  # type: ignore[attr-defined]
        return sidecar, str(port)

    def assert_calls_were_intercepted(
        self, sidecar: _RecordingSidecar, recorded_methods: list[str]
    ) -> None:
        self.assertEqual([START_INSTANCE_METHOD, RAISE_EVENT_METHOD], recorded_methods)  # type: ignore[attr-defined]
        self.assertEqual(  # type: ignore[attr-defined]
            {'StartInstance': HEADER_VALUE, 'RaiseEvent': HEADER_VALUE}, sidecar.headers
        )
        max_time_remaining = API_TIMEOUT_SECONDS + DEADLINE_TOLERANCE_SECONDS
        for method, time_remaining in sidecar.time_remaining.items():
            self.assertIsNotNone(time_remaining, method)  # type: ignore[attr-defined]
            self.assertLessEqual(time_remaining, max_time_remaining, method)  # type: ignore[attr-defined]


@mock.patch.object(settings, 'DAPR_API_TOKEN', None)
@mock.patch.object(settings, 'DAPR_API_TIMEOUT_SECONDS', None)
class WorkflowClientInterceptorsTest(_SidecarTestMixin, unittest.TestCase):
    def test_interceptors_are_placed_before_the_timeout_interceptor(self) -> None:
        interceptor = _RecordingInterceptor()
        with mock.patch(
            'dapr.ext.workflow._durabletask.client.TaskHubGrpcClient'
        ) as mock_client_cls:
            DaprWorkflowClient(interceptors=[interceptor])
        passed_interceptors = mock_client_cls.call_args[1]['interceptors']

        self.assertEqual(2, len(passed_interceptors))
        self.assertIs(interceptor, passed_interceptors[0])
        self.assertIsInstance(passed_interceptors[1], DaprClientTimeoutInterceptor)

    def test_interceptor_sees_calls_adds_metadata_and_timeout_still_applies(self) -> None:
        sidecar, port = self.start_sidecar()
        interceptor = _RecordingInterceptor()
        wf_client = DaprWorkflowClient(
            host='127.0.0.1',
            port=port,
            interceptors=[interceptor],
        )
        self.addCleanup(wf_client.close)

        # The timeout interceptor reads DAPR_API_TIMEOUT_SECONDS on each call. Patching it here
        # rather than with a decorator keeps the class-level patch from overriding it.
        with mock.patch.object(settings, 'DAPR_API_TIMEOUT_SECONDS', API_TIMEOUT_SECONDS):
            wf_client.schedule_new_workflow('wf', instance_id=INSTANCE_ID)
            wf_client.raise_workflow_event(INSTANCE_ID, 'approval', data={'ok': True})

        self.assert_calls_were_intercepted(sidecar, interceptor.methods)


@mock.patch.object(settings, 'DAPR_API_TOKEN', None)
@mock.patch.object(settings, 'DAPR_API_TIMEOUT_SECONDS', None)
class WorkflowClientAioInterceptorsTest(_SidecarTestMixin, unittest.IsolatedAsyncioTestCase):
    async def test_interceptors_are_placed_before_the_timeout_interceptor(self) -> None:
        interceptor = _RecordingInterceptorAsync()
        with mock.patch(
            'dapr.ext.workflow._durabletask.aio.client.AsyncTaskHubGrpcClient'
        ) as mock_client_cls:
            AsyncDaprWorkflowClient(interceptors=[interceptor])
        passed_interceptors = mock_client_cls.call_args[1]['interceptors']

        self.assertEqual(2, len(passed_interceptors))
        self.assertIs(interceptor, passed_interceptors[0])
        self.assertIsInstance(passed_interceptors[1], DaprClientTimeoutInterceptorAsync)

    async def test_interceptor_sees_calls_adds_metadata_and_timeout_still_applies(self) -> None:
        sidecar, port = self.start_sidecar()
        interceptor = _RecordingInterceptorAsync()
        wf_client = AsyncDaprWorkflowClient(
            host='127.0.0.1',
            port=port,
            interceptors=[interceptor],
        )
        # The async workflow client has no public close; close its channel directly.
        self.addAsyncCleanup(wf_client._DaprWorkflowClient__obj.aclose)  # type: ignore[attr-defined]

        # The timeout interceptor reads DAPR_API_TIMEOUT_SECONDS on each call. Patching it here
        # rather than with a decorator keeps the class-level patch from overriding it.
        with mock.patch.object(settings, 'DAPR_API_TIMEOUT_SECONDS', API_TIMEOUT_SECONDS):
            await wf_client.schedule_new_workflow('wf', instance_id=INSTANCE_ID)
            await wf_client.raise_workflow_event(INSTANCE_ID, 'approval', data={'ok': True})

        self.assert_calls_were_intercepted(sidecar, interceptor.methods)


if __name__ == '__main__':
    unittest.main()
