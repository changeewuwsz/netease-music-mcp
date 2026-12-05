"""OAuth 2.1 for the HTTP mode of the NetEase Cloud Music MCP.

The server is its own authorization server: any MCP client that follows the spec (dynamic client
registration + PKCE) is sent to a small page on this server where the owner types their password;
the client then gets a short-lived access token and a rotating refresh token. Clients that can't do
OAuth can instead send a static API key as `Authorization: Bearer <key>`.

Only hashes of tokens, keys and the password are stored (in <home>/auth.json)."""
import hashlib, hmac, html, json, os, secrets, threading, time
from urllib.parse import urlencode

from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
                                      RefreshToken, TokenError, construct_redirect_uri)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

ACCESS_TTL = 3600              # 1 h
REFRESH_TTL = 90 * 24 * 3600   # 90 days, renewed on every use
CODE_TTL = 300
PENDING_TTL = 600
MAX_FAILS, LOCK_SECS = 5, 900


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def hash_password(pw: str, salt: str | None = None) -> dict:
    salt = salt or secrets.token_hex(16)
    return {"salt": salt, "hash": hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 300_000).hex()}


class Store:
    """auth.json: password hash, API key hashes, registered clients, token hashes."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self._mtime = None
        self.d = {}
        self.reload()

    def reload(self):
        """Re-read auth.json if another process (set-password, add-key, revoke-all) changed it."""
        try:
            m = os.stat(self.path).st_mtime_ns
        except FileNotFoundError:
            m = None
        if m != self._mtime:
            try:
                self.d = json.loads(self.path.read_text(encoding="utf-8")) if m else {}
            except (ValueError, OSError):
                return
            self._mtime = m
        for k in ("clients", "access", "refresh", "keys"):
            self.d.setdefault(k, {})

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.d, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)
        self._mtime = os.stat(self.path).st_mtime_ns
        try:
            os.chmod(self.path, 0o600)
        except Exception:
            pass

    def prune(self):
        now = time.time()
        for k in ("access", "refresh"):
            self.d[k] = {h: v for h, v in self.d[k].items() if (v.get("expires_at") or now + 1) > now}

    # password
    def has_password(self):
        self.reload()
        return bool(self.d.get("password"))

    def set_password(self, pw):
        with self.lock:
            self.reload()
            self.d["password"] = hash_password(pw)
            # a new password signs every client out
            self.d["access"], self.d["refresh"] = {}, {}
            self.save()

    def check_password(self, pw):
        self.reload()
        p = self.d.get("password")
        return bool(p) and hmac.compare_digest(hash_password(pw, p["salt"])["hash"], p["hash"])

    # one-time setup link (lets the owner set the first password from any browser, e.g. a phone)
    def new_setup(self, ttl=900):
        tok = secrets.token_urlsafe(32)
        with self.lock:
            self.reload()
            self.d["setup"] = {"hash": _h(tok), "expires_at": int(time.time()) + ttl}
            self.save()
        return tok

    def setup_valid(self, tok):
        self.reload()
        st = self.d.get("setup") or {}
        return (bool(tok) and not self.has_password() and st.get("expires_at", 0) > time.time()
                and hmac.compare_digest(_h(tok), st.get("hash", "")))

    def finish_setup(self, pw):
        with self.lock:
            self.reload()
            self.d.pop("setup", None)
        self.set_password(pw)

    # API keys
    def add_key(self, name):
        key = "ncm_" + secrets.token_urlsafe(32)
        with self.lock:
            self.reload()
            self.d["keys"][_h(key)] = {"name": name, "created": int(time.time())}
            self.save()
        return key

    def revoke_all(self):
        with self.lock:
            self.reload()
            self.d["access"], self.d["refresh"], self.d["keys"], self.d["clients"] = {}, {}, {}, {}
            self.save()


class Provider:
    """OAuthAuthorizationServerProvider for FastMCP."""

    def __init__(self, store: Store, public_url: str, log=print):
        self.s = store
        self.public = public_url.rstrip("/")
        self.log = log
        self.pending = {}   # request id -> (client_id, AuthorizationParams, created)
        self.codes = {}     # code -> AuthorizationCode
        self.fails = []     # times of recent wrong passwords

    # clients (dynamic registration)
    async def get_client(self, client_id):
        self.s.reload()
        c = self.s.d["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(c) if c else None

    async def register_client(self, client_info):
        with self.s.lock:
            self.s.reload()
            self.s.d["clients"][client_info.client_id] = client_info.model_dump(mode="json", exclude_none=True)
            self.s.save()
        self.log(f"oauth: registered client {client_info.client_name!r}")

    # authorize: send the browser to our password page
    async def authorize(self, client, params: AuthorizationParams) -> str:
        if not self.s.has_password():
            raise AuthorizeError("access_denied", "The server owner has not set a password yet (run: set-password).")
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if now - v[2] < PENDING_TTL}
        rid = secrets.token_urlsafe(24)
        self.pending[rid] = (client.client_id, params, now)
        return f"{self.public}/oauth/login?" + urlencode({"req": rid})

    async def login_page(self, request: Request) -> Response:
        rid = request.query_params.get("req") or ""
        if request.method == "POST":
            form = await request.form()
            rid = str(form.get("req") or "")
        item = self.pending.get(rid)
        if not item or time.time() - item[2] > PENDING_TTL:
            return HTMLResponse(_page("This sign-in link has expired. Start again from your app.",
                                      "登录链接已过期，请回到应用里重新开始。"), status_code=400)
        client_id, params, _ = item
        client = self.s.d["clients"].get(client_id) or {}
        name = client.get("client_name") or "An MCP client"
        if request.method == "GET":
            return HTMLResponse(_form(rid, name))
        now = time.time()
        self.fails = [t for t in self.fails if now - t < LOCK_SECS]
        if len(self.fails) >= MAX_FAILS:
            return HTMLResponse(_form(rid, name, "Too many wrong passwords. Try again in 15 minutes. · 密码错误次数太多，请 15 分钟后再试。"), status_code=429)
        if str(form.get("action")) == "deny":
            self.pending.pop(rid, None)
            return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), error="access_denied", state=params.state), 302)
        if not self.s.check_password(str(form.get("password") or "")):
            self.fails.append(now)
            self.log("oauth: wrong password")
            return HTMLResponse(_form(rid, name, "Wrong password. · 密码不对。"), status_code=401)
        self.pending.pop(rid, None)
        code = secrets.token_urlsafe(32)
        self.codes[code] = AuthorizationCode(
            code=code, scopes=params.scopes or [], expires_at=now + CODE_TTL, client_id=client_id,
            code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly, resource=params.resource)
        self.log(f"oauth: approved {name!r}")
        return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state), 302)

    async def setup_page(self, request: Request) -> Response:
        if request.method == "POST":
            form = await request.form()
            tok = str(form.get("t") or "")
        else:
            tok = request.query_params.get("t") or ""
        if self.s.has_password():
            return HTMLResponse(_page("A password is already set. This link no longer works.",
                                      "已经设过密码了，这个链接不能再用。"), status_code=410)
        if not self.s.setup_valid(tok):
            return HTMLResponse(_page("This setup link is invalid or has expired.",
                                      "这个设置链接无效或已过期。"), status_code=403)
        if request.method == "GET":
            return HTMLResponse(_setup_form(tok))
        pw, pw2 = str(form.get("password") or ""), str(form.get("password2") or "")
        if len(pw) < 12:
            return HTMLResponse(_setup_form(tok, "At least 12 characters. · 至少 12 位。"), status_code=400)
        if pw != pw2:
            return HTMLResponse(_setup_form(tok, "The two entries differ. · 两次输入不一样。"), status_code=400)
        self.s.finish_setup(pw)
        self.log("oauth: password set through the setup link")
        return HTMLResponse(_page("Password set. You can close this page and add the connector in your app.",
                                  "密码设好了。可以关掉这个页面，去应用里添加连接器了。"))

    # codes and tokens
    async def load_authorization_code(self, client, authorization_code):
        c = self.codes.get(authorization_code)
        if c and c.client_id == client.client_id and c.expires_at > time.time():
            return c
        return None

    def _issue(self, client_id, scopes, resource):
        at, rt = secrets.token_urlsafe(32), secrets.token_urlsafe(40)
        now = int(time.time())
        with self.s.lock:
            self.s.reload()
            self.s.prune()
            self.s.d["access"][_h(at)] = {"client_id": client_id, "scopes": scopes, "expires_at": now + ACCESS_TTL, "resource": resource}
            self.s.d["refresh"][_h(rt)] = {"client_id": client_id, "scopes": scopes, "expires_at": now + REFRESH_TTL, "resource": resource}
            self.s.save()
        return OAuthToken(access_token=at, token_type="Bearer", expires_in=ACCESS_TTL, refresh_token=rt,
                          scope=" ".join(scopes) or None)

    async def exchange_authorization_code(self, client, authorization_code):
        if self.codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "authorization code already used")
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource)

    async def load_refresh_token(self, client, refresh_token):
        self.s.reload()
        v = self.s.d["refresh"].get(_h(refresh_token))
        if v and v["client_id"] == client.client_id and v["expires_at"] > time.time():
            return RefreshToken(token=refresh_token, **v)
        return None

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        with self.s.lock:
            self.s.d["refresh"].pop(_h(refresh_token.token), None)
        return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token):
        self.s.reload()
        h = _h(token)
        v = self.s.d["access"].get(h)
        if v and v["expires_at"] > time.time():
            return AccessToken(token=token, **v)
        k = self.s.d["keys"].get(h)
        if k:
            return AccessToken(token=token, client_id="api-key:" + k["name"], scopes=[])
        return None

    async def revoke_token(self, token):
        with self.s.lock:
            self.s.d["access"].pop(_h(token.token), None)
            self.s.d["refresh"].pop(_h(token.token), None)
            self.s.save()


_CSS = ("body{font:16px/1.5 -apple-system,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;background:#f5f5f7;"
        "margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center}"
        ".c{background:#fff;border-radius:14px;box-shadow:0 2px 16px #0001;padding:28px;width:min(360px,88vw)}"
        "h1{font-size:19px;margin:0 0 6px;color:#c20c0c}p{color:#555;margin:6px 0 16px}"
        "input{width:100%;box-sizing:border-box;font-size:16px;padding:10px;border:1px solid #ccc;border-radius:8px}"
        ".b{display:flex;gap:10px;margin-top:14px}button{flex:1;font-size:16px;padding:10px;border-radius:8px;border:0;cursor:pointer}"
        ".y{background:#c20c0c;color:#fff}.n{background:#eee}.e{color:#c20c0c;font-size:14px}")


def _page(en, zh):
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            f"<title>NetEase Cloud Music MCP</title><style>{_CSS}</style><div class=c><h1>NetEase Cloud Music MCP</h1>"
            f"<p>{html.escape(en)}<br>{html.escape(zh)}</p></div>")


def _form(rid, client_name, err=""):
    n = html.escape(client_name)
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            f"<title>Allow access · 授权</title><style>{_CSS}</style><div class=c>"
            f"<h1>NetEase Cloud Music MCP</h1>"
            f"<p><b>{n}</b> wants to use your NetEase Cloud Music account on this server.<br>"
            f"<b>{n}</b> 想要使用这台服务器上的网易云音乐账号。</p>"
            f"<form method=post><input type=hidden name=req value='{html.escape(rid)}'>"
            f"<input type=password name=password placeholder='Server password · 服务器密码' autofocus autocomplete=current-password>"
            f"{f'<p class=e>{html.escape(err)}</p>' if err else ''}"
            # Allow comes first in the markup so that Enter in the password field allows; row-reverse keeps it on the right
            f"<div class=b style='flex-direction:row-reverse'><button class=y name=action value=allow>Allow · 允许</button>"
            f"<button class=n name=action value=deny>Deny · 拒绝</button></div></form></div>")


def _setup_form(tok, err=""):
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            f"<title>Set password · 设置密码</title><style>{_CSS}</style><div class=c>"
            f"<h1>NetEase Cloud Music MCP</h1>"
            f"<p>Set the password that MCP clients must enter before they can use this server (12+ characters).<br>"
            f"设置服务器密码：以后客户端连接时要输入它（至少 12 位）。</p>"
            f"<form method=post><input type=hidden name=t value='{html.escape(tok)}'>"
            f"<input type=text name=username value='ncm' autocomplete=username hidden>"
            f"<input type=password name=password placeholder='Password · 密码' autocomplete=new-password autofocus>"
            f"<div style='height:10px'></div>"
            f"<input type=password name=password2 placeholder='Again · 再输一遍' autocomplete=new-password>"
            f"{f'<p class=e>{html.escape(err)}</p>' if err else ''}"
            f"<div class=b><button class=y>Save · 保存</button></div></form></div>")
