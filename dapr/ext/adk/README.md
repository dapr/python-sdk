# dapr.ext.adk

Google ADK session persistence backed by any Dapr state store. Provides
`DaprSessionService`, an implementation of ADK's `BaseSessionService` that keeps
sessions, their events and the app, user and session scoped state in Dapr.

```sh
pip install "dapr[adk]"
```

`google-adk` requires Python 3.11 or newer, so the extra installs nothing on 3.10.

```python
from google.adk.runners import Runner

from dapr.ext.adk import DaprSessionService

session_service = DaprSessionService(store_name='statestore', key_prefix='adk')
runner = Runner(agent=agent, app_name='my_app', session_service=session_service)
```

The service uses the async Dapr client, which it creates on first use so the gRPC
channel binds to the running event loop. Pass `client=` to supply your own, and call
`await session_service.close()` when you are done.

Shared records are updated with ETags and first-write concurrency, and a session
loaded from the service carries a revision marker, so appending to a session that
changed in the meantime raises ADK's `StaleSessionError`. See
[AGENTS.md](./AGENTS.md) for the key layout and the limits of this approach.
