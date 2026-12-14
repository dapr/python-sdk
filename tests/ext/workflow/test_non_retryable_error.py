# -*- coding: utf-8 -*-

"""
Copyright 2026 The Dapr Authors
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

import logging
import unittest
from datetime import datetime, timedelta, timezone

import dapr.ext.workflow as wf
import dapr.ext.workflow._durabletask.internal.helpers as helpers
import dapr.ext.workflow._durabletask.internal.protos as pb
from dapr.ext.workflow import NonRetryableError, RetryPolicy
from dapr.ext.workflow._durabletask import task, worker

TEST_INSTANCE_ID = 'non-retryable-instance'


class NonRetryableErrorExportTest(unittest.TestCase):
    def test_public_class_is_the_runtime_class(self):
        self.assertIs(NonRetryableError, task.NonRetryableError)

    def test_listed_in_all(self):
        self.assertIn('NonRetryableError', wf.__all__)

    def test_activity_raising_public_error_is_not_retried(self):
        def failing_activity(ctx, _):
            raise NonRetryableError('boom')

        retry_policy = RetryPolicy(
            first_retry_interval=timedelta(seconds=1),
            max_number_of_attempts=3,
        )

        def orchestrator(ctx: task.OrchestrationContext, _):
            yield ctx.call_activity(failing_activity, retry_policy=retry_policy.obj)

        registry = worker._Registry()
        orchestrator_name = registry.add_orchestrator(orchestrator)

        current_timestamp = datetime.now(timezone.utc)
        activity_name = task.get_name(failing_activity)
        old_events = [
            helpers.new_workflow_started_event(timestamp=current_timestamp),
            helpers.new_execution_started_event(orchestrator_name, TEST_INSTANCE_ID, None),
            helpers.new_task_scheduled_event(1, activity_name),
        ]
        new_events = [
            helpers.new_workflow_started_event(timestamp=current_timestamp),
            helpers.new_task_failed_event(1, NonRetryableError('boom')),
        ]

        executor = worker._OrchestrationExecutor(registry, logging.getLogger(__name__))
        result = executor.execute(TEST_INSTANCE_ID, old_events, new_events)

        self.assertEqual(1, len(result.actions))
        self.assertTrue(result.actions[0].HasField('completeWorkflow'))
        complete_action = result.actions[0].completeWorkflow
        self.assertEqual(pb.ORCHESTRATION_STATUS_FAILED, complete_action.workflowStatus)
        self.assertIn('Activity task #1 failed: boom', complete_action.failureDetails.errorMessage)


if __name__ == '__main__':
    unittest.main()
