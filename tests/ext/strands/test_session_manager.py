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

# -*- coding: utf-8 -*-

import json
import time
import unittest
from unittest import mock

from grpc import RpcError, StatusCode
from strands import Agent
from strands.models import Model
from strands.types.exceptions import SessionException
from strands.types.session import Session, SessionAgent, SessionMessage

from dapr.clients.exceptions import DaprGrpcError
from dapr.ext.strands.dapr_session_manager import DaprSessionManager


def dapr_state(data):
    """Simulate a real Dapr get_state() response."""
    resp = mock.Mock()
    resp.data = None if data is None else json.dumps(data).encode('utf-8')
    return resp


def make_session(session_id='s1'):
    return Session.from_dict(
        {
            'session_id': session_id,
            'session_type': 'chat',
            'created_at': time.time(),
            'metadata': {},
        }
    )


def make_agent(agent_id='a1'):
    return SessionAgent.from_dict(
        {
            'agent_id': agent_id,
            'state': {},
            'conversation_manager_state': {},
            'created_at': time.time(),
        }
    )


def make_message(message_id=1, text='hello'):
    return SessionMessage.from_dict(
        {
            'message_id': message_id,
            'role': 'user',
            'message': text,
            'created_at': time.time(),
        }
    )


@mock.patch('dapr.ext.strands.dapr_session_manager.DaprClient')
class DaprSessionManagerTest(unittest.TestCase):
    def setUp(self):
        self.session_id = 's1'
        self.store = 'statestore'

        self.mock_client = mock.Mock()
        self.mock_client.get_state.return_value = dapr_state(None)

        self.manager = DaprSessionManager(
            session_id=self.session_id,
            state_store_name=self.store,
            dapr_client=self.mock_client,
        )

    #
    # session
    #
    def test_create_and_read_session(self, _):
        session = make_session(self.session_id)

        self.manager.create_session(session)

        self.mock_client.get_state.return_value = dapr_state(session.to_dict())
        read = self.manager.read_session(self.session_id)

        assert read.session_id == self.session_id

    def test_create_session_raises_if_exists(self, _):
        session = make_session(self.session_id)

        self.mock_client.get_state.return_value = dapr_state(session.to_dict())

        with self.assertRaises(SessionException):
            self.manager.create_session(session)

    #
    # agent
    #
    def test_create_and_read_agent(self, _):
        agent = make_agent('a1')

        self.manager.create_agent(self.session_id, agent)

        self.mock_client.get_state.return_value = dapr_state(agent.to_dict())
        read = self.manager.read_agent(self.session_id, 'a1')

        assert read.agent_id == 'a1'

    def test_update_agent_preserves_created_at(self, _):
        agent = make_agent('a1')
        original_ts = agent.created_at

        self.mock_client.get_state.return_value = dapr_state(agent.to_dict())

        agent.state['x'] = 1
        self.manager.update_agent(self.session_id, agent)

        saved = json.loads(self.mock_client.save_state.call_args[1]['value'])
        assert saved['created_at'] == original_ts

    def test_create_and_read_message(self, _):
        msg = make_message(1, 'hello')

        self.manager.create_message(self.session_id, 'a1', msg)

        messages = {'messages': [msg.to_dict()]}
        self.mock_client.get_state.return_value = dapr_state(messages)

        read = self.manager.read_message(self.session_id, 'a1', 1)
        assert read.message == 'hello'

    def test_update_message_preserves_created_at(self, _):
        msg = make_message(1, 'old')
        original_ts = msg.created_at

        messages = {'messages': [msg.to_dict()]}
        self.mock_client.get_state.return_value = dapr_state(messages)

        msg.message = 'new'
        self.manager.update_message(self.session_id, 'a1', msg)

        saved = json.loads(self.mock_client.save_state.call_args[1]['value'])
        updated = saved['messages'][0]

        assert updated['created_at'] == original_ts
        assert updated['message'] == 'new'

    def test_delete_session_deletes_agents_and_messages(self, _):
        manifest = {'agents': ['a1', 'a2']}
        self.mock_client.get_state.return_value = dapr_state(manifest)

        self.manager.delete_session(self.session_id)
        assert self.mock_client.delete_state.call_count == 6

    def test_close_only_closes_owned_client(self, _):
        self.manager._owns_client = True
        self.manager.close()
        self.mock_client.close.assert_called_once()


class AbortedError(RpcError):
    """gRPC error that Dapr returns when an etag does not match."""

    def code(self):
        return StatusCode.ABORTED

    def details(self):
        return 'possible etag mismatch'

    def trailing_metadata(self):
        return ()


