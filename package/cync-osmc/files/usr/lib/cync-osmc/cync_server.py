#!/usr/bin/env python3
"""
cync_server.py - a tiny web server + JSON API for controlling Cync lights.

Built on pycync (https://github.com/Kinachi249/pycync). The overall shape
(web UI + JSON API + email 2FA login page + saved session) follows the
design of unixpickle/cbyge's `server` command, but in Python.

ON OSMC (package cync-osmc)
    Runs all the time as cync-osmc.service, on its own Python 3.13 in
    /opt/cync-osmc (installed on first start by setup-runtime). Enter the Cync
    email and password in Kodi: Add-ons > Program add-ons > Cync Lights >
    Settings. The web page is on port 8090: http://<pi address>:8090

REQUIREMENTS
    Python 3.10+   (3.13+ runs pycync as-is; 3.10-3.12 use the built-in
                    compatibility layer below, which patches pycync once)
    pip install pycync aiohttp

RUN BY HAND
    export CYNC_EMAIL="you@example.com"
    export CYNC_PASSWORD="your-password"      # must be the PRIMARY Cync account
    python cync_server.py
    # then open http://127.0.0.1:8090

OPTIONAL ENV VARS (override the Kodi add-on's settings)
    CYNC_HOST       bind address            (default 0.0.0.0)
    CYNC_PORT       port                    (default 8090)
    CYNC_WEB_TOKEN  if set, every request must send it, either as header
                    "Authorization: Bearer <token>" or as ?token=<token> in the URL.
    CYNC_SESSION    session file path       (default ~/.cync-osmc/session.json)
    CYNC_KODI_SETTINGS  the add-on's settings.xml to read settings from

NOTES
    * Cync allows ONE live connection per account. Opening the Cync phone app
      will drop this server's connection (pycync reconnects after ~10 s, which
      in turn kicks the phone app).
    * Shows Rooms, Groups and individual Lights. Group/room state is derived from members.
    * Only Wi-Fi-connected hubs are required; Bluetooth-mesh devices behind a
      Wi-Fi device work too. Control goes through Cync's cloud.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import time
from pathlib import Path

from aiohttp import ClientSession, web
# --------------------------------------------------------------------------- #
# Python 3.9-3.12 compatibility for pycync
# --------------------------------------------------------------------------- #
# pycync is written for Python 3.13: it (a) uses f-strings that reuse the same
# quote type inside the braces (3.12+ only) and (b) uses asyncio.QueueShutDown /
# Queue.shutdown() (3.13+). This block makes it work on 3.10-3.12 by
#   1. fixing the nested-quote f-strings in the installed pycync (a backup
#      "<file>.bak" is kept; runs once and only if the file fails to compile), and
#   2. providing a Queue with shutdown() semantics, injected at runtime.
# On Python 3.13+ none of this does anything.
import importlib.util
import sys
import types

_ASYNCIO_NEEDS_SHIM = not hasattr(asyncio, "QueueShutDown")


def _patch_pycync_sources() -> None:
    spec = importlib.util.find_spec("pycync")  # locates the package WITHOUT importing it
    if not spec or not spec.submodule_search_locations:
        return  # not installed; the import below will give the normal error
    nested = re.compile(r"\{([A-Za-z_][\w.]*)\[\"([^\"\]]+)\"\]\}")
    for path in Path(list(spec.submodule_search_locations)[0]).rglob("*.py"):
        src = path.read_text(encoding="utf-8")
        try:
            compile(src, str(path), "exec")
            continue
        except SyntaxError:
            pass
        fixed = "\n".join(
            nested.sub(r"{\1['\2']}", line) if 'f"' in line else line
            for line in src.split("\n")
        )
        try:
            compile(fixed, str(path), "exec")
        except SyntaxError as e:
            raise SystemExit(f"Could not auto-fix {path} for this Python version: {e}") from e
        path.with_suffix(path.suffix + ".bak").write_text(src, encoding="utf-8")
        path.write_text(fixed, encoding="utf-8")
        print(f"[compat] patched {path} for Python {sys.version_info.major}.{sys.version_info.minor}")


class _QueueShutDown(Exception):
    """Stand-in for asyncio.QueueShutDown (3.13+)."""


class _ShutdownQueue(asyncio.Queue):
    """asyncio.Queue plus the 3.13 shutdown() behaviour pycync relies on."""

    _STOP = object()
    _closed = False

    def shutdown(self, immediate: bool = False) -> None:
        if not self._closed:
            self._closed = True
            super().put_nowait(self._STOP)  # wakes any waiting get()

    def put_nowait(self, item):
        if self._closed:
            raise _QueueShutDown
        super().put_nowait(item)

    async def get(self):
        item = await super().get()
        if item is self._STOP:
            super().put_nowait(self._STOP)  # keep waking other getters
            raise _QueueShutDown
        return item


class _AsyncioProxy(types.ModuleType):
    """`asyncio`, except Queue() returns a shutdown-capable queue."""

    Queue = _ShutdownQueue

    def __getattr__(self, name):
        return getattr(asyncio, name)


if _ASYNCIO_NEEDS_SHIM:
    _patch_pycync_sources()
    asyncio.QueueShutDown = _QueueShutDown  # so "from asyncio import QueueShutDown" works

from pycync import Auth, Cync, CyncLight  # noqa: E402

if _ASYNCIO_NEEDS_SHIM:
    import pycync.tcp.tcp_manager as _tcp_manager

    _tcp_manager.asyncio = _AsyncioProxy("asyncio")  # only pycync's TCP module sees the proxy
from pycync.auth import User
from pycync.devices.capabilities import CyncCapability
from pycync.devices.groups import CyncGroup, CyncRoom
from pycync.exceptions import (
    AuthFailedError,
    CyncError,
    NoHubConnectedError,
    TwoFactorRequiredError,
    UnsupportedCapabilityError,
)

log = logging.getLogger("cync_server")

# ---- Settings ---------------------------------------------------------------
# On OSMC these come from the "Cync Lights" Kodi add-on's settings (Add-ons >
# Program add-ons > Cync Lights > Settings). Environment variables, if set,
# take priority. Never put credentials in this file: it lives in a public repo.
KODI_SETTINGS = Path(os.environ.get(
    "CYNC_KODI_SETTINGS",
    "~/.kodi/userdata/addon_data/script.cync/settings.xml",
)).expanduser()


def _kodi_settings() -> dict:
    """Read the add-on's saved settings (both of Kodi's settings.xml formats)."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.parse(KODI_SETTINGS).getroot()
    except (OSError, ET.ParseError):
        return {}
    return {
        s.get("id"): (s.text if s.text is not None else s.get("value", "")) or ""
        for s in root.iter("setting") if s.get("id")
    }


