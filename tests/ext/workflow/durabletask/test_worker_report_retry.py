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

"""A result the worker fails to report is retried, and never leaves the sidecar waiting."""

import contextlib
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent import futures
from contextlib import contextmanager
from dataclasses import dataclass
from unittest.mock import MagicMock, call, patch

import grpc
import pytest
from google.protobuf import empty_pb2

import dapr.ext.workflow._durabletask.internal.helpers as ph
import dapr.ext.workflow._durabletask.internal.orchestrator_service_pb2_grpc as stubs
import dapr.ext.workflow._durabletask.internal.protos as pb
from dapr.ext.workflow._durabletask.worker import (
    _GONE_REPORT_ERRORS,
    _REJECTED_REPORT_ERRORS,
    _REPORT_ATTEMPT_MIN_TIMEOUT,
    _REPORT_RETRY_BUDGET,
    _REPORT_RETRY_DELAY,
    _REPORT_RETRY_DELAY_MAX,
    _REPORT_RETRY_JITTER,
    _RESULT_SEND_TIMEOUT,
    _SHORT_LIVED_STREAM,
    _TEARDOWN_RECONNECT_DELAY,
    _TEARDOWN_RECONNECT_DELAY_MAX,
    _TEARDOWN_RECONNECT_DELAY_RESET_AFTER,
    ReportRejected,
    ResultTooLarge,
    TaskHubGrpcWorker,
)

# Reports that fail before one succeeds, in tests where a retry must get the result through.
_FAILED_ATTEMPTS = 2
_FAST_RETRY_DELAY = 0.01
_FAST_RETRY_DELAY_MAX = 0.02
# Long enough for the reports that fail before one succeeds, even on a slow machine.
_RETRY_BUDGET = 5.0
# Short, for the tests where every report on the first stream fails until the budget is spent.
_SHORT_RETRY_BUDGET = 0.3
_FAST_ATTEMPT_MIN_TIMEOUT = 0.05
# Long enough for a retry or a reconnect that should not happen to show up.
_QUIET_PERIOD = 0.5
_RETRYABLE_ERRORS = [
    grpc.StatusCode.UNAVAILABLE,
    grpc.StatusCode.ABORTED,
    grpc.StatusCode.DEADLINE_EXCEEDED,
    grpc.StatusCode.INTERNAL,
    grpc.StatusCode.UNKNOWN,
    grpc.StatusCode.CANCELLED,
    grpc.StatusCode.RESOURCE_EXHAUSTED,
    grpc.StatusCode.UNAUTHENTICATED,
    grpc.StatusCode.PERMISSION_DENIED,
    grpc.StatusCode.FAILED_PRECONDITION,
    grpc.StatusCode.UNIMPLEMENTED,
    grpc.StatusCode.DATA_LOSS,
]
# What a gRPC server and a gRPC client answer for a message over their size limit.
_TOO_LARGE_DETAILS = [
    'grpc: received message larger than max (5000000 vs. 4194304)',
    'CLIENT: Sent message larger than max (5000000 vs. 4194304)',
    'grpc: message after decompression larger than max (5000000 vs. 4194304)',
]

Report = pb.ActivityResponse | pb.WorkflowResponse


def _wait_until(condition: Callable[[], bool], timeout: float = 10) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class _Sidecar(stubs.TaskHubSidecarServiceServicer):
    """Dispatches one work item on every stream until its result is accepted.

    As daprd does, it keeps waiting for the result while the stream it sent the work item on
    stays open, and sends the work item again on the next stream. ``report_errors`` fail
    successive reports with those status codes. After them, ``first_stream_error`` fails every
    report made while the first stream is the only one opened, and the other reports are
    accepted.
    """

    def __init__(
        self,
        work_item: pb.WorkItem,
        report_errors: Sequence[grpc.StatusCode],
        error_details: str,
        first_stream_error: grpc.StatusCode | None = None,
    ) -> None:
        self._work_item = work_item
        self._report_errors = list(report_errors)
        self._error_details = error_details
        self._first_stream_error = first_stream_error
        self._lock = threading.Lock()
        self.streams_opened = 0
        self.streams_closed = 0
        self.reports: list[Report] = []
        # The number of streams opened when each report arrived.
        self.report_streams: list[int] = []
        self.accepted: list[Report] = []
        self.done = threading.Event()

    def Hello(self, request: empty_pb2.Empty, context: grpc.ServicerContext) -> empty_pb2.Empty:  # noqa: N802
        return empty_pb2.Empty()

    def GetWorkItems(  # noqa: N802
        self, request: pb.GetWorkItemsRequest, context: grpc.ServicerContext
    ) -> Iterator[pb.WorkItem]:
        with self._lock:
            self.streams_opened += 1
        try:
            if not self.done.is_set():
                yield self._work_item
            while context.is_active():
                time.sleep(0.01)
        finally:
            with self._lock:
                self.streams_closed += 1

    def CompleteActivityTask(  # noqa: N802
        self, request: pb.ActivityResponse, context: grpc.ServicerContext
    ) -> pb.CompleteTaskResponse:
        self._receive(request, context)
        return pb.CompleteTaskResponse()

    def CompleteOrchestratorTask(  # noqa: N802
        self, request: pb.WorkflowResponse, context: grpc.ServicerContext
    ) -> pb.CompleteTaskResponse:
        self._receive(request, context)
        return pb.CompleteTaskResponse()

    def reports_on_stream(self, stream_number: int) -> int:
        """The number of reports that arrived while ``stream_number`` streams were opened."""
        return self.report_streams.count(stream_number)

    def _receive(self, report: Report, context: grpc.ServicerContext) -> None:
        with self._lock:
            self.reports.append(report)
            self.report_streams.append(self.streams_opened)
            error = self._report_errors.pop(0) if self._report_errors else None
            if error is None and self.streams_opened == 1:
                error = self._first_stream_error
        if error is not None:
            context.abort(error, self._error_details)
        self.accepted.append(report)
        self.done.set()


def _work_item(worker: TaskHubGrpcWorker, kind: str, completion_token: str) -> pb.WorkItem:
    def run(_ctx: object, _input: object) -> str:
        return 'done'

    if kind == 'workflow':
        name = worker.add_orchestrator(run)
        started = ph.new_execution_started_event(name, 'instance')
        workflow_request = pb.WorkflowRequest(instanceId='instance', newEvents=[started])
        return pb.WorkItem(workflowRequest=workflow_request, completionToken=completion_token)

    async def run_async(_ctx: object, _input: object) -> str:
        return 'done'

    name = worker.add_activity(run_async if kind == 'async activity' else run)
    instance = pb.WorkflowInstance(instanceId='instance')
    activity_request = pb.ActivityRequest(name=name, taskId=1, workflowInstance=instance)
    return pb.WorkItem(activityRequest=activity_request, completionToken=completion_token)


class _StreamWrappingInterceptor(grpc.UnaryStreamClientInterceptor):
    """Wraps a stream in a generator, as the OpenTelemetry gRPC instrumentation does."""

    def intercept_unary_stream(
        self,
        continuation: Callable[[grpc.ClientCallDetails, object], Iterator[object]],
        client_call_details: grpc.ClientCallDetails,
        request: object,
    ) -> Iterator[object]:
        yield from continuation(client_call_details, request)


@pytest.fixture(params=['stream with cancel', 'stream without cancel'])
def stream_interceptors(request: pytest.FixtureRequest) -> Iterator[list[object]]:
    """Interceptors that give the worker a work-item stream with or without a cancel()."""
    if request.param == 'stream without cancel':
        yield [_StreamWrappingInterceptor()]
        return
    with _streams_with_cancel():
        yield []


@contextmanager
def _streams_with_cancel() -> Iterator[None]:
    """Turns off the OpenTelemetry gRPC instrumentation, which wraps streams in a generator."""
    try:
        from opentelemetry.instrumentation.grpc import GrpcInstrumentorClient
    except ImportError:
        yield
        return
    instrumentor = GrpcInstrumentorClient()
    was_instrumented = instrumentor.is_instrumented_by_opentelemetry
    instrumentor.uninstrument()
    try:
        yield
    finally:
        if was_instrumented:
            instrumentor.instrument()


