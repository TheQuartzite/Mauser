"""Signing in to Nexus Mods: OAuth 2.0, authorization code with PKCE (S256), as a public client with no secret.

The browser does the signing in, on nexusmods.com. Mauser never sees a password and has no place to enter an API key.
Nexus Mods sends the browser back to a listener on this computer (127.0.0.1 only, open just while a sign-in is under
way), and the code it brings is exchanged for a short-lived access token and a refresh token. Those are kept in
nexus-login.json in Mauser's folder, readable by the owner only, and are sent to Nexus Mods and nobody else.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Callable, Optional

import net

# Issued by Nexus Mods when they register the app. It is not a secret. While it is empty there is no way to sign in,
# and everything that talks to Nexus Mods stays switched off.
CLIENT_ID = ""

AUTHORIZE_URL = "https://users.nexusmods.com/oauth/authorize"
TOKEN_URL = "https://users.nexusmods.com/oauth/token"
REVOKE_URL = "https://users.nexusmods.com/oauth/revoke"
USERINFO_URL = "https://users.nexusmods.com/oauth/userinfo"
SCOPES = "openid public"
CALLBACK_HOST, CALLBACK_PORT, CALLBACK_PATH = "127.0.0.1", 27431, "/callback"
REFRESH_EARLY = 300                 # seconds before its end at which an access token is renewed
SIGN_IN_TIME = 300                  # seconds to finish signing in, in the browser


class AuthError(Exception):
    pass


class SignedOut(AuthError):
    """Nobody is signed in, or Nexus Mods has ended the sign-in."""


def available() -> bool:
    return bool(CLIENT_ID)


def redirect_uri() -> str:
    return "http://%s:%d%s" % (CALLBACK_HOST, CALLBACK_PORT, CALLBACK_PATH)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def challenge(verifier: str) -> str:
    return _b64(hashlib.sha256(verifier.encode("ascii")).digest())


class Account:
    """The sign-in kept on this computer. Safe to use from several threads."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._doc: dict = {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                doc = json.load(f)
            if isinstance(doc, dict) and doc.get("refresh_token"):
                self._doc = doc
        except (OSError, ValueError):
            pass

    @property
    def signed_in(self) -> bool:
        return available() and bool(self._doc.get("refresh_token"))

    @property
    def name(self) -> str:
        return str(self._doc.get("name") or "")

    def _write(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self._doc, f)
        os.replace(tmp, self.path)

    def _forget(self) -> None:
        self._doc = {}
        try:
            os.unlink(self.path)
        except OSError:
            pass

    def _accept(self, answer) -> None:
        if not isinstance(answer, dict) or not answer.get("access_token"):
            raise AuthError("Nexus Mods sent an unexpected answer to the sign-in.")
        refresh = answer.get("refresh_token") or self._doc.get("refresh_token")
        if not refresh:
            raise AuthError("Nexus Mods did not send everything the sign-in needs.")
        try:
            life = float(answer.get("expires_in") or 3600)
        except (TypeError, ValueError):
            life = 3600.0
        self._doc = {"access_token": str(answer["access_token"]), "refresh_token": str(refresh),
                     "expires": time.time() + life, "name": self.name}
        self._write()

    def finish_sign_in(self, code: str, verifier: str) -> None:
        with self._lock:
            try:
                answer = net.post_form(TOKEN_URL, {"grant_type": "authorization_code", "client_id": CLIENT_ID, "code": code,
                                                   "redirect_uri": redirect_uri(), "code_verifier": verifier})
            except net.NetError as e:
                raise AuthError("The sign-in could not be completed: %s" % e)
            self._doc = {}
            self._accept(answer)

    def token(self) -> str:
        """A working access token, renewed first if it is about to run out."""
        with self._lock:
            if not self.signed_in:
                raise SignedOut("You are not signed in to Nexus Mods.")
            if float(self._doc.get("expires") or 0) - time.time() < REFRESH_EARLY:
                try:
                    answer = net.post_form(TOKEN_URL, {"grant_type": "refresh_token", "client_id": CLIENT_ID,
                                                       "refresh_token": self._doc["refresh_token"]})
                except net.NetError as e:
                    if e.status in (400, 401, 403):          # revoked or run out: only a new sign-in helps
                        self._forget()
                        raise SignedOut("Your Nexus Mods sign-in has ended. Sign in again in Settings.")
                    raise AuthError("The Nexus Mods sign-in could not be renewed: %s" % e)
                self._accept(answer)
            return str(self._doc["access_token"])

    def user_info(self) -> dict:
        """The account: {"name", "is_premium"}."""
        try:
            info = net.get_json(USERINFO_URL, {"Authorization": "Bearer " + self.token()})
        except net.NetError as e:
            raise AuthError("Nexus Mods did not say who is signed in: %s" % e)
        info = info if isinstance(info, dict) else {}
        roles = info.get("membership_roles")
        roles = [str(r).lower() for r in roles] if isinstance(roles, list) else str(roles or "").lower().split()
        with self._lock:
            if self._doc and str(info.get("name") or "") != self.name:
                self._doc["name"] = str(info.get("name") or "")
                self._write()
        return {"name": str(info.get("name") or ""), "is_premium": any("premium" in r for r in roles)}

    def sign_out(self) -> None:
        """Forget the sign-in here, whatever happens, and ask Nexus Mods to cancel it."""
        with self._lock:
            refresh = self._doc.get("refresh_token")
            self._forget()
        if refresh and available():
            try:
                net.post_form(REVOKE_URL, {"client_id": CLIENT_ID, "token": refresh, "token_type_hint": "refresh_token"})
            except net.NetError:
                pass


