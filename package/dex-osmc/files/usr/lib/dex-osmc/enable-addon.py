#!/usr/bin/python3
"""Turn on the Wireless Display add-on in Kodi once Kodi is up (JSON-RPC on 9090)."""
import json, socket, time

for _ in range(60):
    try:
        with socket.create_connection(("127.0.0.1", 9090), timeout=10) as s:
            s.sendall(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "Addons.SetAddonEnabled",
                                  "params": {"addonid": "script.wireless-display", "enabled": True}}).encode())
            s.recv(4096)
        break
    except OSError:
        time.sleep(5)