_KODI = _kodi_settings()


def _setting(env: str, key: str, default: str = "") -> str:
    return os.environ.get(env) or _KODI.get(key) or default


EMAIL = _setting("CYNC_EMAIL", "email").strip()
PASSWORD = _setting("CYNC_PASSWORD", "password")
HOST = _setting("CYNC_HOST", "host", "0.0.0.0")
# 8090, not 8080: Kodi's own web server (used by Yatse) already has 8080.
PORT = int(float(_setting("CYNC_PORT", "port", "8090")))
WEB_TOKEN = _setting("CYNC_WEB_TOKEN", "token").strip()
SESSION_FILE = Path(os.environ.get("CYNC_SESSION", "~/.cync-osmc/session.json")).expanduser()
POLL_SECONDS = int(os.environ.get("CYNC_POLL", "30"))  # how often to re-read light states


# --------------------------------------------------------------------------- #
# Targets: a single light, a group, or a room
# --------------------------------------------------------------------------- #
class Target:
    """Something controllable. Groups/rooms are controlled as one unit and their
    displayed state is derived from their member lights."""

    def __init__(self, kind: str, obj, members: list[CyncLight]):
        self.kind = kind  # "light" | "group" | "room"
        self.obj = obj
        self.members = members
        self.id = f"{kind}:{obj.unique_id}"

    @property
    def caps(self) -> frozenset:
        # pycync 0.4.3 returns an EMPTY capability set for groups and rooms
        # (a bug in its set-intersection code), so we work it out ourselves
        # from the member lights: a group supports what ALL its members support.
        if self.kind == "light":
            return frozenset(self.obj.capabilities)
        sets = [frozenset(m.capabilities) for m in self.members]
        return frozenset.intersection(*sets) if sets else frozenset()