@contextmanager
def _sidecar(
    kind: str,
    report_errors: Sequence[grpc.StatusCode],
    interceptors: Sequence[object] = (),
    error_details: str = 'report failed',
    reconnect_delay: float = 0.01,
    dispatch_errors: int = 0,
    completion_token: str = 'token',
    first_stream_error: grpc.StatusCode | None = None,
) -> Iterator[_Sidecar]:
    """Runs a worker with one ``kind`` work item against a sidecar that fails its reports.

    With ``first_stream_error`` every report on the first stream fails, so the worker retries
    them for a short budget only, and then closes that stream.
    """
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=8))
    port = server.add_insecure_port('127.0.0.1:0')
    worker = TaskHubGrpcWorker(
        host_address=f'127.0.0.1:{port}',
        keepalive_interval=0,
        stop_timeout=5,
        interceptors=list(interceptors),
    )
    if dispatch_errors:
        submit_activity = worker._async_worker_manager.submit_activity
        submit_errors = [ValueError('dispatch failed')] * dispatch_errors
        submits = iter(submit_errors)

        def submit(*args: object, **kwargs: object) -> None:
            error = next(submits, None)
            if error is not None:
                raise error
            submit_activity(*args, **kwargs)

        worker._async_worker_manager.submit_activity = submit  # type: ignore[method-assign]
    work_item = _work_item(worker, kind, completion_token)
    sidecar = _Sidecar(work_item, report_errors, error_details, first_stream_error)
    stubs.add_TaskHubSidecarServiceServicer_to_server(sidecar, server)
    server.start()
    retry_budget = _RETRY_BUDGET if first_stream_error is None else _SHORT_RETRY_BUDGET
    with (
        patch('dapr.ext.workflow._durabletask.worker._REPORT_RETRY_DELAY', _FAST_RETRY_DELAY),
        patch(
            'dapr.ext.workflow._durabletask.worker._REPORT_RETRY_DELAY_MAX', _FAST_RETRY_DELAY_MAX
        ),
        patch('dapr.ext.workflow._durabletask.worker._REPORT_RETRY_BUDGET', retry_budget),
        patch(
            'dapr.ext.workflow._durabletask.worker._REPORT_ATTEMPT_MIN_TIMEOUT',
            _FAST_ATTEMPT_MIN_TIMEOUT,
        ),
        patch('dapr.ext.workflow._durabletask.worker._TEARDOWN_RECONNECT_DELAY', reconnect_delay),
    ):
        worker.start()
        try:
            yield sidecar
        finally:
            worker.stop()
            server.stop(0)


@pytest.mark.parametrize('kind', ['activity', 'workflow'])
def test_failed_report_is_retried_and_a_retry_that_succeeds_keeps_the_stream(kind: str) -> None:
    report_errors = [grpc.StatusCode.UNAVAILABLE] * _FAILED_ATTEMPTS

    with _sidecar(kind, report_errors) as sidecar:
        assert sidecar.done.wait(10), f'no result accepted after {len(sidecar.reports)} reports'
        time.sleep(_QUIET_PERIOD)

        assert len(sidecar.reports) == _FAILED_ATTEMPTS + 1
        assert sidecar.streams_opened == 1
        assert sidecar.streams_closed == 0


@pytest.mark.parametrize('kind', ['activity', 'async activity', 'workflow'])
def test_report_that_keeps_failing_closes_the_stream_so_the_work_runs_again(
    kind: str, stream_interceptors: list[object]
) -> None:
    first_stream_error = grpc.StatusCode.UNAVAILABLE

    with _sidecar(kind, [], stream_interceptors, first_stream_error=first_stream_error) as sidecar:
        assert sidecar.done.wait(10), (
            f'the work was not run again: {len(sidecar.reports)} reports on '
            f'{sidecar.streams_opened} streams, {sidecar.streams_closed} closed'
        )

        assert _wait_until(lambda: sidecar.streams_closed == 1)
        assert sidecar.streams_opened == 2
        assert sidecar.reports_on_stream(1) > 1, 'the report was not retried'
        assert sidecar.reports_on_stream(2) == 1
        assert len(sidecar.accepted) == 1


@pytest.mark.parametrize('kind', ['activity', 'workflow'])
def test_report_for_work_that_is_gone_is_dropped_and_keeps_the_stream(kind: str) -> None:
    with _sidecar(kind, [grpc.StatusCode.NOT_FOUND]) as sidecar:
        assert _wait_until(lambda: len(sidecar.reports) == 1)
        time.sleep(_QUIET_PERIOD)

        assert len(sidecar.reports) == 1
        assert not sidecar.accepted
        assert sidecar.streams_opened == 1
        assert sidecar.streams_closed == 0


def _failure_details(report: Report) -> pb.TaskFailureDetails:
    if isinstance(report, pb.ActivityResponse):
        return report.failureDetails
    return report.actions[0].completeWorkflow.failureDetails


@pytest.mark.parametrize('kind', ['activity', 'workflow'])
@pytest.mark.parametrize('code', [grpc.StatusCode.INVALID_ARGUMENT, grpc.StatusCode.OUT_OF_RANGE])
def test_result_the_sidecar_rejects_is_reported_as_a_failure(
    kind: str, code: grpc.StatusCode
) -> None:
    with _sidecar(kind, [code], error_details='the result is malformed') as sidecar:
        assert sidecar.done.wait(10)
        time.sleep(_QUIET_PERIOD)

        assert len(sidecar.reports) == 2
        assert sidecar.streams_opened == 1
        assert sidecar.streams_closed == 0
    failure_details = _failure_details(sidecar.accepted[0])
    assert failure_details.errorType == 'ReportRejected'
    assert code.name in failure_details.errorMessage
    assert 'the result is malformed' in failure_details.errorMessage


@pytest.mark.parametrize('kind', ['activity', 'workflow'])
def test_failure_for_a_rejected_result_that_fails_too_is_retried_then_runs_the_work_again(
    kind: str,
) -> None:
    rejected = [grpc.StatusCode.INVALID_ARGUMENT]
    first_stream_error = grpc.StatusCode.UNAVAILABLE

    with _sidecar(kind, rejected, first_stream_error=first_stream_error) as sidecar:
        assert sidecar.done.wait(10), (
            f'the work was not run again: {len(sidecar.reports)} reports on '
            f'{sidecar.streams_opened} streams, {sidecar.streams_closed} closed'
        )

        assert sidecar.streams_opened == 2
        assert sidecar.reports_on_stream(1) > 2, 'the failure report was not retried'
        assert sidecar.reports_on_stream(2) == 1


@pytest.mark.parametrize('kind', ['activity', 'workflow'])
def test_failure_for_a_rejected_result_that_is_rejected_too_runs_the_work_again(
    kind: str,
) -> None:
    report_errors = [grpc.StatusCode.INVALID_ARGUMENT] * 2

    with _sidecar(kind, report_errors) as sidecar:
        assert sidecar.done.wait(10)

        assert sidecar.streams_opened == 2
        assert len(sidecar.reports) == 3


@pytest.mark.parametrize('kind', ['activity', 'workflow'])
def test_auth_error_is_retried_then_closes_the_stream_so_the_work_runs_again(kind: str) -> None:
    """A rotated token or a proxy that refuses one call must not strand the workflow."""
    first_stream_error = grpc.StatusCode.UNAUTHENTICATED

    with _sidecar(kind, [], first_stream_error=first_stream_error) as sidecar:
        assert sidecar.done.wait(10)

        assert sidecar.streams_opened == 2
        assert sidecar.reports_on_stream(1) > 1, 'the report was not retried'
        assert sidecar.reports_on_stream(2) == 1


class _RpcError(grpc.RpcError):
    def __init__(self, code: grpc.StatusCode, details: str = 'report failed') -> None:
        self._code = code
        self._details = details

    def code(self) -> grpc.StatusCode:
        return self._code

    def details(self) -> str:
        return self._details


def _run_report(report_steps: Iterator[float], worker: TaskHubGrpcWorker) -> None:
    """Runs a report to its end, waiting out each retry delay on the worker's shutdown event.

    Stands in for the retry scheduler, so that a fake clock can stand in for the event.
    """
    for retry_delay in report_steps:
        worker._shutdown.wait(retry_delay)


def _report_on_a_new_worker(report: MagicMock, teardown_stream: object) -> None:
    worker = TaskHubGrpcWorker()
    _run_report(worker._report_with_retry(report, 'the result', teardown_stream), worker)


class _Clock:
    """Stands in for the worker's monotonic clock and its shutdown event.

    A wait moves the clock on at once, so that a retry schedule of a minute runs in no time.
    Successive waits overrun their timeout by ``oversleeps``, as on a busy host or one that
    slept. The worker stops once the clock reaches ``stops_at``, or when ``set`` is called.
    """

    def __init__(
        self,
        stopped: bool = False,
        stops_at: float | None = None,
        oversleeps: Sequence[float] = (),
    ) -> None:
        self.now = 0.0
        self._stopped = stopped
        self._stops_at = stops_at
        self._oversleeps = list(oversleeps)

    def monotonic(self) -> float:
        return self.now

    def is_set(self) -> bool:
        return self._stopped

    def set(self) -> None:
        self._stopped = True

    def wait(self, timeout: float) -> bool:
        oversleep = self._oversleeps.pop(0) if self._oversleeps else 0.0
        self.now += timeout + oversleep
        if self._stops_at is not None and self.now >= self._stops_at:
            self._stopped = True
        return self._stopped


