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

# See https://peps.python.org/pep-0563/
from __future__ import annotations

import math
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from typing import Any, Callable, Generator, Generic, Optional, TypeVar, Union

import dapr.ext.workflow._durabletask.internal.helpers as pbh
import dapr.ext.workflow._durabletask.internal.protos as pb
from dapr.ext.workflow.priority import PriorityLevel
from dapr.ext.workflow.propagation import PropagatedHistory, PropagationScope

T = TypeVar('T')
TInput = TypeVar('TInput')
TOutput = TypeVar('TOutput')


class OrchestrationContext(ABC):
    @property
    @abstractmethod
    def instance_id(self) -> str:
        """Get the ID of the current orchestration instance.

        The instance ID is generated and fixed when the orchestrator function
        is scheduled. It can be either auto-generated, in which case it is
        formatted as a UUID, or it can be user-specified with any format.

        Returns
        -------
        str
            The ID of the current orchestration instance.
        """
        pass

    @property
    @abstractmethod
    def current_utc_datetime(self) -> datetime:
        """Get the current date/time as UTC.

        This date/time value is derived from the orchestration history. It
        always returns the same value at specific points in the orchestrator
        function code, making it deterministic and safe for replay.

        Returns
        -------
        datetime
            The current timestamp in a way that is safe for use by orchestrator functions
        """
        pass

    @property
    @abstractmethod
    def is_replaying(self) -> bool:
        """Get the value indicating whether the orchestrator is replaying from history.

        This property is useful when there is logic that needs to run only when
        the orchestrator function is _not_ replaying. For example, certain
        types of application logging may become too noisy when duplicated as
        part of orchestrator function replay. The orchestrator code could check
        to see whether the function is being replayed and then issue the log
        statements when this value is `false`.

        Returns
        -------
        bool
            Value indicating whether the orchestrator function is currently replaying.
        """
        pass

    @abstractmethod
    def set_custom_status(self, custom_status: str) -> None:
        """Set the orchestration instance's custom status.

        Parameters
        ----------
        custom_status: str
            A custom status string to set.
        """
        pass

    @abstractmethod
    def new_guid(self) -> uuid.UUID:
        """Create a new GUID that is safe for replay within an orchestration.

        Returns
        -------
        uuid.UUID
            A new, deterministically generated GUID.
        """
        pass

    @abstractmethod
    def create_timer(self, fire_at: Union[datetime, timedelta]) -> Task:
        """Create a Timer Task to fire after at the specified deadline.

        Parameters
        ----------
        fire_at: datetime.datetime | datetime.timedelta
            The time for the timer to trigger or a time delta from now.

        Returns
        -------
        Task
            A Durable Timer Task that schedules the timer to wake up the orchestrator
        """
        pass

    @abstractmethod
    def call_activity(
        self,
        activity: Union[Activity[TInput, TOutput], str],
        *,
        input: Optional[TInput] = None,
        retry_policy: Optional[RetryPolicy] = None,
        app_id: Optional[str] = None,
        propagation: Optional[PropagationScope] = None,
        priority: Optional[PriorityLevel] = None,
    ) -> Task[TOutput]:
        """Schedule an activity for execution.

        Parameters
        ----------
        activity: Union[Activity[TInput, TOutput], str]
            A reference to the activity function to call.
        input: Optional[TInput]
            The JSON-serializable input (or None) to pass to the activity.
        retry_policy: Optional[RetryPolicy]
            The retry policy to use for this activity call.
        app_id: Optional[str]
            The app ID that will execute the activity. If not specified, the activity will be executed by the same app as the orchestrator.
        propagation: Optional[PropagationScope]
            Controls whether this workflow's history is propagated to the activity.
            ``None`` (default) propagates nothing. ``OWN_HISTORY`` sends this
            workflow's own events; ``LINEAGE`` additionally forwards any history
            this workflow itself received from its parent; ``START_EVENT_ONLY``
            sends only this workflow's ``ExecutionStarted`` event.
        priority: Optional[PriorityLevel]
            The priority level of this activity call. ``None`` (default) or
            ``UNSPECIFIED`` inherits this workflow's level. Retries keep the level.

        Returns
        -------
        Task
            A Durable Task that completes when the called activity function completes or fails.

        Raises
        ------
        ValueError
            If ``priority`` is not a ``PriorityLevel``.
        """
        pass

    @abstractmethod
    def call_sub_orchestrator(
        self,
        orchestrator: Orchestrator[TInput, TOutput],
        *,
        input: Optional[TInput] = None,
        instance_id: Optional[str] = None,
        retry_policy: Optional[RetryPolicy] = None,
        app_id: Optional[str] = None,
        propagation: Optional[PropagationScope] = None,
        priority: Optional[PriorityLevel] = None,
    ) -> Task[TOutput]:
        """Schedule sub-orchestrator function for execution.

        Parameters
        ----------
        orchestrator: Orchestrator[TInput, TOutput]
            A reference to the orchestrator function to call.
        input: Optional[TInput]
            The optional JSON-serializable input to pass to the orchestrator function.
        instance_id: Optional[str]
            A unique ID to use for the sub-orchestration instance. If not specified, a
            random UUID will be used.
        retry_policy: Optional[RetryPolicy]
            The retry policy to use for this sub-orchestrator call.
        app_id: Optional[str]
            The app ID that will execute the sub-orchestrator. If not specified, the sub-orchestrator will be executed by the same app as the orchestrator.
        propagation: Optional[PropagationScope]
            Controls whether this workflow's history is propagated to the child
            workflow. ``None`` (default) propagates nothing. ``OWN_HISTORY``
            sends this workflow's own events; ``LINEAGE`` additionally forwards
            any history this workflow itself received from its parent;
            ``START_EVENT_ONLY`` sends only this workflow's ``ExecutionStarted``
            event.
        priority: Optional[PriorityLevel]
            The priority level the sub-orchestration starts with. ``None``
            (default) or ``UNSPECIFIED`` inherits this orchestration's level.
            Retries keep the level.

        Returns
        -------
        Task
            A Durable Task that completes when the called sub-orchestrator completes or fails.

        Raises
        ------
        ValueError
            If ``priority`` is not a ``PriorityLevel``.
        """
        pass

    def schedule_new_detached_workflow(
        self,
        orchestrator: Orchestrator[TInput, TOutput] | str,
        *,
        input: TInput | None = None,
        instance_id: str | None = None,
        start_at: datetime | None = None,
        app_id: str | None = None,
        priority: PriorityLevel | None = None,
    ) -> str:
        """Schedule a new workflow instance with no link back to this one.

        Unlike `call_sub_orchestrator`, the new instance has no parent: its result
        and failures do not flow back, and the instance ID is returned right away
        instead of a task to yield. The spawn is sent with this turn's other
        actions, also when the workflow completes or fails in the same turn.

        On replay, the Nth call returns the instance ID that history recorded for
        the Nth detached spawn, even when `instance_id` is given. A rerun of this
        orchestration (which runs under a new instance ID) therefore points at the
        instance that was already spawned instead of spawning a second one.

        Args:
            orchestrator: The orchestrator function to start, or its name.
            input: The optional JSON-serializable input for the new instance.
            instance_id: The ID of the new instance. Defaults to
                `<this instance ID>-<n>`, where n counts the default-ID calls made
                so far in this execution. The count restarts after
                `continue_as_new`, so default IDs repeat in the new generation: if
                an instance with that ID is still running, the new one is not
                started (the runtime logs a warning and this workflow is not
                told), and a completed one is replaced. Pass an `instance_id` that
                is unique per execution when spawning across `continue_as_new`.
                An empty string is rejected.
            start_at: The optional time at which the new instance should start.
            app_id: The app ID that will run the new instance. Defaults to the
                app running this orchestration.
            priority: The priority level the new instance starts with. ``None``
                (default) or ``UNSPECIFIED`` sets none: having no parent, the
                new instance does not inherit this orchestration's level.

        Returns:
            The instance ID of the new workflow.

        Raises:
            ValueError: If ``instance_id`` is empty or ``priority`` is not a
                ``PriorityLevel``.
        """
        raise NotImplementedError('schedule_new_detached_workflow is not supported')

    @abstractmethod
    def wait_for_external_event(
        self, name: str, *, timeout: Optional[Union[datetime, timedelta]] = None
    ) -> Task:
        """Wait asynchronously for an event to be raised with the name `name`.

        Parameters
        ----------
        name : str
            The event name of the event that the task is waiting for.
        timeout : datetime | timedelta | None
            Controls how long to wait for the event. Accepts only ``datetime``
            or ``timedelta`` — a plain numeric ``0`` is **not** a valid value
            (use ``timedelta(0)`` explicitly). Three shapes:

            * ``None`` (default) or a *negative* ``timedelta`` — wait indefinitely.
              An optional sentinel timer is scheduled internally for runtime
              tracking, but ``TimeoutError`` is never raised on its own.
            * ``timedelta(0)`` — do not wait at all. The returned task fails
              immediately with ``TimeoutError``.
            * A future ``datetime`` or a positive ``timedelta`` — wait until
              that deadline / for that duration; ``TimeoutError`` is raised if
              the event has not been received in time.

        Returns
        -------
        Task[TOutput]
            A Durable Task that completes when the event is received or fails
            with ``TimeoutError`` if the timeout fires first.
        """
        pass

    @abstractmethod
    def continue_as_new(self, new_input: Any, *, save_events: bool = False) -> None:
        """Continue the orchestration execution as a new instance.

        Parameters
        ----------
        new_input : Any
            The new input to use for the new orchestration instance.
        save_events : bool
            A flag indicating whether to add any unprocessed external events in the new orchestration history.
        """
        pass

    @abstractmethod
    def is_patched(self, patch_name: str) -> bool:
        """Check if the given patch name can be applied to the orchestration.

        Parameters
        ----------
        patch_name : str
            The name of the patch to check.

        Returns
        -------
        bool
            True if the given patch name can be applied to the orchestration, False otherwise.
        """
        pass

    @abstractmethod
    def get_propagated_history(self) -> Optional[PropagatedHistory]:
        """Return history propagated from a parent workflow, or ``None`` if
        no history was propagated.

        Propagated history is populated when a parent workflow calls this
        workflow with a propagation scope (``OWN_HISTORY``, ``LINEAGE`` or
        ``START_EVENT_ONLY``)
        and the runtime has propagation enabled. The result is a structured
        view of the caller's recorded events; use it to introspect upstream
        activities or child workflows before deciding what to do.
        """
        pass


