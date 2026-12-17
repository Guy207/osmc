"""Cync Lights: status menu, and the actions behind the settings buttons.

RunScript(script.cync,<action>) with action = code|restart|kill|start|reset.
"""
import sys

import xbmc
import xbmcaddon
import xbmcgui

from cynclib import NAME, api, helper, page_url, service_state

dialog = xbmcgui.Dialog()


def notify(message, ms=5000):
    dialog.notification(NAME, message, xbmcgui.NOTIFICATION_INFO, ms)


def enter_code():
    ok, status = api("/api/status")
    if not ok and status and status.get("error") == "unauthorized":
        dialog.ok(NAME, "The server is still using the old access token. Choose Restart server, then try again.")
        return
    if not ok or not status:
        dialog.ok(NAME, "The Cync server isn't answering yet. If it was just started or reset, "
                        "give it a minute (the first start installs Python, a few minutes).")
        return
    if status.get("state") == "ready":
        notify("Already signed in to Cync")
        return
    if status.get("state") != "needs_2fa":
        dialog.ok(NAME, status.get("error") or "The server isn't waiting for a code (%s)." % status.get("state"))
        return
    code = dialog.input("Code from the Cync email", type=xbmcgui.INPUT_NUMERIC)
    if not code:
        return
    ok, result = api("/api/login/2fa", {"code": code}, timeout=60)
    if ok:
        notify("Signed in to Cync")
    else:
        dialog.ok(NAME, (result or {}).get("error") or "The server didn't answer. Try again.")


def run(action):
    if action == "code":
        return enter_code()
    if action == "kill" and not dialog.yesno(
            NAME, "Stop the Cync server now? It stays off, also after reboots, until you choose Start."):
        return
    if action == "reset" and not dialog.yesno(
            NAME, "Forget the saved Cync login and sign in again? Cync will email you a new code."):
        return
    ok, output = helper(action)
    if not ok:
        dialog.ok(NAME, "That didn't work: %s" % (output or "no permission to control the server"))
        return
    notify({
        "restart": "Restarting the Cync server",
        "start": "Starting the Cync server",
        "kill": "Cync server stopped",
        "reset": "Login forgotten. Watch your email for a new Cync code.",
    }.get(action, "Done"))


def status_text():
    active, enabled = service_state()
    if enabled == "disabled" and active != "active":
        return "Server: off (killed). Choose Start to turn it on."
    if active == "activating":
        return "Server: starting (the first start installs Python, a few minutes)"
    if active != "active":
        return "Server: %s" % active
    ok, status = api("/api/status")
    if not status:
        return "Server: starting up"
    state = status.get("state")
    if state == "ready":
        ok, devices = api("/api/devices")
        lights = len([d for d in devices if d.get("kind") == "light"]) if ok and isinstance(devices, list) else 0
        return "Connected to Cync, %d light(s). Web page: %s" % (lights, page_url())
    if state == "needs_2fa":
        return "Waiting for the code Cync emailed you."
    return "Not connected: %s" % (status.get("error") or state)


def menu():
    while True:
        active, enabled = service_state()
        killed = enabled == "disabled" and active != "active"
        ok, status = api("/api/status")
        options = []
        if status and status.get("state") == "needs_2fa":
            options.append(("Enter the 2FA code", "code"))
        options += [("Start server", "start")] if killed else [("Restart server", "restart"),
                                                               ("Kill server", "kill")]
        options += [("Reset (forget the Cync login)", "reset"), ("Settings", "settings")]
        choice = dialog.select("%s - %s" % (NAME, status_text()), [label for label, _ in options])
        if choice < 0:
            return
        action = options[choice][1]
        if action == "settings":
            xbmcaddon.Addon().openSettings()
        else:
            run(action)
            xbmc.sleep(1500)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        run(sys.argv[1])
    else:
        menu()
