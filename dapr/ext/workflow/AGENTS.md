# AGENTS.md — dapr.ext.workflow

The workflow extension is a **major area of active development**. It provides durable workflow orchestration for Python, built on a vendored durabletask engine (in `_durabletask/`).

## Source layout

```
dapr/ext/workflow/
├── __init__.py                        # Public API exports
├── workflow_runtime.py                # WorkflowRuntime — registration & lifecycle
├── dapr_workflow_client.py            # DaprWorkflowClient (sync)
├── aio/dapr_workflow_client.py        # DaprWorkflowClient (async)
├── dapr_workflow_context.py           # DaprWorkflowContext + when_all/when_any
├── workflow_context.py                # WorkflowContext ABC
├── workflow_activity_context.py       # WorkflowActivityContext wrapper
├── workflow_state.py                  # WorkflowState, WorkflowStatus enum
├── workflow_management.py             # WorkflowHistoryEvent(Type), WorkflowInstanceIdPage
├── workflow_operation_result.py       # Results of the *_with_result client methods (staged)
├── retry_policy.py                    # RetryPolicy wrapper
├── priority.py                        # PriorityLevel enum, validation into the Priority proto
├── util.py                            # gRPC address resolution
├── logger/options.py                  # LoggerOptions
├── logger/logger.py                   # Logger wrapper
└── _durabletask/                      # Vendored durabletask engine

tests/ext/workflow/
├── test_dapr_workflow_context.py      # Context method proxying
├── test_workflow_activity_context.py  # Activity context properties
├── test_workflow_client.py            # Sync client (mock gRPC)
├── test_workflow_management.py        # list/history/rerun on both clients
├── test_workflow_client_aio.py        # Async client (IsolatedAsyncioTestCase)
├── test_workflow_staged.py            # *_with_result methods against a fake gRPC sidecar
├── test_workflow_runtime.py           # Registration, decorators, worker readiness
├── test_workflow_util.py              # Address resolution
└── durabletask/                       # Vendored durabletask engine tests (pytest)
```

Installed via the `workflow` extra: `pip install "dapr[workflow]"` (the extra has no third-party deps; it exists for install-command symmetry).

## Architecture

```
┌──────────────────────────────────────────────────┐
│  User code: @wfr.workflow / @wfr.activity        │
└──────────────────┬───────────────────────────────┘
                   │
┌──────────────────▼───────────────────────────────┐
│  WorkflowRuntime                                  │
│  - Decorator-based registration                   │
│  - Wraps user functions with context wrappers     │
│  - Manages TaskHubGrpcWorker lifecycle            │
└──────────────────┬───────────────────────────────┘
                   │
┌──────────────────▼───────────────────────────────┐
│  DaprWorkflowContext / WorkflowActivityContext    │
│  - Proxy wrappers around durabletask contexts     │
│  - Adds Dapr-specific features (app_id, logging) │
└──────────────────┬───────────────────────────────┘
                   │
┌──────────────────▼───────────────────────────────┐
│  DaprWorkflowClient (sync) / (async)             │
│  - Schedule, query, pause, resume, terminate      │
│  - Wraps TaskHubGrpcClient                        │
└──────────────────┬───────────────────────────────┘
                   │
┌──────────────────▼───────────────────────────────┐
│  _durabletask (vendored internal package)          │
│  - TaskHubGrpcWorker: receives work items         │
│  - TaskHubGrpcClient: manages orchestrations      │
│  - OrchestrationContext / ActivityContext          │
│  - History replay engine (deterministic execution)│
└──────────────────┬───────────────────────────────┘
                   │
                   ▼
            Dapr sidecar (gRPC)
```

## Public API

All public symbols are exported from `dapr.ext.workflow`:

