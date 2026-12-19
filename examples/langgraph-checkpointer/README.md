# Dapr For Agents - LangGraph Checkpointer

Supporting Dapr backed Checkpointer for LangGraph based Agents.

## Pre-requisites

- [Dapr CLI and initialized environment](https://docs.dapr.io/getting-started)
- [Install Python 3.10+](https://www.python.org/downloads/)

## Install Dapr python-SDK

<!-- Our CI/CD pipeline automatically installs the correct version, so we can skip this step in the automation -->

<!-- STEP
name: Install deps
-->

```sh
pip3 install -r requirements.txt
```

<!-- END_STEP -->

## Run the example

Export your `OPENAI_API_KEY`:

```bash
export OPENAI_API_KEY="SK-..."
```

Run the following command in a terminal/command prompt:

<!-- STEP
name: Run subscriber
expected_stdout_lines:
  - 'Add 3 and 4.'
  - '    a: 3'
  - '    b: 4'
  - '7'
  - '  Args:'
  - '    a: 7'
  - '    b: 2'
  - '14'
    
output_match_mode: substring
background: true
match_order: none
sleep: 15
-->

```bash
# 1. Run the LangGraph agent
dapr run --app-id langgraph-checkpointer --app-port 5001 --dapr-grpc-port 5002 --resources-path ./components -- python3 agent.py
```

<!-- END_STEP -->

## Run the async example

`DaprCheckpointer` also implements LangGraph's async checkpointer methods (`aput`, `aput_writes`,
`alist` and `aget_tuple`) on top of the async Dapr client, so it works with `ainvoke` and
`astream`. The async client belongs to the event loop that first used it, so call
`await checkpointer.aclose()` before that loop ends. `agent_async.py` is the same agent as above, run with `await graph.ainvoke(...)`:

<!-- STEP
name: Run async agent
expected_stdout_lines:
  - 'Add 3 and 4.'
  - '    a: 3'
  - '    b: 4'
  - '7'
  - '  Args:'
  - '    a: 7'
  - '    b: 2'
  - '14'

output_match_mode: substring
background: true
match_order: none
sleep: 15
-->

```bash
# 2. Run the async LangGraph agent
dapr run --app-id langgraph-checkpointer-async --app-port 5003 --dapr-grpc-port 5004 --resources-path ./components -- python3 agent_async.py
```

<!-- END_STEP -->

## Cleanup

Either press CTRL + C to quit the app or run the following command in a new terminal to stop the app:

```bash
dapr stop --app-id langgraph-checkpointer
dapr stop --app-id langgraph-checkpointer-async
```

