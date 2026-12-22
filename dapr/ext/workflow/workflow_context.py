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

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from typing import Any, Callable, Generator, Optional, TypeVar, Union
from uuid import UUID

from dapr.ext.workflow._durabletask import task
from dapr.ext.workflow.priority import PriorityLevel
from dapr.ext.workflow.propagation import PropagatedHistory, PropagationScope
from dapr.ext.workflow.workflow_activity_context import Activity

T = TypeVar('T')
TInput = TypeVar('TInput')
TOutput = TypeVar('TOutput')


class WorkflowContext(ABC):
    """Context object used by workflow implementations to perform actions such as scheduling
    activities, durable timers, waiting for external events, and for getting basic information
    about the current workflow instance.
    """

    @property
    @abstractmethod
    def instance_id(self) -> str:
        """Get the ID of the current workflow instance.

        The instance ID is generated and fixed when the workflow
        is scheduled. It can be either auto-generated, in which case it is
        formatted as a UUID, or it can be user-specified with any format.

        Returns
        -------
        str
            The ID of the current workflow.
        """
        pass

    @property
    @abstractmethod
    def current_utc_datetime(self) -> datetime:
        """Get the current date/time as UTC.

        This date/time value is derived from the workflow history. It
        always returns the same value at specific points in the workflow
        function code, making it deterministic and safe for replay.

        Returns
        -------
        datetime
            The current timestamp in a way that is safe for use by workflow functions
        """
        pass

    @property
    @abstractmethod
    def is_replaying(self) -> bool:
        """Get the value indicating whether the workflow is replaying from history.

        This property is useful when there is logic that needs to run only when
        the workflow is _not_ replaying. For example, certain
        types of application logging may become too noisy when duplicated as
        part of workflow replay. The workflow code could check
        to see whether the function is being replayed and then issue the log
        statements when this value is `false`.

        Returns
        -------
        bool
            Value indicating whether the workflow is currently replaying.
        """
        pass

    @abstractmethod
    def set_custom_status(self, custom_status: str) -> None:
        """Set the custom status."""
        pass

    @abstractmethod
    def new_guid(self) -> UUID:
        """Create a new GUID that is safe for replay within a workflow.

        The GUID is deterministically derived from the workflow instance ID,
        the current replay-safe time, and a counter that increments on each
        call, so calling this repeatedly returns different values within a
        single execution while remaining stable across replays.

        Returns
        -------
        uuid.UUID
            A replay-safe, deterministically generated GUID.
        """
        pass

    @abstractmethod
    def create_timer(self, fire_at: Union[datetime, timedelta]) -> task.Task:
        """Create a Timer Task to fire after at the specified deadline.

        Parameters
        ----------
        fire_at: datetime.datetime | datetime.timedelta
            The time for the timer to trigger. Can be specified as a `datetime` or a `timedelta`.

        Returns
        -------
        Task
            A Durable Timer Task that schedules the timer to wake up the orchestrator
        """
        pass

    @abstractmethod
    def call_activity(
        self,
        activity: Union[Activity[TOutput], str],
        *,
        input: Optional[TInput] = None,
        app_id: Optional[str] = None,
        propagation: Optional[PropagationScope] = None,
        priority: Optional[PriorityLevel] = None,
    ) -> task.Task[TOutput]:
        """Schedule an activity for execution.

        Parameters
        ----------
        activity: Activity[TInput, TOutput] | str
            A reference to the activity function to call, or a string name for multi-app workflow activities.
        input: TInput | None
            The JSON-serializable input (or None) to pass to the activity.
        app_id: str | None
            The AppID that will execute the activity.
        propagation: PropagationScope | None
            Optional history propagation scope. ``OWN_HISTORY`` sends this
            workflow's events to the activity; ``LINEAGE`` additionally
            forwards history this workflow received from its parent;
            ``START_EVENT_ONLY`` sends only this workflow's start event. The
            default (``None``) propagates nothing.
        priority: PriorityLevel | None
            The priority level of this activity call. The default (``None``) or
            ``UNSPECIFIED`` inherits this workflow's level. Retries keep the
            level. Needs a Dapr runtime that reads per-call levels; an older one
            ignores it.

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
    def call_child_workflow(
        self,
        orchestrator: Union[Workflow[TOutput], str],
        *,
        input: Optional[TInput] = None,
        instance_id: Optional[str] = None,
        app_id: Optional[str] = None,
        propagation: Optional[PropagationScope] = None,
        priority: Optional[PriorityLevel] = None,
    ) -> task.Task[TOutput]:
        """Schedule child-workflow function for execution.

        Parameters
        ----------
        orchestrator: Orchestrator[TInput, TOutput] | str
            A reference to the orchestrator function to call, or a string name for multi-app workflows.
        input: TInput
            The optional JSON-serializable input to pass to the orchestrator function.
        instance_id: str
            A unique ID to use for the sub-orchestration instance. If not specified, a
            random UUID will be used.
        app_id: str
            The AppID that will execute the workflow.
        propagation: PropagationScope | None
            Optional history propagation scope. ``OWN_HISTORY`` sends this
            workflow's events to the child; ``LINEAGE`` additionally forwards
            history this workflow received from its parent;
            ``START_EVENT_ONLY`` sends only this workflow's start event. The
            default (``None``) propagates nothing.
        priority: PriorityLevel | None
            The priority level the child workflow starts with. The default
            (``None``) or ``UNSPECIFIED`` inherits this workflow's level. Retries
            keep the level. Needs a Dapr runtime that reads per-call levels; an
            older one ignores it.

        Returns
        -------
        Task
            A Durable Task that completes when the called child-workflow completes or fails.

        Raises
        ------
        ValueError
            If ``priority`` is not a ``PriorityLevel``.
        """
        pass

    def schedule_new_detached_workflow(
        self,
        workflow: Workflow | str,
        *,
        input: TInput | None = None,
        instance_id: str | None = None,
        start_at: datetime | None = None,
        app_id: str | None = None,
        priority: PriorityLevel | None = None,
    ) -> str:
        """Schedule a new workflow instance with no link back to this one.

        Unlike `call_child_workflow`, the new instance has no parent: its result
        and failures do not flow back, and the instance ID is returned right away
        instead of a task to yield. The spawn is sent with this turn's other
        actions, also when the workflow completes or fails in the same turn.

        On replay, the Nth call returns the instance ID that history recorded for
        the Nth detached spawn, even when `instance_id` is given. A rerun of this
        workflow (which runs under a new instance ID) therefore points at the
        instance that was already spawned instead of spawning a second one.

        Args:
            workflow: The workflow function to start, or its name for multi-app
                workflows.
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
                app running this workflow.
            priority: The priority level the new instance starts with. The
                default (``None``) or ``UNSPECIFIED`` sets none: having no
                parent, the new instance does not inherit this workflow's level.
                Needs a Dapr runtime that reads per-call levels; an older one
                ignores it.

        Returns:
            The instance ID of the new workflow.

        Raises:
            ValueError: If ``instance_id`` is empty or ``priority`` is not a
                ``PriorityLevel``.
        """
        raise NotImplementedError('schedule_new_detached_workflow is not supported')

    @abstractmethod
    def get_propagated_history(self) -> Optional[PropagatedHistory]:
        """Return history propagated from a parent workflow, or ``None`` if
        no history was propagated."""
        pass

    @abstractmethod
    def wait_for_external_event(
        self,
        name: str,
        *,
        timeout: Optional[Union[datetime, timedelta]] = None,
    ) -> task.Task:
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
            A flag indicating whether to add any unprocessed external events in the new
            orchestration history.
        """
        pass


# Workflows are generators that yield tasks and receive/return any type
Workflow = Callable[..., Union[Generator[task.Task, Any, Any], TOutput]]
