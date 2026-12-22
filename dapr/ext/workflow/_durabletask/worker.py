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

import asyncio
import contextlib
import functools
import heapq
import inspect
import itertools
import logging
import os
import random
import re
import threading
import time
import uuid
import warnings
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import Event, Thread
from types import GeneratorType
from typing import Any, Callable, Generator, Iterator, Optional, Sequence, TypeVar, Union

import grpc
from google.protobuf import empty_pb2, timestamp_pb2

import dapr.ext.workflow._durabletask.internal.helpers as ph
import dapr.ext.workflow._durabletask.internal.orchestrator_service_pb2_grpc as stubs
import dapr.ext.workflow._durabletask.internal.protos as pb
import dapr.ext.workflow._durabletask.internal.shared as shared
from dapr.ext.workflow._durabletask import deterministic, task
from dapr.ext.workflow._durabletask.internal.grpc_interceptor import DefaultClientInterceptorImpl
from dapr.ext.workflow._durabletask.internal.shared import is_async_callable
from dapr.ext.workflow.propagation import PropagatedHistory, PropagationScope

TInput = TypeVar('TInput')
TOutput = TypeVar('TOutput')

# If `opentelemetry-sdk` is available, enable the tracer
try:
    from opentelemetry import trace
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    otel_propagator = TraceContextTextMapPropagator()
    otel_tracer = trace.get_tracer(__name__)
except ImportError:
    otel_tracer = None


class VersionNotRegisteredException(Exception):
    pass


def _log_all_threads(logger: logging.Logger, context: str = ''):
    """Helper function to log all currently active threads for debugging."""
    active_threads = threading.enumerate()
    thread_info = []
    for t in active_threads:
        thread_info.append(
            f"name='{t.name}', id={t.ident}, daemon={t.daemon}, alive={t.is_alive()}"
        )
    logger.debug(
        f'[THREAD_TRACE] {context} Active threads ({len(active_threads)}): {", ".join(thread_info)}'
    )


class ConcurrencyOptions:
    """Concurrency limits for the worker.

    ``maximum_thread_pool_workers`` sizes the pool used to run sync activities and to
    deliver async-activity responses to the sidecar. Orchestrator work items run on a
    second pool of the same size, and retries of result reports that failed on a third.
    """

    def __init__(
        self,
        maximum_concurrent_activity_work_items: Optional[int] = None,
        maximum_concurrent_orchestration_work_items: Optional[int] = None,
        maximum_thread_pool_workers: Optional[int] = None,
    ):
        """Initialize concurrency options.

        Args:
            maximum_concurrent_activity_work_items: Cap on concurrent activity work items.
                Defaults to ``100 * cpu_count``.
            maximum_concurrent_orchestration_work_items: Cap on concurrent orchestration work
                items. Defaults to ``100 * cpu_count``.
            maximum_thread_pool_workers: Size of each of the worker's three thread pools.
                Sync activities and async-activity gRPC response sends share one, orchestrator
                work items run on the second, and retries of result reports that failed on
                the third, so a worker can start up to three times this many threads.
                Defaults to ``cpu_count + 4``.
        """
        processor_count = os.cpu_count() or 1
        default_concurrency = 100 * processor_count
        # see https://docs.python.org/3/library/concurrent.futures.html
        default_max_workers = processor_count + 4

        self.maximum_concurrent_activity_work_items = (
            maximum_concurrent_activity_work_items
            if maximum_concurrent_activity_work_items is not None
            else default_concurrency
        )

        self.maximum_concurrent_orchestration_work_items = (
            maximum_concurrent_orchestration_work_items
            if maximum_concurrent_orchestration_work_items is not None
            else default_concurrency
        )

        self.maximum_thread_pool_workers = (
            maximum_thread_pool_workers
            if maximum_thread_pool_workers is not None
            else default_max_workers
        )


class _Registry:
    orchestrators: dict[str, task.Orchestrator]
    versioned_orchestrators: dict[str, dict[str, task.Orchestrator]]
    latest_versioned_orchestrators_version_name: dict[str, str]
    activities: dict[str, task.Activity]

    def __init__(self):
        self.orchestrators = {}
        self.versioned_orchestrators = {}
        self.latest_versioned_orchestrators_version_name = {}
        self.activities = {}

    def add_orchestrator(
        self, fn: task.Orchestrator, version_name: Optional[str] = None, is_latest: bool = False
    ) -> str:
        if fn is None:
            raise ValueError('An orchestrator function argument is required.')

        name = task.get_name(fn)
        self.add_named_orchestrator(name, fn, version_name, is_latest)
        return name

    def add_named_orchestrator(
        self,
        name: str,
        fn: task.Orchestrator,
        version_name: Optional[str] = None,
        is_latest: bool = False,
    ) -> None:
        if not name:
            raise ValueError('A non-empty orchestrator name is required.')

        if version_name is None:
            if name in self.orchestrators:
                raise ValueError(f"A '{name}' orchestrator already exists.")
            self.orchestrators[name] = fn
        else:
            if name not in self.versioned_orchestrators:
                self.versioned_orchestrators[name] = {}
            if version_name in self.versioned_orchestrators[name]:
                raise ValueError(
                    f"The version '{version_name}' of '{name}' orchestrator already exists."
                )
            self.versioned_orchestrators[name][version_name] = fn
            if is_latest:
                self.latest_versioned_orchestrators_version_name[name] = version_name

    def get_orchestrator(
        self, name: str, version_name: Optional[str] = None
    ) -> Optional[tuple[task.Orchestrator, str]]:
        if name in self.orchestrators:
            return self.orchestrators.get(name), None

        if name in self.versioned_orchestrators:
            if version_name:
                version_to_use = version_name
            elif name in self.latest_versioned_orchestrators_version_name:
                version_to_use = self.latest_versioned_orchestrators_version_name[name]
            else:
                return None, None

            if version_to_use not in self.versioned_orchestrators[name]:
                raise VersionNotRegisteredException
            return self.versioned_orchestrators[name].get(version_to_use), version_to_use

        return None, None

    def add_activity(self, fn: task.Activity) -> str:
        if fn is None:
            raise ValueError('An activity function argument is required.')

        name = task.get_name(fn)
        self.add_named_activity(name, fn)
        return name

    def add_named_activity(self, name: str, fn: task.Activity) -> None:
        if not name:
            raise ValueError('A non-empty activity name is required.')
        if name in self.activities:
            raise ValueError(f"A '{name}' activity already exists.")

        self.activities[name] = fn

    def get_activity(self, name: str) -> Optional[task.Activity]:
        return self.activities.get(name)


class OrchestratorNotRegisteredError(ValueError):
    """Raised when attempting to start an orchestration that is not registered"""

    pass


class ActivityNotRegisteredError(ValueError):
    """Raised when attempting to call an activity that is not registered"""

    pass


class _UnreportableResult(Exception):
    """A result the sidecar will never accept, so a failure is reported in its place.

    The name of the subclass is the error type of that failure.
    """


class _ReportRetryUnavailable(Exception):
    """Thrown into a report at a retry delay that cannot be waited out, so the report ends."""


class ReportRejected(_UnreportableResult):
    """The sidecar refused a result as invalid, so sending it again cannot succeed."""

    def __init__(self, what: str, code: grpc.StatusCode, details: str) -> None:
        super().__init__(f'The sidecar rejected {what} ({code.name}): {details}')
        self.code = code


class ResultTooLarge(_UnreportableResult):
    """A result is larger than the gRPC message size limit, so it can never be reported."""

    def __init__(self, what: str, details: str) -> None:
        sizes = _MESSAGE_SIZES_PATTERN.search(details)
        self.size = int(sizes.group(1)) if sizes else None
        self.limit = int(sizes.group(2)) if sizes else None
        reason = details
        if sizes:
            reason = (
                f'it is {self.size} bytes and the gRPC message size limit is {self.limit} bytes'
            )
        super().__init__(f'{what} is too large to report: {reason}')


# How gRPC words a message over the size limit, sent or received, compressed or not. The sizes
# follow in most of its wordings, as "(size vs. limit)".
_MESSAGE_TOO_LARGE_TEXT = 'larger than max'
_MESSAGE_SIZES_PATTERN = re.compile(r'\((\d+) vs\. (\d+)\)')


def _rpc_status(rpc_error: grpc.RpcError) -> tuple[grpc.StatusCode | None, str]:
    """Returns the status code and details of ``rpc_error``.

    Gotcha: grpc.RpcError itself has neither. Only the errors of real calls do, and an
    interceptor can raise a bare one.
    """
    code = getattr(rpc_error, 'code', None)
    details = getattr(rpc_error, 'details', None)
    code_value = code() if callable(code) else None
    details_value = details() if callable(details) else None
    return code_value, details_value or str(rpc_error)


def _is_message_too_large(code: grpc.StatusCode | None, details: str) -> bool:
    """Whether gRPC refused a message for its size.

    Any other RESOURCE_EXHAUSTED, such as a sidecar that is out of quota or memory, is not
    about the result and can pass.
    """
    return code == grpc.StatusCode.RESOURCE_EXHAUSTED and _MESSAGE_TOO_LARGE_TEXT in details


# TODO: refactor this to closely match durabletask-go/client/worker_grpc.go instead of this.
_DEFAULT_HISTORY_CACHE_TTL = 3600.0
_DEFAULT_HISTORY_CACHE_MAX_INSTANCES = 100_000
_HISTORY_CACHE_SWEEP_INTERVAL = 60.0
# Deadline for the Hello that checks a new connection. Without one, a connection left half-open
# by a network change or a host sleep can block the Hello, and with it every reconnect, forever.
# Longer than the keepalive's, since it covers the TCP and TLS handshakes too. The Hello waits for
# the channel to be ready, so a sidecar that comes back is seen as soon as gRPC reconnects to it,
# rather than after the run loop's own retry delay on top of gRPC's reconnect backoff.
_CONNECT_HELLO_TIMEOUT = 30.0
# The connect Hello waits for the channel in steps this long. Each step is a call in flight, which
# stop() waits for before it closes the channel, so this bounds how long an outage holds stop().
_CONNECT_HELLO_STEP_TIMEOUT = 1.0
# Deadline for each call that sends a result or fetches history; a result send that is retried
# gets at most what is left of _REPORT_RETRY_BUDGET. These calls wait for the channel
# to be ready, so a result that is ready while the worker reconnects goes out once it is back.
# stop() closes the channel only once no call is in flight, so this also bounds stop().
_RESULT_SEND_TIMEOUT = 30.0
# gRPC's own reconnect backoff grows to 120s by default, which would leave a worker idle for up to
# two minutes after a long sidecar outage. Capped to match the run loop's own retry delay.
_MAX_RECONNECT_BACKOFF_MS = 15_000
# How long stop() keeps the channel open for results that are still being sent or that become
# ready while it stops, before it closes the channel.
_STOP_DRAIN_TIMEOUT = 5.0
# A result that could not be reported is sent again, after a delay that starts at the first
# delay and doubles up to the maximum, with jitter, for as long as the budget lasts since the
# first attempt started. Each attempt's deadline is cut to what is left of the budget, and an
# attempt that would have less than the minimum is not made. The retries ride out a sidecar that
# restarts or a load balancer that fails over, which take seconds, and the jitter keeps the many
# reports that fail at the same moment from retrying in step. Once the budget is spent, the
# worker closes the work-item stream the work arrived on, so the sidecar runs the work again
# instead of waiting for a result that only this worker has. That reruns every work item in
# flight on the stream, side effects included, so the budget is generous.
_REPORT_RETRY_DELAY = 0.5
_REPORT_RETRY_DELAY_MAX = 5.0
_REPORT_RETRY_JITTER = 0.25
_REPORT_RETRY_BUDGET = 60.0
_REPORT_ATTEMPT_MIN_TIMEOUT = 0.5
# After a stream is torn down, the worker waits before it reconnects: this long the first time
# and twice as long each time after, up to the maximum, with jitter. A sidecar that refuses the
# same result every time would otherwise make the worker run that work again in a hot loop.
# A stream that stayed open for the reset time starts the delay over.
_TEARDOWN_RECONNECT_DELAY = 1.0
_TEARDOWN_RECONNECT_DELAY_MAX = 30.0
_TEARDOWN_RECONNECT_DELAY_RESET_AFTER = 60.0
_TEARDOWN_RECONNECT_JITTER = 0.25
# A stream that ends by itself before it has lived this long delays the next reconnect in the
# same way, so a sidecar that ends every stream at once (one that is not ready for work yet)
# does not make the worker reconnect in a hot loop.
_SHORT_LIVED_STREAM = 10.0
# The task or the instance is gone, so no sidecar waits for this report: it is dropped.
_GONE_REPORT_ERRORS = frozenset({grpc.StatusCode.NOT_FOUND, grpc.StatusCode.ALREADY_EXISTS})
# The result itself is bad, so the work is reported as failed with this error in its place.
_REJECTED_REPORT_ERRORS = frozenset(
    {grpc.StatusCode.INVALID_ARGUMENT, grpc.StatusCode.OUT_OF_RANGE}
)
# How long stop() waits for the report retry timer to hand over the retries that still wait.
_REPORT_RETRY_TIMER_STOP_TIMEOUT = 5.0
# How long the idle retry timer sleeps before it looks at its queue again without a notify.
_REPORT_RETRY_TIMER_IDLE_WAIT = 60.0

# A result report run one attempt at a time: it yields each delay to wait before its next
# attempt, so that the wait can happen off the thread that made the attempt.
_ReportSteps = Generator[float, None, None]


class _UnregisteredStreamsChannel(grpc.Channel):
    """Hands out server-streaming methods without registering them with the channel.

    Gotcha: through an interceptor, grpcio registers a method with the native channel when the
    call starts, and registering it on a closed channel crashes the process with SIGSEGV. A
    call that is not registered fails there with ``ValueError`` instead. The work-item stream is
    the one call the worker does not start while it holds the channel (``_sidecar_stub``):
    through an interceptor that wraps it in a generator, such as the OpenTelemetry gRPC
    instrumentation, its call starts at the reader's first read, which nothing keeps from
    coming after the channel was closed. Every other call is passed through as it is.
    """

    def __init__(self, channel: grpc.Channel) -> None:
        self._channel = channel

    def unary_stream(
        self,
        method: str,
        request_serializer: Optional[Callable[[Any], bytes]] = None,
        response_deserializer: Optional[Callable[[bytes], Any]] = None,
        _registered_method: bool = False,
    ) -> grpc.UnaryStreamMultiCallable:
        return self._channel.unary_stream(
            method,
            request_serializer=request_serializer,
            response_deserializer=response_deserializer,
        )

    def unary_unary(self, *args: Any, **kwargs: Any) -> grpc.UnaryUnaryMultiCallable:
        return self._channel.unary_unary(*args, **kwargs)

    def stream_unary(self, *args: Any, **kwargs: Any) -> grpc.StreamUnaryMultiCallable:
        return self._channel.stream_unary(*args, **kwargs)

    def stream_stream(self, *args: Any, **kwargs: Any) -> grpc.StreamStreamMultiCallable:
        return self._channel.stream_stream(*args, **kwargs)

    def subscribe(
        self, callback: Callable[[grpc.ChannelConnectivity], None], try_to_connect: bool = False
    ) -> None:
        self._channel.subscribe(callback, try_to_connect=try_to_connect)

    def unsubscribe(self, callback: Callable[[grpc.ChannelConnectivity], None]) -> None:
        self._channel.unsubscribe(callback)

    def close(self) -> None:
        self._channel.close()

    def __enter__(self) -> '_UnregisteredStreamsChannel':
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


