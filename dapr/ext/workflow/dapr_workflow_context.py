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

from datetime import datetime, timedelta
from typing import Any, Callable, List, Optional, TypeVar, Union
from uuid import UUID

from dapr.ext.workflow._durabletask import task
from dapr.ext.workflow.logger import Logger, LoggerOptions
from dapr.ext.workflow.priority import PriorityLevel
from dapr.ext.workflow.propagation import PropagatedHistory, PropagationScope
from dapr.ext.workflow.retry_policy import RetryPolicy
from dapr.ext.workflow.workflow_activity_context import WorkflowActivityContext
from dapr.ext.workflow.workflow_context import Workflow, WorkflowContext

T = TypeVar('T')
TInput = TypeVar('TInput')
TOutput = TypeVar('TOutput')


class DaprWorkflowContext(WorkflowContext):
    """DaprWorkflowContext that provides proxy access to internal OrchestrationContext instance."""

    def __init__(
        self, ctx: task.OrchestrationContext, logger_options: Optional[LoggerOptions] = None
    ):
        self.__obj = ctx
        self._logger = Logger('DaprWorkflowContext', logger_options)

    # provide proxy access to regular attributes of wrapped object
    def __getattr__(self, name):
        return getattr(self.__obj, name)

    @property
    def instance_id(self) -> str:
        return self.__obj.instance_id

    @property
    def current_utc_datetime(self) -> datetime:
        return self.__obj.current_utc_datetime

    @property
    def is_replaying(self) -> bool:
        return self.__obj.is_replaying

    def set_custom_status(self, custom_status: str) -> None:
        self._logger.debug(f'{self.instance_id}: Setting custom status to {custom_status}')
        self.__obj.set_custom_status(custom_status)

    def new_guid(self) -> UUID:
        self._logger.debug(f'{self.instance_id}: Generating new GUID')
        return self.__obj.new_guid()

    def create_timer(self, fire_at: Union[datetime, timedelta]) -> task.Task:
        self._logger.debug(f'{self.instance_id}: Creating timer to fire at {fire_at} time')
        return self.__obj.create_timer(fire_at)

    def call_activity(
        self,
        activity: Union[Callable[[WorkflowActivityContext, TInput], TOutput], str],
        *,
        input: TInput = None,
        retry_policy: Optional[RetryPolicy] = None,
        app_id: Optional[str] = None,
        propagation: Optional[PropagationScope] = None,
        priority: Optional[PriorityLevel] = None,
    ) -> task.Task[TOutput]:
        retry_obj = retry_policy.obj if retry_policy is not None else None
        # Handle string activity names for multi-app workflow scenarios
        if isinstance(activity, str):
            activity_name = activity
            if app_id is not None:
                self._logger.debug(
                    f'{self.instance_id}: Creating multi-app workflow activity {activity_name} for app {app_id}'
                )
            else:
                self._logger.debug(f'{self.instance_id}: Creating activity {activity_name}')
            return self.__obj.call_activity(
                activity=activity_name,
                input=input,
                retry_policy=retry_obj,
                app_id=app_id,
                propagation=propagation,
                priority=priority,
            )

        # Handle function activity objects (original behavior)
        self._logger.debug(f'{self.instance_id}: Creating activity {activity.__name__}')
        if hasattr(activity, '_dapr_alternate_name'):
            act = activity.__dict__['_dapr_alternate_name']
        else:
            # this case should ideally never happen
            act = activity.__name__
        return self.__obj.call_activity(
            activity=act,
            input=input,
            retry_policy=retry_obj,
            app_id=app_id,
            propagation=propagation,
            priority=priority,
        )

    def call_child_workflow(
        self,
        workflow: Union[Workflow, str],
        *,
        input: Optional[TInput] = None,
        instance_id: Optional[str] = None,
        retry_policy: Optional[RetryPolicy] = None,
        app_id: Optional[str] = None,
        propagation: Optional[PropagationScope] = None,
        priority: Optional[PriorityLevel] = None,
    ) -> task.Task[TOutput]:
        retry_obj = retry_policy.obj if retry_policy is not None else None
        # Handle string workflow names for multi-app workflow scenarios
        if isinstance(workflow, str):
            workflow_name = workflow
            self._logger.debug(f'{self.instance_id}: Creating child workflow {workflow_name}')
            return self.__obj.call_sub_orchestrator(
                workflow_name,
                input=input,
                instance_id=instance_id,
                retry_policy=retry_obj,
                app_id=app_id,
                propagation=propagation,
                priority=priority,
            )

        # Handle function workflow objects (original behavior)
        self._logger.debug(f'{self.instance_id}: Creating child workflow {workflow.__name__}')

        def wf(ctx: task.OrchestrationContext, inp: TInput):
            daprWfContext = DaprWorkflowContext(ctx, self._logger.get_options())
            return workflow(daprWfContext, inp)

        # copy workflow name so durabletask.worker can find the orchestrator in its registry

        if hasattr(workflow, '_dapr_alternate_name'):
            wf.__name__ = workflow.__dict__['_dapr_alternate_name']
        else:
            # this case should ideally never happen
            wf.__name__ = workflow.__name__
        return self.__obj.call_sub_orchestrator(
            wf,
            input=input,
            instance_id=instance_id,
            retry_policy=retry_obj,
            app_id=app_id,
            propagation=propagation,
            priority=priority,
        )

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
        if isinstance(workflow, str):
            workflow_name = workflow
        else:
            workflow_name = getattr(workflow, '_dapr_alternate_name', workflow.__name__)
        self._logger.debug(f'{self.instance_id}: Scheduling detached workflow {workflow_name}')
        return self.__obj.schedule_new_detached_workflow(
            workflow_name,
            input=input,
            instance_id=instance_id,
            start_at=start_at,
            app_id=app_id,
            priority=priority,
        )

    def get_propagated_history(self) -> Optional[PropagatedHistory]:
        return self.__obj.get_propagated_history()

    def wait_for_external_event(
        self,
        name: str,
        *,
        timeout: Optional[Union[datetime, timedelta]] = None,
    ) -> task.Task:
        self._logger.debug(f'{self.instance_id}: Waiting for external event {name}')
        return self.__obj.wait_for_external_event(name, timeout=timeout)

    def continue_as_new(self, new_input: Any, *, save_events: bool = False) -> None:
        self._logger.debug(f'{self.instance_id}: Continuing as new')
        self.__obj.continue_as_new(new_input, save_events=save_events)

    def is_patched(self, patch_name: str) -> bool:
        self._logger.debug(f'{self.instance_id}: Checking if {patch_name} is patched')
        return self.__obj.is_patched(patch_name)


def when_all(tasks: List[task.Task[T]]) -> task.WhenAllTask[T]:
    """Returns a task that completes once all of the provided tasks complete,
    surfacing the first failure (if any) only after every task has finished."""
    return task.when_all(tasks)


def when_any(tasks: List[task.Task]) -> task.WhenAnyTask:
    """Returns a task that completes when any of the provided tasks complete or fail."""
    return task.when_any(tasks)