class FailureDetails:
    def __init__(self, message: str, error_type: str, stack_trace: Optional[str]):
        self._message = message
        self._error_type = error_type
        self._stack_trace = stack_trace

    @property
    def message(self) -> str:
        return self._message

    @property
    def error_type(self) -> str:
        return self._error_type

    @property
    def stack_trace(self) -> Optional[str]:
        return self._stack_trace


class TaskFailedError(Exception):
    """Exception type for all orchestration task failures."""

    def __init__(self, message: str, details: pb.TaskFailureDetails):
        super().__init__(message)
        self._details = FailureDetails(
            details.errorMessage,
            details.errorType,
            details.stackTrace.value if not pbh.is_empty(details.stackTrace) else None,
        )

    @property
    def details(self) -> FailureDetails:
        return self._details


class NonDeterminismError(Exception):
    pass


class WorkflowStateError(Exception):
    pass


class NonRetryableError(Exception):
    """Exception indicating the operation should not be retried.

    If an activity or sub-orchestration raises this exception, retry logic will be
    bypassed and the failure will be returned immediately to the orchestrator.
    """

    pass


def is_error_non_retryable(error_type: str, policy: RetryPolicy) -> bool:
    """Checks whether an error type is non-retryable."""
    is_non_retryable = False
    if error_type == 'NonRetryableError':
        is_non_retryable = True
    elif (
        policy.non_retryable_error_types is not None
        and error_type in policy.non_retryable_error_types
    ):
        is_non_retryable = True
    return is_non_retryable