class _ReportRetryScheduler:
    """Runs report retries once their delay has passed, without a thread waiting for each.

    One timer thread waits for the retry that is due next, and the retries run on a pool of
    their own. A report that keeps failing then holds no thread of the work pools while it
    waits, and only holds a thread of this pool while an attempt is in flight.
    """

    def __init__(
        self, max_workers: int, logger: logging.Logger, worker_stopped: Callable[[], bool]
    ) -> None:
        self._max_workers = max_workers
        self._logger = logger
        self._worker_stopped = worker_stopped
        self._condition = threading.Condition()
        self._due: list[tuple[float, int, Callable[[], None]]] = []
        self._sequence = itertools.count()
        self._timer: Thread | None = None
        self._pool: ThreadPoolExecutor | None = None
        self._stopping = False

    def call_later(self, delay: float, retry: Callable[[], None]) -> bool:
        """Runs ``retry`` on the retry pool once ``delay`` seconds have passed.

        While the scheduler stops, or once the worker has stopped, ``retry`` runs at once on
        the calling thread instead, and gives up.

        Returns:
            False when the timer thread could not start, and ``retry`` will not run.
        """
        with self._condition:
            # Gotcha: checked under the lock, which stop() takes only after the worker's stop
            # began, so a retry either is in the queue that stop() runs, or sees the stop here.
            if not self._stopping and not self._worker_stopped():
                if not self._start_timer():
                    return False
                due_at = time.monotonic() + delay
                heapq.heappush(self._due, (due_at, next(self._sequence), retry))
                self._condition.notify()
                return True
        self._run(retry)
        return True

    def stop(self) -> None:
        """Runs every retry that still waits at once, so that each sees the worker stop.

        Waits for the retries that run to finish. The scheduler starts again on the next
        ``call_later``.
        """
        with self._condition:
            self._stopping = True
            timer = self._timer
            pool = self._pool
            self._condition.notify()
        if timer is not None:
            timer.join(_REPORT_RETRY_TIMER_STOP_TIMEOUT)
            if timer.is_alive():
                self._logger.warning('The report retry timer did not stop in time')
        if pool is not None:
            pool.shutdown(wait=True)
        with self._condition:
            self._timer = None
            self._pool = None
            self._stopping = False

    def _start_timer(self) -> bool:
        """Starts the timer thread and the retry pool, if they do not run yet.

        Returns:
            Whether the timer runs. It does not when its thread could not start, as at the
            process's thread limit; the next retry tries again.
        """
        if self._timer is not None:
            return True
        pool = ThreadPoolExecutor(
            max_workers=self._max_workers, thread_name_prefix='DurableTask-ReportRetry'
        )
        timer = Thread(
            target=self._run_timer,
            args=(pool,),
            name='DurableTask-ReportRetryTimer',
            daemon=True,
        )
        try:
            timer.start()
        except RuntimeError as start_error:
            pool.shutdown(wait=False)
            self._logger.error(f'Could not start the report retry timer: {start_error}')
            return False
        # Gotcha: set only once the thread runs. stop() joins it, and no later retry starts a
        # timer while one is set.
        self._pool = pool
        self._timer = timer
        return True

    def _run_timer(self, pool: ThreadPoolExecutor) -> None:
        while True:
            with self._condition:
                retry = self._wait_for_due()
            if retry is None:
                return
            retry_once = _RunOnce(retry)
            try:
                pool.submit(self._run, retry_once)
            except RuntimeError:
                # stop() gave up waiting for this timer and shut its pool down, or the pool
                # could not start a thread, which leaves the retry in its queue as well.
                self._run(retry_once)

    def _wait_for_due(self) -> Callable[[], None] | None:
        """Waits for the next retry that is due, or for any retry once stopping.

        Returns:
            The retry, or None once the scheduler stops and no retry is left.
        """
        while True:
            if not self._due:
                if self._stopping:
                    return None
                self._condition.wait(_REPORT_RETRY_TIMER_IDLE_WAIT)
                continue
            wait = self._due[0][0] - time.monotonic()
            if wait <= 0 or self._stopping:
                return heapq.heappop(self._due)[2]
            self._condition.wait(wait)

    def _run(self, retry: Callable[[], None]) -> None:
        try:
            retry()
        except Exception as retry_error:
            self._logger.exception(f'A report retry failed: {retry_error}')


class _RunOnce:
    """Runs a retry on its first call only, for a retry that two threads may both hold."""

    def __init__(self, retry: Callable[[], None]) -> None:
        self._retry = retry
        self._claimed = threading.Lock()

    def __call__(self) -> None:
        if not self._claimed.acquire(blocking=False):
            return
        self._retry()


@dataclass
class _RetiredChannel:
    """A channel the worker replaced, kept open until the calls in flight on it finish."""

    channel: grpc.Channel
    stub: stubs.TaskHubSidecarServiceStub
    calls_in_flight: int


class _StreamTeardown:
    """Ends the work-item stream a work item arrived on, forcing a reconnect.

    Bound to the stream a work item arrived on, so a late failure from a superseded
    connection is a no-op instead of killing the current one. Cancelling (rather than
    invalidating the connection, which mutates listener-loop-local state) is safe from
    a worker thread: the reader thread observes CANCELLED and the existing reconnect
    path runs, history-cache reset included. Cancelling an already-dead stream is
    expected and must not propagate.

    Gotcha: through an interceptor that wraps the stream, such as the OpenTelemetry gRPC
    instrumentation, the stream is a plain generator with no cancel(). It is then ended
    by replacing the channel it runs on.
    """

    def __init__(self, worker: 'TaskHubGrpcWorker', stream: object) -> None:
        self._worker = worker
        self._stream = stream
        self._opened_at = worker._report_clock()
        # The run loop resets the history cache when the stream ends, for the next stream.
        self.history_cache_generation = worker._history_cache.generation()
        self._work_cancelled = False
        self._finished = False
        self._finished_before_stop = False
        self._activity_tasks: set[asyncio.Task] = set()
        self._activity_tasks_cancelled_on_stop: set[asyncio.Task] = set()

    def stream_ended(self) -> bool:
        """Whether the stream ended, was torn down or is no longer the worker's stream.

        The sidecar runs the work it sent on a stream again once that stream ends.
        """
        torn_down = self._worker._stream_torn_down is self._stream
        superseded = self._worker._response_stream is not self._stream
        return torn_down or superseded or self._finished or self._work_cancelled

    def ended_before_stop(self) -> bool:
        """Whether the stream ended other than by stop(): torn down, dropped, or by the sidecar.

        stop() ends the stream only by closing the channel, once the results still being sent
        are out, so the sidecar still waits for those. The work of a stream that ended in any
        other way, before or while the worker stops, runs again instead.
        """
        torn_down = self._worker._stream_torn_down is self._stream
        return torn_down or self._finished_before_stop or self._work_cancelled

    def mark_finished(self) -> None:
        """Records that the reader saw the stream end, before the run loop gets to it."""
        self._finished = True
        # stop() stops handing out the stub before it closes the channel, so a stream that ends
        # while the stub is still handed out was not ended by stop().
        if self._worker._stub is not None:
            self._finished_before_stop = True
        self._worker._stream_finished = self._stream

    @contextlib.contextmanager
    def cancels_current_task(self) -> Iterator[None]:
        """Has ``cancel_work`` and ``cancel_activities_on_stop`` cancel the task of the block.

        For the run of an async activity, on the worker's event loop.
        """
        activity_task = asyncio.current_task()
        if activity_task is None:
            yield
            return
        self._activity_tasks.add(activity_task)
        try:
            yield
        finally:
            self._activity_tasks.discard(activity_task)

    def cancel_work(self) -> None:
        """Stops the work that arrived on the stream, once the stream has ended.

        The sidecar runs that work again, so going on with it here would run it twice at
        once. Work that has not started is skipped, and an async activity that runs is
        cancelled. Called on the worker's event loop.

        Gotcha: a sync activity or a workflow turn that already runs is in a thread, which
        Python cannot stop. It runs to its end, and its result is sent only when its work item
        carried a completion token.
        """
        self._work_cancelled = True
        activity_tasks = list(self._activity_tasks)
        for activity_task in activity_tasks:
            activity_task.cancel()
        if activity_tasks:
            self._worker._logger.warning(
                f'Cancelled {len(activity_tasks)} async activities whose work-item stream '
                'closed: the sidecar will re-dispatch them.'
            )

    def cancel_activities_on_stop(self) -> None:
        """Cancels the async activities that run, as the worker stops.

        Unlike ``cancel_work``, the results of other work in flight still go out while stop()
        drains the channel. Called on the worker's event loop.
        """
        activity_tasks = list(self._activity_tasks)
        self._activity_tasks_cancelled_on_stop.update(activity_tasks)
        for activity_task in activity_tasks:
            activity_task.cancel()

    def current_activity_cancelled(self) -> bool:
        """Whether the worker cancelled the async activity of the current task.

        It did when the stream closed (``cancel_work``), or when the worker stopped while the
        activity ran (``cancel_activities_on_stop``). The sidecar runs the activity again.
        """
        activity_task = asyncio.current_task()
        cancelled_on_stop = activity_task in self._activity_tasks_cancelled_on_stop
        return self._work_cancelled or cancelled_on_stop

    def __call__(self, report_first_sent_at: float | None = None) -> None:
        """Ends the stream.

        Args:
            report_first_sent_at: When the report that could not be delivered was first sent,
                on the worker's report clock. The stream counts as working only until then.
        """
        worker = self._worker
        # stop() ends the stream itself, once the results still being sent are out.
        if worker._shutdown.is_set():
            return
        try:
            # Gotcha: a stream ended for a report that kept failing stayed open for the whole
            # retry budget, a minute or more. Counted to the end, every such stream would
            # look long-lived and start the reconnect delay over, so it would never grow.
            ended_at = worker._report_clock()
            worked_until = ended_at if report_first_sent_at is None else report_first_sent_at
            stream_age = min(ended_at, worked_until) - self._opened_at
            cancel = getattr(self._stream, 'cancel', None)
            if cancel is None:
                worker._replace_channel(self._stream, stream_age)
                return
            # Gotcha: the run loop reconnects as soon as the stream ends, so the delay before
            # that reconnect has to be set first.
            worker._mark_stream_torn_down(self._stream, stream_age)
            try:
                cancel()
            except Exception as cancel_error:
                # A stream taken for ended while it is open would strand its work.
                worker._logger.warning(
                    f'Failed to cancel the work-item stream, replacing its channel: {cancel_error}'
                )
                worker._unmark_stream_torn_down(self._stream)
                worker._replace_channel(self._stream, stream_age, delays_reconnect=False)
        except Exception as teardown_error:
            worker._logger.warning(f'Failed to end the work-item stream: {teardown_error}')


class _HistoryResolutionError(Exception):
    """Raised when a delta work item's committed history could not be recovered.

    Distinct from an orchestrator failure: the workflow itself is healthy, we just could
    not reconstruct what to replay, so the item must be re-dispatched rather than failed.
    """


class _CachedHistory:
    """One instance's cached committed history on a work-item stream."""

    __slots__ = ('events', 'last_access', 'num_bytes')

    def __init__(self, events: list[pb.HistoryEvent], last_access: float, num_bytes: int):
        self.events = events
        self.last_access = last_access
        self.num_bytes = num_bytes


class _WorkflowHistoryCache:
    """Per-stream cache of each instance's committed history, enabling delta work items.

    A worker advertising WORKER_CAPABILITY_STATEFUL_HISTORY keeps the committed history it
    replayed for each instance so the sidecar can send only the new events (the delta).
    Entries are reclaimed by a sliding TTL, an instance-count cap, and an optional byte
    budget (LRU eviction). Eviction is always safe: a miss is recovered via the
    GetInstanceHistory RPC, so it only costs one extra fetch.
    """

    def __init__(
        self,
        *,
        ttl: float = _DEFAULT_HISTORY_CACHE_TTL,
        max_instances: int = _DEFAULT_HISTORY_CACHE_MAX_INSTANCES,
        max_bytes: int = 0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._ttl = ttl if ttl > 0 else _DEFAULT_HISTORY_CACHE_TTL
        self._max_instances = (
            max_instances if max_instances > 0 else _DEFAULT_HISTORY_CACHE_MAX_INSTANCES
        )
        self._max_bytes = max_bytes if max_bytes > 0 else 0
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, _CachedHistory] = {}
        self._total_bytes = 0
        # Counts the resets, so that a write meant for the cache of an earlier stream is dropped.
        self._generation = 0

    def generation(self) -> int:
        """Returns the cache's generation, which each reset moves on."""
        with self._lock:
            return self._generation

    def get(self, instance_id: str) -> Optional[list[pb.HistoryEvent]]:
        """Returns an instance's cached committed history, refreshing its TTL."""
        with self._lock:
            entry = self._entries.get(instance_id)
            if entry is None:
                return None
            entry.last_access = self._clock()
            return entry.events

    def put(
        self, instance_id: str, events: list[pb.HistoryEvent], generation: int | None = None
    ) -> None:
        """Caches an instance's committed history, evicting LRU entries to stay in bounds.

        Args:
            instance_id: The instance the history is of.
            events: The committed history.
            generation: The generation the history was read in, if the write is dropped once
                the cache has been reset since.
        """
        num_bytes = sum(event.ByteSize() for event in events)
        with self._lock:
            if generation is not None and generation != self._generation:
                return
            existing = self._entries.get(instance_id)
            if existing is not None:
                self._total_bytes -= existing.num_bytes
            self._entries[instance_id] = _CachedHistory(events, self._clock(), num_bytes)
            self._total_bytes += num_bytes
            self._evict_to_fit(instance_id)

    def delete(self, instance_id: str, generation: int | None = None) -> None:
        """Drops an instance's cached history (e.g. once it completes).

        Args:
            instance_id: The instance whose history is dropped.
            generation: The generation the drop is meant for, if it is skipped once the cache
                has been reset since.
        """
        with self._lock:
            if generation is not None and generation != self._generation:
                return
            self._remove(instance_id)

    def reset(self) -> None:
        """Clears the cache; used when the stream reconnects (and starts cold)."""
        with self._lock:
            self._entries.clear()
            self._total_bytes = 0
            self._generation += 1

    def sweep_expired(self) -> None:
        """Evicts entries whose last turn was longer ago than the TTL."""
        now = self._clock()
        with self._lock:
            expired = [
                instance_id
                for instance_id, entry in self._entries.items()
                if now - entry.last_access > self._ttl
            ]
            for instance_id in expired:
                self._remove(instance_id)

    def _remove(self, instance_id: str) -> None:
        entry = self._entries.pop(instance_id, None)
        if entry is not None:
            self._total_bytes -= entry.num_bytes

    def _evict_to_fit(self, keep: str) -> None:
        """Evicts LRU entries until within the count and byte bounds.

        Always keeps the just-touched entry so the active working set is never evicted out
        from under the current turn; a lone entry over the byte budget is kept (soft overage).
        """
        while len(self._entries) > 1:
            over_count = len(self._entries) > self._max_instances
            over_bytes = self._max_bytes > 0 and self._total_bytes > self._max_bytes
            if not over_count and not over_bytes:
                return
            victim = self._lru_except(keep)
            if victim is None:
                return
            self._remove(victim)

    def _lru_except(self, keep: str) -> Optional[str]:
        oldest_id: Optional[str] = None
        oldest_access = 0.0
        for instance_id, entry in self._entries.items():
            if instance_id == keep:
                continue
            if oldest_id is None or entry.last_access < oldest_access:
                oldest_id, oldest_access = instance_id, entry.last_access
        return oldest_id


