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

import unittest
import uuid
from datetime import datetime
from unittest import mock

import dapr.ext.workflow._durabletask.internal.protos as pb
from dapr.ext.workflow import PriorityLevel, PropagatedHistory
from dapr.ext.workflow._durabletask import worker
from dapr.ext.workflow.dapr_workflow_context import DaprWorkflowContext
from dapr.ext.workflow.workflow_activity_context import WorkflowActivityContext

mock_date_time = datetime(2023, 4, 27)
mock_instance_id = 'instance001'
mock_create_timer = 'create_timer'
mock_call_activity = 'call_activity'
mock_call_sub_orchestrator = 'call_sub_orchestrator'
mock_custom_status = 'custom_status'
mock_detached_instance_id = 'detached001'


class FakeOrchestrationContext:
    def __init__(self):
        self.instance_id = mock_instance_id
        self.custom_status = None
        self._propagated_history = None
        self.last_priority = None

    def create_timer(self, fire_at):
        return mock_create_timer

    def call_activity(
        self, activity, input, app_id, retry_policy=None, propagation=None, priority=None
    ):
        self.last_priority = priority
        return mock_call_activity

    def call_sub_orchestrator(
        self,
        orchestrator,
        input,
        instance_id,
        app_id,
        retry_policy=None,
        propagation=None,
        priority=None,
    ):
        self.last_priority = priority
        return mock_call_sub_orchestrator

    def schedule_new_detached_workflow(
        self, orchestrator, input, instance_id, start_at, app_id, priority=None
    ):
        self.detached_call = (orchestrator, input, instance_id, start_at, app_id)
        self.last_priority = priority
        return mock_detached_instance_id

    def set_custom_status(self, custom_status):
        self.custom_status = custom_status

    def get_propagated_history(self):
        return self._propagated_history


class DaprWorkflowContextTest(unittest.TestCase):
    def mock_client_activity(ctx: WorkflowActivityContext, input):
        print(f'{input}!', flush=True)

    def mock_client_child_wf(ctx: DaprWorkflowContext, input):
        print(f'{input}')

    def test_workflow_context_functions(self):
        with mock.patch(
            'dapr.ext.workflow._durabletask.worker._RuntimeOrchestrationContext',
            return_value=FakeOrchestrationContext(),
        ):
            fakeContext = worker._RuntimeOrchestrationContext(mock_instance_id)
            dapr_wf_ctx = DaprWorkflowContext(fakeContext)
            call_activity_result = dapr_wf_ctx.call_activity(self.mock_client_activity, input=None)
            assert call_activity_result == mock_call_activity

            call_sub_orchestrator_result = dapr_wf_ctx.call_child_workflow(
                self.mock_client_child_wf
            )
            assert call_sub_orchestrator_result == mock_call_sub_orchestrator

            create_timer_result = dapr_wf_ctx.create_timer(mock_date_time)
            assert create_timer_result == mock_create_timer

            dapr_wf_ctx.set_custom_status(mock_custom_status)
            assert fakeContext.custom_status == mock_custom_status

    def test_schedule_new_detached_workflow_delegates_to_inner_context(self):
        fake_context = FakeOrchestrationContext()
        dapr_wf_ctx = DaprWorkflowContext(fake_context)

        by_name_id = dapr_wf_ctx.schedule_new_detached_workflow(
            'other_wf', input=1, instance_id='id-1', start_at=mock_date_time, app_id='app'
        )
        assert by_name_id == mock_detached_instance_id
        assert fake_context.detached_call == ('other_wf', 1, 'id-1', mock_date_time, 'app')

        by_function_id = dapr_wf_ctx.schedule_new_detached_workflow(self.mock_client_child_wf)
        assert by_function_id == mock_detached_instance_id
        assert fake_context.detached_call == ('mock_client_child_wf', None, None, None, None)

        self.mock_client_child_wf.__func__._dapr_alternate_name = 'registered_name'
        try:
            dapr_wf_ctx.schedule_new_detached_workflow(self.mock_client_child_wf)
        finally:
            del self.mock_client_child_wf.__func__._dapr_alternate_name
        assert fake_context.detached_call[0] == 'registered_name'

    def test_priority_is_forwarded_to_inner_context(self):
        fake_context = FakeOrchestrationContext()
        dapr_wf_ctx = DaprWorkflowContext(fake_context)

        dapr_wf_ctx.call_activity(self.mock_client_activity, priority=PriorityLevel.HIGH)
        assert fake_context.last_priority is PriorityLevel.HIGH
        dapr_wf_ctx.call_activity('remote_activity', app_id='app', priority=PriorityLevel.LOW)
        assert fake_context.last_priority is PriorityLevel.LOW

        dapr_wf_ctx.call_child_workflow(self.mock_client_child_wf, priority=PriorityLevel.NORMAL)
        assert fake_context.last_priority is PriorityLevel.NORMAL
        dapr_wf_ctx.call_child_workflow('remote_wf', priority=PriorityLevel.BACKGROUND)
        assert fake_context.last_priority is PriorityLevel.BACKGROUND

        dapr_wf_ctx.schedule_new_detached_workflow('other_wf', priority=PriorityLevel.CRITICAL)
        assert fake_context.last_priority is PriorityLevel.CRITICAL

        dapr_wf_ctx.call_activity(self.mock_client_activity)
        assert fake_context.last_priority is None

    def test_get_propagated_history_proxies_inner_context(self):
        with mock.patch(
            'dapr.ext.workflow._durabletask.worker._RuntimeOrchestrationContext',
            return_value=FakeOrchestrationContext(),
        ):
            fake = worker._RuntimeOrchestrationContext(mock_instance_id)
            history_proto = pb.PropagatedHistory(
                scope=pb.HISTORY_PROPAGATION_SCOPE_OWN_HISTORY,
                chunks=[
                    pb.PropagatedHistoryChunk(
                        appId='upstream',
                        instanceId='upstream-1',
                        workflowName='Caller',
                        rawEvents=[
                            pb.HistoryEvent(
                                eventId=0,
                                executionStarted=pb.ExecutionStartedEvent(name='Caller'),
                            ).SerializeToString(),
                        ],
                    ),
                ],
            )
            fake._propagated_history = PropagatedHistory.from_proto(history_proto)
            dapr_wf_ctx = DaprWorkflowContext(fake)

            history = dapr_wf_ctx.get_propagated_history()
            assert history is not None
            assert history.get_app_ids() == ['upstream']

    def test_get_propagated_history_returns_none_when_not_set(self):
        with mock.patch(
            'dapr.ext.workflow._durabletask.worker._RuntimeOrchestrationContext',
            return_value=FakeOrchestrationContext(),
        ):
            fake = worker._RuntimeOrchestrationContext(mock_instance_id)
            dapr_wf_ctx = DaprWorkflowContext(fake)
            assert dapr_wf_ctx.get_propagated_history() is None

    def test_new_guid_is_unique_within_execution_and_deterministic_across_replays(self):
        instance_id = 'abc'
        ctx1 = DaprWorkflowContext(worker._RuntimeOrchestrationContext(instance_id))
        ctx2 = DaprWorkflowContext(worker._RuntimeOrchestrationContext(instance_id))
        guid_count = 3
        g1 = [ctx1.new_guid() for _ in range(guid_count)]
        g2 = [ctx2.new_guid() for _ in range(guid_count)]

        assert all(isinstance(g, uuid.UUID) for g in g1)
        assert len(set(g1)) == guid_count  # unique within an execution
        assert g1 == g2  # deterministic across replays