class Task(ABC, Generic[T]):
    """Abstract base class for asynchronous tasks in a durable orchestration."""

    _result: T
    _exception: Optional[Exception]
    _parent: Optional[CompositeTask[T]]

    def __init__(self) -> None:
        super().__init__()
        self._is_complete = False
        self._exception = None
        self._parent = None

    @property
    def is_complete(self) -> bool:
        """Returns True if the task has completed, False otherwise."""
        return self._is_complete

    @property
    def is_failed(self) -> bool:
        """Returns True if the task has failed, False otherwise."""
        return self._exception is not None

    def get_result(self) -> T:
        """Returns the result of the task."""
        if not self._is_complete:
            raise ValueError('The task has not completed.')
        elif self._exception is not None:
            raise self._exception
        return self._result

    def get_exception(self) -> Exception:
        """Returns the exception that caused the task to fail."""
        if self._exception is None:
            raise ValueError('The task has not failed.')
        return self._exception


class CompositeTask(Task[T]):
    """A task that is composed of other tasks."""

    _tasks: list[Task]

    def __init__(self, tasks: list[Task]):
        """Adopts the child tasks and replays completions for any already-complete child.

        Invokes the subclass's ``on_child_completed`` during construction, so
        subclasses must set every attribute that override reads before calling
        ``super().__init__()``, and must not reset counting state after it.

        Raises:
            ValueError: If the same task instance appears more than once in ``tasks``,
                or if a still-pending task already belongs to another pending composite.
        """
        super().__init__()
        unique_task_count = len({id(task) for task in tasks})
        if unique_task_count != len(tasks):
            raise ValueError(
                'the same task instance was passed to when_all/when_any more than once; '
                'a task notifies its parent composite only once, so duplicates would hang'
            )
        for task in tasks:
            has_live_parent = task._parent is not None and not task._parent.is_complete
            if has_live_parent and not task.is_complete:
                raise ValueError(
                    'a pending task passed to when_all/when_any already belongs to another '
                    'pending composite; a task notifies only its latest composite, so the '
                    'earlier one would hang'
                )
        self._tasks = tasks
        self._completed_tasks = 0
        for task in tasks:
            task._parent = self
            if task.is_complete:
                self.on_child_completed(task)

    def get_tasks(self) -> list[Task]:
        return self._tasks

    @abstractmethod
    def on_child_completed(self, task: Task[T]):
        pass


