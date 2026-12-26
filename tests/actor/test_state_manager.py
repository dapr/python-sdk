# -*- coding: utf-8 -*-

"""
Copyright 2021 The Dapr Authors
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
import base64
import json
import unittest
from unittest import mock

from dapr.actor.id import ActorId
from dapr.actor.runtime._type_information import ActorTypeInformation
from dapr.actor.runtime.context import ActorRuntimeContext
from dapr.actor.runtime.state_change import StateChangeKind
from dapr.actor.runtime.state_manager import ActorStateManager, StateMetadata
from dapr.common.reentrancy_context import reentrancy_ctx
from dapr.serializers import DefaultJSONSerializer
from tests.actor.fake_actor_classes import FakeSimpleActor
from tests.actor.fake_client import FakeDaprActorClient
from tests.actor.utils import _async_mock, _run


def _operations(data):
    return [(op['operation'], op['request']['key']) for op in json.loads(data)]


class ActorStateManagerTests(unittest.TestCase):
    def setUp(self):
        # Create mock client
        self._fake_client = FakeDaprActorClient

        self._test_actor_id = ActorId('1')
        self._test_type_info = ActorTypeInformation.create(FakeSimpleActor)
        self._serializer = DefaultJSONSerializer()
        self._runtime_ctx = ActorRuntimeContext(
            self._test_type_info, self._serializer, self._serializer, self._fake_client
        )
        self._fake_actor = FakeSimpleActor(self._runtime_ctx, self._test_actor_id)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(),
    )
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_add_state(self):
        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()

        # Add first 'state1'
        added = _run(state_manager.try_add_state('state1', 'value1'))
        self.assertTrue(added)

        state = state_change_tracker['state1']
        self.assertEqual('value1', state.value)
        self.assertEqual(StateChangeKind.add, state.change_kind)

        # Add 'state1' again
        added = _run(state_manager.try_add_state('state1', 'value1'))
        self.assertFalse(added)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=base64.b64encode(b'"value1"')),
    )
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_add_state_with_existing_state(self):
        state_manager = ActorStateManager(self._fake_actor)

        # Add first 'state1'
        added = _run(state_manager.try_add_state('state1', 'value1'))
        self.assertFalse(added)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_get_state_for_no_state(self):
        state_manager = ActorStateManager(self._fake_actor)
        has_value, val = _run(state_manager.try_get_state('state1'))
        self.assertFalse(has_value)
        self.assertIsNone(val)

        # A fresh manager, because the miss above is now cached in the default tracker.
        get_state_mock = self._fake_client.get_state.mock
        get_state_mock.return_value = ''
        get_state_mock.reset_mock(return_value=False)
        state_manager_empty = ActorStateManager(self._fake_actor)
        has_value, val = _run(state_manager_empty.try_get_state('state1'))
        self.assertFalse(has_value)
        self.assertIsNone(val)
        get_state_mock.assert_called_once()

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    def test_get_state_for_existing_value(self):
        state_manager = ActorStateManager(self._fake_actor)
        has_value, val = _run(state_manager.try_get_state('state1'))
        self.assertTrue(has_value)
        self.assertEqual('value1', val)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    def test_get_state_for_removed_value(self):
        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()
        removed = _run(state_manager.try_remove_state('state1'))
        self.assertTrue(removed)

        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.remove, state.change_kind)

        has_value, val = _run(state_manager.try_get_state('state1'))
        self.assertFalse(has_value)
        self.assertIsNone(val)

    def _run_reentrant(self, state_manager, coro_fn):
        # Runs coro_fn inside a reentrancy-scoped call, then saves its tracker.
        token = reentrancy_ctx.set('reentrancy-id')
        try:
            state_manager.set_state_context('ctx1')
            try:
                _run(coro_fn())
                _run(state_manager.save_state())
            finally:
                state_manager.set_state_context(None)
        finally:
            reentrancy_ctx.reset(token)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_reentrant_update_refreshes_default_tracker(self):
        state_manager = ActorStateManager(self._fake_actor)
        _run(state_manager.try_get_state('state1'))

        self._run_reentrant(state_manager, lambda: state_manager.set_state('state1', 'v2'))

        # The default read is served from the refreshed entry, not the state store.
        calls = self._fake_client.get_state.mock.call_count
        has_value, val = _run(state_manager.try_get_state('state1'))
        self.assertTrue(has_value)
        self.assertEqual('v2', val)
        self.assertEqual(calls, self._fake_client.get_state.mock.call_count)
        state = state_manager._default_state_change_tracker['state1']
        self.assertEqual(StateChangeKind.none, state.change_kind)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_reentrant_ttl_save_evicts_default_tracker(self):
        state_manager = ActorStateManager(self._fake_actor)
        _run(state_manager.try_get_state('state1'))

        self._run_reentrant(state_manager, lambda: state_manager.set_state_ttl('state1', 'v2', 60))

        # A cached copy would outlive the key's expiry in the store.
        self.assertNotIn('state1', state_manager._default_state_change_tracker)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_reentrant_remove_evicts_default_tracker(self):
        state_manager = ActorStateManager(self._fake_actor)
        _run(state_manager.try_get_state('state1'))

        self._run_reentrant(state_manager, lambda: state_manager.remove_state('state1'))

        self.assertNotIn('state1', state_manager._default_state_change_tracker)
        self._fake_client.get_state.mock.return_value = None
        has_value, val = _run(state_manager.try_get_state('state1'))
        self.assertFalse(has_value)
        self.assertIsNone(val)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_reentrant_save_keeps_dirty_default_entry(self):
        state_manager = ActorStateManager(self._fake_actor)
        _run(state_manager.set_state('state1', 'pending'))

        self._run_reentrant(state_manager, lambda: state_manager.set_state('state1', 'v2'))

        state = state_manager._default_state_change_tracker['state1']
        self.assertEqual('pending', state.value)
        self.assertEqual(StateChangeKind.update, state.change_kind)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'[1, 2]'),
    )
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_reentrant_refresh_matches_fresh_read(self):
        state_manager = ActorStateManager(self._fake_actor)
        _run(state_manager.try_get_state('state1'))

        self._run_reentrant(state_manager, lambda: state_manager.set_state('state1', (3, 4)))

        _, refreshed = _run(state_manager.try_get_state('state1'))
        self._fake_client.get_state.mock.return_value = self._serializer.serialize((3, 4))
        _, fresh = _run(ActorStateManager(self._fake_actor).try_get_state('state1'))
        self.assertEqual([3, 4], fresh)
        self.assertEqual(fresh, refreshed)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_reentrant_save_of_none_evicts_default_tracker(self):
        state_manager = ActorStateManager(self._fake_actor)
        _run(state_manager.try_get_state('state1'))

        self._run_reentrant(state_manager, lambda: state_manager.set_state('state1', None))

        self.assertNotIn('state1', state_manager._default_state_change_tracker)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_reentrant_refresh_failure_evicts_default_tracker(self):
        state_manager = ActorStateManager(self._fake_actor)
        _run(state_manager.try_get_state('state1'))
        _run(state_manager.try_get_state('state2'))

        async def set_both():
            await state_manager.set_state('state1', 'v2')
            await state_manager.set_state('state2', 'v2')

        # The save must not raise after the write has committed, and every key is handled.
        with mock.patch.object(
            self._runtime_ctx.state_provider,
            'round_trip_state_value',
            side_effect=ValueError('cannot decode'),
        ):
            with self.assertLogs('dapr.actor.runtime.state_manager', level='WARNING') as logs:
                self._run_reentrant(state_manager, set_both)

        self.assertEqual(2, len(logs.records))
        self.assertIn("'state1'", logs.records[0].getMessage())
        self.assertIsNotNone(logs.records[0].exc_info)
        self.assertNotIn('state1', state_manager._default_state_change_tracker)
        self.assertNotIn('state2', state_manager._default_state_change_tracker)

    def _cache_miss(self, state_manager, state_name='state1'):
        # Reads an absent key so the tracker caches the miss; returns the store read count.
        has_value, _ = _run(state_manager.try_get_state(state_name))
        self.assertFalse(has_value)
        return self._fake_client.get_state.mock.call_count

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_missing_state_is_cached_as_absent(self):
        state_manager = ActorStateManager(self._fake_actor)
        calls = self._cache_miss(state_manager)

        self.assertEqual((False, None), _run(state_manager.try_get_state('state1')))
        with self.assertRaises(KeyError):
            _run(state_manager.get_state('state1'))
        self.assertFalse(_run(state_manager.contains_state('state1')))
        self.assertFalse(state_manager.is_state_marked_for_remove('state1'))
        self.assertEqual([], _run(state_manager.get_state_names()))
        self.assertEqual(calls, self._fake_client.get_state.mock.call_count)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_try_add_state_after_cached_miss(self):
        state_manager = ActorStateManager(self._fake_actor)
        calls = self._cache_miss(state_manager)

        self.assertTrue(_run(state_manager.try_add_state('state1', 'value1')))
        self.assertEqual(calls, self._fake_client.get_state.mock.call_count)
        state = state_manager._default_state_change_tracker['state1']
        self.assertEqual(StateChangeKind.add, state.change_kind)
        self.assertEqual('value1', state.value)
        self.assertEqual((True, 'value1'), _run(state_manager.try_get_state('state1')))

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_set_state_after_cached_miss(self):
        state_manager = ActorStateManager(self._fake_actor)
        self._cache_miss(state_manager, 'state1')
        calls = self._cache_miss(state_manager, 'state2')

        _run(state_manager.set_state('state1', 'value1'))
        _run(state_manager.set_state_ttl('state2', 'value2', 60))
        self.assertEqual(calls, self._fake_client.get_state.mock.call_count)
        tracker = state_manager._default_state_change_tracker
        self.assertEqual(StateChangeKind.add, tracker['state1'].change_kind)
        self.assertEqual('value1', tracker['state1'].value)
        self.assertIsNone(tracker['state1'].ttl_in_seconds)
        self.assertEqual(StateChangeKind.add, tracker['state2'].change_kind)
        self.assertEqual('value2', tracker['state2'].value)
        self.assertEqual(60, tracker['state2'].ttl_in_seconds)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_remove_state_after_cached_miss(self):
        state_manager = ActorStateManager(self._fake_actor)
        calls = self._cache_miss(state_manager)

        self.assertFalse(_run(state_manager.try_remove_state('state1')))
        with self.assertRaises(KeyError):
            _run(state_manager.remove_state('state1'))
        self.assertEqual(calls, self._fake_client.get_state.mock.call_count)
        self.assertFalse(state_manager.is_state_marked_for_remove('state1'))

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_get_or_add_state_after_cached_miss(self):
        state_manager = ActorStateManager(self._fake_actor)
        calls = self._cache_miss(state_manager)

        self.assertEqual('value1', _run(state_manager.get_or_add_state('state1', 'value1')))
        self.assertEqual(calls, self._fake_client.get_state.mock.call_count)
        state = state_manager._default_state_change_tracker['state1']
        self.assertEqual(StateChangeKind.add, state.change_kind)
        self.assertEqual('value1', state.value)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_add_or_update_state_after_cached_miss(self):
        state_manager = ActorStateManager(self._fake_actor)
        calls = self._cache_miss(state_manager)
        update_value = mock.MagicMock(return_value='updated')

        val = _run(state_manager.add_or_update_state('state1', 'value1', update_value))
        self.assertEqual('value1', val)
        update_value.assert_not_called()
        self.assertEqual(calls, self._fake_client.get_state.mock.call_count)
        state = state_manager._default_state_change_tracker['state1']
        self.assertEqual(StateChangeKind.add, state.change_kind)
        self.assertEqual('value1', state.value)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_save_state_skips_cached_miss(self):
        state_manager = ActorStateManager(self._fake_actor)
        self._cache_miss(state_manager, 'state1')
        save = self._fake_client.save_state_transactionally.mock
        save.reset_mock()

        _run(state_manager.save_state())
        save.assert_not_called()

        self._cache_miss(state_manager, 'state2')
        _run(state_manager.set_state('state2', 'value2'))
        _run(state_manager.save_state())
        save.assert_called_once()
        self.assertEqual(
            b'[{"operation":"upsert","request":{"key":"state2","value":"value2"}}]',
            save.call_args.args[2],
        )
        self.assertEqual((False, None), _run(state_manager.try_get_state('state1')))

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_reentrant_write_replaces_cached_miss_in_default_tracker(self):
        state_manager = ActorStateManager(self._fake_actor)
        self._cache_miss(state_manager)

        # A reentrant call reads the absent key in its own tracker, then creates it.
        async def create():
            self.assertFalse(await state_manager.contains_state('state1'))
            await state_manager.set_state('state1', 'value2')

        self._run_reentrant(state_manager, create)

        # The reminder-facing default tracker must not keep reporting the key as absent.
        calls = self._fake_client.get_state.mock.call_count
        self.assertEqual((True, 'value2'), _run(state_manager.try_get_state('state1')))
        self.assertTrue(_run(state_manager.contains_state('state1')))
        self.assertEqual(calls, self._fake_client.get_state.mock.call_count)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_reentrant_remove_evicts_cached_miss_from_default_tracker(self):
        state_manager = ActorStateManager(self._fake_actor)
        self._cache_miss(state_manager)

        # The key is created elsewhere, then removed by a reentrant call.
        self._fake_client.get_state.mock.return_value = b'"value1"'
        self._run_reentrant(state_manager, lambda: state_manager.remove_state('state1'))

        self.assertNotIn('state1', state_manager._default_state_change_tracker)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_nested_reentrant_write_is_seen_by_outer_call(self):
        state_manager = ActorStateManager(self._fake_actor)
        get_state = self._fake_client.get_state.mock
        save = self._fake_client.save_state_transactionally.mock
        save.reset_mock()

        async def inner():
            state_manager.set_state_context('inner')
            await state_manager.set_state('state1', 'from-inner')
            await state_manager.save_state()
            get_state.return_value = b'"from-inner"'

        async def outer():
            state_manager.set_state_context('outer')
            self.assertFalse(await state_manager.contains_state('state1'))
            self.assertEqual((False, None), await state_manager.try_get_state('state1'))
            # A nested reentrant call (A -> B -> A) creates the key in its own tracker.
            await asyncio.create_task(inner())
            self.assertTrue(await state_manager.contains_state('state1'))
            self.assertEqual(
                'from-inner', await state_manager.get_or_add_state('state1', 'default')
            )
            await state_manager.save_state()

        token = reentrancy_ctx.set('reentrancy-id')
        try:
            _run(outer())
        finally:
            state_manager.set_state_context(None)
            reentrancy_ctx.reset(token)

        save.assert_called_once()
        self.assertEqual(
            b'[{"operation":"upsert","request":{"key":"state1","value":"from-inner"}}]',
            save.call_args.args[2],
        )

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_set_state_for_new_state(self):
        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()
        _run(state_manager.set_state('state1', 'value1'))

        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.update, state.change_kind)
        self.assertEqual('value1', state.value)
        self.assertEqual(None, state.ttl_in_seconds)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_set_state_for_existing_state_only_in_mem(self):
        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()
        _run(state_manager.set_state('state1', 'value1'))

        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.update, state.change_kind)
        self.assertEqual('value1', state.value)

        _run(state_manager.set_state('state1', 'value2'))
        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.update, state.change_kind)
        self.assertEqual('value2', state.value)
        self.assertEqual(None, state.ttl_in_seconds)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    def test_set_state_for_existing_state(self):
        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()
        _run(state_manager.set_state('state1', 'value2'))
        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.update, state.change_kind)
        self.assertEqual('value2', state.value)
        self.assertEqual(None, state.ttl_in_seconds)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_set_state_ttl_for_new_state(self):
        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()
        _run(state_manager.set_state_ttl('state1', 'value1', 3600))

        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.update, state.change_kind)
        self.assertEqual('value1', state.value)
        self.assertEqual(3600, state.ttl_in_seconds)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_set_state_ttl_for_existing_state_only_in_mem(self):
        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()
        _run(state_manager.set_state_ttl('state1', 'value1', 3600))

        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.update, state.change_kind)
        self.assertEqual('value1', state.value)
        self.assertEqual(3600, state.ttl_in_seconds)

        _run(state_manager.set_state_ttl('state1', 'value2', 7200))
        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.update, state.change_kind)
        self.assertEqual('value2', state.value)
        self.assertEqual(7200, state.ttl_in_seconds)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    def test_set_state_ttl_for_existing_state(self):
        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()
        _run(state_manager.set_state_ttl('state1', 'value2', 3600))

        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.update, state.change_kind)
        self.assertEqual('value2', state.value)
        self.assertEqual(3600, state.ttl_in_seconds)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_set_state_does_not_read_state_store(self):
        state_manager = ActorStateManager(self._fake_actor)
        get_state = self._fake_client.get_state.mock
        save = self._fake_client.save_state_transactionally.mock
        _run(state_manager.set_state('state1', 'value1'))
        _run(state_manager.set_state_ttl('state2', 'value2', 60))

        self.assertEqual('value1', _run(state_manager.get_state('state1')))
        self.assertTrue(_run(state_manager.contains_state('state2')))
        self.assertFalse(_run(state_manager.try_add_state('state1', 'other')))
        _run(state_manager.save_state())

        get_state.assert_not_called()
        self.assertEqual(
            b'[{"operation":"upsert","request":{"key":"state1","value":"value1"}},'
            b'{"operation":"upsert","request":{"key":"state2","value":"value2",'
            b'"metadata":{"ttlInSeconds":"60"}}}]',
            save.call_args.args[2],
        )

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"stored"'),
    )
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_set_then_remove_in_one_turn_sends_delete(self):
        # The key may already be in the store, so removing it must still send a delete.
        state_manager = ActorStateManager(self._fake_actor)
        save = self._fake_client.save_state_transactionally.mock
        _run(state_manager.set_state('state1', 'value1'))
        _run(state_manager.set_state_ttl('state2', 'value2', 60))

        self.assertTrue(_run(state_manager.try_remove_state('state1')))
        _run(state_manager.remove_state('state2'))
        self.assertFalse(_run(state_manager.contains_state('state1')))
        _run(state_manager.save_state())

        self._fake_client.get_state.mock.assert_not_called()
        self.assertEqual(
            [('delete', 'state1'), ('delete', 'state2')], _operations(save.call_args.args[2])
        )
        self.assertEqual({}, state_manager._default_state_change_tracker)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_add_then_remove_in_one_turn_sends_nothing(self):
        # try_add_state and a cached miss both know the key is absent, so nothing is sent.
        state_manager = ActorStateManager(self._fake_actor)
        save = self._fake_client.save_state_transactionally.mock
        self.assertTrue(_run(state_manager.try_add_state('state1', 'value1')))
        self._cache_miss(state_manager, 'state2')
        _run(state_manager.set_state('state2', 'value2'))

        self.assertTrue(_run(state_manager.try_remove_state('state1')))
        self.assertTrue(_run(state_manager.try_remove_state('state2')))
        _run(state_manager.save_state())

        save.assert_not_called()

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"stored"'),
    )
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_reentrant_set_then_remove_sends_delete_and_evicts_default(self):
        state_manager = ActorStateManager(self._fake_actor)
        save = self._fake_client.save_state_transactionally.mock
        _run(state_manager.try_get_state('state1'))
        calls = self._fake_client.get_state.mock.call_count

        async def set_then_remove():
            await state_manager.set_state('state1', 'value1')
            await state_manager.remove_state('state1')

        self._run_reentrant(state_manager, set_then_remove)

        self.assertEqual(calls, self._fake_client.get_state.mock.call_count)
        self.assertEqual([('delete', 'state1')], _operations(save.call_args.args[2]))
        self.assertNotIn('state1', state_manager._default_state_change_tracker)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"stored"'),
    )
    def test_try_add_and_try_remove_still_check_state_store(self):
        state_manager = ActorStateManager(self._fake_actor)
        get_state = self._fake_client.get_state.mock
        self.assertFalse(_run(state_manager.try_add_state('state1', 'value1')))
        self.assertTrue(_run(state_manager.try_remove_state('state2')))
        self.assertEqual(2, get_state.call_count)

        get_state.return_value = None
        state_manager = ActorStateManager(self._fake_actor)
        self.assertFalse(_run(state_manager.try_remove_state('state1')))
        self.assertTrue(_run(state_manager.try_add_state('state2', 'value2')))
        self.assertEqual(4, get_state.call_count)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_set_state_ttl_lt_0_for_new_state(self):
        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()
        _run(state_manager.set_state_ttl('state1', 'value1', -3600))
        self.assertNotIn('state1', state_change_tracker)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_set_state_ttl_lt_0_for_existing_state_only_in_mem(self):
        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()
        _run(state_manager.set_state_ttl('state1', 'value1', 3600))

        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.update, state.change_kind)
        self.assertEqual('value1', state.value)
        self.assertEqual(3600, state.ttl_in_seconds)

        _run(state_manager.set_state_ttl('state1', 'value2', -3600))
        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.update, state.change_kind)
        self.assertEqual('value1', state.value)
        self.assertEqual(3600, state.ttl_in_seconds)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_remove_state_for_non_existing_state(self):
        state_manager = ActorStateManager(self._fake_actor)
        removed = _run(state_manager.try_remove_state('state1'))
        self.assertFalse(removed)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    def test_remove_state_for_existing_state(self):
        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()
        removed = _run(state_manager.try_remove_state('state1'))
        self.assertTrue(removed)

        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.remove, state.change_kind)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_remove_state_for_existing_state_in_mem(self):
        state_manager = ActorStateManager(self._fake_actor)
        _run(state_manager.set_state('state1', 'value1'))
        removed = _run(state_manager.try_remove_state('state1'))
        self.assertTrue(removed)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_remove_state_twice_for_existing_state_in_mem(self):
        state_manager = ActorStateManager(self._fake_actor)
        _run(state_manager.set_state('state1', 'value1'))
        removed = _run(state_manager.try_remove_state('state1'))
        self.assertTrue(removed)
        removed = _run(state_manager.try_remove_state('state1'))
        self.assertFalse(removed)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_contains_state_for_removed_state(self):
        state_manager = ActorStateManager(self._fake_actor)
        _run(state_manager.set_state('state1', 'value1'))

        exist = _run(state_manager.contains_state('state1'))
        self.assertTrue(exist)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    def test_contains_state_for_existing_state(self):
        state_manager = ActorStateManager(self._fake_actor)
        exist = _run(state_manager.contains_state('state1'))
        self.assertTrue(exist)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    def test_get_or_add_state_for_existing_state(self):
        state_manager = ActorStateManager(self._fake_actor)
        val = _run(state_manager.get_or_add_state('state1', 'value2'))
        self.assertEqual('value1', val)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_get_or_add_state_for_non_existing_state(self):
        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()
        val = _run(state_manager.get_or_add_state('state1', 'value2'))

        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.add, state.change_kind)
        self.assertEqual('value2', val)

        self._fake_client.get_state.mock.assert_called_once_with(
            self._test_type_info._name, self._test_actor_id.id, 'state1'
        )

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    def test_get_or_add_state_for_removed_state(self):
        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()
        _run(state_manager.remove_state('state1'))
        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.remove, state.change_kind)

        val = _run(state_manager.get_or_add_state('state1', 'value2'))
        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.update, state.change_kind)
        self.assertEqual('value2', val)

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_add_or_update_state_for_new_state(self):
        """adds state if state does not exist."""

        def test_update_value(name, value):
            return f'{name}-{value}'

        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()
        val = _run(state_manager.add_or_update_state('state1', 'value1', test_update_value))
        self.assertEqual('value1', val)
        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.add, state.change_kind)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    def test_add_or_update_state_for_state_in_storage(self):
        """updates state value using update_value_factory if state is
        in the storage."""

        def test_update_value(name, value):
            return f'{name}-{value}'

        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()
        val = _run(state_manager.add_or_update_state('state1', 'value1', test_update_value))
        self.assertEqual('state1-value1', val)
        state = state_change_tracker['state1']
        self.assertEqual(StateChangeKind.update, state.change_kind)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    def test_add_or_update_state_for_removed_state(self):
        """add state value if state was removed."""

        def test_update_value(name, value):
            return f'{name}-{value}'

        state_manager = ActorStateManager(self._fake_actor)
        _run(state_manager.remove_state('state1'))

        val = _run(state_manager.add_or_update_state('state1', 'value1', test_update_value))
        self.assertEqual('value1', val)

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value1"'),
    )
    def test_add_or_update_state_for_none_state_key(self):
        """update state value for StateChangeKind.none state"""

        def test_update_value(name, value):
            return f'{name}-{value}'

        state_manager = ActorStateManager(self._fake_actor)
        has_value, val = _run(state_manager.try_get_state('state1'))
        self.assertTrue(has_value)
        self.assertEqual('value1', val)

        val = _run(state_manager.add_or_update_state('state1', 'value1', test_update_value))
        self.assertEqual('state1-value1', val)

    def test_add_or_update_state_without_update_value_factory(self):
        """tries to add or update state without update_value_factory"""
        state_manager = ActorStateManager(self._fake_actor)
        with self.assertRaises(AttributeError):
            _run(state_manager.add_or_update_state('state1', 'value1', None))

    @mock.patch('tests.actor.fake_client.FakeDaprActorClient.get_state', new=_async_mock())
    def test_get_state_names(self):
        state_manager = ActorStateManager(self._fake_actor)
        _run(state_manager.set_state('state1', 'value1'))
        _run(state_manager.set_state('state2', 'value2'))
        _run(state_manager.set_state('state3', 'value3'))
        names = _run(state_manager.get_state_names())
        self.assertEqual(['state1', 'state2', 'state3'], names)
        self._fake_client.get_state.mock.assert_not_called()

    def test_get_state_names_excludes_only_removed(self):
        """States that still exist (add/update/none) must be listed; only a
        state pending removal should be excluded."""
        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()
        state_change_tracker['added'] = StateMetadata('v', StateChangeKind.add)
        state_change_tracker['updated'] = StateMetadata('v', StateChangeKind.update)
        state_change_tracker['unchanged'] = StateMetadata('v', StateChangeKind.none)
        state_change_tracker['removed'] = StateMetadata('v', StateChangeKind.remove)

        names = _run(state_manager.get_state_names())

        self.assertCountEqual(names, ['added', 'updated', 'unchanged'])

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value0"'),
    )
    def test_clear_cache(self):
        state_manager = ActorStateManager(self._fake_actor)
        state_change_tracker = state_manager._get_contextual_state_tracker()
        _run(state_manager.set_state('state1', 'value1'))
        _run(state_manager.set_state('state2', 'value2'))
        _run(state_manager.set_state('state3', 'value3'))
        _run(state_manager.clear_cache())

        self.assertEqual(0, len(state_change_tracker))

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=b'"value3"'),
    )
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_save_state(self):
        state_manager = ActorStateManager(self._fake_actor)
        # set states which are StateChangeKind.add
        _run(state_manager.set_state('state1', 'value1'))
        _run(state_manager.set_state('state2', 'value2'))

        has_value, val = _run(state_manager.try_get_state('state3'))
        self.assertTrue(has_value)
        self.assertEqual('value3', val)
        # set state which is StateChangeKind.remove
        _run(state_manager.remove_state('state4'))
        # set state which is StateChangeKind.update
        _run(state_manager.set_state('state5', 'value5'))
        _run(state_manager.set_state('state5', 'new_value5'))
        # set state with ttl >= 0
        _run(state_manager.set_state_ttl('state6', 'value6', 3600))
        _run(state_manager.set_state_ttl('state7', 'value7', 0))
        # set state with ttl < 0
        _run(state_manager.set_state_ttl('state8', 'value8', -3600))

        expected = b'[{"operation":"upsert","request":{"key":"state1","value":"value1"}},{"operation":"upsert","request":{"key":"state2","value":"value2"}},{"operation":"delete","request":{"key":"state4"}},{"operation":"upsert","request":{"key":"state5","value":"new_value5"}},{"operation":"upsert","request":{"key":"state6","value":"value6","metadata":{"ttlInSeconds":"3600"}}},{"operation":"upsert","request":{"key":"state7","value":"value7","metadata":{"ttlInSeconds":"0"}}}]'  # noqa: E501

        # Save the state
        async def mock_save_state(actor_type, actor_id, data):
            self.assertEqual(expected, data)

        self._fake_client.save_state_transactionally = mock_save_state
        _run(state_manager.save_state())

    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.get_state',
        new=_async_mock(return_value=base64.b64encode(b'"stored"')),
    )
    @mock.patch(
        'tests.actor.fake_client.FakeDaprActorClient.save_state_transactionally', new=_async_mock()
    )
    def test_failed_save_state_can_be_retried(self):
        state_manager = ActorStateManager(self._fake_actor)
        _run(state_manager.set_state('state1', 'value1'))
        _run(state_manager.remove_state('state2'))
        save = self._fake_client.save_state_transactionally.mock
        save.reset_mock()
        save.side_effect = ConnectionError('sidecar is down')

        with self.assertRaises(ConnectionError):
            _run(state_manager.save_state())
        self.assertEqual((False, None), _run(state_manager.try_get_state('state2')))

        save.side_effect = None
        _run(state_manager.save_state())
        self.assertEqual(2, save.call_count)
        self.assertEqual(
            [('upsert', 'state1'), ('delete', 'state2')], _operations(save.call_args.args[2])
        )

        _run(state_manager.save_state())
        self.assertEqual(2, save.call_count)

    def test_failed_save_state_keeps_a_change_made_while_saving(self):
        state_manager = ActorStateManager(self._fake_actor)
        saved = []

        async def save_state(actor_type, actor_id, data):
            saved.append(json.loads(data)[0]['request']['value'])
            if len(saved) == 1:
                await state_manager.set_state('state1', 'newer')
                raise ConnectionError('sidecar is down')

        with mock.patch.object(self._fake_client, 'save_state_transactionally', save_state):
            _run(state_manager.set_state('state1', 'older'))
            with self.assertRaises(ConnectionError):
                _run(state_manager.save_state())
            _run(state_manager.save_state())
        self.assertEqual(['older', 'newer'], saved)


if __name__ == '__main__':
    unittest.main()