class TaskHubGrpcWorker:
    """A gRPC-based worker for processing durable task orchestrations and activities.

    This worker connects to a Durable Task backend service via gRPC to receive and process
    work items including orchestration functions and activity functions. It provides
    concurrent execution capabilities with configurable limits and automatic retry handling.

    The worker manages the complete lifecycle:
    - Registers orchestrator and activity functions
    - Connects to the gRPC backend service
    - Receives work items and executes them concurrently
    - Handles failures, retries, and state management
    - Provides logging and monitoring capabilities

    Args:
        host_address (Optional[str], optional): The gRPC endpoint address of the backend service.
            Defaults to the value from environment variables or localhost.
        metadata (Optional[list[tuple[str, str]]], optional): gRPC metadata to include with
            requests. Used for authentication and routing. Defaults to None.
        log_handler (optional): Custom logging handler for worker logs. Defaults to None.
        log_formatter (Optional[logging.Formatter], optional): Custom log formatter.
            Defaults to None.
        secure_channel (bool, optional): Whether to use a secure gRPC channel (TLS).
            Defaults to False.
        interceptors (Optional[Sequence[shared.ClientInterceptor]], optional): Custom gRPC
            interceptors to apply to the channel. Defaults to None.
        concurrency_options (Optional[ConcurrencyOptions], optional): Configuration for
            controlling worker concurrency limits. If None, default settings are used.
        stop_timeout (float, optional): Maximum time in seconds to wait for the worker thread
            to stop when calling stop(). Defaults to 30.0. Useful to set lower values in tests.
        keepalive_interval (float, optional): Interval in seconds between application-level
            keepalive Hello RPCs sent to prevent L7 load balancers (e.g. AWS ALB) from closing
            idle HTTP/2 connections. Set to 0 or negative to disable. Defaults to 30.0.

    Attributes:
        concurrency_options (ConcurrencyOptions): The current concurrency configuration.

    Example:
        Basic worker setup:

        >>> from dapr.ext.workflow._durabletask.worker import TaskHubGrpcWorker, ConcurrencyOptions
        >>>
        >>> # Create worker with custom concurrency settings
        >>> concurrency = ConcurrencyOptions(
        ...     maximum_concurrent_activity_work_items=50,
        ...     maximum_concurrent_orchestration_work_items=20
        ... )
        >>> worker = TaskHubGrpcWorker(
        ...     host_address="localhost:4001",
        ...     concurrency_options=concurrency
        ... )
        >>>
        >>> # Register functions
        >>> @worker.add_orchestrator
        ... def my_orchestrator(context, input):
        ...     result = yield context.call_activity("my_activity", input="hello")
        ...     return result
        >>>
        >>> @worker.add_activity
        ... def my_activity(context, input):
        ...     return f"Processed: {input}"
        >>>
        >>> # Start the worker
        >>> worker.start()
        >>> # ... worker runs in background thread
        >>> worker.stop()

        Using as context manager:

        >>> with TaskHubGrpcWorker() as worker:
        ...     worker.add_orchestrator(my_orchestrator)
        ...     worker.add_activity(my_activity)
        ...     worker.start()
        ...     # Worker automatically stops when exiting context

    Raises:
        RuntimeError: If attempting to add orchestrators/activities while the worker is running,
            or if starting a worker that is already running.
        OrchestratorNotRegisteredError: If an orchestration work item references an
            unregistered orchestrator function.
        ActivityNotRegisteredError: If an activity work item references an unregistered
            activity function.
    """

    _response_stream: Optional[Union[Iterator[grpc.Future], grpc.Future]] = None
    _interceptors: Optional[list[shared.ClientInterceptor]] = None

    def __init__(
        self,
        *,
        host_address: Optional[str] = None,
        metadata: Optional[list[tuple[str, str]]] = None,
        log_handler=None,
        log_formatter: Optional[logging.Formatter] = None,
        secure_channel: bool = False,
        interceptors: Optional[Sequence[shared.ClientInterceptor]] = None,
        concurrency_options: Optional[ConcurrencyOptions] = None,
        channel_options: Optional[Sequence[tuple[str, Any]]] = None,
        stop_timeout: float = 30.0,
        keepalive_interval: float = 30.0,
        disable_stateful_history: bool = False,
        history_cache_ttl: float = _DEFAULT_HISTORY_CACHE_TTL,
        history_cache_max_instances: int = _DEFAULT_HISTORY_CACHE_MAX_INSTANCES,
        history_cache_max_bytes: int = 0,
    ):
        self._registry = _Registry()
        self._host_address = host_address if host_address else shared.get_default_host_address()
        self._logger = shared.get_logger('worker', log_handler, log_formatter)
        self._shutdown = Event()
        self._report_clock: Callable[[], float] = time.monotonic
        self._is_running = False
        self._secure_channel = secure_channel
        # The sidecar bounds work items by its max request body size. A lower receive limit here
        # only makes the worker refuse, re-fetch and refuse the same work item forever.
        self._channel_options = [('grpc.max_receive_message_length', -1), *(channel_options or [])]
        self._stop_timeout = stop_timeout
        self._keepalive_interval = keepalive_interval
        # One channel for the worker's lifetime: gRPC reconnects it on its own, so a lost stream
        # only needs a new GetWorkItems call. Opened by start() and closed by stop().
        self._channel: Optional[grpc.Channel] = None
        self._stub: Optional[stubs.TaskHubSidecarServiceStub] = None
        # Guards the channel, the stub and the calls in flight on the channel; notified
        # when the last call in flight finishes.
        self._connection_lock = threading.Condition()
        self._calls_in_flight = 0
        # Channels replaced to end a work-item stream that has no cancel(), by the id of their
        # stub. Each is closed once the calls that were in flight on it have finished.
        self._channels_retired: dict[int, _RetiredChannel] = {}
        self._stream_torn_down: object = None
        # The stream that its reader saw end, which needs no ending when it is dropped.
        self._stream_finished: object = None
        # Streams torn down in a row without one that stayed open, and the delay that the
        # last of them puts before the next reconnect.
        self._teardowns_in_a_row = 0
        self._reconnect_delay = 0.0
        self._stream_ready = threading.Event()
        self._runLoop: Optional[Thread] = None
        # Use provided concurrency options or create default ones
        self._concurrency_options = (
            concurrency_options if concurrency_options is not None else ConcurrencyOptions()
        )

        # Determine the interceptors to use
        if interceptors is not None:
            self._interceptors = list(interceptors)
            if metadata:
                self._interceptors.append(DefaultClientInterceptorImpl(metadata))
        elif metadata:
            self._interceptors = [DefaultClientInterceptorImpl(metadata)]
        else:
            self._interceptors = None

        self._async_worker_manager = _AsyncWorkerManager(self._concurrency_options, self._logger)
        self._report_retries = _ReportRetryScheduler(
            self._concurrency_options.maximum_thread_pool_workers,
            self._logger,
            lambda: self._shutdown.is_set(),
        )
        self._activity_executor = _ActivityExecutor(self._logger)

        self._disable_stateful_history = disable_stateful_history
        self._history_cache = _WorkflowHistoryCache(
            ttl=history_cache_ttl,
            max_instances=history_cache_max_instances,
            max_bytes=history_cache_max_bytes,
        )
        self._history_janitor: Optional[Thread] = None

    @property
    def concurrency_options(self) -> ConcurrencyOptions:
        """Get the current concurrency options for this worker."""
        return self._concurrency_options

    def __enter__(self):
        return self

    def __exit__(self, type, value, traceback):
        self.stop()

    def add_orchestrator(self, fn: task.Orchestrator) -> str:
        """Registers an orchestrator function with the worker."""
        if self._is_running:
            raise RuntimeError('Orchestrators cannot be added while the worker is running.')
        return self._registry.add_orchestrator(fn)

    def add_activity(self, fn: task.Activity) -> str:
        """Registers an activity function with the worker."""
        if self._is_running:
            raise RuntimeError('Activities cannot be added while the worker is running.')
        return self._registry.add_activity(fn)

    def is_worker_ready(self) -> bool:
        """Whether the worker is running and its work-item stream to the sidecar is open.

        False while the worker reconnects after losing the stream, so a caller can tell a
        worker that is receiving work items from one that has been cut off from the sidecar.
        """
        return self._stream_ready.is_set() and self._is_running

    def start(self):
        """Starts the worker on a background thread and begins listening for work items."""
        if self._is_running:
            raise RuntimeError('The worker is already running.')

        def run_loop():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(self._async_run_loop())
            finally:
                # Left open, the loop is closed whenever the GC collects it, and on Windows
                # that close calls time.monotonic() from whatever thread happens to run the GC.
                loop.close()

        self._logger.info(f'Starting gRPC worker that connects to {self._host_address}')
        self._open_channel()
        if not self._disable_stateful_history:
            self._history_janitor = Thread(
                target=self._sweep_history_cache_loop, name='WorkerHistoryJanitor', daemon=True
            )
            self._history_janitor.start()
        self._runLoop = Thread(target=run_loop, name='WorkerRunLoop')
        self._runLoop.start()
        while not self._stream_ready.wait(timeout=1):
            if self._shutdown.is_set():
                raise RuntimeError('Worker was stopped before the work item stream was established')
            if not self._runLoop.is_alive():
                raise RuntimeError(
                    'Worker run loop exited before the work item stream was established'
                )
        self._is_running = True

    def _send_keepalive(self) -> None:
        with self._sidecar_stub() as stub:
            if stub is not None:
                stub.Hello(empty_pb2.Empty(), timeout=10)

    def _send_hello(self, timeout: float, wait_for_ready: bool) -> None:
        with self._sidecar_stub() as stub:
            if stub is None:
                raise RuntimeError('the worker is stopping')
            stub.Hello(empty_pb2.Empty(), timeout=timeout, wait_for_ready=wait_for_ready)

    def _send_connect_hello(self) -> None:
        """Sends the Hello that checks a connection, waiting up to _CONNECT_HELLO_TIMEOUT for it.

        The wait is split into short Hellos so that stop(), which closes the channel only once
        no call is in flight, never waits on a sidecar that is down for longer than one of them.

        Raises:
            grpc.RpcError: The sidecar did not answer in time, or refused the Hello.
            RuntimeError: The worker is stopping.
        """
        deadline = time.monotonic() + _CONNECT_HELLO_TIMEOUT
        while time.monotonic() + _CONNECT_HELLO_STEP_TIMEOUT < deadline:
            if self._shutdown.is_set():
                raise RuntimeError('the worker is stopping')
            try:
                self._send_hello(_CONNECT_HELLO_STEP_TIMEOUT, wait_for_ready=True)
                return
            except grpc.RpcError as rpc_error:
                if rpc_error.code() != grpc.StatusCode.DEADLINE_EXCEEDED:
                    raise
        # Without wait_for_ready, the last Hello fails with the reason the channel is not ready,
        # rather than with a bare deadline.
        self._send_hello(_CONNECT_HELLO_STEP_TIMEOUT, wait_for_ready=False)

    async def _keepalive_loop(self):
        """Background keepalive loop to keep the gRPC connection alive through L7 load balancers."""
        loop = asyncio.get_running_loop()
        while not self._shutdown.is_set():
            await asyncio.sleep(self._keepalive_interval)
            if self._shutdown.is_set():
                return
            try:
                await loop.run_in_executor(None, self._send_keepalive)
            except Exception as e:
                self._logger.debug(f'keepalive failed: {e}')

    @staticmethod
    async def _cancel_keepalive(keepalive_task):
        """Cancel and await the keepalive task if it exists."""
        if keepalive_task is not None:
            keepalive_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await keepalive_task

    # TODO: refactor this to be more readable and maintainable.
    async def _async_run_loop(self):
        """
        This is the main async loop that runs the worker.
        It is responsible for:
            - Connecting to the sidecar
            - Reading work items from the sidecar
            - Executing the work items
            - Shutting down the worker
        """
        worker_task = asyncio.create_task(self._async_worker_manager.run())
        # Connection state management for retry fix
        connected = False
        stream_opened_at = time.monotonic()
        teardown_stream: _StreamTeardown | None = None
        current_reader_thread: threading.Thread | None = None
        conn_retry_count = 0
        conn_max_retry_delay = 15

        def connect():
            nonlocal connected, conn_retry_count
            connected = False
            try:
                self._send_connect_hello()
            except Exception as e:
                self._logger.warning(f'Failed to connect: {e}')
                raise
            connected = True
            conn_retry_count = 0
            self._logger.info(f'Connected to {self._host_address}')

        def disconnect():
            nonlocal connected, current_reader_thread
            connected = False
            stream_dropped = self._response_stream
            if stream_dropped is not None:
                self._drop_stream(stream_dropped, time.monotonic() - stream_opened_at)
            # stop() still sends the results of the work in flight.
            if teardown_stream is not None and not self._shutdown.is_set():
                teardown_stream.cancel_work()
            self._response_stream = None
            self._stream_ready.clear()
            # The sidecar drops this stream's warm set on disconnect, so start the
            # next stream cold to stay in sync.
            self._history_cache.reset()

            if current_reader_thread is not None:
                current_reader_thread.join(timeout=5)
                current_reader_thread = None

        def is_connection_error(rpc_error):
            error_code = rpc_error.code()  # type: ignore
            connection_level_errors = {
                grpc.StatusCode.UNAVAILABLE,
                grpc.StatusCode.DEADLINE_EXCEEDED,
                grpc.StatusCode.CANCELLED,
                grpc.StatusCode.UNAUTHENTICATED,
                grpc.StatusCode.ABORTED,
                grpc.StatusCode.INTERNAL,  # RST_STREAM from proxy means connection is dead
            }
            return error_code in connection_level_errors

        while True:
            if self._shutdown.is_set():
                break
            if not connected:
                reconnect_delay = self._take_reconnect_delay()
                if reconnect_delay > 0:
                    self._logger.warning(
                        f'The work-item stream was reset or ended early '
                        f'{self._teardowns_in_a_row} time(s) in a row, waiting '
                        f'{reconnect_delay:.1f}s before reconnecting'
                    )
                    stopping = await asyncio.get_running_loop().run_in_executor(
                        None, self._shutdown.wait, reconnect_delay
                    )
                    if stopping:
                        break
                try:
                    connect()
                except Exception:
                    conn_retry_count += 1
                    delay = min(
                        conn_max_retry_delay,
                        (2 ** min(conn_retry_count, 6)) + random.uniform(0, 1),
                    )
                    self._logger.warning(
                        f'Connection failed, retrying in {delay:.2f} seconds (attempt {conn_retry_count})'
                    )
                    if self._shutdown.wait(delay):
                        break
                    continue
            keepalive_task = None
            try:
                get_work_items_request = pb.GetWorkItemsRequest(
                    capabilities=[pb.WORKER_CAPABILITY_HEALTH_PING]
                )
                if not self._disable_stateful_history:
                    get_work_items_request.capabilities.append(
                        pb.WORKER_CAPABILITY_STATEFUL_HISTORY
                    )
                try:
                    with self._sidecar_stub() as stream_stub:
                        if stream_stub is None or self._shutdown.is_set():
                            self._logger.debug('Worker is stopping, exiting')
                            break
                        self._response_stream = stream_stub.GetWorkItems(get_work_items_request)
                    self._logger.info(
                        f'Successfully connected to {self._host_address}. Waiting for work items...'
                    )
                except Exception:
                    # A stream that fails to open ends before it starts, so it delays the next
                    # reconnect as a stream that ends at once does.
                    if not self._shutdown.is_set():
                        self._delay_next_reconnect(0.0)
                    raise

                stream_opened_at = time.monotonic()
                teardown_stream = self._make_stream_teardown(self._response_stream)

                # Use a thread to read from the blocking gRPC stream and forward to asyncio
                import queue

                work_item_queue = queue.Queue()
                SHUTDOWN_SENTINEL = None

                # NOTE: This is equivalent to the Durabletask Go goroutine calling stream.Recv() in worker_grpc.go StartWorkItemListener()
                # Gotcha: a reader can outlive its stream's pass of this loop, so it gets its
                # own stream and queue instead of reading the loop's variables.
                def stream_reader(
                    stream: Iterator[pb.WorkItem] | None,
                    work_item_queue: queue.Queue[pb.WorkItem | Exception | None],
                    stream_teardown: _StreamTeardown,
                ) -> None:
                    try:
                        if stream is None:
                            return

                        # Use next() to allow shutdown check between items
                        # This matches Go's pattern: check ctx.Err() after each stream.Recv()
                        first_read = True
                        while True:
                            if self._shutdown.is_set():
                                self._logger.debug('Stream reader: shutdown detected, exiting loop')
                                break
                            if first_read and not self._begin_stream_read(stream):
                                self._logger.debug('Stream reader: channel is closing, exiting')
                                break

                            try:
                                # NOTE: next(stream) blocks until gRPC returns the next work item or cancels the stream.
                                # There is no way to interrupt this blocking call in Python gRPC. When shutdown is
                                # initiated, the channel closure propagates to this call, which can take several seconds.
                                # The thread will exit once gRPC raises grpc.RpcError with StatusCode.CANCELLED.
                                first_read = False
                                work_item = next(stream)
                                # Check shutdown again after getting item (in case shutdown happened during next())
                                if self._shutdown.is_set():
                                    break
                                work_item_queue.put(work_item)
                            except StopIteration:
                                # stream ended naturally
                                stream_teardown.mark_finished()
                                break
                            except grpc.RpcError as rpc_error:
                                stream_teardown.mark_finished()
                                # Check if this is due to shutdown/cancellation
                                if (
                                    self._shutdown.is_set()
                                    or rpc_error.code() == grpc.StatusCode.CANCELLED
                                ):
                                    self._logger.debug(
                                        f'Stream reader: stream cancelled during shutdown (code={rpc_error.code()})'
                                    )
                                    break
                                # Other RPC errors - put in queue for async loop to handle
                                self._logger.warning(
                                    'Stream reader: RPC error (code=%s): %s',
                                    rpc_error.code(),
                                    rpc_error.details()
                                    if hasattr(rpc_error, 'details')
                                    else rpc_error,
                                )
                                break
                            except Exception as stream_error:
                                # Not marked finished: an error of the stream's own, such as
                                # one from an interceptor's wrapper or a work item that does
                                # not parse, may leave its call open, so the run loop ends it.
                                # Check if this is due to shutdown
                                if self._shutdown.is_set():
                                    self._logger.debug(
                                        f'Stream reader: exception during shutdown: {type(stream_error).__name__}: {stream_error}'
                                    )
                                    break
                                # Other stream errors - put in queue for async loop to handle
                                self._logger.error(
                                    f'Stream reader: unexpected error: {type(stream_error).__name__}: {stream_error}',
                                    exc_info=True,
                                )
                                raise

                    except Exception as e:
                        self._logger.exception(
                            f'Stream reader: fatal exception in stream_reader: {type(e).__name__}: {e}',
                            exc_info=True,
                        )
                        if not self._shutdown.is_set():
                            try:
                                work_item_queue.put(e)
                            except Exception as queue_error:
                                self._logger.error(
                                    f'Stream reader: failed to put exception in queue: {queue_error}'
                                )
                    finally:
                        # signal that the stream reader is done (ie matching Go's context cancellation)
                        try:
                            work_item_queue.put(SHUTDOWN_SENTINEL)
                        except Exception:
                            # queue might be closed so ignore this
                            pass

                # Use non-daemon thread (daemon=False) to ensure proper resource cleanup.
                # Daemon threads exit immediately when the main program exits, which prevents
                # cleanup of gRPC channel resources and OTel interceptors. Non-daemon threads
                # block shutdown until they complete, ensuring all resources are properly closed.
                reader_thread = threading.Thread(
                    target=stream_reader,
                    args=(self._response_stream, work_item_queue, teardown_stream),
                    daemon=False,
                    name='StreamReader',
                )
                # Gotcha: kept only once it runs, as disconnect() joins it. A thread that fails
                # to start, as at the process's thread limit, would make that join raise and
                # end the run loop.
                reader_thread.start()
                current_reader_thread = reader_thread
                self._stream_ready.set()

                loop = asyncio.get_running_loop()
                if self._keepalive_interval > 0:
                    keepalive_task = asyncio.ensure_future(self._keepalive_loop())

                # NOTE: This is a blocking call that will wait for a work item to become available or the shutdown sentinel
                while not self._shutdown.is_set():
                    try:
                        # Use timeout to allow shutdown check (mimicing Go's select with ctx.Done())
                        work_item = await loop.run_in_executor(
                            None, lambda: work_item_queue.get(timeout=0.1)
                        )
                        # Essentially check for ctx.Done() in Go
                        if work_item == SHUTDOWN_SENTINEL:
                            break

                        if self._async_worker_manager._shutdown or loop.is_closed():
                            self._logger.debug(
                                'Async worker manager shut down or loop closed, exiting work item processing'
                            )
                            break
                        if isinstance(work_item, Exception):
                            raise work_item
                        request_type = work_item.WhichOneof('request')
                        self._logger.debug(f'Received "{request_type}" work item')
                        if work_item.HasField('workflowRequest'):
                            self._async_worker_manager.submit_orchestration(
                                self._execute_orchestrator,
                                work_item.workflowRequest,
                                work_item.completionToken,
                                teardown_stream,
                            )
                        elif work_item.HasField('activityRequest'):
                            # Async user activities run on the event loop. Sync ones fall through
                            # to the thread pool via _execute_activity.
                            activity_fn = self._registry.get_activity(
                                work_item.activityRequest.name
                            )
                            activity_handler = (
                                self._execute_activity_async
                                if activity_fn is not None and is_async_callable(activity_fn)
                                else self._execute_activity
                            )
                            self._async_worker_manager.submit_activity(
                                activity_handler,
                                activity_fn,
                                work_item.activityRequest,
                                work_item.completionToken,
                                teardown_stream,
                            )
                        elif work_item.HasField('healthPing'):
                            pass
                        else:
                            self._logger.warning(f'Unexpected work item type: {request_type}')
                    except queue.Empty:
                        continue
                    except grpc.RpcError:
                        raise  # let it be captured/parsed by outer except and avoid noisy log
                    except Exception as e:
                        if self._async_worker_manager._shutdown or loop.is_closed():
                            break
                        disconnect()
                        raise e
                reader_thread.join(timeout=1)
                await self._cancel_keepalive(keepalive_task)

                if self._shutdown.is_set():
                    self._logger.info(f'Disconnected from {self._host_address}')
                    break

                # Stream ended without shutdown being requested - reconnect
                self._logger.info(
                    f'Work item stream ended. Will attempt to reconnect to {self._host_address}...'
                )
                disconnect()
                # Fall through to the top of the outer loop, which will
                # reconnect (with retry/backoff if needed)
            except grpc.RpcError as rpc_error:
                await self._cancel_keepalive(keepalive_task)
                # Check shutdown first - if shutting down, exit immediately
                if self._shutdown.is_set():
                    self._logger.debug('Shutdown detected during RPC error handling, exiting')
                    break
                connection_lost = is_connection_error(rpc_error)
                # Gotcha: with the connection kept, the loop would open the next stream at once,
                # skipping the reconnect delay of the stream that just failed.
                disconnect()
                error_code = rpc_error.code()  # type: ignore
                error_detail = (
                    rpc_error.details() if hasattr(rpc_error, 'details') else str(rpc_error)
                )

                if error_code == grpc.StatusCode.CANCELLED:
                    self._logger.info(f'Disconnected from {self._host_address}')
                    break
                elif connection_lost:
                    self._logger.warning(
                        f'Connection error ({error_code}): {error_detail} — resetting connection'
                    )
                else:
                    self._logger.warning(f'gRPC error ({error_code}): {error_detail}')
            except Exception as ex:
                # Gotcha: a RuntimeError lands here too, such as one an interceptor raises while
                # reading the stream. Only a shutdown ends the loop; anything else closes the
                # stream and reconnects, or the worker would stop getting work unnoticed.
                await self._cancel_keepalive(keepalive_task)
                if self._shutdown.is_set():
                    self._logger.debug(
                        f'Shutdown detected during exception handling, exiting: {ex}'
                    )
                    break
                # Check if async worker manager is shut down or loop is closed
                try:
                    loop = asyncio.get_running_loop()
                    if self._async_worker_manager._shutdown or loop.is_closed():
                        self._logger.debug(
                            f'Async worker manager shut down or loop closed, exiting: {ex}'
                        )
                        break
                except RuntimeError:
                    # No event loop running, treat as shutdown
                    self._logger.debug(f'No event loop running, exiting: {ex}')
                    break
                disconnect()
                self._logger.warning(f'Unexpected error: {ex}')
        disconnect()
        self._logger.info('No longer listening for work items')

        # Gotcha: cancelling worker_task cancels the async activities that run. Each must know
        # the cancellation was the worker's, or an outcome it returns or raises while it
        # cleans up would be reported, and the sidecar runs it again.
        if teardown_stream is not None:
            teardown_stream.cancel_activities_on_stop()
        # Cancel worker_task to ensure shutdown completes even if tasks are still running
        worker_task.cancel()
        try:
            # Wait for cancellation to complete, with a timeout to prevent indefinite waiting
            await asyncio.wait_for(worker_task, timeout=5.0)
        except asyncio.CancelledError:
            self._logger.debug('Worker task cancelled during shutdown')
        except asyncio.TimeoutError:
            self._logger.warning('Worker task did not complete within timeout during shutdown')
        except Exception as e:
            self._logger.warning(f'Error while waiting for worker task shutdown: {e}')

    def _open_channel(self) -> None:
        options = [
            ('grpc.max_reconnect_backoff_ms', _MAX_RECONNECT_BACKOFF_MS),
            *(self._channel_options or ()),
        ]
        channel = shared.get_grpc_channel(
            self._host_address, self._secure_channel, self._interceptors, options=options
        )
        stub = stubs.TaskHubSidecarServiceStub(_UnregisteredStreamsChannel(channel))
        with self._connection_lock:
            self._channel = channel
            self._stub = stub

    @contextlib.contextmanager
    def _sidecar_stub(self) -> Iterator[Optional[stubs.TaskHubSidecarServiceStub]]:
        """Yields the worker's stub and keeps the channel open until the block exits.

        Yields:
            The stub, or None once stop() has started closing the channel.
        """
        with self._connection_lock:
            stub = self._stub
            if stub is not None:
                self._calls_in_flight += 1
        try:
            yield stub
        finally:
            if stub is not None:
                self._release_call(stub)

    def _release_call(self, stub: stubs.TaskHubSidecarServiceStub) -> None:
        with self._connection_lock:
            retired = self._channels_retired.get(id(stub))
            if retired is None:
                self._calls_in_flight -= 1
                if self._calls_in_flight == 0:
                    self._connection_lock.notify_all()
                return
            retired.calls_in_flight -= 1
            if retired.calls_in_flight > 0:
                return
            del self._channels_retired[id(stub)]
        retired.channel.close()

    def _mark_stream_torn_down(self, stream: object, stream_age: float) -> None:
        """Records that ``stream`` is torn down and delays the reconnect that follows.

        Does nothing for a stream that is superseded or already torn down.
        """
        with self._connection_lock:
            if self._response_stream is not stream or self._stream_torn_down is stream:
                return
            self._stream_torn_down = stream
            self._delay_next_reconnect(stream_age)

    def _drop_stream(self, stream: object, stream_age: float) -> None:
        """Ends a stream that the run loop stops reading.

        The sidecar runs the work it sent on a stream again only once that stream ends, so a
        stream that is dropped while still open would strand its work. A stream that stayed
        open for long and was not torn down starts the reconnect delay over, and one that
        ended before ``_SHORT_LIVED_STREAM`` delays the next reconnect as a teardown does (a
        torn down stream has its delay set already).
        """
        with self._connection_lock:
            torn_down = self._stream_torn_down is stream
            long_lived = stream_age >= _TEARDOWN_RECONNECT_DELAY_RESET_AFTER
            if long_lived and not torn_down:
                self._teardowns_in_a_row = 0
            short_lived = stream_age < _SHORT_LIVED_STREAM
            if short_lived and not torn_down and not self._shutdown.is_set():
                self._delay_next_reconnect(stream_age)
            # stop() ends the stream itself, once the results still being sent are out.
            if self._shutdown.is_set() or self._stream_finished is stream:
                return
        cancel = getattr(stream, 'cancel', None)
        try:
            if cancel is not None:
                cancel()
                return
        except Exception as cancel_error:
            self._logger.debug(f'Failed to cancel the dropped work-item stream: {cancel_error}')
        try:
            self._replace_channel(stream, stream_age, delays_reconnect=False)
        except Exception as replace_error:
            self._logger.warning(f'Failed to end the dropped work-item stream: {replace_error}')

    def _unmark_stream_torn_down(self, stream: object) -> None:
        with self._connection_lock:
            if self._stream_torn_down is stream:
                self._stream_torn_down = None

    def _delay_next_reconnect(self, stream_age: float) -> None:
        """Sets the wait before the reconnect that follows a torn down stream.

        Args:
            stream_age: How long the stream worked, in seconds: until it was torn down, or
                until the report it was torn down for was first sent.
        """
        with self._connection_lock:
            if stream_age >= _TEARDOWN_RECONNECT_DELAY_RESET_AFTER:
                self._teardowns_in_a_row = 0
            doublings = min(self._teardowns_in_a_row, 16)
            self._teardowns_in_a_row += 1
            delay_base = min(
                _TEARDOWN_RECONNECT_DELAY * 2**doublings, _TEARDOWN_RECONNECT_DELAY_MAX
            )
            jitter = random.uniform(1 - _TEARDOWN_RECONNECT_JITTER, 1 + _TEARDOWN_RECONNECT_JITTER)
            self._reconnect_delay = min(delay_base * jitter, _TEARDOWN_RECONNECT_DELAY_MAX)

    def _take_reconnect_delay(self) -> float:
        """Returns the wait owed before the next reconnect, and clears it."""
        with self._connection_lock:
            delay = self._reconnect_delay
            self._reconnect_delay = 0.0
            return delay

    def _replace_channel(
        self, stream: object, stream_age: float, delays_reconnect: bool = True
    ) -> bool:
        """Ends ``stream`` by closing the channel it runs on, and opens a new channel.

        For a work-item stream that cannot be cancelled: closing its channel is then the only
        way to end it. Results are reported on the new channel from here on. The old channel is
        closed once the calls in flight on it have finished, as closing it under a holder that
        starts another call can crash the process (see ``_close_channel``).

        Returns:
            Whether the channel was replaced: not for a stream that is superseded or already
            torn down, nor while the worker stops.
        """
        with self._connection_lock:
            channel = self._channel
            stub = self._stub
            stream_is_current = self._response_stream is stream
            if channel is None or stub is None or not stream_is_current:
                return False
            # stop() ends the stream itself, by closing this channel.
            if self._stream_torn_down is stream or self._shutdown.is_set():
                return False
            calls_in_flight = self._calls_in_flight
            self._open_channel()
            self._stream_torn_down = stream
            if delays_reconnect:
                self._delay_next_reconnect(stream_age)
            self._calls_in_flight = 0
            self._connection_lock.notify_all()
            if calls_in_flight > 0:
                retired = _RetiredChannel(channel, stub, calls_in_flight)
                self._channels_retired[id(stub)] = retired
                return True
        channel.close()
        return True

    def _close_channel(self) -> None:
        """Closes the channel once no call that the worker started on it is in flight.

        grpcio does not guard against starting a call on a closed channel when the channel has
        interceptors: registering the method touches the freed native channel and the process
        dies with SIGSEGV. Every call the worker makes holds the channel through
        ``_sidecar_stub``, which stops handing out the stub here, so once the count reaches
        zero no call can start on the channel after the close. The one exception, a work-item
        stream that starts its call at its first read, is not registered, so a start after the
        close fails without a crash (``_UnregisteredStreamsChannel``).

        Gotcha: there is deliberately no timeout. Closing early could land between two calls a
        holder makes, such as a result and its oversized-result fallback, and the second would
        crash. Every call made under ``_sidecar_stub`` has a deadline, which bounds this wait.
        """
        with self._connection_lock:
            channel = self._channel
            self._channel = None
            self._stub = None
            self._connection_lock.wait_for(lambda: self._calls_in_flight == 0)
        if channel is not None:
            channel.close()

    def _begin_stream_read(self, stream: object) -> bool:
        """Says whether the reader may make the first read of ``stream``.

        A stream without cancel() starts its call at this read. Once its channel is closing, or
        the stream is no longer the worker's (dropped or torn down, its channel may be closed),
        the read could only fail, so it is not made.
        """
        with self._connection_lock:
            if self._stub is None:
                return False
            return self._response_stream is stream and self._stream_torn_down is not stream

    def _drain_calls(self, timeout: float) -> None:
        """Waits up to ``timeout`` seconds for no call to be in flight on the channel."""
        with self._connection_lock:
            self._connection_lock.wait_for(lambda: self._calls_in_flight == 0, timeout=timeout)

    def _send_result(
        self, send: Callable[[stubs.TaskHubSidecarServiceStub], _ReportSteps], what: str
    ) -> None:
        """Sends a result with the worker's stub, unless the worker has closed its channel.

        The first attempt is made on the calling thread. A report that has to be sent again
        waits for its retry on ``_report_retries``, so that a report that keeps failing holds
        no thread of the work pools for its retry budget.
        """
        with self._sidecar_stub() as stub:
            if stub is None:
                self._logger.warning(
                    f'Could not deliver {what}: the worker has stopped. '
                    'The sidecar will re-dispatch this work item.'
                )
                return
            report_steps = send(stub)
            self._advance_report(report_steps, stub, what)

    def _advance_report(
        self, report_steps: _ReportSteps, stub: stubs.TaskHubSidecarServiceStub, what: str
    ) -> None:
        """Runs a report up to its next retry delay, and schedules the attempt after it.

        A retry that cannot be scheduled ends the report as one out of time does: its stream
        is ended, so the sidecar runs the work again.
        """
        retry_delay = next(report_steps, None)
        if retry_delay is None:
            return
        retry = functools.partial(self._resume_report, report_steps, stub, what)
        if self._report_retries.call_later(retry_delay, retry):
            return
        with contextlib.suppress(StopIteration):
            report_steps.throw(_ReportRetryUnavailable())

    def _resume_report(
        self,
        report_steps: _ReportSteps,
        stub_reported_on: stubs.TaskHubSidecarServiceStub,
        what: str,
    ) -> None:
        """Makes the next attempt of a report whose retry delay has passed."""
        with self._sidecar_stub() as stub:
            # Gotcha: a call started on a closed channel crashes the process (see
            # _close_channel), so a report is not resumed once the channel it was sent on has
            # been replaced or closed. Its stream has ended with it, or the worker stops.
            if stub is not stub_reported_on:
                report_steps.close()
                self._logger.warning(
                    f'Not retrying {what}: the channel it was sent on has closed, so the '
                    'sidecar will re-dispatch this work item.'
                )
                return
            self._advance_report(report_steps, stub, what)

    def stop(self):
        """Stops the worker and waits for any pending work items to complete."""
        # Guards on _runLoop rather than _is_running so stop() can unblock a start()
        # that is still waiting for the work item stream to be established.
        if self._runLoop is None:
            return

        self._logger.info('Stopping gRPC worker...')
        self._shutdown.set()
        # Retries that wait for their delay give up at once, as the worker ends the stream.
        self._report_retries.stop()
        # Results that are being sent, or that become ready now, still go out on the channel.
        self._drain_calls(_STOP_DRAIN_TIMEOUT)
        # Closing the channel is what ends the work-item stream: through an interceptor, the
        # stream is a plain generator with no cancel().
        try:
            self._close_channel()
        except Exception as e:
            self._logger.exception(f'Error closing gRPC channel: {e}')

        self._runLoop.join(timeout=self._stop_timeout)
        if self._runLoop.is_alive():
            self._logger.warning(
                f'Worker thread did not complete within {self._stop_timeout}s timeout. '
                'Some resources may not be fully cleaned up.'
            )
        else:
            self._logger.debug('Worker thread completed successfully')

        self._async_worker_manager.shutdown()
        self._logger.info('Worker shutdown completed')
        self._is_running = False
        self._runLoop = None

    def _report_with_retry(
        self,
        report: Callable[[float], object],
        what: str,
        teardown_stream: _StreamTeardown,
        retries: bool = True,
        aborted_is_redispatched: bool = False,
        first_sent_at: float | None = None,
    ) -> _ReportSteps:
        """Reports a result to the sidecar, so that a failed report never strands the workflow.

        The sidecar that dispatched a work item waits for its result for as long as the stream
        it sent the item on stays open, and the report can be served by another sidecar
        instance than the one holding that stream. A failed report is sent again, with a
        growing, jittered delay, until ``_REPORT_RETRY_BUDGET`` has passed since the first
        attempt started; no attempt is started with less than ``_REPORT_ATTEMPT_MIN_TIMEOUT``
        of it left. A report that still fails then ends with ``teardown_stream``: the
        dispatching sidecar cancels the work and runs it again. A failed report is dropped,
        with the stream kept, only when no sidecar is left waiting on it: the work is gone
        (``_GONE_REPORT_ERRORS``), the sidecar dispatches it again by itself
        (``aborted_is_redispatched``), its stream has ended, or the worker is stopping.

        Args:
            report: Makes the one call that sends the result, with the deadline in seconds it
                is given.
            what: Names the result in log messages.
            teardown_stream: Ends the work-item stream the work arrived on.
            retries: Whether a failed report is sent again before the stream is ended.
            aborted_is_redispatched: Whether the sidecar dispatches the work again by itself
                after it answers ABORTED, so that the report is dropped with the stream kept.
            first_sent_at: When the work's result was first sent, on ``_report_clock``, if
                before this report (a failure reported in place of a rejected result). The
                stream counts as working only until then. Defaults to this report's start.

        Yields:
            Each delay, in seconds, to wait before the next attempt. The caller waits it out,
            off the thread that made the attempt (``_send_result``), or throws
            ``_ReportRetryUnavailable`` in when it cannot, which ends the stream at once.

        Raises:
            ResultTooLarge: gRPC refused the result for its size.
            ReportRejected: The sidecar refused the result as invalid. The caller answers
                both with a failure result instead.
        """
        report_started_at = self._report_clock()
        retry_until = report_started_at + _REPORT_RETRY_BUDGET
        delay_base = _REPORT_RETRY_DELAY
        attempt = 0
        while True:
            attempt += 1
            timeout = min(_RESULT_SEND_TIMEOUT, retry_until - self._report_clock())
            error = self._attempt_report(report, timeout, what, aborted_is_redispatched)
            if error is None or self._report_left_to_the_sidecar(what, error, teardown_stream):
                return
            if not retries:
                break
            jitter = random.uniform(1 - _REPORT_RETRY_JITTER, 1 + _REPORT_RETRY_JITTER)
            delay = min(delay_base * jitter, _REPORT_RETRY_DELAY_MAX)
            time_left = retry_until - self._report_clock()
            if time_left - delay < _REPORT_ATTEMPT_MIN_TIMEOUT:
                break
            self._logger.warning(
                f'Could not deliver {what} (attempt {attempt}), retrying in {delay:.2f}s, '
                f'{time_left:.1f}s before the work-item stream is reset: {error}'
            )
            try:
                yield delay
            except _ReportRetryUnavailable:
                break
            if self._report_left_to_the_sidecar(what, error, teardown_stream):
                return
            # Gotcha: the wait can overrun its delay, on a busy host or one that slept.
            if retry_until - self._report_clock() < _REPORT_ATTEMPT_MIN_TIMEOUT:
                break
            delay_base = min(delay_base * 2, _REPORT_RETRY_DELAY_MAX)

        self._logger.error(
            f'Could not deliver {what} after {attempt} attempt(s): {error}. Resetting the '
            'work-item stream so that the sidecar re-dispatches this work item.'
        )
        teardown_stream(report_started_at if first_sent_at is None else first_sent_at)

    def _attempt_report(
        self,
        report: Callable[[float], object],
        timeout: float,
        what: str,
        aborted_is_redispatched: bool,
    ) -> Exception | None:
        """Makes one attempt to report a result.

        Returns:
            The error to retry the report for, or None when the report is done with: it was
            delivered, or dropped as no sidecar waits for it any more.

        Raises:
            ResultTooLarge: gRPC refused the result for its size.
            ReportRejected: The sidecar refused the result as invalid.
        """
        try:
            report(timeout)
            return None
        except grpc.RpcError as rpc_error:
            code, details = _rpc_status(rpc_error)
            if _is_message_too_large(code, details):
                raise ResultTooLarge(what, details) from rpc_error
            if code in _REJECTED_REPORT_ERRORS:
                raise ReportRejected(what, code, details) from rpc_error
            if aborted_is_redispatched and code == grpc.StatusCode.ABORTED:
                self._logger.warning(
                    f'The sidecar aborted {what} and will re-dispatch it: {details}'
                )
                return None
            if code in _GONE_REPORT_ERRORS:
                self._logger.error(
                    f'The sidecar no longer waits for {what} ({code.name}), dropping it: {details}'
                )
                return None
            return rpc_error
        except Exception as ex:
            return ex

    def _report_left_to_the_sidecar(
        self, what: str, error: Exception, teardown_stream: _StreamTeardown
    ) -> bool:
        """Whether a failed report is given up on, as the sidecar runs its work again anyway."""
        # Gotcha: stop() ends the work-item stream itself, and waits for this call before it
        # closes the channel, so a stopping worker must neither retry nor reconnect.
        if self._shutdown.is_set():
            self._logger.warning(
                f'Could not deliver {what} while the worker stops: {error}. '
                'The sidecar will re-dispatch this work item.'
            )
            return True
        # A retry would only hold this thread, and a replaced channel open with it.
        if teardown_stream.stream_ended():
            self._logger.warning(
                f'Could not deliver {what}: {error}. Its work-item stream has ended, so '
                'the sidecar will re-dispatch this work item.'
            )
            return True
        return False

    def _make_stream_teardown(self, stream: object) -> _StreamTeardown:
        """Builds the callable that ends one work-item stream, forcing a reconnect."""
        return _StreamTeardown(self, stream)

    def _sweep_history_cache_loop(self):
        """Periodically reclaims TTL-expired history cache entries until shutdown."""
        while not self._shutdown.wait(_HISTORY_CACHE_SWEEP_INTERVAL):
            self._history_cache.sweep_expired()

    def _resolve_history(self, req: pb.WorkflowRequest) -> list[pb.HistoryEvent]:
        """Resolves the full committed history to replay for a workflow work item.

        For a full send it is the request's pastEvents. For a delta send (cachedHistory) it
        is the cached prefix plus the delta, recovered via GetInstanceHistory on any cache
        miss (cold stream, eviction, or a prefix-length mismatch).

        Raises:
            _HistoryResolutionError: If the cache-miss fetch failed.
        """
        if not req.HasField('cachedHistory'):
            return list(req.pastEvents)

        cached = self._history_cache.get(req.instanceId)
        if cached is not None and len(cached) == req.cachedHistory.eventCount:
            return cached + list(req.pastEvents)

        history_request = pb.GetInstanceHistoryRequest(instanceId=req.instanceId)
        try:
            with self._sidecar_stub() as stub:
                if stub is None:
                    raise RuntimeError('not connected to the sidecar')
                response = stub.GetInstanceHistory(
                    history_request, timeout=_RESULT_SEND_TIMEOUT, wait_for_ready=True
                )
        except Exception as ex:
            raise _HistoryResolutionError(
                f"Failed to fetch the committed history for '{req.instanceId}': {ex}"
            ) from ex
        return list(response.events)

    def _update_history_cache(
        self,
        instance_id: str,
        committed_history: list[pb.HistoryEvent],
        actions,
        cache_generation: int | None = None,
    ) -> None:
        """Refreshes the per-stream history cache after a turn.

        Caches only the committed history (never the not-yet-committed new events), and
        drops the entry when the turn ends the execution. The current instance ends via a
        completeWorkflow action whatever its status (completed/failed/terminated/
        continued-as-new); a terminateWorkflow action targets a different instance and is
        deliberately not treated as a reset.

        Gotcha: a turn that outlives its stream would write into the cache the run loop reset
        for the next stream, which starts cold, and that stream would replay a history it never
        sent. ``cache_generation`` is the generation of the turn's stream: the update is dropped
        once the cache has been reset since.
        """
        if self._disable_stateful_history:
            return
        ended = any(a.WhichOneof('workflowActionType') == 'completeWorkflow' for a in actions)
        if ended:
            self._history_cache.delete(instance_id, cache_generation)
            return
        self._history_cache.put(instance_id, committed_history, cache_generation)

    def _execute_orchestrator(
        self,
        req: pb.WorkflowRequest,
        completionToken,
        teardown_stream: _StreamTeardown,
    ):
        if teardown_stream.stream_ended():
            self._logger.debug(
                f"Not running instance '{req.instanceId}': its work-item stream has ended, "
                'so the sidecar will re-dispatch it.'
            )
            return
        try:
            executor = _OrchestrationExecutor(self._registry, self._logger)
            propagated = (
                PropagatedHistory.from_proto(req.propagatedHistory)
                if req.HasField('propagatedHistory')
                else None
            )
            old_events = self._resolve_history(req)
            result = executor.execute(
                req.instanceId, old_events, req.newEvents, propagated_history=propagated
            )
            self._update_history_cache(
                req.instanceId,
                old_events,
                result.actions,
                teardown_stream.history_cache_generation,
            )

            version = None
            if result.version_name:
                version = version or pb.WorkflowVersion()
                version.name = result.version_name
            if result.patches:
                version = version or pb.WorkflowVersion()
                version.patches.extend(result.patches)

            res = pb.WorkflowResponse(
                instanceId=req.instanceId,
                actions=result.actions,
                customStatus=ph.get_string_value(result.encoded_custom_status),
                completionToken=completionToken,
                version=version,
            )
        except _HistoryResolutionError as ex:
            # The instance is healthy, we just cannot tell what to replay. Dropping the
            # stream makes the sidecar cancel and re-dispatch its pending items, and the
            # next (cold) stream sends a full history. Responding with a failure here
            # would terminally kill the workflow over a transient fetch error.
            self._logger.error(f'{ex}. Resetting the work-item stream to force a re-dispatch.')
            teardown_stream()
            return
        except Exception as ex:
            self._logger.exception(
                f"An error occurred while trying to execute instance '{req.instanceId}': {ex}"
            )
            failure_details = ph.new_failure_details(ex)
            actions = [
                ph.new_complete_workflow_action(
                    -1, pb.ORCHESTRATION_STATUS_FAILED, '', failure_details
                )
            ]
            res = pb.WorkflowResponse(
                instanceId=req.instanceId,
                actions=actions,
                completionToken=completionToken,
            )

        # Gotcha: the sidecar runs a turn again once its stream has ended, and one that sends
        # no completion token matches reports by instance only. This report could then be
        # taken for the next turn, so it is not sent. A stream that stop() ends still waits.
        turn_rerun_elsewhere = teardown_stream.ended_before_stop()
        if turn_rerun_elsewhere and not completionToken:
            self._logger.warning(
                f"Not reporting the turn of instance '{req.instanceId}': its work-item stream "
                'has ended, so the sidecar will re-dispatch it.'
            )
            return
        self._send_result(
            lambda stub: self._send_orchestrator_response(
                req, stub, res, completionToken, teardown_stream
            ),
            f"orchestrator response for '{req.instanceId}'",
        )

    def _send_orchestrator_response(
        self,
        req: pb.WorkflowRequest,
        stub: stubs.TaskHubSidecarServiceStub,
        res: pb.WorkflowResponse,
        completionToken,
        teardown_stream: _StreamTeardown,
    ) -> _ReportSteps:
        """Send an orchestrator response, falling back to a failure response when the
        sidecar will never accept the response (too large, or rejected as invalid).

        Yields:
            Each delay to wait before the next attempt (see ``_report_with_retry``).
        """
        what = f"orchestrator response for '{req.instanceId}'"

        def report(response: pb.WorkflowResponse, timeout: float) -> None:
            stub.CompleteOrchestratorTask(response, timeout=timeout, wait_for_ready=True)

        # Gotcha: a sidecar that sends no completion token matches a turn report by instance
        # only, so a report sent again could be taken for the next turn. With no token the
        # stream is ended at once instead, and the turn runs again from its history.
        retries = bool(completionToken)
        first_sent_at = self._report_clock()

        def report_turn(response: pb.WorkflowResponse, what_reported: str) -> _ReportSteps:
            return self._report_with_retry(
                lambda timeout: report(response, timeout),
                what_reported,
                teardown_stream,
                retries=retries,
                aborted_is_redispatched=True,
                first_sent_at=first_sent_at,
            )

        try:
            yield from report_turn(res, what)
        except _UnreportableResult as unreportable:
            self._logger.error(f'{unreportable}. Failing the orchestration task.')
            failure_action = ph.new_complete_workflow_action(
                -1,
                pb.ORCHESTRATION_STATUS_FAILED,
                '',
                ph.new_failure_details(unreportable),
            )
            failure_res = pb.WorkflowResponse(
                instanceId=req.instanceId,
                actions=[failure_action],
                completionToken=completionToken,
            )
            try:
                yield from report_turn(failure_res, f'failure {what}')
            except Exception as ex:
                self._logger.exception(
                    f"Failed to deliver orchestrator failure response for '{req.instanceId}': "
                    f'{ex}. Resetting the work-item stream so that the sidecar re-dispatches '
                    'this work item.'
                )
                teardown_stream(first_sent_at)

    def _activity_span(self, req: pb.ActivityRequest, instance_id: str):
        """Return an OTel span context manager, or a nullcontext if OTel is not installed."""
        if otel_tracer is None:
            return contextlib.nullcontext()
        return otel_tracer.start_as_current_span(
            name=f'activity: {req.name}',
            context=otel_propagator.extract(
                carrier={'traceparent': req.parentTraceContext.traceParent}
            ),
            attributes={
                'dapr.ext.workflow._durabletask.task.instance_id': instance_id,
                'dapr.ext.workflow._durabletask.task.id': req.taskId,
                'dapr.ext.workflow._durabletask.activity.name': req.name,
            },
        )

    def _propagated_history(self, req: pb.ActivityRequest) -> PropagatedHistory | None:
        if req.HasField('propagatedHistory'):
            return PropagatedHistory.from_proto(req.propagatedHistory)
        return None

    def _build_activity_result_response(
        self,
        req: pb.ActivityRequest,
        instance_id: str,
        result: str | None,
        completion_token,
    ) -> pb.ActivityResponse:
        return pb.ActivityResponse(
            instanceId=instance_id,
            taskId=req.taskId,
            result=ph.get_string_value(result),
            completionToken=completion_token,
        )

    def _build_activity_failure_response(
        self,
        req: pb.ActivityRequest,
        instance_id: str,
        ex: BaseException,
        completion_token,
    ) -> pb.ActivityResponse:
        return pb.ActivityResponse(
            instanceId=instance_id,
            taskId=req.taskId,
            failureDetails=ph.new_failure_details(ex),
            completionToken=completion_token,
        )

    def _send_activity_response(
        self,
        req: pb.ActivityRequest,
        stub: stubs.TaskHubSidecarServiceStub,
        res: pb.ActivityResponse,
        completion_token,
        instance_id: str,
        teardown_stream: _StreamTeardown,
    ) -> _ReportSteps:
        """Send an activity response, falling back to a failure response when the
        sidecar will never accept the result (too large, or rejected as invalid).

        Yields:
            Each delay to wait before the next attempt (see ``_report_with_retry``).
        """
        what = (
            f"activity response for '{req.name}#{req.taskId}' of orchestration ID '{instance_id}'"
        )

        def report(response: pb.ActivityResponse, timeout: float) -> None:
            stub.CompleteActivityTask(response, timeout=timeout, wait_for_ready=True)

        # Gotcha: a sidecar that sends no completion token matches an activity report by
        # instance and task ID only, and a workflow that continues as new uses the same task
        # IDs again. A report sent again could then complete the next generation's activity,
        # so with no token the stream is ended at once and the activity runs again.
        retries = bool(completion_token)
        first_sent_at = self._report_clock()
        try:
            yield from self._report_with_retry(
                lambda timeout: report(res, timeout),
                what,
                teardown_stream,
                retries=retries,
                first_sent_at=first_sent_at,
            )
        except _UnreportableResult as unreportable:
            self._logger.error(f'{unreportable}. Failing the activity task.')
            failure_res = self._build_activity_failure_response(
                req, instance_id, unreportable, completion_token
            )
            try:
                yield from self._report_with_retry(
                    lambda timeout: report(failure_res, timeout),
                    f'failure {what}',
                    teardown_stream,
                    retries=retries,
                    first_sent_at=first_sent_at,
                )
            except Exception as ex:
                self._logger.exception(
                    f"Failed to deliver activity failure response for '{req.name}#{req.taskId}' "
                    f"of orchestration ID '{instance_id}': {ex}. Resetting the work-item "
                    'stream so that the sidecar re-dispatches this work item.'
                )
                teardown_stream(first_sent_at)

    def _deliver_activity_response(
        self,
        req: pb.ActivityRequest,
        res: pb.ActivityResponse,
        completion_token,
        instance_id: str,
        teardown_stream: _StreamTeardown,
    ) -> None:
        # Gotcha: the sidecar runs an activity again once its stream has ended, and one that
        # sends no completion token matches reports by instance and task ID only, which a
        # workflow that continues as new uses again. This report could then complete the next
        # generation's activity, so it is not sent. A stream that stop() ends still waits.
        activity_rerun_elsewhere = teardown_stream.ended_before_stop()
        if activity_rerun_elsewhere and not completion_token:
            self._logger.warning(
                f"Not reporting activity '{req.name}#{req.taskId}' of orchestration ID "
                f"'{instance_id}': its work-item stream has ended, so the sidecar will "
                're-dispatch it.'
            )
            return
        self._send_result(
            lambda stub: self._send_activity_response(
                req, stub, res, completion_token, instance_id, teardown_stream
            ),
            f"activity response for '{req.name}#{req.taskId}' of orchestration ID '{instance_id}'",
        )

    def _skips_activity_of_ended_stream(
        self, req: pb.ActivityRequest, teardown_stream: _StreamTeardown
    ) -> bool:
        """Whether the activity must not start, as the sidecar runs it again elsewhere."""
        if not teardown_stream.stream_ended():
            return False
        self._logger.debug(
            f"Not running activity '{req.name}#{req.taskId}': its work-item stream has ended, "
            'so the sidecar will re-dispatch it.'
        )
        return True

    def _execute_activity(
        self,
        fn: task.Activity | None,
        req: pb.ActivityRequest,
        completionToken,
        teardown_stream: _StreamTeardown,
    ):
        instance_id = req.workflowInstance.instanceId
        if self._skips_activity_of_ended_stream(req, teardown_stream):
            return
        with self._activity_span(req, instance_id):
            try:
                result = self._activity_executor.execute(
                    fn,
                    instance_id,
                    req.name,
                    req.taskId,
                    req.input.value,
                    req.taskExecutionId,
                    propagated_history=self._propagated_history(req),
                )
                res = self._build_activity_result_response(
                    req, instance_id, result, completionToken
                )
            except Exception as ex:
                res = self._build_activity_failure_response(req, instance_id, ex, completionToken)
            self._deliver_activity_response(req, res, completionToken, instance_id, teardown_stream)

    async def _execute_activity_async(
        self,
        fn: task.Activity,
        req: pb.ActivityRequest,
        completionToken,
        teardown_stream: _StreamTeardown,
    ):
        """Run an async activity on the event loop and send its result to the sidecar.
        The gRPC send runs on the worker thread pool to avoid blocking the loop.
        """
        instance_id = req.workflowInstance.instanceId
        if self._skips_activity_of_ended_stream(req, teardown_stream):
            return
        with self._activity_span(req, instance_id):
            try:
                with teardown_stream.cancels_current_task():
                    result = await self._activity_executor.execute_async(
                        fn,
                        instance_id,
                        req.name,
                        req.taskId,
                        req.input.value,
                        req.taskExecutionId,
                        propagated_history=self._propagated_history(req),
                    )
                res = self._build_activity_result_response(
                    req, instance_id, result, completionToken
                )
            except asyncio.CancelledError as cancelled:
                # Gotcha: only a cancellation the worker made (the stream closed and the
                # sidecar runs the activity again, or the worker stops) may go unreported.
                # One raised by the activity's own code would leave the sidecar waiting.
                if teardown_stream.stream_ended() or self._shutdown.is_set():
                    raise
                res = self._build_activity_failure_response(
                    req, instance_id, cancelled, completionToken
                )
            except Exception as ex:
                res = self._build_activity_failure_response(req, instance_id, ex, completionToken)
            # Gotcha: an activity can swallow the worker's cancellation, or turn it into another
            # error while it cleans up. Its outcome is then not the activity's: the sidecar
            # runs the activity again and could take this report for that run.
            if teardown_stream.current_activity_cancelled():
                self._logger.debug(
                    f"Not reporting activity '{req.name}#{req.taskId}': it was cancelled when "
                    'its work-item stream closed or the worker stopped.'
                )
                return
            loop = asyncio.get_running_loop()
            try:
                await loop.run_in_executor(
                    self._async_worker_manager.thread_pool,
                    self._deliver_activity_response,
                    req,
                    res,
                    completionToken,
                    instance_id,
                    teardown_stream,
                )
            except RuntimeError as exc:
                # Swallow only when the thread pool itself is shut down (worker tearing down).
                # Other RuntimeErrors are unexpected and propagate to the work-item processor.
                # The sidecar will re-dispatch this work item once the worker reconnects.
                pool = self._async_worker_manager.thread_pool
                if not getattr(pool, '_shutdown', False):
                    raise
                self._logger.warning(
                    f"Could not deliver activity response for '{req.name}#{req.taskId}': "
                    f'{exc}. The sidecar will re-dispatch this work item.'
                )


