# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "mcp>=1.26.0,<2",
#   "uvicorn>=0.34.0",
#   "requests>=2.31",
#   "pycryptodome>=3.20",
#   "qrcode[pil]>=7.4",
# ]
# ///
"""NetEase Cloud Music MCP: search the catalogue and manage your own library (playlists, liked
songs, daily recommendations) through music.163.com's web API. Sign in by scanning a QR code with
the NetEase Cloud Music app; no password ever passes through the server.

Runs over stdio by default (Claude Desktop / Claude Code). `--http` serves Streamable HTTP on
127.0.0.1 (for a tunnel such as Tailscale Funnel); set NCM_MCP_PATH to a secret path when exposed.

What tools tell the model: a normal result carries no "in case of trouble" text. A failure carries
only an error code; what it means and what can be done is in ncm_troubleshoot."""
import argparse, base64, functools, getpass, hashlib, io, json, os, pathlib, random, secrets, string, sys, threading, time, traceback
from typing import Annotated, Any, Literal

from pydantic import Field


def _count(default_max, what):
    """An int parameter whose range shows up in the tool's schema. Out-of-range values are clamped, not refused."""
    return Annotated[int, Field(description=f"{what}, 1 to {default_max}", json_schema_extra={"minimum": 1, "maximum": default_max})]


_Offset = Annotated[int, Field(description="How many to skip (for paging); use nextOffset from the previous result",
                               json_schema_extra={"minimum": 0})]


# NetEase's playlist tags as the app lists them (the web catalogue lacks 小语种, 另类/独立, 音乐剧 and 性感). A tag
# outside this list makes NetEase silently drop all of a playlist's tags, so only these are accepted.
_TAG_NAMES = (
    "华语", "欧美", "日语", "韩语", "粤语", "小语种",
    "流行", "摇滚", "民谣", "电子", "舞曲", "说唱", "轻音乐", "爵士", "乡村", "R&B/Soul", "古典", "民族", "英伦",
    "金属", "朋克", "蓝调", "雷鬼", "世界音乐", "拉丁", "另类/独立", "New Age", "古风", "后摇", "Bossa Nova", "音乐剧",
    "清晨", "夜晚", "学习", "工作", "午休", "下午茶", "地铁", "驾车", "运动", "旅行", "散步", "酒吧",
    "怀旧", "清新", "浪漫", "性感", "伤感", "治愈", "放松", "孤独", "感动", "兴奋", "快乐", "安静", "思念",
    "综艺", "影视原声", "ACG", "儿童", "校园", "游戏", "70后", "80后", "90后", "00后", "网络歌曲", "KTV", "经典",
    "翻唱", "吉他", "钢琴", "器乐", "榜单",
)
_Tag = Literal[_TAG_NAMES]
_Tags = Annotated[list[_Tag] | None, Field(description="Up to 3 playlist tags", max_length=3)]

import qrcode
import requests
from Crypto.Cipher import AES
from mcp.server.fastmcp import FastMCP, Image
from mcp.server.transport_security import TransportSecuritySettings

HOME = pathlib.Path(os.environ.get("NCM_MCP_HOME") or (pathlib.Path.home() / ".config" / "netease-music-mcp"))
SESSION_FILE = HOME / "session.json"
LOG_FILE = HOME / "server.log"
BASE = "https://music.163.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")

PORT = int(os.environ.get("NCM_MCP_PORT", "8790"))
MCP_PATH = os.environ.get("NCM_MCP_PATH", "/mcp")
# HTTP mode is protected by OAuth (plus optional API keys) unless --no-auth is given. The public URL
# is where clients reach this server (e.g. through a tunnel); it is the OAuth issuer.
_HTTP_AUTH = "--http" in sys.argv and "--no-auth" not in sys.argv
PUBLIC_URL = (os.environ.get("NCM_MCP_PUBLIC_URL") or f"http://127.0.0.1:{PORT}").rstrip("/")
_auth_kwargs = {}
_provider = None
if _HTTP_AUTH:
    import ncm_auth
    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
    _provider = ncm_auth.Provider(ncm_auth.Store(HOME / "auth.json"), PUBLIC_URL, log=lambda m: log(m))
    _auth_kwargs = dict(
        auth_server_provider=_provider,
        auth=AuthSettings(
            issuer_url=PUBLIC_URL, resource_server_url=PUBLIC_URL + MCP_PATH, validate_token_resource=False,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True)),
    )

# Optional server icon (MCP serverInfo.icons). Not shipped with the project: point NCM_MCP_ICON at an image
# file of your own. In HTTP mode the server serves it at <public url>/icon.<ext>.
_ICON_FILE = pathlib.Path(os.environ["NCM_MCP_ICON"]) if os.environ.get("NCM_MCP_ICON") else None
_ICON_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".svg": "image/svg+xml", ".webp": "image/webp"}
_icon_kwargs = {}
if _ICON_FILE and _ICON_FILE.is_file() and _ICON_FILE.suffix.lower() in _ICON_TYPES:
    from mcp.types import Icon
    _icon_mime = _ICON_TYPES[_ICON_FILE.suffix.lower()]
    if "--http" in sys.argv:
        _icon_src = f"{PUBLIC_URL}/icon{_ICON_FILE.suffix.lower()}"
    else:
        _icon_src = f"data:{_icon_mime};base64," + base64.b64encode(_ICON_FILE.read_bytes()).decode()
    _icon_kwargs = {"icons": [Icon(src=_icon_src, mimeType=_icon_mime)]}

mcp = FastMCP(
    "NetEase Cloud Music", stateless_http=True, host="127.0.0.1", port=PORT, streamable_http_path=MCP_PATH,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False), **_auth_kwargs, **_icon_kwargs,
)


def _tool(fn):
    """Register fn as a tool whose dict result reaches clients as one-line JSON text (plus the same dict as
    structured content). fn itself stays a plain function, so tools can call each other."""
    from mcp.types import CallToolResult, TextContent

    @functools.wraps(fn)
    def as_tool(*a, **k):
        out = fn(*a, **k)
        if not isinstance(out, dict):
            return out
        text = json.dumps(out, ensure_ascii=False, separators=(",", ":"), default=str)
        return CallToolResult(content=[TextContent(type="text", text=text)], structuredContent=out)
    mcp.tool()(as_tool)
    return fn

if _icon_kwargs and "--http" in sys.argv:
    @mcp.custom_route(f"/icon{_ICON_FILE.suffix.lower()}", methods=["GET"])
    async def _icon(request):
        from starlette.responses import Response
        return Response(_ICON_FILE.read_bytes(), media_type=_icon_mime, headers={"Cache-Control": "public, max-age=86400"})

if _provider:
    @mcp.custom_route("/oauth/login", methods=["GET", "POST"])
    async def _oauth_login(request):
        return await _provider.login_page(request)

    @mcp.custom_route("/oauth/setup", methods=["GET", "POST"])
    async def _oauth_setup(request):
        return await _provider.setup_page(request)


def log(msg):
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(time.strftime("[%m-%d %H:%M:%S] ") + str(msg)[:2000] + "\n")
    except Exception:
        pass


# ─── errors ──────────────────────────────────────────────────────────────────

class NcmError(Exception):
    """A failure the model sees as a bare code (plus NetEase's own message for NCM_REJECTED)."""
    def __init__(self, code, detail=""):
        self.code, self.detail = code, detail
        super().__init__(code + (f": {detail}" if detail else "") + " (see ncm_troubleshoot)")


HANDBOOK = {
    "SIGN_IN_NEEDED": {
        "what": "This tool needs a signed-in NetEase Cloud Music account and there is none (or it was signed out).",
        "model_can": "Call ncm_login to get a QR code and show it to the user.",
        "user_can": "Scan the QR code with the NetEase Cloud Music app (Me / 我的 → scan icon) and confirm on the phone.",
    },
    "NCM_UNREACHABLE": {
        "what": "music.163.com did not answer (network problem or timeout).",
        "model_can": "Try once more a little later. Do not loop. If the call was a change (creating a playlist, adding songs), first check whether it happened, so it isn't done twice.",
        "user_can": "Check the computer running this server is online.",
    },
    "NCM_REJECTED": {
        "what": "NetEase refused the request and gave the reason shown after the code (for example an id that does not exist, or a playlist that is not yours).",
        "model_can": "Read the reason; fix the input if it was wrong. Do not repeat the same request.",
        "user_can": "Nothing, unless the reason says otherwise.",
    },
    "RATE_LIMITED": {
        "what": "NetEase's anti-abuse system refused the request (too many requests, or it judged the network risky).",
        "model_can": "Stop calling tools for a few minutes and tell the user.",
        "user_can": "Wait a while. If it keeps happening, open music.163.com in a browser once while signed in.",
    },
    "TOOL_FAULT": {
        "what": "Something unexpected went wrong inside this MCP server (details are in its log).",
        "model_can": "Tell the user this tool failed. Do not retry the same call.",
        "user_can": "Report it to whoever maintains the server, with the time it happened.",
    },
}


