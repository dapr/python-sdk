# -*- coding: utf-8 -*-

"""
Copyright 2025 The Dapr Authors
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

from datetime import datetime
from typing import Any, AsyncIterator, Optional, Sequence, TypeVar, Union
from warnings import warn

from grpc import StatusCode
from grpc.aio import AioRpcError

from dapr.aio.clients.grpc.interceptors import DaprClientTimeoutInterceptorAsync
from dapr.clients import DaprInternalError
from dapr.clients.http.client import DAPR_API_TOKEN_HEADER
from dapr.conf import settings
from dapr.conf.helpers import GrpcEndpoint
from dapr.ext.workflow._durabletask import client
from dapr.ext.workflow._durabletask.aio import client as aioclient
from dapr.ext.workflow._durabletask.aio.internal.shared import ClientInterceptor
from dapr.ext.workflow.dapr_workflow_client import _workflow_name
from dapr.ext.workflow.logger import Logger, LoggerOptions
from dapr.ext.workflow.util import get_grpc_channel_options, getAddress
from dapr.ext.workflow.workflow_context import Workflow
from dapr.ext.workflow.workflow_management import (
    UNSET,
    WorkflowHistoryEvent,
    WorkflowInstanceIdPage,
    _listing_unsupported_message,
    _unimplemented_message,
)
from dapr.ext.workflow.workflow_operation_result import (
    WorkflowOperationResult,
    WorkflowRerunResult,
    WorkflowScheduleResult,
)
from dapr.ext.workflow.workflow_schedule import (
    WorkflowSchedule,
    WorkflowSchedulePage,
)
from dapr.ext.workflow.workflow_state import WorkflowState

T = TypeVar('T')
TInput = TypeVar('TInput')
TOutput = TypeVar('TOutput')


class DaprWorkflowClient:
    """Async client for managing Dapr Workflow instances.

    This uses a gRPC async connection to send commands directly to the workflow engine,
    bypassing the Dapr API layer. Intended to be used by workflow applications.
    """

    def __init__(
        self,
        host: Optional[str] = None,
        port: Optional[str] = None,
        logger_options: Optional[LoggerOptions] = None,
        max_grpc_message_length: Optional[int] = None,
        api_timeout_seconds: Optional[float] = None,
        interceptors: Optional[Sequence[ClientInterceptor]] = None,
    ):
        """Initializes the async workflow client.

        Args:
            host: Dapr sidecar gRPC hostname. Defaults to
                ``settings.DAPR_RUNTIME_HOST`` (or ``DAPR_GRPC_ENDPOINT`` when set).
            port: Dapr sidecar gRPC port. Defaults to ``settings.DAPR_GRPC_PORT``.
            logger_options: Configuration for the client's internal logger.
            max_grpc_message_length: Maximum gRPC message size in bytes for the
                workflow channel, applied symmetrically to both send and receive
                directions. Precedence: this kwarg (if non-zero), then the
                ``DAPR_GRPC_MAX_INBOUND_MESSAGE_SIZE_BYTES`` env var (if non-zero),
                then the gRPC default (4 MiB). ``0`` in either source means
                "no opinion" and falls through to the next source.
            api_timeout_seconds: Default deadline in seconds for this client's calls to the
                sidecar, such as ``schedule_new_workflow`` and ``get_workflow_state``. It
                overrides ``DAPR_API_TIMEOUT_SECONDS`` for this client only, so a hung call
                fails with ``DEADLINE_EXCEEDED`` without bounding other Dapr calls in the
                process. ``None`` (the default) falls back to ``DAPR_API_TIMEOUT_SECONDS``,
                and to no deadline when that is unset. It does not apply to
                ``wait_for_workflow_start`` and ``wait_for_workflow_completion``, which are
                bounded only by their own ``timeout_in_seconds``.
            interceptors: Additional gRPC client interceptors applied to every call this client
                makes to the sidecar, for example to add request metadata or record tracing
                and metrics. The built-in timeout interceptor is always appended after these.
                ``None`` (the default) adds none.

        Raises:
            ValueError: If ``api_timeout_seconds`` is not greater than 0.
        """
        address = getAddress(host, port)

        try:
            uri = GrpcEndpoint(address)
        except ValueError as error:
            raise DaprInternalError(f'{error}') from error

        self._logger = Logger('DaprWorkflowClient', logger_options)

        metadata = tuple()
        if settings.DAPR_API_TOKEN:
            metadata = ((DAPR_API_TOKEN_HEADER, settings.DAPR_API_TOKEN),)
        options = self._logger.get_options()
        channel_options = get_grpc_channel_options(max_grpc_message_length)
        timeout_interceptor = DaprClientTimeoutInterceptorAsync(api_timeout_seconds)
        all_interceptors = [*(interceptors or ()), timeout_interceptor]
        self.__obj = aioclient.AsyncTaskHubGrpcClient(
            host_address=uri.endpoint,
            metadata=metadata,
            secure_channel=uri.tls,
            log_handler=options.log_handler,
            log_formatter=options.log_formatter,
            interceptors=all_interceptors,
            channel_options=channel_options,
        )

    async def schedule_new_workflow(
        self,
        workflow: Union[Workflow, str],
        *,
        input: Optional[TInput] = None,
        instance_id: Optional[str] = None,
        start_at: Optional[datetime] = None,
        reuse_id_policy: Optional[client.WorkflowIdReusePolicy] = None,
        app_id: Optional[str] = None,
    ) -> str:
        """Schedules a new workflow instance for execution.

        Args:
            workflow: The workflow to schedule. Can be a workflow callable or a workflow name string.
            input: The optional input to pass to the scheduled workflow instance. This must be a
            serializable value.
            instance_id: The unique ID of the workflow instance to schedule. If not specified, a
            new GUID value is used.
            start_at: The time when the workflow instance should start executing.
            If not specified or if a date-time in the past is specified, the workflow instance will
            be scheduled immediately.
            reuse_id_policy: Deprecated and has no effect; it will be removed in a future
            release. A workflow instance ID can always be reused once the existing instance
            with that ID has reached a terminal state (e.g. COMPLETED, FAILED, or TERMINATED).
            app_id: The optional ID of another app to schedule the workflow on. The target
            app's WorkflowAccessPolicy governs whether this operation is permitted.
            Requires a Dapr runtime with cross-app workflow support; older runtimes
            ignore app_id and apply the operation to the local app.

        Returns:
            The ID of the scheduled workflow instance.
        """
        # TODO(v1.21): remove reuse_id_policy — deprecated in 1.18, kept for the 3-version policy.
        if reuse_id_policy is not None:
            warn(
                'reuse_id_policy is deprecated and has no effect; it will be removed in a '
                'future release. A workflow instance ID can always be reused once the existing '
                'instance with that ID has reached a terminal state.',
                DeprecationWarning,
                stacklevel=2,
            )
        workflow_name = _workflow_name(workflow)
        return await self.__obj.schedule_new_orchestration(
            workflow_name,
            input=input,
            instance_id=instance_id,
            start_at=start_at,
            reuse_id_policy=reuse_id_policy,
            app_id=app_id,
        )

    async def schedule_new_workflow_with_result(
        self,
        workflow: Union[Workflow, str],
        *,
        input: Optional[TInput] = None,
        instance_id: Optional[str] = None,
        start_at: Optional[datetime] = None,
        app_id: Optional[str] = None,
    ) -> WorkflowScheduleResult:
        """Schedules a new workflow instance, and reports whether the sidecar staged it.

           Works like schedule_new_workflow, without the deprecated reuse_id_policy.

           With the ``WorkflowsStagedOperations`` preview feature on, a sidecar that has
           no workflow worker connected stages the start: it saves it and runs it once a
           worker connects. The result says whether that happened.

        Args:
            workflow: The workflow to schedule. Can be a workflow callable or a workflow name string.
            input: The optional input to pass to the scheduled workflow instance. This must be a
            serializable value.
            instance_id: The unique ID of the workflow instance to schedule. If not specified, a
            new GUID value is used.
            start_at: The time when the workflow instance should start executing.
            If not specified or if a date-time in the past is specified, the workflow instance will
            be scheduled immediately.
            app_id: The optional ID of another app to schedule the workflow on. See
            schedule_new_workflow.

        Returns:
            The ID of the scheduled workflow instance, and whether the sidecar staged the start.
        """
        res = await self.__obj.schedule_new_orchestration_with_result(
            _workflow_name(workflow),
            input=input,
            instance_id=instance_id,
            start_at=start_at,
            app_id=app_id,
        )
        return WorkflowScheduleResult(instance_id=res.instanceId, staged=res.staged)

    async def create_workflow_schedule(
        self,
        name: str,
        workflow: Union[Workflow, str],
        schedule: str,
        *,
        input: Optional[Any] = None,
        due_time: Optional[datetime] = None,
        expiration_time: Optional[datetime] = None,
        repeats: Optional[int] = None,
        app_id: Optional[str] = None,
        app_namespace: Optional[str] = None,
        overwrite: bool = False,
        skip_missed: bool = False,
    ) -> None:
        """Creates a schedule that starts a workflow repeatedly.

        Each run is a new, detached workflow instance with the ID
        ``"<name>_<owner>_<fire time>"``, where the owner is a 6-character tag
        of the app that owns the schedule and the fire time is formatted as
        ``20060102T150405Z`` (UTC). So the runs of a schedule are the instances
        whose ID starts with ``"<name>_<owner>_"``: list them with
        ``iter_workflow_instance_ids`` and its ``instance_id_prefix``, on a client
        of the app that hosts the runs (``app_id`` when it is set).

        Args:
            name: The schedule's name, unique within the app: 1 to 30 letters,
            digits or '-'.
            workflow: The workflow each run starts. Can be a workflow callable or a
            workflow name string.
            schedule: When runs start, in the syntax of the Dapr Jobs API: a
            6-field cron expression with seconds (``"0 30 9 * * MON"``),
            ``"@every <duration>"`` of at least 1s (``"@every 1h30m"``), or one of
            ``"@yearly"``, ``"@monthly"``, ``"@weekly"``, ``"@daily"`` and
            ``"@hourly"``. A ``"CRON_TZ=<zone> "`` prefix sets the time zone of a
            cron expression, which is UTC otherwise.
            input: The optional input every run is given. This must be a
            serializable value.
            due_time: The time of the first run. Defaults to the first time the
            schedule matches after it is created.
            expiration_time: The time after which no run starts. It must be in the
            future.
            repeats: The number of runs after which the schedule completes, at
            least 1. Triggered runs count towards it.
            app_id: The optional ID of another app that hosts the workflow each run
            starts. Defaults to this app.
            app_namespace: The namespace of app_id. Requires app_id.
            overwrite: Replace an existing schedule of the same name. Runs it
            already started are not affected.
            skip_missed: How to handle the times the schedule missed while the
            app was down. By default every missed time starts its own run, one
            after another, as with Dapr jobs and actor reminders. When true, one
            run starts for all of them and the schedule carries on from the next
            time after now.

        Raises:
            ValueError: If repeats is given and is not between 1 and 4294967295.
            grpc.aio.AioRpcError: With code INVALID_ARGUMENT if the runtime rejects an
            argument, ALREADY_EXISTS if the name is taken and overwrite is false,
            FAILED_PRECONDITION if no workflow worker is connected for the app,
            and UNIMPLEMENTED if the runtime has no workflow schedule support.
        """
        await self.__obj.create_workflow_schedule(
            name,
            _workflow_name(workflow),
            schedule,
            input=input,
            due_time=due_time,
            expiration_time=expiration_time,
            repeats=repeats,
            app_id=app_id,
            app_namespace=app_namespace,
            overwrite=overwrite,
            skip_missed=skip_missed,
        )

    async def get_workflow_schedule(self, name: str) -> WorkflowSchedule:
        """Fetches a workflow schedule with its status, including how its last run stands.

        Args:
            name: The schedule's name.

        Returns:
            The schedule.

        Raises:
            grpc.aio.AioRpcError: With code NOT_FOUND if no such schedule exists.
        """
        schedule = await self.__obj.get_workflow_schedule(name)
        return WorkflowSchedule._from_proto(schedule)

    async def list_workflow_schedules(
        self, *, page_size: Optional[int] = None, continuation_token: Optional[str] = None
    ) -> WorkflowSchedulePage:
        """Fetches one page of this app's workflow schedules, with their status.

        Args:
            page_size: The maximum number of schedules to return, between 1 and
            4294967295. Defaults to leaving the limit to the runtime.
            continuation_token: The token from a previous page, to start this page
            where that one ended. Defaults to starting from the first page.

        Returns:
            A page of schedules, and the token for the next page if there is one.
            A page can hold fewer schedules than page_size, or none, while more
            remain, so keep paging while the token is set.

        Raises:
            ValueError: If page_size is given and is not between 1 and 4294967295.
        """
        res = await self.__obj.list_workflow_schedules(
            page_size=page_size, continuation_token=continuation_token
        )
        return WorkflowSchedulePage._from_proto(res)

    async def delete_workflow_schedule(self, name: str) -> None:
        """Stops and removes a workflow schedule. Runs it already started are not affected.

        Args:
            name: The schedule's name.

        Raises:
            grpc.aio.AioRpcError: With code NOT_FOUND if no such schedule exists.
        """
        await self.__obj.delete_workflow_schedule(name)

    async def trigger_workflow_schedule(self, name: str) -> str:
        """Starts a run of a workflow schedule now, without moving its next scheduled run.

        Args:
            name: The schedule's name.

        Returns:
            The run's instance ID, ``"<name>_<owner>_<time>_manual"``, with the
            time in milliseconds. Triggers within the same millisecond get the
            same ID, so they start one run.

        Raises:
            grpc.aio.AioRpcError: With code NOT_FOUND if no such schedule exists, and
            FAILED_PRECONDITION if the schedule has no runs left or no workflow
            worker is connected for the app.
        """
        return await self.__obj.trigger_workflow_schedule(name)

    async def get_workflow_state(
        self,
        instance_id: str,
        *,
        fetch_payloads: bool = True,
        app_id: Optional[str] = None,
    ) -> Optional[WorkflowState]:
        """Fetches runtime state for the specified workflow instance.

        Args:
            instance_id: The unique ID of the workflow instance to fetch.
            fetch_payloads: If true, fetches the input, output payloads and custom status
            for the workflow instance. Defaults to true.
            app_id: The optional ID of the app hosting the workflow instance, when it is
            hosted by a different app. The target app's WorkflowAccessPolicy governs whether
            this operation is permitted.
            Requires a Dapr runtime with cross-app workflow support. An older runtime
            drops the routing rather than refusing it, so the rerun targets a local
            instance carrying the same ID if one exists, and fails as not found if
            not. Check the runtime version before relying on this argument.

        Returns:
            The current state of the workflow instance, or None if the workflow instance does not
            exist.

        """
        try:
            state = await self.__obj.get_orchestration_state(
                instance_id,
                fetch_payloads=fetch_payloads,
                app_id=app_id,
            )
            return WorkflowState(state) if state else None
        except AioRpcError as error:
            if error.details() and 'no such instance exists' in error.details():
                self._logger.warning(f'Workflow instance not found: {instance_id}')
                return None
            self._logger.error(
                f'Unhandled RPC error while fetching workflow state: {error.code()} - {error.details()}'
            )
            raise

    async def wait_for_workflow_start(
        self,
        instance_id: str,
        *,
        fetch_payloads: bool = False,
        timeout_in_seconds: int = 0,
        app_id: Optional[str] = None,
    ) -> Optional[WorkflowState]:
        """Waits for a workflow to start running and returns a WorkflowState object that contains
           metadata about the started workflow.

           A "started" workflow instance is any instance not in the WorkflowRuntimeStatus.Pending
           state. This method will return a completed task if the workflow has already started
           running or has already completed.

        Args:
            instance_id: The unique ID of the workflow instance to wait for.
            fetch_payloads: If true, fetches the input, output payloads and custom status for
            the workflow instance. Defaults to false.
            timeout_in_seconds: The maximum time to wait for the workflow instance to start running.
            Defaults to meaning no timeout.
            app_id: The optional ID of the app hosting the workflow instance, when it is
            hosted by a different app. The target app's WorkflowAccessPolicy governs whether
            this operation is permitted.
            Requires a Dapr runtime with cross-app workflow support; older runtimes
            ignore app_id and apply the operation to the local app.

        Returns:
            WorkflowState record that describes the workflow instance and its execution status.
            If the specified workflow isn't found, the WorkflowState.Exists value will be false.
        """
        state = await self.__obj.wait_for_orchestration_start(
            instance_id,
            fetch_payloads=fetch_payloads,
            timeout=timeout_in_seconds,
            app_id=app_id,
        )
        return WorkflowState(state) if state else None

    async def wait_for_workflow_completion(
        self,
        instance_id: str,
        *,
        fetch_payloads: bool = True,
        timeout_in_seconds: int = 0,
        app_id: Optional[str] = None,
    ) -> Optional[WorkflowState]:
        """Waits for a workflow to complete and returns a WorkflowState object that contains
           metadata about the started instance.

           A "completed" workflow instance is any instance in one of the terminal states. For
           example, the WorkflowRuntimeStatus.Completed, WorkflowRuntimeStatus.Failed or
           WorkflowRuntimeStatus.Terminated states.

           Workflows are long-running and could take hours, days, or months before completing.
           Workflows can also be eternal, in which case they'll never complete unless terminated.
           In such cases, this call may block indefinitely, so care must be taken to ensure
           appropriate timeouts are enforced using timeout parameter.

           If a workflow instance is already complete when this method is called, the method
           will return immediately.

        Args:
            instance_id: The unique ID of the workflow instance to wait for.
            fetch_payloads: If true, fetches the input, output payloads and custom status
            for the workflow instance. Defaults to true.
            timeout_in_seconds: The maximum time in seconds to wait for the workflow instance to
            complete. Defaults to 0 seconds, meaning no timeout.
            app_id: The optional ID of the app hosting the workflow instance, when it is
            hosted by a different app. The target app's WorkflowAccessPolicy governs whether
            this operation is permitted.
            Requires a Dapr runtime with cross-app workflow support; older runtimes
            ignore app_id and apply the operation to the local app.

        Returns:
            WorkflowState record that describes the workflow instance and its execution status.
        """
        state = await self.__obj.wait_for_orchestration_completion(
            instance_id,
            fetch_payloads=fetch_payloads,
            timeout=timeout_in_seconds,
            app_id=app_id,
        )
        return WorkflowState(state) if state else None

    async def raise_workflow_event(
        self,
        instance_id: str,
        event_name: str,
        *,
        data: Optional[Any] = None,
        app_id: Optional[str] = None,
    ) -> None:
        """Sends an event notification message to a waiting workflow instance.
           In order to handle the event, the target workflow instance must be waiting for an
           event named value of "eventName" param using the wait_for_external_event API.
           If the target workflow instance is not yet waiting for an event named param "eventName"
           value, then the event will be saved in the workflow instance state and dispatched
           immediately when the workflow calls wait_for_external_event.
           This event saving occurs even if the workflow has canceled its wait operation before
           the event was received.

           Workflows can wait for the same event name multiple times, so sending multiple events
           with the same name is allowed. Each external event received by a workflow will complete
           just one task returned by the wait_for_external_event method.

           Raised events for a completed or non-existent workflow instance will be silently
           discarded.

        Args:
            instance_id: The ID of the workflow instance that will handle the event.
            event_name: The name of the event. Event names are case-insensitive.
            data: The serializable data payload to include with the event.
            app_id: The optional ID of the app hosting the workflow instance, when it is
            hosted by a different app. The target app's WorkflowAccessPolicy governs whether
            this operation is permitted.
            Requires a Dapr runtime with cross-app workflow support; older runtimes
            ignore app_id and apply the operation to the local app.
        """
        return await self.__obj.raise_orchestration_event(
            instance_id, event_name, data=data, app_id=app_id
        )

    async def raise_workflow_event_with_result(
        self,
        instance_id: str,
        event_name: str,
        *,
        data: Optional[Any] = None,
        app_id: Optional[str] = None,
    ) -> WorkflowOperationResult:
        """Sends an event to a workflow instance, and reports whether the sidecar staged it.

           Works like raise_workflow_event.

           With the ``WorkflowsStagedOperations`` preview feature on, a sidecar that has
           no workflow worker connected stages the event: it saves it and runs it once a
           worker connects. The result says whether that happened.

        Args:
            instance_id: The ID of the workflow instance that will handle the event.
            event_name: The name of the event. Event names are case-insensitive.
            data: The serializable data payload to include with the event.
            app_id: The optional ID of the app hosting the workflow instance, when it is
            hosted by a different app. See raise_workflow_event.

        Returns:
            Whether the sidecar staged the operation.
        """
        res = await self.__obj.raise_orchestration_event_with_result(
            instance_id, event_name, data=data, app_id=app_id
        )
        return WorkflowOperationResult(staged=res.staged)

    async def terminate_workflow(
        self,
        instance_id: str,
        *,
        output: Optional[Any] = None,
        recursive: bool = True,
        app_id: Optional[str] = None,
    ) -> None:
        """Terminates a running workflow instance and updates its runtime status to
           WorkflowRuntimeStatus.Terminated This method internally enqueues a "terminate" message in
           the task hub. When the task hub worker processes this message, it will update the runtime
           status of the target instance to WorkflowRuntimeStatus.Terminated. You can use
           wait_for_workflow_completion to wait for the instance to reach the terminated state.

           Terminating a workflow will terminate all child workflows that were started by
           the workflow instance.

           However, terminating a workflow has no effect on any in-flight activity function
           executions that were started by the terminated workflow instance.

           At the time of writing, there is no way to terminate an in-flight activity execution.

        Args:
            instance_id: The ID of the workflow instance to terminate.
            output: The optional output to set for the terminated workflow instance.
            recursive: The optional flag to terminate all child workflows.
            app_id: The optional ID of the app hosting the workflow instance, when it is
            hosted by a different app. The target app's WorkflowAccessPolicy governs whether
            this operation is permitted.
            Requires a Dapr runtime with cross-app workflow support; older runtimes
            ignore app_id and apply the operation to the local app.

        """
        return await self.__obj.terminate_orchestration(
            instance_id,
            output=output,
            recursive=recursive,
            app_id=app_id,
        )

    async def terminate_workflow_with_result(
        self,
        instance_id: str,
        *,
        output: Optional[Any] = None,
        recursive: bool = True,
        app_id: Optional[str] = None,
    ) -> WorkflowOperationResult:
        """Terminates a workflow instance, and reports whether the sidecar staged it.

           Works like terminate_workflow.

           With the ``WorkflowsStagedOperations`` preview feature on, a sidecar that has
           no workflow worker connected stages the termination: it saves it and runs it once a
           worker connects. The result says whether that happened.

        Args:
            instance_id: The ID of the workflow instance to terminate.
            output: The optional output to set for the terminated workflow instance.
            recursive: The optional flag to terminate all child workflows.
            app_id: The optional ID of the app hosting the workflow instance, when it is
            hosted by a different app. See terminate_workflow.

        Returns:
            Whether the sidecar staged the operation.
        """
        res = await self.__obj.terminate_orchestration_with_result(
            instance_id, output=output, recursive=recursive, app_id=app_id
        )
        return WorkflowOperationResult(staged=res.staged)

    async def pause_workflow(
        self,
        instance_id: str,
        *,
        app_id: Optional[str] = None,
    ) -> None:
        """Suspends a workflow instance, halting processing of it until resume_workflow is used to
           resume the workflow.

        Args:
            instance_id: The instance ID of the workflow to suspend.
            app_id: The optional ID of the app hosting the workflow instance, when it is
            hosted by a different app. The target app's WorkflowAccessPolicy governs whether
            this operation is permitted.
            Requires a Dapr runtime with cross-app workflow support; older runtimes
            ignore app_id and apply the operation to the local app.
        """
        return await self.__obj.suspend_orchestration(instance_id, app_id=app_id)

    async def pause_workflow_with_result(
        self,
        instance_id: str,
        *,
        app_id: Optional[str] = None,
    ) -> WorkflowOperationResult:
        """Suspends a workflow instance, and reports whether the sidecar staged it.

           Works like pause_workflow.

           With the ``WorkflowsStagedOperations`` preview feature on, a sidecar that has
           no workflow worker connected stages the pause: it saves it and runs it once a
           worker connects. The result says whether that happened.

        Args:
            instance_id: The instance ID of the workflow to suspend.
            app_id: The optional ID of the app hosting the workflow instance, when it is
            hosted by a different app. See pause_workflow.

        Returns:
            Whether the sidecar staged the operation.
        """
        res = await self.__obj.suspend_orchestration_with_result(instance_id, app_id=app_id)
        return WorkflowOperationResult(staged=res.staged)

    async def resume_workflow(
        self,
        instance_id: str,
        *,
        app_id: Optional[str] = None,
    ) -> None:
        """Resumes a workflow instance that was suspended via pause_workflow.

        Args:
            instance_id: The instance ID of the workflow to resume.
            app_id: The optional ID of the app hosting the workflow instance, when it is
            hosted by a different app. The target app's WorkflowAccessPolicy governs whether
            this operation is permitted.
            Requires a Dapr runtime with cross-app workflow support; older runtimes
            ignore app_id and apply the operation to the local app.
        """
        return await self.__obj.resume_orchestration(instance_id, app_id=app_id)

    async def resume_workflow_with_result(
        self,
        instance_id: str,
        *,
        app_id: Optional[str] = None,
    ) -> WorkflowOperationResult:
        """Resumes a paused workflow instance, and reports whether the sidecar staged it.

           Works like resume_workflow.

           With the ``WorkflowsStagedOperations`` preview feature on, a sidecar that has
           no workflow worker connected stages the resume: it saves it and runs it once a
           worker connects. The result says whether that happened.

        Args:
            instance_id: The instance ID of the workflow to resume.
            app_id: The optional ID of the app hosting the workflow instance, when it is
            hosted by a different app. See resume_workflow.

        Returns:
            Whether the sidecar staged the operation.
        """
        res = await self.__obj.resume_orchestration_with_result(instance_id, app_id=app_id)
        return WorkflowOperationResult(staged=res.staged)

    async def purge_workflow(
        self,
        instance_id: str,
        recursive: bool = True,
        *,
        app_id: Optional[str] = None,
    ) -> None:
        """Purge data from a workflow instance.

        Args:
            instance_id: The instance ID of the workflow to purge.
            recursive: The optional flag to also purge data from all child workflows.
            app_id: The optional ID of the app hosting the workflow instance, when it is
            hosted by a different app. The target app's WorkflowAccessPolicy governs whether
            this operation is permitted.
            Requires a Dapr runtime with cross-app workflow support; older runtimes
            ignore app_id and apply the operation to the local app.
        """
        return await self.__obj.purge_orchestration(instance_id, recursive, app_id=app_id)

    async def list_workflow_instance_ids(
        self,
        *,
        page_size: Optional[int] = None,
        continuation_token: Optional[str] = None,
        instance_id_prefix: Optional[str] = None,
    ) -> WorkflowInstanceIdPage:
        """Fetches one page of workflow instance IDs for this app.

        The listing is scoped to the app and namespace of the sidecar this
        client is connected to. Needs a Dapr runtime of 1.17 or newer, which is
        where the RPC landed. Use iter_workflow_instance_ids instead unless you
        need to hold on to the continuation token yourself, for example to
        resume paging in a later request.

        Args:
            page_size: The maximum number of instance IDs to return, between 1
            and 4294967295. Defaults to leaving the limit unset, in which case
            how many come back is up to the runtime and the state store behind
            it. Pass None rather than 0 for that: a 0 reaches the store, which
            may answer with an endless page or fail on it.
            continuation_token: The token from a previous page, to start this
            page where that one ended. Defaults to starting from the first page.
            instance_id_prefix: Only list the instances whose ID starts with
            this, such as ``"<name>_<owner>_"`` for the runs of a workflow
            schedule. A page can then hold fewer IDs than page_size, or none,
            while more remain. A runtime that predates this filter ignores it
            and lists every instance.

        Returns:
            A page of instance IDs, and the token for the next page if there is one.

        Raises:
            ValueError: If page_size is given and is not between 1 and 4294967295.
            NotImplementedError: If the sidecar has no actor state store, or its
            store cannot list keys, which this API needs and many stores lack.
        """
        try:
            res = await self.__obj.list_instance_ids(
                page_size=page_size,
                continuation_token=continuation_token,
                instance_id_prefix=instance_id_prefix,
            )
        except AioRpcError as error:
            if error.code() == StatusCode.UNIMPLEMENTED:
                raise NotImplementedError(
                    _unimplemented_message('Listing workflow instances')
                ) from error
            advice = _listing_unsupported_message(error.details() or '')
            if advice is None:
                raise
            raise NotImplementedError(advice) from error
        return WorkflowInstanceIdPage._from_proto(res)

    async def iter_workflow_instance_ids(
        self, *, page_size: int = 1024, instance_id_prefix: Optional[str] = None
    ) -> AsyncIterator[str]:
        """Iterates over every workflow instance ID for this app, paging as it goes.

        Pages are fetched lazily, so abandoning the iterator early stops the
        requests too. Iteration ends on the first page that comes back without
        a usable continuation token.

        Args:
            page_size: The maximum number of instance IDs to fetch per request.
            instance_id_prefix: Only iterate over the instances whose ID starts
            with this, as for list_workflow_instance_ids. The iterator checks
            the prefix too, so it holds on a runtime that predates the filter.

        Yields:
            Instance IDs, in the order the runtime returns them.
        """
        prefix = instance_id_prefix or ''
        continuation_token = None
        while True:
            page = await self.list_workflow_instance_ids(
                page_size=page_size,
                continuation_token=continuation_token,
                instance_id_prefix=instance_id_prefix,
            )
            for instance_id in page.instance_ids:
                if instance_id.startswith(prefix):
                    yield instance_id
            if not page.continuation_token:
                return
            continuation_token = page.continuation_token

    async def get_workflow_history(self, instance_id: str) -> list[WorkflowHistoryEvent]:
        """Fetches the full execution history of a workflow instance.

        Needs a Dapr runtime of 1.17 or newer, which is where the RPC landed.

        Args:
            instance_id: The unique ID of the workflow instance to read.

        Returns:
            The instance's history events, oldest first.

        Raises:
            NotImplementedError: If the sidecar predates 1.17 and has no such RPC.
            grpc.aio.AioRpcError: With code NOT_FOUND if no such instance exists,
            or if it has been purged.
        """
        try:
            events = await self.__obj.get_instance_history(instance_id)
        except AioRpcError as error:
            if error.code() != StatusCode.UNIMPLEMENTED:
                raise
            raise NotImplementedError(_unimplemented_message('Reading workflow history')) from error
        return [WorkflowHistoryEvent._from_proto(event) for event in events]

    async def rerun_workflow_from_event(
        self,
        instance_id: str,
        event_id: int,
        *,
        new_instance_id: Optional[str] = None,
        input: Any = UNSET,
        new_child_workflow_instance_id: Optional[str] = None,
        app_id: Optional[str] = None,
    ) -> str:
        """Starts a new workflow instance that replays a completed one up to an event.

        History up to event_id is replayed rather than re-executed, and
        execution resumes from there. The source instance is left untouched.

        The source instance must have reached a terminal state, must not be a
        child workflow, and event_id must name an event the runtime can restart
        from — a scheduled activity, a created timer, or a created child
        workflow. get_workflow_history reports which events qualify via
        WorkflowHistoryEvent.is_rerunnable.

        Args:
            instance_id: The unique ID of the workflow instance to rerun.
            event_id: The WorkflowHistoryEvent.event_id to resume from. This is
            the event's own ID, not its position in the history list.
            new_instance_id: The ID to give the new instance. Defaults to a
            random ID. Pass None rather than an empty string to get the default:
            the runtime accepts '' and creates an instance whose ID is empty,
            which it then cannot schedule reminders for.
            input: Replacement input for the event being rerun. Omit it to keep
            the original input; pass None to clear it, in which case the rerun
            activity receives None where it previously received its recorded
            input. Forwarding code that has to express "not supplied" can pass
            :data:`dapr.ext.workflow.UNSET` explicitly. Supplying it at all is
            rejected when event_id names a timer, which accepts no input.
            new_child_workflow_instance_id: The ID to give the new child
            workflow instance. Only accepted when event_id names a child
            workflow creation event.
            app_id: The optional ID of the app hosting the workflow instance, when it is
            hosted by a different app. The target app's WorkflowAccessPolicy governs whether
            this operation is permitted.
            Requires a Dapr runtime with cross-app workflow support; older runtimes
            ignore app_id and apply the operation to the local app.
            The listing and history APIs take no app_id: their requests carry no
            router, and the runtime scopes both to the calling app.

        Returns:
            The ID of the new workflow instance.

        Raises:
            ValueError: If event_id falls outside 0 to 4294967295, which
            includes the -1 the runtime reports for history events it assigns no
            ID to, or if new_instance_id or new_child_workflow_instance_id is an
            empty string rather than None.
            grpc.aio.AioRpcError: With code INVALID_ARGUMENT if the source instance
            is a child workflow, has not finished, or if event_id names an event
            that rejects these arguments — a timer given an input, or a detached
            workflow used as the starting point. NOT_FOUND if event_id names any
            other event that cannot be rerun from, and ALREADY_EXISTS if
            new_instance_id is already in use.
        """
        input_supplied = input is not UNSET
        return await self.__obj.rerun_orchestration_from_event(
            instance_id,
            event_id,
            new_instance_id=new_instance_id,
            input=input if input_supplied else None,
            overwrite_input=input_supplied,
            new_child_instance_id=new_child_workflow_instance_id,
            app_id=app_id,
        )

    async def rerun_workflow_from_event_with_result(
        self,
        instance_id: str,
        event_id: int,
        *,
        new_instance_id: Optional[str] = None,
        input: Any = UNSET,
        new_child_workflow_instance_id: Optional[str] = None,
        app_id: Optional[str] = None,
    ) -> WorkflowRerunResult:
        """Reruns a workflow instance from an event, and reports whether the sidecar staged it.

           Works like rerun_workflow_from_event.

           With the ``WorkflowsStagedOperations`` preview feature on, a sidecar that has
           no workflow worker connected stages the rerun: it saves it and runs it once a
           worker connects. The result says whether that happened.

        Args:
            instance_id: The unique ID of the workflow instance to rerun.
            event_id: The WorkflowHistoryEvent.event_id to resume from.
            new_instance_id: The ID to give the new instance. Defaults to a random ID.
            input: Replacement input for the event being rerun. Omit it to keep the
            original input; pass None to clear it.
            new_child_workflow_instance_id: The ID to give the new child workflow
            instance. Only accepted when event_id names a child workflow creation event.
            app_id: The optional ID of the app hosting the workflow instance, when it is
            hosted by a different app. See rerun_workflow_from_event.

        Returns:
            The ID of the new workflow instance, and whether the sidecar staged the rerun.

        Raises:
            ValueError: As rerun_workflow_from_event does.
            grpc.aio.AioRpcError: As rerun_workflow_from_event does.
        """
        input_supplied = input is not UNSET
        res = await self.__obj.rerun_orchestration_from_event_with_result(
            instance_id,
            event_id,
            new_instance_id=new_instance_id,
            input=input if input_supplied else None,
            overwrite_input=input_supplied,
            new_child_instance_id=new_child_workflow_instance_id,
            app_id=app_id,
        )
        return WorkflowRerunResult(new_instance_id=res.newInstanceID, staged=res.staged)
