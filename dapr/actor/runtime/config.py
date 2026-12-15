# -*- coding: utf-8 -*-

"""
Copyright 2023 The Dapr Authors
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

from datetime import timedelta
from typing import Any, Dict, FrozenSet, List, Optional, Set


class ActorReentrancyConfig:
    def __init__(self, enabled: bool = False, maxStackDepth: int = 32):
        """Inits :class:`ActorReentrancyConfig` to optionally configure actor
        reentrancy.

        Args:
            enabled (bool): Set to enable or disable reentrancy.
            maxStackDepth (int): Limit for the number of concurrent reentrant requests
                to an actor, further requests are denied.
        """

        self._enabled = enabled
        self._maxStackDepth = maxStackDepth

    @property
    def enabled(self) -> bool:
        """Returns whether reentrancy is enabled."""
        return self._enabled

    @property
    def max_stack_depth(self) -> int:
        """Returns the limit for concurrent reentrant requests to an actor."""
        return self._maxStackDepth

    def as_dict(self) -> Dict[str, Any]:
        """Returns ActorReentrancyConfig as a dict."""
        return {
            'enabled': self._enabled,
            'maxStackDepth': self._maxStackDepth,
        }


class ActorTypeConfig:
    """Per Actor Type Configuration that configures Actor behavior for a specific Actor Type in
    Dapr Runtime.
    """

    def __init__(
        self,
        actor_type: str,
        actor_idle_timeout: Optional[timedelta] = None,
        actor_scan_interval: Optional[timedelta] = None,
        drain_ongoing_call_timeout: Optional[timedelta] = None,
        drain_rebalanced_actors: Optional[bool] = None,
        reentrancy: Optional[ActorReentrancyConfig] = None,
        reminders_storage_partitions: Optional[int] = None,
    ):
        """Inits :class:`ActorTypeConfig` to configure the behavior of a specific actor type
        when dapr runtime starts.

        Args:
            actor_type (str): Actor type.
            actor_idle_timeout (datetime.timedelta): The timeout before deactivating an idle actor.
            actor_scan_interval (datetime.timedelta): The duration which specifies how often to scan
                for actors to deactivate idle actors. Actors that have been idle longer than
                actor_idle_timeout will be deactivated.
            drain_ongoing_call_timeout (datetime.timedelta): The duration which specifies the
                timeout for the current active actor method to finish before actor deactivation.
                If there is no current actor method call, this is ignored.
            drain_rebalanced_actors (bool): If true, Dapr will wait for drain_ongoing_call_timeout
                to allow a current actor call to complete before trying to deactivate an actor.
            reentrancy (ActorReentrancyConfig): Configure the reentrancy behavior for an actor.
                If not provided, reentrancy is diabled.
            reminders_storage_partitions (int): The number of partitions to use for reminders
                storage.
        """
        self._actor_type = actor_type
        self._actor_idle_timeout = actor_idle_timeout
        self._actor_scan_interval = actor_scan_interval
        self._drain_ongoing_call_timeout = drain_ongoing_call_timeout
        self._drain_rebalanced_actors = drain_rebalanced_actors
        self._reentrancy = reentrancy
        self._reminders_storage_partitions = reminders_storage_partitions

    @property
    def actor_type(self) -> str:
        """Returns the actor type this configuration applies to."""
        return self._actor_type

    @property
    def actor_idle_timeout(self) -> Optional[timedelta]:
        """Returns the timeout before deactivating an idle actor."""
        return self._actor_idle_timeout

    @property
    def actor_scan_interval(self) -> Optional[timedelta]:
        """Returns how often to scan for idle actors to deactivate."""
        return self._actor_scan_interval

    @property
    def drain_ongoing_call_timeout(self) -> Optional[timedelta]:
        """Returns the timeout for ongoing calls before actor deactivation."""
        return self._drain_ongoing_call_timeout

    @property
    def drain_rebalanced_actors(self) -> Optional[bool]:
        """Returns whether rebalanced actors are drained."""
        return self._drain_rebalanced_actors

    @property
    def reentrancy(self) -> Optional[ActorReentrancyConfig]:
        """Returns the reentrancy configuration for this actor type."""
        return self._reentrancy

    @property
    def reminders_storage_partitions(self) -> Optional[int]:
        """Returns the number of partitions for reminders storage."""
        return self._reminders_storage_partitions

    def as_dict(self) -> Dict[str, Any]:
        """Returns ActorTypeConfig as a dict."""

        configDict: Dict[str, Any] = dict()
        configDict['entities'] = [self._actor_type]

        if self._actor_idle_timeout is not None:
            configDict.update({'actorIdleTimeout': self._actor_idle_timeout})

        if self._actor_scan_interval is not None:
            configDict.update({'actorScanInterval': self._actor_scan_interval})

        if self._drain_ongoing_call_timeout is not None:
            configDict.update({'drainOngoingCallTimeout': self._drain_ongoing_call_timeout})

        if self._drain_rebalanced_actors is not None:
            configDict.update({'drainRebalancedActors': self._drain_rebalanced_actors})

        if self._reentrancy:
            configDict.update({'reentrancy': self._reentrancy.as_dict()})

        if self._reminders_storage_partitions:
            configDict.update({'remindersStoragePartitions': self._reminders_storage_partitions})

        return configDict


class ActorRuntimeConfig:
    """Actor runtime configuration that configures Actor behavior in
    Dapr Runtime.
    """

    def __init__(
        self,
        actor_idle_timeout: Optional[timedelta] = timedelta(hours=1),
        actor_scan_interval: Optional[timedelta] = timedelta(seconds=30),
        drain_ongoing_call_timeout: Optional[timedelta] = None,
        drain_rebalanced_actors: Optional[bool] = True,
        reentrancy: Optional[ActorReentrancyConfig] = None,
        reminders_storage_partitions: Optional[int] = None,
        actor_type_configs: List[ActorTypeConfig] = [],
        actor_turn_wait_timeout: Optional[timedelta] = None,
    ):
        """Inits :class:`ActorRuntimeConfig` to configure actors when dapr runtime starts.

        Args:
            actor_idle_timeout (datetime.timedelta): The timeout before deactivating an idle actor.
            actor_scan_interval (datetime.timedelta): The duration which specifies how often to scan
                for actors to deactivate idle actors. Actors that have been idle longer than
                actor_idle_timeout will be deactivated.
            drain_ongoing_call_timeout (Optional[datetime.timedelta]): The duration which
                specifies the timeout for the current active actor method to finish before
                actor deactivation. If there is no current actor method call, this is
                ignored. Defaults to None, which omits the field from the configuration
                sent to daprd so the runtime applies its own default. An explicit value
                must be shorter than the daprd placement dissemination timeout, otherwise
                daprd will clamp it.
            drain_rebalanced_actors (bool): If true, Dapr will wait for drain_ongoing_call_timeout
                to allow a current actor call to complete before trying to deactivate an actor.
            reentrancy (ActorReentrancyConfig): Configure the reentrancy behavior for an actor.
                If not provided, reentrancy is diabled.
            reminders_storage_partitions (int): The number of partitions to use for reminders
                storage.
            actor_type_configs (List[ActorTypeConfig]): Configure the behavior of specific
                actor types.
            actor_turn_wait_timeout (Optional[datetime.timedelta]): Maximum time a call
                waits in the per-actor turn queue before failing with
                :class:`DaprInternalError`. Defaults to None (wait indefinitely). Must be
                positive when set. A reasonable starting value is around your daprd actor
                call timeout, since after that the caller has already given up. This is an
                SDK-only setting and is not sent to daprd.

        Raises:
            ValueError: If ``actor_turn_wait_timeout`` is less than or equal to zero.
        """
        if actor_turn_wait_timeout is not None and actor_turn_wait_timeout <= timedelta(0):
            raise ValueError('actor_turn_wait_timeout must be positive')
        self._entities: Set[str] = set()
        self._actor_idle_timeout = actor_idle_timeout
        self._actor_scan_interval = actor_scan_interval
        self._drain_ongoing_call_timeout = drain_ongoing_call_timeout
        self._drain_rebalanced_actors = drain_rebalanced_actors
        self._reentrancy = reentrancy
        self._reminders_storage_partitions = reminders_storage_partitions
        self._entitiesConfig: List[ActorTypeConfig] = actor_type_configs
        self._actor_turn_wait_timeout = actor_turn_wait_timeout

    @property
    def entities(self) -> FrozenSet[str]:
        """Returns a snapshot of the registered actor type names."""
        return frozenset(self._entities)

    @property
    def actor_idle_timeout(self) -> Optional[timedelta]:
        """Returns the default timeout before deactivating an idle actor."""
        return self._actor_idle_timeout

    @property
    def actor_scan_interval(self) -> Optional[timedelta]:
        """Returns how often to scan for idle actors to deactivate."""
        return self._actor_scan_interval

    @property
    def drain_ongoing_call_timeout(self) -> Optional[timedelta]:
        """Returns the timeout for ongoing calls before actor deactivation."""
        return self._drain_ongoing_call_timeout

    @property
    def drain_rebalanced_actors(self) -> Optional[bool]:
        """Returns whether rebalanced actors are drained."""
        return self._drain_rebalanced_actors

    @property
    def reentrancy(self) -> Optional[ActorReentrancyConfig]:
        """Returns the default reentrancy configuration."""
        return self._reentrancy

    @property
    def reminders_storage_partitions(self) -> Optional[int]:
        """Returns the number of partitions for reminders storage."""
        return self._reminders_storage_partitions

    @property
    def actor_type_configs(self) -> List[ActorTypeConfig]:
        """Returns a snapshot of the per-actor-type configurations."""
        return list(self._entitiesConfig)

    @property
    def actor_turn_wait_timeout(self) -> Optional[timedelta]:
        """Returns the maximum time a call waits for its turn on an actor."""
        return self._actor_turn_wait_timeout

    def update_entities(self, entities: List[str]) -> None:
        """Updates actor types in entities property.

        Args:
            entities (List[str]): the list of actor type names
        """
        self._entities.update(entities)

    def update_actor_type_configs(self, actor_type_configs: List[ActorTypeConfig]) -> None:
        """Updates actor type configs.

        Args:
            actor_type_configs (List[ActorTypeConfig]): the list of actor type configs
        """
        self._entitiesConfig = actor_type_configs or []

    def as_dict(self) -> Dict[str, Any]:
        """Returns ActorRuntimeConfig as a dict."""

        entities: Set[str] = self._entities

        configDict: Dict[str, Any] = {
            'actorIdleTimeout': self._actor_idle_timeout,
            'actorScanInterval': self._actor_scan_interval,
            'drainRebalancedActors': self._drain_rebalanced_actors,
        }

        if self._drain_ongoing_call_timeout is not None:
            configDict['drainOngoingCallTimeout'] = self._drain_ongoing_call_timeout

        if self._reentrancy:
            configDict.update({'reentrancy': self._reentrancy.as_dict()})

        if self._reminders_storage_partitions:
            configDict.update({'remindersStoragePartitions': self._reminders_storage_partitions})

        configDict['entitiesConfig'] = []
        for entityConfig in self._entitiesConfig:
            configDict['entitiesConfig'].append(entityConfig.as_dict())
            entities.add(entityConfig._actor_type)

        configDict['entities'] = list(entities)

        return configDict