def _coded(fn):
    @functools.wraps(fn)
    def w(*a, **k):
        try:
            return fn(*a, **k)
        except NcmError as e:
            log(f"{fn.__name__}: {e}")
            raise
        except requests.RequestException as e:
            log(f"{fn.__name__}: network {e!r}")
            raise NcmError("NCM_UNREACHABLE")
        except Exception:
            log(f"{fn.__name__}: {traceback.format_exc()}")
            raise NcmError("TOOL_FAULT")
    return w


# ─── weapi ───────────────────────────────────────────────────────────────────
# music.163.com's web player encrypts every request body: AES-CBC with a fixed key, then AES-CBC
# again with a random key that is sent RSA-encrypted (no padding) next to it.

_PRESET = b"0CoJUm6Qyw8W8jud"
_IV = b"0102030405060708"
_MOD = int(
    "00e0b509f6259df8642dbc35662901477df22677ec152b5ff68ace615bb7b725152b3ab17a876aea8a5aa76d2e41"
    "7629ec4ee341f56135fccf695280104e0312ecbda92557c93870114af6c9d05c4f7f0c3685b7a46bee255932575c"
    "ce10b424d813cfe4875d3e82047b97ddef52741d546b8e289dc6935b3ece0462db0a22b8e7", 16)


def _aes(data: bytes, key: bytes) -> bytes:
    pad = 16 - len(data) % 16
    return base64.b64encode(AES.new(key, AES.MODE_CBC, _IV).encrypt(data + bytes([pad]) * pad))


def _weapi_form(obj) -> dict:
    sk = "".join(random.choice(string.ascii_letters + string.digits) for _ in range(16)).encode()
    params = _aes(_aes(json.dumps(obj, separators=(",", ":")).encode(), _PRESET), sk).decode()
    enc = format(pow(int(sk[::-1].hex(), 16), 0x10001, _MOD), "x").zfill(256)
    return {"params": params, "encSecKey": enc}


_lock = threading.Lock()
_session = None


def _load_session():
    global _session
    with _lock:
        if _session is None:
            s = requests.Session()
            s.headers.update({"User-Agent": UA, "Referer": BASE + "/", "Origin": BASE})
            try:
                data = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
                for k, v in data.get("cookies", {}).items():
                    s.cookies.set(k, v, domain=".music.163.com", path="/")
            except FileNotFoundError:
                pass
            except Exception as e:
                log(f"session file unreadable: {e!r}")
            if not s.cookies.get("NMTID"):
                try:
                    s.get(BASE + "/", timeout=15)
                except requests.RequestException:
                    pass
            _session = s
        return _session


def _save_session(s):
    HOME.mkdir(parents=True, exist_ok=True)
    keep = {c.name: c.value for c in s.cookies if c.domain.endswith("163.com")}
    SESSION_FILE.write_text(json.dumps({"cookies": keep, "savedAt": int(time.time())}), encoding="utf-8")
    try:
        os.chmod(SESSION_FILE, 0o600)
    except Exception:
        pass


def _signed_in_cookie() -> bool:
    return bool(_load_session().cookies.get("MUSIC_U"))


# NetEase answers "操作频繁" (405) when requests come too fast, and keeps refusing for a while.
# All requests go out one at a time with a short gap; after a 405 the server stops calling NetEase for a minute
# instead of making the block last longer.
_PACE = 0.3
_COOLDOWN = 60
_pace_lock = threading.Lock()
_pace = {"last": 0.0, "cool_until": 0.0}


def _wait_turn():
    with _pace_lock:
        now = time.time()
        if now < _pace["cool_until"]:
            raise NcmError("RATE_LIMITED")
        gap = _pace["last"] + _PACE - now
        if gap > 0:
            time.sleep(gap)
        _pace["last"] = time.time()


def _cool_down():
    _pace["cool_until"] = time.time() + _COOLDOWN
    log(f"NetEase says too frequent; pausing calls for {_COOLDOWN}s")


# NetEase quietly closes kept-alive connections that sit idle; the next request on one fails with
# "Remote end closed connection without response". So after a pause the pooled connections are dropped first,
# and a request that still hits a dead connection is sent once more on a fresh one — except the few that
# could take effect twice (creating a playlist, adding songs).
_IDLE_RESET = 30
_net = {"last": 0.0}


def _post(s, url, retry, **kw):
    if time.time() - _net["last"] > _IDLE_RESET:
        s.close()
    try:
        r = s.post(url, **kw)
    except requests.ConnectionError as e:
        if not retry:
            raise
        log(f"connection dropped ({type(e).__name__}); retrying once on a new connection")
        s.close()
        _wait_turn()
        r = s.post(url, **kw)
    _net["last"] = time.time()
    return r


def api(path, obj=None, need_login=False):
    """POST /weapi/<path>; returns the JSON body, or raises NcmError."""
    s = _load_session()
    if need_login and not s.cookies.get("MUSIC_U"):
        raise NcmError("SIGN_IN_NEEDED")
    csrf = s.cookies.get("__csrf") or ""
    body = dict(obj or {})
    body["csrf_token"] = csrf
    _wait_turn()
    once = path == "playlist/create" or (path == "playlist/manipulate/tracks" and body.get("op") == "add")
    r = _post(s, f"{BASE}/weapi/{path}", not once, params={"csrf_token": csrf}, data=_weapi_form(body), timeout=20)
    if r.status_code >= 500:
        raise NcmError("NCM_UNREACHABLE")
    try:
        j = r.json()
    except ValueError:
        log(f"{path}: HTTP {r.status_code} non-JSON {r.text[:200]!r}")
        raise NcmError("NCM_UNREACHABLE")
    code = j.get("code")
    if code == 200:
        return j
    msg = j.get("message") or j.get("msg") or ""
    log(f"{path}: code {code} {msg!r}")
    if code in (301, 302) or code == 50000005 and need_login:
        raise NcmError("SIGN_IN_NEEDED")
    if code in (405, 509):
        _cool_down()
    if code in (-460, -462, 405, 509):
        raise NcmError("RATE_LIMITED")
    raise NcmError("NCM_REJECTED", f"{code} {msg}".strip())


# ─── shaping ─────────────────────────────────────────────────────────────────

def _song(s, priv=None):
    """One compact song from either song/detail ('ar','al','dt') or search/get ('artists','album','duration')."""
    ar = s.get("ar") or s.get("artists") or []
    al = s.get("al") or s.get("album") or {}
    out = {
        "id": s["id"],
        "name": s.get("name"),
        "artists": [a.get("name") for a in ar if a.get("name")],
        "album": al.get("name"),
        "albumId": al.get("id"),
        "duration": _mmss(s.get("dt") or s.get("duration")),
    }
    if s.get("alia") or s.get("alias"):
        out["alias"] = (s.get("alia") or s.get("alias"))[0]
    fee = s.get("fee")
    if fee in (1, 4):
        out["vip"] = True
    p = priv  # only from the desktop client's API: the web API marks many songs unplayable from outside China
    if p is not None and (p.get("st", 0) < 0 or p.get("pl", 1) == 0) and p.get("cs") is not True:
        out["playable"] = False
    return out


def _mmss(ms):
    if not ms:
        return None
    sec = int(ms) // 1000
    return f"{sec // 60}:{sec % 60:02d}"


def _client_detail(ids):
    """Song details and privileges as the desktop client sees them (eapi). The web player's API (weapi)
    applies stricter rules to IPs outside mainland China and marks songs unplayable that the apps play fine."""
    songs, privs = {}, {}
    todo = [ids[i:i + 400] for i in range(0, len(ids), 400)]
    while todo:
        chunk = todo.pop(0)
        j = _eapi("/api/v3/song/detail", {"c": json.dumps([{"id": x} for x in chunk])})
        if j.get("code") == 404:   # none of these songs exists any more (removed from NetEase)
            continue
        if j.get("code") != 200:
            log(f"eapi song/detail: {str(j)[:200]}")
            if j.get("code") in (-460, -462, 405):
                raise NcmError("RATE_LIMITED")
            raise NcmError("NCM_REJECTED", f"{j.get('code')} {j.get('message') or ''}".strip())
        songs.update({x["id"]: x for x in j.get("songs") or []})
        privs.update({x["id"]: x for x in j.get("privileges") or []})
    return songs, privs


_SONG_TTL = 600
_song_cache = {}   # id -> (time, shaped song); cleared on sign-in / sign-out