class _RuntimeOrchestrationContext(
    task.OrchestrationContext, deterministic.DeterministicContextMixin
):
    _generator: Optional[Generator[task.Task, Any, Any]]
    _previous_task: Optional[task.Task]

    def __init__(self, instance_id: str):
        super().__init__()
        self._generator = None
        self._is_replaying = True
        self._is_complete = False
        self._result = None
        self._pending_actions: dict[int, pb.WorkflowAction] = {}
        self._pending_tasks: dict[int, task.CompletableTask] = {}
        self._sequence_number = 0
        self._current_utc_datetime = datetime(1000, 1, 1)
        self._instance_id = instance_id
        self._app_id = None
        self._completion_status: Optional[pb.OrchestrationStatus] = None
        self._received_events: dict[str, list[Any]] = {}
        self._pending_events: dict[str, list[task.CompletableTask]] = {}
        self._new_input: Optional[Any] = None
        self._save_events = False
        self._encoded_custom_status: Optional[str] = None
        self._orchestrator_version_name: Optional[str] = None
        self._version_name: Optional[str] = None
        self._reported_unexpected_events: set[tuple[str, int]] = set()
        self._history_patches: dict[str, bool] = {}
        self._applied_patches: dict[str, bool] = {}
        self._encountered_patches: list[str] = []
        self._propagated_history: Optional[PropagatedHistory] = None

    def set_propagated_history(self, history: Optional[PropagatedHistory]) -> None:
        self._propagated_history = history

    def get_propagated_history(self) -> Optional[PropagatedHistory]:
        return self._propagated_history

    def run(self, generator: Generator[task.Task, Any, Any]):
        self._generator = generator
        # TODO: Do something with this task
        task = next(generator)  # this starts the generator
        # TODO: Check if the task is null?
        self._previous_task = task
        # If the first yielded task is already complete (e.g. wait_for_external_event
        # with timeout=0 returns an immediately-canceled task), drive the generator
        # forward now so the orchestrator doesn't get stuck waiting for an event.
        if self._previous_task is not None and self._previous_task.is_complete:
            self.resume()

    def resume(self):
        if self._generator is None:
            # This is never expected unless maybe there's an issue with the history
            raise TypeError(
                'The orchestrator generator is not initialized! Was the orchestration history corrupted?'
            )

        # We can resume the generator only if the previously yielded task
        # has reached a completed state. The only time this won't be the
        # case is if the user yielded on a WhenAll task and there are still
        # outstanding child tasks that need to be completed.
        while self._previous_task is not None and self._previous_task.is_complete:
            next_task = None
            if self._previous_task.is_failed:
                # Raise the failure as an exception to the generator.
                # The orchestrator can then either handle the exception or allow it to fail the orchestration.
                next_task = self._generator.throw(self._previous_task.get_exception())
            else:
                # Resume the generator with the previous result.
                # This will either return a Task or raise StopIteration if it's done.
                next_task = self._generator.send(self._previous_task.get_result())

            if not isinstance(next_task, task.Task):
                raise TypeError('The orchestrator generator yielded a non-Task object')
            self._previous_task = next_task

    def set_complete(
        self,
        result: Any,
        status: pb.OrchestrationStatus,
        is_result_encoded: bool = False,
    ):
        if self._is_complete:
            return

        self._is_complete = True
        self._completion_status = status
        self._pending_actions.clear()  # Cancel any pending actions

        self._result = result
        result_json: Optional[str] = None
        if result is not None:
            result_json = result if is_result_encoded else shared.to_json(result)
        action = ph.new_complete_workflow_action(
            self.next_sequence_number(),
            status,
            result_json,
            router=pb.TaskRouter(sourceAppID=self._app_id) if self._app_id else None,
        )
        self._pending_actions[action.id] = action

    def set_failed(self, ex: Exception):
        if self._is_complete:
            return

        self._is_complete = True
        self._pending_actions.clear()  # Cancel any pending actions
        self._completion_status = pb.ORCHESTRATION_STATUS_FAILED

        action = ph.new_complete_workflow_action(
            self.next_sequence_number(),
            pb.ORCHESTRATION_STATUS_FAILED,
            None,
            ph.new_failure_details(ex),
            router=pb.TaskRouter(sourceAppID=self._app_id) if self._app_id else None,
        )
        self._pending_actions[action.id] = action

    def set_version_not_registered(self):
        self._pending_actions.clear()
        self._completion_status = pb.ORCHESTRATION_STATUS_STALLED
        action = ph.new_workflow_version_not_available_action(self.next_sequence_number())
        self._pending_actions[action.id] = action

    def set_continued_as_new(self, new_input: Any, save_events: bool):
        if self._is_complete:
            return

        self._is_complete = True
        self._pending_actions.clear()  # Cancel any pending actions
        self._completion_status = pb.ORCHESTRATION_STATUS_CONTINUED_AS_NEW
        self._new_input = new_input
        self._save_events = save_events

    def get_actions(self) -> list[pb.WorkflowAction]:
        if self._completion_status == pb.ORCHESTRATION_STATUS_CONTINUED_AS_NEW:
            # When continuing-as-new, we only return a single completion action.
            carryover_events: Optional[list[pb.HistoryEvent]] = None
            if self._save_events:
                carryover_events = []
                # We need to save the current set of pending events so that they can be
                # replayed when the new instance starts.
                for event_name, values in self._received_events.items():
                    for event_value in values:
                        encoded_value = shared.to_json(event_value) if event_value else None
                        carryover_events.append(
                            ph.new_event_raised_event(event_name, encoded_value)
                        )
            action = ph.new_complete_workflow_action(
                self.next_sequence_number(),
                pb.ORCHESTRATION_STATUS_CONTINUED_AS_NEW,
                result=shared.to_json(self._new_input) if self._new_input is not None else None,
                failure_details=None,
                carryover_events=carryover_events,
                router=pb.TaskRouter(sourceAppID=self._app_id) if self._app_id else None,
            )
            return [action]
        else:
            return list(self._pending_actions.values())

    def next_sequence_number(self) -> int:
        self._sequence_number += 1
        return self._sequence_number

    def _drop_optional_pending_at(self, action_id: int) -> bool:
        """Drop the pending optional timer action at ``action_id`` and shift every
        pending action and pending task with id greater than ``action_id`` down by
        one, also decrementing the sequence counter.

        Returns True if the action at ``action_id`` was an optional timer and was
        dropped; False otherwise (caller should fall through to the normal
        non-determinism error path).

        This preserves sequence-id determinism when replaying a pre-patch history
        where an indefinite wait_for_external_event did not reserve a sequence
        number for its optional timer.
        """
        action = self._pending_actions.get(action_id)
        if action is None or not ph.is_optional_timer_action(action):
            return False

        del self._pending_actions[action_id]
        self._pending_tasks.pop(action_id, None)

        # Shift every id > action_id down by one.
        higher_action_ids = sorted(k for k in self._pending_actions if k > action_id)
        for old_id in higher_action_ids:
            a = self._pending_actions.pop(old_id)
            a.id = old_id - 1
            self._pending_actions[old_id - 1] = a
        higher_task_ids = sorted(k for k in self._pending_tasks if k > action_id)
        for old_id in higher_task_ids:
            t = self._pending_tasks.pop(old_id)
            self._pending_tasks[old_id - 1] = t

        self._sequence_number -= 1
        return True

    @property
    def app_id(self) -> str:
        return self._app_id

    @property
    def instance_id(self) -> str:
        return self._instance_id

    @property
    def current_utc_datetime(self) -> datetime:
        return self._current_utc_datetime

    @current_utc_datetime.setter
    def current_utc_datetime(self, value: datetime):
        self._current_utc_datetime = value

    @property
    def is_replaying(self) -> bool:
        return self._is_replaying

    def new_guid(self) -> uuid.UUID:
        # Call the mixin implementation directly because ``super().new_guid()``
        # first resolves to the abstract method ``OrchestrationContext.new_guid()``,
        # which returns ``None``.
        return deterministic.DeterministicContextMixin.new_guid(self)

    def set_custom_status(self, custom_status: str) -> None:
        if custom_status is not None and not isinstance(custom_status, str):
            warnings.warn(
                'Passing a non-str value to set_custom_status is deprecated and will be '
                'removed in a future version. Serialize your value to a JSON string before calling.',
                DeprecationWarning,
                stacklevel=2,
            )
            self._encoded_custom_status = shared.to_json(custom_status)
        else:
            self._encoded_custom_status = custom_status

    def create_timer(self, fire_at: Union[datetime, timedelta]) -> task.Task:
        return self.create_timer_internal(
            fire_at,
            origin=pb.TimerOriginCreateTimer(),
        )

    def create_timer_internal(
        self,
        fire_at: Union[datetime, timedelta, timestamp_pb2.Timestamp],
        retryable_task: Optional[task.RetryableTask] = None,
        origin: Optional[ph.TimerOrigin] = None,
    ) -> task.TimerTask:
        id = self.next_sequence_number()
        if isinstance(fire_at, timedelta):
            fire_at = self.current_utc_datetime + fire_at
        # Normalize timezone-aware datetimes to naive UTC so they can be safely
        # compared with current_utc_datetime (which is always naive UTC). A
        # tzinfo whose utcoffset() is None is still naive and must be left as-is
        # (calling astimezone() on it would raise ValueError).
        if isinstance(fire_at, datetime) and fire_at.utcoffset() is not None:
            fire_at = fire_at.astimezone(timezone.utc).replace(tzinfo=None)
        action = ph.new_create_timer_action(id, fire_at, origin=origin)
        self._pending_actions[id] = action

        timer_task: task.TimerTask = task.TimerTask()
        if retryable_task is not None:
            timer_task.set_retryable_parent(retryable_task)
        self._pending_tasks[id] = timer_task
        return timer_task

    def call_activity(
        self,
        activity: Union[task.Activity[TInput, TOutput], str],
        *,
        input: Optional[TInput] = None,
        retry_policy: Optional[task.RetryPolicy] = None,
        app_id: Optional[str] = None,
        propagation: Optional[PropagationScope] = None,
    ) -> task.Task[TOutput]:
        id = self.next_sequence_number()
        task_execution_id = str(self.new_guid())

        self.call_activity_function_helper(
            id,
            activity,
            input=input,
            retry_policy=retry_policy,
            is_sub_orch=False,
            app_id=app_id,
            task_execution_id=task_execution_id,
            propagation=propagation,
        )
        return self._pending_tasks.get(id, task.CompletableTask())

    def call_sub_orchestrator(
        self,
        orchestrator: Union[task.Orchestrator[TInput, TOutput], str],
        *,
        input: Optional[TInput] = None,
        instance_id: Optional[str] = None,
        retry_policy: Optional[task.RetryPolicy] = None,
        app_id: Optional[str] = None,
        propagation: Optional[PropagationScope] = None,
    ) -> task.Task[TOutput]:
        id = self.next_sequence_number()
        if isinstance(orchestrator, str):
            orchestrator_name = orchestrator
        else:
            orchestrator_name = task.get_name(orchestrator)
        self.call_activity_function_helper(
            id,
            orchestrator_name,
            input=input,
            retry_policy=retry_policy,
            is_sub_orch=True,
            instance_id=instance_id,
            app_id=app_id,
            propagation=propagation,
        )
        return self._pending_tasks.get(id, task.CompletableTask())

    def call_activity_function_helper(
        self,
        id: Optional[int],
        activity_function: Union[task.Activity[TInput, TOutput], str],
        *,
        input: Optional[TInput] = None,
        retry_policy: Optional[task.RetryPolicy] = None,
        is_sub_orch: bool = False,
        instance_id: Optional[str] = None,
        fn_task: Optional[task.CompletableTask[TOutput]] = None,
        app_id: Optional[str] = None,
        task_execution_id: str = '',
        propagation: Optional[PropagationScope] = None,
    ):
        if id is None:
            id = self.next_sequence_number()

        router = pb.TaskRouter()
        if self._app_id is not None:
            router.sourceAppID = self._app_id
        if app_id is not None:
            router.targetAppID = app_id

        if fn_task is None:
            encoded_input = shared.to_json(input) if input is not None else None
        else:
            # When retrying, input is already encoded as a string (or None).
            encoded_input = str(input) if input is not None else None
        propagation_scope = propagation.value if propagation is not None else None
        if not is_sub_orch:
            name = (
                activity_function
                if isinstance(activity_function, str)
                else task.get_name(activity_function)
            )
            action = ph.new_schedule_task_action(
                id,
                name,
                encoded_input,
                router,
                task_execution_id=task_execution_id,
                propagation_scope=propagation_scope,
            )
        else:
            if instance_id is None:
                # Create a deteministic instance ID based on the parent instance ID
                instance_id = f'{self.instance_id}:{id:04x}'
            if not isinstance(activity_function, str):
                raise ValueError('Orchestrator function name must be a string')
            action = ph.new_create_child_workflow_action(
                id,
                activity_function,
                instance_id,
                encoded_input,
                router,
                propagation_scope=propagation_scope,
            )
        self._pending_actions[id] = action

        if fn_task is None:
            if retry_policy is None:
                fn_task = task.CompletableTask[TOutput]()
            else:
                fn_task = task.RetryableTask[TOutput](
                    retry_policy=retry_policy,
                    start_time=self.current_utc_datetime,
                    is_sub_orch=is_sub_orch,
                    task_name=name if not is_sub_orch else activity_function,
                    encoded_input=encoded_input,
                    task_execution_id=task_execution_id,
                    instance_id=instance_id,
                    app_id=app_id,
                    propagation=propagation,
                )
        self._pending_tasks[id] = fn_task

    def wait_for_external_event(
        self,
        name: str,
        *,
        timeout: Optional[Union[datetime, timedelta]] = None,
    ) -> task.Task:
        # Check to see if this event has already been received, in which case we
        # can return it immediately. Otherwise, record out intent to receive an
        # event with the given name so that we can resume the generator when it
        # arrives. If there are multiple events with the same name, we return
        # them in the order they were received.
        external_event_task: task.CompletableTask = task.CompletableTask()
        event_name = name.casefold()
        event_list = self._received_events.get(event_name, None)
        if event_list:
            event_data = event_list.pop(0)
            if not event_list:
                del self._received_events[event_name]
            external_event_task.complete(event_data)
        else:
            task_list = self._pending_events.get(event_name, None)
            if not task_list:
                task_list = []
                self._pending_events[event_name] = task_list
            task_list.append(external_event_task)

        if external_event_task.is_complete:
            return external_event_task

        # Three timeout shapes:
        #   - timedelta(0):     immediately-canceled task (no timer)
        #   - positive:         normal TimerOriginExternalEvent timer
        #   - None or negative: indefinite wait — an OPTIONAL timer is scheduled
        #                       with a sentinel fireAt. See ph.OPTIONAL_TIMER_FIRE_AT
        #                       and the replay-shift logic for how older histories
        #                       (which didn't schedule the timer) are tolerated.
        if isinstance(timeout, timedelta) and timeout == timedelta(0):
            # Remove the task we just registered in _pending_events so the event
            # doesn't try to complete it later.
            pending = self._pending_events.get(event_name)
            if pending and external_event_task in pending:
                pending.remove(external_event_task)
                if not pending:
                    del self._pending_events[event_name]
            external_event_task.cancel(
                TimeoutError(
                    f'Wait for external event {name!r} canceled immediately due to zero timeout'
                )
            )
            return external_event_task

        is_indefinite = timeout is None or (
            isinstance(timeout, timedelta) and timeout < timedelta(0)
        )
        fire_at: Union[datetime, timedelta, timestamp_pb2.Timestamp]
        if is_indefinite:
            fire_at = ph.OPTIONAL_TIMER_FIRE_AT
        else:
            # Narrowed by ``is_indefinite``: timeout is a positive timedelta or a datetime here.
            assert timeout is not None
            fire_at = timeout

        timer_task = self.create_timer_internal(
            fire_at,
            origin=pb.TimerOriginExternalEvent(name=name),
        )

        def _unregister_stale_event_task() -> None:
            """Remove the event task from _pending_events so late eventRaised
            messages are buffered instead of consumed by this timed-out waiter."""
            pending = self._pending_events.get(event_name)
            if pending and external_event_task in pending:
                pending.remove(external_event_task)
                if not pending:
                    del self._pending_events[event_name]

        return task.ExternalEventWithTimeoutTask(
            external_event_task,
            timer_task,
            event_name=name,
            timeout=None if is_indefinite else timeout,
            on_timeout=_unregister_stale_event_task,
        )

    def continue_as_new(self, new_input, *, save_events: bool = False) -> None:
        if self._is_complete:
            return

        self.set_continued_as_new(new_input, save_events)

    def is_patched(self, patch_name: str) -> bool:
        is_patched = self._is_patched(patch_name)
        if is_patched:
            self._encountered_patches.append(patch_name)
        return is_patched

    def _is_patched(self, patch_name: str) -> bool:
        if patch_name in self._applied_patches:
            return self._applied_patches[patch_name]
        if patch_name in self._history_patches:
            self._applied_patches[patch_name] = True
            return True

        if self._is_replaying:
            self._applied_patches[patch_name] = False
            return False

        self._applied_patches[patch_name] = True
        return True


