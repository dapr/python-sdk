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
import unittest
from types import SimpleNamespace
from unittest import mock

import grpc
from google.adk.errors._stale_session_error import StaleSessionError
from google.adk.errors.already_exists_error import AlreadyExistsError
from google.adk.errors.session_not_found_error import SessionNotFoundError
from google.adk.events.event import Event
from google.adk.events.event_actions import EventActions
from google.adk.sessions import _session_util
from google.adk.sessions.base_session_service import BaseSessionService, GetSessionConfig
from google.adk.sessions.session import Session
from google.genai import types

from dapr.clients.exceptions import DaprInternalError
from dapr.ext.adk.dapr_session_service import DaprSessionService


class _RpcError(grpc.RpcError):
    def __init__(self, status):
        self._status = status

    def code(self):
        return self._status


def _client_error(status):
    """The error the async client raises: the gRPC error is only kept as its cause."""
    error = DaprInternalError(status.name)
    error.__cause__ = _RpcError(status)
    return error


class FakeDaprClient:
    """In-memory stand-in for the async Dapr client with ETag semantics."""

    def __init__(self):
        self.store = {}
        self.etags = {}
        self._counter = 0
        self.writes = []

    async def get_state(self, store_name, key, **kwargs):
        data = self.store.get(key)
        return SimpleNamespace(
            data=data.encode() if data is not None else b'', etag=self.etags.get(key, '')
        )

    async def save_state(self, store_name, key, value, etag=None, options=None, **kwargs):
        await asyncio.sleep(0)
        # first-write: an existing key can only be replaced by presenting its current ETag.
        if key in self.etags and etag != self.etags[key]:
            raise _client_error(grpc.StatusCode.ABORTED)
        if key not in self.etags and etag is not None:
            raise _client_error(grpc.StatusCode.ABORTED)
        self._counter += 1
        self.store[key] = value
        self.etags[key] = str(self._counter)
        self.writes.append(key)

    async def delete_state(self, store_name, key, **kwargs):
        self.store.pop(key, None)
        self.etags.pop(key, None)

    async def close(self):
        pass


def _event(text='hi', author='user', timestamp=1.0, state_delta=None):
    return Event(
        author=author,
        timestamp=timestamp,
        content=types.Content(role='user', parts=[types.Part(text=text)]),
        actions=EventActions(state_delta=state_delta or {}),
    )


class DaprSessionServiceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = mock.patch('dapr.ext.adk.dapr_session_service.DaprClient', FakeDaprClient)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.svc = DaprSessionService('statestore', key_prefix='t')
        self.client = self.svc._get_client()

    async def test_create_and_get_round_trip(self):
        created = await self.svc.create_session(
            app_name='app', user_id='u1', state={'k': 1}, session_id='s1'
        )
        self.assertEqual(created.id, 's1')
        self.assertEqual(created.state, {'k': 1})

        got = await self.svc.get_session(app_name='app', user_id='u1', session_id='s1')
        self.assertEqual(got.id, 's1')
        self.assertEqual(got.state, {'k': 1})
        self.assertEqual(got.events, [])

    async def test_create_generates_id(self):
        s = await self.svc.create_session(app_name='app', user_id='u1')
        self.assertTrue(s.id)
        self.assertIsNotNone(
            await self.svc.get_session(app_name='app', user_id='u1', session_id=s.id)
        )

    async def test_create_existing_id_raises(self):
        await self.svc.create_session(app_name='app', user_id='u1', session_id='s1')
        with self.assertRaises(AlreadyExistsError):
            await self.svc.create_session(app_name='app', user_id='u1', session_id='s1')

    async def test_get_missing_returns_none(self):
        self.assertIsNone(await self.svc.get_session(app_name='app', user_id='u1', session_id='x'))

    async def test_initial_state_is_split_by_scope(self):
        await self.svc.create_session(
            app_name='app',
            user_id='u1',
            session_id='s1',
            state={'app:a': 1, 'user:b': 2, 'c': 3, 'temp:d': 4},
        )
        session_record = json.loads(self.client.store['t:session:app:u1:s1'])
        self.assertEqual(session_record['state'], {'c': 3})
        self.assertEqual(json.loads(self.client.store['t:state:app:app']), {'a': 1})
        self.assertEqual(json.loads(self.client.store['t:state:user:app:u1']), {'b': 2})

        got = await self.svc.get_session(app_name='app', user_id='u1', session_id='s1')
        self.assertEqual(got.state, {'app:a': 1, 'user:b': 2, 'c': 3})

    async def test_app_state_is_shared_and_user_state_is_per_user(self):
        s1 = await self.svc.create_session(app_name='app', user_id='u1', session_id='s1')
        await self.svc.append_event(s1, _event(state_delta={'app:a': 1, 'user:b': 2}))
        s2 = await self.svc.create_session(app_name='app', user_id='u2', session_id='s2')
        self.assertEqual(s2.state, {'app:a': 1})
        self.assertEqual(await self.svc.get_user_state(app_name='app', user_id='u1'), {'b': 2})
        self.assertEqual(await self.svc.get_user_state(app_name='app', user_id='u2'), {})

    async def test_append_event_persists_event_and_state(self):
        s = await self.svc.create_session(app_name='app', user_id='u1', session_id='s1')
        await self.svc.append_event(
            s,
            _event(
                timestamp=5.0,
                state_delta={'app:a': 1, 'user:b': 2, 'c': 3, 'temp:d': 4},
            ),
        )
        # The temp value stays on the live session but is never stored.
        self.assertEqual(s.state['temp:d'], 4)
        self.assertEqual(s.last_update_time, 5.0)

        record = json.loads(self.client.store['t:session:app:u1:s1'])
        self.assertEqual(record['state'], {'c': 3})
        self.assertEqual(len(record['events']), 1)
        self.assertNotIn('temp:d', record['events'][0]['actions']['state_delta'])
        self.assertEqual(json.loads(self.client.store['t:state:app:app']), {'a': 1})
        self.assertEqual(json.loads(self.client.store['t:state:user:app:u1']), {'b': 2})
        self.assertNotIn('temp:d', json.dumps(self.client.store))

        got = await self.svc.get_session(app_name='app', user_id='u1', session_id='s1')
        self.assertEqual(len(got.events), 1)
        self.assertEqual(got.events[0].content.parts[0].text, 'hi')
        self.assertEqual(got.state, {'app:a': 1, 'user:b': 2, 'c': 3})

    async def test_partial_event_is_not_stored(self):
        s = await self.svc.create_session(app_name='app', user_id='u1', session_id='s1')
        before = dict(self.client.store)
        e = _event()
        e.partial = True
        await self.svc.append_event(s, e)
        self.assertEqual(self.client.store, before)
        self.assertEqual(s.events, [])

    async def test_append_to_missing_session_raises(self):
        s = await self.svc.create_session(app_name='app', user_id='u1', session_id='s1')
        await self.svc.delete_session(app_name='app', user_id='u1', session_id='s1')
        with self.assertRaises(SessionNotFoundError):
            await self.svc.append_event(s, _event())
        self.assertEqual(s.events, [])

    async def test_get_session_config_filters(self):
        s = await self.svc.create_session(app_name='app', user_id='u1', session_id='s1')
        for i in range(1, 6):
            await self.svc.append_event(s, _event(text=str(i), timestamp=float(i)))

        async def get(**cfg):
            got = await self.svc.get_session(
                app_name='app', user_id='u1', session_id='s1', config=GetSessionConfig(**cfg)
            )
            return [e.timestamp for e in got.events]

        self.assertEqual(await get(), [1.0, 2.0, 3.0, 4.0, 5.0])
        self.assertEqual(await get(num_recent_events=2), [4.0, 5.0])
        self.assertEqual(await get(num_recent_events=0), [])
        self.assertEqual(await get(after_timestamp=3.0), [3.0, 4.0, 5.0])
        self.assertEqual(await get(after_timestamp=3.0, num_recent_events=2), [4.0, 5.0])

    async def test_list_sessions_orders_by_last_update_time(self):
        a = await self.svc.create_session(app_name='app', user_id='u1', session_id='a')
        await self.svc.create_session(app_name='app', user_id='u1', session_id='b')
        await self.svc.append_event(a, _event(timestamp=2e12))
        resp = await self.svc.list_sessions(app_name='app', user_id='u1')
        self.assertEqual([s.id for s in resp.sessions], ['b', 'a'])
        for s in resp.sessions:
            self.assertEqual(s.events, [])
            self.assertEqual(s.state, {})

    async def test_list_sessions_without_user_fans_out(self):
        await self.svc.create_session(app_name='app', user_id='u1', session_id='a')
        await self.svc.create_session(app_name='app', user_id='u2', session_id='b')
        await self.svc.create_session(app_name='other', user_id='u1', session_id='c')
        resp = await self.svc.list_sessions(app_name='app')
        self.assertEqual({(s.user_id, s.id) for s in resp.sessions}, {('u1', 'a'), ('u2', 'b')})
        empty = await self.svc.list_sessions(app_name='nobody')
        self.assertEqual(empty.sessions, [])

    async def test_delete_session_removes_record_and_index_entry(self):
        await self.svc.create_session(app_name='app', user_id='u1', session_id='a')
        await self.svc.create_session(app_name='app', user_id='u1', session_id='b')
        await self.svc.delete_session(app_name='app', user_id='u1', session_id='a')
        self.assertNotIn('t:session:app:u1:a', self.client.store)
        self.assertEqual(list(json.loads(self.client.store['t:index:app:u1'])), ['b'])
        self.assertIsNone(await self.svc.get_session(app_name='app', user_id='u1', session_id='a'))
        await self.svc.delete_session(app_name='app', user_id='u1', session_id='a')

    async def test_stale_marker_raises(self):
        s = await self.svc.create_session(app_name='app', user_id='u1', session_id='s1')
        other = await self.svc.get_session(app_name='app', user_id='u1', session_id='s1')
        await self.svc.append_event(other, _event(text='first', timestamp=1.0))
        with self.assertRaises(StaleSessionError):
            await self.svc.append_event(s, _event(text='second', timestamp=2.0))
        self.assertEqual(s.events, [])
        record = json.loads(self.client.store['t:session:app:u1:s1'])
        self.assertEqual(len(record['events']), 1)

    async def test_sequential_appends_on_one_session_object(self):
        s = await self.svc.create_session(app_name='app', user_id='u1', session_id='s1')
        await self.svc.append_event(s, _event(timestamp=1.0))
        await self.svc.append_event(s, _event(timestamp=2.0))
        got = await self.svc.get_session(app_name='app', user_id='u1', session_id='s1')
        self.assertEqual(len(got.events), 2)

    async def test_concurrent_appends_to_different_sessions_keep_index_entries(self):
        sessions = [
            await self.svc.create_session(app_name='app', user_id='u1', session_id=f's{i}')
            for i in range(5)
        ]
        await asyncio.gather(
            *[self.svc.append_event(s, _event(timestamp=float(i))) for i, s in enumerate(sessions)]
        )
        resp = await self.svc.list_sessions(app_name='app', user_id='u1')
        self.assertEqual({s.id for s in resp.sessions}, {f's{i}' for i in range(5)})

    async def test_concurrent_creates_keep_index_entries(self):
        await asyncio.gather(
            *[
                self.svc.create_session(app_name='app', user_id=f'u{i}', session_id=f's{i}')
                for i in range(5)
            ]
        )
        resp = await self.svc.list_sessions(app_name='app')
        self.assertEqual(len(resp.sessions), 5)

    async def test_keys_escape_separators(self):
        await self.svc.create_session(app_name='a:b', user_id='c', session_id='d')
        await self.svc.create_session(app_name='a', user_id='b:c', session_id='d')
        self.assertIn('t:session:a%3Ab:c:d', self.client.store)
        self.assertIn('t:session:a:b%3Ac:d', self.client.store)

    async def test_etag_conflict_on_shared_record_is_retried(self):
        original = self.client.save_state
        calls = {'n': 0}

        async def flaky(store_name, key, value, etag=None, options=None, **kw):
            if key == 't:state:app:app' and calls['n'] == 0 and etag is not None:
                calls['n'] += 1
                # Another writer lands first, so this write must be redone.
                self.client.store[key] = json.dumps({'other': 1})
                self.client.etags[key] = 'changed'
            return await original(store_name, key, value, etag=etag, options=options, **kw)

        s = await self.svc.create_session(
            app_name='app', user_id='u1', session_id='s1', state={'app:first': 1}
        )
        self.client.save_state = flaky
        await self.svc.append_event(s, _event(state_delta={'app:second': 2}))
        self.assertEqual(
            json.loads(self.client.store['t:state:app:app']),
            {'other': 1, 'second': 2},
        )

    async def test_losing_create_raises_and_leaves_shared_state_alone(self):
        results = await asyncio.gather(
            *[
                self.svc.create_session(
                    app_name='app', user_id='u1', session_id='s1', state={f'user:from{i}': i}
                )
                for i in range(3)
            ],
            return_exceptions=True,
        )
        errors = [r for r in results if isinstance(r, Exception)]
        self.assertEqual([type(e) for e in errors], [AlreadyExistsError] * 2)
        self.assertEqual(len(json.loads(self.client.store['t:state:user:app:u1'])), 1)

    async def test_concurrent_appends_on_one_session_raise_stale(self):
        await self.svc.create_session(app_name='app', user_id='u1', session_id='s1')
        ids = {'app_name': 'app', 'user_id': 'u1', 'session_id': 's1'}
        one = await self.svc.get_session(**ids)
        two = await self.svc.get_session(**ids)

        results = await asyncio.gather(
            self.svc.append_event(one, _event()),
            self.svc.append_event(two, _event()),
            return_exceptions=True,
        )

        self.assertEqual(sum(isinstance(r, StaleSessionError) for r in results), 1)
        self.assertEqual(len((await self.svc.get_session(**ids)).events), 1)

    async def test_other_write_errors_are_not_treated_as_conflicts(self):
        async def unavailable(*args, **kwargs):
            raise _client_error(grpc.StatusCode.UNAVAILABLE)

        self.client.save_state = unavailable
        with self.assertRaises(DaprInternalError):
            await self.svc.create_session(app_name='app', user_id='u1', session_id='s1')

    async def test_shared_record_survives_many_conflicts(self):
        original = self.client.save_state
        conflicts = {'left': 15}

        async def busy(store_name, key, value, etag=None, options=None, **kw):
            if key == 't:state:app:app' and conflicts['left']:
                conflicts['left'] -= 1
                raise _client_error(grpc.StatusCode.ABORTED)
            return await original(store_name, key, value, etag=etag, options=options, **kw)

        self.client.save_state = busy
        await self.svc.create_session(
            app_name='app', user_id='u1', session_id='s1', state={'app:a': 1}
        )
        self.assertEqual(json.loads(self.client.store['t:state:app:app']), {'a': 1})

    async def test_client_is_created_lazily_and_closed(self):
        svc = DaprSessionService('statestore')
        self.assertIsNone(svc._client)
        client = svc._get_client()
        self.assertIs(svc._get_client(), client)
        await svc.close()
        self.assertIsNone(svc._client)


class AdkPrivateNamesTest(unittest.TestCase):
    """Fails when an ADK release renames something private the service relies on."""

    def test_private_names_exist(self):
        self.assertTrue(callable(_session_util.extract_state_delta))
        self.assertTrue(issubclass(StaleSessionError, Exception))
        self.assertIn('_storage_update_marker', Session.__private_attributes__)
        for name in ('_apply_temp_state', '_trim_temp_delta_state', '_commit_event_to_session'):
            self.assertTrue(callable(getattr(BaseSessionService, name, None)), name)


if __name__ == '__main__':
    unittest.main()