def _songs_by_id(ids):
    ids = [int(i) for i in ids]
    now = time.time()
    missing = [x for x in dict.fromkeys(ids) if not (x in _song_cache and now - _song_cache[x][0] < _SONG_TTL)]
    if missing:
        songs, privs = _client_detail(missing)
        if not _signed_in_cookie():
            privs = {}  # a guest may play nothing at all; that says nothing about the song
        for x in missing:
            # a song NetEase no longer has is remembered as None, so it isn't asked for again and again
            _song_cache[x] = (now, _song(songs[x], privs.get(x)) if x in songs else None)
    return [dict(_song_cache[x][1]) for x in ids if x in _song_cache and _song_cache[x][1]]


def _matches(song, words):
    text = " ".join([song.get("name") or "", song.get("alias") or "", song.get("album") or "", *song.get("artists", [])]).lower()
    return all(w in text for w in words)


def _find_tracks(tracks, find, key, limit, offset):
    """Search a playlist's songs on the server: only the matches (with their position) go to the model."""
    words = find.lower().split()
    songs = {x["id"]: x for x in _songs_by_id([t["id"] for t in tracks])}
    hits = []
    for pos, t in enumerate(tracks, 1):
        sg = songs.get(t["id"])
        if sg and _matches(sg, words):
            sg = dict(sg, position=pos)
            if t.get("at"):
                sg[key] = _when(t["at"])
            hits.append(sg)
    page = hits[int(offset):int(offset) + max(1, min(int(limit), 500))]
    out = {"found": len(hits), "songs": page}
    if int(offset) + len(page) < len(hits):
        out["nextOffset"] = int(offset) + len(page)
    return out


def _mark_playable(out):
    """Set playable=False on songs (already shaped by _song) that the client says can't be played."""
    ids = [x["id"] for x in out]
    if ids and _signed_in_cookie():
        _, privs = _client_detail(ids)
        for x in out:
            x.pop("playable", None)
            if x["id"] in privs and _song({"id": x["id"]}, privs[x["id"]]).get("playable") is False:
                x["playable"] = False
    return out


def _playlist_head(p):
    out = {
        "id": p["id"], "name": p.get("name"), "tracks": p.get("trackCount"),
        "creator": (p.get("creator") or {}).get("nickname"),
    }
    if p.get("playCount"):
        out["plays"] = p["playCount"]
    if p.get("privacy") == 10:
        out["private"] = True
    if p.get("specialType") == 5:
        out["likedSongs"] = True
    if p.get("tags"):
        out["tags"] = p["tags"]
    return out


_me_cache = {}


def _me():
    if _me_cache.get("uid") and _me_cache.get("cookie") == _load_session().cookies.get("MUSIC_U"):
        return _me_cache
    j = api("w/nuser/account/get", need_login=True)
    acc, prof = j.get("account") or {}, j.get("profile") or {}
    if not acc.get("id") or not prof:
        raise NcmError("SIGN_IN_NEEDED")
    _me_cache.update(uid=acc["id"], nickname=prof.get("nickname"), vip=acc.get("vipType", 0) > 0,
                     cookie=_load_session().cookies.get("MUSIC_U"))
    return _me_cache


# ─── sign-in ─────────────────────────────────────────────────────────────────

# The web player's QR flow (weapi, type=1) is stopped by NetEase's risk check at the confirm step
# (code 8821, "behaviour verification"): a script carries none of the browser fingerprint tokens.
# The desktop client's flow (eapi on interface.music.163.com, type=3, a chainId in the QR URL and
# a stable deviceId) goes through. Tested 2026-12-05 from outside mainland China.

_EAPI_KEY = b"e82ckenh8dichen8"
_PC_APPVER = "3.1.17.204416"
_PC_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
          f"Chrome/91.0.4472.164 NeteaseMusicDesktop/{_PC_APPVER}")


def _eapi_form(path, obj) -> dict:
    text = json.dumps(obj, separators=(",", ":"))
    dig = hashlib.md5(f"nobody{path}use{text}md5forencrypt".encode()).hexdigest()
    data = f"{path}-36cd479b6b5-{text}-36cd479b6b5-{dig}".encode()
    pad = 16 - len(data) % 16
    return {"params": AES.new(_EAPI_KEY, AES.MODE_ECB).encrypt(data + bytes([pad]) * pad).hex().upper()}


def _device_id():
    f = HOME / "device.json"
    try:
        return json.loads(f.read_text(encoding="utf-8"))["deviceId"]
    except Exception:
        d = "".join(random.choice("0123456789ABCDEF") for _ in range(32))
        HOME.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"deviceId": d}), encoding="utf-8")
        return d


def _eapi(path, obj):
    """POST to the desktop client's eapi; `path` like /api/login/qrcode/unikey."""
    dev = _device_id()
    h = {"os": "pc", "appver": _PC_APPVER, "osver": "Microsoft-Windows-10-Professional-build-19045-64bit",
         "deviceId": dev, "sDeviceId": dev, "versioncode": "140", "buildver": str(int(time.time())),
         "resolution": "1920x1080", "channel": "netease",
         "requestId": f"{int(time.time() * 1000)}_{random.randint(0, 9999):04d}"}
    s = _load_session()
    h["__csrf"] = s.cookies.get("__csrf") or ""
    if s.cookies.get("MUSIC_U"):
        h["MUSIC_U"] = s.cookies.get("MUSIC_U")
    _wait_turn()
    r = _post(s, "https://interface.music.163.com/eapi" + path[4:], True,
               data=_eapi_form(path, {**obj, "header": json.dumps(h), "e_r": False}),
               headers={"User-Agent": _PC_UA, "Cookie": "; ".join(f"{k}={v}" for k, v in h.items())},
               timeout=15)
    j = r.json()
    if j.get("code") in (405, 509):
        _cool_down()
    return j


_login = {"key": None, "state": None}


def _poll_login(key):
    end = time.time() + 300
    while time.time() < end and _login["key"] == key:
        try:
            code = _eapi("/api/login/qrcode/client/login", {"key": key, "type": 3}).get("code")
            if code == 802:
                _login["state"] = "scanned"
            elif code == 800:
                _login["state"] = "expired"
                return
            elif code == 803:
                _save_session(_load_session())
                _me_cache.clear()
                _song_cache.clear()
                _login["state"] = "signed_in"
                log("signed in by QR")
                return
            elif code != 801:
                _login["state"] = f"refused ({code})"
                log(f"qr poll: code {code}")
                return
        except Exception as e:
            log(f"qr poll: {e!r}")
        time.sleep(2.5)
    if _login["key"] == key and _login["state"] != "signed_in":
        _login["state"] = "expired"


def _new_qr():
    """Start a QR sign-in; returns the PNG bytes. A background thread waits for the scan."""
    j = _eapi("/api/login/qrcode/unikey", {"type": 3})
    if j.get("code") != 200 or not j.get("unikey"):
        raise NcmError("NCM_REJECTED", f"{j.get('code')} {j.get('message') or ''}".strip())
    key = j["unikey"]
    _login.update(key=key, state="waiting")
    threading.Thread(target=_poll_login, args=(key,), daemon=True).start()
    url = f"{BASE}/login?codekey={key}&chainId=v1_{_device_id()}_pc_login_{int(time.time() * 1000)}"
    buf = io.BytesIO()
    qrcode.make(url, box_size=8, border=2).save(buf, format="PNG")
    png = buf.getvalue()
    # a short-lived page showing the same QR, for clients that don't display images
    _login["page"] = (secrets.token_urlsafe(16), png, time.time() + 300)
    return png


@_tool
@_coded
def ncm_login() -> list:
    """Sign in to NetEase Cloud Music: returns a QR code to show the user, who scans it in the NetEase Cloud Music app and confirms. Valid for about 3 minutes."""
    png = _new_qr()
    text = ("Show this QR code to the user. They scan it with the NetEase Cloud Music app and confirm on the phone; "
            "afterwards ncm_status shows whether sign-in finished.")
    if "--http" in sys.argv:
        text += (f" If the image can't be shown, give the user this link to the same QR code (valid 5 minutes): "
                 f"{PUBLIC_URL}/login/qr?k={_login['page'][0]}")
    return [Image(data=png, format="png"), text]


