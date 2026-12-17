"""Cync Lights background service, running inside Kodi.

- Restarts the server when the login or web page settings change.
- Tells you on screen when Cync has emailed a 2FA code.
"""
import xbmc
import xbmcgui

from cynclib import KEYS, NAME, api, helper, service_state, settings


def notify(message, ms=8000):
    xbmcgui.Dialog().notification(NAME, message, xbmcgui.NOTIFICATION_INFO, ms)


class Monitor(xbmc.Monitor):
    def __init__(self):
        super().__init__()
        self.saved = self.snapshot()

    @staticmethod
    def snapshot():
        values = settings()
        return tuple(values[key] for key in KEYS)

    def onSettingsChanged(self):
        current = self.snapshot()
        if current == self.saved:
            return
        self.saved = current
        if service_state()[1] == "disabled":
            return  # killed: changing settings doesn't turn it back on
        ok, _ = helper("restart")
        if ok:
            notify("Settings saved. Restarting the Cync server.", 5000)


monitor = Monitor()
last_state = None
while not monitor.waitForAbort(15):
    ok, status = api("/api/status", timeout=3)
    state = (status or {}).get("state") if ok else None
    if state == "needs_2fa" and last_state != "needs_2fa":
        notify("Cync emailed you a code. Open Add-ons > Cync Lights to enter it.", 12000)
    last_state = state
