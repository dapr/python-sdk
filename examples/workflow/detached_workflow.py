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


import dapr.ext.workflow as wf

wfr = wf.WorkflowRuntime()


@wfr.workflow
def main_workflow(ctx: wf.DaprWorkflowContext):
    # Returns the new instance ID right away. It is not a task, so there is nothing to yield:
    # the detached workflow runs on its own and its result does not flow back here.
    detached_instance_id = ctx.schedule_new_detached_workflow(detached_workflow, input='order-1234')
    if not ctx.is_replaying:
        print(f'*** Scheduled detached workflow {detached_instance_id}', flush=True)
    return detached_instance_id


@wfr.workflow
def detached_workflow(ctx: wf.DaprWorkflowContext, order_id: str):
    print(f'*** Detached workflow {ctx.instance_id} called with {order_id}', flush=True)
    return f'audit completed for {order_id}'


if __name__ == '__main__':
    wfr.start()

    wf_client = wf.DaprWorkflowClient()
    instance_id = wf_client.schedule_new_workflow(workflow=main_workflow)

    state = wf_client.wait_for_workflow_completion(instance_id)
    detached_instance_id = state.serialized_output.strip('"')
    # The detached workflow is a top-level instance, so it is observed like any other.
    detached_state = wf_client.wait_for_workflow_completion(detached_instance_id)
    print(f'*** Detached workflow result: {detached_state.serialized_output}', flush=True)

    wfr.shutdown()