if "--http" in sys.argv:
    @mcp.custom_route("/login/qr", methods=["GET"])
    async def _qr_page(request):
        from starlette.responses import HTMLResponse
        page = _login.get("page")
        ok = page and secrets.compare_digest(request.query_params.get("k", ""), page[0]) and time.time() < page[2]
        head = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                "<title>网易云音乐登录</title><style>body{font:16px/1.5 -apple-system,'PingFang SC','Microsoft YaHei',"
                "sans-serif;background:#f5f5f7;margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center}"
                ".c{background:#fff;border-radius:14px;box-shadow:0 2px 16px #0001;padding:24px;text-align:center;"
                "width:min(340px,88vw)}h1{font-size:19px;margin:0 0 8px;color:#c20c0c}img{width:100%;image-rendering:pixelated}"
                "p{color:#555;margin:8px 0 0}</style><div class=c><h1>NetEase Cloud Music</h1>")
        if not ok:
            return HTMLResponse(head + "<p>This QR code has expired. Ask your assistant to sign in again.<br>"
                                "二维码已过期，请让助手重新生成。</p></div>", status_code=410)
        if _login.get("state") == "signed_in":
            return HTMLResponse(head + "<p>Signed in. You can close this page.<br>已登录，可以关掉这个页面了。</p></div>")
        img = base64.b64encode(page[1]).decode()
        return HTMLResponse(head + "<meta http-equiv=refresh content=4>"
                            f"<img src='data:image/png;base64,{img}' alt='QR'>"
                            "<p>Scan with the NetEase Cloud Music app and confirm.<br>用网易云音乐 App 扫码，并在手机上确认。</p></div>",
                            headers={"Cache-Control": "no-store"})


@_tool
@_coded
def ncm_status() -> dict[str, Any]:
    """Whether the server can reach NetEase and which account is signed in."""
    out = {}
    if _login.get("state") in ("waiting", "scanned", "expired"):
        out["qrLogin"] = _login["state"]
    if not _signed_in_cookie():
        api("search/suggest/web", {"s": "a"})
        out["signedIn"] = False
        return out
    try:
        me = _me()
        out.update(signedIn=True, nickname=me["nickname"], userId=me["uid"], vip=me["vip"])
    except NcmError as e:
        if e.code != "SIGN_IN_NEEDED":
            raise
        out["signedIn"] = False
    return out


@_tool
def ncm_troubleshoot(code: str) -> dict[str, Any]:
    """Explains an error code returned by another NetEase Cloud Music tool."""
    return HANDBOOK.get(code.strip().upper()) or {"what": "Unknown code.", "codes": sorted(HANDBOOK)}


@_tool
@_coded
def ncm_logout() -> dict[str, Any]:
    """Sign out and forget the saved NetEase session on this server."""
    global _session
    try:
        api("logout", need_login=False)
    except NcmError:
        pass
    with _lock:
        _session = None
    try:
        SESSION_FILE.unlink()
    except FileNotFoundError:
        pass
    _me_cache.clear()
    _song_cache.clear()
    return {"signedIn": False}


# ─── catalogue (no sign-in needed) ───────────────────────────────────────────

_TYPES = {"song": 1, "album": 10, "artist": 100, "playlist": 1000, "lyric": 1006, "user": 1002}


@_tool
@_coded
def search(query: str = "", queries: Annotated[list[str] | None, Field(
               description="Several searches at once, e.g. one song title per entry (up to 30)",
               json_schema_extra={"maxItems": 30})] = None,
           type: Annotated[Literal["song", "album", "artist", "playlist", "lyric", "user"], Field(
               description='"lyric": songs whose lyrics contain the words, with the matching lines; '
                           '"user": the one user whose nickname is exactly the query')] = "song",
           limit: _count(50, "How many results for query") = 10,
           per_query: _count(10, "How many results for each entry of queries") = 3,
           offset: _Offset = 0) -> dict[str, Any]:
    """Search NetEase Cloud Music: one query, or several at once with queries."""
    t = _TYPES.get(type)
    if not t:
        raise NcmError("NCM_REJECTED", f"type must be one of {', '.join(_TYPES)}")
    many = [q for q in (queries or []) if str(q).strip()][:30]
    if not many and not query.strip():
        raise NcmError("NCM_REJECTED", "give query or queries")
    n = max(1, min(int(per_query), 10)) if many else max(1, min(int(limit), 50))
    if type == "user":   # nicknames are unique: look at the top results and keep only the exact one
        n, offset = 10, 0
    raws = [(q, _search_raw(q, t, n, 0 if many else int(offset))) for q in (many or [query])]
    shaped = [_search_result(type, r, q) for q, r in raws]
    if not many:
        return shaped[0]
    return {"results": [{"query": q, **res} for (q, _), res in zip(raws, shaped)]}


def _search_raw(q, t, n, offset):
    """The desktop client's search: one request per query, songs come with their privilege."""
    j = _eapi("/api/cloudsearch/pc", {"s": q, "type": t, "limit": n, "offset": offset, "total": True})
    code = j.get("code")
    if code == 200:
        return j.get("result") or {}
    log(f"cloudsearch: code {code} {j.get('message') or j.get('msg') or ''!r}")
    if code in (-460, -462, 405, 509):
        raise NcmError("RATE_LIMITED")
    raise NcmError("NCM_REJECTED", f"{code} {j.get('message') or ''}".strip())


def _search_result(type, r, q=""):
    if type == "user":
        return {"users": [_person(u) for u in r.get("userprofiles") or [] if u.get("nickname") == q.strip()][:1]}
    if type in ("song", "lyric"):
        signed = _signed_in_cookie()
        songs = []
        for x in r.get("songs") or []:
            sg = _song(x, x.get("privilege") if signed else None)
            if type == "lyric":
                hits = [ln.replace("<b>", "").replace("</b>", "").strip() for ln in x.get("lyrics") or [] if "<b>" in ln]
                sg["matchingLines"] = list(dict.fromkeys(h for h in hits if h))[:3]
            songs.append(sg)
        return {"total": r.get("songCount"), "songs": songs}
    if type == "album":
        return {"total": r.get("albumCount"), "albums": [
            {"id": a["id"], "name": a.get("name"), "artist": (a.get("artist") or {}).get("name"),
             "tracks": a.get("size"),
             "published": time.strftime("%Y-%m-%d", time.gmtime(a["publishTime"] / 1000)) if a.get("publishTime") else None}
            for a in r.get("albums") or []]}
    if type == "artist":
        return {"total": r.get("artistCount"), "artists": [
            {"id": a["id"], "name": a.get("name"), "alias": (a.get("alias") or [None])[0],
             "albums": a.get("albumSize")}
            for a in r.get("artists") or []]}
    return {"total": r.get("playlistCount"), "playlists": [_playlist_head(p) for p in r.get("playlists") or []]}


@_tool
@_coded
def get_songs(ids: list[int]) -> dict[str, Any]:
    """Details for songs by id (name, artists, album, length, whether playable here)."""
    return {"songs": _songs_by_id(ids)}


@_tool
@_coded
def get_lyrics(song_id: int, translation: bool = True) -> dict[str, Any]:
    """Lyrics of a song, with the Chinese translation when there is one."""
    j = api("song/lyric", {"id": int(song_id), "lv": -1, "kv": -1, "tv": -1})
    out = {"id": int(song_id)}
    if j.get("nolyric") or j.get("pureMusic"):
        out["instrumental"] = True
        return out
    out["lyrics"] = _strip_lrc((j.get("lrc") or {}).get("lyric"))
    if translation:
        tr = _strip_lrc((j.get("tlyric") or {}).get("lyric"))
        if tr:
            out["translation"] = tr
    return out


def _strip_lrc(text):
    import re
    lines = []
    for ln in (text or "").splitlines():
        ln = re.sub(r"\[[^\]]*\]", "", ln).strip()
        if ln.startswith("{") and ln.endswith("}"):
            try:  # credit lines in JSON form
                ln = "".join(c.get("tx", "") for c in json.loads(ln).get("c", [])).strip()
            except Exception:
                pass
        if ln:
            lines.append(ln)
    return "\n".join(lines)


@_tool
@_coded
def get_playlist(playlist_id: int, limit: _count(500, "How many songs") = 100, offset: _Offset = 0,
                 find: Annotated[str, Field(description="Only songs whose title, artist or album contain these words")] = "") -> dict[str, Any]:
    """A playlist's details and its songs, each with when it was added (limit/offset page through long playlists)."""
    p = api("v6/playlist/detail", {"id": int(playlist_id), "n": 0, "s": 0}).get("playlist") or {}
    head = _playlist_head(p)
    if p.get("description"):
        head["description"] = p["description"][:500]
    tracks = p.get("trackIds") or []
    if find.strip():
        head.update(_find_tracks(tracks, find, "addedAt", limit, offset))
        return head
    page = tracks[int(offset):int(offset) + max(1, min(int(limit), 500))]
    head["songs"] = _with_added(page)
    if int(offset) + len(page) < len(tracks):
        head["nextOffset"] = int(offset) + len(page)
    return head


def _when(ms):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ms / 1000)) if ms else None


def _with_added(tracks, key="addedAt"):
    """Song details for playlist trackIds entries, keeping each entry's added time ('at')."""
    songs = {s["id"]: s for s in _songs_by_id([t["id"] for t in tracks])} if tracks else {}
    out = []
    for t in tracks:
        if t["id"] in songs:
            s = songs[t["id"]]
            if t.get("at"):
                s[key] = _when(t["at"])
            out.append(s)
    return out


