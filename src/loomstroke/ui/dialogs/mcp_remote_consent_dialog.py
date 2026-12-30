"""Desktop dialog that approves a remote MCP connection (D1: pairing + consent)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable

from PySide6.QtCore import Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from loomstroke.mcp.remote.scopes import SCOPE_EDIT, SCOPE_EXTERNAL, SCOPE_READ
from loomstroke.mcp.remote.server import ConsentRequest
from loomstroke.ui.translations import translate_with_fallback

DOMAIN = "McpRemoteConsentDialog"

SCOPE_LABELS = {
    SCOPE_READ: "View documents, layers, and settings",
    SCOPE_EDIT: "Edit the open document",
    SCOPE_EXTERNAL: "Use external services (ComfyUI, LLM) and change their connections",
}


def _tr(text: str) -> str:
    return translate_with_fallback(DOMAIN, text)


def default_scopes(requested: Iterable[str]) -> frozenset[str]:
    """Pre-checked scopes: everything requested except external services."""
    return frozenset(scope for scope in requested if scope != SCOPE_EXTERNAL)


class McpRemoteConsentDialog(QDialog):
    def __init__(self, request: ConsentRequest, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(_tr("Allow remote MCP connection?"))
        layout = QVBoxLayout(self)
        intro = QLabel(
            _tr(
                "A remote client entered the pairing code and asks to connect to "
                "LoomStroke.\n\nClient: {name}\nReturns to: {host}"
            ).format(name=request.client_name, host=request.redirect_host),
            self,
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        if request.dynamic:
            note = QLabel(
                _tr(
                    "This client registered itself over the internet. Allow it only if you "
                    "just started this connection yourself."
                ),
                self,
            )
            note.setWordWrap(True)
            note.setStyleSheet("color: #b00020;")
            layout.addWidget(note)
        layout.addWidget(QLabel(_tr("Allow the client to:"), self))
        self.scope_checks: dict[str, QCheckBox] = {}
        checked = default_scopes(request.requested_scopes)
        for scope in (SCOPE_READ, SCOPE_EDIT, SCOPE_EXTERNAL):
            if scope not in request.requested_scopes:
                continue
            check = QCheckBox(_tr(SCOPE_LABELS[scope]), self)
            check.setChecked(scope in checked)
            self.scope_checks[scope] = check
            layout.addWidget(check)
        footer = QLabel(
            _tr(
                "Remote calls use the remote file roots and always ask before external "
                "services are used. You can remove the client later in Preferences."
            ),
            self,
        )
        footer.setWordWrap(True)
        footer.setStyleSheet("color: #666666;")
        layout.addWidget(footer)
        buttons = QDialogButtonBox(self)
        self.allow_button = buttons.addButton(_tr("Allow"), QDialogButtonBox.ButtonRole.AcceptRole)
        self.deny_button = buttons.addButton(_tr("Deny"), QDialogButtonBox.ButtonRole.RejectRole)
        self.deny_button.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        for check in self.scope_checks.values():
            check.toggled.connect(self._sync_allow)
        self._sync_allow()

    def granted_scopes(self) -> frozenset[str]:
        return frozenset(scope for scope, check in self.scope_checks.items() if check.isChecked())

    @Slot(bool)
    def _sync_allow(self, _checked: bool = False) -> None:
        self.allow_button.setEnabled(bool(self.granted_scopes()))


async def ask_remote_consent(
    request: ConsentRequest, parent: QWidget | None
) -> frozenset[str] | None:
    """Show the dialog without a nested event loop; None means denied."""
    dialog = McpRemoteConsentDialog(request, parent)
    answer: asyncio.Future[frozenset[str] | None] = asyncio.get_running_loop().create_future()

    def finished(result: int) -> None:
        if not answer.done():
            granted = dialog.granted_scopes() if result == QDialog.DialogCode.Accepted else None
            answer.set_result(granted or None)

    def destroyed() -> None:
        if not answer.done():
            answer.set_result(None)

    dialog.finished.connect(finished)
    dialog.destroyed.connect(destroyed)
    try:
        dialog.open()
        dialog.raise_()
        dialog.activateWindow()
        return await answer
    finally:
        if isValid(dialog):
            dialog.finished.disconnect(finished)
            dialog.destroyed.disconnect(destroyed)
            dialog.close()
            dialog.deleteLater()