class ExpiringStateStore:
    """In-memory Dapr client that honors TTLs and etags. Time only moves when a test advances `now`."""

    def __init__(self):
        self.now = 0
        self.items = {}
        self.before_save = None

    def get_state(self, store_name, key, state_metadata=None):
        value, etag, expires_at = self.items.get(key, (b'', '', None))
        if expires_at is not None and expires_at <= self.now:
            value, etag = b'', ''
        return mock.Mock(data=value, etag=etag)

    def save_state(self, store_name, key, value, etag=None, options=None, state_metadata=None):
        if self.before_save is not None:
            self.before_save(key)
        current_etag = self.get_state(store_name, key).etag
        if etag is not None and etag != current_etag:
            raise DaprGrpcError(AbortedError())
        ttl = (state_metadata or {}).get('ttlInSeconds')
        expires_at = None if ttl is None else self.now + int(ttl)
        data = value.encode('utf-8') if isinstance(value, str) else value
        self.items[key] = (data, str(int(current_etag or 0) + 1), expires_at)

    def delete_state(self, store_name, key, options=None):
        self.items.pop(key, None)

    def keys(self):
        return {key for key in self.items if self.get_state('statestore', key).data}


class EchoModel(Model):
    def update_config(self, **model_config):
        pass

    def get_config(self):
        return {}

    async def structured_output(self, output_model, prompt, system_prompt=None, **kwargs):
        yield {}

    async def stream(self, messages, *args, **kwargs):
        yield {'messageStart': {'role': 'assistant'}}
        yield {'contentBlockStart': {'start': {}}}
        yield {'contentBlockDelta': {'delta': {'text': 'ok'}}}
        yield {'contentBlockStop': {}}
        yield {'messageStop': {'stopReason': 'end_turn'}}


class DaprSessionManagerTtlTest(unittest.TestCase):
    TTL = 60

    def setUp(self):
        self.store = ExpiringStateStore()

    def _manager(self, ttl=TTL):
        return DaprSessionManager('s1', 'statestore', self.store, ttl=ttl)

    def _agent(self):
        return Agent(
            model=EchoModel(),
            agent_id='a1',
            session_manager=self._manager(),
            callback_handler=None,
        )

    def test_active_conversation_is_kept_past_the_ttl(self):
        for turn in range(5):
            agent = self._agent()
            self.assertEqual(len(agent.messages), 2 * turn)
            agent(f'turn {turn}')
            self.store.now += self.TTL // 2

    def test_idle_conversation_expires(self):
        self._agent()('hello')
        self.store.now += self.TTL

        self.assertEqual(self.store.keys(), set())
        self.assertEqual(self._agent().messages, [])

    def test_delete_session_removes_messages_of_a_long_running_agent(self):
        agent = self._agent()
        for turn in range(5):
            agent(f'turn {turn}')
            self.store.now += self.TTL // 2

        self._manager().delete_session('s1')

        self.assertEqual(self.store.keys(), set())

    def test_update_message_renews_the_session(self):
        manager = self._manager()
        manager.create_agent('s1', make_agent())
        manager.create_message('s1', 'a1', make_message())
        self.store.now += self.TTL // 2
        manager.update_message('s1', 'a1', make_message(text='redacted'))
        self.store.now += self.TTL // 2

        self.assertIsNotNone(manager.read_session('s1'))
        self.assertIsNotNone(manager.read_agent('s1', 'a1'))

    def test_renewal_does_not_overwrite_a_concurrent_agent_update(self):
        manager = self._manager()
        manager.create_agent('s1', make_agent())
        agent_key = 's1:agents:a1'

        def update_agent_first(key):
            if key != agent_key:
                return
            self.store.before_save = None
            updated_agent = make_agent()
            updated_agent.state = {'step': 2}
            self._manager().update_agent('s1', updated_agent)

        self.store.before_save = update_agent_first
        manager.create_message('s1', 'a1', make_message())

        self.assertIsNone(self.store.before_save)
        self.assertEqual(manager.read_agent('s1', 'a1').state, {'step': 2})

    def test_renewal_failure_raises_session_exception(self):
        manager = self._manager()
        manager.create_agent('s1', make_agent())

        def fail_for_session_key(key):
            if key == 's1:session':
                raise RuntimeError('store is down')

        self.store.before_save = fail_for_session_key
        with self.assertRaises(SessionException):
            manager.create_message('s1', 'a1', make_message())

    def test_no_extra_writes_without_a_ttl(self):
        manager = self._manager(ttl=None)
        manager.create_agent('s1', make_agent())
        saved_keys = []
        self.store.before_save = saved_keys.append

        manager.create_message('s1', 'a1', make_message())

        self.assertEqual(saved_keys, ['s1:messages:a1'])


if __name__ == '__main__':
    unittest.main()
