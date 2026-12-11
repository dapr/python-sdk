# -*- coding: utf-8 -*-

import asyncio
import base64
import json
import unittest
from datetime import datetime
from unittest import mock

import msgpack
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.base import Checkpoint
from langgraph.graph import START, MessagesState, StateGraph
from ulid import ULID

from dapr.ext.langgraph.dapr_checkpointer import DaprCheckpointer


@mock.patch('dapr.ext.langgraph.dapr_checkpointer.DaprClient')
class DaprCheckpointerTest(unittest.TestCase):
    def setUp(self):
        self.store = 'statestore'
        self.prefix = 'lg'
        self.config = {'configurable': {'thread_id': 't1'}}

        self.checkpoint = Checkpoint(
            v=1,
            id='cp1',
            ts=datetime.now().timestamp(),
            channel_values={'a': 1},
            channel_versions={},
            versions_seen={},
        )

    def test_empty_state_data_gives_no_checkpoint_tuple(self, mock_client_cls):
        cp = DaprCheckpointer(self.store, self.prefix)

        for empty in (b'', ''):
            self.assertIsNone(cp._listed_checkpoint_tuple(self.config, empty))
            self.assertIsNone(cp._checkpoint_tuple_from_data(self.config, empty))

    def test_msgpack_state_data_is_decoded_to_a_checkpoint_tuple(self, mock_client_cls):
        cp = DaprCheckpointer(self.store, self.prefix)
        data = msgpack.packb(
            {
                b'checkpoint': {
                    b'v': 1,
                    b'id': b'cp1',
                    b'ts': b'2026-01-01T00:00:00',
                    b'channel_values': {b'messages': [], b'a': 1},
                    b'channel_versions': {},
                    b'versions_seen': {},
                },
                b'metadata': {b'step': b'3'},
            }
        )

        result = cp._checkpoint_tuple_from_data(self.config, data)

        self.assertEqual(result.checkpoint['id'], 'cp1')
        self.assertEqual(result.metadata, {'step': '3'})

    def test_get_tuple_returns_checkpoint(self, mock_client_cls):
        mock_client = mock_client_cls.return_value

        wrapper = {
            'checkpoint': {
                'v': self.checkpoint['v'],
                'id': self.checkpoint['id'],
                'ts': self.checkpoint['ts'],
                'channel_values': self.checkpoint['channel_values'],
                'channel_versions': self.checkpoint['channel_versions'],
                'versions_seen': self.checkpoint['versions_seen'],
            },
            'metadata': {'step': 3},
        }
        mock_client.get_state.return_value.data = json.dumps(wrapper)

        cp = DaprCheckpointer(self.store, self.prefix)
        tup = cp.get_tuple(self.config)

        assert tup is not None
        assert tup.checkpoint['id'] == 'cp1'
        assert tup.metadata['step'] == 3

    def test_get_tuple_none_when_missing(self, mock_client_cls):
        mock_client = mock_client_cls.return_value
        mock_client.get_state.return_value.data = None

        cp = DaprCheckpointer(self.store, self.prefix)
        assert cp.get_tuple(self.config) is None

    def test_put_saves_checkpoint_and_registry(self, mock_client_cls):
        mock_client = mock_client_cls.return_value

        mock_client.get_state.return_value.data = json.dumps([])

        cp = DaprCheckpointer(self.store, self.prefix)
        cp.put(self.config, self.checkpoint, {'step': 10}, None)

        first_call = mock_client.save_state.call_args_list[0]
        first_call_kwargs = first_call.kwargs
        assert first_call_kwargs['store_name'] == 'statestore'
        assert first_call_kwargs['key'] == 'checkpoint:t1::cp1'
        unpacked = msgpack.unpackb(first_call_kwargs['value'])  # We're packing bytes
        saved_payload = {}
        for k, v in unpacked.items():
            k = k.decode() if isinstance(k, bytes) else k
            if (
                k == 'checkpoint' or k == 'metadata'
            ):  # Need to convert b'' on checkpoint/metadata dict key/values
                if k == 'metadata':
                    v = msgpack.unpackb(v)  # Metadata value is packed
                val = {}
                for sk, sv in v.items():
                    sk = sk.decode() if isinstance(sk, bytes) else sk
                    sv = sv.decode() if isinstance(sv, bytes) else sv
                    val[sk] = sv
            else:
                val = v.decode() if isinstance(v, bytes) else v
            saved_payload[k] = val
        assert saved_payload['metadata']['step'] == 10

        second_call = mock_client.save_state.call_args_list[1]
        second_call_kwargs = second_call.kwargs
        assert second_call_kwargs['store_name'] == 'statestore'
        assert (
            second_call_kwargs['value'] == 'checkpoint:t1::cp1'
        )  # Here we're testing if the last checkpoint is the first_call above

    def test_put_writes_updates_channel_values(self, mock_client_cls):
        mock_client = mock_client_cls.return_value

        wrapper = {
            'checkpoint': {
                'v': 1,
                'id': 'cp1',
                'ts': 1000,
                'channel_values': {'a': 10},
                'channel_versions': {},
                'versions_seen': {},
            },
            'metadata': {},
        }
        mock_client.get_state.return_value.data = json.dumps(wrapper)

        cp = DaprCheckpointer(self.store, self.prefix)
        cp.put_writes(self.config, writes=[('a', 99)], task_id='task1')

        # save_state is called with updated checkpoint
        call = mock_client.save_state.call_args_list[0]
        # As we're using named input params we've got to fetch through kwargs
        kwargs = call.kwargs
        saved = json.loads(kwargs['value'])
        # As the value obj is base64 encoded in 'blob' we got to unpack it
        assert msgpack.unpackb(base64.b64decode(saved['blob'])) == 99

    def test_list_returns_all_checkpoints(self, mock_client_cls):
        mock_client = mock_client_cls.return_value

        registry = ['lg:t1']
        cp_wrapper = {
            'checkpoint': {
                'v': 1,
                'id': 'cp1',
                'ts': 1000,
                'channel_values': {'x': 1},
                'channel_versions': {},
                'versions_seen': {},
            },
            'metadata': {'step': 5},
        }

        mock_client.get_state.side_effect = [
            mock.Mock(data=json.dumps(registry)),
            mock.Mock(data=json.dumps(cp_wrapper)),
        ]

        cp = DaprCheckpointer(self.store, self.prefix)
        lst = cp.list(self.config)

        assert len(lst) == 1
        assert lst[0].checkpoint['id'] == 'cp1'
        assert lst[0].metadata['step'] == 5

    def test_delete_thread_removes_key_and_updates_registry(self, mock_client_cls):
        mock_client = mock_client_cls.return_value

        registry = ['lg:t1']
        mock_client.get_state.return_value.data = json.dumps(registry)

        cp = DaprCheckpointer(self.store, self.prefix)
        cp.delete_thread(self.config)

        mock_client.delete_state.assert_called_once_with(
            store_name='statestore',
            key='lg:t1',
        )

        mock_client.save_state.assert_called_with(
            store_name='statestore',
            key=DaprCheckpointer.REGISTRY_KEY,
            value=json.dumps([]),
        )


class DaprCheckpointerAsyncTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = 'statestore'
        self.prefix = 'lg'
        self.config = {'configurable': {'thread_id': 't1'}}

        self.checkpoint = Checkpoint(
            v=1,
            id=str(ULID()),
            ts=datetime.now().timestamp(),
            channel_values={'a': 1},
            channel_versions={},
            versions_seen={},
        )

        sync_patcher = mock.patch('dapr.ext.langgraph.dapr_checkpointer.DaprClient')
        async_patcher = mock.patch('dapr.ext.langgraph.dapr_checkpointer.DaprClientAsync')
        self.mock_client_cls = sync_patcher.start()
        self.mock_async_client_cls = async_patcher.start()
        self.addCleanup(sync_patcher.stop)
        self.addCleanup(async_patcher.stop)

        self.mock_client = self.mock_client_cls.return_value
        self.mock_async_client = self.mock_async_client_cls.return_value
        self.mock_async_client.get_state = mock.AsyncMock()
        self.mock_async_client.save_state = mock.AsyncMock()

    async def test_async_client_is_created_lazily_and_reused(self):
        self.mock_async_client.get_state.return_value.data = None

        cp = DaprCheckpointer(self.store, self.prefix)
        self.mock_async_client_cls.assert_not_called()

        await cp.aget_tuple(self.config)
        await cp.aget_tuple(self.config)

        self.mock_async_client_cls.assert_called_once_with()

    def test_async_client_is_rebuilt_when_the_event_loop_changes(self):
        self.mock_async_client.get_state.return_value.data = None
        cp = DaprCheckpointer(self.store, self.prefix)

        asyncio.run(cp.aget_tuple(self.config))
        asyncio.run(cp.aget_tuple(self.config))

        self.assertEqual(self.mock_async_client_cls.call_count, 2)

    async def test_aclose_closes_the_async_client_and_allows_reuse(self):
        self.mock_async_client.get_state.return_value.data = None
        self.mock_async_client.close = mock.AsyncMock()
        cp = DaprCheckpointer(self.store, self.prefix)

        await cp.aclose()  # nothing created yet, nothing to close
        self.mock_async_client.close.assert_not_called()

        await cp.aget_tuple(self.config)
        await cp.aclose()
        self.mock_async_client.close.assert_awaited_once()

        await cp.aget_tuple(self.config)
        self.assertEqual(self.mock_async_client_cls.call_count, 2)

    async def test_aget_tuple_returns_checkpoint(self):
        wrapper = {
            'checkpoint': {
                'v': self.checkpoint['v'],
                'id': self.checkpoint['id'],
                'ts': self.checkpoint['ts'],
                'channel_values': self.checkpoint['channel_values'],
                'channel_versions': self.checkpoint['channel_versions'],
                'versions_seen': self.checkpoint['versions_seen'],
            },
            'metadata': {'step': 3},
        }
        self.mock_async_client.get_state.return_value.data = json.dumps(wrapper)

        cp = DaprCheckpointer(self.store, self.prefix)
        tup = await cp.aget_tuple(self.config)

        assert tup is not None
        assert tup.checkpoint['id'] == self.checkpoint['id']
        assert tup.metadata['step'] == 3
        self.mock_client.get_state.assert_not_called()

    async def test_aget_tuple_reads_pointer_then_checkpoint_key(self):
        pointer = b'checkpoint:t1::cp1'
        wrapper = {'checkpoint': {'v': 1, 'id': 'cp1'}, 'metadata': {'step': 1}}
        self.mock_async_client.get_state.side_effect = [
            mock.Mock(data=pointer),
            mock.Mock(data=json.dumps(wrapper)),
        ]

        cp = DaprCheckpointer(self.store, self.prefix)
        await cp.aget_tuple(self.config)

        keys = [call.kwargs['key'] for call in self.mock_async_client.get_state.await_args_list]
        assert keys == ['checkpoint_latest:t1:__empty__', 'checkpoint:t1::cp1']

    async def test_aget_tuple_none_when_missing(self):
        self.mock_async_client.get_state.return_value.data = None

        cp = DaprCheckpointer(self.store, self.prefix)
        assert await cp.aget_tuple(self.config) is None

    async def test_aput_saves_checkpoint_and_pointer(self):
        cp = DaprCheckpointer(self.store, self.prefix)
        next_config = await cp.aput(self.config, self.checkpoint, {'step': 10}, {})

        checkpoint_key = f'checkpoint:t1::{self.checkpoint["id"]}'
        assert next_config['configurable']['checkpoint_id'] == self.checkpoint['id']

        first_call, second_call = self.mock_async_client.save_state.await_args_list
        assert first_call.kwargs['store_name'] == 'statestore'
        assert first_call.kwargs['key'] == checkpoint_key
        assert second_call.kwargs['key'] == 'checkpoint_latest:t1:__empty__'
        assert second_call.kwargs['value'] == checkpoint_key
        self.mock_client.save_state.assert_not_called()

    async def test_aput_matches_put(self):
        cp = DaprCheckpointer(self.store, self.prefix)

        next_config_sync = cp.put(self.config, self.checkpoint, {'step': 10}, {})
        next_config_async = await cp.aput(self.config, self.checkpoint, {'step': 10}, {})

        assert next_config_async == next_config_sync
        assert (
            self.mock_async_client.save_state.await_args_list
            == self.mock_client.save_state.call_args_list
        )

    async def test_aput_writes_saves_write_objects(self):
        cp = DaprCheckpointer(self.store, self.prefix)
        await cp.aput_writes(self.config, writes=[('a', 99)], task_id='task1')

        first_call = self.mock_async_client.save_state.await_args_list[0]
        saved = json.loads(first_call.kwargs['value'])
        assert msgpack.unpackb(base64.b64decode(saved['blob'])) == 99
        assert saved['task_id'] == 'task1'
        self.mock_client.save_state.assert_not_called()

    async def test_aput_writes_matches_put_writes(self):
        cp = DaprCheckpointer(self.store, self.prefix)
        writes = [('a', 99), ('b', 'text')]

        cp.put_writes(self.config, writes=writes, task_id='task1')
        await cp.aput_writes(self.config, writes=writes, task_id='task1')

        assert (
            self.mock_async_client.save_state.await_args_list
            == self.mock_client.save_state.call_args_list
        )

    async def test_alist_yields_all_checkpoints(self):
        registry = ['lg:t1']
        cp_wrapper = {
            'checkpoint': {
                'v': 1,
                'id': 'cp1',
                'ts': 1000,
                'channel_values': {'x': 1},
                'channel_versions': {},
                'versions_seen': {},
            },
            'metadata': {'step': 5},
        }
        self.mock_async_client.get_state.side_effect = [
            mock.Mock(data=json.dumps(registry)),
            mock.Mock(data=json.dumps(cp_wrapper)),
        ]

        cp = DaprCheckpointer(self.store, self.prefix)
        lst = [tup async for tup in cp.alist(self.config, limit=10)]

        assert len(lst) == 1
        assert lst[0].checkpoint['id'] == 'cp1'
        assert lst[0].metadata['step'] == 5

    async def test_alist_empty_when_registry_missing(self):
        self.mock_async_client.get_state.return_value.data = None

        cp = DaprCheckpointer(self.store, self.prefix)
        assert [tup async for tup in cp.alist(self.config)] == []

    async def test_ainvoke_persists_checkpoints_through_async_client(self):
        state_store: dict = {}

        async def get_state(store_name, key, **kwargs):
            return mock.Mock(data=state_store.get(key, b''))

        async def save_state(store_name, key, value, **kwargs):
            state_store[key] = value.encode() if isinstance(value, str) else value

        self.mock_async_client.get_state.side_effect = get_state
        self.mock_async_client.save_state.side_effect = save_state

        def respond(state: MessagesState):
            return {'messages': [AIMessage(content='hello')]}

        builder = StateGraph(MessagesState)
        builder.add_node('respond', respond)
        builder.add_edge(START, 'respond')
        graph = builder.compile(checkpointer=DaprCheckpointer(self.store, self.prefix))

        result = await graph.ainvoke({'messages': [HumanMessage(content='hi')]}, self.config)

        assert [message.content for message in result['messages']] == ['hi', 'hello']
        assert 'checkpoint_latest:t1:__empty__' in state_store
        self.mock_client.save_state.assert_not_called()


if __name__ == '__main__':
    unittest.main()