class SignIn:
    """One attempt at signing in: open .url in the browser, then call wait()."""

    def __init__(self, account: Account):
        if not available():
            raise AuthError("Signing in to Nexus Mods is not available in this version.")
        self.account = account
        self.state = _b64(secrets.token_bytes(32))
        self.verifier = _b64(secrets.token_bytes(48))
        self.code = ""
        self.error = ""
        attempt = self

        class Listener(BaseHTTPRequestHandler):
            timeout = 10

            def log_message(self, *_args):
                pass

            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                query = urllib.parse.parse_qs(url.query)
                state = query.get("state", [""])[0]
                if url.path != CALLBACK_PATH or not hmac.compare_digest(state.encode(), attempt.state.encode()):
                    self.send_error(404)                     # not the answer to this sign-in: ignore it
                    return
                if query.get("code", [""])[0]:
                    attempt.code = query["code"][0]
                    text = "You can close this page and go back to Mauser."
                else:
                    refused = query.get("error", [""])[0] == "access_denied"
                    attempt.error = "The sign-in was refused in the browser." if refused else "Nexus Mods did not complete the sign-in."
                    text = attempt.error
                page = ("<!doctype html><meta charset=utf-8><title>Mauser</title><p style='font:18px sans-serif;margin:3em'>%s"
                        % html.escape(text)).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)

        class Server(HTTPServer):
            allow_reuse_address = True

            def handle_error(self, *_args):
                pass

        try:
            self._server = Server((CALLBACK_HOST, CALLBACK_PORT), Listener)
        except OSError:
            raise AuthError("Another program is using port %d, which the sign-in needs. Close it and try again." % CALLBACK_PORT)
        self._server.timeout = 0.3
        self.url = AUTHORIZE_URL + "?" + urllib.parse.urlencode({
            "response_type": "code", "client_id": CLIENT_ID, "redirect_uri": redirect_uri(), "scope": SCOPES,
            "state": self.state, "code_challenge": challenge(self.verifier), "code_challenge_method": "S256"})

    def wait(self, cancelled: Optional[Callable[[], bool]] = None, limit: float = SIGN_IN_TIME) -> dict:
        """Wait for the browser to come back, then finish. Returns the account's user_info()."""
        end = time.monotonic() + limit
        try:
            while not self.code and not self.error:
                if cancelled is not None and cancelled():
                    raise AuthError("Sign-in cancelled.")
                if time.monotonic() > end:
                    raise AuthError("The sign-in took too long. Try again.")
                self._server.handle_request()
        finally:
            self._server.server_close()
        if self.error:
            raise AuthError(self.error)
        self.account.finish_sign_in(self.code, self.verifier)
        try:
            return self.account.user_info()
        except AuthError:
            return {"name": "", "is_premium": False}         # signed in all the same; the name can wait
