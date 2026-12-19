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

import asyncio
import json
import random
import time
import uuid
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote

import grpc
from google.adk.errors._stale_session_error import StaleSessionError
from google.adk.errors.already_exists_error import AlreadyExistsError
from google.adk.errors.session_not_found_error import SessionNotFoundError
from google.adk.events.event import Event
from google.adk.sessions import _session_util
from google.adk.sessions.base_session_service import (
    BaseSessionService,
    GetSessionConfig,
    ListSessionsResponse,
)
from google.adk.sessions.session import Session
from google.adk.sessions.state import State
from pydantic_core import to_jsonable_python
from typing_extensions import override

from dapr.aio.clients import DaprClient
from dapr.clients.exceptions import DaprInternalError
from dapr.clients.grpc._state import Concurrency, StateOptions

_STALE_SESSION_ERROR_MESSAGE = (
    'The session has been modified in storage since it was loaded. '
    'Please reload the session before appending more events.'
)

# How many times a read-modify-write on a shared record is retried after losing
# an ETag race before giving up.
_MAX_ETAG_RETRIES = 20


class DaprSessionService(BaseSessionService):
    """Google ADK session service that keeps sessions in a Dapr state store.

    Sessions, their event log and the app and user scoped state are stored as
    JSON values under keys derived from ``key_prefix``. Only the plain state API
    is used, so any Dapr state store works, with no query API or transactions
    required. Every shared record (session, per-user index, app and user state)
    is updated with ETags and ``first-write`` concurrency, so concurrent writers
    retry instead of overwriting each other.

    Key layout, with every caller supplied part percent-encoded:

    ``{prefix}:session:{app}:{user}:{session_id}``
        session record: metadata, session scoped state and the event log
    ``{prefix}:index:{app}:{user}``
        session ids of one user with their ``last_update_time``
    ``{prefix}:index:{app}``
        user ids seen for one app
    ``{prefix}:state:app:{app}``
        app scoped state (``app:`` keys)
    ``{prefix}:state:user:{app}:{user}``
        user scoped state (``user:`` keys)

    ``temp:`` state is never stored.

    Deleting a session while an event is being appended to it is not safe on every
    store. Redis accepts a write that carries the ETag of a deleted key, so the
    session can come back. Stop appending to a session before deleting it.
    """

    def __init__(
        self,
        store_name: str,
        key_prefix: str = 'adk',
        client: Optional[DaprClient] = None,
    ):
        """
        Args:
            store_name: Name of the Dapr state store component.
            key_prefix: Prefix for every key written by this service.
            client: Optional async Dapr client. When omitted, one is created on first use
                so that its gRPC channel binds to the running event loop.
        """
        super().__init__()
        self._store_name = store_name
        self._key_prefix = key_prefix
        self._client = client

    def _get_client(self) -> DaprClient:
        if self._client is None:
            self._client = DaprClient()
        return self._client

    async def close(self) -> None:
        """Closes the Dapr client."""
        if self._client is not None:
            await self._client.close()
            self._client = None

    # Keys

    @staticmethod
    def _q(part: str) -> str:
        return quote(part, safe='')

    def _session_key(self, app_name: str, user_id: str, session_id: str) -> str:
        q = self._q
        return f'{self._key_prefix}:session:{q(app_name)}:{q(user_id)}:{q(session_id)}'

    def _user_index_key(self, app_name: str, user_id: str) -> str:
        return f'{self._key_prefix}:index:{self._q(app_name)}:{self._q(user_id)}'

    def _app_index_key(self, app_name: str) -> str:
        return f'{self._key_prefix}:index:{self._q(app_name)}'

    def _app_state_key(self, app_name: str) -> str:
        return f'{self._key_prefix}:state:app:{self._q(app_name)}'

    def _user_state_key(self, app_name: str, user_id: str) -> str:
        return f'{self._key_prefix}:state:user:{self._q(app_name)}:{self._q(user_id)}'

    # State store helpers

    async def _read(self, key: str) -> tuple[Optional[Any], str]:
        """Returns the decoded JSON value (None when missing) and its ETag."""
        resp = await self._get_client().get_state(store_name=self._store_name, key=key)
        if not resp.data:
            return None, ''
        return json.loads(resp.data), resp.etag

    async def _write(self, key: str, value: Any, etag: str = '') -> bool:
        """Writes a JSON value. Returns False when the ETag no longer matches."""
        try:
            await self._get_client().save_state(
                store_name=self._store_name,
                key=key,
                value=json.dumps(value),
                etag=etag or None,
                options=StateOptions(concurrency=Concurrency.first_write),
            )
        except DaprInternalError as exc:
            # The async client wraps the gRPC error, so the status code is on the cause.
            cause = exc.__cause__
            if isinstance(cause, grpc.RpcError) and cause.code() == grpc.StatusCode.ABORTED:
                return False
            raise
        return True

    async def _update(
        self, key: str, mutate: Callable[[Any], Any], default: Callable[[], Any]
    ) -> None:
        """Read-modify-write of a shared record, retried when another writer wins."""
        for attempt in range(_MAX_ETAG_RETRIES):
            value, etag = await self._read(key)
            if value is None:
                value = default()
            value = mutate(value)
            if await self._write(key, value, etag):
                return
            # Random, growing pause so competing writers do not collide again in step.
            await asyncio.sleep(random.uniform(0, min(0.005 * (attempt + 1), 0.05)))
        raise RuntimeError(f'Gave up updating {key!r} after {_MAX_ETAG_RETRIES} concurrent writes.')

    async def _merge_scoped_state(self, app_name: str, user_id: str, session: Session) -> None:
        app_state, _ = await self._read(self._app_state_key(app_name))
        user_state, _ = await self._read(self._user_state_key(app_name, user_id))
        for key, value in (app_state or {}).items():
            session.state[State.APP_PREFIX + key] = value
        for key, value in (user_state or {}).items():
            session.state[State.USER_PREFIX + key] = value

    async def _save_scoped_state(
        self, app_name: str, user_id: str, deltas: Dict[str, Dict[str, Any]]
    ) -> None:
        if deltas['app']:
            await self._update(
                self._app_state_key(app_name),
                lambda s: {**s, **to_jsonable_python(deltas['app'])},
                dict,
            )
        if deltas['user']:
            await self._update(
                self._user_state_key(app_name, user_id),
                lambda s: {**s, **to_jsonable_python(deltas['user'])},
                dict,
            )

    @staticmethod
    def _marker() -> str:
        return uuid.uuid4().hex

    @staticmethod
    def _session_from_record(record: Dict[str, Any], events: List[Dict[str, Any]]) -> Session:
        session = Session(
            id=record['id'],
            app_name=record['app_name'],
            user_id=record['user_id'],
            state=record['state'],
            events=[Event.model_validate(e) for e in events],
            last_update_time=record['last_update_time'],
        )
        session._storage_update_marker = record['marker']
        return session

    # BaseSessionService

    @override
    async def create_session(
        self,
        *,
        app_name: str,
        user_id: str,
        state: Optional[Dict[str, Any]] = None,
        session_id: Optional[str] = None,
    ) -> Session:
        session_id = session_id.strip() if session_id else None
        session_id = session_id or str(uuid.uuid4())
        key = self._session_key(app_name, user_id, session_id)

        existing, _ = await self._read(key)
        if existing is not None:
            raise AlreadyExistsError(f'Session with id {session_id} already exists.')

        deltas = _session_util.extract_state_delta(state or {})
        record = {
            'id': session_id,
            'app_name': app_name,
            'user_id': user_id,
            'state': to_jsonable_python(deltas['session']),
            'events': [],
            'last_update_time': time.time(),
            'marker': self._marker(),
        }
        if not await self._write(key, record):
            raise AlreadyExistsError(f'Session with id {session_id} already exists.')

        # Only after the id is claimed, so a losing create leaves shared state alone.
        await self._save_scoped_state(app_name, user_id, deltas)
        await self._update(
            self._user_index_key(app_name, user_id),
            lambda idx: {**idx, session_id: record['last_update_time']},
            dict,
        )
        await self._update(
            self._app_index_key(app_name),
            lambda users: users if user_id in users else [*users, user_id],
            list,
        )

        session = self._session_from_record(record, [])
        await self._merge_scoped_state(app_name, user_id, session)
        return session

    @override
    async def get_session(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
        config: Optional[GetSessionConfig] = None,
    ) -> Optional[Session]:
        session_id = session_id.strip() if session_id else session_id
        record, _ = await self._read(self._session_key(app_name, user_id, session_id))
        if record is None:
            return None

        events = record['events']
        if config:
            if config.after_timestamp is not None:
                events = [e for e in events if e['timestamp'] >= config.after_timestamp]
            if config.num_recent_events is not None:
                events = events[-config.num_recent_events :] if config.num_recent_events else []

        session = self._session_from_record(record, events)
        await self._merge_scoped_state(app_name, user_id, session)
        return session

    @override
    async def list_sessions(
        self, *, app_name: str, user_id: Optional[str] = None
    ) -> ListSessionsResponse:
        user_ids: List[str]
        if user_id is not None:
            user_ids = [user_id]
        else:
            stored, _ = await self._read(self._app_index_key(app_name))
            user_ids = stored or []

        sessions = []
        for uid in user_ids:
            index, _ = await self._read(self._user_index_key(app_name, uid))
            for sid, last_update_time in (index or {}).items():
                sessions.append(
                    Session(
                        id=sid, app_name=app_name, user_id=uid, last_update_time=last_update_time
                    )
                )
        sessions.sort(key=lambda s: (s.last_update_time, s.user_id, s.id))
        return ListSessionsResponse(sessions=sessions)

    @override
    async def delete_session(self, *, app_name: str, user_id: str, session_id: str) -> None:
        session_id = session_id.strip() if session_id else session_id
        await self._get_client().delete_state(
            store_name=self._store_name, key=self._session_key(app_name, user_id, session_id)
        )
        await self._update(
            self._user_index_key(app_name, user_id),
            lambda idx: {k: v for k, v in idx.items() if k != session_id},
            dict,
        )

    @override
    async def get_user_state(self, *, app_name: str, user_id: str) -> Dict[str, Any]:
        user_state, _ = await self._read(self._user_state_key(app_name, user_id))
        return user_state or {}

    @override
    async def append_event(self, session: Session, event: Event) -> Event:
        if event.partial:
            return event

        # Same order as the base class, except the in-memory session is only
        # updated after the write succeeded, so a failed append leaves it untouched.
        self._apply_temp_state(session, event)
        event = self._trim_temp_delta_state(event)

        state_delta = event.actions.state_delta if event.actions else {}
        deltas = _session_util.extract_state_delta(state_delta or {})
        key = self._session_key(session.app_name, session.user_id, session.id)
        event_json = event.model_dump(exclude_none=True, mode='json')

        for _ in range(_MAX_ETAG_RETRIES):
            record, etag = await self._read(key)
            if record is None:
                raise SessionNotFoundError(f'Session {session.id} not found.')
            marker = session._storage_update_marker
            if marker is not None and marker != record['marker']:
                raise StaleSessionError(_STALE_SESSION_ERROR_MESSAGE)

            new_marker = self._marker()
            record['events'].append(event_json)
            record['state'].update(to_jsonable_python(deltas['session']))
            record['last_update_time'] = event.timestamp
            record['marker'] = new_marker
            if await self._write(key, record, etag):
                break
            if marker is not None:
                # The record changed after this session was loaded.
                raise StaleSessionError(_STALE_SESSION_ERROR_MESSAGE)
        else:
            raise RuntimeError(f'Gave up appending to {key!r} after concurrent writes.')

        await self._save_scoped_state(session.app_name, session.user_id, deltas)
        await self._update(
            self._user_index_key(session.app_name, session.user_id),
            lambda idx: {**idx, session.id: event.timestamp},
            dict,
        )

        session.last_update_time = event.timestamp
        session._storage_update_marker = new_marker
        return self._commit_event_to_session(session, event)
