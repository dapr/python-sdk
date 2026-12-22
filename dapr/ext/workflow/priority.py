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

"""Workflow priority levels.

A level orders a workflow's work against other waiting work in the Dapr runtime.
It can be set when a workflow is started, and per call on an activity, a child
workflow or a detached workflow. The fairness weight that shares slots between
workflow and activity names is not set here: it comes from the Dapr
Configuration only.
"""

from __future__ import annotations

from enum import Enum

import dapr.ext.workflow._durabletask.internal.protos as pb


class PriorityLevel(Enum):
    """The priority level of a workflow, an activity call or a workflow call.

    Values map 1:1 to the protobuf ``PriorityLevel`` enum. A higher level runs
    before a lower one when work is waiting. ``UNSPECIFIED`` is the same as
    passing no level: the call inherits its level as the runtime decides (an
    activity or child workflow takes the calling workflow's level, a detached or
    newly started workflow takes none).
    """

    UNSPECIFIED = int(pb.PRIORITY_LEVEL_UNSPECIFIED)
    BACKGROUND = int(pb.PRIORITY_LEVEL_BACKGROUND)
    LOW = int(pb.PRIORITY_LEVEL_LOW)
    NORMAL = int(pb.PRIORITY_LEVEL_NORMAL)
    HIGH = int(pb.PRIORITY_LEVEL_HIGH)
    CRITICAL = int(pb.PRIORITY_LEVEL_CRITICAL)


def new_priority(level: PriorityLevel | None) -> pb.Priority | None:
    """Builds the ``Priority`` message for a level, rejecting an unknown one.

    Args:
        level: A ``PriorityLevel``, or the integer value of one.

    Returns:
        The message to send, or ``None`` when ``level`` is ``None`` or
        ``UNSPECIFIED``, so that the field stays unset.

    Raises:
        ValueError: ``level`` is not one of the ``PriorityLevel`` values. The
            runtime would drop such a level on a call as if it were unset, so
            it is refused here before anything is sent.
    """
    if level is None:
        return None
    # Enum lookup goes by equality, so 4.0 or True would otherwise pass as a level.
    if isinstance(level, bool) or not isinstance(level, (PriorityLevel, int)):
        raise ValueError(f'unknown priority level {level!r}')
    try:
        level_known = PriorityLevel(level)
    except ValueError as err:
        raise ValueError(f'unknown priority level {level!r}') from err
    if level_known is PriorityLevel.UNSPECIFIED:
        return None
    return pb.Priority(priorityLevel=level_known.value)