class ExecutionResults:
    actions: list[pb.WorkflowAction]
    encoded_custom_status: Optional[str]
    version_name: Optional[str]
    patches: Optional[list[str]]

    def __init__(
        self,
        actions: list[pb.WorkflowAction],
        encoded_custom_status: Optional[str],
        version_name: Optional[str] = None,
        patches: Optional[list[str]] = None,
    ):
        self.actions = actions
        self.encoded_custom_status = encoded_custom_status
        self.version_name = version_name
        self.patches = patches


class _OrchestrationExecutor:
    _generator: Optional[task.Orchestrator] = None

    def __init__(self, registry: _Registry, logger: logging.Logger):
        self._registry = registry
        self._logger = logger
        self._is_suspended = False
        self._suspended_events: list[pb.HistoryEvent] = []

    def execute(
        self,
        instance_id: str,
        old_events: Sequence[pb.HistoryEvent],
        new_events: Sequence[pb.HistoryEvent],
        propagated_history: Optional[PropagatedHistory] = None,
    ) -> ExecutionResults:
        if not new_events:
            raise task.WorkflowStateError(
                'The new history event list must have at least one event in it.'
            )

        ctx = _RuntimeOrchestrationContext(instance_id)
        ctx.set_propagated_history(propagated_history)
        try:
            # Rebuild local state by replaying old history into the orchestrator function
            self._logger.debug(
                f'{instance_id}: Rebuilding local state with {len(old_events)} history event...'
            )
            ctx._is_replaying = True
            for old_event in old_events:
                self.process_event(ctx, old_event)

            # Get new actions by executing newly received events into the orchestrator function
            if self._logger.level <= logging.DEBUG:
                summary = _get_new_event_summary(new_events)
                self._logger.debug(
                    f'{instance_id}: Processing {len(new_events)} new event(s): {summary}'
                )
            ctx._is_replaying = False
            for new_event in new_events:
                self.process_event(ctx, new_event)

        except VersionNotRegisteredException:
            ctx.set_version_not_registered()
        except Exception as ex:
            # Unhandled exceptions fail the orchestration
            ctx.set_failed(ex)

        if not ctx._is_complete:
            task_count = len(ctx._pending_tasks)
            event_count = len(ctx._pending_events)
            self._logger.info(
                f'{instance_id}: Orchestrator yielded with {task_count} task(s) and {event_count} event(s) outstanding.'
            )
        elif (
            ctx._completion_status
            and ctx._completion_status is not pb.ORCHESTRATION_STATUS_CONTINUED_AS_NEW
        ):
            completion_status_str = ph.get_orchestration_status_str(ctx._completion_status)
            self._logger.info(
                f'{instance_id}: Orchestration completed with status: {completion_status_str}'
            )

        actions = ctx.get_actions()
        if self._logger.level <= logging.DEBUG:
            self._logger.debug(
                f'{instance_id}: Returning {len(actions)} action(s): {_get_action_summary(actions)}'
            )
        return ExecutionResults(
            actions=actions,
            encoded_custom_status=ctx._encoded_custom_status,
            version_name=getattr(ctx, '_version_name', None),
            patches=ctx._encountered_patches,
        )

    def _log_unexpected_event(
        self, ctx: _RuntimeOrchestrationContext, event_name: str, event_id: int
    ) -> None:
        """Logs an unexpected history event, once per execution.

        A single work item can carry the same unexpected event many times, so
        logging every occurrence floods the caller's logs with identical lines.

        Args:
            ctx: The orchestration context the event belongs to.
            event_name: Name of the history event field, as sent by the sidecar.
            event_id: Id of the task or timer the event refers to.
        """
        if ctx.is_replaying:
            return
        if (event_name, event_id) in ctx._reported_unexpected_events:
            return
        ctx._reported_unexpected_events.add((event_name, event_id))
        self._logger.warning(
            f'{ctx.instance_id}: Ignoring unexpected {event_name} event with ID = {event_id}.'
        )

    def process_event(self, ctx: _RuntimeOrchestrationContext, event: pb.HistoryEvent) -> None:
        if self._is_suspended and _is_suspendable(event):
            # We are suspended, so we need to buffer this event until we are resumed
            self._suspended_events.append(event)
            return

        # CONSIDER: change to a switch statement with event.WhichOneof("eventType")
        try:
            if event.HasField('workflowStarted'):
                ctx.current_utc_datetime = event.timestamp.ToDatetime()
                if event.workflowStarted.version:
                    if event.workflowStarted.version.name:
                        ctx._orchestrator_version_name = event.workflowStarted.version.name
                    for patch in event.workflowStarted.version.patches:
                        ctx._history_patches[patch] = True
            elif event.HasField('executionStarted'):
                if event.router.targetAppID:
                    ctx._app_id = event.router.targetAppID
                else:
                    ctx._app_id = event.router.sourceAppID

                version_name = None
                if ctx._orchestrator_version_name:
                    version_name = ctx._orchestrator_version_name

                # TODO: Check if we already started the orchestration
                fn, version_used = self._registry.get_orchestrator(
                    event.executionStarted.name, version_name=version_name
                )

                if fn is None:
                    raise OrchestratorNotRegisteredError(
                        f"A '{event.executionStarted.name}' orchestrator was not registered."
                    )

                if version_used is not None:
                    ctx._version_name = version_used

                # deserialize the input, if any
                input = None
                if (
                    event.executionStarted.input is not None
                    and event.executionStarted.input.value != ''
                ):
                    input = shared.from_json(event.executionStarted.input.value)

                result = fn(ctx, input)  # this does not execute the generator, only creates it
                if isinstance(result, GeneratorType):
                    # Start the orchestrator's generator function
                    ctx.run(result)
                else:
                    # This is an orchestrator that doesn't schedule any tasks
                    ctx.set_complete(result, pb.ORCHESTRATION_STATUS_COMPLETED)
            elif event.HasField('timerCreated'):
                # This history event confirms that the timer was successfully scheduled.
                # Remove the timerCreated event from the pending action list so we don't schedule it again.
                timer_id = event.eventId
                # Asymmetric case: pending is an optional timer but the incoming
                # TimerCreated is a different (non-optional) timer — e.g., a user
                # CreateTimer emitted by pre-patch code right after an indefinite
                # wait_for_external_event. Drop the optional and shift so the
                # real timer matches at the same id.
                pending = ctx._pending_actions.get(timer_id)
                if (
                    pending is not None
                    and ph.is_optional_timer_action(pending)
                    and not ph.is_optional_timer_event(event)
                ):
                    ctx._drop_optional_pending_at(timer_id)
                    pending = ctx._pending_actions.get(timer_id)
                # Reverse asymmetric: the incoming TimerCreated is an optional timer
                # from an older code version, but the current code has a different
                # action at this id (or none at all). This happens when a patch adds
                # new actions before the wait_for_external_event that originally
                # produced the timer. Silently drop the stale optional event; the
                # pending action stays in place to match its own future event.
                if ph.is_optional_timer_event(event) and (
                    pending is None or not ph.is_optional_timer_action(pending)
                ):
                    return
                action = ctx._pending_actions.pop(timer_id, None)
                if not action:
                    raise _get_non_determinism_error(timer_id, task.get_name(ctx.create_timer))
                elif not action.HasField('createTimer'):
                    expected_method_name = task.get_name(ctx.create_timer)
                    raise _get_wrong_action_type_error(timer_id, expected_method_name, action)
            elif event.HasField('timerFired'):
                timer_id = event.timerFired.timerId
                timer_task = ctx._pending_tasks.pop(timer_id, None)
                if not timer_task:
                    # TODO: Should this be an error? When would it ever happen?
                    self._log_unexpected_event(ctx, 'timerFired', timer_id)
                    return
                timer_task.complete(None)
                if timer_task._retryable_parent is not None:
                    retryable = timer_task._retryable_parent

                    ctx.call_activity_function_helper(
                        id=None,  # Get a new sequence number
                        activity_function=retryable._task_name,
                        input=retryable._encoded_input,
                        retry_policy=retryable._retry_policy,
                        is_sub_orch=retryable._is_sub_orch,
                        instance_id=retryable._instance_id,
                        fn_task=retryable,
                        app_id=retryable._app_id,
                        task_execution_id=retryable._task_execution_id,
                        propagation=retryable._propagation,
                    )
                else:
                    ctx.resume()
            elif event.HasField('taskScheduled'):
                # This history event confirms that the activity execution was successfully scheduled.
                # Remove the taskScheduled event from the pending action list so we don't schedule it again.
                task_id = event.eventId
                # If the pending action at this id is an optional timer from an
                # indefinite wait_for_external_event that wasn't present in the
                # pre-patch history, drop it and shift so this schedule matches.
                if task_id in ctx._pending_actions and ph.is_optional_timer_action(
                    ctx._pending_actions[task_id]
                ):
                    ctx._drop_optional_pending_at(task_id)
                action = ctx._pending_actions.pop(task_id, None)
                activity_task = ctx._pending_tasks.get(task_id, None)
                if not action:
                    raise _get_non_determinism_error(task_id, task.get_name(ctx.call_activity))
                elif not action.HasField('scheduleTask'):
                    expected_method_name = task.get_name(ctx.call_activity)
                    raise _get_wrong_action_type_error(task_id, expected_method_name, action)
                elif action.scheduleTask.name != event.taskScheduled.name:
                    raise _get_wrong_action_name_error(
                        task_id,
                        method_name=task.get_name(ctx.call_activity),
                        expected_task_name=event.taskScheduled.name,
                        actual_task_name=action.scheduleTask.name,
                    )
            elif event.HasField('taskCompleted'):
                # This history event contains the result of a completed activity task.
                task_id = event.taskCompleted.taskScheduledId
                activity_task = ctx._pending_tasks.pop(task_id, None)
                if not activity_task:
                    # TODO: Should this be an error? When would it ever happen?
                    self._log_unexpected_event(ctx, 'taskCompleted', task_id)
                    return
                result = None
                if not ph.is_empty(event.taskCompleted.result):
                    result = shared.from_json(event.taskCompleted.result.value)
                activity_task.complete(result)
                ctx.resume()
            elif event.HasField('taskFailed'):
                task_id = event.taskFailed.taskScheduledId
                activity_task = ctx._pending_tasks.pop(task_id, None)
                if not activity_task:
                    # TODO: Should this be an error? When would it ever happen?
                    self._log_unexpected_event(ctx, 'taskFailed', task_id)
                    return

                if isinstance(activity_task, task.RetryableTask):
                    if activity_task._retry_policy is not None:
                        # Check for non-retryable errors by type name
                        if task.is_error_non_retryable(
                            event.taskFailed.failureDetails.errorType, activity_task._retry_policy
                        ):
                            activity_task.fail(
                                f'{ctx.instance_id}: Activity task #{task_id} failed: {event.taskFailed.failureDetails.errorMessage}',
                                event.taskFailed.failureDetails,
                            )
                            ctx.resume()
                        else:
                            next_delay = activity_task.compute_next_delay()
                            if next_delay is None:
                                activity_task.fail(
                                    f'{ctx.instance_id}: Activity task #{task_id} failed: {event.taskFailed.failureDetails.errorMessage}',
                                    event.taskFailed.failureDetails,
                                )
                                ctx.resume()
                            else:
                                activity_task.increment_attempt_count()
                                ctx.create_timer_internal(
                                    next_delay,
                                    activity_task,
                                    origin=pb.TimerOriginActivityRetry(
                                        taskExecutionId=activity_task._task_execution_id,
                                    ),
                                )
                elif isinstance(activity_task, task.CompletableTask):
                    activity_task.fail(
                        f'{ctx.instance_id}: Activity task #{task_id} failed: {event.taskFailed.failureDetails.errorMessage}',
                        event.taskFailed.failureDetails,
                    )
                    ctx.resume()
                else:
                    raise TypeError('Unexpected task type')
            elif event.HasField('childWorkflowInstanceCreated'):
                # This history event confirms that the sub-orchestration execution was successfully scheduled.
                # Remove the childWorkflowInstanceCreated event from the pending action list so we don't schedule it again.
                task_id = event.eventId
                # If the pending action at this id is an optional timer, drop+shift.
                if task_id in ctx._pending_actions and ph.is_optional_timer_action(
                    ctx._pending_actions[task_id]
                ):
                    ctx._drop_optional_pending_at(task_id)
                action = ctx._pending_actions.pop(task_id, None)
                if not action:
                    raise _get_non_determinism_error(
                        task_id, task.get_name(ctx.call_sub_orchestrator)
                    )
                elif not action.HasField('createChildWorkflow'):
                    expected_method_name = task.get_name(ctx.call_sub_orchestrator)
                    raise _get_wrong_action_type_error(task_id, expected_method_name, action)
                elif action.createChildWorkflow.name != event.childWorkflowInstanceCreated.name:
                    raise _get_wrong_action_name_error(
                        task_id,
                        method_name=task.get_name(ctx.call_sub_orchestrator),
                        expected_task_name=event.childWorkflowInstanceCreated.name,
                        actual_task_name=action.createChildWorkflow.name,
                    )
            elif event.HasField('childWorkflowInstanceCompleted'):
                task_id = event.childWorkflowInstanceCompleted.taskScheduledId
                sub_orch_task = ctx._pending_tasks.pop(task_id, None)
                if not sub_orch_task:
                    # TODO: Should this be an error? When would it ever happen?
                    self._log_unexpected_event(ctx, 'childWorkflowInstanceCompleted', task_id)
                    return
                result = None
                if not ph.is_empty(event.childWorkflowInstanceCompleted.result):
                    result = shared.from_json(event.childWorkflowInstanceCompleted.result.value)
                sub_orch_task.complete(result)
                ctx.resume()
            elif event.HasField('childWorkflowInstanceFailed'):
                failedEvent = event.childWorkflowInstanceFailed
                task_id = failedEvent.taskScheduledId
                sub_orch_task = ctx._pending_tasks.pop(task_id, None)
                if not sub_orch_task:
                    # TODO: Should this be an error? When would it ever happen?
                    self._log_unexpected_event(ctx, 'childWorkflowInstanceFailed', task_id)
                    return
                if isinstance(sub_orch_task, task.RetryableTask):
                    if sub_orch_task._retry_policy is not None:
                        # Check for non-retryable errors by type name
                        if task.is_error_non_retryable(
                            failedEvent.failureDetails.errorType, sub_orch_task._retry_policy
                        ):
                            sub_orch_task.fail(
                                f'Sub-orchestration task #{task_id} failed: {failedEvent.failureDetails.errorMessage}',
                                failedEvent.failureDetails,
                            )
                            ctx.resume()
                        else:
                            next_delay = sub_orch_task.compute_next_delay()
                            if next_delay is None:
                                sub_orch_task.fail(
                                    f'Sub-orchestration task #{task_id} failed: {failedEvent.failureDetails.errorMessage}',
                                    failedEvent.failureDetails,
                                )
                                ctx.resume()
                            else:
                                sub_orch_task.increment_attempt_count()
                                ctx.create_timer_internal(
                                    next_delay,
                                    sub_orch_task,
                                    origin=pb.TimerOriginChildWorkflowRetry(
                                        instanceId=sub_orch_task._instance_id,
                                    ),
                                )
                elif isinstance(sub_orch_task, task.CompletableTask):
                    sub_orch_task.fail(
                        f'Sub-orchestration task #{task_id} failed: {failedEvent.failureDetails.errorMessage}',
                        failedEvent.failureDetails,
                    )
                    ctx.resume()
                else:
                    raise TypeError('Unexpected sub-orchestration task type')
            elif event.HasField('eventRaised'):
                # event names are case-insensitive
                event_name = event.eventRaised.name.casefold()
                if not ctx.is_replaying:
                    self._logger.info(f'{ctx.instance_id} Event raised: {event_name}')
                task_list = ctx._pending_events.get(event_name, None)
                decoded_result: Optional[Any] = None
                if task_list:
                    event_task = task_list.pop(0)
                    if not ph.is_empty(event.eventRaised.input):
                        decoded_result = shared.from_json(event.eventRaised.input.value)
                    event_task.complete(decoded_result)
                    if not task_list:
                        del ctx._pending_events[event_name]
                    ctx.resume()
                else:
                    # buffer the event
                    event_list = ctx._received_events.get(event_name, None)
                    if not event_list:
                        event_list = []
                        ctx._received_events[event_name] = event_list
                    if not ph.is_empty(event.eventRaised.input):
                        decoded_result = shared.from_json(event.eventRaised.input.value)
                    event_list.append(decoded_result)
                    if not ctx.is_replaying:
                        self._logger.info(
                            f"{ctx.instance_id}: Event '{event_name}' has been buffered as there are no tasks waiting for it."
                        )
            elif event.HasField('executionSuspended'):
                if not self._is_suspended and not ctx.is_replaying:
                    self._logger.info(f'{ctx.instance_id}: Execution suspended.')
                self._is_suspended = True
            elif event.HasField('executionResumed') and self._is_suspended:
                if not ctx.is_replaying:
                    self._logger.info(f'{ctx.instance_id}: Resuming execution.')
                self._is_suspended = False
                for e in self._suspended_events:
                    self.process_event(ctx, e)
                self._suspended_events = []
            elif event.HasField('executionTerminated'):
                if not ctx.is_replaying:
                    self._logger.info(f'{ctx.instance_id}: Execution terminating.')
                encoded_output = (
                    event.executionTerminated.input.value
                    if not ph.is_empty(event.executionTerminated.input)
                    else None
                )
                ctx.set_complete(
                    encoded_output,
                    pb.ORCHESTRATION_STATUS_TERMINATED,
                    is_result_encoded=True,
                )
            elif event.HasField('executionStalled'):
                # Nothing to do
                pass
            else:
                eventType = event.WhichOneof('eventType')
                raise task.WorkflowStateError(
                    f"Don't know how to handle event of type '{eventType}'"
                )
        except StopIteration as generatorStopped:
            # The orchestrator generator function completed
            ctx.set_complete(generatorStopped.value, pb.ORCHESTRATION_STATUS_COMPLETED)