class WhenAllTask(CompositeTask[list[T]]):
    """A task that completes once all of its child tasks complete.

    If any child fails, the composite still waits for every child to finish
    and then fails with the first failure.
    """

    def __init__(self, tasks: list[Task[T]]):
        # CompositeTask.__init__ replays pre-completed children into on_child_completed,
        # so _pending_exception must exist before it runs; likewise do not reset
        # _completed_tasks after it, or a deferred when_all over them hangs forever.
        self._pending_exception: Optional[Exception] = None
        super().__init__(tasks)
        # If there are no child tasks, this composite should complete immediately
        if len(self._tasks) == 0:
            self._result = []  # type: ignore[assignment]
            self._is_complete = True

    @property
    def pending_tasks(self) -> int:
        """Returns the number of tasks that have not yet completed."""
        return len(self._tasks) - self._completed_tasks

    def on_child_completed(self, task: Task[T]):
        if self.is_complete:
            return
        self._completed_tasks += 1
        if task.is_failed and self._pending_exception is None:
            # Stage the first failure without exposing it via _exception yet:
            # that would make is_failed True while is_complete is still False.
            self._pending_exception = task.get_exception()
        if self._completed_tasks < len(self._tasks):
            return
        self._is_complete = True
        if self._pending_exception is not None:
            self._exception = self._pending_exception
        else:
            # The order of the result MUST match the order of the tasks provided to the constructor.
            self._result = [task.get_result() for task in self._tasks]
        if self._parent is not None:
            self._parent.on_child_completed(self)

    def get_completed_tasks(self) -> int:
        return self._completed_tasks


