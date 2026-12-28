"""Signing in to Nexus Mods, against a stand-in server that checks PKCE the way a real one does."""
import base64
import hashlib
import json
import os
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import core
import nexus_auth as a


class Site(BaseHTTPRequestHandler):
    codes, seen, refresh, status = {}, [], "R1", 200
    premium = True
    life = 21600

    def log_message(self, *_a):
        pass

    def _send(self, code, doc):
        raw = json.dumps(doc).encode() if doc is not None else b""
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/userinfo" and self.headers.get("Authorization", "").startswith("Bearer A"):
            return self._send(200, {"sub": "7", "name": "Tester", "membership_roles": ["member", "premium"] if Site.premium else ["member"]})
        self._send(401, {})

    def do_POST(self):
        f = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items()}
        Site.seen.append((self.path, f))
        if Site.status != 200:
            return self._send(Site.status, {"error": "invalid_grant"})
        if self.path == "/revoke":
            return self._send(200, None)
        if f["grant_type"] == "authorization_code":
            want = Site.codes.pop(f["code"], None)
            made = base64.urlsafe_b64encode(hashlib.sha256(f["code_verifier"].encode()).digest()).rstrip(b"=").decode()
            if want != made or f["redirect_uri"] != a.redirect_uri() or f["client_id"] != "mauser-test" or "client_secret" in f:
                return self._send(400, {"error": "invalid_grant"})
        elif f["refresh_token"] != Site.refresh:
            return self._send(400, {"error": "invalid_grant"})
        n = int(Site.refresh[1:]) + 1
        Site.refresh = "R%d" % n
        self._send(200, {"access_token": "A%d" % n, "refresh_token": Site.refresh, "expires_in": Site.life, "token_type": "Bearer"})


def visit(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def attempt(account, answer):
    """Sign in with a "browser" that calls answer(query of the sign-in address) for the addresses it comes back on."""
    s = a.SignIn(account)
    q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(s.url).query).items()}
    assert q["code_challenge_method"] == "S256" and q["response_type"] == "code" and len(s.verifier) >= 43
    got = []
    t = threading.Thread(target=lambda: got.extend(visit(a.redirect_uri() + "?" + urllib.parse.urlencode(p)) for p in answer(q)))
    t.start()
    try:
        return s.wait(limit=5), got
    finally:
        t.join()


def refused(fn, part, kind=a.AuthError):
    try:
        fn()
    except kind as e:
        assert part in str(e), e
        return
    raise AssertionError("not refused: " + part)


def run():
    folder = tempfile.mkdtemp()
    path = os.path.join(folder, "nexus-login.json")

    # as published: no client ID, so there is nothing to sign in with, even if a file from elsewhere is present
    assert a.CLIENT_ID == "" and not a.available()
    with open(path, "w") as f:
        json.dump({"refresh_token": "x", "access_token": "y"}, f)
    assert not a.Account(path).signed_in
    refused(lambda: a.SignIn(a.Account(path)), "not available")
    os.unlink(path)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % server.server_address[1]
    a.CLIENT_ID, a.TOKEN_URL, a.REVOKE_URL, a.USERINFO_URL = "mauser-test", base + "/token", base + "/revoke", base + "/userinfo"

    account = a.Account(path)

    def good(q):
        Site.codes["C1"] = q["code_challenge"]
        return [{"code": "EVIL", "state": "wrong"}, {"code": "EVIL"}, {"code": "C1", "state": q["state"]}]
    user, statuses = attempt(account, good)
    assert user == {"name": "Tester", "is_premium": True} and statuses == [404, 404, 200], (user, statuses)
    assert account.signed_in and account.token() == "A2" and account.name == "Tester"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert a.Account(path).token() == "A2"                                      # still signed in after a restart

    # refused, wrong proof, nobody comes back, cancelled, port taken: nobody is signed in by it
    other = a.Account(os.path.join(folder, "other.json"))
    refused(lambda: attempt(other, lambda q: [{"error": "access_denied", "state": q["state"]}]), "refused in the browser")

    def stolen(q):
        Site.codes["C2"] = "another challenge"
        return [{"code": "C2", "state": q["state"]}]
    refused(lambda: attempt(other, stolen), "could not be completed")
    refused(lambda: a.SignIn(other).wait(limit=0.4), "too long")
    refused(lambda: a.SignIn(other).wait(lambda: True), "cancelled")
    held = a.SignIn(other)
    refused(lambda: a.SignIn(other), "port")
    held._server.server_close()
    assert not other.signed_in and not os.path.exists(other.path)

    # an old token is renewed, and the new refresh token replaces the used one
    account._doc["expires"] = time.time() + 60
    assert account.token() == "A3" and json.load(open(path))["refresh_token"] == "R3" and account.name == "Tester"
    # a passing fault keeps the sign-in; a refusal ends it
    account._doc["expires"] = 0
    Site.status = 503
    refused(account.token, "could not be renewed")
    assert account.signed_in
    Site.status = 400
    refused(account.token, "Sign in again", a.SignedOut)
    assert not account.signed_in and not os.path.exists(path)
    Site.status = 200

    Site.premium = False
    user, _s = attempt(account, good)
    assert user["is_premium"] is False
    refresh = json.load(open(path))["refresh_token"]
    account.sign_out()
    assert Site.seen[-1] == ("/revoke", {"client_id": "mauser-test", "token": refresh, "token_type_hint": "refresh_token"})
    assert not account.signed_in and not os.path.exists(path)

    # an API key saved by version 1.0 is deleted from the settings file as soon as it is read, and nothing else is
    home = os.path.join(folder, "library")
    os.makedirs(home)
    state = os.path.join(home, "state.json")
    with open(state, "w") as f:
        json.dump({"game_dir": "/g", "settings": {"nexus_key": "SECRETKEY", "nexus_enabled": True, "theme": "aero"},
                   "mods": [{"id": "m", "name": "n"}]}, f)
    m = core.Manager(home)
    raw = open(state).read()
    assert "SECRETKEY" not in raw and "nexus_key" not in raw and "nexus_key" not in m.settings
    assert json.loads(raw) == {"game_dir": "/g", "settings": {"theme": "aero"}, "mods": [{"id": "m", "name": "n"}]}
    print("auth tests passed")


if __name__ == "__main__":
    run()