class _ActivityExecutor:
    def __init__(self, logger: logging.Logger):
        self._logger = logger

    def _resolve(
        self,
        fn: task.Activity | None,
        orchestration_id: str,
        name: str,
        task_id: int,
        encoded_input: str | None,
        task_execution_id: str,
        propagated_history: PropagatedHistory | None,
    ) -> tuple[task.Activity, task.ActivityContext, Any]:
        """Validate ``fn`` and build its ``(fn, ctx, input)`` call args."""
        self._logger.debug(f"{orchestration_id}/{task_id}: Executing activity '{name}'...")
        if fn is None:
            raise ActivityNotRegisteredError(
                f"Activity function named '{name}' was not registered!"
            )
        activity_input = shared.from_json(encoded_input) if encoded_input else None
        ctx = task.ActivityContext(
            orchestration_id,
            task_id,
            task_execution_id,
            propagated_history=propagated_history,
        )
        return fn, ctx, activity_input

    def _encode_output(
        self, orchestration_id: str, name: str, task_id: int, activity_output: Any
    ) -> str | None:
        encoded_output = shared.to_json(activity_output) if activity_output is not None else None
        chars = len(encoded_output) if encoded_output else 0
        self._logger.debug(
            f"{orchestration_id}/{task_id}: Activity '{name}' completed successfully with {chars} char(s) of encoded output."
        )
        return encoded_output

    def execute(
        self,
        fn: task.Activity | None,
        orchestration_id: str,
        name: str,
        task_id: int,
        encoded_input: str | None,
        task_execution_id: str = '',
        propagated_history: PropagatedHistory | None = None,
    ) -> str | None:
        """Run a sync activity function and return the serialized result, if any.

        Raises ``RuntimeError`` if the activity returns a coroutine, which happens when
        ``is_async_callable`` fails to detect an async callable at registration.
        """
        resolved_fn, ctx, activity_input = self._resolve(
            fn,
            orchestration_id,
            name,
            task_id,
            encoded_input,
            task_execution_id,
            propagated_history,
        )
        activity_output = resolved_fn(ctx, activity_input)
        if inspect.iscoroutine(activity_output):
            activity_output.close()
            raise RuntimeError(
                f"Activity '{name}' returned a coroutine on the sync path. "
                f'Declare it with ``async def``, or if it already is, ensure any decorator '
                f'wrapping it uses ``@functools.wraps(fn)`` so the runtime can detect the '
                f'underlying async function.'
            )
        return self._encode_output(orchestration_id, name, task_id, activity_output)

    async def execute_async(
        self,
        fn: task.Activity,
        orchestration_id: str,
        name: str,
        task_id: int,
        encoded_input: str | None,
        task_execution_id: str = '',
        propagated_history: PropagatedHistory | None = None,
    ) -> str | None:
        """Await a coroutine activity function and return the serialized result, if any."""
        resolved_fn, ctx, activity_input = self._resolve(
            fn,
            orchestration_id,
            name,
            task_id,
            encoded_input,
            task_execution_id,
            propagated_history,
        )
        activity_output = await resolved_fn(ctx, activity_input)
        return self._encode_output(orchestration_id, name, task_id, activity_output)