@_tool
@_coded
def get_album(album_id: int) -> dict[str, Any]:
    """An album's details and track list."""
    j = api(f"v1/album/{int(album_id)}")
    a = j.get("album") or {}
    return {
        "id": a.get("id"), "name": a.get("name"), "artist": (a.get("artist") or {}).get("name"),
        "published": time.strftime("%Y-%m-%d", time.gmtime(a["publishTime"] / 1000)) if a.get("publishTime") else None,
        "company": a.get("company"),
        "description": (a.get("description") or "")[:500] or None,
        "songs": _mark_playable([_song(s) for s in j.get("songs") or []]),
    }


@_tool
@_coded
def get_artist(artist_id: int) -> dict[str, Any]:
    """An artist's profile and their 50 most popular songs."""
    j = api(f"v1/artist/{int(artist_id)}")
    a = j.get("artist") or {}
    return {
        "id": a.get("id"), "name": a.get("name"), "alias": a.get("alias") or None,
        "albums": a.get("albumSize"), "songsTotal": a.get("musicSize"),
        "brief": (a.get("briefDesc") or "")[:500] or None,
        "hotSongs": _mark_playable([_song(s) for s in j.get("hotSongs") or []]),
    }


@_tool
@_coded
def get_charts() -> dict[str, Any]:
    """NetEase's official charts (飙升榜, 新歌榜, 热歌榜, 原创榜 …) with their playlist ids for get_playlist."""
    j = api("toplist")
    return {"charts": [{"id": t["id"], "name": t.get("name"), "updated": t.get("updateFrequency")}
                       for t in j.get("list") or []]}


def _cover_urls(ids, of):
    """[(id, name, picture url or None)] for songs (their album's cover), albums, playlists or artists."""
    if of == "song":
        songs, _ = _client_detail(ids)
        return [(i, (songs.get(i) or {}).get("name"), ((songs.get(i) or {}).get("al") or {}).get("picUrl")) for i in ids]
    out = []
    for i in ids:
        if of == "album":
            a = api(f"v1/album/{i}").get("album") or {}
            out.append((i, a.get("name"), a.get("picUrl")))
        elif of == "playlist":
            p = api("v6/playlist/detail", {"id": i, "n": 0, "s": 0}).get("playlist") or {}
            out.append((i, p.get("name"), p.get("coverImgUrl")))
        elif of == "user":
            u = api(f"v1/user/detail/{i}").get("profile") or {}
            out.append((i, u.get("nickname"), u.get("avatarUrl")))
        else:
            a = api(f"v1/artist/{i}").get("artist") or {}
            out.append((i, a.get("name"), a.get("picUrl")))
    return out


def _fetch_picture(url, size):
    """A picture from NetEase's image servers only."""
    from urllib.parse import urlsplit
    url = "https://" + url.split("://", 1)[-1]
    host = (urlsplit(url).hostname or "").lower()
    if not host.endswith(".music.126.net"):
        return None
    _wait_turn()
    # no redirects: only the checked host is ever contacted; and the download stops at the size limit
    with requests.get(f"{url}?param={size}y{size}", timeout=15, headers={"User-Agent": UA},
                      allow_redirects=False, stream=True) as r:
        kind = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower().replace("image/jpg", "image/jpeg")
        if r.status_code != 200 or kind not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
            log(f"cover {host}: HTTP {r.status_code} {kind}")
            return None
        data = bytearray()
        for chunk in r.iter_content(65536):
            data += chunk
            if len(data) > _PICTURE_MAX:
                log(f"cover {host}: over {_PICTURE_MAX} bytes, stopped")
                return None
    return Image(data=bytes(data), format=kind.split("/")[1])


_PICTURE_MAX = 3_000_000


@_tool
@_coded
def get_covers(ids: Annotated[list[int], Field(description="Up to 10 ids", json_schema_extra={"maxItems": 10})],
               of: Literal["song", "album", "playlist", "artist", "user"] = "song",
               size: _count(1000, "Picture size in pixels") = 300) -> list:
    """Cover pictures of songs, albums or playlists, or artists' photos, shown as images."""
    if of not in ("song", "album", "playlist", "artist", "user"):
        raise NcmError("NCM_REJECTED", "of must be song, album, playlist, artist or user")
    ids = list(dict.fromkeys(int(i) for i in ids))[:10]
    if not ids:
        raise NcmError("NCM_REJECTED", "give at least one id")
    px = max(100, min(int(size), 1000))
    out, seen = [], {}
    for i, name, url in _cover_urls(ids, of):
        label = {"id": i, "name": name}
        if url and url in seen:
            label["samePictureAs"] = seen[url]   # e.g. two songs from one album
            out.append(json.dumps(label, ensure_ascii=False, separators=(",", ":")))
            continue
        pic = _fetch_picture(url, px) if url else None
        if not pic:
            label["picture"] = None
            out.append(json.dumps(label, ensure_ascii=False, separators=(",", ":")))
            continue
        seen[url] = i
        out += [json.dumps(label, ensure_ascii=False, separators=(",", ":")), pic]
    return out


_THREADS = {"song": "R_SO_4_", "playlist": "A_PL_0_", "album": "R_AL_3_"}
_SORTS = {"recommended": 99, "hot": 2, "latest": 3}


def _comments_call(path, body):
    j = _eapi(path, body)
    code = j.get("code")
    if code != 200:
        log(f"{path}: code {code} {j.get('message') or j.get('msg') or ''!r}")
        if code in (-460, -462, 405, 509):
            raise NcmError("RATE_LIMITED")
        raise NcmError("NCM_REJECTED", f"{code} {j.get('message') or ''}".strip())
    return j.get("data") or {}


def _comment(c, parent_id=None):
    item = {"by": (c.get("user") or {}).get("nickname"),
            "text": c.get("content") or ("[picture]" if c.get("contentPicUrl") else None),
            "likes": c.get("likedCount") or 0, "at": _when(c.get("time"))}
    br = (c.get("beReplied") or [{}])[0]
    # inside a floor, a reply to the floor's own comment needs no quote; a reply to another reply does
    if br.get("content") and br.get("beRepliedCommentId") != parent_id:
        item["replyingTo"] = {"by": (br.get("user") or {}).get("nickname"), "text": br["content"]}
    return item


_FLOOR_SHOWN = 3


@_tool
@_coded
def get_comments(id: int, of: Literal["song", "playlist", "album"] = "song",
                 sort: Literal["recommended", "hot", "latest"] = "recommended",
                 limit: _count(50, "How many comments") = 20,
                 replies: Annotated[bool, Field(description=f"Include the first {_FLOOR_SHOWN} replies under each comment")] = True,
                 next: Annotated[str, Field(description="The next value from the previous result, for the following page")] = "") -> dict[str, Any]:
    """Comments on a song (or a playlist or album), sorted like the app: recommended, hot or latest."""
    if of not in _THREADS or sort not in _SORTS:
        raise NcmError("NCM_REJECTED", "of must be song, playlist or album; sort recommended, hot or latest")
    page, cursor = 1, "normalHot#0" if sort == "hot" else "0"
    if next.strip():
        p, _, c = next.strip().partition("|")
        if not p.isdigit() or not c:
            raise NcmError("NCM_REJECTED", "next must be the value from the previous result")
        page, cursor = int(p), c
    n = max(1, min(int(limit), 50))
    thread = f"{_THREADS[of]}{int(id)}"
    d = _comments_call("/api/v2/resource/comments", {"threadId": thread, "pageNo": page, "showInner": True,
                                                     "pageSize": n, "cursor": cursor, "sortType": _SORTS[sort]})
    out = {"id": int(id), "of": of, "total": d.get("totalCount"), "comments": []}
    expand = bool(replies)
    for c in (d.get("comments") or [])[:n]:
        item = _comment(c)
        count = c.get("replyCount") or 0
        shown = []
        if count and expand:
            try:
                f = _comments_call("/api/resource/comment/floor/get", {"parentCommentId": c["commentId"], "threadId": thread,
                                                                       "time": -1, "limit": _FLOOR_SHOWN})
                shown = [_comment(x, c["commentId"]) for x in (f.get("comments") or [])[:_FLOOR_SHOWN]]
            except NcmError as e:
                log(f"comment floor: {e}")
                expand = False  # leave the remaining floors unopened rather than keep asking
        if shown:
            item["replies"] = shown
            if count > len(shown):
                item["moreReplies"] = count - len(shown)
        elif count:
            item["replyCount"] = count
        out["comments"].append(item)
    if d.get("hasMore") and d.get("cursor") is not None and out["comments"]:
        out["next"] = f"{page + 1}|{d['cursor']}"
    return out


_SHORT_HOSTS = {"163cn.tv", "163cn.link"}


def _is_music_host(host):
    return host == "music.163.com" or host.endswith(".music.163.com")


