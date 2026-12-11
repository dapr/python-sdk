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
import time
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence, Tuple, Union, cast

import msgpack
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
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

_StateEntry = Tuple[str, Union[str, bytes]]


class DaprCheckpointer(BaseCheckpointSaver[Checkpoint]):
    """
    Dapr-backed LangGraph Checkpointer that persists checkpoints to a Dapr state store.
    Compatible with LangGraph >= 0.3.6 and LangChain Core >= 1.0.0.
    """

    REGISTRY_KEY = 'dapr_checkpoint_registry'

    def __init__(self, store_name: str, key_prefix: str):
        self.store_name = store_name
        self.key_prefix = key_prefix
        self.serde = JsonPlusSerializer()
        self.client = DaprClient()
        self._async_client: Optional[DaprClientAsync] = None
        self._async_client_loop: Optional[asyncio.AbstractEventLoop] = None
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

    def _get_async_client(self) -> DaprClientAsync:
        """Returns the async Dapr client, creating it on first use.

        It is created lazily so that its gRPC channel is bound to the event loop that makes the
        first async call, rather than to whichever loop (if any) exists in `__init__`.
        """
        loop = asyncio.get_running_loop()
        if self._async_client is None or self._async_client_loop is not loop:
            # The grpc.aio channel is bound to the loop that made the first call, so a client
            # created on an earlier (possibly closed) loop cannot be reused on this one.
            self._async_client = DaprClientAsync()
            self._async_client_loop = loop
        return self._async_client

    async def aclose(self) -> None:
        """Closes the async Dapr client, if one was created."""
        client, self._async_client, self._async_client_loop = self._async_client, None, None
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
        client = self._get_async_client()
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

        latest_pointer_key = (
            f'checkpoint_latest:{storage_safe_thread_id}:{storage_safe_checkpoint_ns}'
        )

        return next_config, [(checkpoint_key, data), (latest_pointer_key, checkpoint_key)]

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[Tuple[str, Any]],
        task_id: str,
        task_path: str = '',
    ) -> None:
        """Store intermediate writes linked to a checkpoint with integrated key registry."""
        entries = self._prepare_put_writes(config, writes, task_id, task_path)
        for key, value in entries:
            self.client.save_state(store_name=self.store_name, key=key, value=value)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[Tuple[str, Any]],
        task_id: str,
        task_path: str = '',
    ) -> None:
        """Async counterpart of `put_writes`, using the async Dapr client."""
        entries = self._prepare_put_writes(config, writes, task_id, task_path)
        client = self._get_async_client()
        for key, value in entries:
            await client.save_state(store_name=self.store_name, key=key, value=value)

    def _prepare_put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[Tuple[str, Any]],
        task_id: str,
        task_path: str,
    ) -> List[_StateEntry]:
        """Builds the ordered state entries that `put_writes` / `aput_writes` save."""
        thread_id = config['configurable']['thread_id']
        checkpoint_ns = config['configurable'].get('checkpoint_ns', '')
        checkpoint_id = config['configurable'].get('checkpoint_id', '')
        storage_safe_thread_id = (self._safe_id(thread_id),)
        storage_safe_checkpoint_ns = self._safe_ns(checkpoint_ns)

        writes_objects: List[Dict[str, Any]] = []
        for idx, (channel, value) in enumerate(writes):
            type_, blob = self.serde.dumps_typed(value)
            write_obj: Dict[str, Any] = {
                'thread_id': storage_safe_thread_id,
                'checkpoint_ns': storage_safe_checkpoint_ns,
                'checkpoint_id': self._safe_id(checkpoint_id),
                'task_id': task_id,
                'task_path': task_path,
                'idx': WRITES_IDX_MAP.get(channel, idx),
                'channel': channel,
                'type': type_,
                'blob': self._encode_blob(blob),
            }
            writes_objects.append(write_obj)

        entries: List[_StateEntry] = []
        for write_obj in writes_objects:
            idx_value = write_obj['idx']
            assert isinstance(idx_value, int)
            key = self._make_safe_checkpoint_key(
                thread_id=thread_id, checkpoint_ns=checkpoint_ns, checkpoint_id=checkpoint_id
            )

            entries.append((key, json.dumps(write_obj)))

            checkpoint_key = self._make_safe_checkpoint_key(
                thread_id=thread_id, checkpoint_ns=checkpoint_ns, checkpoint_id=checkpoint_id
            )

            latest_pointer_key = (
                f'checkpoint_latest:{storage_safe_thread_id}:{storage_safe_checkpoint_ns}'
            )

            entries.append((latest_pointer_key, checkpoint_key))

        return entries

    def list(self, config: RunnableConfig) -> list[CheckpointTuple]:
        reg_resp = self.client.get_state(store_name=self.store_name, key=self.REGISTRY_KEY)
        if not reg_resp.data:
            return []

        keys = json.loads(reg_resp.data)
        checkpoints: list[CheckpointTuple] = []

        for key in keys:
            cp_resp = self.client.get_state(store_name=self.store_name, key=key)
            checkpoint_tuple = self._listed_checkpoint_tuple(config, cp_resp.data)
            if checkpoint_tuple is not None:
                checkpoints.append(checkpoint_tuple)

        return checkpoints

    async def alist(
        self,
        config: RunnableConfig,
        *,
        filter: Optional[Dict[str, Any]] = None,
        before: Optional[RunnableConfig] = None,
        limit: Optional[int] = None,
    ) -> AsyncIterator[CheckpointTuple]:
        """Async counterpart of `list`, using the async Dapr client.

        `filter`, `before` and `limit` are accepted because LangGraph passes them, but like in
        `list` they are not applied.
        """
        client = self._get_async_client()
        reg_resp = await client.get_state(store_name=self.store_name, key=self.REGISTRY_KEY)
        if not reg_resp.data:
            return

        keys = json.loads(reg_resp.data)
        for key in keys:
            cp_resp = await client.get_state(store_name=self.store_name, key=key)
            checkpoint_tuple = self._listed_checkpoint_tuple(config, cp_resp.data)
            if checkpoint_tuple is not None:
                yield checkpoint_tuple

    def _listed_checkpoint_tuple(
        self, config: RunnableConfig, data: Union[str, bytes]
    ) -> Optional[CheckpointTuple]:
        if not data:
            return None

        wrapper = json.loads(data)
        cp_data = wrapper.get('checkpoint', {})
        metadata = wrapper.get('metadata', {})
        cp = Checkpoint(**cp_data)

        return CheckpointTuple(
            config=config,
            checkpoint=cp,
            parent_config=None,
            metadata=metadata,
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
        key = self._latest_pointer_key(config)

        # First we extract the latest checkpoint key
        checkpoint_key = self.client.get_state(store_name=self.store_name, key=key)
        if not checkpoint_key.data:
            return None

        # To then derive the checkpoint data
        checkpoint_data = self.client.get_state(
            store_name=self.store_name,
            key=self._decode_pointer(checkpoint_key.data),
        )

        return self._checkpoint_tuple_from_data(config, checkpoint_data.data)

    async def aget_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        """Async counterpart of `get_tuple`, using the async Dapr client."""
        client = self._get_async_client()
        key = self._latest_pointer_key(config)

        checkpoint_key = await client.get_state(store_name=self.store_name, key=key)
        if not checkpoint_key.data:
            return None

        checkpoint_data = await client.get_state(
            store_name=self.store_name,
            key=self._decode_pointer(checkpoint_key.data),
        )

        return self._checkpoint_tuple_from_data(config, checkpoint_data.data)

    def _latest_pointer_key(self, config: RunnableConfig) -> str:
        thread_id = config['configurable']['thread_id']
        checkpoint_ns = config['configurable'].get('checkpoint_ns', '')

        storage_safe_thread_id = self._safe_id(thread_id)
        storage_safe_checkpoint_ns = self._safe_ns(checkpoint_ns)

        return ':'.join(
            [
                'checkpoint_latest',
                storage_safe_thread_id,
                storage_safe_checkpoint_ns,
            ]
        )

    def _decode_pointer(self, pointer: Union[str, bytes]) -> str:
        # The pointer read back from the state store can either be str or bytes
        return pointer.decode() if isinstance(pointer, bytes) else pointer

    def _checkpoint_tuple_from_data(
        self, config: RunnableConfig, data: Union[str, bytes]
    ) -> Optional[CheckpointTuple]:
        if not data:
            return None

        if isinstance(data, bytes):
            unpacked = msgpack.unpackb(data)

            checkpoint_values = unpacked[b'checkpoint']
            channel_values = checkpoint_values[b'channel_values']

            decoded_messages = []
            for item in channel_values[b'messages']:
                if isinstance(item, msgpack.ExtType):
                    decoded_messages.append(
                        self._convert_checkpoint_message(
                            self._load_metadata(msgpack.unpackb(item.data))
                        )
                    )
                else:
                    decoded_messages.append(item)

            checkpoint_values[b'channel_values'][b'messages'] = decoded_messages

            mdata = unpacked.get(b'metadata')
            if isinstance(mdata, bytes):
                mdata = self._load_metadata(msgpack.unpackb(mdata))

            metadata = {
                k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
                for k, v in mdata.items()
            }

            checkpoint_obj = Checkpoint(
                **{
                    key.decode() if isinstance(key, bytes) else key: value
                    for key, value in checkpoint_values.items()
                }
            )

            checkpoint = self._decode_bytes(checkpoint_obj)
        elif isinstance(data, str):
            unpacked = json.loads(data)
            checkpoint = unpacked.get('checkpoint', None)
            metadata = unpacked.get('metadata', None)

            if not metadata or not checkpoint:
                return None
        else:
            return None

        return CheckpointTuple(
            config=config,
            checkpoint=checkpoint,
            metadata=metadata,
            parent_config=None,
            pending_writes=[],
        )

    def _safe_id(self, id) -> str:
        return '00000000-0000-0000-0000-000000000000' if id == '' else id

    def _safe_ns(self, ns) -> str:
        return '__empty__' if ns == '' else ns

    def _convert_checkpoint_message(self, msg_item):
        _, _, data_dict, _ = msg_item
        data_dict = self._decode_bytes(data_dict)

        msg_type = data_dict.get('type')

        if msg_type == 'human':
            return HumanMessage(**data_dict)
        elif msg_type == 'ai':
            return AIMessage(**data_dict)
        elif msg_type == 'tool':
            return ToolMessage(**data_dict)
        else:
            raise ValueError(f'Unknown message type: {msg_type}')

    def _decode_bytes(self, obj):
        if isinstance(obj, bytes):
            try:
                s = obj.decode()
                # Convert to int if it's a number, the unpacked channel_version holds \xa1 which unpacks as strings
                # LangGraph needs Ints for '>' comparison
                if s.isdigit():
                    return int(s)
                return s
            except Exception:
                return obj
        if isinstance(obj, dict):
            return {self._decode_bytes(k): self._decode_bytes(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self._decode_bytes(v) for v in obj]
        if isinstance(obj, tuple):
            return tuple(self._decode_bytes(v) for v in obj)
        return obj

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

    def _load_metadata(self, metadata: dict[str, Any]) -> CheckpointMetadata:
        type_str, data_bytes = self.serde.dumps_typed(metadata)
        return self.serde.loads_typed((type_str, data_bytes))

    def _dump_metadata(self, metadata: CheckpointMetadata) -> str:
        _, serialized_bytes = self.serde.dumps_typed(metadata)
        return serialized_bytes

    def _make_safe_checkpoint_key(
        self,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: str,
    ) -> str:
        return ':'.join(
            [
                'checkpoint',
                thread_id,
                checkpoint_ns,
                checkpoint_id,
            ]
        )
