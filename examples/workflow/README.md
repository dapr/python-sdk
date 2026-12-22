# Workflow Examples

This directory contains examples of using the [Dapr Workflow](https://docs.dapr.io/developing-applications/building-blocks/workflow/) extension. You can find additional information about these examples in the [Dapr Workflow Application Patterns docs](https://docs.dapr.io/developing-applications/building-blocks/workflow/workflow-patterns#tabs-0-python).

## Prerequisites

- [Dapr CLI and initialized environment](https://docs.dapr.io/getting-started)
- [Install Python 3.10+](https://www.python.org/downloads/)

### Install requirements

You can install dapr SDK package using pip command:

```sh
pip3 install -r requirements.txt
```

## Running the samples

Each of the examples in this directory can be run directly from the command line.

### Simple Workflow
This example represents a workflow that manages counters through a series of activities and child workflows.
It shows several Dapr Workflow features including:
- Basic activity execution with counter increments
- Retryable activities with configurable retry policies
- Child workflow orchestration with retry logic
- External event handling with timeouts
- Workflow state management (pause/resume)
- Activity error handling and retry backoff
- Global state tracking across workflow components
- Workflow lifecycle management (start, pause, resume, purge)

<!--STEP
name: Run the simple workflow example
expected_stdout_lines:
  - "Hi Counter!"
  - "New counter value is: 1!"
  - "New counter value is: 11!"
  - "Retry count value is: 0!"
  - "Retry count value is: 1! This print statement verifies retry"
  - "Appending 1 to child_orchestrator_string!"
  - "Appending a to child_orchestrator_string!"
  - "Appending a to child_orchestrator_string!"
  - "Appending 2 to child_orchestrator_string!"
  - "Appending b to child_orchestrator_string!"
  - "Appending b to child_orchestrator_string!"
  - "Appending 3 to child_orchestrator_string!"
  - "Appending c to child_orchestrator_string!"
  - "Appending c to child_orchestrator_string!"
  - "Get response from hello_world_wf after pause call: SUSPENDED"
  - "Get response from hello_world_wf after resume call: RUNNING"
  - "New counter value is: 111!"
  - "New counter value is: 1111!"
  - "Workflow completed! Result: Completed"
timeout_seconds: 30
-->

```sh
dapr run --app-id wf-simple-example -- python3 simple.py
```
<!--END_STEP-->

The output of this example should look like this:

```
 - "Hi Counter!"
  - "New counter value is: 1!"
  - "New counter value is: 11!"
  - "Retry count value is: 0!"
  - "Retry count value is: 1! This print statement verifies retry"
  - "Appending 1 to child_orchestrator_string!"
  - "Appending a to child_orchestrator_string!"
  - "Appending a to child_orchestrator_string!"
  - "Appending 2 to child_orchestrator_string!"
  - "Appending b to child_orchestrator_string!"
  - "Appending b to child_orchestrator_string!"
  - "Appending 3 to child_orchestrator_string!"
  - "Appending c to child_orchestrator_string!"
  - "Appending c to child_orchestrator_string!"
  - "Get response from hello_world_wf after pause call: SUSPENDED"
  - "Get response from hello_world_wf after resume call: RUNNING"
  - "New counter value is: 111!"
  - "New counter value is: 1111!"
  - "Workflow completed! Result: Completed"
```

### Simple Workflow with async workflow client
This example represents a workflow that manages counters through a series of activities and child workflows. It features using the async workflow client.
It shows several Dapr Workflow features including:
- Basic activity execution with counter increments
- Retryable activities with configurable retry policies
- Child workflow orchestration with retry logic
- External event handling with timeouts
- Workflow state management (pause/resume)
- Activity error handling and retry backoff
- Global state tracking across workflow components
- Workflow lifecycle management (start, pause, resume, purge)

<!--STEP
name: Run the simple workflow example
expected_stdout_lines:
  - "Hi Counter!"
  - "New counter value is: 1!"
  - "New counter value is: 11!"
  - "Retry count value is: 0!"
  - "Retry count value is: 1! This print statement verifies retry"
  - "Appending 1 to child_orchestrator_string!"
  - "Appending a to child_orchestrator_string!"
  - "Appending a to child_orchestrator_string!"
  - "Appending 2 to child_orchestrator_string!"
  - "Appending b to child_orchestrator_string!"
  - "Appending b to child_orchestrator_string!"
  - "Appending 3 to child_orchestrator_string!"
  - "Appending c to child_orchestrator_string!"
  - "Appending c to child_orchestrator_string!"
  - "Get response from hello_world_wf after pause call: SUSPENDED"
  - "Get response from hello_world_wf after resume call: RUNNING"
  - "New counter value is: 111!"
  - "New counter value is: 1111!"
  - "Workflow completed! Result: Completed"
timeout_seconds: 30
-->

```sh
dapr run --app-id wf-simple-aio-example -- python3 simple_aio_client.py
```
<!--END_STEP-->

The output of this example should look like this:

```
 - "Hi Counter!"
  - "New counter value is: 1!"
  - "New counter value is: 11!"
  - "Retry count value is: 0!"
  - "Retry count value is: 1! This print statement verifies retry"
  - "Appending 1 to child_orchestrator_string!"
  - "Appending a to child_orchestrator_string!"
  - "Appending a to child_orchestrator_string!"
  - "Appending 2 to child_orchestrator_string!"
  - "Appending b to child_orchestrator_string!"
  - "Appending b to child_orchestrator_string!"
  - "Appending 3 to child_orchestrator_string!"
  - "Appending c to child_orchestrator_string!"
  - "Appending c to child_orchestrator_string!"
  - "Get response from hello_world_wf after pause call: SUSPENDED"
  - "Get response from hello_world_wf after resume call: RUNNING"
  - "New counter value is: 111!"
  - "New counter value is: 1111!"
  - "Workflow completed! Result: Completed"
```

### Task Chaining

This example demonstrates how to chain "activity" tasks together in a workflow. You can run this sample using the following command:
<!--STEP
name: Run the task chaining example
expected_stdout_lines:
  - "Step 1: Received input: 42."
  - "Step 2: Received input: 43."
  - "Step 3: Received input: 86."
  - "Workflow completed! Status: WorkflowStatus.COMPLETED"
timeout_seconds: 30
-->

```sh
dapr run --app-id wfexample -- python3 task_chaining.py
```
<!--END_STEP-->

The output of this example should look like this:

```
Workflow started. Instance ID: b716208586c24829806b44b62816b598
Step 1: Received input: 42.
Step 2: Received input: 43.
Step 3: Received input: 86.
Workflow completed! Status: WorkflowStatus.COMPLETED
```

### Fan-out/Fan-in

This example demonstrates how to fan-out a workflow into multiple parallel tasks, and then fan-in the results of those tasks. You can run this sample using the following command:

<!--STEP
name: Run the fan-out/fan-in example
match_order: none
expected_stdout_lines:
  - "Processing work item: 1."
  - "Processing work item: 2."
  - "Processing work item: 3."
  - "Processing work item: 4."
  - "Processing work item: 5."
  - "Processing work item: 6."
  - "Processing work item: 7."
  - "Processing work item: 8."
  - "Processing work item: 9."
  - "Processing work item: 10."
  - "Work item 1 processed. Result: 2."
  - "Work item 2 processed. Result: 4."
  - "Work item 3 processed. Result: 6."
  - "Work item 4 processed. Result: 8."
  - "Work item 5 processed. Result: 10."
  - "Work item 6 processed. Result: 12."
  - "Work item 7 processed. Result: 14."
  - "Work item 8 processed. Result: 16."
  - "Work item 9 processed. Result: 18."
  - "Work item 10 processed. Result: 20."
  - "Final result: 110."
timeout_seconds: 30
-->

```sh
dapr run --app-id wfexample -- python3 fan_out_fan_in.py
```
<!--END_STEP-->

The output of this sample should look like this:

```
Workflow started. Instance ID: 2e656befbb304e758776e30642b75944
Processing work item: 1.
Processing work item: 2.
Processing work item: 3.
Processing work item: 4.
Processing work item: 5.
Processing work item: 6.
Processing work item: 7.
Processing work item: 8.
Processing work item: 9.
Processing work item: 10.
Work item 1 processed. Result: 2.
Work item 2 processed. Result: 4.
Work item 3 processed. Result: 6.
Work item 4 processed. Result: 8.
Work item 5 processed. Result: 10.
Work item 6 processed. Result: 12.
Work item 7 processed. Result: 14.
Work item 8 processed. Result: 16.
Work item 9 processed. Result: 18.
Work item 10 processed. Result: 20.
Final result: 110.
```

Note that the ordering of the work-items is non-deterministic since they are all running in parallel.

### Human Interaction

This example demonstrates how to use a workflow to interact with a human user. This example requires input from the user, so you'll need to have a separate command for the Dapr CLI and the Python app.

The Dapr CLI can be started using the following command:

```sh
dapr run --app-id wfexample
```

In a separate terminal window, run the following command to start the Python workflow app:

```sh
 python3 human_approval.py
 ```

When you run the example, you will see output as well as a prompt like this:

```
*** Requesting approval from user for order: namespace(cost=2000, product='MyProduct', quantity=1)
Press [ENTER] to approve the order...
```

Press the `ENTER` key to continue the workflow. If `ENTER` is pressed before the hardcoded timeout expires, then the following output will be displayed:

```
*** Placing order: namespace(cost=2000, product='MyProduct', quantity=1)
Workflow completed! Result: "Approved by 'Me'"
```

However, if the timeout expires before `ENTER` is pressed, then the following output will be displayed:

```
*** Workflow timed out!
```

### Monitor

This example demonstrates how to eternally running workflow that polls an endpoint to detect service health events. This example requires input from the user, so you'll need to have a separate command for the Dapr CLI and the Python app.

The Dapr CLI can be started using the following command:

```sh
dapr run --app-id wfexample
```

In a separate terminal window, run the following command to start the Python workflow app:

```sh
python3 monitor.py
```

The workflow runs forever, or until the app is stopped. While it is running, it will periodically report information about whether a "job" is healthy or unhealthy. After several minutes, the output of this workflow will look something like this (note that the healthy and unhealthy message ordering is completely random):

```
Press Enter to stop...
Job 'job1' is healthy.
Job 'job1' is healthy.
Job 'job1' is unhealthy.
*** Alert: Job 'job1' is unhealthy!
Job 'job1' is healthy.
Job 'job1' is healthy.
Job 'job1' is healthy.
Job 'job1' is unhealthy.
*** Alert: Job 'job1' is unhealthy!
Job 'job1' is unhealthy.
```

This workflow runs forever or until you press `ENTER` to stop it. Starting the app again after stopping it will cause the same workflow instance to resume where it left off.

### Child Workflow

This example demonstrates how to call a child workflow. The Dapr CLI can be started using the following command:

```sh
dapr run --app-id wfexample
```

In a separate terminal window, run the following command to start the Python workflow app:

```sh
python3 child_workflow.py
```

When you run the example, you will see output like this:
```
...
*** Calling child workflow 29a7592a1e874b07aad2bb58de309a51-child
*** Child workflow 6feadc5370184b4998e50875b20084f6 called
...
```


### Multi-app Workflows

This example demonstrates how to call child workflows and activities in different apps. The multiple Dapr CLI instances can be started using the following commands:

<!-- STEP
name: Run apps
expected_stdout_lines:
  - 'app1 - triggering app1 workflow'
  - 'app1 - received workflow call'
  - 'app1 - triggering app2 workflow'
  - 'app2 - received workflow call'
  - 'app2 - triggering app3 activity'
  - 'app3 - received activity call'
  - 'app3 - returning activity result'
  - 'app2 - received activity result'
  - 'app2 - returning workflow result'
  - 'app1 - received workflow result'
  - 'app1 - returning workflow result'
background: true
sleep: 20
-->

```sh
dapr run --app-id wfexample3 -- python3 multi-app3.py &
dapr run --app-id wfexample2 -- python3 multi-app2.py &
dapr run --app-id wfexample1 -- python3 multi-app1.py
```
<!-- END_STEP -->

When you run the apps, you will see output like this:
```
...
app1 - triggering app2 workflow
app2 - triggering app3 activity
...
```
among others. This shows that the workflow calls are working as expected.

#### Cross-app client operations

The multi-app examples above call across apps from inside a workflow. Client
operations can target another app too: pass `app_id` to
`schedule_new_workflow` and to the operations that follow, and each one is
applied to the instance owned by that app. The caller registers no workflow of
its own. Whether it is permitted is governed by the target app's
`WorkflowAccessPolicy`.

<!-- STEP
name: Run cross-app client
expected_stdout_lines:
  - 'client - scheduling a workflow on the host app'
  - 'host - workflow started'
  - 'client - remote workflow is RUNNING'
  - 'client - paused the remote workflow'
  - 'client - resumed the remote workflow'
  - 'client - remote workflow is COMPLETED'
  - 'client - purged the remote workflow'
background: true
sleep: 20
-->

```sh
dapr run --app-id wfcrossapphost -- python3 cross-app-client-host.py &
dapr run --app-id wfcrossappclient -- python3 cross-app-client.py
```
<!-- END_STEP -->

Requires a Dapr runtime with cross-app workflow support. Against an older
runtime the app ID is ignored and every operation applies to the caller's own
app.

#### Error handling on activity calls

This example demonstrates how the error handling works on activity calls in multi-app workflows.

Error handling on activity calls in multi-app workflows works as normal workflow activity calls.

In this example we run `app3` in failing mode, which makes the activity call return error constantly. The activity call from `app2` will fail after the retry policy is exhausted.

<!-- STEP
name: Run apps
expected_stdout_lines:
  - 'app1 - triggering app1 workflow'
  - 'app1 - received workflow call'
  - 'app1 - triggering app2 workflow'
  - 'app2 - received workflow call'
  - 'app2 - triggering app3 activity'
  - 'app3 - received activity call'
  - 'app3 - raising error in activity due to error mode being enabled'
  - 'app2 - received activity error from app3'
  - 'app2 - returning workflow result'
  - 'app1 - received workflow result'
  - 'app1 - returning workflow result'
sleep: 20
-->

```sh
export ERROR_ACTIVITY_MODE=true
dapr run --app-id wfexample3 -- python3 multi-app3.py &
dapr run --app-id wfexample2 -- python3 multi-app2.py &
dapr run --app-id wfexample1 -- python3 multi-app1.py
```
<!-- END_STEP -->


When you run the apps with the `ERROR_ACTIVITY_MODE` environment variable set, you will see output like this:
```
...
app3 - received activity call
app3 - raising error in activity due to error mode being enabled
app2 - received activity error from app3
...
```
among others. This shows that the activity calls are failing as expected, and they are being handled as expected too.


#### Error handling on workflow calls

This example demonstrates how the error handling works on workflow calls in multi-app workflows.

Error handling on workflow calls in multi-app workflows works as normal workflow calls.

In this example we run `app2` in failing mode, which makes the workflow call return error constantly. The workflow call from `app1` will fail after the retry policy is exhausted.

<!-- STEP
name: Run apps
expected_stdout_lines:
  - 'app1 - triggering app1 workflow'
  - 'app1 - received workflow call'
  - 'app1 - triggering app2 workflow'
  - 'app2 - received workflow call'
  - 'app2 - raising error in workflow due to error mode being enabled'
  - 'app1 - received workflow error from app2'
  - 'app1 - returning workflow result'
sleep: 20
-->

```sh
export ERROR_WORKFLOW_MODE=true
dapr run --app-id wfexample3 -- python3 multi-app3.py &
dapr run --app-id wfexample2 -- python3 multi-app2.py &
dapr run --app-id wfexample1 -- python3 multi-app1.py
```
<!-- END_STEP -->

When you run the apps with the `ERROR_WORKFLOW_MODE` environment variable set, you will see output like this:
```
...
app2 - received workflow call
app2 - raising error in workflow due to error mode being enabled
app1 - received workflow error from app2
...
```
among others. This shows that the workflow calls are failing as expected, and they are being handled as expected too.


### Versioning

This example demonstrates how to version a workflow.
The test consists of two parts:
1. Uses most of the common features of the workflow versioning. It also leaves some workflows stalled to demonstrate the stalled workflow feature.
2. Fixes the stalled workflows to get them to completion.

It had to be done in two parts because the runtime needs to be restarted in order to rerun stalled workflows.

 The Dapr CLI can be started using the following command:

<!--STEP
name: Run the versioning example
match_order: none
expected_stdout_lines:
  - "test1: triggering workflow"
  - "test1: Received workflow call for version1"
  - "test1: Finished workflow for version1"
  - "test2: triggering workflow"
  - "test2: Received workflow call for version1"
  - "test2: Finished workflow for version1"
  - "test3: triggering workflow"
  - "test3: Received workflow call for version2"
  - "test3: Finished workflow for version2"
  - "test4: start"
  - "test4: patch1 is patched"
  - "test5: start"
  - "test5: patch1 is not patched"
  - "test5: patch2 is patched"
  - "test6: start"
  - "test6: patch1 is patched"
  - "test6: patch2 is patched"
  - "test7: Received workflow call for version1"
  - "test7: Workflow is stalled"
  - "test8: Workflow is stalled"
  - "test100: part2"
  - "test100: Finished stalled version1 workflow"
  - "test100: Finished stalled patching workflow"
timeout_seconds: 60
-->

```sh
dapr run --app-id wf-versioning-example -- python3 versioning.py part1
dapr run --app-id wf-versioning-example --log-level debug -- python3 versioning.py part2
```
<!--END_STEP-->

### Pydantic models as workflow/activity inputs

This example shows how to pass [Pydantic](https://docs.pydantic.dev/) `BaseModel`
instances directly as workflow and activity inputs. When a workflow or activity
annotates its input parameter with a `BaseModel` subclass, the runtime
reconstructs the model from the decoded JSON payload automatically — no manual
`model_validate` call is needed at the receiving side.

The wire format remains plain JSON, so workflows and activities stay
interop-friendly with non-Python Dapr apps. Outputs coming back from activities
arrive as dicts; reconstructing them into a typed instance is a one-liner
(`OrderResult.model_validate(...)`).

<!--STEP
name: Run the pydantic models example
expected_stdout_lines:
  - "[workflow] received order O-100 for Acme amount=42.0"
  - "[activity] approving order O-100"
  - "[workflow] activity returned approved=True"
  - "[client] workflow output: order_id=O-100 approved=True message=auto-approved"
timeout_seconds: 60
-->

```sh
dapr run --app-id wf-pydantic-example -- python3 pydantic_models.py
```
<!--END_STEP-->

### History Propagation

This example demonstrates how a parent workflow can propagate its execution
history to a child workflow and to an activity, and how the receivers query
that history through `ctx.get_propagated_history()`.

It shows:
- `propagation=PropagationScope.OWN_HISTORY` on a child workflow call —
  forwards the caller's events only.
- `propagation=PropagationScope.LINEAGE` on an activity call — forwards the
  caller's events *plus* anything the caller itself received from its parent.
- `propagation=PropagationScope.START_EVENT_ONLY` on an activity call —
  forwards only the caller's `ExecutionStarted` event (name, input, instance
  and tags). Use it when the activity needs to know which run called it but
  not what that run has done, without the cost of the run's whole history.
  A sidecar that predates this scope sends `OWN_HISTORY` instead.
- `PropagatedHistory.get_last_workflow_by_name(...)` and
  `WorkflowResult.get_last_activity_by_name(...)` on the receiving side.

> **Requires** a Dapr sidecar with workflow history propagation support
> (durabletask-go PR #85 / runtime 1.18+ ). With an older sidecar the
> propagation field is silently dropped and `get_propagated_history()`
> returns `None`.

```sh
dapr run --app-id workflow-history-propagation -- python3 history_propagation.py
```

### Workflow Management (list, history, rerun)

This example demonstrates the three workflow management APIs on
`DaprWorkflowClient`, using them to recover a failed order without changing the
workflow code:

- `iter_workflow_instance_ids()` walks every instance ID for this app, paging
  behind the scenes. `list_workflow_instance_ids()` returns a single page plus a
  continuation token when you want to drive the paging yourself.
- `get_workflow_history()` returns the instance's events as
  `WorkflowHistoryEvent` records, carrying the event ID, type, name, the
  scheduling event a completion closes out, and the failure details.
- `rerun_workflow_from_event()` starts a *new* instance that replays the
  history up to a chosen event, then resumes from there. Passing `input=`
  replaces the input of that event; omitting it keeps the original.

Listing and reading history need a Dapr runtime of **1.17 or newer**, which is
where those RPCs landed; an older sidecar answers `UNIMPLEMENTED` and the SDK
turns that into a `NotImplementedError` naming the version. Rerun itself works
from 1.16, but its `app_id` argument needs a runtime with cross-app workflow
support: an older one drops the routing rather than refusing it, so the rerun
targets a *local* instance with that ID if one exists.

As of runtime 1.18 three event types can be rerun from — a scheduled activity,
a created timer, and a created child workflow. `WorkflowHistoryEvent.is_rerunnable`
carries this SDK's snapshot of that rule so you do not have to hard-code it, but
the sidecar has the final say and one on a different version may disagree.

Both clients expose all three, `await`-able on
`dapr.ext.workflow.aio.DaprWorkflowClient`, where `iter_workflow_instance_ids()`
is an `async for`.

```sh
dapr run --app-id workflow-management -- python3 workflow_management.py
```

The output should look like this:

```
*** validate_order: order of 0 accepted
*** charge_order: refusing to charge 0
*** first run finished: status=FAILED
*** list: instance present=True
*** history: #-1 WORKFLOW_STARTED name=None
*** history: #-1 EXECUTION_STARTED name=order_workflow
*** history: #1 TASK_SCHEDULED name=validate_order [rerunnable]
*** history: #-1 WORKFLOW_STARTED name=None
*** history: #-1 TASK_COMPLETED name=None closes=#1
*** history: #2 TASK_SCHEDULED name=charge_order [rerunnable]
*** history: #-1 WORKFLOW_STARTED name=None
*** history: #-1 TASK_FAILED name=None closes=#2 error=amount must be positive, got 0
*** history: #3 EXECUTION_COMPLETED name=None error=workflow-management-example: Activity task #2 failed: amount must be positive, got 0
*** rerun started from event #2 (the runtime calls this activity task #2)
*** charge_order: charged 25
*** rerun finished: status=COMPLETED result="charged 25"
```

One entity, two names: the ID you pass to `rerun_workflow_from_event` is the
history event's `event_id`, and the runtime's own error strings call that same
number an activity *task* (`Activity task #2 failed` above). Both spellings come
from durabletask — `RerunWorkflowFromEvent` and `HistoryEvent` on one side,
`taskScheduledId` and the error text on the other.

`validate_order` prints once across both runs: it had already completed before
the target event, so the rerun replays its recorded result instead of calling it
again. That does not generalise to every activity — one still in flight at the
target event is re-dispatched, so a rerun can execute it a second time. The
runtime reports `event_id` as `-1` for events it assigns no ID to.

### Workflow Schedules

This example starts a workflow on a schedule with the schedule APIs on
`DaprWorkflowClient`:

- `create_workflow_schedule()` creates a schedule that starts `report_workflow`
  every 2 seconds with the same input, for 3 runs in all. Each run is a new
  workflow instance with the ID `<schedule name>_<owner>_<fire time>`, where
  `<owner>` is a 6-character tag of the app that owns the schedule.
- `trigger_workflow_schedule()` starts a run now, without moving the next
  scheduled run, and returns the run's instance ID. Triggered runs count
  towards `repeats`.
- `get_workflow_schedule()` and `list_workflow_schedules()` return
  `WorkflowSchedule` records whose `status` carries the state, the run count,
  the next run time and how the last run went.
- `iter_workflow_instance_ids(instance_id_prefix=...)` lists the runs by
  `<schedule name>_<owner>_`, with the owner read from the triggered run's ID.
  `<schedule name>_` alone would also match the runs of a same-named schedule
  that another app created to target this one.
- `delete_workflow_schedule()` stops and removes the schedule. Runs it already
  started are left alone.

The schedule string uses the syntax of the Dapr Jobs API: a 6-field cron
expression with seconds (`0 30 9 * * MON`), `@every <duration>`, or one of
`@yearly`, `@monthly`, `@weekly`, `@daily` and `@hourly`, with an optional
`CRON_TZ=<zone> ` prefix. Times a schedule misses while the app is down are
caught up by default: each starts its own run, one after another, as with Dapr
jobs and actor reminders. Pass `skip_missed=True` to start one run for them all
and carry on from the next time after now.

Workflow schedules need a Dapr runtime that supports them; an older sidecar
answers `UNIMPLEMENTED`. The async client exposes the same methods.

<!--STEP
name: Run the workflow schedule example
expected_stdout_lines:
  - "*** created schedule report-every-2s"
  - '*** triggered run finished: status=COMPLETED result="report for eu"'
  - "*** schedule finished: state=COMPLETED runs=3"
  - "*** list: schedule present=True"
  - "*** runs: 3"
  - "*** deleted the schedule and purged its runs"
timeout_seconds: 90
-->

```sh
dapr run --app-id workflow-schedule -- python3 workflow_schedule.py
```
<!--END_STEP-->

The output should look like this:

```
*** created schedule report-every-2s
*** triggered run finished: status=COMPLETED result="report for eu"
*** schedule finished: state=COMPLETED runs=3
*** list: schedule present=True
*** runs: 3
*** deleted the schedule and purged its runs
```

### Async Activities

This example fans out several `async def` activities, then aggregates their
results in a sync activity. Each async activity awaits a delay to stand in for
an I/O call, so the instances run concurrently on the worker's event loop
instead of taking a thread each.

Fan-out width and payload sizes are set with environment variables:
`WORKFLOW_FAN_OUT` (default 5), `WORKFLOW_INPUT_BYTES` (default 2048),
`WORKFLOW_OUTPUT_BYTES` (default 1024), and `WORKFLOW_IO_SECONDS` (default 1.0).

See [concurrency.md](../../dapr/ext/workflow/docs/concurrency.md) for when to
prefer async over sync activities and how to size the concurrency knobs.

```sh
dapr run --app-id workflow-async-activities -- python3 async_activities.py
```

The output should look like this (the async lines can arrive in any order):

```
Workflow started. Instance ID: 7b3e9c1f...
[async] payload 0: 2048B in -> 1024B out
[async] payload 1: 2048B in -> 1024B out
[async] payload 2: 2048B in -> 1024B out
[async] payload 3: 2048B in -> 1024B out
[async] payload 4: 2048B in -> 1024B out
[sync] 5 results, 5120 bytes
Workflow completed! Status: COMPLETED
Workflow result: 5 results, 5120 bytes
```
