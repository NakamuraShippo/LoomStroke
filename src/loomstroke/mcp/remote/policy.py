"""Safety policy applied to remote calls (D4 and D5 of remote_oauth_spec.md).

- Roots: only the remote roots; empty by default, so every file read and write
  is denied until the user lists folders for remote use.
- Confirmation: the local ``always_ask`` stays as is. ``external_only`` and
  ``always_allow`` both become "confirm every operation that changes or uses
  an external service", including the queued generations confirmed locally
  under ``external_only``.
- Hard confirmations are never skipped.
- The local confirmation dialog is reused, with the remote client named in
  the details.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from loomstroke.platform.settings_schema import (
    MCP_CONFIRMATION_POLICY_ALWAYS_ASK,
    MCP_CONFIRMATION_POLICY_EXTERNAL_ONLY,
    MCP_CONFIRMATION_POLICY_KEY,
)

from ..safety import (
    ConfirmationCallback,
    McpSafetyPolicy,
    SafetyOverride,
    confirmation_policy,
    normalize_roots,
    requires_confirmation_for_operation,
)
from .oauth_store import AccessGrant
from .scopes import is_external_change

_EXTERNAL_ONLY = {MCP_CONFIRMATION_POLICY_KEY: MCP_CONFIRMATION_POLICY_EXTERNAL_ONLY}


class RemoteSafetyPolicy:
    def __init__(
        self,
        local: McpSafetyPolicy,
        roots: Sequence[str | Path],
        client_name: Callable[[str], str],
    ) -> None:
        self._local = local
        self._roots = normalize_roots(roots)
        self._client_name = client_name

    def requires_confirmation(self, operation: str) -> bool:
        if confirmation_policy(self._local.settings) == MCP_CONFIRMATION_POLICY_ALWAYS_ASK:
            return True
        return requires_confirmation_for_operation(_EXTERNAL_ONLY, operation) or is_external_change(
            operation
        )

    def __call__(self, grant: AccessGrant) -> SafetyOverride:
        # Read outside any override, so this is the local dialog.
        local_callback = self._local.confirmation_callback
        return SafetyOverride(
            roots=self._roots,
            requires_confirmation=self.requires_confirmation,
            confirmation_callback=_labelled(
                local_callback, grant.client_id, self._client_name(grant.client_id)
            ),
            skip_hard_confirmations=False,
        )


def _labelled(
    callback: ConfirmationCallback | None, client_id: str, client_name: str
) -> ConfirmationCallback | None:
    if callback is None:
        return None

    def confirm(operation: str, details: Mapping[str, Any]) -> Any:
        return callback(
            operation,
            {
                **details,
                "remoteClient": {"id": client_id, "name": client_name},
            },
        )

    return confirm
