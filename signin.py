"""The "Sign in with Nexus Mods" row, used in Settings and in the first-time setup."""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

import nexus_auth


class _Waiter(QThread):
    def __init__(self, attempt: nexus_auth.SignIn):
        super().__init__()
        self.attempt = attempt
        self.stop = False
        self.user: Optional[dict] = None
        self.error = ""

    def run(self) -> None:
        try:
            self.user = self.attempt.wait(lambda: self.stop)
        except nexus_auth.AuthError as e:
            self.error = str(e)
        except Exception as e:
            self.error = "The sign-in failed: %s" % e


class _SignOut(QThread):
    def __init__(self, account: nexus_auth.Account):
        super().__init__()
        self.account = account

    def run(self) -> None:
        self.account.sign_out()


class SignInRow(QWidget):
    changed = Signal()

    def __init__(self, account: nexus_auth.Account, parent=None):
        super().__init__(parent)
        self.account = account
        self._waiter: Optional[_Waiter] = None
        self._out: Optional[_SignOut] = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.button = QPushButton()
        self.button.clicked.connect(self._pressed)
        self.again = QPushButton("Open the page again")
        self.again.clicked.connect(self._open_page)
        self.again.hide()
        row.addWidget(self.button)
        row.addWidget(self.again)
        row.addStretch(1)
        lay.addLayout(row)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self.status)
        self._show()

    def _show(self, text: str = "") -> None:
        signed_in = self.account.signed_in
        self.button.setText("Sign out" if signed_in else "Sign in with Nexus Mods")
        self.button.setEnabled(True)
        self.again.hide()
        self.status.setText(text or ("Signed in as %s." % (self.account.name or "your Nexus Mods account") if signed_in else
                                     "Your browser opens and you sign in on nexusmods.com. Mauser never sees your password."))

    def _pressed(self) -> None:
        if self._waiter is not None:
            self._waiter.stop = True
            self.button.setEnabled(False)
        elif self.account.signed_in:
            self.button.setEnabled(False)
            self.status.setText("Signing out…")
            self._out = _SignOut(self.account)
            self._out.finished.connect(self._signed_out)
            self._out.start()
        else:
            self._begin()

    def _begin(self) -> None:
        try:
            attempt = nexus_auth.SignIn(self.account)
        except nexus_auth.AuthError as e:
            self._show(str(e))
            return
        self._waiter = _Waiter(attempt)
        self._waiter.finished.connect(self._finished)
        self._waiter.start()
        self.button.setText("Cancel")
        self.again.show()
        self.status.setText("Waiting for you to sign in, in your browser…")
        self._open_page()

    def _open_page(self) -> None:
        if self._waiter is not None and not QDesktopServices.openUrl(QUrl(self._waiter.attempt.url)):
            self.status.setText("Your browser could not be opened. Check that a default browser is set, then try again.")

    def _finished(self) -> None:
        waiter, self._waiter = self._waiter, None
        if waiter is None:
            return
        if waiter.error:
            self._show(waiter.error)
            return
        premium = bool((waiter.user or {}).get("is_premium"))
        self._show("Signed in as %s. %s" % (self.account.name or "your Nexus Mods account",
                                            "Premium account: installs are one click." if premium else
                                            "Installs go through the download button on the Nexus page."))
        self.changed.emit()

    def _signed_out(self) -> None:
        self._out = None
        self._show("Signed out.")
        self.changed.emit()

    def close_down(self) -> None:
        """The window around this is closing: give up a sign-in that is still waiting, and let threads end."""
        if self._waiter is not None:
            self._waiter.stop = True
        for thread in (self._waiter, self._out):
            if thread is not None:
                thread.wait(35000)
        self._waiter = None