@dataclass
class _Reported:
    """How ``_report_on_a_clock`` went."""

    report: MagicMock
    teardown_stream: MagicMock
    # When each attempt started, and the deadline it was given.
    attempts: list[tuple[float, float]]
    # When the stream was closed, if it was.
    closed_at: float | None


def _report_on_a_clock(
    attempt: Callable[[_Clock, float], None],
    clock: _Clock | None = None,
    retries: bool = True,
    jitter: float | None = 1.0,
    stream_ends_at: float | None = None,
) -> _Reported:
    """Reports once, with the worker's report clock and shutdown event on ``clock``.

    ``attempt`` makes each attempt with the clock and the attempt's deadline: it moves the
    clock on for as long as the attempt takes, and raises to fail it. Each retry delay is
    scaled by ``jitter``, or by a random jitter when it is None. The work-item stream ends
    once the clock reaches ``stream_ends_at``.
    """
    worker = TaskHubGrpcWorker()
    clock_used = clock or _Clock()
    worker._shutdown = clock_used  # type: ignore[assignment]
    worker._report_clock = clock_used.monotonic
    attempts: list[tuple[float, float]] = []
    closed_at: list[float] = []

    def report_at(timeout: float) -> None:
        attempts.append((clock_used.now, timeout))
        attempt(clock_used, timeout)

    def stream_ended() -> bool:
        return stream_ends_at is not None and clock_used.now >= stream_ends_at

    report = MagicMock(side_effect=report_at)
    teardown_stream = MagicMock(side_effect=lambda *_args: closed_at.append(clock_used.now))
    teardown_stream.stream_ended.side_effect = stream_ended
    with contextlib.ExitStack() as patches:
        if jitter is not None:
            patches.enter_context(
                patch('dapr.ext.workflow._durabletask.worker.random.uniform', return_value=jitter)
            )
        _run_report(
            worker._report_with_retry(report, 'the result', teardown_stream, retries=retries),
            worker,
        )
    return _Reported(report, teardown_stream, attempts, closed_at[0] if closed_at else None)


def _flat(attempts: list[tuple[float, float]]) -> list[float]:
    """The attempts' start times and deadlines in one list, as pytest.approx takes no nesting."""
    return [value for attempt in attempts for value in attempt]


def _failing_at_once(error: Exception) -> Callable[[_Clock, float], None]:
    """An attempt that fails with ``error`` as soon as it is made."""

    def attempt(clock: _Clock, timeout: float) -> None:
        clock.now += 0.01
        raise error

    return attempt


def _report_with_retry(worker: TaskHubGrpcWorker, error: Exception) -> tuple[MagicMock, MagicMock]:
    """Reports once on ``worker``, with every attempt failing with ``error`` at once."""
    clock = _Clock(stopped=worker._shutdown.is_set())
    reported = _report_on_a_clock(_failing_at_once(error), clock)
    return reported.report, reported.teardown_stream


def test_retries_back_off_from_half_a_second_to_five_seconds_for_a_minute() -> None:
    assert (_REPORT_RETRY_DELAY, _REPORT_RETRY_DELAY_MAX) == (0.5, 5.0)
    assert _REPORT_RETRY_JITTER == 0.25
    assert _REPORT_RETRY_BUDGET == 60.0
    assert _REPORT_ATTEMPT_MIN_TIMEOUT == 0.5
    assert _RESULT_SEND_TIMEOUT == 30.0


def test_report_that_keeps_failing_is_retried_for_a_minute_then_closes_the_stream() -> None:
    reported = _report_on_a_clock(_failing_at_once(_RpcError(grpc.StatusCode.UNAVAILABLE)))

    started = [started_at for started_at, _timeout in reported.attempts]
    waits = [later - earlier - 0.01 for earlier, later in zip(started, started[1:])]
    assert waits[:6] == pytest.approx([0.5, 1.0, 2.0, 4.0, 5.0, 5.0])
    assert waits[5:] == pytest.approx([5.0] * len(waits[5:]))
    assert started[-1] < _REPORT_RETRY_BUDGET
    # A retry is made only if it starts with at least the minimum attempt time left.
    next_retry_at = started[-1] + 0.01 + _REPORT_RETRY_DELAY_MAX
    assert next_retry_at > _REPORT_RETRY_BUDGET - _REPORT_ATTEMPT_MIN_TIMEOUT
    reported.teardown_stream.assert_called_once()
    assert reported.closed_at == pytest.approx(started[-1] + 0.01)


@pytest.mark.parametrize(
    ('attempt_takes', 'attempts_expected'),
    [
        (30.0, [(0.0, 30.0), (30.5, 29.5)]),
        (20.0, [(0.0, 30.0), (20.5, 30.0), (41.5, 18.5)]),
    ],
)
def test_last_attempt_deadline_is_cut_to_the_time_left(
    attempt_takes: float, attempts_expected: list[tuple[float, float]]
) -> None:
    """An attempt that waits for an unreachable sidecar takes its whole deadline."""

    def attempt(clock: _Clock, timeout: float) -> None:
        clock.now += min(attempt_takes, timeout)
        raise _RpcError(grpc.StatusCode.DEADLINE_EXCEEDED)

    reported = _report_on_a_clock(attempt)

    assert _flat(reported.attempts) == pytest.approx(_flat(attempts_expected))
    reported.teardown_stream.assert_called_once()
    assert reported.closed_at == pytest.approx(_REPORT_RETRY_BUDGET)


def test_report_that_succeeds_within_the_budget_closes_nothing() -> None:
    failures = 4
    attempts_made = 0

    def attempt(clock: _Clock, timeout: float) -> None:
        nonlocal attempts_made
        attempts_made += 1
        clock.now += min(10.0, timeout)
        if attempts_made <= failures:
            raise _RpcError(grpc.StatusCode.UNAVAILABLE)

    reported = _report_on_a_clock(attempt)

    assert reported.report.call_count == failures + 1
    assert reported.attempts[-1] == pytest.approx((47.5, 12.5))
    reported.teardown_stream.assert_not_called()


@pytest.mark.parametrize('stops_during', ['attempt', 'retry delay'])
def test_shutdown_during_retries_stops_them_and_leaves_the_stream_to_stop(
    stops_during: str,
) -> None:
    """stop() ends the work-item stream itself, and waits for the report before it does."""
    clock = _Clock(stops_at=2.0 if stops_during == 'retry delay' else None)

    def attempt(clock_used: _Clock, timeout: float) -> None:
        clock_used.now += 0.01
        if stops_during == 'attempt' and clock_used.now > 3.0:
            clock_used.set()
        raise _RpcError(grpc.StatusCode.UNAVAILABLE)

    reported = _report_on_a_clock(attempt, clock)

    started = [started_at for started_at, _timeout in reported.attempts]
    if stops_during == 'attempt':
        assert started == pytest.approx([0.0, 0.51, 1.52, 3.53])
    else:
        assert started == pytest.approx([0.0, 0.51, 1.52])
    reported.teardown_stream.assert_not_called()


def test_report_without_a_token_gets_one_attempt_with_the_whole_deadline() -> None:
    reported = _report_on_a_clock(
        _failing_at_once(_RpcError(grpc.StatusCode.UNAVAILABLE)), retries=False
    )

    assert reported.attempts == [(0.0, _RESULT_SEND_TIMEOUT)]
    reported.teardown_stream.assert_called_once()


def _starts(reported: _Reported) -> list[float]:
    return [started_at for started_at, _timeout in reported.attempts]


def test_retry_delays_are_jittered_by_a_quarter_either_way() -> None:
    jitters = iter([0.75, 1.25, 1.25, 1.25, 0.75, 1.25])
    error = _RpcError(grpc.StatusCode.UNAVAILABLE)

    with patch(
        'dapr.ext.workflow._durabletask.worker.random.uniform',
        side_effect=lambda _low, _high: next(jitters, 1.0),
    ) as uniform:
        reported = _report_on_a_clock(_failing_at_once(error), jitter=None)

    started = _starts(reported)
    waits = [later - earlier - 0.01 for earlier, later in zip(started, started[1:])]
    # The delay of 4s jittered up and of 5s jittered up are both held at the 5s maximum.
    assert waits[:6] == pytest.approx([0.375, 1.25, 2.5, 5.0, 3.75, 5.0])
    jitter_range = call(0.75, 1.25)
    assert all(jitter_call == jitter_range for jitter_call in uniform.call_args_list)


