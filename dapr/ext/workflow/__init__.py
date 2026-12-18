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

# Import your main classes here
from dapr.ext.workflow._durabletask.task import (
    FailureDetails,
    NonRetryableError,
    TaskFailedError,
)
from dapr.ext.workflow.dapr_workflow_client import DaprWorkflowClient
from dapr.ext.workflow.dapr_workflow_context import DaprWorkflowContext, when_all, when_any
from dapr.ext.workflow.mcp import DaprMCPClient, MCPToolDef
from dapr.ext.workflow.propagation import (
    ActivityResult,
    ChildWorkflowResult,
    PropagatedHistory,
    PropagationNotFoundError,
    PropagationScope,
    WorkflowResult,
)
from dapr.ext.workflow.retry_policy import RetryPolicy
from dapr.ext.workflow.workflow_activity_context import WorkflowActivityContext
from dapr.ext.workflow.workflow_management import (
    UNSET,
    WorkflowHistoryEvent,
    WorkflowHistoryEventType,
    WorkflowInstanceIdPage,
)
from dapr.ext.workflow.workflow_operation_result import (
    WorkflowOperationResult,
    WorkflowRerunResult,
    WorkflowScheduleResult,
)
from dapr.ext.workflow.workflow_runtime import WorkflowRuntime, alternate_name
from dapr.ext.workflow.workflow_schedule import (
    WorkflowSchedule,
    WorkflowSchedulePage,
    WorkflowScheduleRun,
    WorkflowScheduleState,
    WorkflowScheduleStatus,
)
from dapr.ext.workflow.workflow_state import WorkflowState, WorkflowStatus

__all__ = [
    'WorkflowRuntime',
    'DaprWorkflowClient',
    'DaprWorkflowContext',
    'WorkflowActivityContext',
    'WorkflowState',
    'WorkflowStatus',
    'WorkflowHistoryEvent',
    'WorkflowHistoryEventType',
    'WorkflowInstanceIdPage',
    'WorkflowScheduleResult',
    'WorkflowOperationResult',
    'WorkflowRerunResult',
    'WorkflowSchedule',
    'WorkflowSchedulePage',
    'WorkflowScheduleRun',
    'WorkflowScheduleState',
    'WorkflowScheduleStatus',
    'UNSET',
    'when_all',
    'when_any',
    'alternate_name',
    'RetryPolicy',
    'TaskFailedError',
    'NonRetryableError',
    'FailureDetails',
    'PropagationScope',
    'PropagatedHistory',
    'PropagationNotFoundError',
    'WorkflowResult',
    'ActivityResult',
    'ChildWorkflowResult',
    'DaprMCPClient',
    'MCPToolDef',
]
