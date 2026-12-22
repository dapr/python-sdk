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

"""Tests for priority levels on workflow starts and on activity, child and detached calls."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Callable
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import dapr.ext.workflow._durabletask.internal.helpers as helpers
import dapr.ext.workflow._durabletask.internal.protos as pb
from dapr.ext.workflow import PriorityLevel
from dapr.ext.workflow._durabletask import task, worker
from dapr.ext.workflow._durabletask.aio.client import AsyncTaskHubGrpcClient
from dapr.ext.workflow._durabletask.client import TaskHubGrpcClient
from dapr.ext.workflow.priority import new_priority

TEST_LOGGER = logging.getLogger('tests')
TEST_INSTANCE_ID = 'priority-instance'
UNKNOWN_LEVEL: Any = 42
SET_LEVELS = [level for level in PriorityLevel if level is not PriorityLevel.UNSPECIFIED]


def _no_op_activity(_ctx, _inp):
    return None


def _run_first_turn(orchestrator: Callable[..., Any]) -> list[pb.WorkflowAction]:
    registry = worker._Registry()
    name = registry.add_orchestrator(orchestrator)
    executor = worker._OrchestrationExecutor(registry, TEST_LOGGER)
    started_events = [
        helpers.new_workflow_started_event(),
        helpers.new_execution_started_event(name, TEST_INSTANCE_ID, encoded_input=None),
    ]
    result = executor.execute(TEST_INSTANCE_ID, [], started_events)
    return result.actions


# --- PriorityLevel and new_priority ------------------------------------------


def test_priority_levels_match_the_proto_enum():
    proto_names = {pb.PriorityLevel.Name(level.value) for level in PriorityLevel}
    expected_names = {f'PRIORITY_LEVEL_{level.name}' for level in PriorityLevel}

    assert proto_names == expected_names
    assert len(PriorityLevel) == len(pb.PriorityLevel.values())


@pytest.mark.parametrize('level', [None, PriorityLevel.UNSPECIFIED, 0])
def test_new_priority_leaves_an_unset_level_unset(level):
    assert new_priority(level) is None


@pytest.mark.parametrize('level', SET_LEVELS)
def test_new_priority_carries_each_level(level):
    priority_pb = new_priority(level)

    assert priority_pb is not None
    assert priority_pb.HasField('priorityLevel')
    assert priority_pb.priorityLevel == level.value


def test_new_priority_accepts_the_proto_value_of_a_level():
    priority_pb = new_priority(pb.PRIORITY_LEVEL_HIGH)  # type: ignore[arg-type]

    assert priority_pb is not None
    assert priority_pb.priorityLevel == pb.PRIORITY_LEVEL_HIGH


@pytest.mark.parametrize('level', [UNKNOWN_LEVEL, -1, 'HIGH', True, 4.0])
def test_new_priority_rejects_an_unknown_level(level):
    with pytest.raises(ValueError, match='unknown priority level'):
        new_priority(level)


# --- Workflow calls -----------------------------------------------------------


def test_calls_send_no_priority_by_default():
    def orchestrator(ctx: task.OrchestrationContext, _):
        ctx.schedule_new_detached_workflow('Detached')
        yield task.when_all(
            [ctx.call_activity(_no_op_activity), ctx.call_sub_orchestrator('ChildWf')]
        )

    actions = _run_first_turn(orchestrator)

    assert len(actions) == 3
    assert not actions[0].createDetachedWorkflow.HasField('priority')
    assert not actions[1].scheduleTask.HasField('priority')
    assert not actions[2].createChildWorkflow.HasField('priority')


def test_calls_send_their_priority():
    def orchestrator(ctx: task.OrchestrationContext, _):
        ctx.schedule_new_detached_workflow('Detached', priority=PriorityLevel.CRITICAL)
        yield task.when_all(
            [
                ctx.call_activity(_no_op_activity, priority=PriorityLevel.HIGH),
                ctx.call_sub_orchestrator('ChildWf', priority=PriorityLevel.BACKGROUND),
            ]
        )

    actions = _run_first_turn(orchestrator)

    assert len(actions) == 3
    assert actions[0].createDetachedWorkflow.priority.priorityLevel == pb.PRIORITY_LEVEL_CRITICAL
    assert actions[1].scheduleTask.priority.priorityLevel == pb.PRIORITY_LEVEL_HIGH
    assert actions[2].createChildWorkflow.priority.priorityLevel == pb.PRIORITY_LEVEL_BACKGROUND


def test_calls_with_an_unspecified_level_send_no_priority():
    def orchestrator(ctx: task.OrchestrationContext, _):
        ctx.schedule_new_detached_workflow('Detached', priority=PriorityLevel.UNSPECIFIED)
        yield task.when_all(
            [
                ctx.call_activity(_no_op_activity, priority=PriorityLevel.UNSPECIFIED),
                ctx.call_sub_orchestrator('ChildWf', priority=PriorityLevel.UNSPECIFIED),
            ]
        )

    actions = _run_first_turn(orchestrator)

    assert len(actions) == 3
    assert not actions[0].createDetachedWorkflow.HasField('priority')
    assert not actions[1].scheduleTask.HasField('priority')
    assert not actions[2].createChildWorkflow.HasField('priority')


@pytest.mark.parametrize(
    'call',
    [
        lambda ctx: ctx.call_activity(_no_op_activity, priority=UNKNOWN_LEVEL),
        lambda ctx: ctx.call_sub_orchestrator('ChildWf', priority=UNKNOWN_LEVEL),
        lambda ctx: ctx.schedule_new_detached_workflow('Detached', priority=UNKNOWN_LEVEL),
    ],
    ids=['activity', 'child', 'detached'],
)
def test_a_call_with_an_unknown_level_fails_the_workflow(call):
    def orchestrator(ctx: task.OrchestrationContext, _):
        yield call(ctx)

    actions = _run_first_turn(orchestrator)

    assert len(actions) == 1
    complete_action = actions[0].completeWorkflow
    assert complete_action.workflowStatus == pb.ORCHESTRATION_STATUS_FAILED
    assert complete_action.failureDetails.errorType == 'ValueError'
    assert 'unknown priority level' in complete_action.failureDetails.errorMessage


def test_a_rejected_call_does_not_shift_later_ids():
    ctx = worker._RuntimeOrchestrationContext(TEST_INSTANCE_ID)

    with pytest.raises(ValueError):
        ctx.call_activity(_no_op_activity, priority=UNKNOWN_LEVEL)
    with pytest.raises(ValueError):
        ctx.call_sub_orchestrator('ChildWf', priority=UNKNOWN_LEVEL)
    with pytest.raises(ValueError):
        ctx.schedule_new_detached_workflow('Detached', priority=UNKNOWN_LEVEL)

    spawned_id = ctx.schedule_new_detached_workflow('Detached')
    ctx.call_activity(_no_op_activity)

    assert spawned_id == f'{TEST_INSTANCE_ID}-0'
    assert sorted(ctx._pending_actions) == [1, 2]


def test_activity_retry_keeps_the_priority():
    def failing_activity(_ctx, _):
        raise ValueError('boom')

    def orchestrator(ctx: task.OrchestrationContext, _):
        retry_policy = task.RetryPolicy(
            first_retry_interval=timedelta(seconds=1), max_number_of_attempts=2
        )
        yield ctx.call_activity(
            failing_activity, retry_policy=retry_policy, priority=PriorityLevel.LOW
        )

    registry = worker._Registry()
    name = registry.add_orchestrator(orchestrator)
    timestamp = datetime(2020, 1, 1, 12, 0, 0)
    old_events = [
        helpers.new_workflow_started_event(timestamp=timestamp),
        helpers.new_execution_started_event(name, TEST_INSTANCE_ID, encoded_input=None),
        helpers.new_task_scheduled_event(1, task.get_name(failing_activity)),
        helpers.new_task_failed_event(1, ValueError('boom')),
    ]
    retry_at = timestamp + timedelta(seconds=1)
    new_events = [
        helpers.new_workflow_started_event(retry_at),
        helpers.new_timer_created_event(2, retry_at),
        helpers.new_timer_fired_event(2, retry_at),
    ]

    executor = worker._OrchestrationExecutor(registry, TEST_LOGGER)
    result = executor.execute(TEST_INSTANCE_ID, old_events, new_events)

    assert len(result.actions) == 1
    retried = result.actions[0].scheduleTask
    assert retried.priority.priorityLevel == pb.PRIORITY_LEVEL_LOW


def test_child_workflow_retry_keeps_the_priority():
    def orchestrator(ctx: task.OrchestrationContext, _):
        retry_policy = task.RetryPolicy(
            first_retry_interval=timedelta(seconds=1), max_number_of_attempts=2
        )
        yield ctx.call_sub_orchestrator(
            'ChildWf', retry_policy=retry_policy, priority=PriorityLevel.HIGH
        )

    registry = worker._Registry()
    name = registry.add_orchestrator(orchestrator)
    timestamp = datetime(2020, 1, 1, 12, 0, 0)
    old_events = [
        helpers.new_workflow_started_event(timestamp=timestamp),
        helpers.new_execution_started_event(name, TEST_INSTANCE_ID, encoded_input=None),
        helpers.new_child_workflow_created_event(1, 'ChildWf', f'{TEST_INSTANCE_ID}:0001'),
        helpers.new_child_workflow_failed_event(1, ValueError('child failed')),
    ]
    retry_at = timestamp + timedelta(seconds=1)
    new_events = [
        helpers.new_workflow_started_event(retry_at),
        helpers.new_timer_created_event(2, retry_at),
        helpers.new_timer_fired_event(2, retry_at),
    ]

    executor = worker._OrchestrationExecutor(registry, TEST_LOGGER)
    result = executor.execute(TEST_INSTANCE_ID, old_events, new_events)

    assert len(result.actions) == 1
    retried = result.actions[0].createChildWorkflow
    assert retried.priority.priorityLevel == pb.PRIORITY_LEVEL_HIGH


# --- Workflow start -----------------------------------------------------------


def _make_sync_client() -> TaskHubGrpcClient:
    with patch('grpc.insecure_channel'):
        hub_client = TaskHubGrpcClient(host_address='localhost:1')
    stub = MagicMock()
    stub.StartInstance.return_value = pb.CreateInstanceResponse(instanceId=TEST_INSTANCE_ID)
    hub_client._stub = stub
    return hub_client


def _make_async_client() -> AsyncTaskHubGrpcClient:
    hub_client = AsyncTaskHubGrpcClient(host_address='localhost:1')
    stub = AsyncMock()
    stub.StartInstance.return_value = pb.CreateInstanceResponse(instanceId=TEST_INSTANCE_ID)
    hub_client._stub = stub
    return hub_client


def test_sync_client_sends_the_start_priority():
    hub_client = _make_sync_client()
    start_instance = hub_client._stub.StartInstance

    hub_client.schedule_new_orchestration('wf')
    assert not start_instance.call_args[0][0].HasField('priority')

    hub_client.schedule_new_orchestration('wf', priority=PriorityLevel.HIGH)
    assert start_instance.call_args[0][0].priority.priorityLevel == pb.PRIORITY_LEVEL_HIGH

    hub_client.schedule_new_orchestration_with_result('wf', priority=PriorityLevel.LOW)
    assert start_instance.call_args[0][0].priority.priorityLevel == pb.PRIORITY_LEVEL_LOW


def test_sync_client_rejects_an_unknown_start_level_before_sending():
    hub_client = _make_sync_client()

    with pytest.raises(ValueError, match='unknown priority level'):
        hub_client.schedule_new_orchestration('wf', priority=UNKNOWN_LEVEL)
    hub_client._stub.StartInstance.assert_not_called()


@pytest.mark.asyncio
async def test_async_client_sends_the_start_priority():
    hub_client = _make_async_client()
    start_instance = hub_client._stub.StartInstance

    await hub_client.schedule_new_orchestration('wf')
    assert not start_instance.call_args[0][0].HasField('priority')

    await hub_client.schedule_new_orchestration('wf', priority=PriorityLevel.CRITICAL)
    assert start_instance.call_args[0][0].priority.priorityLevel == pb.PRIORITY_LEVEL_CRITICAL

    await hub_client.schedule_new_orchestration_with_result('wf', priority=PriorityLevel.NORMAL)
    assert start_instance.call_args[0][0].priority.priorityLevel == pb.PRIORITY_LEVEL_NORMAL


@pytest.mark.asyncio
async def test_async_client_rejects_an_unknown_start_level_before_sending():
    hub_client = _make_async_client()

    with pytest.raises(ValueError, match='unknown priority level'):
        await hub_client.schedule_new_orchestration('wf', priority=UNKNOWN_LEVEL)
    hub_client._stub.StartInstance.assert_not_called()