_KINDS = ("song", "playlist", "album", "artist", "djradio", "program", "dj", "mv", "video", "user", "event")


def _link_target(text):
    """(kind, id) from a NetEase link, a short share link (163cn.tv …) or a whole share text."""
    import re
    from urllib.parse import urlsplit, parse_qs
    m = re.search(r"https?://[^\s　-〿＀-￯<>\"']+", text or "")
    if not m:
        raise NcmError("NCM_REJECTED", "no link found")
    url = m.group(0)
    # Only NetEase's own short-link hosts are ever requested; every other host is refused without being
    # contacted, and each redirect is checked before it is followed.
    for _ in range(4):
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if _is_music_host(host):
            break
        plain_https = parts.scheme == "https" and parts.port in (None, 443) and not (parts.username or parts.password)
        if host not in _SHORT_HOSTS or not plain_https:
            raise NcmError("NCM_REJECTED", "not a NetEase Cloud Music link")
        _wait_turn()
        r = requests.get(url, allow_redirects=False, timeout=15, headers={"User-Agent": UA})
        nxt = r.headers.get("Location")
        if r.status_code not in (301, 302, 303, 307, 308) or not nxt:
            raise NcmError("NCM_REJECTED", "not a NetEase Cloud Music link")
        url = requests.compat.urljoin(url, nxt)
    parts = urlsplit(url)
    if not _is_music_host((parts.hostname or "").lower()):
        raise NcmError("NCM_REJECTED", "not a NetEase Cloud Music link")
    # music.163.com/#/song?id=1, /m/song?id=1, /song?id=1, /song/1/ …
    route = parts.fragment or ""
    path = (route.split("?")[0] if route.startswith("/") else "") or parts.path
    query = parse_qs(route.split("?", 1)[1] if "?" in route else parts.query)
    segs = [x for x in path.split("/") if x]
    kind = next((x for x in segs if x in _KINDS), None)
    if not kind:
        raise NcmError("NCM_REJECTED", "not a NetEase Cloud Music link")
    ident = (query.get("id") or [None])[0]
    if not ident:
        after = segs[segs.index(kind) + 1:]
        ident = next((x for x in after if x.isdigit()), None)
    if not ident or not str(ident).isdigit() or int(ident) == 0:
        raise NcmError("NCM_REJECTED", f"no id in the {kind} link")
    return kind, int(ident)


@_tool
@_coded
def open_link(link: str) -> dict[str, Any]:
    """Open a NetEase Cloud Music link — song, playlist, album or artist; full or short (163cn.tv), or the whole share text."""
    kind, ident = _link_target(link)
    if kind == "song":
        found = _songs_by_id([ident])
        if not found:
            raise NcmError("NCM_REJECTED", "song not found")
        return {"type": "song", **found[0]}
    if kind == "playlist":
        return {"type": "playlist", **get_playlist(ident)}
    if kind == "album":
        return {"type": "album", **get_album(ident)}
    if kind == "artist":
        return {"type": "artist", **get_artist(ident)}
    if kind == "user":
        return {"type": "user", **get_user(ident)}
    raise NcmError("NCM_REJECTED", f"{kind} links are not supported")


# ─── your library (sign-in needed) ───────────────────────────────────────────

@_tool
@_coded
def my_playlists(user_id: Annotated[int, Field(description="Another user's id, to see their public playlists")] = 0) -> dict[str, Any]:
    """Your playlists, or another user's with user_id: the ones made (the first is the liked songs) and the ones saved."""
    uid = int(user_id) or _me()["uid"]
    j = api("user/playlist", {"uid": uid, "limit": 1000, "offset": 0, "includeVideo": True}, need_login=not user_id)
    made, saved = [], []
    for p in j.get("playlist") or []:
        ((made if (p.get("creator") or {}).get("userId") == uid else saved)).append(_playlist_head(p))
    if user_id and not made and not saved:   # everyone has a liked-songs playlist, so nothing at all means hidden
        return {"userId": uid, "public": False}
    return {"made": made, "saved": saved}


_PEOPLE_MAX = 1000


# the day each sign starts; before 1-20 it is still 摩羯座
_SIGNS = ((1, 20, "水瓶座"), (2, 19, "双鱼座"), (3, 21, "白羊座"), (4, 20, "金牛座"), (5, 21, "双子座"), (6, 22, "巨蟹座"),
          (7, 23, "狮子座"), (8, 23, "处女座"), (9, 23, "天秤座"), (10, 24, "天蝎座"), (11, 23, "射手座"), (12, 22, "摩羯座"))


_NO_BIRTHDAY = -2209017600000   # 1900-01-01 Beijing time: NetEase's value for "no birthday"


def _beijing_date(ms):
    """The calendar date in Beijing time; works before 1970 too (time.gmtime doesn't on Windows)."""
    import datetime
    return (datetime.datetime(1970, 1, 1) + datetime.timedelta(milliseconds=ms, hours=8)).date()


def _age_text(ms):
    """'90后 · 双鱼座' from a birthday, as the app shows it."""
    t = _beijing_date(ms)   # NetEase stores birthdays as midnight Beijing time
    sign = "摩羯座"
    for m, d, name in _SIGNS:
        if (t.month, t.day) >= (m, d):
            sign = name
    return f"{t.year % 100 // 10 * 10:02d}后 · {sign}"


@_tool
@_coded
def get_user(user_id: Annotated[int, Field(description="A user's id; leave out for yourself")] = 0) -> dict[str, Any]:
    """A user's profile: nickname, level, how many songs they have listened to, followers, and what they show publicly; for yourself also your 云贝 balance."""
    try:
        my_uid = _me()["uid"] if (not user_id or _signed_in_cookie()) else None
    except NcmError:
        if not user_id:
            raise
        my_uid = None   # an expired sign-in shouldn't stop looking at someone else
    uid = int(user_id) or my_uid
    me = uid == my_uid   # also when your own id is passed
    j = api(f"v1/user/detail/{uid}", need_login=me)
    p = j.get("profile") or {}
    shown = p.get("privacyItemUnlimit") or {}
    ok = lambda item: me or shown.get(item) is True   # respect what the user chose to hide (NetEase leaks some of it)
    out = {"userId": uid, "nickname": p.get("nickname")}
    if p.get("signature"):
        out["signature"] = p["signature"]
    if ok("gender") and p.get("gender") in (1, 2):
        out["gender"] = "male" if p["gender"] == 1 else "female"
    if ok("age") and (p.get("birthday") or _NO_BIRTHDAY) > _NO_BIRTHDAY:
        out["age"] = _age_text(p["birthday"])
    out.update(level=j.get("level"), listenedSongs=j.get("listenSongs"),
               following=p.get("follows"), followers=p.get("followeds"),
               playlists=p.get("playlistCount"), playlistSaves=p.get("playlistBeSubscribedCount"))
    if p.get("vipType"):
        out["vip"] = True
    if ok("villageAge") and j.get("createTime"):
        out["joined"] = _beijing_date(j["createTime"]).isoformat()   # Beijing time, as the app
    out["playRankingPublic"] = bool(j.get("peopleCanSeeMyPlayRecord"))
    pts = j.get("userPoint") or {}
    if me and pts.get("balance") is not None:   # your own 云贝 only; others' is never returned
        out["cloudCoins"] = pts["balance"]
        if pts.get("blockBalance"):
            out["cloudCoinsFrozen"] = pts["blockBalance"]
    return out


def _person(u, mutual=True):
    out = {"userId": u.get("userId"), "nickname": u.get("nickname")}
    if u.get("remarkName"):
        out["remark"] = u["remarkName"]
    if mutual and u.get("mutual"):
        out["mutual"] = True
    if u.get("signature"):
        out["signature"] = u["signature"][:100]
    out["playlists"] = u.get("playlistCount")
    return out


@_tool
@_coded
def my_people(which: Annotated[Literal["following", "followers", "friends"], Field(
                  description='"friends": people you follow who follow you back')] = "following",
              limit: _count(100, "How many people") = 50,
              next: Annotated[str, Field(description="The next value from the previous result, for the following page")] = "") -> dict[str, Any]:
    """People you follow, your followers, or your friends (mutual follows)."""
    if which not in ("following", "followers", "friends"):
        raise NcmError("NCM_REJECTED", "which must be following, followers or friends")
    uid = _me()["uid"]
    n = max(1, min(int(limit), 100))
    nxt = next.strip()
    if nxt and not nxt.isdigit():
        raise NcmError("NCM_REJECTED", "next must be the value from the previous result")
    if which == "followers":
        body = {"userId": uid, "limit": n}
        body.update({"lasttime": int(nxt)} if nxt else {"time": -1})
        j = api(f"user/getfolloweds/{uid}", body, need_login=True)
        people = j.get("followeds") or []
        out = {"people": [_person(u) for u in people]}
        if j.get("more") and people and people[-1].get("time"):
            out["next"] = str(people[-1]["time"])
        return out
    start = int(nxt or 0)
    if which == "following":
        j = api(f"user/getfollows/{uid}", {"offset": start, "limit": n, "order": True}, need_login=True)
        people = j.get("follow") or []
        out = {"people": [_person(u) for u in people]}
        if j.get("more") and people:
            out["next"] = str(start + len(people))
        return out
    everyone, off = [], 0   # friends: the mutual ones among everyone you follow
    while off < _PEOPLE_MAX:
        j = api(f"user/getfollows/{uid}", {"offset": off, "limit": 100, "order": True}, need_login=True)
        page = j.get("follow") or []
        everyone += page
        if not j.get("more") or not page:
            break
        off += len(page)
    friends = [_person(u, mutual=False) for u in everyone if u.get("mutual")]
    out = {"total": len(friends), "people": friends[start:start + n]}
    if start + n < len(friends):
        out["next"] = str(start + n)
    return out


