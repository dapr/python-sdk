# AGENTS.md — dapr.ext.langgraph

The LangGraph extension provides a Dapr-backed checkpoint saver for [LangGraph](https://langchain-ai.github.io/langgraph/) workflows, persisting workflow state to any Dapr state store.

## Source layout

```
dapr/ext/langgraph/
├── __init__.py                    # Exports: DaprCheckpointer
├── dapr_checkpointer.py           # Main implementation
└── py.typed

tests/ext/langgraph/
└── test_checkpointer.py           # Unit tests with mocked DaprClient
```

Installed via the `langgraph` extra on core dapr: `pip install "dapr[langgraph]"`.

## Public API

```python
from dapr.ext.langgraph import DaprCheckpointer
```

### DaprCheckpointer (`dapr_checkpointer.py`)

Extends `langgraph.checkpoint.base.BaseCheckpointSaver[Checkpoint]`.

```python
cp = DaprCheckpointer(store_name='statestore', key_prefix='lg')
config = {'configurable': {'thread_id': 't1'}}

# Save checkpoint
next_config = cp.put(config, checkpoint, metadata, new_versions)

# Retrieve latest
tuple = cp.get_tuple(config)  # → Optional[CheckpointTuple]

# List all
all_checkpoints = cp.list(config)  # → list[CheckpointTuple]

# Store intermediate writes
cp.put_writes(config, writes=[(channel, value)], task_id='task1')

# Delete thread
cp.delete_thread(config)

# Async graphs (graph.ainvoke / graph.astream) use the async counterparts
next_config = await cp.aput(config, checkpoint, metadata, new_versions)
tuple = await cp.aget_tuple(config)
await cp.aput_writes(config, writes=[(channel, value)], task_id='task1')
all_checkpoints = [t async for t in cp.alist(config)]
```

### Key methods

**`put(config, checkpoint, metadata, new_versions)`** — Serializes and saves a checkpoint to the state store. Creates two keys: the checkpoint data key (`checkpoint:{thread_id}:{ns}:{id}`) and a "latest" pointer key (`checkpoint_latest:{thread_id}:{ns}`).

**`get_tuple(config)`** — Retrieves the checkpoint named by `configurable.checkpoint_id`, or else the latest one through the pointer, with its `pending_writes` and `parent_config`. Reads msgpack payloads with `serde.loads_typed()` and still reads JSON ones.

**`put_writes(config, writes, task_id, task_path)`** — Stores the pending writes of a checkpoint under one key, keyed by task id and write index. Each write is serialized with `serde.dumps_typed()` and base64-encoded. `get_tuple` returns them as `pending_writes`.

**`list(config, filter, before, limit)`** — Lists the checkpoints of one thread and namespace, newest first, from its index, each with its `pending_writes`. Entries of the older `dapr_checkpoint_registry` key are listed only for the thread they belong to. Without a `thread_id` nothing is returned. It does not search across threads or namespaces, and checkpoints saved before the index existed are not listed (the latest one still loads through `get_tuple`).

**`delete_thread(config)`** — Deletes the `{key_prefix}:{thread_id}` key and removes it from the registry. It does not delete the checkpoint, pointer, index or writes keys.

**`aput`, `aput_writes`, `aget_tuple`, `alist`** — Async counterparts of `put`, `put_writes`, `get_tuple` and `list`, which LangGraph calls from `ainvoke` / `astream`. They use the async client (`dapr.aio.clients.DaprClient`), which is created lazily on the first async call. The checkpointer stays bound to that event loop, and raises `RuntimeError` from another one, until `aclose()` is called. The sync and async variants share the same helpers, so they save and read exactly the same keys and payloads; only the I/O differs. There is no `adelete_thread` yet.

**Consistency** — `put` saves the checkpoint, then the latest pointer, then the index, as separate requests. A failure leaves the previous checkpoint readable and repeating the call repairs the rest. The index and pending writes are read-modify-write: a lock serializes writers of one instance, and saves carry the etag with first-write concurrency, so a writer in another process or on the other (sync or async) path retries instead of overwriting. A state store without etag support keeps the last write. The latest pointer itself is last-write-wins.

**Cost and limits** — `put` makes four state requests (checkpoint, pointer, index read and save). `get_tuple` makes three (pointer, checkpoint, writes). `list` makes two per returned checkpoint. The index holds every checkpoint id of a thread in one value (about 40 bytes each) and is rewritten by each `put`, so very long threads can reach the value size limit of the state store.

## Data storage schema

| Key pattern | Contents |
|-------------|----------|
| `checkpoint:{thread_id}:{ns}:{id}` | Full checkpoint data (channel values, versions, metadata) |
| `checkpoint_latest:{thread_id}:{ns}` | Points to the latest checkpoint key |
| `checkpoint_index:{thread_id}:{ns}` | Checkpoint ids of the thread, oldest first (`:` and `%` in `thread_id` are percent-encoded) |
| `checkpoint_writes:{thread_id}:{ns}:{id}` | Pending writes of a checkpoint (`thread_id` encoded the same way) |
| `dapr_checkpoint_registry` | Legacy list of checkpoint keys, still read by `list()` for the requested thread |

## Dependencies (declared via the `langgraph` extra in the root `pyproject.toml`)

- `dapr` (core, same wheel as this extension)
- `langgraph >= 0.3.6, < 2.0.0`
- `langchain >= 0.1.17, < 2.0.0`
- `python-ulid >= 3.0.0, < 4.0.0` (for checkpoint ID ordering)
- `msgpack >= 1.0, < 2.0` (used by the tests; the checkpointer itself decodes through LangGraph's serializer)

## Testing

```bash
uv run python -m unittest discover -v ./tests/ext/langgraph
```

`DaprCheckpointerTest` and `DaprCheckpointerAsyncTest` mock `DaprClient` and `DaprClientAsync` and check the keys and calls. `DaprCheckpointerRoundTripTest` runs against an in-memory state store, so every read decodes what the checkpointer wrote.

## Key details

- **Serialization**: Checkpoints are written and read with LangGraph's `JsonPlusSerializer` (msgpack), with base64 for write blobs. JSON payloads are still readable.
- **State store agnostic**: Works with any Dapr state store backend (Redis, Cosmos DB, PostgreSQL, etc.) — all state operations go through `DaprClient.save_state()` / `get_state()` / `delete_state()` (or their `await`-able equivalents on the async client for the `a*` methods).
- **Thread isolation**: Each workflow thread is namespaced by `thread_id` in all keys.
- **Channel versions**: stored as strings and converted back to `int` on read, for LangGraph's comparisons.