def test_reports_that_fail_at_the_same_moment_do_not_retry_in_step() -> None:
    """A sidecar that restarts fails every report in flight at once."""
    error = _RpcError(grpc.StatusCode.UNAVAILABLE)

    schedules = [
        _starts(_report_on_a_clock(_failing_at_once(error), jitter=None)) for _ in range(2)
    ]

    assert schedules[0][1] != schedules[1][1]
    for started in schedules:
        delay_base = _REPORT_RETRY_DELAY
        for earlier, later in zip(started, started[1:]):
            wait = later - earlier - 0.01
            delay_low = delay_base * (1 - _REPORT_RETRY_JITTER)
            delay_high = min(delay_base * (1 + _REPORT_RETRY_JITTER), _REPORT_RETRY_DELAY_MAX)
            assert delay_low - 1e-9 <= wait <= delay_high + 1e-9
            delay_base = min(delay_base * 2, _REPORT_RETRY_DELAY_MAX)


@pytest.mark.parametrize(
    ('attempt_takes', 'attempts_expected', 'closed_at'),
    [
        # 0.1s would be left after the 1s delay: no third attempt.
        (29.2, [(0.0, 30.0), (29.7, 30.0)], 58.9),
        # 0.5s is left after the 1s delay: a third attempt, with a deadline of 0.5s.
        (29.0, [(0.0, 30.0), (29.5, 30.0), (59.5, 0.5)], 60.0),
    ],
)
def test_attempt_is_not_started_with_less_than_half_a_second_left(
    attempt_takes: float, attempts_expected: list[tuple[float, float]], closed_at: float
) -> None:
    def attempt(clock: _Clock, timeout: float) -> None:
        clock.now += min(attempt_takes, timeout)
        raise _RpcError(grpc.StatusCode.DEADLINE_EXCEEDED)

    reported = _report_on_a_clock(attempt)

    assert _flat(reported.attempts) == pytest.approx(_flat(attempts_expected))
    reported.teardown_stream.assert_called_once()
    assert reported.closed_at == pytest.approx(closed_at)


def test_attempt_is_not_started_after_a_retry_delay_that_overran_into_the_last_half_second() -> (
    None
):
    """A busy host, or one that slept, can wake a waiting thread late."""
    clock = _Clock(oversleeps=[59.0])

    reported = _report_on_a_clock(_failing_at_once(_RpcError(grpc.StatusCode.UNAVAILABLE)), clock)

    assert reported.attempts == [(0.0, _RESULT_SEND_TIMEOUT)]
    reported.teardown_stream.assert_called_once()
    assert reported.closed_at == pytest.approx(59.51)


@pytest.mark.parametrize(
    ('ends_during', 'starts_expected'),
    [('attempt', [0.0, 0.51, 1.52, 3.53]), ('retry delay', [0.0, 0.51, 1.52])],
)
def test_report_is_not_retried_once_its_stream_has_ended_during_the_retries(
    ends_during: str, starts_expected: list[float]
) -> None:
    """The sidecar runs the work of a stream that has ended again, so it waits for no report."""
    stream_ends_at = 3.535 if ends_during == 'attempt' else 2.0

    reported = _report_on_a_clock(
        _failing_at_once(_RpcError(grpc.StatusCode.UNAVAILABLE)), stream_ends_at=stream_ends_at
    )

    assert _starts(reported) == pytest.approx(starts_expected)
    reported.teardown_stream.assert_not_called()


@pytest.mark.parametrize('code', _RETRYABLE_ERRORS)
def test_retryable_error_is_retried_then_closes_the_stream(code: grpc.StatusCode) -> None:
    report, teardown_stream = _report_with_retry(TaskHubGrpcWorker(), _RpcError(code))

    assert report.call_count > 1
    teardown_stream.assert_called_once()


@pytest.mark.parametrize('code', sorted(_GONE_REPORT_ERRORS, key=lambda code: code.name))
def test_error_for_work_that_is_gone_drops_the_report(code: grpc.StatusCode) -> None:
    report, teardown_stream = _report_with_retry(TaskHubGrpcWorker(), _RpcError(code))

    assert report.call_count == 1
    teardown_stream.assert_not_called()


@pytest.mark.parametrize('code', sorted(_REJECTED_REPORT_ERRORS, key=lambda code: code.name))
def test_error_about_the_result_itself_is_a_report_rejected(code: grpc.StatusCode) -> None:
    report = MagicMock(side_effect=_RpcError(code, 'the result is malformed'))
    teardown_stream = MagicMock()

    with pytest.raises(ReportRejected, match=f'{code.name}.*the result is malformed'):
        _report_on_a_new_worker(report, teardown_stream)

    assert report.call_count == 1
    teardown_stream.assert_not_called()


def test_only_work_that_is_gone_or_a_bad_result_is_not_retried() -> None:
    assert _GONE_REPORT_ERRORS == {grpc.StatusCode.NOT_FOUND, grpc.StatusCode.ALREADY_EXISTS}
    assert _REJECTED_REPORT_ERRORS == {
        grpc.StatusCode.INVALID_ARGUMENT,
        grpc.StatusCode.OUT_OF_RANGE,
    }


def test_error_that_is_not_from_grpc_is_retried_then_closes_the_stream() -> None:
    error = RuntimeError('interceptor failed')

    report, teardown_stream = _report_with_retry(TaskHubGrpcWorker(), error)

    assert report.call_count > 1
    teardown_stream.assert_called_once()


def test_stopping_worker_does_not_retry_a_cancelled_report() -> None:
    """stop() ends the work-item stream itself, and waits for the report before it does."""
    worker = TaskHubGrpcWorker()
    worker._shutdown.set()

    report, teardown_stream = _report_with_retry(worker, _RpcError(grpc.StatusCode.CANCELLED))

    assert report.call_count == 1
    teardown_stream.assert_not_called()


def test_report_on_a_channel_closed_by_stop_is_dropped() -> None:
    worker = TaskHubGrpcWorker()
    worker._shutdown.set()
    error = ValueError('Cannot invoke RPC on closed channel!')

    report, teardown_stream = _report_with_retry(worker, error)

    assert report.call_count == 1
    teardown_stream.assert_not_called()


@pytest.mark.parametrize('kind', ['activity', 'workflow'])
def test_result_too_large_is_reported_as_a_failure_with_the_sizes(kind: str) -> None:
    report_errors = [grpc.StatusCode.RESOURCE_EXHAUSTED]

    with _sidecar(kind, report_errors, error_details=_TOO_LARGE_DETAILS[0]) as sidecar:
        assert sidecar.done.wait(10)
        time.sleep(_QUIET_PERIOD)

        assert len(sidecar.reports) == 2
        assert sidecar.streams_opened == 1
        assert sidecar.streams_closed == 0
    failure_details = _failure_details(sidecar.accepted[0])
    assert failure_details.errorType == 'ResultTooLarge'
    assert '5000000 bytes' in failure_details.errorMessage
    assert '4194304 bytes' in failure_details.errorMessage


@pytest.mark.parametrize('details', _TOO_LARGE_DETAILS)
def test_size_limit_error_of_grpc_is_a_result_too_large(details: str) -> None:
    error = _RpcError(grpc.StatusCode.RESOURCE_EXHAUSTED, details)
    report = MagicMock(side_effect=error)
    teardown_stream = MagicMock()

    with pytest.raises(ResultTooLarge) as too_large:
        _report_on_a_new_worker(report, teardown_stream)

    assert (too_large.value.size, too_large.value.limit) == (5000000, 4194304)
    assert '5000000 bytes' in str(too_large.value)
    assert report.call_count == 1
    teardown_stream.assert_not_called()


@pytest.mark.parametrize('kind', ['activity', 'workflow'])
def test_resource_exhausted_that_is_not_about_size_is_retried(kind: str) -> None:
    """A sidecar that is out of quota or memory must not fail healthy work."""
    report_errors = [grpc.StatusCode.RESOURCE_EXHAUSTED] * _FAILED_ATTEMPTS

    with _sidecar(kind, report_errors, error_details='too many requests') as sidecar:
        assert sidecar.done.wait(10)

        assert len(sidecar.reports) == _FAILED_ATTEMPTS + 1
    result = sidecar.accepted[0]
    if isinstance(result, pb.ActivityResponse):
        assert not result.HasField('failureDetails')
        return
    assert not result.actions[0].completeWorkflow.HasField('failureDetails')


class _UncancellableStream:
    """A work-item stream as an interceptor hands it out: with no cancel()."""


def _worker_on_stream(stream: object) -> tuple[TaskHubGrpcWorker, MagicMock]:
    """A worker whose open work-item stream is ``stream``, and its channel."""
    worker = TaskHubGrpcWorker()
    channel = MagicMock()
    worker._channel = channel
    worker._stub = MagicMock()
    worker._response_stream = stream
    return worker, channel


def test_stream_without_cancel_is_ended_by_replacing_its_channel() -> None:
    stream = _UncancellableStream()
    worker, channel = _worker_on_stream(stream)
    stub_replaced = worker._stub

    with patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel') as get_channel:
        worker._make_stream_teardown(stream)()

    channel.close.assert_called_once()
    assert worker._channel is get_channel.return_value
    assert worker._stub is not stub_replaced