def _get_non_determinism_error(task_id: int, action_name: str) -> task.NonDeterminismError:
    return task.NonDeterminismError(
        f'A previous execution called {action_name} with ID={task_id}, but the current '
        f"execution doesn't have this action with this ID. This problem occurs when either "
        f'the orchestration has non-deterministic logic or if the code was changed after an '
        f'instance of this orchestration already started running.'
    )


def _get_wrong_action_type_error(
    task_id: int, expected_method_name: str, action: pb.WorkflowAction
) -> task.NonDeterminismError:
    unexpected_method_name = _get_method_name_for_action(action)
    return task.NonDeterminismError(
        f'Failed to restore orchestration state due to a history mismatch: A previous execution called '
        f'{expected_method_name} with ID={task_id}, but the current execution is instead trying to call '
        f"{unexpected_method_name} as part of rebuilding it's history. This kind of mismatch can happen if an "
        f'orchestration has non-deterministic logic or if the code was changed after an instance of this '
        f'orchestration already started running.'
    )


def _get_wrong_action_name_error(
    task_id: int, method_name: str, expected_task_name: str, actual_task_name: str
) -> task.NonDeterminismError:
    return task.NonDeterminismError(
        f'Failed to restore orchestration state due to a history mismatch: A previous execution called '
        f"{method_name} with name='{expected_task_name}' and sequence number {task_id}, but the current "
        f"execution is instead trying to call {actual_task_name} as part of rebuilding it's history. "
        f'This kind of mismatch can happen if an orchestration has non-deterministic logic or if the code '
        f'was changed after an instance of this orchestration already started running.'
    )