def _safe(fn, default=None):
    try:
        return fn()
    except UnsupportedCapabilityError:
        return default


def describe(t: Target) -> dict:
    caps = t.caps
    ms = t.members
    info = {
        "id": t.id,
        "kind": t.kind,
        "name": t.obj.name,
        "members": len(ms),
        "online": any(getattr(m, "is_online", True) for m in ms) if ms else True,
        "can_power": CyncCapability.ON_OFF in caps,
        "can_dim": CyncCapability.DIMMING in caps,
        "can_cct": CyncCapability.CCT_COLOR in caps,
        "can_rgb": CyncCapability.RGB_COLOR in caps,
        "on": None, "brightness": None, "color_temp": None, "rgb": None,
    }
    if not ms:
        return info
    on_flags = [_safe(lambda m=m: m.is_on) for m in ms]
    info["on"] = any(on_flags)
    # brightness: average of the members that are on (or all, if all are off)
    pool = [m for m, f in zip(ms, on_flags) if f] or ms
    levels = [b for b in (_safe(lambda m=m: m.brightness) for m in pool) if b is not None]
    info["brightness"] = round(sum(levels) / len(levels)) if levels else None
    # colour temperature / rgb: take the first member that is actually in that mode
    info["color_temp"] = next((c for c in (_safe(lambda m=m: m.color_temp, 0) for m in pool) if c), 0)
    info["rgb"] = next(
        (list(c) for c in (_safe(lambda m=m: m.rgb, (0, 0, 0)) for m in pool) if any(c)),
        [0, 0, 0],
    )
    return info