def test_replaced_channel_is_closed_only_after_the_calls_in_flight_on_it() -> None:
    """A holder can still start a call on its stub, which crashes on a closed channel."""
    stream = _UncancellableStream()
    worker, channel = _worker_on_stream(stream)

    with patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel') as get_channel:
        with worker._sidecar_stub() as stub_in_flight:
            worker._make_stream_teardown(stream)()

            channel.close.assert_not_called()
            with worker._sidecar_stub() as stub_new:
                assert stub_new is not stub_in_flight
            channel.close.assert_not_called()

    channel.close.assert_called_once()
    get_channel.return_value.close.assert_not_called()
    assert not worker._channels_retired


def test_stream_without_cancel_is_torn_down_once() -> None:
    stream = _UncancellableStream()
    worker, _channel = _worker_on_stream(stream)
    teardown_stream = worker._make_stream_teardown(stream)

    with patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel') as get_channel:
        teardown_stream()
        teardown_stream()

    get_channel.assert_called_once()


def test_teardown_of_a_superseded_stream_without_cancel_keeps_the_channel() -> None:
    worker, channel = _worker_on_stream(_UncancellableStream())

    with patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel') as get_channel:
        worker._make_stream_teardown(_UncancellableStream())()

    get_channel.assert_not_called()
    channel.close.assert_not_called()


@pytest.mark.parametrize('kind', ['activity', 'workflow'])
def test_failure_for_an_oversized_result_that_is_refused_too_runs_the_work_again(
    kind: str,
) -> None:
    """Nothing but the worker knows the work is over, so the sidecar must run it again."""
    report_errors = [grpc.StatusCode.RESOURCE_EXHAUSTED] * 2

    with _sidecar(kind, report_errors, error_details=_TOO_LARGE_DETAILS[0]) as sidecar:
        assert sidecar.done.wait(10), (
            f'the work was not run again: {len(sidecar.reports)} reports on '
            f'{sidecar.streams_opened} streams, {sidecar.streams_closed} closed'
        )

        assert sidecar.streams_opened == 2
        assert len(sidecar.reports) == 3


def test_value_error_that_is_not_a_closed_channel_is_retried_then_closes_the_stream() -> None:
    error = ValueError('could not serialize the response')

    report, teardown_stream = _report_with_retry(TaskHubGrpcWorker(), error)

    assert report.call_count > 1
    teardown_stream.assert_called_once()


def test_report_is_not_retried_once_its_stream_has_ended() -> None:
    """The sidecar runs the work again when the stream ends, so a retry only holds a thread."""
    worker = TaskHubGrpcWorker()
    stream = _UncancellableStream()
    worker._response_stream = _UncancellableStream()
    report = MagicMock(side_effect=_RpcError(grpc.StatusCode.DEADLINE_EXCEEDED))

    started_at = time.monotonic()
    teardown_stream = worker._make_stream_teardown(stream)
    _run_report(worker._report_with_retry(report, 'the result', teardown_stream), worker)

    assert report.call_count == 1
    assert time.monotonic() - started_at < _REPORT_RETRY_DELAY / 2


def test_report_in_flight_on_a_replaced_channel_is_not_retried() -> None:
    """Its retries would keep the replaced channel, and so the stream to end, open."""
    stream = _UncancellableStream()
    worker, channel = _worker_on_stream(stream)
    teardown_stream = worker._make_stream_teardown(stream)

    def report(_timeout: float) -> None:
        teardown_stream()
        raise _RpcError(grpc.StatusCode.DEADLINE_EXCEEDED)

    report_mock = MagicMock(side_effect=report)
    with patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel'):
        with worker._sidecar_stub():
            _run_report(
                worker._report_with_retry(report_mock, 'the result', teardown_stream), worker
            )

    assert report_mock.call_count == 1
    channel.close.assert_called_once()


def test_stream_can_still_be_torn_down_after_a_channel_that_failed_to_open() -> None:
    stream = _UncancellableStream()
    worker, channel = _worker_on_stream(stream)
    teardown_stream = worker._make_stream_teardown(stream)

    with patch(
        'dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel',
        side_effect=[RuntimeError('no channel'), MagicMock()],
    ):
        teardown_stream()
        channel.close.assert_not_called()
        teardown_stream()

    channel.close.assert_called_once()


def test_replacing_the_channel_wakes_a_stop_that_waits_for_its_calls() -> None:
    stream = _UncancellableStream()
    worker, _channel = _worker_on_stream(stream)
    drained = threading.Event()

    def drain() -> None:
        worker._drain_calls(5)
        drained.set()

    with patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel'):
        with worker._sidecar_stub():
            drainer = threading.Thread(target=drain)
            drainer.start()
            time.sleep(0.1)
            worker._make_stream_teardown(stream)()

            assert drained.wait(1), 'the wait for calls in flight was not woken'
    drainer.join(5)


def test_stopping_worker_does_not_replace_its_channel() -> None:
    stream = _UncancellableStream()
    worker, channel = _worker_on_stream(stream)
    worker._shutdown.set()

    with patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel') as get_channel:
        worker._make_stream_teardown(stream)()

    get_channel.assert_not_called()
    channel.close.assert_not_called()


def _tear_down_new_stream(worker: TaskHubGrpcWorker) -> float:
    """Tears down a stream that just opened, and returns the reconnect delay it leaves."""
    stream = MagicMock()
    worker._response_stream = stream
    worker._make_stream_teardown(stream)()
    return worker._take_reconnect_delay()


@pytest.mark.parametrize('jitter', [0.75, 1.25])
def test_reconnect_after_a_torn_down_stream_waits_longer_each_time_up_to_a_cap(
    jitter: float,
) -> None:
    worker = TaskHubGrpcWorker()
    assert (_TEARDOWN_RECONNECT_DELAY, _TEARDOWN_RECONNECT_DELAY_MAX) == (1.0, 30.0)

    with patch('dapr.ext.workflow._durabletask.worker.random.uniform') as uniform:
        uniform.return_value = jitter
        delays = [_tear_down_new_stream(worker) for _ in range(8)]

    uniform.assert_called_with(0.75, 1.25)
    delays_unjittered = [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0]
    assert delays == [min(delay * jitter, 30.0) for delay in delays_unjittered]


def test_reconnect_delay_starts_over_after_a_stream_that_stayed_open_a_minute() -> None:
    worker = TaskHubGrpcWorker()
    assert _TEARDOWN_RECONNECT_DELAY_RESET_AFTER == 60.0

    for _ in range(4):
        _tear_down_new_stream(worker)
    stream = MagicMock()
    worker._response_stream = stream
    teardown_stream = worker._make_stream_teardown(stream)
    teardown_stream._opened_at -= 61
    teardown_stream()

    assert worker._take_reconnect_delay() <= 1.25


def _worker_on_a_clock(teardowns_in_a_row: int) -> tuple[TaskHubGrpcWorker, _Clock, MagicMock]:
    """A worker whose report clock and shutdown event are a fake clock, on an open stream
    that has been torn down ``teardowns_in_a_row`` times in a row before."""
    worker = TaskHubGrpcWorker()
    clock = _Clock()
    worker._shutdown = clock  # type: ignore[assignment]
    worker._report_clock = clock.monotonic
    worker._teardowns_in_a_row = teardowns_in_a_row
    stream = MagicMock()
    worker._response_stream = stream
    return worker, clock, stream


def _timing_out(clock: _Clock, timeout: float) -> None:
    """An attempt that waits out its whole deadline, as on a sidecar that cannot be reached."""
    clock.now += timeout
    raise _RpcError(grpc.StatusCode.DEADLINE_EXCEEDED)


@pytest.mark.parametrize(
    ('worked_for', 'delay_expected', 'teardowns_expected'),
    [
        # 16s: four teardowns in a row before, so the delay doubles a fifth time.
        (5.0, 16.0, 5),
        # 1s: the stream worked for over a minute, so the delay starts over.
        (70.0, 1.0, 1),
    ],
)
def test_reconnect_delay_counts_only_how_long_the_stream_worked_before_the_failing_report(
    worked_for: float, delay_expected: float, teardowns_expected: int
) -> None:
    """A stream ended for a report that kept failing stayed open for a minute of retries, so
    counted to its end it would start the delay over every time, and the delay never grow."""
    worker, clock, stream = _worker_on_a_clock(teardowns_in_a_row=4)
    teardown_stream = worker._make_stream_teardown(stream)
    clock.now = worked_for
    report = MagicMock(side_effect=lambda timeout: _timing_out(clock, timeout))

    with patch('dapr.ext.workflow._durabletask.worker.random.uniform', return_value=1.0):
        _run_report(worker._report_with_retry(report, 'the result', teardown_stream), worker)

    assert clock.now == pytest.approx(worked_for + _REPORT_RETRY_BUDGET)
    stream.cancel.assert_called_once()
    assert worker._take_reconnect_delay() == pytest.approx(delay_expected)
    # The run loop then drops the ended stream, counting its age to the end. It was torn
    # down, so that does not start the count over either.
    worker._stream_finished = stream
    worker._drop_stream(stream, clock.now)
    assert worker._teardowns_in_a_row == teardowns_expected


