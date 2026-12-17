#!/usr/bin/python3
"""Wireless display receiver (Wi-Fi Display / Miracast sink) for Samsung
wireless DeX and Smart View.

Run by dex-osmc.service, which has already stopped Kodi and taken the Wi-Fi
chip away from connman (prepare), and gives both back when this exits
(restore). One phone session per run:

1. wpa_supplicant makes the box visible to phones as a Wi-Fi Direct display.
2. When a phone connects, the box becomes the group owner and hands the phone
   an address (dnsmasq).
3. The box opens the RTSP control connection to the phone, agrees on the video
   and audio formats, and asks it to start streaming.
4. GStreamer plays the stream (RTP, MPEG-TS, H.264 + AAC) with the Pi's
   hardware H.264 decoder straight to the screen.

It ends when the phone disconnects, or when nothing connects in time.
"""
import glob
import os
import re
import select
import shlex
import signal
import socket
import subprocess
import time
import xml.etree.ElementTree as ET

RUN = os.environ.get("DEX_RUN", "/run/dex-osmc")
CTRL_DIR = RUN + "/wpa"
LEASES = RUN + "/leases"
CONF = "/usr/lib/dex-osmc/p2p.conf"
SETTINGS = "/home/osmc/.kodi/userdata/addon_data/script.wireless-display/settings.xml"
GO_ADDR = "192.168.173.1"
DHCP_RANGE = "192.168.173.80,192.168.173.89,255.255.255.0,1h"
RTP_PORT = 1028
# Device information subelement: primary sink, available for a session,
# RTSP control port 7236, 200 Mbit/s.
WFD_DEV_INFO = "000600111c4400c8"
# CEA resolutions offered (bit 0 640x480p60 is mandatory; 5 = 720p30,
# 6 = 720p60, 7 = 1080p30).
CEA = {"1080p30": 0xE1, "720p60": 0x61, "720p30": 0x21}
KEEPALIVE_LIMIT = 90  # phones send one about every 30-60 s


def log(message):
    print(message, flush=True)


# --------------------------------------------------------------------------- #
# Settings from the Kodi add-on
# --------------------------------------------------------------------------- #
def settings():
    values = {}
    try:
        for s in ET.parse(SETTINGS).getroot().iter("setting"):
            if s.get("id"):
                values[s.get("id")] = (s.text if s.text is not None else s.get("value", "")) or ""
    except (OSError, ET.ParseError):
        pass
    try:
        wait = max(1, int(float(values.get("wait") or 3)))
    except ValueError:
        wait = 3
    resolution = values.get("resolution") or "1080p30"
    return {
        "name": (values.get("name") or "").strip() or socket.gethostname(),
        "wait": wait,
        "resolution": resolution if resolution in CEA else "1080p30",
    }


# --------------------------------------------------------------------------- #
# wpa_supplicant control sockets
# --------------------------------------------------------------------------- #
class Ctrl:
    count = 0

    def __init__(self, path, attach=False):
        Ctrl.count += 1
        self.path = path
        self.local = "%s/ctl-%d-%d" % (RUN, os.getpid(), Ctrl.count)
        try:
            os.unlink(self.local)
        except OSError:
            pass
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.bind(self.local)
        self.sock.connect(path)
        if attach:
            self.cmd("ATTACH")

    def cmd(self, text, timeout=5):
        self.sock.send(text.encode())
        deadline = time.time() + timeout
        while time.time() < deadline:
            ready, _, _ = select.select([self.sock], [], [], max(0, deadline - time.time()))
            if not ready:
                break
            reply = self.sock.recv(65536).decode(errors="replace").strip()
            if not reply.startswith("<"):  # skip events that arrive in between
                return reply
        return ""

    def close(self):
        try:
            self.sock.close()
            os.unlink(self.local)
        except OSError:
            pass


def wfd_port(text, default=7236):
    """The phone's RTSP port, from its Wi-Fi Display information."""
    m = re.search(r"wfd_dev_info=0x([0-9a-fA-F]{12})", text)
    if m:
        return int(m.group(1)[4:8], 16) or default
    m = re.search(r"wfd_subelems=00(0006)([0-9a-fA-F]{12})", text)
    if m:
        return int(m.group(2)[4:8], 16) or default
    return default


# --------------------------------------------------------------------------- #
# RTSP (Wi-Fi Display control protocol), sink side
# --------------------------------------------------------------------------- #
def parse_params(body):
    out = {}
    for line in body.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            out[key.strip().lower()] = value.strip()
        elif line.strip():
            out[line.strip().lower()] = ""
    return out