# --------------------------------------------------------------------------- #
# Cync connection management
# --------------------------------------------------------------------------- #
class CyncManager:
    """Owns the pycync Auth/Cync objects, the login state machine and state polling."""

    def __init__(self, http: ClientSession):
        self.http = http
        self.auth: Auth | None = None
        self.api: Cync | None = None
        self.state = "starting"  # starting | needs_2fa | ready | error
        self.error = ""
        self.states_loaded = False  # True once Cync has actually reported light states
        self._lock = asyncio.Lock()
        self._poll_task: asyncio.Task | None = None
        self._refresh_task: asyncio.Task | None = None
        self._retry_task: asyncio.Task | None = None

    # ---- session persistence ------------------------------------------------
    def _save_session(self, user: User) -> None:
        SESSION_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = {
            "access_token": user.access_token,
            "refresh_token": user.refresh_token,
            "authorize": user.authorize,
            "user_id": user.user_id,
            "expires_at": user.expires_at,
        }
        SESSION_FILE.write_text(json.dumps(data))
        os.chmod(SESSION_FILE, 0o600)  # contains tokens: owner-only

    def _load_session(self) -> User | None:
        try:
            d = json.loads(SESSION_FILE.read_text())
            return User(
                d["access_token"], d["refresh_token"], d["authorize"],
                d["user_id"], expires_at=d["expires_at"],
            )
        except (OSError, KeyError, ValueError):
            return None

    # ---- login flow ---------------------------------------------------------
    async def start(self) -> None:
        async with self._lock:
            # 1) try a saved session first (avoids a 2FA email on every start)
            saved = self._load_session()
            if saved:
                self.auth = Auth(self.http, user=saved, username=EMAIL, password=PASSWORD)
                try:
                    if saved.expires_at < time.time() + 60:
                        await self.auth.async_refresh_user_token()
                        self._save_session(self.auth.user)
                    await self._connect()
                    return
                except Exception as e:  # noqa: BLE001 - fall through to fresh login
                    log.warning("Saved session unusable (%s); logging in fresh", e)

            # 2) fresh login with email + password
            if not (EMAIL and PASSWORD):
                self.state, self.error = "error", (
                    "No Cync login yet. In Kodi, open Add-ons > Program add-ons > Cync Lights > "
                    "Settings and enter your Cync email and password."
                )
                return
            self.auth = Auth(self.http, username=EMAIL, password=PASSWORD)
            try:
                await self.auth.login()
                self._save_session(self.auth.user)
                await self._connect()
            except TwoFactorRequiredError:
                # pycync has already emailed the code at this point
                self.state = "needs_2fa"
                log.info("2FA code emailed; submit it at http://%s:%s/", HOST, PORT)
            except AuthFailedError as e:
                self.state, self.error = "error", f"Login failed: {e}"
            except Exception as e:  # noqa: BLE001 - network down, Cync unreachable, ...
                # Stay up (so the page and the Kodi add-on can show this) and retry.
                log.warning("Can't reach Cync (%s); retrying in 60 s", e)
                self.state, self.error = "error", (
                    f"Can't reach Cync right now ({type(e).__name__}). Retrying every minute."
                )
                self._retry_task = asyncio.create_task(self._retry_later())

    async def _retry_later(self) -> None:
        await asyncio.sleep(60)
        await self.start()

    async def submit_2fa(self, code: str) -> None:
        async with self._lock:
            if not self.auth:
                raise CyncError("Login not started")
            await self.auth.login(code.strip())  # raises AuthFailedError if wrong
            self._save_session(self.auth.user)
            await self._connect()

    async def _connect(self) -> None:
        self.states_loaded = False
        self.api = await Cync.create(self.auth)
        self.api.set_update_callback(self._on_state_update)
        self.state, self.error = "ready", ""
        log.info("Connected: %d light(s), %d group/room(s)",
                 len([t for t in self.targets() if t.kind == "light"]),
                 len([t for t in self.targets() if t.kind != "light"]))
        # pycync does NOT read light states by itself: lights start out as
        # "off, 0%" until we ask the mesh for a status report. Do that now, and
        # keep doing it periodically.
        if self._poll_task:
            self._poll_task.cancel()
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        for t in (self._poll_task, self._refresh_task, self._retry_task):
            if t:
                t.cancel()
        if self.api:
            await self.api.shut_down()

    # ---- state polling ------------------------------------------------------
    def _on_state_update(self, updated) -> None:
        # pycync has already written the new values into the device objects;
        # we just note that real data has arrived.
        if not self.states_loaded:
            log.info("Received first light states from Cync")
        self.states_loaded = True

    async def refresh_states(self) -> None:
        """Ask the Cync hub for a fresh status report of every light."""
        if not self.api:
            return
        try:
            # pycync waits internally until a Wi-Fi hub has been found
            await asyncio.wait_for(self.api._command_client.update_mesh_devices(), timeout=20)
        except NoHubConnectedError:
            log.warning("No Wi-Fi-connected Cync device found to act as a hub; cannot read states.")
        except asyncio.TimeoutError:
            log.warning("Timed out waiting for a Cync hub to answer the state request.")
        except Exception:  # noqa: BLE001
            log.exception("State refresh failed")

    async def _poll_loop(self) -> None:
        while True:
            await self.refresh_states()
            # retry quickly until the first states arrive, then settle down
            await asyncio.sleep(POLL_SECONDS if self.states_loaded else 3)

    def schedule_refresh(self, delay: float = 1.5) -> None:
        """Re-read states shortly after a command (debounced) to correct any guess."""
        if self._refresh_task and not self._refresh_task.done():
            self._refresh_task.cancel()

        async def later():
            await asyncio.sleep(delay)
            await self.refresh_states()

        self._refresh_task = asyncio.create_task(later())

    # ---- what can be controlled --------------------------------------------
    def lights(self) -> list[CyncLight]:
        return [d for d in (self.api.get_devices() if self.api else []) if isinstance(d, CyncLight)]

    def targets(self) -> list[Target]:
        """Rooms first, then groups, then individual lights."""
        if not self.api:
            return []
        rooms: list[Target] = []
        groups: list[Target] = []
        for home in self.api.get_homes():
            for room in home.rooms:
                members = [d for d in room.devices if isinstance(d, CyncLight)]
                for g in room.groups:
                    gm = [d for d in g.devices if isinstance(d, CyncLight)]
                    members += gm
                    groups.append(Target("group", g, gm))
                rooms.append(Target("room", room, members))
        singles = [Target("light", d, [d]) for d in self.lights()]
        return rooms + groups + singles

    def find_target(self, target_id: str) -> Target | None:
        return next((t for t in self.targets() if t.id == target_id), None)


def apply_guess(t: Target, action: str, value) -> None:
    """Optimistically update cached state so the UI is right immediately;
    the follow-up refresh replaces this with what the lights really report."""
    for m in t.members:
        on = m._is_on
        if action == "power":
            m.update_state(bool(value))
        elif action == "brightness":
            m.update_state(on, brightness=value)
        elif action == "color_temp":
            m.update_state(on, color_temp=value)
        elif action == "rgb":
            m.update_state(on, color_temp=254, rgb=tuple(value))  # 254 = "RGB mode" marker