@_tool
@_coded
def liked_songs(limit: _count(500, "How many songs") = 100, offset: _Offset = 0, since: str = "",
                find: Annotated[str, Field(description="Only songs whose title, artist or album contain these words")] = "") -> dict[str, Any]:
    """Songs you liked (❤), newest first, each with when you liked it. since: only songs liked on or after this date (YYYY-MM-DD, local time)."""
    me = _me()
    j = api("user/playlist", {"uid": me["uid"], "limit": 1, "offset": 0, "includeVideo": False}, need_login=True)
    liked = next((p for p in j.get("playlist") or [] if p.get("specialType") == 5), None)
    if not liked:
        raise NcmError("NCM_REJECTED", "liked-songs playlist not found")
    tracks = (api("v6/playlist/detail", {"id": liked["id"], "n": 0, "s": 0}, need_login=True).get("playlist") or {}).get("trackIds") or []
    if since:
        try:
            cut = time.mktime(time.strptime(since.strip()[:10], "%Y-%m-%d")) * 1000
        except ValueError:
            raise NcmError("NCM_REJECTED", "since must look like 2026-01-31")
        tracks = [t for t in tracks if (t.get("at") or 0) >= cut]
    if find.strip():
        return {"total": len(tracks), **_find_tracks(tracks, find, "likedAt", limit, offset)}
    page = tracks[int(offset):int(offset) + max(1, min(int(limit), 500))]
    out = {"total": len(tracks), "songs": _with_added(page, key="likedAt")}
    if int(offset) + len(page) < len(tracks):
        out["nextOffset"] = int(offset) + len(page)
    return out


@_tool
@_coded
def like_song(song_id: int, like: bool = True) -> dict[str, Any]:
    """Like (❤) a song, or unlike it with like=false."""
    # The web player's radio/like gets -460 ("risky network") from a script; the desktop client's song/like doesn't.
    me = _me()
    j = _eapi("/api/song/like", {"trackId": str(int(song_id)), "userid": str(me["uid"]), "like": "true" if like else "false"})
    if j.get("code") != 200:
        log(f"song/like: {j}")
        if j.get("code") in (-460, -462, 405):
            raise NcmError("RATE_LIMITED")
        raise NcmError("NCM_REJECTED", f"{j.get('code')} {j.get('message') or ''}".strip())
    return {"id": int(song_id), "liked": bool(like)}


@_tool
@_coded
def save_playlist(playlist_id: int, save: bool = True) -> dict[str, Any]:
    """Save (收藏) someone else's playlist to your library, or remove it with save=false."""
    _me()
    api(f"playlist/{'subscribe' if save else 'unsubscribe'}", {"id": int(playlist_id)}, need_login=True)
    return {"id": int(playlist_id), "saved": bool(save)}


@_tool
@_coded
def save_album(album_id: int, save: bool = True) -> dict[str, Any]:
    """Save (收藏) an album to your library, or remove it with save=false."""
    _me()
    api(f"album/{'sub' if save else 'unsub'}", {"id": int(album_id)}, need_login=True)
    return {"id": int(album_id), "saved": bool(save)}


@_tool
@_coded
def saved_albums(limit: _count(100, "How many albums") = 50, offset: _Offset = 0) -> dict[str, Any]:
    """Albums you saved (收藏), each with when you saved it."""
    n = max(1, min(int(limit), 100))
    j = api("album/sublist", {"limit": n, "offset": int(offset), "total": True}, need_login=True)
    albums = [{"id": a["id"], "name": a.get("name"), "artists": [x.get("name") for x in a.get("artists") or [] if x.get("name")],
               "tracks": a.get("size"), "savedAt": _when(a.get("subTime"))} for a in j.get("data") or []]
    out = {"total": j["count"]} if j.get("count") is not None else {}
    out["albums"] = albums
    if j.get("hasMore"):
        out["nextOffset"] = int(offset) + len(albums)
    return out


@_tool
@_coded
def follow_artist(artist_id: int, follow: bool = True) -> dict[str, Any]:
    """Follow (关注) an artist, or unfollow with follow=false."""
    _me()
    api(f"artist/{'sub' if follow else 'unsub'}", {"artistId": int(artist_id), "artistIds": json.dumps([int(artist_id)])},
        need_login=True)
    return {"id": int(artist_id), "following": bool(follow)}


@_tool
@_coded
def followed_artists(limit: _count(200, "How many artists") = 100, offset: _Offset = 0) -> dict[str, Any]:
    """Artists you follow."""
    n = max(1, min(int(limit), 200))
    j = api("artist/sublist", {"limit": n, "offset": int(offset), "total": True}, need_login=True)
    arts = [{"id": a["id"], "name": a.get("name"), "alias": (a.get("alias") or [None])[0] or a.get("trans") or None,
             "albums": a.get("albumSize")} for a in j.get("data") or []]
    out = {"total": j["count"]} if j.get("count") is not None else {}
    out["artists"] = arts
    if j.get("hasMore"):
        out["nextOffset"] = int(offset) + len(arts)
    return out


@_tool
@_coded
def daily_recommendations() -> dict[str, Any]:
    """Today's personal song recommendations (每日推荐) and recommended playlists."""
    songs = api("v3/discovery/recommend/songs", need_login=True).get("data") or {}
    out_songs = []
    for s in songs.get("dailySongs") or []:
        sg = _song(s)
        reason = next((r.get("reason") for r in songs.get("recommendReasons") or [] if r.get("songId") == s["id"]), None)
        if reason:
            sg["reason"] = reason
        out_songs.append(sg)
    try:
        pls = [_playlist_head(p) for p in api("v1/discovery/recommend/resource", need_login=True).get("recommend") or []]
    except NcmError as e:
        log(f"recommend playlists: {e}")
        pls = []
    return {"songs": _mark_playable(out_songs), "playlists": pls}


def _playlist_state(pid):
    """Name, description and track order of a playlist, read fresh from NetEase."""
    p = api("v6/playlist/detail", {"id": int(pid), "n": 0, "s": 0}, need_login=True).get("playlist") or {}
    return {"name": p.get("name"), "description": p.get("description") or "", "tags": p.get("tags") or [],
            "order": [t["id"] for t in p.get("trackIds") or []]}


def _set_order(pid, ids):
    api("playlist/manipulate/tracks", {"op": "update", "pid": int(pid), "trackIds": json.dumps(ids), "imme": "true"},
        need_login=True)


def _unique(ids):
    seen, out = set(), []
    for i in ids or []:
        i = int(i)
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out


@_tool
@_coded
def create_playlist(name: str, song_ids: list[int] | None = None, description: str = "", private: bool = False,
                    tags: _Tags = None) -> dict[str, Any]:
    """Create a playlist in your library, optionally filled in one go: songs in the given order and a description."""
    p = api("playlist/create", {"name": name, "privacy": 10 if private else 0, "type": "NORMAL"}, need_login=True).get("playlist") or {}
    if not p.get("id"):
        raise NcmError("NCM_REJECTED", "playlist was not created")
    pid, want = p["id"], _unique(song_ids)
    out = {"id": pid, "name": name}
    step = "create"
    try:
        if want:
            step = "add songs"
            # NetEase puts each added batch on top of the playlist, in reverse. So the batches go in last-first,
            # each reversed, and the playlist ends up in the order asked for. The check below is the safety net.
            batches = [want[i:i + 500] for i in range(0, len(want), 500)]
            for batch in reversed(batches):
                api("playlist/manipulate/tracks", {"op": "add", "pid": pid, "trackIds": json.dumps(batch[::-1]),
                                                   "imme": "true"}, need_login=True)
            step = "order songs"
            stored = _playlist_state(pid)["order"]
            if stored != [x for x in want if x in stored]:
                _set_order(pid, [x for x in want if x in stored])
        if description:
            step = "description"
            api("playlist/desc/update", {"id": pid, "desc": description}, need_login=True)
        if tags:
            step = "tags"
            api("playlist/tags/update", {"id": pid, "tags": ";".join(tags)}, need_login=True)
        step = "check"
        st = _playlist_state(pid)
    except NcmError as e:
        # the playlist exists; say where it stopped so the rest can be finished with update_playlist / edit_playlist_songs
        out.update(incomplete=True, stoppedAt=step, error=e.code + (f": {e.detail}" if e.detail else ""))
        return out
    out["tracks"] = len(st["order"])
    missing = [x for x in want if x not in st["order"]]
    if missing:
        out["notAdded"] = missing
    if st["order"] != [x for x in want if x in st["order"]]:
        out["orderMismatch"] = True
    if description and st["description"] != description:
        out["descriptionMismatch"] = True
    if st["tags"]:
        out["tags"] = st["tags"]
    if private:
        out["private"] = True
    return out