class Rtsp:
    def __init__(self, sock, resolution):
        self.sock = sock
        self.buf = b""
        self.cseq = 0
        self.pending = {}
        self.session = None
        self.url = None
        self.audio = ""
        self.resolution = resolution
        self.last_heard = time.time()
        self.playing = False
        self.ended = False

    # ---- wire format ------------------------------------------------------
    def read(self):
        data = self.sock.recv(65536)
        if not data:
            self.ended = True
            return []
        self.last_heard = time.time()
        self.buf += data
        messages = []
        while b"\r\n\r\n" in self.buf:
            head, rest = self.buf.split(b"\r\n\r\n", 1)
            lines = head.decode(errors="replace").split("\r\n")
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            length = int(headers.get("content-length", "0") or 0)
            if len(rest) < length:
                break
            body, self.buf = rest[:length].decode(errors="replace"), rest[length:]
            messages.append((lines[0], headers, body))
        return messages

    def _send(self, start, headers, body=""):
        lines = [start] + ["%s: %s" % kv for kv in headers]
        if body:
            lines += ["Content-Type: text/parameters", "Content-Length: %d" % len(body.encode())]
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n" + body).encode())

    def request(self, method, url, headers=(), body=""):
        self.cseq += 1
        self.pending[str(self.cseq)] = method
        h = [("CSeq", self.cseq)] + list(headers)
        if self.session and method != "OPTIONS":
            h.append(("Session", self.session))
        log("-> %s %s" % (method, body.strip().replace("\r\n", "; ")))
        self._send("%s %s RTSP/1.0" % (method, url), h, body)

    def respond(self, headers, extra=(), body=""):
        self._send("RTSP/1.0 200 OK", [("CSeq", headers.get("cseq", "0"))] + list(extra), body)

    # ---- what the sink can do --------------------------------------------
    def capability(self, name):
        if name == "wfd_video_formats":
            # native, preferred, profile CHP, level 4.2, CEA, VESA, HH, latency,
            # min slice, slice enc, frame rate control, max h, max v
            return "00 00 02 10 %08x 00000000 00000000 00 0000 0000 00 none none" % CEA[self.resolution]
        return {
            "wfd_audio_codecs": "AAC 00000001 00, LPCM 00000002 00",
            "wfd_client_rtp_ports": "RTP/AVP/UDP;unicast %d 0 mode=play" % RTP_PORT,
            "wfd_connector_type": "05",
        }.get(name, "none")

    # ---- protocol ---------------------------------------------------------
    def handle(self, start, headers, body):
        """Returns "play" when streaming starts, "end" when the phone stops."""
        if start.startswith("RTSP/"):
            method = self.pending.pop(headers.get("cseq", ""), "")
            ok = " 200 " in start + " "
            log("<- %s reply: %s" % (method or "?", start))
            if method == "SETUP" and ok:
                log("   transport: %s" % headers.get("transport", "?"))
                self.session = headers.get("session", "").split(";")[0]
                self.request("PLAY", self.url)
            elif method == "PLAY" and ok:
                self.playing = True
                return "play"
            elif method == "TEARDOWN":
                return "end"
            elif method in ("SETUP", "PLAY") and not ok:
                return "end"
            return None

        method = start.split(" ", 1)[0]
        params = parse_params(body)
        log("<- %s %s" % (method, "; ".join(params) if params else ""))
        if method == "SET_PARAMETER":
            for key, value in params.items():
                log("   %s: %s" % (key, value))
        if method == "OPTIONS":  # M1, then our M2
            self.respond(headers, [("Public", "org.wfa.wfd1.0, GET_PARAMETER, SET_PARAMETER")])
            self.request("OPTIONS", "*", [("Require", "org.wfa.wfd1.0")])
        elif method == "GET_PARAMETER":  # M3, or an empty keep-alive (M16)
            reply = "".join("%s: %s\r\n" % (p, self.capability(p)) for p in params)
            self.respond(headers, body=reply)
        elif method == "SET_PARAMETER":  # M4 formats, M5 triggers
            self.respond(headers)
            if "wfd_presentation_url" in params:
                self.url = params["wfd_presentation_url"].split()[0]
            if "wfd_audio_codecs" in params:
                self.audio = params["wfd_audio_codecs"]
            trigger = params.get("wfd_trigger_method", "").upper()
            if trigger == "SETUP" and self.url:
                self.request("SETUP", self.url,
                             [("Transport", "RTP/AVP/UDP;unicast;client_port=%d" % RTP_PORT)])
            elif trigger == "TEARDOWN":
                self.request("TEARDOWN", self.url or "*")
                return "end"
            elif trigger in ("PLAY", "PAUSE"):
                self.request(trigger, self.url)
        elif method == "TEARDOWN":
            self.respond(headers)
            return "end"
        else:
            self.respond(headers)
        return None

    def request_idr(self):
        """Ask the phone for a full frame, so the picture appears at once."""
        self.request("SET_PARAMETER", "rtsp://localhost/wfd1.0", body="wfd_idr_request\r\n")


