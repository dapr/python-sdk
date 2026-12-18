# -*- coding: utf-8 -*-
# Copyright 2026 The Dapr Authors
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""How the worker behaves when its connection to the sidecar drops and comes back."""

import asyncio
import contextlib
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Optional, Union
from unittest.mock import MagicMock, patch

import grpc
import pytest

import dapr.ext.workflow._durabletask.internal.helpers as ph
import dapr.ext.workflow._durabletask.internal.protos as pb
from dapr.ext.workflow._durabletask.worker import (
    _CONNECT_HELLO_STEP_TIMEOUT,
    _MAX_RECONNECT_BACKOFF_MS,
    _RESULT_SEND_TIMEOUT,
    ConcurrencyOptions,
    TaskHubGrpcWorker,
)


class _RpcError(grpc.RpcError):
    def __init__(self, code: grpc.StatusCode) -> None:
        self._code = code

    def code(self) -> grpc.StatusCode:
        return self._code

    def details(self) -> str:
        return self._code.name


def _unreachable_hello(
    *_args: object, timeout: Optional[float] = None, wait_for_ready: bool = False
) -> None:
    """Behaves as a Hello on a channel that cannot connect to the sidecar."""
    if not wait_for_ready:
        raise _RpcError(grpc.StatusCode.UNAVAILABLE)
    time.sleep(timeout or 0)
    raise _RpcError(grpc.StatusCode.DEADLINE_EXCEEDED)


class _SidecarStub:
    """The worker's one stub: serves a work-item stream per connect, each open until ended.

    ``hello_errors`` and ``hello_gates`` apply to successive Hellos, so a test can fail or hold
    a reconnect while earlier connects succeed. Likewise, ``open_errors`` fail successive attempts
    to open a stream, and ``stream_errors`` break successive streams once their work items are
    read. With ``sidecar_down``, every Hello behaves as on a channel that cannot connect.
    """

    def __init__(
        self,
        worker: TaskHubGrpcWorker,
        hello_errors: Sequence[Optional[Exception]] = (),
        hello_gates: Sequence[Optional[threading.Event]] = (),
        work_items: Sequence[pb.WorkItem] = (),
        open_errors: Sequence[Optional[Exception]] = (),
        stream_errors: Sequence[Optional[Exception]] = (),
        sidecar_down: bool = False,
    ):
        self._worker = worker
        self._sidecar_down = sidecar_down
        self._hello_errors = list(hello_errors)
        self._hello_gates = list(hello_gates)
        self._work_items = list(work_items)
        self._open_errors = list(open_errors)
        self._stream_errors = list(stream_errors)
        self.hello_timeouts: list[Optional[float]] = []
        self.hello_waits_for_ready: list[bool] = []
        self.results: list[Union[pb.ActivityResponse, pb.WorkflowResponse]] = []
        self.result_kwargs: list[dict[str, object]] = []
        self.result_received = threading.Event()
        self.streams_opened = 0
        self._stream_end = threading.Event()

    def Hello(  # noqa: N802
        self, *_args: object, timeout: Optional[float] = None, wait_for_ready: bool = False
    ) -> None:
        self.hello_timeouts.append(timeout)
        self.hello_waits_for_ready.append(wait_for_ready)
        if self._sidecar_down:
            _unreachable_hello(timeout=timeout, wait_for_ready=wait_for_ready)
        gate = self._hello_gates.pop(0) if self._hello_gates else None
        if gate is not None:
            assert gate.wait(5)
        error = self._hello_errors.pop(0) if self._hello_errors else None
        if error is not None:
            raise error

    def GetWorkItems(self, _request: pb.GetWorkItemsRequest) -> Iterator[pb.WorkItem]:  # noqa: N802
        open_error = self._open_errors.pop(0) if self._open_errors else None
        if open_error is not None:
            raise open_error
        return self._stream()

    def _stream(self) -> Iterator[pb.WorkItem]:
        self.streams_opened += 1
        self._stream_end.clear()
        work_items, self._work_items = self._work_items, []
        yield from work_items
        stream_error = self._stream_errors.pop(0) if self._stream_errors else None
        if stream_error is not None:
            raise stream_error
        while not self._stream_end.wait(0.01):
            if self._worker._shutdown.is_set():
                return

    def CompleteActivityTask(  # noqa: N802
        self, response: pb.ActivityResponse, **kwargs: object
    ) -> None:
        self._record_result(response, kwargs)

    def CompleteOrchestratorTask(  # noqa: N802
        self, response: pb.WorkflowResponse, **kwargs: object
    ) -> None:
        self._record_result(response, kwargs)

    def _record_result(
        self, response: Union[pb.ActivityResponse, pb.WorkflowResponse], kwargs: dict[str, object]
    ) -> None:
        self.results.append(response)
        self.result_kwargs.append(kwargs)
        self.result_received.set()

    def end_stream(self) -> None:
        self._stream_end.set()


@contextmanager
def _running(
    worker: TaskHubGrpcWorker, stub: _SidecarStub, reconnect_delay: float = 0.01
) -> Iterator[MagicMock]:
    """Runs ``worker`` against ``stub``, yielding the patched channel factory.

    ``reconnect_delay`` is the first wait before reconnecting after a stream that ended early.
    """
    with (
        patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel') as get_channel,
        patch(
            'dapr.ext.workflow._durabletask.worker.stubs.TaskHubSidecarServiceStub',
            return_value=stub,
        ),
        patch('dapr.ext.workflow._durabletask.worker._TEARDOWN_RECONNECT_DELAY', reconnect_delay),
    ):
        worker.start()
        try:
            yield get_channel
        finally:
            worker.stop()


@contextmanager
def _running_without_waiting(
    worker: TaskHubGrpcWorker, stub: _SidecarStub, reconnect_delay: float
) -> Iterator[None]:
    """Runs ``worker`` against ``stub`` without waiting for a stream to open, as none may."""
    with (
        patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel'),
        patch(
            'dapr.ext.workflow._durabletask.worker.stubs.TaskHubSidecarServiceStub',
            return_value=stub,
        ),
        patch('dapr.ext.workflow._durabletask.worker._TEARDOWN_RECONNECT_DELAY', reconnect_delay),
    ):
        starter = threading.Thread(target=lambda: _start_ignoring_errors(worker))
        starter.start()
        try:
            yield
        finally:
            worker.stop()
            starter.join(5)


def _start_ignoring_errors(worker: TaskHubGrpcWorker) -> None:
    with contextlib.suppress(Exception):
        worker.start()


def _worker() -> TaskHubGrpcWorker:
    return TaskHubGrpcWorker(keepalive_interval=0, stop_timeout=5)


def _wait_until(condition: Callable[[], bool], timeout: float = 5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def test_connect_hello_has_a_deadline() -> None:
    """A Hello that can block forever would stop the worker from ever reconnecting."""
    worker = _worker()
    stub = _SidecarStub(worker)

    with _running(worker, stub):
        assert _wait_until(lambda: stub.streams_opened == 1)

    assert stub.hello_timeouts == [_CONNECT_HELLO_STEP_TIMEOUT]
    assert stub.hello_waits_for_ready == [True]


def test_stop_does_not_wait_out_the_connect_hello_during_an_outage() -> None:
    """stop() waits for calls in flight, so a Hello held for its whole deadline would hold it."""
    worker = _worker()
    stub = _SidecarStub(worker, sidecar_down=True)

    def start() -> None:
        with pytest.raises(RuntimeError, match='stopped before'):
            worker.start()

    with (
        patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel'),
        patch(
            'dapr.ext.workflow._durabletask.worker.stubs.TaskHubSidecarServiceStub',
            return_value=stub,
        ),
    ):
        starter = threading.Thread(target=start)
        starter.start()
        assert _wait_until(lambda: len(stub.hello_timeouts) > 0)

        stop_started = time.monotonic()
        worker.stop()
        stop_duration = time.monotonic() - stop_started
        starter.join(5)

    assert stop_duration < 5, f'stop() took {stop_duration:.1f}s while the sidecar was down'


def test_reconnects_reuse_the_one_channel() -> None:
    """gRPC reconnects a channel on its own, so only the work-item stream is re-opened."""
    worker = _worker()
    timed_out = _RpcError(grpc.StatusCode.DEADLINE_EXCEEDED)
    stub = _SidecarStub(worker, hello_errors=[None, timed_out])

    with _running(worker, stub) as get_channel:
        assert _wait_until(lambda: stub.streams_opened == 1)
        stub.end_stream()
        assert _wait_until(lambda: stub.streams_opened == 2, timeout=10)
        channel = get_channel.return_value
        channel.close.assert_not_called()

    get_channel.assert_called_once()
    channel.close.assert_called_once()


def test_stream_that_breaks_is_reopened_on_the_one_channel() -> None:
    worker = _worker()
    stub = _SidecarStub(worker, stream_errors=[ValueError('stream broke')])
    history_cache = worker._history_cache

    with (
        patch.object(history_cache, 'reset', wraps=history_cache.reset) as reset_cache,
        _running(worker, stub) as get_channel,
    ):
        assert _wait_until(lambda: stub.streams_opened == 2), 'broken stream was not reopened'
        assert _wait_until(worker.is_worker_ready), 'not ready again after reopening'
        reset_cache.assert_called()
        get_channel.return_value.close.assert_not_called()

    get_channel.assert_called_once()


@pytest.mark.parametrize(
    'code',
    [
        grpc.StatusCode.UNKNOWN,
        grpc.StatusCode.FAILED_PRECONDITION,
        grpc.StatusCode.PERMISSION_DENIED,
        grpc.StatusCode.RESOURCE_EXHAUSTED,
    ],
)
def test_stream_that_ends_with_a_non_connection_status_starts_the_next_stream_cold(
    code: grpc.StatusCode,
) -> None:
    """The sidecar drops a stream's warm history when the stream ends, whatever its status."""
    worker = _worker()
    stub = _SidecarStub(worker, stream_errors=[_RpcError(code)])
    history_cache = worker._history_cache

    with (
        patch.object(history_cache, 'reset', wraps=history_cache.reset) as reset_cache,
        _running(worker, stub),
    ):
        assert _wait_until(lambda: stub.streams_opened == 2), 'ended stream was not reopened'
        reset_cache.assert_called()