async def send_command(t: Target, action: str, value) -> None:
    if t.kind == "light":
        light = t.obj
        if action == "power":
            await (light.turn_on() if value else light.turn_off())
        elif action == "brightness":
            await light.set_brightness(value)
        elif action == "color_temp":
            await light.set_color_temp(value)
        elif action == "rgb":
            await light.set_rgb(tuple(value))
        return
    # Groups/rooms: pycync's own methods wrongly refuse (empty capability set),
    # so go straight to its command client, which is what they call internally.
    client = t.obj._command_client
    if action == "power":
        await client.set_power_state(t.obj, bool(value))
    elif action == "brightness":
        await client.set_brightness(t.obj, value)
    elif action == "color_temp":
        await client.set_color_temp(t.obj, value)
    elif action == "rgb":
        await client.set_rgb(t.obj, tuple(value))


# --------------------------------------------------------------------------- #
# HTTP layer
# --------------------------------------------------------------------------- #
@web.middleware
async def auth_middleware(request: web.Request, handler):
    if WEB_TOKEN:
        supplied = request.query.get("token", "")
        header = request.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            supplied = header[7:]
        if not hmac.compare_digest(supplied, WEB_TOKEN):
            return web.json_response({"error": "unauthorized"}, status=401)
    return await handler(request)


def mgr(request: web.Request) -> CyncManager:
    return request.app["mgr"]


def need_ready(request: web.Request) -> CyncManager:
    m = mgr(request)
    if m.state != "ready":
        raise web.HTTPServiceUnavailable(
            text=json.dumps({"error": f"not ready ({m.state})", "detail": m.error}),
            content_type="application/json",
        )
    return m


async def index(request: web.Request) -> web.Response:
    return web.Response(text=PAGE, content_type="text/html")


async def status(request: web.Request) -> web.Response:
    m = mgr(request)
    return web.json_response({"state": m.state, "error": m.error, "states_loaded": m.states_loaded})


async def login_2fa(request: web.Request) -> web.Response:
    m = mgr(request)
    body = await request.json()
    try:
        await m.submit_2fa(str(body.get("code", "")))
    except AuthFailedError:
        return web.json_response({"error": "Wrong code, try again."}, status=400)
    except CyncError as e:
        return web.json_response({"error": str(e)}, status=400)
    return web.json_response({"ok": True})


async def list_devices(request: web.Request) -> web.Response:
    m = need_ready(request)
    if request.query.get("refresh"):
        await m.refresh_states()
        await asyncio.sleep(0.8)  # let the status packets land
    return web.json_response([describe(t) for t in m.targets()])


REQUIRED_CAP = {
    "power": CyncCapability.ON_OFF,
    "brightness": CyncCapability.DIMMING,
    "color_temp": CyncCapability.CCT_COLOR,
    "rgb": CyncCapability.RGB_COLOR,
}


