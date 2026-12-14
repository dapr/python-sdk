# AGENTS.md — dapr.ext.adk

The ADK extension provides `DaprSessionService`, a [Google ADK](https://google.github.io/adk-docs/)
`BaseSessionService` that persists sessions to any Dapr state store.

## Source layout

```
dapr/ext/adk/
├── __init__.py                  # Exports: DaprSessionService
├── dapr_session_service.py      # Implementation
└── py.typed

tests/ext/adk/
├── conftest.py                  # Skips the tests on Python 3.10
└── test_session_service.py      # Unit tests against an in-memory fake of the async client
```

Installed via the `adk` extra on core dapr: `pip install "dapr[adk]"`. `google-adk` needs
Python 3.11+, so the extra carries a `python_version >= '3.11'` marker and importing
`dapr.ext.adk` on 3.10 raises an `ImportError` that says so.

## Public API

```python
from dapr.ext.adk import DaprSessionService

svc = DaprSessionService(store_name='statestore', key_prefix='adk', client=None)
session = await svc.create_session(app_name='app', user_id='u', state={'app:a': 1})
session = await svc.get_session(app_name='app', user_id='u', session_id=session.id)
await svc.append_event(session, event)
await svc.list_sessions(app_name='app')  # all users, oldest first
await svc.get_user_state(app_name='app', user_id='u')
await svc.delete_session(app_name='app', user_id='u', session_id=session.id)
await svc.close()
```

All methods are async and use `dapr.aio.clients.DaprClient`, created on first use.

## Key layout

Every caller supplied part (app name, user id, session id) is percent-encoded, so `:` in a
name cannot collide with the separator.

| Key | Contents |
|-----|----------|
| `{prefix}:session:{app}:{user}:{session_id}` | session record: metadata, session state, event log, revision marker |
| `{prefix}:index:{app}:{user}` | `{session_id: last_update_time}` for one user |
| `{prefix}:index:{app}` | list of user ids seen for the app |
| `{prefix}:state:app:{app}` | `app:` state, stored without the prefix |
| `{prefix}:state:user:{app}:{user}` | `user:` state, stored without the prefix |

`temp:` state is never written. No query API and no transactions are used.

## Behavior

- `get_session` merges app and user state into `session.state` with the prefixes restored.
  `GetSessionConfig.num_recent_events` (0 means none) and `after_timestamp` filter the events.
- `list_sessions` is served from the indexes: the returned sessions carry no events and no state.
- `append_event` returns early for partial events, writes the session record first, then app
  and user state, then the index, and only then updates the in-memory session.
  - If the record write fails, nothing is stored and the in-memory events and marker are
    unchanged. `temp:` keys are already applied to `session.state`.
  - If a later write fails, the event is already stored. The next append on the same object
    raises `StaleSessionError`, and `app:` or `user:` changes that were not written are lost.
- Concurrency: every record is written with an ETag and `first-write` concurrency. Index and
  state records are re-read and retried, with a short random pause, when another writer wins. The session record carries
  a `marker`, mirrored in `Session._storage_update_marker`; a mismatch raises `StaleSessionError`.

## Limits

- The three writes of one `append_event` are not atomic. A crash or a failed write between
  them can leave the index or the shared state one append behind the session record.
- A record that does not exist yet is created without an ETag. The retry logic relies on the
  state store rejecting a `first-write` that carries no ETag for an existing key, which not
  every store does.
- The whole event log lives in one record, so each append rewrites it. Very long sessions are
  better served by a store with large value limits.
- `append_events` is not overridden, so a batch is a sequence of single appends.
- `delete_session` racing an `append_event` on the same session is not safe on every store.
  Redis accepts a write that carries the ETag of a deleted key, so the session can come back.
  SQLite rejects it.

## Testing

```bash
uv run pytest ./tests/ext/adk
```

The tests patch `DaprClient` in `dapr.ext.adk.dapr_session_service` with an in-memory fake
that implements ETags and first-write semantics. No sidecar is needed.