@_tool
@_coded
def update_playlist(playlist_id: int, name: str | None = None, description: str | None = None,
                    tags: _Tags = None) -> dict[str, Any]:
    """Rename one of your playlists, change its description and/or its tags (tags=[] removes them)."""
    before = _playlist_state(playlist_id)
    if name is not None and name != before["name"]:
        api("playlist/update/name", {"id": int(playlist_id), "name": name}, need_login=True)
    if description is not None and description != before["description"]:
        api("playlist/desc/update", {"id": int(playlist_id), "desc": description}, need_login=True)
    if tags is not None and list(tags) != before["tags"]:
        api("playlist/tags/update", {"id": int(playlist_id), "tags": ";".join(tags)}, need_login=True)
    after = _playlist_state(playlist_id)
    keys = ("name", "description", "tags")
    return {"playlistId": int(playlist_id),
            "before": {k: before[k] for k in keys}, "now": {k: after[k] for k in keys}}


@_tool
@_coded
def delete_playlist(playlist_id: int) -> dict[str, Any]:
    """Delete one of your playlists. Only on the user's explicit request."""
    before = _playlist_state(playlist_id)
    api("playlist/remove", {"ids": json.dumps([int(playlist_id)])}, need_login=True)
    return {"deleted": int(playlist_id), "name": before["name"], "tracks": len(before["order"])}


_RESTORE_IN_APP = "In the NetEase Cloud Music app: 我的 → 创建 → ⋯ → 恢复歌单"


@_tool
@_coded
def restore_playlist(playlist_ids: list[int] | None = None) -> dict[str, Any]:
    """Restore deleted playlists of yours by id."""
    ids = _unique(playlist_ids)
    if not ids:
        return {"restored": [], "restoreInApp": _RESTORE_IN_APP}
    _me()   # signed in?
    j = _eapi("/api/playlist/recover", {"ids": json.dumps(ids)})
    if j.get("code") in (405, 509, -460, -462):
        raise NcmError("RATE_LIMITED")
    if j.get("code") != 200:
        log(f"playlist/recover: {str(j)[:200]}")
    mine = {p["id"]: p for p in api("user/playlist", {"uid": _me()["uid"], "limit": 1000, "offset": 0,
                                                      "includeVideo": False}, need_login=True).get("playlist") or []}
    out = {"restored": [{"id": i, "name": mine[i].get("name"), "tracks": mine[i].get("trackCount")} for i in ids if i in mine]}
    failed = [i for i in ids if i not in mine]
    if failed:
        out.update(notRestored=failed, restoreInApp=_RESTORE_IN_APP)
    return out


@_tool
@_coded
def edit_playlist_songs(playlist_id: int, add: list[int] | None = None, remove: list[int] | None = None,
                        order: list[int] | None = None) -> dict[str, Any]:
    """Add songs to, remove songs from, and/or reorder one of your playlists (order: every song id in the new order)."""
    pid = int(playlist_id)
    done = {"playlistId": pid}
    before = _playlist_state(pid)["order"] if (remove or order) else None
    if add:
        ids = _unique(add)
        api("playlist/manipulate/tracks", {"op": "add", "pid": pid, "trackIds": json.dumps(ids), "imme": "true"},
            need_login=True)
        done["added"] = ids
    if remove:
        ids = _unique(remove)
        api("playlist/manipulate/tracks", {"op": "del", "pid": pid, "trackIds": json.dumps(ids), "imme": "true"},
            need_login=True)
        done["removed"] = [{"id": i, "position": before.index(i) + 1} for i in ids if i in before]
    if order:
        want = _unique(order)
        current = _playlist_state(pid)["order"]
        if sorted(want) != sorted(current):
            raise NcmError("NCM_REJECTED", "order must list every song in the playlist exactly once")
        _set_order(pid, want)
        done["previousOrder"] = before
    final = _playlist_state(pid)["order"]
    done["tracks"] = len(final)
    if order and final != _unique(order):
        done["orderMismatch"] = True
    return done


@_tool
@_coded
def play_ranking(period: Literal["week", "all"] = "week", limit: _count(100, "How many songs") = 100,
                 user_id: Annotated[int, Field(description="Another user's id, to see their ranking")] = 0) -> dict[str, Any]:
    """Most-played songs, yours or another user's: period "week" (the last 7 days) or "all" (all time)."""
    if period not in ("week", "all"):
        raise NcmError("NCM_REJECTED", 'period must be "week" or "all"')
    uid = int(user_id) or _me()["uid"]
    try:
        j = api("v1/play/record", {"uid": uid, "type": 1 if period == "week" else 0}, need_login=True)
    except NcmError as e:
        if user_id and e.code == "NCM_REJECTED" and e.detail.startswith("-2"):
            return {"period": period, "userId": uid, "public": False}
        raise
    rows = (j.get("weekData" if period == "week" else "allData") or [])[:max(1, min(int(limit), 100))]
    songs = []
    for r in rows:
        s = _song(r.get("song") or {})
        s["plays"] = r.get("playCount")
        songs.append(s)
    return {"period": period, "songs": _mark_playable(songs)}


@_tool
@_coded
def personal_fm() -> dict[str, Any]:
    """A few songs from your Personal FM (私人漫游) stream; call again for more."""
    data = api("v1/radio/get", need_login=True).get("data") or []
    return {"songs": _mark_playable([_song(s) for s in data])}


@_tool
@_coded
def recently_played(limit: _count(300, "How many songs") = 50) -> dict[str, Any]:
    """Songs you played recently."""
    limit = max(1, min(int(limit), 300))
    j = api("play-record/song/list", {"limit": limit}, need_login=True)
    out = []
    for r in ((j.get("data") or {}).get("list") or [])[:limit]:
        s = _song(r.get("data") or {})
        if r.get("playTime"):
            s["playedAt"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["playTime"] / 1000))
        out.append(s)
    return {"songs": _mark_playable(out)}


# ─── entry ───────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", nargs="?", choices=["set-password", "setup-link", "add-key", "revoke-all"],
                    help="set-password: password for the OAuth sign-in page; setup-link: print a one-time link (15 min) to set that password from a browser; add-key NAME: print a new API key "
                         "for clients without OAuth; revoke-all: sign out every client and delete all keys")
    ap.add_argument("name", nargs="?", default="client", help="name for add-key")
    ap.add_argument("--http", action="store_true", help="serve Streamable HTTP on 127.0.0.1 instead of stdio")
    ap.add_argument("--no-auth", action="store_true", help="with --http: no OAuth (only for local use, never behind a tunnel)")
    args = ap.parse_args()
    if args.command:
        import ncm_auth
        store = ncm_auth.Store(HOME / "auth.json")
        if args.command == "set-password":
            pw = getpass.getpass("New server password (12+ characters): ")
            if len(pw) < 12:
                sys.exit("Too short: use at least 12 characters.")
            if getpass.getpass("Again: ") != pw:
                sys.exit("The two entries differ.")
            store.set_password(pw)
            print("Password set. Every client signed in before has to sign in again.")
        elif args.command == "setup-link":
            if store.has_password():
                sys.exit("A password is already set (use set-password to change it).")
            print(f"{PUBLIC_URL}/oauth/setup?t={store.new_setup()}")
            print("One-time link, valid for 15 minutes; the server must be running in --http mode.")
        elif args.command == "add-key":
            print("API key (shown once; send it as 'Authorization: Bearer <key>'):")
            print(store.add_key(args.name))
        else:
            store.revoke_all()
            print("All clients signed out and all API keys deleted.")
        return
    if _provider and not _provider.s.has_password():
        print("Note: no password set yet, so OAuth sign-in will be refused. Run: set-password", file=sys.stderr)
    log("start " + ("http" + (" (no auth)" if args.no_auth else f" (oauth, issuer {PUBLIC_URL})") if args.http else "stdio"))
    mcp.run("streamable-http" if args.http else "stdio")


if __name__ == "__main__":
    main()