@pytest.mark.parametrize('kind', ['activity', 'workflow'])
def test_reconnect_delay_counts_the_stream_until_the_rejected_result_was_first_sent(
    kind: str,
) -> None:
    """The failure reported in place of a rejected result starts after the result's own
    retries, so the stream stopped working when the result was first sent."""
    worker, clock, stream = _worker_on_a_clock(teardowns_in_a_row=4)
    teardown_stream = worker._make_stream_teardown(stream)
    clock.now = 15.0
    attempts_made = 0

    def complete(_response: object, timeout: float, wait_for_ready: bool) -> None:
        nonlocal attempts_made
        attempts_made += 1
        if attempts_made == 2:
            # The result's second attempt, from 45.5s to 65.5s, is rejected.
            clock.now += 20.0
            raise _RpcError(grpc.StatusCode.INVALID_ARGUMENT, 'the result is malformed')
        _timing_out(clock, timeout)

    sidecar_stub = MagicMock()
    sidecar_stub.CompleteActivityTask.side_effect = complete
    sidecar_stub.CompleteOrchestratorTask.side_effect = complete

    def send_result() -> Iterator[float]:
        if kind == 'workflow':
            workflow_request = pb.WorkflowRequest(instanceId='instance')
            turn = pb.WorkflowResponse(instanceId='instance', completionToken='token')
            return worker._send_orchestrator_response(
                workflow_request, sidecar_stub, turn, 'token', teardown_stream
            )
        instance = pb.WorkflowInstance(instanceId='instance')
        activity_request = pb.ActivityRequest(name='run', taskId=1, workflowInstance=instance)
        result = pb.ActivityResponse(instanceId='instance', taskId=1, completionToken='token')
        return worker._send_activity_response(
            activity_request, sidecar_stub, result, 'token', 'instance', teardown_stream
        )

    with patch('dapr.ext.workflow._durabletask.worker.random.uniform', return_value=1.0):
        _run_report(send_result(), worker)

    # The failure report ran from 65.5s, past a minute of the stream, until its budget ended.
    assert clock.now == pytest.approx(65.5 + _REPORT_RETRY_BUDGET)
    stream.cancel.assert_called_once()
    assert worker._take_reconnect_delay() == pytest.approx(16.0)


def test_reconnect_delay_starts_over_after_a_long_lived_stream_that_ended_by_itself() -> None:
    """A stream that stayed open for days and ended with a sidecar restart is healthy."""
    worker = TaskHubGrpcWorker()
    for _ in range(4):
        _tear_down_new_stream(worker)

    worker._drop_stream(MagicMock(), _TEARDOWN_RECONNECT_DELAY_RESET_AFTER + 1)

    assert _tear_down_new_stream(worker) <= 1.25


def test_streams_that_end_by_themselves_at_once_delay_the_reconnect_more_each_time() -> None:
    """A sidecar that ends every stream at once must not make the worker reconnect in a loop."""
    worker = TaskHubGrpcWorker()
    delays: list[float] = []

    with patch('dapr.ext.workflow._durabletask.worker.random.uniform', return_value=1.0):
        for _ in range(4):
            stream = MagicMock()
            worker._response_stream = stream
            worker._stream_finished = stream
            worker._drop_stream(stream, 2.0)
            delays.append(worker._take_reconnect_delay())

    assert _SHORT_LIVED_STREAM == 10.0
    assert delays == [1.0, 2.0, 4.0, 8.0]


@pytest.mark.parametrize('stream_age', [_SHORT_LIVED_STREAM, 30.0])
def test_stream_that_lived_a_while_before_it_ended_by_itself_does_not_delay_the_reconnect(
    stream_age: float,
) -> None:
    worker = TaskHubGrpcWorker()
    worker._teardowns_in_a_row = 3
    stream = MagicMock()
    worker._response_stream = stream
    worker._stream_finished = stream

    worker._drop_stream(stream, stream_age)

    assert worker._take_reconnect_delay() == 0
    assert worker._teardowns_in_a_row == 3


def test_short_lived_stream_that_was_torn_down_delays_the_reconnect_once() -> None:
    worker = TaskHubGrpcWorker()
    stream = MagicMock()
    worker._response_stream = stream
    worker._make_stream_teardown(stream)()
    worker._stream_finished = stream

    worker._drop_stream(stream, 2.0)

    assert 0 < worker._take_reconnect_delay() <= 1.25
    assert worker._teardowns_in_a_row == 1


def test_stopping_worker_does_not_delay_a_reconnect_for_a_short_lived_stream() -> None:
    worker = TaskHubGrpcWorker()
    worker._shutdown.set()
    stream = MagicMock()
    worker._response_stream = stream

    worker._drop_stream(stream, 2.0)

    assert worker._take_reconnect_delay() == 0
    assert worker._teardowns_in_a_row == 0


def test_reconnect_delay_keeps_growing_over_short_lived_streams_that_ended_by_themselves() -> None:
    worker = TaskHubGrpcWorker()
    for _ in range(4):
        _tear_down_new_stream(worker)

    worker._drop_stream(MagicMock(), 5)

    assert _tear_down_new_stream(worker) >= 16 * 0.75


def test_reconnect_delay_is_set_before_the_stream_is_cancelled() -> None:
    """The run loop reconnects as soon as the stream ends, and must find the delay then."""
    worker = TaskHubGrpcWorker()
    stream = MagicMock()
    delays_at_cancel: list[float] = []
    stream.cancel.side_effect = lambda: delays_at_cancel.append(worker._reconnect_delay)
    worker._response_stream = stream

    worker._make_stream_teardown(stream)()

    assert delays_at_cancel[0] > 0


def test_reconnect_delay_is_set_before_the_replaced_channel_is_closed() -> None:
    stream = _UncancellableStream()
    worker, channel = _worker_on_stream(stream)
    delays_at_close: list[float] = []
    channel.close.side_effect = lambda: delays_at_close.append(worker._reconnect_delay)

    with patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel'):
        worker._make_stream_teardown(stream)()

    assert delays_at_close[0] > 0


def test_stream_the_run_loop_drops_is_cancelled() -> None:
    """Work from a stream the worker no longer reads must be run again by the sidecar."""
    stream = MagicMock()

    TaskHubGrpcWorker()._drop_stream(stream, 5)

    stream.cancel.assert_called_once()


def test_stream_dropped_after_a_dispatch_error_is_closed() -> None:
    with _streams_with_cancel(), _sidecar('activity', [], dispatch_errors=1) as sidecar:
        assert sidecar.done.wait(10)

        assert sidecar.streams_opened == 2
        assert _wait_until(lambda: sidecar.streams_closed == 1), 'the dropped stream is open'


def test_grpc_error_without_a_status_is_retried_then_closes_the_stream() -> None:
    report, teardown_stream = _report_with_retry(TaskHubGrpcWorker(), grpc.RpcError())

    assert report.call_count > 1
    teardown_stream.assert_called_once()


def test_result_too_large_without_sizes_keeps_the_message_of_grpc() -> None:
    details = 'grpc: received message after decompression larger than max 4194304'
    report = MagicMock(side_effect=_RpcError(grpc.StatusCode.RESOURCE_EXHAUSTED, details))

    with pytest.raises(ResultTooLarge, match='after decompression larger than max 4194304'):
        _report_on_a_new_worker(report, MagicMock())

    assert report.call_count == 1


def test_reconnect_is_delayed_once_for_a_stream_torn_down_by_many_reports() -> None:
    worker = TaskHubGrpcWorker()
    stream = MagicMock()
    worker._response_stream = stream
    teardown_stream = worker._make_stream_teardown(stream)

    teardown_stream()
    delay = worker._take_reconnect_delay()
    teardown_stream()

    assert 0 < delay <= 1.25
    assert worker._take_reconnect_delay() == 0


def test_teardown_of_a_superseded_stream_does_not_delay_the_reconnect() -> None:
    worker = TaskHubGrpcWorker()
    worker._response_stream = MagicMock()

    worker._make_stream_teardown(MagicMock())()

    assert worker._take_reconnect_delay() == 0