def test_sidecar_that_ends_every_stream_at_once_is_not_reconnected_to_in_a_loop(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A sidecar that is not ready for work yet can end each stream as soon as it opens."""
    worker = _worker()
    stub = _SidecarStub(worker, stream_errors=[_RpcError(grpc.StatusCode.UNKNOWN)] * 1000)

    with _running(worker, stub, reconnect_delay=0.2):
        # Reconnects after about 0.2s, then 0.4s more, then 0.8s more, with jitter.
        assert _wait_until(lambda: stub.streams_opened >= 2), 'the stream was not reopened'
        time.sleep(1.0)
        streams_opened = stub.streams_opened

    assert streams_opened <= 4, f'{streams_opened} streams opened in about 1s'
    assert 'before reconnecting' in caplog.text


@pytest.mark.parametrize(
    'open_error',
    [
        _RpcError(grpc.StatusCode.UNAVAILABLE),
        _RpcError(grpc.StatusCode.FAILED_PRECONDITION),
        ValueError('refused by an interceptor'),
    ],
    ids=['connection error', 'other gRPC error', 'other error'],
)
def test_stream_that_fails_to_open_every_time_is_not_retried_in_a_loop(
    open_error: Exception,
) -> None:
    """A stream that fails to open ends before it starts, as a short-lived stream does."""
    worker = _worker()
    open_errors = [open_error] * 1000
    stub = _SidecarStub(worker, open_errors=open_errors)

    with _running_without_waiting(worker, stub, reconnect_delay=0.2):
        # Retries after about 0.2s, then 0.4s more, then 0.8s more, with jitter.
        assert _wait_until(lambda: len(stub._open_errors) <= 998), 'the open was not retried'
        time.sleep(1.0)
        opens_failed = 1000 - len(stub._open_errors)

    assert opens_failed <= 4, f'{opens_failed} opens failed in about 1s'


def test_stream_that_fails_to_open_is_retried_on_the_one_channel() -> None:
    worker = _worker()
    stub = _SidecarStub(worker, open_errors=[_RpcError(grpc.StatusCode.UNAVAILABLE)])
    history_cache = worker._history_cache

    with (
        patch.object(history_cache, 'reset', wraps=history_cache.reset) as reset_cache,
        _running(worker, stub) as get_channel,
    ):
        assert _wait_until(lambda: stub.streams_opened == 1), 'stream open was not retried'
        assert worker.is_worker_ready()
        reset_cache.assert_called()
        get_channel.return_value.close.assert_not_called()

    get_channel.assert_called_once()


def test_channel_caps_grpc_reconnect_backoff_and_keeps_caller_options() -> None:
    worker = TaskHubGrpcWorker(channel_options=[('grpc.max_reconnect_backoff_ms', 1_000)])

    with patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel') as get_channel:
        worker._open_channel()

    options = get_channel.call_args.kwargs['options']
    assert options[0] == ('grpc.max_reconnect_backoff_ms', _MAX_RECONNECT_BACKOFF_MS)
    assert options[-1] == ('grpc.max_reconnect_backoff_ms', 1_000), 'caller option must win'


def test_worker_is_not_ready_while_its_stream_is_down() -> None:
    worker = _worker()
    reconnect_gate = threading.Event()
    stub = _SidecarStub(worker, hello_gates=[None, reconnect_gate])

    with _running(worker, stub):
        assert worker.is_worker_ready()

        stub.end_stream()
        assert _wait_until(lambda: not worker.is_worker_ready()), 'still ready without a stream'

        reconnect_gate.set()
        assert _wait_until(lambda: stub.streams_opened == 2)
        assert _wait_until(worker.is_worker_ready), 'not ready again after reconnecting'

    assert not worker.is_worker_ready()


class _SlowWork:
    """A registered activity or workflow that runs until the test releases it."""

    def __init__(
        self, worker: TaskHubGrpcWorker, kind: str, name: str = 'run', token: str = 'token'
    ) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.cancelled = threading.Event()

        def run(_ctx: object, _input: object) -> str:
            self.started.set()
            assert self.release.wait(5)
            return 'done'

        async def run_async(_ctx: object, _input: object) -> str:
            self.started.set()
            try:
                while not self.release.is_set():
                    await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                self.cancelled.set()
                raise
            return 'done'

        run.__name__ = name
        run_async.__name__ = name

        if kind == 'workflow':
            name = worker.add_orchestrator(run)
            started = ph.new_execution_started_event(name, 'instance')
            request = pb.WorkflowRequest(instanceId='instance', newEvents=[started])
            self.work_item = pb.WorkItem(workflowRequest=request, completionToken=token)
            return
        name = worker.add_activity(run_async if kind == 'async activity' else run)
        instance = pb.WorkflowInstance(instanceId='instance')
        activity_request = pb.ActivityRequest(name=name, taskId=1, workflowInstance=instance)
        self.work_item = pb.WorkItem(activityRequest=activity_request, completionToken=token)


@pytest.mark.parametrize('kind', ['activity', 'workflow'])
def test_result_that_outlives_its_stream_is_still_delivered(kind: str) -> None:
    """Work that runs in a thread cannot be stopped, so its result is still sent."""
    worker = _worker()
    work = _SlowWork(worker, kind)
    stub = _SidecarStub(worker, work_items=[work.work_item])

    with _running(worker, stub):
        assert work.started.wait(5)
        stub.end_stream()
        assert _wait_until(lambda: stub.streams_opened == 2)

        work.release.set()
        assert stub.result_received.wait(5), 'result was not delivered'

    assert len(stub.results) == 1


def test_async_activity_is_cancelled_when_its_stream_closes() -> None:
    """The sidecar runs the work of a closed stream again, so it must not run twice at once."""
    worker = _worker()
    work = _SlowWork(worker, 'async activity')
    stub = _SidecarStub(worker, work_items=[work.work_item])

    with _running(worker, stub):
        assert work.started.wait(5)
        stub.end_stream()
        assert _wait_until(lambda: stub.streams_opened == 2)
        assert _wait_until(lambda: work.cancelled.is_set()), 'the activity still runs'

        work.release.set()
        assert not stub.result_received.wait(0.3)

    assert stub.results == []


def test_async_activity_that_raises_cancelled_error_itself_is_reported_as_failed() -> None:
    """Only a cancellation the worker made may end an activity without a report."""
    worker = _worker()

    async def gives_up(_ctx: object, _input: object) -> str:
        raise asyncio.CancelledError('the inner call was cancelled')

    name = worker.add_activity(gives_up)
    instance = pb.WorkflowInstance(instanceId='instance')
    activity_request = pb.ActivityRequest(name=name, taskId=1, workflowInstance=instance)
    stub = _SidecarStub(worker, work_items=[pb.WorkItem(activityRequest=activity_request)])

    with _running(worker, stub):
        assert stub.result_received.wait(5), 'the activity was never reported'

    result = stub.results[0]
    assert isinstance(result, pb.ActivityResponse)
    assert result.failureDetails.errorType == 'CancelledError'
    assert 'the inner call was cancelled' in result.failureDetails.errorMessage


@pytest.mark.parametrize('outcome', ['returns', 'raises'])
def test_async_activity_that_swallows_the_worker_cancellation_is_not_reported(
    outcome: str,
) -> None:
    """The sidecar runs it again, and could take this report for that run."""
    worker = _worker()
    started = threading.Event()
    finished = threading.Event()

    async def cleans_up(_ctx: object, _input: object) -> str:
        started.set()
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            finished.set()
            if outcome == 'raises':
                raise ConnectionError('closed during cleanup') from None
        return 'partial'

    name = worker.add_activity(cleans_up)
    instance = pb.WorkflowInstance(instanceId='instance')
    activity_request = pb.ActivityRequest(name=name, taskId=1, workflowInstance=instance)
    stub = _SidecarStub(worker, work_items=[pb.WorkItem(activityRequest=activity_request)])

    with _running(worker, stub):
        assert started.wait(5)
        stub.end_stream()
        assert finished.wait(5)
        assert not stub.result_received.wait(0.5)

    assert stub.results == []


def test_async_activity_cancelled_by_the_worker_stopping_is_not_reported() -> None:
    worker = _worker()
    work = _SlowWork(worker, 'async activity')
    stub = _SidecarStub(worker, work_items=[work.work_item])

    with _running(worker, stub):
        assert work.started.wait(5)

    assert work.cancelled.is_set()
    assert stub.results == []


@pytest.mark.parametrize('kind', ['activity', 'async activity', 'workflow'])
def test_work_that_has_not_started_when_its_stream_closes_is_not_run(kind: str) -> None:
    concurrency_options = ConcurrencyOptions(
        maximum_concurrent_activity_work_items=1,
        maximum_concurrent_orchestration_work_items=1,
    )
    worker = TaskHubGrpcWorker(
        keepalive_interval=0, stop_timeout=5, concurrency_options=concurrency_options
    )
    work_running = _SlowWork(worker, 'workflow' if kind == 'workflow' else 'activity')
    work_queued = _SlowWork(worker, kind, name='queued')
    stub = _SidecarStub(worker, work_items=[work_running.work_item, work_queued.work_item])

    with _running(worker, stub):
        assert work_running.started.wait(5)
        stub.end_stream()
        assert _wait_until(lambda: stub.streams_opened == 2)

        work_running.release.set()
        assert stub.result_received.wait(5)
        assert not work_queued.started.wait(0.3), 'work of a closed stream was started'

    assert len(stub.results) == 1


def test_activity_without_a_token_that_outlives_its_stream_is_not_reported() -> None:
    """The sidecar runs the activity again, and a workflow that continues as new uses the
    same task ID again: a late report could complete the next generation's activity."""
    worker = _worker()
    work = _SlowWork(worker, 'activity', token='')
    stub = _SidecarStub(worker, work_items=[work.work_item])

    with _running(worker, stub):
        assert work.started.wait(5)
        stub.end_stream()
        assert _wait_until(lambda: stub.streams_opened == 2)

        work.release.set()
        assert not stub.result_received.wait(0.5)

    assert stub.results == []


def test_workflow_turn_without_a_token_that_outlives_its_stream_is_not_reported() -> None:
    """The sidecar runs the turn again and matches reports by instance only, so this one
    could be taken for the next turn."""
    worker = _worker()
    work = _SlowWork(worker, 'workflow', token='')
    stub = _SidecarStub(worker, work_items=[work.work_item])

    with _running(worker, stub):
        assert work.started.wait(5)
        stub.end_stream()
        assert _wait_until(lambda: stub.streams_opened == 2)

        work.release.set()
        assert not stub.result_received.wait(0.5)

    assert stub.results == []


@pytest.mark.parametrize('kind', ['activity', 'workflow'])
def test_result_waits_for_the_channel_within_a_deadline(kind: str) -> None:
    """A result ready during a reconnect waits for the channel instead of failing fast."""
    worker = _worker()
    work = _SlowWork(worker, kind)
    stub = _SidecarStub(worker, work_items=[work.work_item])

    with _running(worker, stub):
        assert work.started.wait(5)
        work.release.set()
        assert stub.result_received.wait(5)

    assert stub.result_kwargs == [{'timeout': _RESULT_SEND_TIMEOUT, 'wait_for_ready': True}]


def _worker_with_channel() -> tuple[TaskHubGrpcWorker, MagicMock, MagicMock]:
    worker = _worker()
    worker._runLoop = MagicMock()
    worker._runLoop.is_alive.return_value = False
    channel = MagicMock()
    stub = MagicMock()
    worker._channel = channel
    worker._stub = stub
    return worker, channel, stub


def test_connect_hello_ends_with_a_hello_that_fails_fast() -> None:
    """Once the wait runs out, the last Hello reports why the channel is not ready."""
    worker, _channel, stub = _worker_with_channel()
    stub.Hello.side_effect = _unreachable_hello

    with (
        patch('dapr.ext.workflow._durabletask.worker._CONNECT_HELLO_TIMEOUT', 0.35),
        patch('dapr.ext.workflow._durabletask.worker._CONNECT_HELLO_STEP_TIMEOUT', 0.1),
        pytest.raises(_RpcError) as raised,
    ):
        worker._send_connect_hello()

    assert raised.value.code() == grpc.StatusCode.UNAVAILABLE
    waits_for_ready = [call.kwargs['wait_for_ready'] for call in stub.Hello.call_args_list]
    assert waits_for_ready[-1] is False
    assert len(waits_for_ready) > 1
    assert all(waits_for_ready[:-1])


def test_connect_hello_does_not_retry_a_refusal() -> None:
    """Only a timed-out Hello is retried; any other answer from the sidecar is final."""
    worker, _channel, stub = _worker_with_channel()
    stub.Hello.side_effect = _RpcError(grpc.StatusCode.UNAUTHENTICATED)

    with pytest.raises(_RpcError) as raised:
        worker._send_connect_hello()

    assert raised.value.code() == grpc.StatusCode.UNAUTHENTICATED
    stub.Hello.assert_called_once()


def test_connect_hello_fails_once_the_channel_is_closed() -> None:
    worker, _channel, stub = _worker_with_channel()
    worker._close_channel()

    with pytest.raises(RuntimeError, match='the worker is stopping'):
        worker._send_connect_hello()

    stub.Hello.assert_not_called()


def test_result_is_dropped_once_the_channel_is_closed() -> None:
    worker, _channel, stub = _worker_with_channel()
    worker._close_channel()

    teardown_stream = MagicMock()
    teardown_stream.stream_ended.return_value = False
    worker._deliver_activity_response(
        pb.ActivityRequest(), pb.ActivityResponse(), '', 'instance', teardown_stream
    )

    stub.CompleteActivityTask.assert_not_called()
    with worker._sidecar_stub() as handed_out:
        assert handed_out is None


def test_channel_is_closed_only_after_the_calls_in_flight_on_it() -> None:
    """Closing early could land between a holder's two calls, and the second would crash."""
    worker, channel, _stub = _worker_with_channel()

    with worker._sidecar_stub() as stub:
        assert stub is not None
        closer = threading.Thread(target=worker._close_channel)
        closer.start()
        closer.join(0.2)
        assert closer.is_alive()
        channel.close.assert_not_called()

    closer.join(5)
    channel.close.assert_called_once()


def test_stop_closes_the_channel_after_a_call_in_flight_finishes() -> None:
    worker, channel, _stub = _worker_with_channel()
    release = threading.Event()
    call_started = threading.Event()

    def held_call() -> None:
        with worker._sidecar_stub():
            call_started.set()
            release.wait(5)

    caller = threading.Thread(target=held_call)
    caller.start()
    assert call_started.wait(5)
    with patch('dapr.ext.workflow._durabletask.worker._STOP_DRAIN_TIMEOUT', 0.1):
        stopper = threading.Thread(target=worker.stop)
        stopper.start()
        stopper.join(0.5)
    assert stopper.is_alive(), 'stop() closed the channel under a call in flight'
    channel.close.assert_not_called()

    release.set()
    caller.join(5)
    stopper.join(5)
    channel.close.assert_called_once()


def test_result_ready_while_the_worker_stops_is_still_delivered() -> None:
    worker, _channel, stub = _worker_with_channel()
    release = threading.Event()
    call_started = threading.Event()

    def held_call() -> None:
        with worker._sidecar_stub():
            call_started.set()
            release.wait(5)

    caller = threading.Thread(target=held_call)
    caller.start()
    assert call_started.wait(5)
    stopper = threading.Thread(target=worker.stop)
    stopper.start()
    assert _wait_until(worker._shutdown.is_set)

    teardown_stream = MagicMock()
    teardown_stream.stream_ended.return_value = False
    worker._deliver_activity_response(
        pb.ActivityRequest(), pb.ActivityResponse(), '', 'instance', teardown_stream
    )
    release.set()
    caller.join(5)
    stopper.join(10)

    stub.CompleteActivityTask.assert_called_once()