# --------------------------------------------------------------------------- #
# Screen, network and player (separate so the tests can replace them)
# --------------------------------------------------------------------------- #
def gst(description, verbose=False):
    # gst-launch-1.0 takes the pipeline as separate words, like a shell would.
    # Its messages go to the journal: warnings and errors always, and with
    # verbose the formats each element agreed on (shows how far data got).
    env = dict(os.environ, GST_DEBUG="2")
    return subprocess.Popen(["gst-launch-1.0", "-v" if verbose else "-q"] + shlex.split(description), env=env)


def show(text):
    """A black screen with centred lines of text (one text layer per line)."""
    lines = text.split("\n")
    top, step = 0.5 - 0.035 * len(lines), 0.07
    layers = "".join(
        " ! textoverlay text=%s valignment=position halignment=center ypos=%.3f wrap-mode=none font-desc=%s"
        % (shlex.quote(line or " "), top + i * step, shlex.quote("Sans 15"))
        for i, line in enumerate(lines))
    return gst("videotestsrc pattern=black ! video/x-raw,width=1280,height=720,framerate=2/1"
               + layers + " ! videoconvert ! kmssink driver-name=vc4")


def hdmi_audio_device():
    try:
        for line in open("/proc/asound/cards"):
            m = re.match(r"\s*\d+\s+\[(\S+)\s*\]", line)
            if m and "hdmi" in m.group(1).lower():
                return "hdmi:CARD=%s,DEV=0" % m.group(1)
    except OSError:
        pass
    return "default"


def play(aac):
    video = ('udpsrc port=%d buffer-size=2097152 caps="application/x-rtp,media=video,'
             'clock-rate=90000,encoding-name=MP2T,payload=33" ! rtpjitterbuffer latency=100 '
             '! rtpmp2tdepay ! tsdemux name=d '
             'd. ! video/x-h264 ! queue ! h264parse ! v4l2h264dec ! kmssink driver-name=vc4 sync=false' % RTP_PORT)
    audio = (' d. ! audio/mpeg ! queue ! aacparse ! avdec_aac ! audioconvert ! audioresample '
             '! alsasink device="%s" sync=false' % hdmi_audio_device()) if aac else ""
    return gst(video + audio, verbose=True)


def start_wpa():
    for path in glob.glob(CTRL_DIR + "/*"):
        os.unlink(path)
    return subprocess.Popen(["wpa_supplicant", "-i", "wlan0", "-D", "nl80211", "-c", CONF])


def run(*args):
    return subprocess.run(list(args), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          universal_newlines=True).stdout


def serve_dhcp(ifname):
    run("ip", "addr", "flush", "dev", ifname)
    run("ip", "addr", "add", GO_ADDR + "/24", "dev", ifname)
    run("ip", "link", "set", ifname, "up")
    if os.path.exists(LEASES):
        os.unlink(LEASES)
    return subprocess.Popen(["dnsmasq", "--keep-in-foreground", "--conf-file=/dev/null", "--port=0",
                             "--interface=" + ifname, "--bind-interfaces", "--dhcp-authoritative",
                             "--dhcp-range=" + DHCP_RANGE, "--dhcp-leasefile=" + LEASES,
                             "--pid-file=" + RUN + "/dnsmasq.pid"])


def leased_address():
    try:
        for line in open(LEASES):
            parts = line.split()
            if len(parts) >= 3:
                return parts[2]
    except OSError:
        pass
    return None


