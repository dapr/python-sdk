# -*- coding: utf-8 -*-

import asyncio
import base64
import json
import threading
import time
import unittest
from datetime import datetime
from unittest import mock

import grpc
import msgpack
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.base import Checkpoint
from langgraph.checkpoint.base.id import uuid6
from langgraph.graph import START, MessagesState, StateGraph
from ulid import ULID

from dapr.clients.exceptions import DaprInternalError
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
            self.assertIsNone(cp._checkpoint_tuple_from_data(self.config, empty))

    def test_msgpack_state_data_is_decoded_to_a_checkpoint_tuple(self, mock_client_cls):
        cp = DaprCheckpointer(self.store, self.prefix)
        _, metadata = cp.serde.dumps_typed({'step': 3})
        _, data = cp.serde.dumps_typed(
            {
                'checkpoint': {
                    'id': 'cp1',
                    'channel_values': {'raw': {'__bytes__': 'aGk='}},
                    'channel_versions': {'a': '2'},
                },
                'metadata': metadata,
                'parent_checkpoint_id': 'cp0',
            }
        )

        result = cp._checkpoint_tuple_from_data(self.config, data)

        self.assertEqual(result.checkpoint['channel_values'], {'raw': b'hi'})
        self.assertEqual(result.checkpoint['channel_versions'], {'a': 2})
        self.assertEqual(result.metadata, {'step': 3})
        self.assertEqual(result.parent_config['configurable']['checkpoint_id'], 'cp0')

    def test_json_state_bytes_are_decoded(self, mock_client_cls):
        cp = DaprCheckpointer(self.store, self.prefix)
        data = json.dumps({'checkpoint': {'id': 'cp1'}, 'metadata': {}}).encode()

        self.assertEqual(cp._checkpoint_tuple_from_data(self.config, data).checkpoint['id'], 'cp1')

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
        mock_client.get_state.side_effect = [
            mock.Mock(data=b'checkpoint:t1::cp1'),
            mock.Mock(data=json.dumps(wrapper)),
            mock.Mock(data=b''),
        ]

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

    def test_put_writes_saves_every_write_and_leaves_the_checkpoint_alone(self, mock_client_cls):
        mock_client = mock_client_cls.return_value
        mock_client.get_state.return_value.data = b''

        cp = DaprCheckpointer(self.store, self.prefix)
        config = {'configurable': {'thread_id': 't1', 'checkpoint_id': 'cp1'}}
        cp.put_writes(config, writes=[('a', 99), ('b', 'text')], task_id='task1')

        mock_client.save_state.assert_called_once()
        kwargs = mock_client.save_state.call_args.kwargs
        assert kwargs['key'] == 'checkpoint_writes:t1:__empty__:cp1'
        saved = json.loads(kwargs['value'])
        assert list(saved) == ['task1:0', 'task1:1']
        # As the value obj is base64 encoded in 'blob' we got to unpack it
        assert msgpack.unpackb(base64.b64decode(saved['task1:0']['blob'])) == 99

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
        self.mock_async_client.get_state.return_value.data = b''
        self.mock_async_client.get_state.return_value.etag = ''
        self.mock_client.get_state.return_value.etag = ''
        self.mock_client.get_state.return_value.data = b''
        self.mock_async_client.save_state = mock.AsyncMock()

    async def test_async_client_is_created_lazily_and_reused(self):
        self.mock_async_client.get_state.return_value.data = None

        cp = DaprCheckpointer(self.store, self.prefix)
        self.mock_async_client_cls.assert_not_called()

        await cp.aget_tuple(self.config)
        await cp.aget_tuple(self.config)

        self.mock_async_client_cls.assert_called_once_with()

    def test_async_client_is_not_shared_between_event_loops(self):
        self.mock_async_client.get_state.return_value.data = None
        self.mock_async_client.close = mock.AsyncMock()
        cp = DaprCheckpointer(self.store, self.prefix)

        asyncio.run(cp.aget_tuple(self.config))
        with self.assertRaisesRegex(RuntimeError, 'aclose'):
            asyncio.run(cp.aget_tuple(self.config))

        asyncio.run(cp.aclose())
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
        self.mock_async_client.get_state.side_effect = [
            mock.Mock(data=b'checkpoint:t1::cp1'),
            mock.Mock(data=json.dumps(wrapper)),
            mock.Mock(data=b''),
        ]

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
            mock.Mock(data=b''),
        ]

        cp = DaprCheckpointer(self.store, self.prefix)
        await cp.aget_tuple(self.config)

        keys = [call.kwargs['key'] for call in self.mock_async_client.get_state.await_args_list]
        assert keys == [
            'checkpoint_latest:t1:__empty__',
            'checkpoint:t1::cp1',
            'checkpoint_writes:t1:__empty__:cp1',
        ]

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
        saved = json.loads(first_call.kwargs['value'])['task1:0']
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


