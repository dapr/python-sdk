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

try:
    from dapr.ext.adk.dapr_session_service import DaprSessionService
except ImportError as exc:
    if exc.name is None or exc.name.split('.')[0] not in {'google', 'pydantic'}:
        raise
    raise ImportError(
        f'dapr.ext.adk is missing an optional dependency ({exc.name!r}). '
        f'google-adk requires Python 3.11 or newer. '
        f'Install the extension with: pip install "dapr[adk]"'
    ) from exc

__all__ = [
    'DaprSessionService',
]