async def control(request: web.Request) -> web.Response:
    """POST /api/devices/{id}/{action}   action = power|brightness|color_temp|rgb
    {id} is e.g. "light:123-45", "group:123-67" or "room:123-89" (see GET /api/devices)."""
    m = need_ready(request)
    t = m.find_target(request.match_info["id"])
    if not t:
        return web.json_response({"error": "unknown device"}, status=404)
    action = request.match_info["action"]
    if action not in REQUIRED_CAP:
        return web.json_response({"error": "unknown action"}, status=404)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "invalid JSON"}, status=400)

    try:
        if action == "power":
            value = bool(body.get("on"))
        elif action == "brightness":
            value = int(body["value"])
            if not 0 <= value <= 100:
                raise ValueError("brightness must be 0-100")
        elif action == "color_temp":
            value = int(body["value"])
            if not 1 <= value <= 100:
                raise ValueError("color_temp must be 1-100 (1=blue/cool, 100=orange/warm)")
        else:  # rgb
            if "hex" in body:
                h = str(body["hex"]).lstrip("#")
                if not re.fullmatch(r"[0-9a-fA-F]{6}", h):
                    raise ValueError("hex must look like #ff8800")
                value = (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
            else:
                value = (int(body["r"]), int(body["g"]), int(body["b"]))
            if not all(0 <= c <= 255 for c in value):
                raise ValueError("rgb values must be 0-255")
    except (KeyError, ValueError, TypeError) as e:
        return web.json_response({"error": f"bad request: {e}"}, status=400)

    if REQUIRED_CAP[action] not in t.caps:
        return web.json_response(
            {"error": f"'{t.obj.name}' doesn't support {action} (for groups, every member must)."},
            status=400,
        )

    try:
        await send_command(t, action, value)
    except CyncError as e:
        return web.json_response({"error": str(e)}, status=502)
    except Exception as e:  # no hub connected, connection dropped, etc.
        log.exception("control failed")
        return web.json_response({"error": f"{type(e).__name__}: {e}"}, status=502)

    apply_guess(t, action, value)
    m.schedule_refresh()
    return web.json_response({"ok": True})


async def on_startup(app: web.Application) -> None:
    app["http"] = ClientSession()
    app["mgr"] = CyncManager(app["http"])
    await app["mgr"].start()


async def on_cleanup(app: web.Application) -> None:
    await app["mgr"].stop()
    await app["http"].close()


def make_app() -> web.Application:
    app = web.Application(middlewares=[auth_middleware])
    app.router.add_get("/", index)
    app.router.add_get("/api/status", status)
    app.router.add_post("/api/login/2fa", login_2fa)
    app.router.add_get("/api/devices", list_devices)
    app.router.add_post("/api/devices/{id}/{action}", control)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


# --------------------------------------------------------------------------- #
# Single-page UI (no external assets). Uses textContent only - no HTML injection.
# --------------------------------------------------------------------------- #
PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Cync Lights</title>
<style>
:root{--bg:#f4f5f7;--card:#fff;--fg:#1c1e21;--mut:#6b7280;--acc:#f59e0b;--bd:#e5e7eb}
@media (prefers-color-scheme:dark){:root{--bg:#121316;--card:#1c1e22;--fg:#eceef1;--mut:#9aa0aa;--bd:#2c2f35}}
*{box-sizing:border-box}body{margin:0;font:16px system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;align-items:center;justify-content:space-between;padding:14px 18px}
h1{font-size:1.15rem;margin:0}h2{font-size:.8rem;text-transform:uppercase;letter-spacing:.06em;color:var(--mut);margin:18px 18px 8px}
button{font:inherit;border:1px solid var(--bd);background:var(--card);color:var(--fg);border-radius:8px;padding:6px 12px;cursor:pointer}
.grid{display:grid;gap:12px;padding:0 18px;grid-template-columns:repeat(auto-fill,minmax(260px,1fr))}
.card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:14px}
.top{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;gap:8px}
.name{font-weight:600}.off{opacity:.6}.mut{color:var(--mut);font-size:.85rem}
label{display:block;margin-top:10px;font-size:.85rem;color:var(--mut)}
input[type=range]{width:100%}input[type=color]{width:100%;height:34px;border:0;background:none}
.on-btn[aria-pressed=true]{background:var(--acc);color:#000;border-color:var(--acc)}
#msg{padding:0 18px 6px;color:var(--mut);min-height:1.2em}
#tfa{margin:18px;padding:14px;border:1px solid var(--bd);border-radius:12px;background:var(--card);display:none;max-width:420px}
#tfa input{font:inherit;padding:6px 8px;width:9em}
</style></head><body>
<header><h1>Cync Lights</h1><button id="refresh">Refresh</button></header>
<div id="msg"></div>
<div id="tfa"><b>Two-factor code needed.</b>
  <p class="mut">Cync emailed you a verification code.</p>
  <input id="code" inputmode="numeric" autocomplete="one-time-code" placeholder="123456">
  <button id="send">Submit</button></div>
<div id="out"></div>
<script>
const token = new URLSearchParams(location.search).get('token');
const H = {'Content-Type':'application/json', ...(token?{Authorization:'Bearer '+token}:{})};
const $ = id => document.getElementById(id);
const msg = t => $('msg').textContent = t || '';

async function api(path, opts={}) {
  const r = await fetch(path, {headers:H, ...opts});
  const j = await r.json().catch(()=>({}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
const post = (id, action, body) =>
  api(`/api/devices/${encodeURIComponent(id)}/${action}`, {method:'POST', body:JSON.stringify(body)})
    .catch(e => msg(e.message));

const debounce = (fn, ms=250) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(()=>fn(...a), ms); }; };
const hex = ([r,g,b]) => '#' + [r,g,b].map(v => Math.min(255,v).toString(16).padStart(2,'0')).join('');

function slider(label, min, max, val, onInput) {
  const l = document.createElement('label'); l.textContent = label;
  const s = document.createElement('input'); s.type='range'; s.min=min; s.max=max; s.value=val;
  s.addEventListener('input', debounce(() => onInput(+s.value)));
  l.appendChild(s); return l;
}

function card(d) {
  const c = document.createElement('div'); c.className = 'card' + (d.on===false?' off':'');
  const top = document.createElement('div'); top.className='top';
  const nm = document.createElement('div');
  const a = document.createElement('div'); a.className='name'; a.textContent = d.name;
  const b = document.createElement('div'); b.className='mut';
  b.textContent = [d.kind!=='light' ? d.members+' light'+(d.members===1?'':'s') : '', d.online?'':'offline'].filter(Boolean).join(' \u00b7 ');
  nm.append(a, b); top.appendChild(nm);
  if (d.can_power) {
    const btn = document.createElement('button'); btn.className='on-btn';
    btn.setAttribute('aria-pressed', !!d.on); btn.textContent = d.on ? 'On' : 'Off';
    btn.onclick = async () => { await post(d.id,'power',{on:!d.on}); setTimeout(() => load(), 700); };
    top.appendChild(btn);
  }
  c.appendChild(top);
  if (d.can_dim) c.appendChild(slider('Brightness', 0, 100, d.brightness ?? 0, v => post(d.id,'brightness',{value:v})));
  if (d.can_cct) c.appendChild(slider('Color temp (cool \u2192 warm)', 1, 100, d.color_temp || 50, v => post(d.id,'color_temp',{value:v})));
  if (d.can_rgb) {
    const l = document.createElement('label'); l.textContent = 'Color';
    const p = document.createElement('input'); p.type='color';
    p.value = d.rgb && d.rgb.some(v=>v) ? hex(d.rgb) : '#ffffff';
    p.addEventListener('input', debounce(() => post(d.id,'rgb',{hex:p.value})));
    l.appendChild(p); c.appendChild(l);
  }
  return c;
}

function render(devs) {
  const out = $('out'); out.replaceChildren();
  const sections = [['room','Rooms'],['group','Groups'],['light','Lights']];
  for (const [kind, title] of sections) {
    const items = devs.filter(d => d.kind === kind);
    if (!items.length) continue;
    const h = document.createElement('h2'); h.textContent = title;
    const g = document.createElement('div'); g.className = 'grid';
    items.forEach(d => g.appendChild(card(d)));
    out.append(h, g);
  }
  if (!devs.length) msg('No lights found on this account.');
}

let timer;
async function load(refresh) {
  clearTimeout(timer);
  try {
    const s = await api('/api/status');
    $('tfa').style.display = s.state === 'needs_2fa' ? 'block' : 'none';
    if (s.state === 'needs_2fa') { msg(''); return; }
    if (s.state !== 'ready') { msg(s.error || ('State: ' + s.state)); return; }
    // don't redraw under the user's finger while a slider/picker is in use
    if (!(document.activeElement && document.activeElement.tagName === 'INPUT' && !refresh)) {
      render(await api('/api/devices' + (refresh ? '?refresh=1' : '')));
    }
    msg(s.states_loaded ? '' : 'Reading current light states from Cync\u2026');
    timer = setTimeout(() => load(), s.states_loaded ? 15000 : 2000);
  } catch (e) { msg(e.message); timer = setTimeout(() => load(), 5000); }
}
$('refresh').onclick = () => load(true);
$('send').onclick = async () => {
  try { await api('/api/login/2fa', {method:'POST', body:JSON.stringify({code:$('code').value})}); load(); }
  catch (e) { msg(e.message); }
};
load();
</script></body></html>
"""

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if HOST not in ("127.0.0.1", "localhost", "::1") and not WEB_TOKEN:
        log.warning("Binding to %s with no CYNC_WEB_TOKEN: anyone on your network can control your lights.", HOST)
    web.run_app(make_app(), host=HOST, port=PORT)