def _get_method_name_for_action(action: pb.WorkflowAction) -> str:
    action_type = action.WhichOneof('workflowActionType')
    if action_type == 'scheduleTask':
        return task.get_name(task.OrchestrationContext.call_activity)
    elif action_type == 'createTimer':
        return task.get_name(task.OrchestrationContext.create_timer)
    elif action_type == 'createChildWorkflow':
        return task.get_name(task.OrchestrationContext.call_sub_orchestrator)
    # elif action_type == "sendEvent":
    #    return task.get_name(task.OrchestrationContext.send_event)
    else:
        raise NotImplementedError(f"Action type '{action_type}' not supported!")


def _get_new_event_summary(new_events: Sequence[pb.HistoryEvent]) -> str:
    """Returns a summary of the new events that can be used for logging."""
    if not new_events:
        return '[]'
    elif len(new_events) == 1:
        return f'[{new_events[0].WhichOneof("eventType")}]'
    else:
        counts: dict[str, int] = {}
        for event in new_events:
            event_type = event.WhichOneof('eventType')
            counts[event_type] = counts.get(event_type, 0) + 1
        return f'[{", ".join(f"{name}={count}" for name, count in counts.items())}]'


def _get_action_summary(new_actions: Sequence[pb.WorkflowAction]) -> str:
    """Returns a summary of the new actions that can be used for logging."""
    if not new_actions:
        return '[]'
    elif len(new_actions) == 1:
        return f'[{new_actions[0].WhichOneof("workflowActionType")}]'
    else:
        counts: dict[str, int] = {}
        for action in new_actions:
            action_type = action.WhichOneof('workflowActionType')
            counts[action_type] = counts.get(action_type, 0) + 1
        return f'[{", ".join(f"{name}={count}" for name, count in counts.items())}]'


def _is_suspendable(event: pb.HistoryEvent) -> bool:
    """Returns true if the event is one that can be suspended and resumed."""
    return event.WhichOneof('eventType') not in [
        'executionResumed',
        'executionTerminated',
    ]


# A queued work item: the callable and the arguments it is called with.
_WorkItem = tuple[Callable[..., Any], tuple[Any, ...], dict[str, Any]]


class _AsyncWorkerManager:
    def __init__(self, concurrency_options: ConcurrencyOptions, logger: logging.Logger):
        self.concurrency_options = concurrency_options
        self.activity_semaphore = None
        self.orchestration_semaphore = None
        # Don't create queues here - defer until we have an event loop
        self.activity_queue: Optional[asyncio.Queue] = None
        self.orchestration_queue: Optional[asyncio.Queue] = None
        self._queue_event_loop: Optional[asyncio.AbstractEventLoop] = None
        # Store work items when no event loop is available
        self._pending_activity_work: list = []
        self._pending_orchestration_work: list = []
        self.thread_pool = ThreadPoolExecutor(
            max_workers=concurrency_options.maximum_thread_pool_workers,
            thread_name_prefix='DurableTask',
        )
        # Orchestrations get their own pool: an activity that schedules a workflow
        # blocks until that workflow's first orchestration work item has run here,
        # so sharing the activity pool deadlocks once activities hold every thread.
        self.orchestration_thread_pool = ThreadPoolExecutor(
            max_workers=concurrency_options.maximum_thread_pool_workers,
            thread_name_prefix='DurableTask-Orchestration',
        )
        self._shutdown = False
        self._logger = logger

    def _ensure_queues_for_current_loop(self):
        """Ensure queues are bound to the current event loop."""
        try:
            current_loop = asyncio.get_running_loop()
            if current_loop.is_closed():
                return
        except RuntimeError as e:
            self._logger.exception(f'Failed to get event loop {e}')
            # No event loop running, can't create queues
            return

        # Check if queues are already properly set up for current loop
        if self._queue_event_loop is current_loop:
            if self.activity_queue is not None and self.orchestration_queue is not None:
                # Queues are already bound to the current loop and exist
                return

        # Need to recreate queues for the current event loop
        # First, preserve any existing work items
        existing_activity_items = []
        existing_orchestration_items = []

        if self.activity_queue is not None:
            try:
                while not self.activity_queue.empty():
                    existing_activity_items.append(self.activity_queue.get_nowait())
            except Exception as e:
                self._logger.debug(f'Failed to append to the activity queue {e}')
                pass

        if self.orchestration_queue is not None:
            try:
                while not self.orchestration_queue.empty():
                    existing_orchestration_items.append(self.orchestration_queue.get_nowait())
            except Exception as e:
                self._logger.debug(f'Failed to append to the orchestration queue {e}')
                pass

        # Create fresh queues for the current event loop
        self.activity_queue = asyncio.Queue()
        self.orchestration_queue = asyncio.Queue()
        self._queue_event_loop = current_loop

        # Restore the work items to the new queues
        for item in existing_activity_items:
            self.activity_queue.put_nowait(item)
        for item in existing_orchestration_items:
            self.orchestration_queue.put_nowait(item)

        # Move pending work items to the queues
        for item in self._pending_activity_work:
            self.activity_queue.put_nowait(item)
        for item in self._pending_orchestration_work:
            self.orchestration_queue.put_nowait(item)

        # Clear the pending work lists
        self._pending_activity_work.clear()
        self._pending_orchestration_work.clear()

    async def run(self):
        # Reset shutdown flag in case this manager is being reused
        self._shutdown = False

        # Ensure queues are properly bound to the current event loop
        self._ensure_queues_for_current_loop()

        # Create semaphores in the current event loop
        self.activity_semaphore = asyncio.Semaphore(
            self.concurrency_options.maximum_concurrent_activity_work_items
        )
        self.orchestration_semaphore = asyncio.Semaphore(
            self.concurrency_options.maximum_concurrent_orchestration_work_items
        )

        # Start background consumers for each work type
        if self.activity_queue is not None and self.orchestration_queue is not None:
            await asyncio.gather(
                self._consume_queue(self.activity_queue, self.activity_semaphore, self.thread_pool),
                self._consume_queue(
                    self.orchestration_queue,
                    self.orchestration_semaphore,
                    self.orchestration_thread_pool,
                ),
            )

    async def _consume_queue(
        self,
        queue: asyncio.Queue[_WorkItem],
        semaphore: asyncio.Semaphore,
        executor: ThreadPoolExecutor,
    ) -> None:
        # List to track running tasks
        running_tasks: set[asyncio.Task] = set()

        try:
            while True:
                # Clean up completed tasks
                done_tasks = {task for task in running_tasks if task.done()}
                running_tasks -= done_tasks

                # Exit if shutdown is set and the queue is empty and no tasks are running
                if self._shutdown and queue.empty() and not running_tasks:
                    break

                try:
                    work = await asyncio.wait_for(queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    # Check for cancellation during timeout and exit while loop if shutting down
                    if self._shutdown:
                        break
                    continue  # otherwise wait for work item to become available and loop again
                except asyncio.CancelledError:
                    # Propagate cancellation
                    raise

                func, args, kwargs = work
                # Create a concurrent task for processing
                task = asyncio.create_task(
                    self._process_work_item(semaphore, queue, executor, func, args, kwargs)
                )
                running_tasks.add(task)
        # handle the cancellation bubbled up from the loop
        except asyncio.CancelledError:
            # Cancel any remaining running tasks
            for task in running_tasks:
                if not task.done():
                    task.cancel()
            # Wait briefly for tasks to cancel, but don't block indefinitely
            if running_tasks:
                await asyncio.gather(*running_tasks, return_exceptions=True)
            raise

    async def _process_work_item(
        self,
        semaphore: asyncio.Semaphore,
        queue: asyncio.Queue[_WorkItem],
        executor: ThreadPoolExecutor,
        func: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> None:
        async with semaphore:
            try:
                await self._run_func_on(executor, func, *args, **kwargs)
            finally:
                queue.task_done()

    async def _run_func(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return await self._run_func_on(self.thread_pool, func, *args, **kwargs)

    async def _run_func_on(
        self, executor: ThreadPoolExecutor, func: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        if is_async_callable(func):
            return await func(*args, **kwargs)
        else:
            loop = asyncio.get_running_loop()
            # Avoid submitting to executor after shutdown
            if getattr(self, '_shutdown', False) and getattr(executor, '_shutdown', False):
                return None
            result = await loop.run_in_executor(executor, lambda: func(*args, **kwargs))
            return result

    def submit_activity(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        work_item: _WorkItem = (func, args, kwargs)
        self._ensure_queues_for_current_loop()
        if self.activity_queue is not None:
            self.activity_queue.put_nowait(work_item)
        else:
            # No event loop running, store in pending list
            self._pending_activity_work.append(work_item)

    def submit_orchestration(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        work_item: _WorkItem = (func, args, kwargs)
        self._ensure_queues_for_current_loop()
        if self.orchestration_queue is not None:
            self.orchestration_queue.put_nowait(work_item)
        else:
            # No event loop running, store in pending list
            self._pending_orchestration_work.append(work_item)

    def shutdown(self):
        self._shutdown = True
        # Shutdown thread pool. Since we've already cancelled worker_task and set _shutdown=True,
        # no new work should be submitted and existing work should complete quickly.
        # ThreadPoolExecutor.shutdown(wait=True) doesn't support a timeout, but with proper
        # cancellation in place, threads should exit promptly, otherwise this will hang and block shutdown for the application.
        self.thread_pool.shutdown(wait=True)
        self.orchestration_thread_pool.shutdown(wait=True)

    def reset_for_new_run(self):
        """Reset the manager state for a new run."""
        self._shutdown = False
        # Clear any existing queues - they'll be recreated when needed
        if self.activity_queue is not None:
            # Clear existing queue by creating a new one
            # This ensures no items from previous runs remain
            try:
                while not self.activity_queue.empty():
                    self.activity_queue.get_nowait()
            except Exception:
                pass
        if self.orchestration_queue is not None:
            try:
                while not self.orchestration_queue.empty():
                    self.orchestration_queue.get_nowait()
            except Exception:
                pass
        # Clear pending work lists
        self._pending_activity_work.clear()
        self._pending_orchestration_work.clear()


# Export public API
__all__ = ['ConcurrencyOptions', 'TaskHubGrpcWorker']