def join_as_client(ifname, event):
    """The phone made itself group owner: get an address from it."""
    m = re.search(r"\bip_addr=(\S+) ip_mask=(\S+) go_ip_addr=(\S+)", event)
    if m:  # handed out during the Wi-Fi handshake
        bits = sum(bin(int(x)).count("1") for x in m.group(2).split("."))
        run("ip", "addr", "add", "%s/%d" % (m.group(1), bits), "dev", ifname)
        run("ip", "link", "set", ifname, "up")
        return m.group(3)
    for client in (["dhclient", "-1", "-v", ifname], ["udhcpc", "-n", "-q", "-i", ifname]):
        try:
            subprocess.run(client, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            continue
        out = run("ip", "-4", "-o", "addr", "show", "dev", ifname)
        m = re.search(r"inet (\d+\.\d+\.\d+)\.\d+/", out)
        if m:
            return m.group(1) + ".1"  # Android's group owner address
    return None


def stop(proc):
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()


# --------------------------------------------------------------------------- #
# The session
# --------------------------------------------------------------------------- #
class Receiver:
    def __init__(self, cfg):
        self.cfg = cfg
        self.procs = {}
        self.events = {}
        self.cmd_sock = None
        self.connecting = (None, 0)
        self.peer_port = {}
        self.source_ip = None
        self.source_port = 7236
        self.rtsp = None
        self.group = None
        self.seen = {}
        self.rx = (0, 0, 0)  # time, bytes, reports made

    # ---- helpers -----------------------------------------------------------
    def screen(self, text):
        stop(self.procs.pop("screen", None))
        self.procs["screen"] = show(text)

    def waiting(self, extra=""):
        self.screen("Wireless display\n\nOn your phone: quick panel > DeX or Smart View\n"
                    "then choose  %s\n\n%sKodi comes back when you disconnect,\n"
                    "or in %d min if nothing connects."
                    % (self.cfg["name"], extra + "\n\n" if extra else "", self.cfg["wait"]))

    def p2p(self, text):
        return self.cmd_sock.cmd(text) if self.cmd_sock else ""

    def attach_new_sockets(self):
        for path in glob.glob(CTRL_DIR + "/*"):
            if path not in self.events:
                try:
                    self.events[path] = Ctrl(path, attach=True)
                except OSError:
                    pass

    def open_wpa(self):
        self.procs["wpa"] = start_wpa()
        for _ in range(40):
            if glob.glob(CTRL_DIR + "/*"):
                break
            time.sleep(0.25)
        time.sleep(0.5)
        main = CTRL_DIR + "/wlan0"
        p2p_dev = CTRL_DIR + "/p2p-dev-wlan0"
        target = p2p_dev if os.path.exists(p2p_dev) else main
        self.cmd_sock = Ctrl(target)
        setup = Ctrl(main) if os.path.exists(main) else self.cmd_sock
        for command in ("SET device_name %s" % self.cfg["name"][:32],
                        "SET device_type 7-0050F204-1",
                        "SET wifi_display 1",
                        "WFD_SUBELEM_SET 0 %s" % WFD_DEV_INFO):
            log("%s -> %s" % (command, setup.cmd(command)))
        self.attach_new_sockets()
        self.listen()

    def listen(self):
        log("P2P_LISTEN -> %s" % self.p2p("P2P_LISTEN"))

    def connect(self, addr, method):
        last, when = self.connecting
        if last == addr and time.time() - when < 15:
            return
        self.connecting = (addr, time.time())
        reply = self.p2p("P2P_CONNECT %s %s go_intent=15" % (addr, method))
        log("P2P_CONNECT %s %s -> %s" % (addr, method, reply))
        if method == "pin" and re.fullmatch(r"\d{8}", reply):
            self.waiting("Enter this PIN on your phone:  %s" % reply)
        elif method != "pbc" and " display" in method:
            self.waiting("Enter this PIN on your phone:  %s" % method.split()[0])

    # ---- Wi-Fi Direct events -------------------------------------------------
    def on_event(self, line):
        m = re.match(r"<\d+>(\S+)\s*(.*)", line)
        if not m:
            return None
        # The same event can arrive on more than one control socket.
        now = time.time()
        if now - self.seen.get(line, 0) < 2:
            return None
        self.seen[line] = now
        name, rest = m.groups()
        addr = (re.match(r"([0-9a-f]{2}(?::[0-9a-f]{2}){5})", rest) or [None])[0]
        if name.startswith("P2P") or name.startswith("AP-"):
            log("event %s %s" % (name, rest))
        if name == "P2P-DEVICE-FOUND" and addr and "wfd_dev_info" in rest:
            self.peer_port[addr] = wfd_port(rest)
        elif name == "P2P-PROV-DISC-PBC-REQ" and addr:
            self.connect(addr, "pbc")
        elif name == "P2P-PROV-DISC-SHOW-PIN" and addr:
            pin = rest.split()[1] if len(rest.split()) > 1 else ""
            self.connect(addr, "%s display" % pin)
        elif name == "P2P-GO-NEG-REQUEST" and addr:
            pbc = "dev_passwd_id=4" in rest
            self.connect(addr, "pbc" if pbc else "pin")
        elif name in ("P2P-GO-NEG-FAILURE", "P2P-GROUP-FORMATION-FAILURE"):
            self.connecting = (None, 0)
            self.waiting("That didn't connect. Try again from your phone.")
            self.listen()
        elif name == "P2P-GROUP-STARTED":
            return self.group_started(rest)
        elif name == "P2P-GROUP-REMOVED" or name == "AP-STA-DISCONNECTED" and self.rtsp:
            return "end"
        return None

    def group_started(self, rest):
        parts = rest.split()
        ifname, role = parts[0], parts[1] if len(parts) > 1 else ""
        if self.group:
            return None
        self.group = ifname
        peer = self.connecting[0]
        if peer:
            self.source_port = self.peer_port.get(peer) or wfd_port(self.p2p("P2P_PEER " + peer))
        log("group %s started as %s; phone RTSP port %d" % (ifname, role, self.source_port))
        self.screen("Connecting...")
        if role == "GO":
            self.procs["dhcp"] = serve_dhcp(ifname)
        else:
            self.source_ip = join_as_client(ifname, rest)
            if not self.source_ip:
                log("couldn't get an address from the phone")
                return "end"
        return None

    # ---- main loop -------------------------------------------------------------
    def run(self):
        deadline = time.time() + self.cfg["wait"] * 60
        self.waiting()
        self.open_wpa()
        rtsp_sock = None
        while True:
            if not self.rtsp and time.time() > deadline:
                log("nothing connected in time")
                return
            if self.rtsp and self.rtsp.playing and time.time() - self.rtsp.last_heard > KEEPALIVE_LIMIT:
                log("phone went quiet")
                return
            if "dhcp" in self.procs and not self.source_ip:
                self.source_ip = leased_address()
            if self.source_ip and not self.rtsp:
                rtsp_sock = self.open_rtsp()
                if not rtsp_sock:
                    return
            if self.rtsp and self.rtsp.playing:
                self.report_traffic()
            player = self.procs.get("player")
            if player and player.poll() is not None:
                log("player stopped (exit %s)" % player.returncode)
                return

            self.attach_new_sockets()
            watched = [c.sock for c in self.events.values()] + ([rtsp_sock] if rtsp_sock else [])
            ready, _, _ = select.select(watched, [], [], 1)
            for sock in ready:
                if sock is rtsp_sock:
                    try:
                        messages = self.rtsp.read()
                    except OSError:
                        messages, self.rtsp.ended = [], True
                    for message in messages:
                        result = self.rtsp.handle(*message)
                        if result == "play":
                            self.start_player()
                        elif result == "end":
                            log("phone ended the session")
                            return
                    if self.rtsp.ended:
                        log("phone closed the connection")
                        return
                else:
                    try:
                        line = sock.recv(65536).decode(errors="replace").strip()
                    except OSError:
                        continue
                    if self.on_event(line) == "end":
                        return

    def open_rtsp(self):
        log("phone is at %s, opening control connection to port %d" % (self.source_ip, self.source_port))
        for _ in range(30):
            try:
                sock = socket.create_connection((self.source_ip, self.source_port), timeout=3)
                self.rtsp = Rtsp(sock, self.cfg["resolution"])
                return sock
            except OSError:
                time.sleep(1)
        log("couldn't reach the phone's control port")
        return None

    def report_traffic(self):
        """Log how much the phone is sending: every 5 s for a minute, then every 30 s."""
        when, last, count = self.rx
        now = time.time()
        if now - when < (5 if count < 12 else 30):
            return
        try:
            total = int(open("/sys/class/net/%s/statistics/rx_bytes" % self.group).read())
        except (OSError, ValueError, TypeError):
            return
        if when:
            log("receiving %d kbit/s from the phone" % ((total - last) * 8 / 1000 / (now - when)))
        self.rx = (now, total, count + 1)

    def start_player(self):
        aac = "AAC" in self.rtsp.audio.upper()
        log("streaming starts (audio: %s)" % (self.rtsp.audio or "none"))
        stop(self.procs.pop("screen", None))
        self.procs["player"] = play(aac)
        time.sleep(1)
        self.rtsp.request_idr()

    def cleanup(self):
        for key in ("player", "screen", "dhcp", "wpa"):
            stop(self.procs.pop(key, None))
        for ctrl in list(self.events.values()) + [self.cmd_sock]:
            if ctrl:
                ctrl.close()


def main():
    os.makedirs(RUN, exist_ok=True)
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(SystemExit(0)))
    receiver = Receiver(settings())
    log("wireless display: %s" % receiver.cfg)
    try:
        receiver.run()
    finally:
        receiver.cleanup()


if __name__ == "__main__":
    main()
