"""Shared helpers for the Cync Lights add-on (menu and background service)."""
import json
import socket
import subprocess
import urllib.error
import urllib.request

import xbmc
import xbmcaddon

NAME = "Cync Lights"
HELPER = ["sudo", "-n", "/usr/bin/osmc-cync"]
KEYS = ("email", "password", "port", "token")


def settings():
    """Current saved settings (a new Addon object, so values are fresh)."""
    addon = xbmcaddon.Addon()
    return {key: addon.getSetting(key) for key in KEYS}


def port(values=None):
    try:
        return int(float((values or settings())["port"] or 8090))
    except ValueError:
        return 8090


def helper(command):
    """Run /usr/bin/osmc-cync as root. Returns (ok, output)."""
    try:
        done = subprocess.run(HELPER + [command], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    return done.returncode == 0, (done.stdout or done.stderr).strip()


def service_state():
    """("active"|"inactive"|"activating"|..., "enabled"|"disabled")."""
    ok, out = helper("status")
    parts = out.split() if ok else []
    return (parts + ["unknown", "unknown"])[:2]


def api(path, body=None, timeout=5):
    """Call the local Cync server. Returns (ok, data); data is a dict or None."""
    values = settings()
    request = urllib.request.Request(
        "http://127.0.0.1:%d%s" % (port(values), path),
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="GET" if body is None else "POST",
    )
    if values["token"].strip():
        request.add_header("Authorization", "Bearer " + values["token"].strip())
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return True, json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return False, json.loads(e.read().decode())
        except ValueError:
            return False, {"error": "HTTP %d" % e.code}
    except (OSError, ValueError):
        return False, None


def lan_address():
    """This box's address on the home network, for the web page link."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # no packet is sent
            return s.getsockname()[0]
    except OSError:
        return xbmc.getIPAddress() or "this-box"


def page_url(values=None):
    values = values or settings()
    url = "http://%s:%d/" % (lan_address(), port(values))
    token = values["token"].strip()
    return url + ("?token=" + token if token else "")
