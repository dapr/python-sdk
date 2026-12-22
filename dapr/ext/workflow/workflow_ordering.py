# -*- coding: utf-8 -*-
# Copyright 2026 The Dapr Authors
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Ordering of new workflows: workflows of an app that share a key run one at a time."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

import dapr.ext.workflow._durabletask.internal.protos as pb


class OrderingFailurePolicy(Enum):
    """What a workflow does when the workflow before it under its key ran and did not complete.

    CONTINUE runs anyway. BLOCK stays pending, holding up the key, until the failed
    workflow is started again under its instance ID and completes, or is purged.
    CANCEL completes as terminated without running. A workflow that never ran, such
    as one this policy cancelled, is skipped: the workflow after it applies its own
    policy to the same failure.
    """

    CONTINUE = pb.ORDERING_FAILURE_POLICY_CONTINUE
    BLOCK = pb.ORDERING_FAILURE_POLICY_BLOCK
    CANCEL = pb.ORDERING_FAILURE_POLICY_CANCEL


@dataclass(frozen=True)
class WorkflowOrdering:
    """Queues a new workflow behind the other workflows of its app started with the same key.

    The workflow stays pending and runs only once each workflow started before it under
    the key has finished.

    Attributes:
        key: Names the queue: letters, digits, '-' and '_', at most 64 of them.
        on_predecessor_failure: What the workflow does when the workflow before it under
            the key did not complete successfully.
    """

    key: str
    on_predecessor_failure: OrderingFailurePolicy = OrderingFailurePolicy.CONTINUE

    def to_proto(self) -> pb.WorkflowOrdering:
        """Returns the ordering as sent on the start request."""
        return pb.WorkflowOrdering(
            key=self.key, onPredecessorFailure=self.on_predecessor_failure.value
        )