class CompletableTask(Task[T]):
    def __init__(self):
        super().__init__()
        self._retryable_parent = None

    def complete(self, result: T):
        if self._is_complete:
            raise ValueError('The task has already completed.')
        self._result = result
        self._is_complete = True
        if self._parent is not None:
            self._parent.on_child_completed(self)

    def fail(self, message: str, details: pb.TaskFailureDetails):
        if self._is_complete:
            raise ValueError('The task has already completed.')
        self._exception = TaskFailedError(message, details)
        self._is_complete = True
        if self._parent is not None:
            self._parent.on_child_completed(self)

    def cancel(self, exc: Exception) -> None:
        """Mark this task as completed with the given exception.

        Used for non-runtime failures such as a zero-timeout
        wait_for_external_event being canceled before any history event arrives.

        Idempotent: a noop if the task has already completed (success or
        failure), which matches the common semantics of ``cancel()`` in
        asyncio / threading APIs.
        """
        if self._is_complete:
            return
        self._exception = exc
        self._is_complete = True
        if self._parent is not None:
            self._parent.on_child_completed(self)


class RetryableTask(CompletableTask[T]):
    """A task that can be retried according to a retry policy."""

    def __init__(
        self,
        retry_policy: RetryPolicy,
        start_time: datetime,
        is_sub_orch: bool,
        task_name: str,
        encoded_input: Optional[str] = None,
        task_execution_id: str = '',
        instance_id: Optional[str] = None,
        app_id: Optional[str] = None,
        propagation: Optional[PropagationScope] = None,
        priority: Optional[pb.Priority] = None,
    ) -> None:
        super().__init__()
        self._retry_policy = retry_policy
        self._attempt_count = 1
        self._start_time = start_time
        self._is_sub_orch = is_sub_orch
        self._task_name = task_name
        self._encoded_input = encoded_input
        self._task_execution_id = task_execution_id
        self._instance_id = instance_id
        self._app_id = app_id
        self._propagation = propagation
        self._priority = priority

    def increment_attempt_count(self) -> None:
        self._attempt_count += 1

    def compute_next_delay(self) -> Optional[timedelta]:
        if self._attempt_count >= self._retry_policy.max_number_of_attempts:
            return None

        retry_expiration: datetime = datetime.max
        if (
            self._retry_policy.retry_timeout is not None
            and self._retry_policy.retry_timeout != datetime.max
        ):
            retry_expiration = self._start_time + self._retry_policy.retry_timeout

        if self._retry_policy.backoff_coefficient is None:
            backoff_coefficient = 1.0
        else:
            backoff_coefficient = self._retry_policy.backoff_coefficient

        # Compute the next delay and the logical start time of the next attempt
        # deterministically from accumulated delays, avoiding non-determinism during replay.
        # range(1, attempt_count + 1) sums all delays up to and including the one about to
        # be taken, so we're checking whether attempt N+1 would start within the timeout.
        total_elapsed_seconds = 0.0
        next_delay_f = 0.0
        for i in range(1, self._attempt_count + 1):
            next_delay_f = (
                math.pow(backoff_coefficient, i - 1)
                * self._retry_policy.first_retry_interval.total_seconds()
            )
            if self._retry_policy.max_retry_interval is not None:
                next_delay_f = min(
                    next_delay_f,
                    self._retry_policy.max_retry_interval.total_seconds(),
                )
            total_elapsed_seconds += next_delay_f

        logical_next_attempt_start = self._start_time + timedelta(seconds=total_elapsed_seconds)
        if logical_next_attempt_start < retry_expiration:
            return timedelta(seconds=next_delay_f)

        return None


class TimerTask(CompletableTask[T]):
    def __init__(self) -> None:
        super().__init__()

    def set_retryable_parent(self, retryable_task: RetryableTask):
        self._retryable_parent = retryable_task