class EtagMismatch(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.ABORTED


class DaprCheckpointerRoundTripTest(unittest.IsolatedAsyncioTestCase):
    """Every read here decodes what the checkpointer itself wrote to an in-memory state store.

    The store checks etags as a Dapr state store does for first-write saves.
    """

    def setUp(self):
        self.state: dict = {}
        self.versions: dict = {}
        self.fail_on = None
        self.conflicts = 0
        self.read_delay = 0.0
        self.config = {'configurable': {'thread_id': 't1'}}
        store_lock = threading.Lock()

        def get_state(store_name, key, **kwargs):
            with store_lock:
                data = self.state.get(key, b'')
                etag = str(self.versions.get(key, ''))
            time.sleep(self.read_delay)
            return mock.Mock(data=data, etag=etag)

        def save_state(store_name, key, value, etag=None, options=None, **kwargs):
            if self.fail_on and key.startswith(self.fail_on):
                raise OSError('state store unavailable')
            with store_lock:
                if options is not None and etag != (
                    str(self.versions[key]) if key in self.versions else None
                ):
                    self.conflicts += 1
                    raise EtagMismatch()
                self.state[key] = value.encode() if isinstance(value, str) else value
                self.versions[key] = self.versions.get(key, 0) + 1

        async def aget_state(store_name, key, **kwargs):
            response = get_state(store_name, key)
            await asyncio.sleep(0)  # let other writers in between the read and the save
            return response

        async def asave_state(**kwargs):
            try:
                save_state(**kwargs)
            except EtagMismatch as error:
                raise DaprInternalError('possible etag mismatch') from error

        sync_patcher = mock.patch('dapr.ext.langgraph.dapr_checkpointer.DaprClient')
        async_patcher = mock.patch('dapr.ext.langgraph.dapr_checkpointer.DaprClientAsync')
        client = sync_patcher.start().return_value
        self.async_client_cls = async_patcher.start()
        async_client = self.async_client_cls.return_value
        self.addCleanup(sync_patcher.stop)
        self.addCleanup(async_patcher.stop)
        client.get_state.side_effect = get_state
        client.save_state.side_effect = save_state
        async_client.get_state = mock.AsyncMock(side_effect=aget_state)
        async_client.save_state = mock.AsyncMock(side_effect=asave_state)
        self.async_client = async_client

        self.cp = DaprCheckpointer('statestore', 'lg')

    def checkpoint(self, **channel_values):
        return Checkpoint(
            v=1,
            id=str(uuid6(clock_seq=-2)),
            ts=datetime.now().isoformat(),
            channel_values=channel_values,
            channel_versions={'a': 1},
            versions_seen={},
        )

    def echo_graph(self):
        def respond(state: MessagesState):
            return {'messages': [AIMessage(content='hello')]}

        builder = StateGraph(MessagesState)
        builder.add_node('respond', respond)
        builder.add_edge(START, 'respond')
        return builder.compile(checkpointer=self.cp)

    async def test_second_ainvoke_and_astream_continue_the_conversation(self):
        graph = self.echo_graph()

        await graph.ainvoke({'messages': [HumanMessage(content='one')]}, self.config)
        await graph.ainvoke({'messages': [HumanMessage(content='two')]}, self.config)
        async for _ in graph.astream({'messages': [HumanMessage(content='three')]}, self.config):
            pass

        state = await graph.aget_state(self.config)
        assert [m.content for m in state.values['messages']] == [
            'one',
            'hello',
            'two',
            'hello',
            'three',
            'hello',
        ]

    def test_second_invoke_continues_the_conversation(self):
        graph = self.echo_graph()

        graph.invoke({'messages': [HumanMessage(content='one')]}, self.config)
        result = graph.invoke({'messages': [HumanMessage(content='two')]}, self.config)

        assert [m.content for m in result['messages']] == ['one', 'hello', 'two', 'hello']
        assert len(graph.get_state(self.config).values['messages']) == 4

    async def test_listed_checkpoints_carry_their_pending_writes(self):
        metadata = {'source': 'loop', 'step': 0, 'parents': {}}
        saved = await self.cp.aput(self.config, self.checkpoint(), metadata, {})
        await self.cp.aput_writes(saved, [('a', 1)], task_id='task1')
        self.register(saved)

        listed = [item async for item in self.cp.alist(self.config)]

        assert listed[0].pending_writes == [('task1', 'a', 1)]
        assert self.cp.list(self.config)[0].pending_writes == [('task1', 'a', 1)]

    async def test_a_failed_run_resumes_without_repeating_the_finished_node(self):
        runs = []
        broken = [True]

        def first(state: MessagesState):
            runs.append('first')
            return {'messages': [AIMessage(content='first')]}

        def second(state: MessagesState):
            if broken.pop() if broken else False:
                raise ValueError('boom')
            return {'messages': [AIMessage(content='second')]}

        builder = StateGraph(MessagesState)
        builder.add_node('first', first)
        builder.add_node('second', second)
        builder.add_edge(START, 'first')
        builder.add_edge(START, 'second')
        graph = builder.compile(checkpointer=self.cp)

        with self.assertRaises(ValueError):
            await graph.ainvoke({'messages': [HumanMessage(content='hi')]}, self.config)
        result = await graph.ainvoke(None, self.config)

        assert runs == ['first']
        assert sorted(m.content for m in result['messages']) == ['first', 'hi', 'second']

    async def test_aget_tuple_loads_the_requested_checkpoint(self):
        first, second = self.checkpoint(a=1), self.checkpoint(a=2)
        first_config = await self.cp.aput(self.config, first, {'step': 1}, {})
        await self.cp.aput(first_config, second, {'step': 2}, {})

        assert (await self.cp.aget_tuple(first_config)).checkpoint['channel_values'] == {'a': 1}
        latest = await self.cp.aget_tuple(self.config)
        assert latest.checkpoint['channel_values'] == {'a': 2}
        assert latest.config['configurable']['checkpoint_id'] == second['id']
        assert latest.parent_config == first_config

    async def test_every_write_is_kept(self):
        config = await self.cp.aput(self.config, self.checkpoint(), {'step': 1}, {})

        await self.cp.aput_writes(config, [('a', 99), ('b', b'raw')], task_id='task1')
        await self.cp.aput_writes(config, [('a', 'other')], task_id='task2')
        await self.cp.aput_writes(config, [('a', 'retried')], task_id='task1')

        assert (await self.cp.aget_tuple(self.config)).pending_writes == [
            ('task1', 'a', 99),
            ('task1', 'b', b'raw'),
            ('task2', 'a', 'other'),
        ]

    async def test_pending_writes_come_back_in_task_path_order(self):
        config = await self.cp.aput(self.config, self.checkpoint(), {'step': 1}, {})

        await self.cp.aput_writes(config, [('ch', 'b')], 'task-0', '~pull, 02')
        await self.cp.aput_writes(config, [('ch', 'a1'), ('ch', 'a2')], 'task-f', '~pull, 01')
        await self.cp.aput_writes(config, [('ch', 'input')], 'task-8')

        expected = ['input', 'a1', 'a2', 'b']
        assert [w[2] for w in (await self.cp.aget_tuple(self.config)).pending_writes] == expected
        assert [w[2] for w in self.cp.get_tuple(self.config).pending_writes] == expected

    async def test_alist_applies_filter_before_and_limit(self):
        config = self.config
        configs = []
        for step in range(3):
            config = await self.cp.aput(config, self.checkpoint(), {'step': step}, {})
            configs.append(config)
        self.register(*reversed(configs))

        async def steps(**kwargs):
            return [t.metadata['step'] async for t in self.cp.alist(self.config, **kwargs)]

        assert await steps() == [2, 1, 0]
        assert await steps(limit=1) == [2]
        assert await steps(before=configs[1]) == [0]
        assert await steps(filter={'step': 1}) == [1]
        assert [t.metadata['step'] for t in self.cp.list(self.config, limit=2)] == [2, 1]

    async def test_a_failed_save_keeps_the_previous_checkpoint_and_a_retry_repairs_it(self):
        config = await self.cp.aput(self.config, self.checkpoint(a=1), {'step': 1}, {})
        second = self.checkpoint(a=2)

        self.fail_on = 'checkpoint_latest'
        with self.assertRaises(OSError):
            await self.cp.aput(config, second, {'step': 2}, {})
        assert (await self.cp.aget_tuple(self.config)).metadata['step'] == 1

        self.fail_on = None
        await self.cp.aput(config, second, {'step': 2}, {})
        assert (await self.cp.aget_tuple(self.config)).metadata['step'] == 2
        assert (await self.cp.aget_tuple(config)).metadata['step'] == 1

    async def saved_config(self, config=None):
        return await self.cp.aput(config or self.config, self.checkpoint(), {'step': 1}, {})

    def register(self, *configs):
        """Lists checkpoints in the registry, which only older versions of `put` wrote to."""
        configurable = [config['configurable'] for config in configs]
        self.state['dapr_checkpoint_registry'] = json.dumps(
            [
                f'checkpoint:{c["thread_id"]}:{c.get("checkpoint_ns", "")}:{c["checkpoint_id"]}'
                for c in configurable
            ]
        ).encode()

    async def test_one_instance_serializes_its_own_async_writers(self):
        config = await self.saved_config()

        await asyncio.gather(
            *(self.cp.aput_writes(config, [('a', i)], task_id=f'task{i}') for i in range(30))
        )

        assert len((await self.cp.aget_tuple(config)).pending_writes) == 30
        assert self.conflicts == 0

    async def test_one_instance_serializes_its_own_threads(self):
        config = await self.saved_config()
        self.read_delay = 0.002

        threads = [
            threading.Thread(target=self.cp.put_writes, args=(config, [('a', i)], f'task{i}'))
            for i in range(10)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert len(self.cp.get_tuple(config).pending_writes) == 10
        assert self.conflicts == 0

    async def test_writers_in_two_processes_do_not_overwrite_each_other(self):
        other = DaprCheckpointer('statestore', 'lg')
        config = await self.saved_config()

        await asyncio.gather(
            *(
                cp.aput_writes(config, [('a', i)], task_id=f'{name}{i}')
                for i in range(5)
                for name, cp in (('one', self.cp), ('two', other))
            ),
            *(cp.aput(self.config, self.checkpoint(), {'step': 2}, {}) for cp in (self.cp, other)),
        )

        assert len((await self.cp.aget_tuple(config)).pending_writes) == 10
        assert self.conflicts > 0

    async def test_a_store_that_keeps_rejecting_the_etag_raises(self):
        config = await self.saved_config()
        self.async_client.save_state.side_effect = DaprInternalError('mismatch')
        self.async_client.save_state.side_effect.__cause__ = EtagMismatch()

        with mock.patch.object(self.cp, '_backoff', return_value=0):
            with self.assertRaises(DaprInternalError):
                await self.cp.aput_writes(config, [('a', 1)], task_id='task1')

        assert self.async_client.save_state.await_count > 1

    async def test_other_errors_are_not_retried(self):
        config = await self.saved_config()
        self.async_client.save_state.reset_mock()
        self.fail_on = 'checkpoint_writes'

        with self.assertRaises(OSError):
            await self.cp.aput_writes(config, [('a', 1)], task_id='task1')

        assert self.async_client.save_state.await_count == 1

    async def test_cancelled_save_keeps_the_previous_checkpoint(self):
        config = await self.saved_config()
        save = self.async_client.save_state.side_effect

        async def cancel_at_pointer(**kwargs):
            if kwargs['key'].startswith('checkpoint_latest'):
                raise asyncio.CancelledError
            await save(**kwargs)

        self.async_client.save_state.side_effect = cancel_at_pointer
        with self.assertRaises(asyncio.CancelledError):
            await self.saved_config(config)

        latest = await self.cp.aget_tuple(self.config)
        assert latest.config == config

    async def test_registry_entries_of_other_threads_are_not_listed(self):
        other = await self.saved_config({'configurable': {'thread_id': 'other'}})
        mine = await self.saved_config()
        other_id = other['configurable']['checkpoint_id']
        self.register(mine)
        registry = json.loads(self.state['dapr_checkpoint_registry'])
        self.state['dapr_checkpoint_registry'] = json.dumps(
            [*registry, f'checkpoint:other::{other_id}', 'lg:other']
        ).encode()

        assert [t.config async for t in self.cp.alist(self.config)] == [mine]
        assert [t async for t in self.cp.alist(None)] == []

    async def test_registry_entries_of_a_subgraph_namespace_are_not_listed(self):
        nested = await self.saved_config(
            {'configurable': {'thread_id': 't1', 'checkpoint_ns': 'child:1'}}
        )
        mine = await self.saved_config()
        root_of_nested = {'configurable': {'thread_id': 't1', 'checkpoint_ns': 'child'}}
        key = f'checkpoint:t1:child:1:{nested["configurable"]["checkpoint_id"]}'
        self.register(mine)
        registry = json.loads(self.state['dapr_checkpoint_registry'])
        self.state['dapr_checkpoint_registry'] = json.dumps([*registry, key]).encode()

        assert [t async for t in self.cp.alist(root_of_nested)] == []
        assert [t.config async for t in self.cp.alist(self.config)] == [mine]

    async def test_thread_ids_with_colons_do_not_share_keys(self):
        first = await self.saved_config(
            {'configurable': {'thread_id': 'a', 'checkpoint_ns': 'b:c'}}
        )

        clashing = {'configurable': {'thread_id': 'a:b', 'checkpoint_ns': 'c'}}
        assert await self.cp.aget_tuple(clashing) is None
        assert self.cp.get_tuple(clashing) is None

        second = await self.saved_config(clashing)
        first_id = first['configurable']['checkpoint_id']
        second_id = second['configurable']['checkpoint_id']
        first_config = {'configurable': {'thread_id': 'a', 'checkpoint_ns': 'b:c'}}
        assert (await self.cp.aget_tuple(first_config)).config['configurable']['checkpoint_id'] == (
            first_id
        )
        assert self.cp.get_tuple(clashing).config['configurable']['checkpoint_id'] == second_id

    async def test_checkpoints_saved_under_a_raw_thread_id_are_still_read(self):
        saved = await self.saved_config()
        checkpoint_id = saved['configurable']['checkpoint_id']
        old = {'configurable': {'thread_id': 'a:b', 'checkpoint_ns': 'c'}}
        # Earlier versions stored such a thread under its raw id.
        raw_key = f'checkpoint:a:b:c:{checkpoint_id}'
        stored = self.cp._load_stored(self.state[f'checkpoint:t1::{checkpoint_id}'])
        stored.update(thread_id='a:b', checkpoint_ns='c')
        self.state[raw_key] = self.cp.serde.dumps_typed(stored)[1]
        self.state['checkpoint_latest:a:b:c'] = raw_key.encode()
        by_id = {'configurable': {**old['configurable'], 'checkpoint_id': checkpoint_id}}

        for config in (old, by_id):
            assert (await self.cp.aget_tuple(config)).metadata['step'] == 1
            assert self.cp.get_tuple(config).metadata['step'] == 1

    async def test_a_checkpoint_saved_for_another_thread_under_the_same_key_is_not_returned(self):
        saved = await self.saved_config()
        checkpoint_id = saved['configurable']['checkpoint_id']
        # Earlier versions saved thread "a:b" with namespace "c" under the key that thread "a"
        # with namespace "b:c" uses now.
        stored = self.cp._load_stored(self.state[f'checkpoint:t1::{checkpoint_id}'])
        stored.update(thread_id='a:b', checkpoint_ns='c')
        key = f'checkpoint:a:b:c:{checkpoint_id}'
        self.state[key] = self.cp.serde.dumps_typed(stored)[1]
        self.state['checkpoint_latest:a:b:c'] = key.encode()
        new = {'configurable': {'thread_id': 'a', 'checkpoint_ns': 'b:c'}}
        by_id = {'configurable': {**new['configurable'], 'checkpoint_id': checkpoint_id}}

        for config in (new, by_id):
            assert await self.cp.aget_tuple(config) is None
            assert self.cp.get_tuple(config) is None

    async def test_aclose_during_an_async_read_does_not_open_a_second_client(self):
        config = await self.saved_config()
        self.async_client.close = mock.AsyncMock()

        read = asyncio.create_task(self.cp.aget_tuple(self.config))
        await asyncio.sleep(0)
        await self.cp.aclose()
        checkpoint_tuple = await read

        assert checkpoint_tuple.config == config
        self.async_client.close.assert_awaited_once()
        # The read kept the client it started with, it did not open a new one after the close.
        assert self.async_client_cls.call_count == 1

    async def test_aclose_during_an_async_write_keeps_its_lock(self):
        config = await self.saved_config()
        self.async_client.close = mock.AsyncMock()

        write = asyncio.create_task(self.cp.aput_writes(config, [('a', 1)], task_id='task1'))
        await asyncio.sleep(0)
        await self.cp.aclose()
        await write

        assert self.async_client_cls.call_count == 1
        await self.cp.aclose()
        assert len(self.cp.get_tuple(config).pending_writes) == 1


if __name__ == '__main__':
    unittest.main()