```python
from dapr.ext.workflow import (
    WorkflowRuntime,  # Registration & lifecycle (start/shutdown)
    DaprWorkflowClient,  # Sync client for scheduling/managing workflows
    DaprWorkflowContext,  # Passed to workflow functions as first arg
    WorkflowActivityContext,  # Passed to activity functions as first arg
    WorkflowState,  # Snapshot of a workflow instance's state
    WorkflowStatus,  # Enum: UNKNOWN, RUNNING, COMPLETED, FAILED, TERMINATED, PENDING, SUSPENDED, STALLED
    when_all,  # Parallel combinator — wait for all tasks
    when_any,  # Race combinator — wait for first task
    alternate_name,  # Decorator to set a custom registration name
    RetryPolicy,  # Retry config for activities/child workflows
    NonRetryableError,  # Raise from an activity to fail it at once, skipping its RetryPolicy
    PriorityLevel,  # Enum: UNSPECIFIED, BACKGROUND, LOW, NORMAL, HIGH, CRITICAL
    WorkflowHistoryEvent,  # One event from an instance's execution history
    WorkflowHistoryEventType,  # Enum of history event kinds; unknown ones map to UNKNOWN
    WorkflowInstanceIdPage,  # One page of instance IDs plus the continuation token
    FailureDetails,  # Error carried by WorkflowHistoryEvent / TaskFailedError
    UNSET,  # Sentinel default for rerun_workflow_from_event's input
    WorkflowScheduleResult,  # instance_id + staged, from schedule_new_workflow_with_result
    WorkflowOperationResult,  # staged, from raise/terminate/pause/resume *_with_result
    WorkflowRerunResult,  # new_instance_id + staged, from rerun_workflow_from_event_with_result
)

# Async client:
from dapr.ext.workflow.aio import DaprWorkflowClient  # async variant
```

## Key classes

### WorkflowRuntime (`workflow_runtime.py`)

The entry point for registration and lifecycle:

- `register_workflow(fn, *, name=None)` / `@workflow(name=None)` decorator
- `register_activity(fn, *, name=None)` / `@activity(name=None)` decorator
- `register_versioned_workflow(fn, *, name, version_name, is_latest)` / `@versioned_workflow(...)` decorator
- `start()` — starts the gRPC worker, waits for stream readiness
- `shutdown()` — stops the worker
- `wait_for_worker_ready(timeout=30.0)` — polls worker readiness

Internally wraps user functions: workflow functions get a `DaprWorkflowContext`, activity functions get a `WorkflowActivityContext`. Tracks registration state via `_workflow_registered` / `_activity_registered` attributes on functions to prevent double registration.

#### Sync and async activities

Activities can be either `def my_activity(ctx, inp)` or `async def my_activity(ctx, inp)`. At registration, `_make_activity_wrapper` calls `_is_async_callable(fn)` to detect async-ness. That helper unwraps `functools.partial`, `@functools.wraps` chains, and callable-class `__call__` so common decorator patterns route correctly. The wrapper is built `async def` or `def` to match, then stored in the registry.

At dispatch time (the gRPC stream loop in `_durabletask/worker.py`), `is_async_callable(activity_fn)` on the wrapper selects between two handlers.

- **Async activities** go through `_execute_activity_async`, then `_ActivityExecutor.execute_async`, which awaits `fn(...)` directly on the event loop. The gRPC response is delivered via `loop.run_in_executor(self._async_worker_manager.thread_pool, self._deliver_activity_response, ...)` — the same pool sync activities use, sized by `maximum_thread_pool_workers`.

**One channel for the worker's lifetime.** `start()` opens the gRPC channel and `stop()` closes it; gRPC reconnects it on its own, so when the work-item stream ends the run loop only sends a new `Hello` and `GetWorkItems`. Every call goes through `_sidecar_stub()`, which keeps `stop()` from closing the channel while a call is starting on it (with interceptors, grpcio crashes with SIGSEGV on a call started on a closed channel). Result sends use `wait_for_ready=True` with the `_RESULT_SEND_TIMEOUT` deadline, so a result that is ready during a reconnect waits for the channel instead of failing fast.
- **Sync activities** go through `_execute_activity`, dispatched to the thread pool by `_AsyncWorkerManager._run_func`. The activity runs on a worker thread, and the response is delivered from the same thread.

Workflow (orchestrator) functions must remain generators (`def` with `yield`). They cannot be `async def` because durabletask's deterministic replay depends on synchronous generator semantics. Only activities support async.

**Decorator ordering gotcha.** Wrapping `@wfr.activity` over `@alternate_name(...)` over `async def` works because `@alternate_name` now emits an `async def innerfn` when the wrapped function is async. A user-written decorator that wraps an async function in a sync `def` (without `@functools.wraps` exposing `__wrapped__`) defeats `_is_async_callable`, routes the activity to the sync path, and produces an un-awaited coroutine. Such decorators should use `@functools.wraps(fn)` so the unwrap walks through them.