class WhenAnyTask(CompositeTask[Task]):
    """A task that completes when any of its child tasks complete."""

    def __init__(self, tasks: list[Task]):
        super().__init__(tasks)
        # If there are no child tasks, complete immediately with an empty result
        if len(self._tasks) == 0:
            self._result = []  # type: ignore[assignment]
            self._is_complete = True

    def on_child_completed(self, task: Task):
        # The first task to complete is the result of the WhenAnyTask.
        if not self.is_complete:
            self._is_complete = True
            self._result = task
            if self._parent is not None:
                self._parent.on_child_completed(self)


class ExternalEventWithTimeoutTask(CompositeTask[T]):
    """A task that waits for an external event with a timeout.

    Completes with the event data if the event arrives first, or raises
    ``TimeoutError`` if the timer fires first.

    When the timer wins, the optional ``on_timeout`` callback is invoked so the
    caller can unregister the stale event task from ``_pending_events``, ensuring
    that a late ``eventRaised`` for the same name is buffered rather than consumed
    by the now-obsolete waiter.
    """

    def __init__(
        self,
        event_task: CompletableTask,
        timer_task: TimerTask,
        event_name: str,
        timeout: Optional[Union[datetime, timedelta]] = None,
        on_timeout: Optional[Callable[[], None]] = None,
    ):
        # Set before super().__init__(), which may replay completions into on_child_completed.
        self._event_task = event_task
        self._timer_task = timer_task
        self._event_name = event_name
        self._timeout = timeout
        self._on_timeout = on_timeout
        super().__init__([event_task, timer_task])

    def on_child_completed(self, completed_task: Task):
        if self.is_complete:
            return
        if completed_task is self._event_task:
            if completed_task.is_failed:
                self._exception = completed_task.get_exception()
            else:
                self._result = completed_task.get_result()
            self._is_complete = True
        elif completed_task is self._timer_task:
            if self._on_timeout is not None:
                self._on_timeout()
            after = f' after {self._timeout!r}' if self._timeout is not None else ''
            self._exception = TimeoutError(
                f'Timed out{after} waiting for external event {self._event_name!r}'
            )
            self._is_complete = True
        if self._is_complete and self._parent is not None:
            self._parent.on_child_completed(self)


def when_all(tasks: list[Task[T]]) -> WhenAllTask[T]:
    """Returns a task that completes once all of the provided tasks complete,
    surfacing the first failure (if any) only after every task has finished."""
    return WhenAllTask(tasks)


def when_any(tasks: list[Task]) -> WhenAnyTask:
    """Returns a task that completes when any of the provided tasks complete or fail."""
    return WhenAnyTask(tasks)


class ActivityContext:
    def __init__(
        self,
        orchestration_id: str,
        task_id: int,
        task_execution_id: str = '',
        propagated_history: Optional[PropagatedHistory] = None,
    ):
        self._orchestration_id = orchestration_id
        self._task_id = task_id
        self._task_execution_id = task_execution_id
        self._propagated_history = propagated_history

    @property
    def orchestration_id(self) -> str:
        """Get the ID of the orchestration instance that scheduled this activity.

        Returns
        -------
        str
            The ID of the current orchestration instance.
        """
        return self._orchestration_id

    @property
    def task_id(self) -> int:
        """Get the task ID associated with this activity invocation.

        The task ID is an auto-incrementing integer that is unique within
        the scope of the orchestration instance. It can be used to distinguish
        between multiple activity invocations that are part of the same
        orchestration instance.

        Returns
        -------
        str
            The ID of the current orchestration instance.
        """
        return self._task_id

    @property
    def task_execution_id(self) -> str:
        """Get the task execution ID associated with this activity invocation.

        The task execution ID is a UUID that is stable across retry attempts
        of the same activity call. It can be used for idempotency and
        deduplication when an activity may be retried.

        Returns
        -------
        str
            The task execution ID for this activity invocation.
        """
        return self._task_execution_id

    def get_propagated_history(self) -> Optional[PropagatedHistory]:
        """Return history propagated from the calling workflow, or ``None`` if
        the caller did not opt in to history propagation."""
        return self._propagated_history


