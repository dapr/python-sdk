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
import base64
import json
import logging
import random
import threading
import time
from typing import (
    Any,
    AsyncIterator,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    Tuple,
    Union,
    cast,
)

from grpc import RpcError, StatusCode  # type: ignore[attr-defined]
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
)
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from ulid import ULID

from dapr.aio.clients import DaprClient as DaprClientAsync
from dapr.clients import DaprClient
from dapr.clients.grpc._state import Concurrency, StateOptions

logger = logging.getLogger(__name__)

_StateEntry = Tuple[str, Union[str, bytes]]
# With first-write, a save carrying a stale etag, or none for a key that exists, is rejected.
_FIRST_WRITE = StateOptions(concurrency=Concurrency.first_write)
_UPDATE_ATTEMPTS = 20


class DaprCheckpointer(BaseCheckpointSaver[Checkpoint]):
    """
    Dapr-backed LangGraph Checkpointer that persists checkpoints to a Dapr state store.
    Compatible with LangGraph >= 0.3.6 and LangChain Core >= 1.0.0.

    The state operations of one call are separate requests, not a transaction. They are ordered
    so that a failure leaves the previous checkpoint readable, and repeating the call repairs it.
    The pending writes are updated by read-modify-write, guarded by the state store's etags so
    that writers in other processes are not overwritten. This protection needs a state store that
    supports etags: `put_writes` and `aput_writes` always save with the etag and first-write
    concurrency, and a store that rejects them raises its error, which is not retried. This has
    been tested with SQLite and Redis only.
    """

    REGISTRY_KEY = 'dapr_checkpoint_registry'

    def __init__(self, store_name: str, key_prefix: str):
        self.store_name = store_name
        self.key_prefix = key_prefix
        self.serde = JsonPlusSerializer()
        self.client = DaprClient()
        self._async_client: Optional[DaprClientAsync] = None
        self._async_client_loop: Optional[asyncio.AbstractEventLoop] = None
        self._async_lock: Optional[asyncio.Lock] = None
        self._lock = threading.Lock()
        self._key_cache: Dict[str, str] = {}

    # helper: construct Dapr key for a thread
    def _get_key(self, config: RunnableConfig) -> str:
        thread_id = None

        if isinstance(config, dict):
            thread_id = config.get('configurable', {}).get('thread_id')

            if not thread_id:
                thread_id = config.get('thread_id')

        if not thread_id:
            thread_id = 'default'

        return f'{self.key_prefix}:{thread_id}'

    def _get_async_client(self) -> Tuple[DaprClientAsync, asyncio.Lock]:
        """Returns the async Dapr client and its lock, creating them on first use.

        Callers keep both in locals for the rest of the call, so that a concurrent `aclose` cannot
        take them away in the middle of it.

        It is created lazily so that its gRPC channel is bound to the event loop that makes the
        first async call, rather than to whichever loop (if any) exists in `__init__`. The
        checkpointer stays bound to that loop until `aclose` is called.

        Raises:
            RuntimeError: if the client belongs to another event loop. Replacing it here would
                leak its gRPC channel.
        """
        loop = asyncio.get_running_loop()
        if self._async_client is None:
            self._async_client = DaprClientAsync()
            self._async_client_loop = loop
            self._async_lock = asyncio.Lock()
        elif self._async_client_loop is not loop:
            raise RuntimeError(
                'DaprCheckpointer is bound to the event loop that first used its async client. '
                'Call `await aclose()` before using it from another event loop.'
            )
        return self._async_client, cast(asyncio.Lock, self._async_lock)

    async def aclose(self) -> None:
        """Closes the async Dapr client, if one was created.

        Call it before the event loop that used the async methods ends, and not while other async
        calls on this checkpointer are still running: they would fail on the closed client.
        Calls made after it open a new client.
        """
        client, self._async_client, self._async_client_loop = self._async_client, None, None
        self._async_lock = None
        if client is not None:
            await client.close()

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        next_config, entries = self._prepare_put(config, checkpoint, metadata)
        for key, value in entries:
            self.client.save_state(store_name=self.store_name, key=key, value=value)

        return next_config

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        """Async counterpart of `put`, using the async Dapr client."""
        next_config, entries = self._prepare_put(config, checkpoint, metadata)
        client, _ = self._get_async_client()
        for key, value in entries:
            await client.save_state(store_name=self.store_name, key=key, value=value)

        return next_config

    def _prepare_put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
    ) -> Tuple[RunnableConfig, List[_StateEntry]]:
        """Builds the next config and the ordered state entries that `put` / `aput` save."""
        thread_id = config['configurable']['thread_id']
        checkpoint_ns = config['configurable'].get('checkpoint_ns', '')
        config_checkpoint_id = config['configurable'].get('checkpoint_id', '')
        thread_ts = config['configurable'].get('thread_ts', '')

        checkpoint_id = config_checkpoint_id or thread_ts or checkpoint.get('id', '')

        parent_checkpoint_id = None
        if (
            checkpoint.get('id')
            and config_checkpoint_id
            and checkpoint.get('id') != config_checkpoint_id
        ):
            parent_checkpoint_id = config_checkpoint_id
            checkpoint_id = checkpoint['id']

        storage_safe_thread_id = self._safe_id(thread_id)
        storage_safe_checkpoint_ns = self._safe_ns(checkpoint_ns)
        storage_safe_checkpoint_id = self._safe_id(checkpoint_id)

        copy = checkpoint.copy()
        next_config = {
            'configurable': {
                'thread_id': thread_id,
                'checkpoint_ns': checkpoint_ns,
                'checkpoint_id': checkpoint_id,
            }
        }

        checkpoint_ts = None
        if checkpoint_id:
            try:
                ulid_obj = ULID.from_str(checkpoint_id)
                checkpoint_ts = ulid_obj.timestamp
            except Exception:
                checkpoint_ts = time.time() * 1000

        checkpoint_data = {
            'thread_id': storage_safe_thread_id,
            'checkpoint_ns': storage_safe_checkpoint_ns,
            'checkpoint_id': storage_safe_checkpoint_id,
            'parent_checkpoint_id': (
                '00000000-0000-0000-0000-000000000000'
                if (parent_checkpoint_id if parent_checkpoint_id else '') == ''
                else parent_checkpoint_id
            ),
            'checkpoint_ts': checkpoint_ts,
            'checkpoint': self._dump_checkpoint(copy),
            'metadata': self._dump_metadata(metadata),
            'has_writes': False,
        }

        # Guard case where metadata is None
        metadata = metadata or {}

        if all(key in metadata for key in ['source', 'step']):
            checkpoint_data['source'] = metadata['source']
            checkpoint_data['step'] = metadata['step']

        checkpoint_key = self._make_safe_checkpoint_key(
            thread_id=thread_id, checkpoint_ns=checkpoint_ns, checkpoint_id=checkpoint_id
        )

        _, data = self.serde.dumps_typed(checkpoint_data)

        latest_pointer_key = self._latest_pointer_key(next_config)

        return next_config, [(checkpoint_key, data), (latest_pointer_key, checkpoint_key)]

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[Tuple[str, Any]],
        task_id: str,
        task_path: str = '',
    ) -> None:
        """Store intermediate writes linked to a checkpoint."""
        key = self._writes_key(config)
        with self._lock:
            self._update_state(
                key, lambda data: self._merged_writes(data, writes, task_id, task_path)
            )

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[Tuple[str, Any]],
        task_id: str,
        task_path: str = '',
    ) -> None:
        """Async counterpart of `put_writes`, using the async Dapr client."""
        client, lock = self._get_async_client()
        key = self._writes_key(config)
        async with lock:
            await self._aupdate_state(
                client, key, lambda data: self._merged_writes(data, writes, task_id, task_path)
            )

    def _update_state(self, key: str, update: Callable[[Union[str, bytes]], Optional[str]]) -> None:
        """Replaces the value of `key` with `update(value)`, redoing it if another writer won.

        Nothing is saved if `update` returns None.
        """
        for attempt in range(1, _UPDATE_ATTEMPTS + 1):
            resp = self.client.get_state(store_name=self.store_name, key=key)
            value = update(resp.data)
            if value is None:
                return
            try:
                self.client.save_state(
                    store_name=self.store_name,
                    key=key,
                    value=value,
                    etag=resp.etag or None,
                    options=_FIRST_WRITE,
                )
                return
            except Exception as error:
                if attempt == _UPDATE_ATTEMPTS or not self._is_etag_conflict(error):
                    raise
            time.sleep(self._backoff(attempt))

    async def _aupdate_state(
        self,
        client: DaprClientAsync,
        key: str,
        update: Callable[[Union[str, bytes]], Optional[str]],
    ) -> None:
        """Async counterpart of `_update_state`."""
        for attempt in range(1, _UPDATE_ATTEMPTS + 1):
            resp = await client.get_state(store_name=self.store_name, key=key)
            value = update(resp.data)
            if value is None:
                return
            try:
                await client.save_state(
                    store_name=self.store_name,
                    key=key,
                    value=value,
                    etag=resp.etag or None,
                    options=_FIRST_WRITE,
                )
                return
            except Exception as error:
                if attempt == _UPDATE_ATTEMPTS or not self._is_etag_conflict(error):
                    raise
            await asyncio.sleep(self._backoff(attempt))

    def _is_etag_conflict(self, error: BaseException) -> bool:
        # The sync client raises the gRPC error, the async client wraps it in DaprInternalError.
        cause = error if isinstance(error, RpcError) else error.__cause__
        return isinstance(cause, RpcError) and cause.code() == StatusCode.ABORTED

    def _backoff(self, attempt: int) -> float:
        return random.uniform(0, min(0.005 * attempt, 0.05))

    def _merged_writes(
        self,
        data: Union[str, bytes],
        writes: Sequence[Tuple[str, Any]],
        task_id: str,
        task_path: str,
    ) -> str:
        """Adds `writes` to the stored writes of a checkpoint, which are keyed by task and index."""
        stored: Dict[str, Dict[str, Any]] = json.loads(data) if data else {}
        for position, (channel, value) in enumerate(writes):
            idx = WRITES_IDX_MAP.get(channel, position)
            write_key = f'{task_id}:{idx}'
            # As in LangGraph's own savers, only the special (negative index) writes are replaced.
            if idx >= 0 and write_key in stored:
                continue

            type_, blob = self.serde.dumps_typed(value)
            stored[write_key] = {
                'task_id': task_id,
                'task_path': task_path,
                'idx': idx,
                'channel': channel,
                'type': type_,
                'blob': self._encode_blob(blob),
            }

        return json.dumps(stored)

    def _pending_writes(self, data: Union[str, bytes]) -> List[Tuple[str, str, Any]]:
        if not data:
            return []

        # LangGraph applies the writes of a super-step in (task_path, task_id, idx) order, and a
        # saver has to return them in it; the stored order is the order they were saved in.
        writes = sorted(
            json.loads(data).values(),
            key=lambda write: (
                write.get('task_path', ''),
                write['task_id'],
                write.get('idx', 0),
            ),
        )
        return [
            (
                write['task_id'],
                write['channel'],
                self.serde.loads_typed((write['type'], base64.b64decode(write['blob']))),
            )
            for write in writes
        ]

    def list(
        self,
        config: Optional[RunnableConfig],
        *,
        filter: Optional[Dict[str, Any]] = None,
        before: Optional[RunnableConfig] = None,
        limit: Optional[int] = None,
    ) -> List[CheckpointTuple]:
        """Lists the checkpoints of the thread in `config`, newest first.

        Listing across threads is not supported: without a `thread_id`, including when `config`
        is None, the result is empty.
        """
        checkpoints: List[CheckpointTuple] = []
        registry = self.client.get_state(store_name=self.store_name, key=self.REGISTRY_KEY)

        for key, checkpoint_config in self._listed_keys(config, registry.data, before):
            if limit is not None and len(checkpoints) >= limit:
                break
            resp = self.client.get_state(store_name=self.store_name, key=key)
            checkpoint_tuple = self._checkpoint_tuple_from_data(checkpoint_config, resp.data)
            if checkpoint_tuple is not None and self._matches(checkpoint_tuple, filter):
                checkpoints.append(self._with_pending_writes(checkpoint_tuple))

        return checkpoints

    async def alist(
        self,
        config: Optional[RunnableConfig],
        *,
        filter: Optional[Dict[str, Any]] = None,
        before: Optional[RunnableConfig] = None,
        limit: Optional[int] = None,
    ) -> AsyncIterator[CheckpointTuple]:
        """Async counterpart of `list`, using the async Dapr client."""
        client, _ = self._get_async_client()
        registry = await client.get_state(store_name=self.store_name, key=self.REGISTRY_KEY)

        count = 0
        for key, checkpoint_config in self._listed_keys(config, registry.data, before):
            if limit is not None and count >= limit:
                return
            resp = await client.get_state(store_name=self.store_name, key=key)
            checkpoint_tuple = self._checkpoint_tuple_from_data(checkpoint_config, resp.data)
            if checkpoint_tuple is not None and self._matches(checkpoint_tuple, filter):
                count += 1
                yield await self._awith_pending_writes(client, checkpoint_tuple)

    def _listed_keys(
        self,
        config: Optional[RunnableConfig],
        registry: Union[str, bytes, None],
        before: Optional[RunnableConfig],
    ) -> List[Tuple[str, RunnableConfig]]:
        """Returns the state keys to list, each with the config of its checkpoint.

        Only entries of the registry that belong to the same thread and namespace are listed.
        Nothing is listed without a `thread_id`.
        """
        configurable = (config or {}).get('configurable', {})
        thread_id = configurable.get('thread_id')
        if not thread_id:
            return []
        checkpoint_ns = configurable.get('checkpoint_ns', '')
        wanted_id = configurable.get('checkpoint_id')
        before_id = before['configurable'].get('checkpoint_id') if before else None

        candidates: List[Tuple[str, Optional[str]]] = []
        checkpoint_prefix = self._make_safe_checkpoint_key(thread_id, checkpoint_ns, '')
        for key in json.loads(registry) if registry else []:
            if key == self._get_key(config):
                candidates.append((key, None))
            elif key.startswith(checkpoint_prefix) and ':' not in key[len(checkpoint_prefix) :]:
                candidates.append((key, self._checkpoint_id_from_key(key)))

        # The registry keeps the order in which checkpoints were added, listing is newest first.
        candidates.sort(key=lambda candidate: candidate[1] or '', reverse=True)

        keys: List[Tuple[str, RunnableConfig]] = []
        for key, checkpoint_id in candidates:
            if before_id and (checkpoint_id is None or checkpoint_id >= before_id):
                continue
            if wanted_id and checkpoint_id != wanted_id:
                continue
            checkpoint_config = (
                self._checkpoint_config(thread_id, checkpoint_ns, checkpoint_id)
                if checkpoint_id
                else cast(RunnableConfig, config)
            )
            keys.append((key, checkpoint_config))

        return keys

    def _matches(self, checkpoint_tuple: CheckpointTuple, filter: Optional[Dict[str, Any]]) -> bool:
        return all(
            checkpoint_tuple.metadata.get(key) == value for key, value in (filter or {}).items()
        )

    def delete_thread(self, config: RunnableConfig) -> None:
        key = self._get_key(config)

        self.client.delete_state(store_name=self.store_name, key=key)

        reg_resp = self.client.get_state(store_name=self.store_name, key=self.REGISTRY_KEY)
        if not reg_resp.data:
            return

        registry = json.loads(reg_resp.data)

        if key in registry:
            registry.remove(key)
            self.client.save_state(
                store_name=self.store_name,
                key=self.REGISTRY_KEY,
                value=json.dumps(registry),
            )

    def get_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        configurable = config['configurable']
        thread_id = configurable['thread_id']
        checkpoint_ns = configurable.get('checkpoint_ns', '')
        checkpoint_id = configurable.get('checkpoint_id')

        # Versions before the thread id was encoded stored such threads under the raw id.
        has_legacy_keys = self._key_part(thread_id) != thread_id

        if checkpoint_id:
            key = self._make_safe_checkpoint_key(thread_id, checkpoint_ns, checkpoint_id)
            data = self.client.get_state(store_name=self.store_name, key=key).data
            if not data and has_legacy_keys:
                data = self.client.get_state(
                    store_name=self.store_name,
                    key=self._make_safe_checkpoint_key(
                        thread_id, checkpoint_ns, checkpoint_id, legacy=True
                    ),
                ).data
        else:
            pointer = self.client.get_state(
                store_name=self.store_name, key=self._latest_pointer_key(config)
            )
            if not pointer.data and has_legacy_keys:
                pointer = self.client.get_state(
                    store_name=self.store_name,
                    key=self._latest_pointer_key(config, legacy=True),
                )
            if not pointer.data:
                return None
            key = self._decode_pointer(pointer.data)
            data = self.client.get_state(store_name=self.store_name, key=key).data
        checkpoint_config = self._checkpoint_config(
            thread_id, checkpoint_ns, checkpoint_id or self._checkpoint_id_from_key(key)
        )
        checkpoint_tuple = self._checkpoint_tuple_from_data(checkpoint_config, data)
        if checkpoint_tuple is None:
            return None

        return self._with_pending_writes(checkpoint_tuple)

    async def aget_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        """Async counterpart of `get_tuple`, using the async Dapr client."""
        client, _ = self._get_async_client()
        configurable = config['configurable']
        thread_id = configurable['thread_id']
        checkpoint_ns = configurable.get('checkpoint_ns', '')
        checkpoint_id = configurable.get('checkpoint_id')

        has_legacy_keys = self._key_part(thread_id) != thread_id

        if checkpoint_id:
            key = self._make_safe_checkpoint_key(thread_id, checkpoint_ns, checkpoint_id)
            data = (await client.get_state(store_name=self.store_name, key=key)).data
            if not data and has_legacy_keys:
                data = (
                    await client.get_state(
                        store_name=self.store_name,
                        key=self._make_safe_checkpoint_key(
                            thread_id, checkpoint_ns, checkpoint_id, legacy=True
                        ),
                    )
                ).data
        else:
            pointer = await client.get_state(
                store_name=self.store_name, key=self._latest_pointer_key(config)
            )
            if not pointer.data and has_legacy_keys:
                pointer = await client.get_state(
                    store_name=self.store_name,
                    key=self._latest_pointer_key(config, legacy=True),
                )
            if not pointer.data:
                return None
            key = self._decode_pointer(pointer.data)
            data = (await client.get_state(store_name=self.store_name, key=key)).data
        checkpoint_config = self._checkpoint_config(
            thread_id, checkpoint_ns, checkpoint_id or self._checkpoint_id_from_key(key)
        )
        checkpoint_tuple = self._checkpoint_tuple_from_data(checkpoint_config, data)
        if checkpoint_tuple is None:
            return None

        return await self._awith_pending_writes(client, checkpoint_tuple)

    def _names_checkpoint(self, config: Optional[RunnableConfig]) -> bool:
        return bool((config or {}).get('configurable', {}).get('checkpoint_id'))

    def _with_pending_writes(self, checkpoint_tuple: CheckpointTuple) -> CheckpointTuple:
        # Registry entries carry the caller's config, which may name no checkpoint.
        if not self._names_checkpoint(checkpoint_tuple.config):
            return checkpoint_tuple
        key = self._writes_key(checkpoint_tuple.config)
        data = self.client.get_state(store_name=self.store_name, key=key).data
        return checkpoint_tuple._replace(pending_writes=self._pending_writes(data))

    async def _awith_pending_writes(
        self, client: DaprClientAsync, checkpoint_tuple: CheckpointTuple
    ) -> CheckpointTuple:
        if not self._names_checkpoint(checkpoint_tuple.config):
            return checkpoint_tuple
        key = self._writes_key(checkpoint_tuple.config)
        data = (await client.get_state(store_name=self.store_name, key=key)).data
        return checkpoint_tuple._replace(pending_writes=self._pending_writes(data))

    def _latest_pointer_key(self, config: RunnableConfig, legacy: bool = False) -> str:
        """Key of the pointer to the latest checkpoint of a thread and namespace.

        With `legacy`, the thread id is used as it is, as versions before the encoding did.
        """
        thread_id = config['configurable']['thread_id']
        checkpoint_ns = config['configurable'].get('checkpoint_ns', '')

        storage_safe_thread_id = self._safe_id(thread_id)
        if not legacy:
            storage_safe_thread_id = self._key_part(storage_safe_thread_id)
        storage_safe_checkpoint_ns = self._safe_ns(checkpoint_ns)

        return ':'.join(
            [
                'checkpoint_latest',
                storage_safe_thread_id,
                storage_safe_checkpoint_ns,
            ]
        )

    def _writes_key(self, config: RunnableConfig) -> str:
        configurable = config['configurable']
        checkpoint_ns = self._safe_ns(configurable.get('checkpoint_ns', ''))
        checkpoint_id = configurable.get('checkpoint_id', '')
        thread_id = self._key_part(configurable['thread_id'])
        return f'checkpoint_writes:{thread_id}:{checkpoint_ns}:{checkpoint_id}'

    def _key_part(self, value: Any) -> str:
        # Namespaces contain ":", so a thread id must not, or two threads could share a key.
        # Namespaces are left as they are: they come after the thread id, so they cannot move
        # its boundary, and encoding them would change the keys of every subgraph checkpoint.
        return str(value).replace('%', '%25').replace(':', '%3A')

    def _checkpoint_config(
        self, thread_id: str, checkpoint_ns: str, checkpoint_id: str
    ) -> RunnableConfig:
        return {
            'configurable': {
                'thread_id': thread_id,
                'checkpoint_ns': checkpoint_ns,
                'checkpoint_id': checkpoint_id,
            }
        }

    def _checkpoint_id_from_key(self, key: str) -> str:
        return key.rsplit(':', 1)[-1]

    def _decode_pointer(self, pointer: Union[str, bytes]) -> str:
        # The pointer read back from the state store can either be str or bytes
        return pointer.decode() if isinstance(pointer, bytes) else pointer

    def _checkpoint_tuple_from_data(
        self, config: RunnableConfig, data: Union[str, bytes]
    ) -> Optional[CheckpointTuple]:
        """Decodes a stored checkpoint, saved by `put` as msgpack, or as JSON."""
        if not data:
            return None

        stored = self._load_stored(data)

        if not self._stored_for(stored, config):
            return None

        checkpoint = stored.get('checkpoint')
        metadata = stored.get('metadata')
        if isinstance(metadata, bytes):
            metadata = self.serde.loads_typed(('msgpack', metadata))
        if not checkpoint or metadata is None:
            logger.warning(
                'Ignoring state of thread %s that holds no readable checkpoint. Earlier versions '
                'of put_writes could overwrite a checkpoint.',
                (config or {}).get('configurable', {}).get('thread_id'),
            )
            return None

        # `_dump_checkpoint` stores versions as strings and wraps bytes values; undo both.
        checkpoint['channel_versions'] = {
            channel: int(version) if isinstance(version, str) and version.isdigit() else version
            for channel, version in checkpoint.get('channel_versions', {}).items()
        }
        channel_values = checkpoint.get('channel_values', {})
        for channel, value in channel_values.items():
            if isinstance(value, dict) and set(value) == {'__bytes__'}:
                channel_values[channel] = base64.b64decode(value['__bytes__'])

        parent_config = None
        parent_id = stored.get('parent_checkpoint_id')
        if parent_id and parent_id != self._safe_id(''):
            parent_config = self._checkpoint_config(
                config['configurable']['thread_id'],
                config['configurable'].get('checkpoint_ns', ''),
                parent_id,
            )

        return CheckpointTuple(
            config=config,
            checkpoint=checkpoint,
            metadata=metadata,
            parent_config=parent_config,
            pending_writes=[],
        )

    def _load_stored(self, data: Union[str, bytes]) -> dict:
        # A msgpack map never starts with "{", so the first byte tells the formats apart.
        if isinstance(data, str) or data[:1] == b'{':
            return json.loads(data)
        return self.serde.loads_typed(('msgpack', data))

    def _stored_for(self, stored: dict, config: RunnableConfig) -> bool:
        """Tells whether a stored checkpoint was saved for the thread and namespace of `config`.

        Keys written by versions before the thread id was encoded can be the keys of another
        thread, for example thread `a` with namespace `b:c` and thread `a:b` with namespace `c`.
        The stored checkpoint says which of them it belongs to. State that names no thread is
        taken as it is.
        """
        configurable = (config or {}).get('configurable', {})
        thread_id = stored.get('thread_id')
        if thread_id is not None and thread_id != self._safe_id(configurable.get('thread_id', '')):
            return False
        checkpoint_ns = stored.get('checkpoint_ns')
        return checkpoint_ns is None or checkpoint_ns == self._safe_ns(
            configurable.get('checkpoint_ns', '')
        )

    def _safe_id(self, id) -> str:
        return '00000000-0000-0000-0000-000000000000' if id == '' else id

    def _safe_ns(self, ns) -> str:
        return '__empty__' if ns == '' else ns

    def _encode_blob(self, blob: Any) -> str:
        if isinstance(blob, bytes):
            return base64.b64encode(blob).decode()
        return blob

    def _dump_checkpoint(self, checkpoint: Checkpoint) -> dict[str, Any]:
        type_, data = self.serde.dumps_typed(checkpoint)

        if type_ == 'json':
            checkpoint_data = cast(dict, json.loads(data))
        else:
            checkpoint_data = cast(dict, self.serde.loads_typed((type_, data)))

            if 'channel_values' in checkpoint_data:
                for key, value in checkpoint_data['channel_values'].items():
                    if isinstance(value, bytes):
                        checkpoint_data['channel_values'][key] = {
                            '__bytes__': self._encode_blob(value)
                        }

        if 'channel_versions' in checkpoint_data:
            checkpoint_data['channel_versions'] = {
                k: str(v) for k, v in checkpoint_data['channel_versions'].items()
            }

        return {'type': type_, **checkpoint_data, 'pending_sends': []}

    def _dump_metadata(self, metadata: CheckpointMetadata) -> str:
        _, serialized_bytes = self.serde.dumps_typed(metadata)
        return serialized_bytes

    def _make_safe_checkpoint_key(
        self,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: str,
        legacy: bool = False,
    ) -> str:
        """Key of a checkpoint. With `legacy`, the thread id is used as it is."""
        return ':'.join(
            [
                'checkpoint',
                thread_id if legacy else self._key_part(thread_id),
                checkpoint_ns,
                checkpoint_id,
            ]
        )