def test_worker_waits_before_it_reconnects_after_a_failed_report(
    caplog: pytest.LogCaptureFixture,
) -> None:
    first_stream_error = grpc.StatusCode.UNAVAILABLE
    reconnect_delay = 1.0

    with (
        patch('dapr.ext.workflow._durabletask.worker.random.uniform', return_value=1.0),
        _sidecar(
            'activity',
            [],
            reconnect_delay=reconnect_delay,
            first_stream_error=first_stream_error,
        ) as sidecar,
    ):
        assert _wait_until(lambda: sidecar.streams_closed == 1)
        closed_at = time.monotonic()
        assert sidecar.done.wait(10)
        reconnect_took = time.monotonic() - closed_at

    assert reconnect_took >= reconnect_delay * 0.7
    assert 'before reconnecting' in caplog.text


def test_dropped_stream_without_cancel_is_ended_by_replacing_its_channel() -> None:
    """Its work is skipped here, so the sidecar must see the stream end to run it again."""
    stream = _UncancellableStream()
    worker, channel = _worker_on_stream(stream)

    with patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel') as get_channel:
        worker._drop_stream(stream, 30)

    channel.close.assert_called_once()
    assert worker._channel is get_channel.return_value
    assert worker._take_reconnect_delay() == 0


def test_stream_dropped_after_a_dispatch_error_is_closed_without_cancel() -> None:
    interceptors = [_StreamWrappingInterceptor()]

    with _sidecar('activity', [], interceptors, dispatch_errors=1) as sidecar:
        assert sidecar.done.wait(10)

        assert sidecar.streams_opened == 2
        assert _wait_until(lambda: sidecar.streams_closed == 1), 'the dropped stream is open'


def test_stopping_worker_leaves_its_stream_to_stop() -> None:
    """stop() still delivers results, which the sidecar refuses once the stream has ended."""
    worker = TaskHubGrpcWorker()
    worker._shutdown.set()
    stream = MagicMock()

    worker._drop_stream(stream, 5)

    stream.cancel.assert_not_called()


def test_stream_whose_cancel_fails_is_ended_by_replacing_its_channel() -> None:
    stream = MagicMock()
    stream.cancel.side_effect = RuntimeError('cancel failed')
    worker, channel = _worker_on_stream(stream)

    with patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel'):
        worker._make_stream_teardown(stream)()

    channel.close.assert_called_once()


def test_stream_that_could_not_be_ended_is_not_taken_for_ended() -> None:
    """Its work would be skipped, and its failed reports dropped, with the sidecar waiting."""
    stream = MagicMock()
    stream.cancel.side_effect = RuntimeError('cancel failed')
    worker, channel = _worker_on_stream(stream)
    teardown_stream = worker._make_stream_teardown(stream)

    with patch(
        'dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel',
        side_effect=RuntimeError('no channel'),
    ):
        teardown_stream()

    assert not teardown_stream.stream_ended()
    channel.close.assert_not_called()


class _FirstStreamFails(grpc.UnaryStreamClientInterceptor):
    """Takes the first work item of the first stream and fails the read with ``error``,
    leaving the call open, and hands out the later streams as they are."""

    def __init__(self, error: Exception) -> None:
        self._error = error
        # Holds the calls, which grpcio cancels once nothing refers to them.
        self.calls: list[Iterator[object]] = []

    def intercept_unary_stream(
        self,
        continuation: Callable[[grpc.ClientCallDetails, object], Iterator[object]],
        client_call_details: grpc.ClientCallDetails,
        request: object,
    ) -> Iterator[object]:
        stream_call = continuation(client_call_details, request)
        self.calls.append(stream_call)
        if len(self.calls) == 1:
            next(stream_call)
            raise self._error
        yield from stream_call


@pytest.mark.parametrize(
    'error', [RuntimeError('the reader failed'), ValueError('the reader failed')], ids=type
)
def test_stream_whose_reader_fails_is_closed_and_the_worker_reconnects(error: Exception) -> None:
    """Only a shutdown ends the run loop. Anything else would leave the worker running without
    getting work, with nothing to say so."""
    interceptor = _FirstStreamFails(error)

    with _sidecar('activity', [], [interceptor]) as sidecar:
        assert sidecar.done.wait(10), 'the worker did not reconnect'

        assert sidecar.streams_opened == 2
        assert _wait_until(lambda: sidecar.streams_closed == 1), 'the failed stream is open'


def test_dropped_stream_that_already_ended_keeps_its_channel() -> None:
    stream = _UncancellableStream()
    worker, channel = _worker_on_stream(stream)
    worker._stream_finished = stream

    with patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel') as get_channel:
        worker._drop_stream(stream, 5)

    get_channel.assert_not_called()
    channel.close.assert_not_called()


def test_workflow_turn_report_without_a_completion_token_is_not_retried() -> None:
    """A sidecar that sends no token matches a turn report by instance only, so a retried
    report could be taken for the next turn. The stream is closed at once instead."""
    report_errors = [grpc.StatusCode.UNAVAILABLE]

    with _sidecar('workflow', report_errors, completion_token='') as sidecar:
        assert sidecar.done.wait(10)

        assert _wait_until(lambda: sidecar.streams_closed == 1)
        assert sidecar.streams_opened == 2
        assert len(sidecar.reports) == 2


def test_activity_report_without_a_completion_token_is_not_retried() -> None:
    """A sidecar that sends no token matches an activity report by instance and task ID
    only, so a late retry could complete the same task ID of the next generation."""
    report_errors = [grpc.StatusCode.UNAVAILABLE]

    with _sidecar('activity', report_errors, completion_token='') as sidecar:
        assert sidecar.done.wait(10)

        assert _wait_until(lambda: sidecar.streams_closed == 1)
        assert sidecar.streams_opened == 2
        assert len(sidecar.reports) == 2


def test_activity_report_with_a_completion_token_is_retried() -> None:
    report_errors = [grpc.StatusCode.UNAVAILABLE] * _FAILED_ATTEMPTS

    with _sidecar('activity', report_errors, completion_token='token') as sidecar:
        assert sidecar.done.wait(10)
        time.sleep(_QUIET_PERIOD)

        assert len(sidecar.reports) == _FAILED_ATTEMPTS + 1
        assert sidecar.streams_opened == 1


def test_failure_report_for_an_activity_without_a_token_is_not_retried() -> None:
    rejected = [grpc.StatusCode.INVALID_ARGUMENT]
    report_errors = rejected + [grpc.StatusCode.UNAVAILABLE]

    with _sidecar('activity', report_errors, completion_token='') as sidecar:
        assert sidecar.done.wait(10)

        assert sidecar.streams_opened == 2
        assert len(sidecar.reports) == 3


def test_workflow_turn_report_answered_aborted_is_left_to_the_sidecar() -> None:
    """The sidecar dispatches that turn again itself."""
    with _sidecar('workflow', [grpc.StatusCode.ABORTED]) as sidecar:
        assert _wait_until(lambda: len(sidecar.reports) == 1)
        time.sleep(_QUIET_PERIOD)

        assert len(sidecar.reports) == 1
        assert sidecar.streams_opened == 1
        assert sidecar.streams_closed == 0


def test_activity_report_answered_aborted_is_retried() -> None:
    report_errors = [grpc.StatusCode.ABORTED] * _FAILED_ATTEMPTS

    with _sidecar('activity', report_errors) as sidecar:
        assert sidecar.done.wait(10)

        assert len(sidecar.reports) == _FAILED_ATTEMPTS + 1


def test_failure_report_for_a_workflow_turn_without_a_token_is_not_retried() -> None:
    rejected = [grpc.StatusCode.INVALID_ARGUMENT]
    report_errors = rejected + [grpc.StatusCode.UNAVAILABLE]

    with _sidecar('workflow', report_errors, completion_token='') as sidecar:
        assert sidecar.done.wait(10)

        assert sidecar.streams_opened == 2
        assert len(sidecar.reports) == 3


class _RedispatchingSidecar(_Sidecar):
    """Answers the first turn report ABORTED, then sends the turn again with a new token.

    As daprd does: on the stream that is open, without the stream having closed.
    """

    def __init__(self, work_item: pb.WorkItem) -> None:
        super().__init__(work_item, [grpc.StatusCode.ABORTED], 'turn aborted')
        self._aborted = threading.Event()

    def GetWorkItems(  # noqa: N802
        self, request: pb.GetWorkItemsRequest, context: grpc.ServicerContext
    ) -> Iterator[pb.WorkItem]:
        self.streams_opened += 1
        yield self._work_item
        while context.is_active() and not self._aborted.wait(0.01):
            pass
        work_item_again = pb.WorkItem()
        work_item_again.CopyFrom(self._work_item)
        work_item_again.completionToken = 'token-2'
        yield work_item_again
        while context.is_active():
            time.sleep(0.01)

    def _receive(self, report: Report, context: grpc.ServicerContext) -> None:
        try:
            super()._receive(report, context)
        finally:
            self._aborted.set()