# Orchestrators are generators that yield tasks and receive/return any type
Orchestrator = Callable[[OrchestrationContext, TInput], Union[Generator[Task, Any, Any], TOutput]]

# Activities are simple functions that can be scheduled by orchestrators
Activity = Callable[[ActivityContext, TInput], TOutput]


class RetryPolicy:
    """Represents the retry policy for an orchestration or activity function."""

    def __init__(
        self,
        *,
        first_retry_interval: timedelta,
        max_number_of_attempts: int,
        backoff_coefficient: Optional[float] = 1.0,
        max_retry_interval: Optional[timedelta] = None,
        retry_timeout: Optional[timedelta] = None,
        non_retryable_error_types: Optional[list[Union[str, type]]] = None,
    ):
        """Creates a new RetryPolicy instance.

        Parameters
        ----------
        first_retry_interval : timedelta
            The retry interval to use for the first retry attempt.
        max_number_of_attempts : int
            The maximum number of retry attempts.
        backoff_coefficient : Optional[float]
            The backoff coefficient to use for calculating the next retry interval.
        max_retry_interval : Optional[timedelta]
            The maximum retry interval to use for any retry attempt.
        retry_timeout : Optional[timedelta]
            The maximum amount of time to spend retrying the operation.
        non_retryable_error_types : Optional[list[Union[str, type]]]
            A list of exception type names or classes that should not be retried.
            If a failure's error type matches any of these, the task fails immediately.
            The built-in NonRetryableError is always treated as non-retryable regardless
            of this setting.
        """
        # validate inputs
        if first_retry_interval < timedelta(seconds=0):
            raise ValueError('first_retry_interval must be >= 0')
        if max_number_of_attempts < 1:
            raise ValueError('max_number_of_attempts must be >= 1')
        if backoff_coefficient is not None and backoff_coefficient < 1:
            raise ValueError('backoff_coefficient must be >= 1')
        if max_retry_interval is not None and max_retry_interval < timedelta(seconds=0):
            raise ValueError('max_retry_interval must be >= 0')
        if retry_timeout is not None and retry_timeout < timedelta(seconds=0):
            raise ValueError('retry_timeout must be >= 0')

        self._first_retry_interval = first_retry_interval
        self._max_number_of_attempts = max_number_of_attempts
        self._backoff_coefficient = backoff_coefficient
        self._max_retry_interval = max_retry_interval
        self._retry_timeout = retry_timeout
        # Normalize non-retryable error type names to a set of strings
        names: Optional[set[str]] = None
        if non_retryable_error_types:
            names = set[str]()
            for t in non_retryable_error_types:
                if isinstance(t, str) and t:
                    names.add(t)
                elif isinstance(t, type):
                    names.add(t.__name__)
        self._non_retryable_error_types = names

    @property
    def first_retry_interval(self) -> timedelta:
        """The retry interval to use for the first retry attempt."""
        return self._first_retry_interval

    @property
    def max_number_of_attempts(self) -> int:
        """The maximum number of retry attempts."""
        return self._max_number_of_attempts

    @property
    def backoff_coefficient(self) -> Optional[float]:
        """The backoff coefficient to use for calculating the next retry interval."""
        return self._backoff_coefficient

    @property
    def max_retry_interval(self) -> Optional[timedelta]:
        """The maximum retry interval to use for any retry attempt."""
        return self._max_retry_interval

    @property
    def retry_timeout(self) -> Optional[timedelta]:
        """The maximum amount of time to spend retrying the operation."""
        return self._retry_timeout

    @property
    def non_retryable_error_types(self) -> Optional[set[str]]:
        """Set of error type names that should not be retried.

        Comparison is performed against the errorType string provided by the
        backend (typically the exception class name).
        """
        return self._non_retryable_error_types


def get_name(fn: Callable) -> str:
    """Returns the name of the provided function"""
    name = fn.__name__
    if name == '<lambda>':
        raise ValueError(
            'Cannot infer a name from a lambda function. Please provide a name explicitly.'
        )

    return name
