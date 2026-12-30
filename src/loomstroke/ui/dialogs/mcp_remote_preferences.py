"""Remote access section of the LoomStroke MCP preferences page.

Settings are applied through the page like any other; starting and stopping
happens in the main window when the settings change. Pairing codes, client
registration, removal and the call log act at once through ``manager``.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from loomstroke.mcp.remote.scopes import SCOPE_EDIT, SCOPE_EXTERNAL, SCOPE_READ
from loomstroke.mcp.types import McpStructuredError
from loomstroke.platform.settings_schema import (
    DEFAULT_MCP_REMOTE_PORT,
    MCP_REMOTE_ALLOW_DYNAMIC_REGISTRATION_KEY,
    MCP_REMOTE_ENABLED_KEY,
    MCP_REMOTE_PORT_KEY,
    MCP_REMOTE_PUBLIC_BASE_URL_KEY,
    MCP_REMOTE_ROOTS_KEY,
)

SCOPE_NAMES = {SCOPE_READ: "View", SCOPE_EDIT: "Edit", SCOPE_EXTERNAL: "External services"}


class McpRemoteSection:
    """Builds the remote access group for ``LoomStrokeMcpPage``."""

    def __init__(self, page: Any, manager: Any = None) -> None:
        self.page = page
        self.manager = manager
        self._pairing_expires_at = 0.0
        self._pairing_code = ""
        self.group = QGroupBox(page)
        page._translation_binder.register(self.group.setTitle, page._ts("Remote access (advanced)"))
        form = QFormLayout(self.group)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)

        self.warning_label = self._note(
            "Remote access can be reached from the internet, depending on your tunnel "
            "(for example Tailscale Funnel). Turn it off and stop the tunnel when you do "
            "not use it.",
            color="#b00020",
        )
        form.addRow(self.warning_label)

        self.enable_check = QCheckBox(self.group)
        self._bind(self.enable_check.setText, "Enable remote access (OAuth)")
        form.addRow(self.enable_check)

        self.public_url_edit = QLineEdit(self.group)
        self.public_url_edit.setPlaceholderText("https://<machine>.<tailnet>.ts.net:8443")
        self._bind(
            self.public_url_edit.setToolTip,
            "The HTTPS address your tunnel publishes. Remote clients connect to this "
            "address followed by /mcp.",
        )
        page._add_labeled_row(form, page._ts("Public URL"), self.public_url_edit)

        self.port_spin = QSpinBox(self.group)
        self.port_spin.setRange(1, 65535)
        self._bind(
            self.port_spin.setToolTip,
            "Local port on 127.0.0.1 that the tunnel forwards to.",
        )
        page._add_labeled_row(form, page._ts("Local port"), self.port_spin)

        self.dynamic_check = QCheckBox(self.group)
        self._bind(self.dynamic_check.setText, "Let clients register themselves")
        self._bind(
            self.dynamic_check.setToolTip,
            "Needed when the client has no fields for a client ID and secret. Every "
            "connection still needs the pairing code and your approval.",
        )
        form.addRow(self.dynamic_check)

        page._add_labeled_row(form, page._ts("Remote file roots"), self._build_roots_row())
        self._build_management_rows(form)

    def _build_management_rows(self, form: QFormLayout) -> None:
        page = self.page

        self.status_label = QLabel(self.group)
        self.status_label.setWordWrap(True)
        self.refresh_btn = self._button("Refresh", self.refresh)
        page._add_labeled_row(
            form, page._ts("Status"), self._row(self.status_label, self.refresh_btn)
        )

        self.mcp_url_edit = QLineEdit(self.group)
        self.mcp_url_edit.setReadOnly(True)
        self.copy_url_btn = self._button("Copy", lambda: _copy(self.mcp_url_edit.text()))
        page._add_labeled_row(
            form, page._ts("Connector URL"), self._row(self.mcp_url_edit, self.copy_url_btn)
        )

        self.pair_btn = self._button("Add remote connection", self._show_pairing_code)
        self.register_btn = self._button("Register client…", self._register_client)
        form.addRow(self._row(self.pair_btn, self.register_btn, stretch=None))
        self.pairing_label = QLabel(self.group)
        self.pairing_label.setWordWrap(True)
        self.pairing_label.hide()
        form.addRow(self.pairing_label)
        self._pairing_timer = QTimer(self.group)
        self._pairing_timer.setInterval(1000)
        self._pairing_timer.timeout.connect(self._update_pairing_label)

        self.clients_table = QTableWidget(0, 3, self.group)
        self.clients_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.clients_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.clients_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.clients_table.verticalHeader().hide()
        self.clients_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch
        )
        self.clients_table.setMinimumHeight(120)
        self.clients_table.setMaximumHeight(200)
        page._add_labeled_row(form, page._ts("Connected clients"), self.clients_table)
        self.remove_btn = self._button("Remove", self._remove_client)
        self.log_btn = self._button("Show call log", self._show_call_log)
        form.addRow(self._row(self.remove_btn, self.log_btn, stretch=None))

    # -- settings ----------------------------------------------------------------

    def load(self) -> None:
        settings = self.page.settings
        self.enable_check.setChecked(settings.get_bool(MCP_REMOTE_ENABLED_KEY, False))
        self.public_url_edit.setText(str(settings.get(MCP_REMOTE_PUBLIC_BASE_URL_KEY, "") or ""))
        port = settings.get_int(MCP_REMOTE_PORT_KEY, DEFAULT_MCP_REMOTE_PORT)
        self.port_spin.setValue(port if 1 <= port <= 65535 else DEFAULT_MCP_REMOTE_PORT)
        self.dynamic_check.setChecked(
            settings.get_bool(MCP_REMOTE_ALLOW_DYNAMIC_REGISTRATION_KEY, False)
        )
        self.roots_edit.setText("; ".join(self.page._settings_str_list(MCP_REMOTE_ROOTS_KEY)))
        self.refresh()

    def collect_values(self) -> dict[str, Any]:
        return {
            MCP_REMOTE_ENABLED_KEY: self.enable_check.isChecked(),
            MCP_REMOTE_PUBLIC_BASE_URL_KEY: self.public_url_edit.text().strip(),
            MCP_REMOTE_PORT_KEY: self.port_spin.value(),
            MCP_REMOTE_ALLOW_DYNAMIC_REGISTRATION_KEY: self.dynamic_check.isChecked(),
            MCP_REMOTE_ROOTS_KEY: self.page._parse_roots(self.roots_edit.text()),
        }

    # -- live state ----------------------------------------------------------------

    def refresh(self) -> None:
        status = self._call(lambda manager: manager.status(), quiet=True)
        running = bool(getattr(status, "running", False))
        if status is None:
            text = self.page._ts("Not available")
        elif running:
            text = self.page._ts("Running")
        elif getattr(status, "error", None):
            text = self.page._ts("Stopped: {error}").format(error=status.error)
        else:
            text = self.page._ts("Not running")
        self.status_label.setText(text)
        self.mcp_url_edit.setText(str(getattr(status, "mcp_url", "") or ""))
        self.copy_url_btn.setEnabled(bool(self.mcp_url_edit.text()))
        for button in (self.pair_btn, self.register_btn, self.remove_btn):
            button.setEnabled(running)
        self.log_btn.setEnabled(self.manager is not None)
        self._fill_clients(self._call(lambda manager: manager.clients(), quiet=True) or [])

    def retranslate(self) -> None:
        self.clients_table.setHorizontalHeaderLabels(
            [self.page._ts("Name"), self.page._ts("Access"), self.page._ts("Last used")]
        )
        self.refresh()

    def _fill_clients(self, clients: list[Any]) -> None:
        self.clients_table.setHorizontalHeaderLabels(
            [self.page._ts("Name"), self.page._ts("Access"), self.page._ts("Last used")]
        )
        self.clients_table.setRowCount(len(clients))
        for row, client in enumerate(clients):
            name = QTableWidgetItem(client.name)
            name.setData(Qt.ItemDataRole.UserRole, client.client_id)
            name.setToolTip(client.client_id)
            if client.approved:
                access = ", ".join(
                    self.page._ts(SCOPE_NAMES[scope])
                    for scope in (SCOPE_READ, SCOPE_EDIT, SCOPE_EXTERNAL)
                    if scope in client.scopes
                )
            else:
                access = self.page._ts("Not approved yet")
            self.clients_table.setItem(row, 0, name)
            self.clients_table.setItem(row, 1, QTableWidgetItem(access))
            self.clients_table.setItem(row, 2, QTableWidgetItem(_format_time(client.last_used_at)))

    # -- actions ---------------------------------------------------------------------

    def _show_pairing_code(self) -> None:
        code = self._call(lambda manager: manager.issue_pairing_code())
        if not code:
            return
        ttl = self._call(lambda manager: manager.pairing_ttl, quiet=True) or 300.0
        self._pairing_code = str(code)
        self._pairing_expires_at = time.monotonic() + float(ttl)
        self.pairing_label.show()
        self._update_pairing_label()
        self._pairing_timer.start()

    def _update_pairing_label(self) -> None:
        remaining = int(self._pairing_expires_at - time.monotonic())
        if remaining <= 0:
            self._pairing_timer.stop()
            self.pairing_label.setText(self.page._ts("The pairing code has expired."))
            return
        self.pairing_label.setText(
            self.page._ts(
                "Pairing code: {code}\nEnter it on the connection page within {minutes}:{seconds}. "
                "The code works once."
            ).format(
                code=self._pairing_code,
                minutes=remaining // 60,
                seconds=f"{remaining % 60:02d}",
            )
        )

    def _register_client(self) -> None:
        name, ok = QInputDialog.getText(
            self.page,
            self.page._ts("Register client"),
            self.page._ts("Name shown in the client list:"),
            text="Gemini",
        )
        if not ok:
            return
        result = self._call(lambda manager: manager.register_client(name))
        if not result:
            return
        client_id, secret = result
        _ClientSecretDialog(self.page, client_id, secret).exec()
        self.refresh()

    def _remove_client(self) -> None:
        row = self.clients_table.currentRow()
        item = self.clients_table.item(row, 0) if row >= 0 else None
        if item is None:
            return
        answer = QMessageBox.question(
            self.page,
            self.page._ts("Remove client"),
            self.page._ts(
                "Remove {name}? Its connection ends now, and it must be connected again "
                "with a new pairing code."
            ).format(name=item.text()),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        client_id = str(item.data(Qt.ItemDataRole.UserRole))
        self._call(lambda manager: manager.revoke_client(client_id))
        self.refresh()

    def _show_call_log(self) -> None:
        entries = self._call(lambda manager: manager.audit_entries(), quiet=True) or []
        dialog = QDialog(self.page)
        dialog.setWindowTitle(self.page._ts("Remote call log"))
        dialog.resize(720, 420)
        layout = QVBoxLayout(dialog)
        view = QPlainTextEdit(dialog)
        view.setReadOnly(True)
        view.setPlainText(
            "\n".join(_format_entry(entry) for entry in reversed(entries))
            or self.page._ts("No calls yet.")
        )
        layout.addWidget(view)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, dialog)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()

    # -- helpers ---------------------------------------------------------------------

    def _call(self, action: Callable[[Any], Any], *, quiet: bool = False) -> Any:
        if self.manager is None:
            return None
        try:
            return action(self.manager)
        except McpStructuredError as exc:
            if not quiet:
                QMessageBox.warning(self.page, self.page._ts("LoomStroke MCP"), exc.message)
            return None

    def _bind(self, setter: Callable[[str], None], text: str) -> None:
        self.page._translation_binder.register(setter, self.page._ts(text))

    def _note(self, text: str, *, color: str) -> QLabel:
        label = QLabel(self.group)
        label.setWordWrap(True)
        label.setStyleSheet(f"color: {color};")
        self._bind(label.setText, text)
        return label

    def _button(self, text: str, slot: Callable[[], None]) -> QPushButton:
        button = QPushButton(self.group)
        self._bind(button.setText, text)
        button.clicked.connect(slot)
        return button

    def _row(self, *widgets: QWidget, stretch: int | None = 1) -> QWidget:
        row = QWidget(self.group)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        for index, widget in enumerate(widgets):
            layout.addWidget(widget, stretch if (index == 0 and stretch) else 0)
        if stretch is None:
            layout.addStretch(1)
        return row

    def _build_roots_row(self) -> QWidget:
        self.roots_edit = QLineEdit(self.group)
        self._bind(
            self.roots_edit.setToolTip,
            "Semicolon-separated folders remote clients may read and write. Empty means "
            "no file access. Separate from the local file roots.",
        )
        browse = self._button("Browse…", self._choose_root)
        return self._row(self.roots_edit, browse)

    def _choose_root(self) -> None:
        existing = self.page._parse_roots(self.roots_edit.text())
        directory = QFileDialog.getExistingDirectory(
            self.page,
            self.page._ts("Select Remote File Root"),
            existing[0] if existing else str(Path.home()),
        )
        if directory:
            self.roots_edit.setText(
                "; ".join([*(r for r in existing if r != directory), directory])
            )


class _ClientSecretDialog(QDialog):
    """Shows a new client ID and secret once, with copy buttons."""

    def __init__(self, page: Any, client_id: str, secret: str) -> None:
        super().__init__(page)
        self.setWindowTitle(page._ts("Client registered"))
        layout = QVBoxLayout(self)
        note = QLabel(
            page._ts(
                "Enter these in the client's OAuth settings. The secret is shown only now; "
                "LoomStroke keeps only a hash of it."
            ),
            self,
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        form = QFormLayout()
        for label, value in (
            (page._ts("Client ID"), client_id),
            (page._ts("Client secret"), secret),
        ):
            edit = QLineEdit(value, self)
            edit.setReadOnly(True)
            copy = QPushButton(page._ts("Copy"), self)
            copy.clicked.connect(lambda _checked=False, text=value: _copy(text))
            row = QWidget(self)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.addWidget(edit, 1)
            row_layout.addWidget(copy)
            form.addRow(label, row)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.resize(560, 0)


def _copy(text: str) -> None:
    if text:
        QApplication.clipboard().setText(text)


def _format_time(value: float | None) -> str:
    if not value:
        return "-"
    return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M")


def _format_entry(entry: dict[str, Any]) -> str:
    parts = [
        str(entry.get("time", "")),
        str(entry.get("client_name") or entry.get("client_id") or "-"),
        str(entry.get("tool") or entry.get("method") or "-"),
        str(entry.get("outcome", "")),
    ]
    if entry.get("reason"):
        parts.append(f"({entry['reason']})")
    if entry.get("duration_ms") is not None:
        parts.append(f"{entry['duration_ms']} ms")
    return "  ".join(parts)