def test_turn_sent_again_after_an_aborted_report_runs_cleanly_with_its_own_token() -> None:
    """The worker keeps nothing of the first dispatch that the second could trip on."""
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=8))
    port = server.add_insecure_port('127.0.0.1:0')
    worker = TaskHubGrpcWorker(host_address=f'127.0.0.1:{port}', keepalive_interval=0)
    runs = 0

    def workflow(_ctx: object, _input: object) -> str:
        nonlocal runs
        runs += 1
        return f'run {runs}'

    name = worker.add_orchestrator(workflow)
    started = ph.new_execution_started_event(name, 'instance')
    workflow_request = pb.WorkflowRequest(instanceId='instance', newEvents=[started])
    work_item = pb.WorkItem(workflowRequest=workflow_request, completionToken='token-1')
    sidecar = _RedispatchingSidecar(work_item)
    stubs.add_TaskHubSidecarServiceServicer_to_server(sidecar, server)
    server.start()
    worker.start()
    try:
        assert sidecar.done.wait(10)
        time.sleep(_QUIET_PERIOD)
    finally:
        worker.stop()
        server.stop(0)

    assert [report.completionToken for report in sidecar.reports] == ['token-1', 'token-2']
    assert runs == 2
    result = sidecar.accepted[0].actions[0].completeWorkflow.result.value
    assert result == '"run 2"'
    assert sidecar.streams_opened == 1


class _RestartingSidecar(_Sidecar):
    """Fails every report for the first stream's work item, and ends that stream after
    ``failed_reports`` of them, as a sidecar that restarts does.

    The work item is sent again on the next stream, with a token of its own, and its report
    is accepted. ``late_reports`` counts the reports for the first stream's work item that
    arrive after that stream has ended.
    """

    def __init__(self, work_item: pb.WorkItem, failed_reports: int) -> None:
        super().__init__(work_item, [], 'restarting')
        self._failed_reports = failed_reports
        self._first_stream_ending = threading.Event()
        self.first_stream_ended = threading.Event()
        self.late_reports = 0

    def GetWorkItems(  # noqa: N802
        self, request: pb.GetWorkItemsRequest, context: grpc.ServicerContext
    ) -> Iterator[pb.WorkItem]:
        with self._lock:
            self.streams_opened += 1
            stream_number = self.streams_opened
        work_item = pb.WorkItem()
        work_item.CopyFrom(self._work_item)
        work_item.completionToken = f'token-{stream_number}'
        yield work_item
        if stream_number == 1:
            self._first_stream_ending.wait(10)
            self.first_stream_ended.set()
            return
        while context.is_active():
            time.sleep(0.01)

    def _receive(self, report: Report, context: grpc.ServicerContext) -> None:
        first_stream = report.completionToken == 'token-1'
        with self._lock:
            self.reports.append(report)
            if first_stream and self.first_stream_ended.is_set():
                self.late_reports += 1
            if first_stream and len(self.reports) >= self._failed_reports:
                self._first_stream_ending.set()
        if first_stream:
            context.abort(grpc.StatusCode.UNAVAILABLE, 'restarting')
        self.accepted.append(report)
        self.done.set()


@pytest.mark.parametrize('kind', ['activity', 'workflow'])
def test_report_retries_stop_once_the_stream_ends_with_a_sidecar_restart(kind: str) -> None:
    """The sidecar runs the work of the ended stream again, so the old report is left to it."""
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=8))
    port = server.add_insecure_port('127.0.0.1:0')
    worker = TaskHubGrpcWorker(host_address=f'127.0.0.1:{port}', keepalive_interval=0)
    sidecar = _RestartingSidecar(_work_item(worker, kind, 'token'), failed_reports=3)
    stubs.add_TaskHubSidecarServiceServicer_to_server(sidecar, server)
    server.start()
    with (
        patch('dapr.ext.workflow._durabletask.worker._REPORT_RETRY_DELAY', 0.05),
        patch('dapr.ext.workflow._durabletask.worker._REPORT_RETRY_DELAY_MAX', 0.1),
        patch('dapr.ext.workflow._durabletask.worker._REPORT_RETRY_BUDGET', _RETRY_BUDGET),
    ):
        worker.start()
        try:
            assert sidecar.done.wait(10), f'no result accepted after {len(sidecar.reports)} reports'
            time.sleep(_QUIET_PERIOD)
        finally:
            worker.stop()
            server.stop(0)

    # One attempt can be on its way while the worker learns that the stream has ended.
    assert sidecar.late_reports <= 1
    assert [report.completionToken for report in sidecar.accepted] == ['token-2']
    assert sidecar.streams_opened == 2


def test_stopping_worker_does_not_cancel_its_stream_on_a_teardown() -> None:
    """stop() still delivers results, which the sidecar refuses once the stream has ended."""
    worker = TaskHubGrpcWorker()
    stream = MagicMock()
    worker._response_stream = stream
    worker._shutdown.set()

    worker._make_stream_teardown(stream)()

    stream.cancel.assert_not_called()
    assert worker._take_reconnect_delay() == 0


def test_teardown_whose_cancel_fails_delays_the_reconnect_once() -> None:
    stream = MagicMock()
    stream.cancel.side_effect = RuntimeError('cancel failed')
    worker, _channel = _worker_on_stream(stream)

    with patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel'):
        worker._make_stream_teardown(stream)()

    assert 0 < worker._take_reconnect_delay() <= 1.25
    assert worker._teardowns_in_a_row == 1


def test_reader_does_not_start_a_stream_once_the_channel_is_closing() -> None:
    """A stream without cancel() starts its call at the first read, which crashes the
    process on a closed channel."""
    stream = _UncancellableStream()
    worker, _channel = _worker_on_stream(stream)

    worker._close_channel()

    assert not worker._begin_stream_read(stream)


def test_reader_reads_a_stream_while_the_channel_is_open() -> None:
    stream = _UncancellableStream()
    worker, _channel = _worker_on_stream(stream)

    assert worker._begin_stream_read(stream)


@pytest.mark.parametrize('stream_kind', ['with cancel()', 'generator'])
def test_channel_close_does_not_wait_for_a_stream_in_its_first_read(stream_kind: str) -> None:
    """The first read returns only with the first work item, which may never come. A generator
    stream that starts its call after the close fails without a crash, as its method is not
    registered."""
    stream = MagicMock() if stream_kind == 'with cancel()' else _UncancellableStream()
    worker, channel = _worker_on_stream(stream)
    assert worker._begin_stream_read(stream)

    closer = threading.Thread(target=worker._close_channel)
    closer.start()
    closer.join(2)

    assert not closer.is_alive()
    channel.close.assert_called_once()


_STREAM_ON_A_CLOSED_CHANNEL_SCRIPT = """
import grpc

import dapr.ext.workflow._durabletask.internal.protos as pb
from dapr.ext.workflow._durabletask.worker import TaskHubGrpcWorker


class WrapsStreamsInAGenerator(grpc.UnaryStreamClientInterceptor):
    def intercept_unary_stream(self, continuation, client_call_details, request):
        def lazy():
            yield from continuation(client_call_details, request)

        return lazy()


worker = TaskHubGrpcWorker(host_address='localhost:1', interceptors=[WrapsStreamsInAGenerator()])
worker._open_channel()
stream = worker._stub.GetWorkItems(pb.GetWorkItemsRequest())
worker._close_channel()
try:
    next(stream)
except ValueError as error:
    print(f'refused: {error}')
"""


def test_work_item_stream_that_starts_its_call_on_a_closed_channel_fails_without_a_crash() -> None:
    """Through an interceptor that wraps it in a generator, the stream starts its call at the
    reader's first read, which nothing keeps from coming after the channel was closed. grpcio
    crashes the process on a method registered on a closed channel, so the stream's is not."""
    result = subprocess.run(
        [sys.executable, '-c', _STREAM_ON_A_CLOSED_CHANNEL_SCRIPT],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, f'exit code {result.returncode}: {result.stderr}'
    assert 'refused: Cannot invoke RPC' in result.stdout


@pytest.mark.parametrize('round_number', range(5))
def test_worker_with_a_lazy_stream_stops_right_after_it_starts(round_number: int) -> None:
    interceptors = [_StreamWrappingInterceptor()]

    with _sidecar('activity', [], interceptors) as sidecar:
        pass

    assert sidecar.streams_opened <= 1


def test_reader_does_not_start_a_stream_that_is_no_longer_the_workers() -> None:
    """Its channel may be closed already, and a call started on it crashes the process."""
    stream = _UncancellableStream()
    worker, _channel = _worker_on_stream(stream)
    worker._response_stream = _UncancellableStream()

    assert not worker._begin_stream_read(stream)


def test_reader_does_not_start_a_stream_whose_channel_was_replaced() -> None:
    stream = _UncancellableStream()
    worker, _channel = _worker_on_stream(stream)
    with patch('dapr.ext.workflow._durabletask.worker.shared.get_grpc_channel'):
        worker._make_stream_teardown(stream)()

    assert not worker._begin_stream_read(stream)
