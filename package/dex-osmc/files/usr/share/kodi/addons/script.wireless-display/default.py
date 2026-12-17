"""Wireless Display: close Kodi and wait for a phone (Samsung DeX, Smart View)."""
import socket
import subprocess

import xbmcaddon
import xbmcgui

addon = xbmcaddon.Addon()
name = addon.getSetting("name").strip() or socket.gethostname()
wait = addon.getSetting("wait") or "3"
dialog = xbmcgui.Dialog()

if dialog.yesno(
        "Wireless Display",
        "Kodi will close and the screen will wait for your phone.[CR][CR]"
        "On your Galaxy, open the quick panel, tap DeX (Wireless DeX) or Smart View, "
        "and choose [B]%s[/B].[CR]"
        "Kodi comes back when you disconnect, or after %s min if nothing connects." % (name, wait)):
    try:
        subprocess.run(["sudo", "-n", "/usr/bin/osmc-wireless-display", "start"], check=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        dialog.ok("Wireless Display", "Couldn't start the wireless display: %s" % e)