**`maximum_thread_pool_workers` covers both paths.** This knob sizes the worker thread pool used for sync-activity bodies and for async-activity gRPC response sends. Mixed workloads with long-running sync activities can starve async response delivery (and vice versa) since they share the pool — size to the sum of peak sync activity concurrency and peak in-flight async response sends. Orchestrator work items run on a separate pool of the same size, so activities that block (for example one that schedules a workflow and waits for it to start, which needs that workflow's first orchestrator work item to run on this worker) cannot starve them.

**Concurrency sizing and load characterization.** See `docs/concurrency.md` for sizing recommendations (`maximum_concurrent_activity_work_items`, `maximum_thread_pool_workers`) and an async-vs-sync decision tree. `tests/ext/workflow/durabletask/test_async_dispatch_regression.py` (marked `perf`) guards the core invariant: a batch of async activities overlaps on the event loop instead of serializing through the thread pool.

**grpc.aio poller log noise.** The async client can emit benign `BlockingIOError: [Errno 11]` ERROR lines from `grpc.aio`'s `PollerCompletionQueue` under load (upstream grpc/grpc#42357). It is harmless and retried. `get_grpc_aio_channel` installs an `asyncio`-logger filter (`silence_grpc_aio_poller_noise` from `dapr.common.logging`, shared with the core async `DaprClient`) that drops only those records, so the SDK suppresses it automatically with no user action.


### DaprWorkflowClient (`dapr_workflow_client.py`)

Client for workflow lifecycle management:

Constructor: `DaprWorkflowClient(host, port, logger_options, max_grpc_message_length, api_timeout_seconds, interceptors)`. `interceptors` adds gRPC client interceptors (sync `grpc` ones for the sync client, `grpc.aio` ones for the async client) to every call the client makes, ahead of the built-in timeout interceptor, matching `WorkflowRuntime(interceptors=...)`. `api_timeout_seconds` is a default deadline for this client's unary calls; it overrides `DAPR_API_TIMEOUT_SECONDS` for this client only, through `DaprClientTimeoutInterceptor(timeout_seconds)`. `None` falls back to that setting, then to no deadline. Calls that set their own timeout keep it, and `wait_for_workflow_start` / `wait_for_workflow_completion` are never given it (`_UNBOUNDED_WAIT_METHODS`); their `timeout_in_seconds` bounds them.

- `schedule_new_workflow(workflow, *, input, instance_id, start_at, reuse_id_policy, app_id, priority)` → returns `instance_id`. `priority` is the level the instance starts with (see Priority below). `reuse_id_policy` is deprecated (no effect, emits `DeprecationWarning`): an instance ID can always be reused once the existing instance is in a terminal state.
- `get_workflow_state(instance_id, *, fetch_payloads=True)` → `Optional[WorkflowState]`
- `wait_for_workflow_start(instance_id, *, fetch_payloads, timeout_in_seconds)`
- `wait_for_workflow_completion(instance_id, *, fetch_payloads, timeout_in_seconds)`
- `raise_workflow_event(instance_id, event_name, *, data)`
- `terminate_workflow(instance_id, *, output, recursive)`
- `pause_workflow(instance_id)` / `resume_workflow(instance_id)`
- `purge_workflow(instance_id, *, recursive)`
- `list_workflow_instance_ids(*, page_size, continuation_token)` → `WorkflowInstanceIdPage`. No `app_id`: `ListInstanceIDsRequest` and `GetInstanceHistoryRequest` carry no `router`, and the runtime scopes both to the calling app. Only rerun can be routed cross-app.
- `iter_workflow_instance_ids(*, page_size=1024)` → iterator over instance IDs, paging internally (`async for` on the async client)
- `get_workflow_history(instance_id)` → `list[WorkflowHistoryEvent]`
- `rerun_workflow_from_event(instance_id, event_id, *, new_instance_id, input, new_child_workflow_instance_id, app_id)` → new `instance_id`. Omitting `input` keeps the original; passing `None` clears it. That pair is an `input` + `overwriteInput` pair on the wire, which the engine layer takes as-is; the public method collapses it into one argument via the exported `UNSET` sentinel.
- `close()` — close gRPC connection

**Staged operations.** With the `WorkflowsStagedOperations` preview feature on, a sidecar with no workflow worker connected accepts start, raise event, terminate, suspend, resume and rerun, saves them, and runs them once a worker connects. The response then carries `staged=True`. The plain methods drop it, so their signatures and return values stay as they were. Each of those six has a `*_with_result` variant that returns it: `schedule_new_workflow_with_result` → `WorkflowScheduleResult`, `raise_workflow_event_with_result` / `terminate_workflow_with_result` / `pause_workflow_with_result` / `resume_workflow_with_result` → `WorkflowOperationResult`, and `rerun_workflow_from_event_with_result` → `WorkflowRerunResult`. `staged` is False when the operation ran at once, and on sidecars that never stage. Purge is never staged and has no variant. The engine layer mirrors this with `*_orchestration*_with_result` methods on `TaskHubGrpcClient` / `AsyncTaskHubGrpcClient` that return the raw response proto; the plain engine methods call them.

`get_workflow_state` converts gRPC "no such instance exists" errors to a `None` return. The other methods let the error propagate, including `get_workflow_history`, which raises NOT_FOUND for a missing or purged instance. The async variant in `aio/` has the same API with `async` methods.

### DaprWorkflowContext (`dapr_workflow_context.py`)

Passed to workflow functions as the first argument:

- `instance_id`, `current_utc_datetime`, `is_replaying` — properties
- `call_activity(activity, *, input, retry_policy, app_id, propagation, priority)` → `Task`
- `call_child_workflow(workflow, *, input, instance_id, retry_policy, app_id, propagation, priority)` → `Task`
- `schedule_new_detached_workflow(workflow, *, input, instance_id, start_at, app_id, priority)` → new instance ID (`str`, not a task: do not yield it)
- `create_timer(fire_at)` → `Task` (accepts `datetime` or `timedelta`)
- `wait_for_external_event(name)` → `Task`
- `set_custom_status(status)` / `continue_as_new(new_input, *, save_events)`
- `new_guid()` → `uuid.UUID` — deterministic across workflow replays

**Priority.** `priority=PriorityLevel.X` orders work against other waiting work in the runtime. On `call_activity` and `call_child_workflow`, `None` (or `UNSPECIFIED`) inherits the calling workflow's level; on `schedule_new_detached_workflow` and `schedule_new_workflow` it sets none. Retries keep a call's level. `new_priority()` in `priority.py` turns a level into the `Priority` proto and raises `ValueError` for anything that is not a `PriorityLevel`, its int value and `bool` included, so the `Optional[PriorityLevel]` hints are exact. The runtime treats an unknown call level as unset and rejects an unknown start level, so the SDK refuses it before sending: a workflow call fails the workflow with that `ValueError`, and the client raises it. The context methods validate before they take a sequence number, GUID or default detached ID, so a rejected call does not shift later IDs. There is no fairness weight in the SDK: it comes from the Dapr Configuration only. The start level needs a runtime with workflow priority; the per-call levels need one that reads them (dapr/dapr#11308); older runtimes ignore the fields.

Module-level functions:
- `when_all(tasks)` → `WhenAllTask` — wait for all tasks to complete
- `when_any(tasks)` → `WhenAnyTask` — wait for first task to complete

### WorkflowActivityContext (`workflow_activity_context.py`)

Passed to activity functions as the first argument:

- `workflow_id` — the parent workflow's instance ID
- `task_id` — unique ID for this activity invocation

### RetryPolicy (`retry_policy.py`)

Retry configuration for activities and child workflows:

- `first_retry_interval: timedelta` — initial retry delay
- `max_number_of_attempts: int` — maximum retries (>= 1)
- `backoff_coefficient: Optional[float]` — exponential backoff multiplier (>= 1, default 1.0)
- `max_retry_interval: Optional[timedelta]` — maximum delay between retries
- `retry_timeout: Optional[timedelta]` — total time budget for retries

### WorkflowState / WorkflowStatus (`workflow_state.py`)

- `WorkflowStatus` enum: `UNKNOWN`, `RUNNING`, `COMPLETED`, `FAILED`, `TERMINATED`, `PENDING`, `SUSPENDED`, `STALLED`
- `WorkflowState`: wraps `OrchestrationState` with properties `instance_id`, `name`, `runtime_status`, `created_at`, `last_updated_at`, `serialized_input`, `serialized_output`, `serialized_custom_status`, `failure_details`

## How workflows execute

1. **Registration**: User decorates functions with `@wfr.workflow` / `@wfr.activity`. The runtime wraps them and stores them in the durabletask worker's registry.
2. **Startup**: `wfr.start()` opens a gRPC stream to the Dapr sidecar. The worker polls for work items.
3. **Scheduling**: Client calls `schedule_new_workflow(fn, input=...)`. The function's name (or `_dapr_alternate_name`) is sent to the backend.
4. **Execution**: The durabletask engine dispatches work items. Workflow functions are Python **generators** that `yield` tasks (activity calls, timers, child workflows). Activity functions are either sync (dispatched to the worker's thread pool) or `async def` (awaited directly on the worker's event loop). The engine records history; on replay, yielded tasks return cached results without re-executing.
5. **Determinism**: Workflows must be deterministic — no random, no wall-clock time, no I/O. Use `ctx.current_utc_datetime` instead of `datetime.now()`. Use `ctx.is_replaying` to guard side effects like logging.
6. **Completion**: Client polls via `wait_for_workflow_completion()` or `get_workflow_state()`.

## Naming and cross-app calls

- Default name: function's `__name__`
- Custom name: `@wfr.workflow(name='my_name')` or `@alternate_name('my_name')`
- Stored as `_dapr_alternate_name` attribute on the function
- Cross-app: pass activity/workflow name as a string + `app_id` parameter:
  ```python
  result = yield ctx.call_activity('remote_activity', input=data, app_id='other-app')
  ```

## Examples

Two example directories exercise workflows:

- **`examples/workflow/`** — primary, comprehensive examples:
  - `simple.py` — activities, retries, child workflows, external events, pause/resume
  - `task_chaining.py` — sequential activity chaining with error handling
  - `fan_out_fan_in.py` — parallel execution with `when_all()`
  - `human_approval.py` — external event waiting with timeouts
  - `monitor.py` — eternal polling workflow with `continue_as_new()`
  - `child_workflow.py` — child workflow orchestration
  - `cross-app1.py`, `cross-app2.py`, `cross-app3.py` — cross-app calls
  - `versioning.py` — workflow versioning with `is_patched()`
  - `simple_aio_client.py` — async client variant
  - `async_activities.py` — `async def` activities (fan-out/fan-in with simulated I/O, configurable payload sizes)

## Testing

Unit tests use mocks to simulate the durabletask layer (no Dapr runtime needed):

```bash
# Workflow-side tests (unittest)
uv run python -m unittest discover -v ./tests/ext/workflow

# Vendored durabletask tests (pytest — they use pytest fixtures)
uv run pytest -m "not e2e" ./tests/ext/workflow/durabletask
```

Test patterns:
- **Mock classes**: `FakeTaskHubGrpcClient`, `FakeAsyncTaskHubGrpcClient`, `FakeOrchestrationContext`, `FakeActivityContext` — simulate durabletask responses without a real gRPC connection
- **Registration tests**: verify decorator behavior, custom naming, duplicate prevention
- **Client tests**: verify schedule/query/pause/resume/terminate round-trips
- **Async tests**: use `unittest.IsolatedAsyncioTestCase`
- **Worker readiness tests**: verify `start()` waits for gRPC stream, timeout behavior

## Environment variables

The extension resolves the Dapr sidecar address from (in order of precedence):
- Constructor `host`/`port` parameters
- `DAPR_GRPC_ENDPOINT` — full gRPC endpoint (overrides host:port)
- `DAPR_RUNTIME_HOST` (default `127.0.0.1`) + `DAPR_GRPC_PORT` (default `50001`)
- `DAPR_API_TOKEN` — optional authentication token (from `dapr.conf.settings`)

## Gotchas

- **Sync + async parity**: The sync client (`dapr_workflow_client.py`) and async client (`aio/dapr_workflow_client.py`) must stay in sync. Any new client method needs both variants.
- **Determinism**: Workflow functions are replayed from history. Non-deterministic code (random, datetime.now, I/O) inside a workflow function will break replay. Only activities can have side effects.
- **Generator pattern**: Workflow functions are generators that `yield` tasks. The return value is the workflow output. Do not use `await` — use `yield`.
- **Naming matters**: The name used to register a workflow/activity must match the name used to schedule it. Custom names via `@alternate_name` or `name=` parameter are stored as function attributes.
- **durabletask is vendored**: The underlying engine lives in `_durabletask/` inside this extension. Do not import it from outside `dapr.ext.workflow`.
- **Deprecated core methods**: Do not add new workflow functionality to `DaprClient` in the core SDK. Use the extension's `DaprWorkflowClient` instead.
- **Double registration guard**: Functions decorated with `@wfr.workflow` or `@wfr.activity` get `_workflow_registered` / `_activity_registered` attributes set to `True`. Attempting to re-register raises an error.
