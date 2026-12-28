#!/usr/bin/env python3
"""TV Libre, relais Raspberry Pi.

Le Raspberry joint le serveur IPTV à travers NordVPN et sert à l'iPhone et à l'Apple TV :
  /status                  santé (température, alimentation, VPN, sessions)
  /api?u=URL               requête au serveur (catalogue, guide), relayée
  /live/open?u=URL         direct : ffmpeg reçoit le flux ts et le découpe en HLS (reconnexion automatique)
  /vod/open?u=URL&ext=mkv  film : mp4 relayé tel quel, mkv réemballé en HLS fMP4, ts découpé
  /s/<id>/<fichier>        fichiers d'une session
  /close?id=<id>           fin de session
  /probe?u=URL             le serveur accepte-t-il les plages d'octets (replay lisible comme un film) ?
  /rec/add, /rec/schedule, /rec/list, /rec/stop?id=, /rec/delete?id=, /rec/file/<id>.ts   enregistrements (clé USB)
  /busy                    l'iPhone lit en direct depuis la 5G : les enregistrements de replay se mettent en pause
  /wg/client               configuration WireGuard de l'iPhone (donnée seulement sur le réseau de la maison)
  /rec/add?kind=film       film ou épisode mis de côté sur la clé ; /dl/<id>.mp4 copie lisible vers l'iPhone
  /tv/state?id=            zapping : la chaîne demandée envoie-t-elle des images ?
  /idle                    rien en cours ? (la mise à jour du relais attend)
Une seule lecture à la fois vers le serveur (abonnement limité à une connexion).
Bibliothèque standard Python uniquement, plus ffmpeg.
"""
import collections, glob, hashlib, io, json, math, os, re, shutil, socket, struct, subprocess, sys, tarfile, threading, time, uuid
import http.client, urllib.request, urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

VERSION = "1.26.0"
PORT = int(os.environ.get("TVLIBRE_PORT", "8090"))
RUN = os.environ.get("TVLIBRE_RUN", "/run/tvlibre")
UA = "VLC/3.0.21 LibVLC/3.0.21"
IDLE_STOP = {"live": 120, "idle": 120}   # s sans demande du lecteur : session arrêtée (libère la connexion du compte)
IDLE_STOP_VOD = 6 * 3600     # film en pause : on garde la session (la télécommande peut rester des heures en pause)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- santé

def sh(cmd, timeout=5):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except Exception:
        return ""


def temperature():
    try:
        return int(open("/sys/class/thermal/thermal_zone0/temp").read().strip()) / 1000
    except Exception:
        return None


def throttled():
    out = sh(["vcgencmd", "get_throttled"])
    m = re.search(r"0x([0-9a-fA-F]+)", out)
    if not m:
        return {}
    v = int(m.group(1), 16)
    return {
        "raw": hex(v),
        "undervoltage_now": bool(v & 0x1), "throttled_now": bool(v & 0x4), "soft_temp_limit_now": bool(v & 0x8),
        "undervoltage_since_boot": bool(v & 0x10000), "throttled_since_boot": bool(v & 0x40000),
    }


VPN_COUNTRIES = {"switzerland", "netherlands", "france", "germany", "belgium", "luxembourg", "austria", "italy"}


def vpn_country():
    """Pays de sortie NordVPN du Pi : réglage /etc/tvlibre/vpn_pays (Suisse par défaut)"""
    try:
        c = open("/etc/tvlibre/vpn_pays").read().strip().lower()
        if c in VPN_COUNTRIES:
            return c
    except OSError:
        pass
    return os.environ.get("TVLIBRE_VPN_COUNTRY", "Switzerland")


def vpn_status():
    out = sh(["nordvpn", "status"])
    d = {"raw": out[:400]}
    for line in out.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            d[k.strip().lower().replace(" ", "_")] = v.strip()
    d["connected"] = d.get("status", "").lower() == "connected"
    return d


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.0.1", 9))      # aucun paquet envoyé : choisit l'interface du réseau local
        return s.getsockname()[0]
    except Exception:
        return None
    finally:
        s.close()


# ---------------------------------------------------------------- accès au serveur IPTV

def http_get(url, rng=None, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    if rng:
        req.add_header("Range", rng)
    return urllib.request.urlopen(req, timeout=timeout)


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset("")

    def reset(self, mode):
        with self.lock:
            self.mode, self.bytes, self.secs, self.retries, self.errors, self.bitrate = mode, 0, 0.0, 0, 0, 0.0

    def add(self, n, s):
        with self.lock:
            self.bytes += n
            self.secs += s

    def snapshot(self):
        with self.lock:
            mbps = self.bytes * 8 / self.secs / 1e6 if self.secs > 0 else 0
            return {"mode": self.mode, "download_mbps": round(mbps, 2), "file_mbps": round(self.bitrate, 2),
                    "retries": self.retries, "errors": self.errors}


STATS = Stats()


class RemoteFile:
    """Fichier distant : petites lectures par plage, et lecture continue (une connexion ouverte, réserve devant)."""
    KEEP_BEHIND = 16 << 20
    AHEAD = 160 << 20
    WINDOW = 200 << 20

    def __init__(self, url):
        self.url = url
        self.size = 0
        self.cv = threading.Condition()
        self.buf = bytearray()
        self.start = 0
        self.thread = None
        self.gen = 0             # numéro de connexion (une nouvelle annule l'ancienne)
        self.failure = None
        self.done = False
        self.furthest = 0
        self.closed = False

    def read_range(self, off, n):
        for attempt in range(4):
            try:
                t = time.time()
                with http_get(self.url, "bytes=%d-%d" % (off, off + n - 1)) as r:
                    data = r.read(n)
                    cr = r.headers.get("Content-Range", "")
                    if "/" in cr and cr.split("/")[-1].isdigit():
                        self.size = int(cr.split("/")[-1])
                    elif r.status == 200 and off == 0:
                        self.size = int(r.headers.get("Content-Length") or 0) or self.size
                STATS.add(len(data), time.time() - t)
                return bytes(data)
            except Exception as e:
                STATS.retries += 1
                if attempt == 3:
                    STATS.errors += 1
                    raise
                time.sleep(attempt + 1)

    def _run(self, gen, off):
        pos = off
        while True:
            with self.cv:
                if self.closed or gen != self.gen:
                    return
            try:
                with http_get(self.url, "bytes=%d-" % pos, timeout=30) as r:
                    if r.status not in (200, 206) or (r.status == 200 and pos > 0):
                        raise IOError("HTTP %d" % r.status)
                    last = time.time()
                    while True:
                        with self.cv:
                            while not self.closed and gen == self.gen and \
                                    self.start + len(self.buf) - self.furthest > self.AHEAD:
                                self.cv.wait(1)        # réserve pleine : pause
                            if self.closed or gen != self.gen:
                                return
                        chunk = r.read(256 * 1024)
                        now = time.time()
                        if not chunk:
                            with self.cv:
                                self.done = True
                                self.cv.notify_all()
                            return
                        STATS.add(len(chunk), now - last)
                        last = now
                        with self.cv:
                            if gen != self.gen:
                                return
                            self.buf += chunk
                            pos += len(chunk)
                            self.cv.notify_all()
            except Exception as e:
                STATS.retries += 1
                log("flux interrompu, reprise :", e)
                time.sleep(2)               # reprise à la position atteinte

    def _restart(self, off):
        self.gen += 1
        self.buf = bytearray()
        self.start = off
        self.failure = None
        self.done = False
        self.furthest = off
        th = threading.Thread(target=self._run, args=(self.gen, off), daemon=True)
        th.start()
        self.thread = th

    def read_stream(self, off, n, can_seek=True, timeout=60):
        end = min(off + n, self.size) if self.size else off + n
        with self.cv:
            buf_end = self.start + len(self.buf)
            reachable = self.thread is not None and self.start <= off <= buf_end + self.WINDOW
            if not reachable:
                if not can_seek:
                    raise IOError("hors de la réserve")
                self._restart(off)
            self.furthest = max(self.furthest, end)
            self.cv.notify_all()
            deadline = time.time() + timeout
            while self.start + len(self.buf) < end and not self.done:
                if self.closed:
                    raise IOError("fermé")
                if off < self.start:
                    if not can_seek:
                        raise IOError("relancé ailleurs")
                    self._restart(off)
                left = deadline - time.time()
                if left <= 0:
                    raise IOError("délai dépassé")
                self.cv.wait(min(1, left))
            data = bytes(self.buf[off - self.start:end - self.start])
            # élagage derrière la lecture
            drop = off - self.KEEP_BEHIND - self.start
            if drop > (8 << 20):
                del self.buf[:drop]
                self.start += drop
            self.cv.notify_all()
            return data

    def close(self):
        with self.cv:
            self.closed = True
            self.gen += 1
            self.cv.notify_all()


# ---------------------------------------------------------------- mkv → HLS fMP4

def vint(b, p, keep):
    if p >= len(b) or b[p] == 0:
        return None, p, 0
    first = b[p]
    n, mask = 1, 0x80
    while not first & mask:
        n += 1
        mask >>= 1
    if p + n > len(b):
        return None, p, 0
    v = first if keep else first & (mask - 1)
    for i in range(1, n):
        v = (v << 8) | b[p + i]
    return v, p + n, n


def elem(b, p):
    i, q, il = vint(b, p, True)
    if i is None or il > 4:
        return None
    s, r, sl = vint(b, q, False)
    if s is None:
        return None
    if s == (1 << (7 * sl)) - 1:
        s = -1
    return i, s, r


def children(b, start, end):
    p = start
    while p < end:
        e = elem(b, p)
        if e is None:
            break
        i, s, d = e
        if s < 0 or d + s > end:
            break
        yield i, d, s
        p = d + s


def uint(b, d, s):
    v = 0
    for x in b[d:d + s]:
        v = (v << 8) | x
    return v


def flt(b, d, s):
    return struct.unpack(">f", b[d:d + 4])[0] if s == 4 else struct.unpack(">d", b[d:d + 8])[0] if s == 8 else 0.0


SEGMENT, SEEKHEAD, INFO, TRACKS, CUES, CLUSTER = 0x18538067, 0x114D9B74, 0x1549A966, 0x1654AE6B, 0x1C53BB6B, 0x1F43B675


class Track:
    def __init__(self):
        self.num = self.type = self.w = self.h = self.ch = self.defdur = 0
        self.codec, self.priv, self.lang, self.name = "", b"", "und", ""
        self.rate, self.default, self.forced, self.strip, self.compressed = 0.0, True, False, b"", False


def parse_tracks(b):
    out = []
    for i, d, s in children(b, 0, len(b)):
        if i != 0xAE:
            continue
        t = Track()
        for j, dd, ss in children(b, d, d + s):
            v = b[dd:dd + ss]
            if j == 0xD7: t.num = uint(b, dd, ss)
            elif j == 0x83: t.type = uint(b, dd, ss)
            elif j == 0x86: t.codec = v.decode("latin1").rstrip("\0")
            elif j == 0x63A2: t.priv = bytes(v)
            elif j == 0x22B59C: t.lang = v.decode("latin1").rstrip("\0")
            elif j == 0x536E: t.name = v.decode("utf8", "replace").rstrip("\0")
            elif j == 0x23E383: t.defdur = uint(b, dd, ss)
            elif j == 0x88: t.default = uint(b, dd, ss) != 0
            elif j == 0x55AA: t.forced = uint(b, dd, ss) != 0
            elif j == 0xE0:
                for k, d3, s3 in children(b, dd, dd + ss):
                    if k == 0xB0: t.w = uint(b, d3, s3)
                    elif k == 0xBA: t.h = uint(b, d3, s3)
            elif j == 0xE1:
                for k, d3, s3 in children(b, dd, dd + ss):
                    if k == 0xB5: t.rate = flt(b, d3, s3)
                    elif k == 0x9F: t.ch = uint(b, d3, s3)
            elif j == 0x6D80:
                for k, d3, s3 in children(b, dd, dd + ss):
                    if k != 0x6240: continue
                    for l, d4, s4 in children(b, d3, d3 + s3):
                        if l != 0x5034: continue
                        algo, sett = 0, b""
                        for m, d5, s5 in children(b, d4, d4 + s4):
                            if m == 0x4254: algo = uint(b, d5, s5)
                            elif m == 0x4255: sett = bytes(b[d5:d5 + s5])
                        if algo == 3: t.strip = sett
                        else: t.compressed = True
        out.append(t)
    return out


def open_mkv(f):
    head = f.read_range(0, 512 * 1024)
    e = elem(head, 0)
    if not e or e[0] != 0x1A45DFA3:
        raise IOError("pas un mkv")
    e2 = elem(head, e[2] + e[1])
    if not e2 or e2[0] != SEGMENT:
        raise IOError("mkv incomplet")
    seg_start = e2[2]
    pos, info, tracks, cues = {}, None, None, None
    p = seg_start
    while p < len(head):
        e = elem(head, p)
        if e is None or e[0] == CLUSTER or e[1] < 0:
            break
        i, s, d = e
        if d + s <= len(head):
            if i == SEEKHEAD:
                for j, dd, ss in children(head, d, d + s):
                    if j != 0x4DBB: continue
                    sid = spos = None
                    for k, d3, s3 in children(head, dd, dd + ss):
                        if k == 0x53AB: sid = uint(head, d3, s3)
                        elif k == 0x53AC: spos = uint(head, d3, s3)
                    if sid is not None and spos is not None:
                        pos.setdefault(sid, spos)
            elif i == INFO: info = head[d:d + s]
            elif i == TRACKS: tracks = head[d:d + s]
            elif i == CUES: cues = head[d:d + s]
        p = d + s

    def fetch(eid):
        if eid not in pos:
            return None
        off = seg_start + pos[eid]
        h = f.read_range(off, 16)
        ee = elem(h, 0)
        if not ee or ee[0] != eid or ee[1] <= 0:
            return None
        return f.read_range(off + ee[2], ee[1])

    info = info or fetch(INFO)
    tracks = tracks or fetch(TRACKS)
    cues = cues or fetch(CUES)
    if not info or not tracks:
        raise IOError("mkv sans en-tête")
    if not cues:
        raise IOError("fichier sans index : impossible de le découper")
    scale, dur = 1000000, 0.0
    for j, d, s in children(info, 0, len(info)):
        if j == 0x2AD7B1: scale = uint(info, d, s) or 1000000
        elif j == 0x4489: dur = flt(info, d, s)
    ix = {"seg_start": seg_start, "scale": scale, "duration": dur * scale / 1e9, "tracks": parse_tracks(tracks)}
    video = next((t for t in ix["tracks"] if t.type == 1), None)
    pts = []
    for j, d, s in children(cues, 0, len(cues)):
        if j != 0xBB: continue
        tm, trs = None, []
        for k, dd, ss in children(cues, d, d + s):
            if k == 0xB3: tm = uint(cues, dd, ss)
            elif k == 0xB7:
                ct = cp = None
                for l, d3, s3 in children(cues, dd, dd + ss):
                    if l == 0xF7: ct = uint(cues, d3, s3)
                    elif l == 0xF1: cp = uint(cues, d3, s3)
                if cp is not None:
                    trs.append((ct, cp))
        if tm is None: continue
        for ct, cp in trs:
            if video is None or ct == video.num:
                pts.append((tm * scale / 1e9, cp))
    pts.sort()
    segs = []
    for t, cp in pts:
        if segs and (cp == segs[-1][1] or t - segs[-1][0] < 4):     # ~4 s : sauts plus rapides
            continue
        segs.append((t, cp))
    if not segs:
        raise IOError("index vide")
    if ix["duration"] <= 0:
        ix["duration"] = segs[-1][0] + 10
    ix["segs"] = segs
    return ix


def frames_of_block(b, p, end):
    tr, q, _ = vint(b, p, False)
    tc = struct.unpack(">h", bytes(b[q:q + 2]))[0]
    flags = b[q + 2]
    q += 3
    lacing = (flags >> 1) & 3
    if lacing == 0:
        return tr, tc, flags, [(q, end)]
    n = b[q] + 1
    q += 1
    sizes = []
    if lacing == 1:
        for _ in range(n - 1):
            s = 0
            while True:
                x = b[q]; q += 1; s += x
                if x != 255: break
            sizes.append(s)
    elif lacing == 3:
        s, q, _ = vint(b, q, False)
        sizes.append(s)
        for _ in range(n - 2):
            raw, q2, ln = vint(b, q, False)
            s = s + raw - ((1 << (7 * ln - 1)) - 1)
            q = q2
            sizes.append(s)
    else:
        each = (end - q) // n
        sizes = [each] * (n - 1)
    out = []
    for s in sizes:
        out.append((q, q + s)); q += s
    out.append((q, end))
    return tr, tc, flags, out


def parse_clusters(b, tracks, scale):
    """-> {piste: [(pts_ns, données, clé, durée_ns)]}"""
    res = {}
    p, ctc = 0, 0

    def emit(blk, key, dur=0):
        tr, tc, fl, frs = blk
        t = tracks.get(tr)
        if t is None: return
        pts = (ctc + tc) * scale
        for a, z in frs:
            res.setdefault(tr, []).append((pts, t.strip + bytes(b[a:z]), key, dur * scale))

    while p < len(b):
        e = elem(b, p)
        if e is None: break
        i, s, d = e
        if i == CLUSTER:
            p = d
            continue
        if s < 0 or d + s > len(b): break
        if i == 0xE7:
            ctc = uint(b, d, s)
        elif i == 0xA3:
            blk = frames_of_block(b, d, d + s)
            emit(blk, bool(blk[2] & 0x80))
        elif i == 0xA0:
            br, ref, dur = None, False, 0
            for j, dd, ss in children(b, d, d + s):
                if j == 0xA1: br = (dd, dd + ss)
                elif j == 0xFB: ref = True
                elif j == 0x9B: dur = uint(b, dd, ss)
            if br:
                emit(frames_of_block(b, br[0], br[1]), not ref, dur)
        p = d + s
    return res


def box(t, c): return struct.pack(">I", 8 + len(c)) + t.encode() + c
def full(t, v, f, c): return box(t, struct.pack(">I", (v << 24) | f) + c)


class Bits:
    def __init__(self, b): self.b, self.p = b, 0
    def r(self, n):
        v = 0
        for _ in range(n):
            byte = self.p >> 3
            v = (v << 1) | (((self.b[byte] >> (7 - (self.p & 7))) & 1) if byte < len(self.b) else 0)
            self.p += 1
        return v


class BitW:
    def __init__(self): self.v, self.n = 0, 0
    def w(self, n, x): self.v = (self.v << n) | (x & ((1 << n) - 1)); self.n += n
    def bytes(self):
        pad = (-self.n) % 8
        return (self.v << pad).to_bytes((self.n + pad) // 8, "big")


AC3_RATES = [48000, 44100, 32000]
AAC_RATES = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350]
MATRIX = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)


def desc(tag, c): return bytes([tag, len(c)]) + c


def esds(oti, dsi):
    dc = bytes([oti, 0x15, 0, 0, 0]) + struct.pack(">II", 0, 0) + (desc(5, dsi) if dsi else b"")
    return full("esds", 0, 0, desc(3, struct.pack(">HB", 1, 0) + desc(4, dc) + desc(6, b"\x02")))


def audio_setup(t, first):
    c = t.codec
    if c == "A_AC3":
        br = Bits(first)
        if br.r(16) != 0x0B77: return None
        br.r(16); fscod = br.r(2); fsc = br.r(6); bsid = br.r(5); bsmod = br.r(3); acmod = br.r(3)
        if (acmod & 1) and acmod != 1: br.r(2)
        if acmod & 4: br.r(2)
        if acmod == 2: br.r(2)
        lfe = br.r(1)
        if fscod > 2: return None
        w = BitW(); w.w(2, fscod); w.w(5, bsid); w.w(3, bsmod); w.w(3, acmod); w.w(1, lfe); w.w(5, fsc >> 1); w.w(5, 0)
        rate, fdur, cfg, fourcc, codecs = AC3_RATES[fscod], 1536, box("dac3", w.bytes()), "ac-3", "ac-3"
    elif c == "A_EAC3":
        br = Bits(first)
        if br.r(16) != 0x0B77: return None
        br.r(2); br.r(3); frmsiz = br.r(11); fscod = br.r(2)
        if fscod == 3:
            rate = [24000, 22050, 16000, 0][br.r(2)]; nblk = 6
        else:
            rate = AC3_RATES[fscod]; nblk = [1, 2, 3, 6][br.r(2)]
        if not rate: return None
        acmod = br.r(3); lfe = br.r(1); bsid = br.r(5)
        size = (frmsiz + 1) * 2
        dep = len(first) > size + 4 and first[size] == 0x0B and first[size + 1] == 0x77 and (first[size + 2] >> 6) == 1
        kbps = size * 8 * rate // (nblk * 256) // 1000
        w = BitW(); w.w(13, kbps); w.w(3, 0)
        w.w(2, fscod); w.w(5, bsid); w.w(1, 0); w.w(1, 0); w.w(3, 0); w.w(3, acmod); w.w(1, lfe); w.w(3, 0)
        w.w(4, 1 if dep else 0)
        if dep: w.w(9, 0x2)
        else: w.w(1, 0)
        fdur, cfg, fourcc, codecs = nblk * 256, box("dec3", w.bytes()), "ec-3", "ec-3"
    elif c.startswith("A_AAC"):
        asc = t.priv
        if len(asc) < 2:
            idx = AAC_RATES.index(int(t.rate)) if int(t.rate) in AAC_RATES else 3
            asc = bytes([(2 << 3) | (idx >> 1), ((idx & 1) << 7) | (max(1, t.ch) << 3)])
        idx = ((asc[0] & 7) << 1) | (asc[1] >> 7)
        if idx >= len(AAC_RATES): return None
        rate, fdur, cfg, fourcc, codecs = AAC_RATES[idx], 1024, esds(0x40, asc), "mp4a", "mp4a.40.%d" % (asc[0] >> 3)
    elif c == "A_MPEG/L3":
        rate = int(t.rate) or 48000
        fdur, cfg, fourcc, codecs = (1152 if rate >= 32000 else 576), esds(0x6B, b""), "mp4a", "mp4a.40.34"
    else:
        return None
    entry = b"\0" * 6 + struct.pack(">H", 1) + b"\0" * 8 + struct.pack(">HHHHI", max(2, t.ch or 2), 16, 0, 0, rate << 16) + cfg
    return {"timescale": rate, "fdur": fdur, "entry": box(fourcc, entry), "codecs": codecs}


def video_setup(t):
    if t.codec == "V_MPEG4/ISO/AVC" and len(t.priv) > 4:
        fourcc, cfg = "avc1", box("avcC", t.priv)
        codecs = "avc1.%02x%02x%02x" % (t.priv[1], t.priv[2], t.priv[3])
    elif t.codec == "V_MPEGH/ISO/HEVC" and len(t.priv) > 22:
        fourcc, cfg, codecs = "hvc1", box("hvcC", t.priv), None
    else:
        return None
    e = b"\0" * 6 + struct.pack(">H", 1) + b"\0" * 16 + struct.pack(">HHIIIH", t.w, t.h, 0x480000, 0x480000, 0, 1) \
        + b"\0" * 32 + struct.pack(">Hh", 0x18, -1) + cfg
    return {"timescale": 90000, "entry": box(fourcc, e), "codecs": codecs}


def init_segment(setup, video, w=0, h=0):
    ftyp = box("ftyp", b"iso6" + struct.pack(">I", 0) + b"iso6cmfcmp41")
    mvhd = full("mvhd", 0, 0, struct.pack(">IIII", 0, 0, 1000, 0) + struct.pack(">IH", 0x10000, 0x100) + b"\0" * 10 + MATRIX + b"\0" * 24 + struct.pack(">I", 2))
    tkhd = full("tkhd", 0, 3, struct.pack(">IIIII", 0, 0, 1, 0, 0) + b"\0" * 8 + struct.pack(">hhH", 0, 0, 0 if video else 0x100) + b"\0\0" + MATRIX + struct.pack(">II", w << 16, h << 16))
    mdhd = full("mdhd", 0, 0, struct.pack(">IIII", 0, 0, setup["timescale"], 0) + struct.pack(">HH", 0x55C4, 0))
    hdlr = full("hdlr", 0, 0, b"\0" * 4 + (b"vide" if video else b"soun") + b"\0" * 12 + b"TVLibre\0")
    mh = full("vmhd", 0, 1, b"\0" * 8) if video else full("smhd", 0, 0, b"\0" * 4)
    dinf = box("dinf", full("dref", 0, 0, struct.pack(">I", 1) + full("url ", 0, 1, b"")))
    stbl = box("stbl", full("stsd", 0, 0, struct.pack(">I", 1) + setup["entry"]) + full("stts", 0, 0, b"\0" * 4)
               + full("stsc", 0, 0, b"\0" * 4) + full("stsz", 0, 0, b"\0" * 8) + full("stco", 0, 0, b"\0" * 4))
    trak = box("trak", tkhd + box("mdia", mdhd + hdlr + box("minf", mh + dinf + stbl)))
    mvex = box("mvex", full("trex", 0, 0, struct.pack(">IIIII", 1, 1, 0, 0, 0)))
    return ftyp + box("moov", mvhd + trak + mvex)


def media_segment(seq, base, samples, video):
    n = len(samples)
    if video:
        flags, ver = 0x1 | 0x100 | 0x200 | 0x400 | 0x800, 1
        body = b"".join(struct.pack(">IIIi", d, len(x), 0x02000000 if k else 0x01010000, c) for d, x, k, c in samples)
    else:
        flags, ver = 0x1 | 0x100 | 0x200, 0
        body = b"".join(struct.pack(">II", d, len(x)) for d, x, k, c in samples)

    def build(off):
        trun = full("trun", ver, flags, struct.pack(">Ii", n, off) + body)
        traf = box("traf", full("tfhd", 0, 0x020000, struct.pack(">I", 1)) + full("tfdt", 1, 0, struct.pack(">Q", max(0, base))) + trun)
        return box("moof", full("mfhd", 0, 0, struct.pack(">I", seq)) + traf)

    m = build(0)
    m = build(len(m) + 8)
    data = b"".join(x for _, x, _, _ in samples)
    return m + struct.pack(">I", 8 + len(data)) + b"mdat" + data


LANG = {"fre": "fr", "fra": "fr", "eng": "en", "ger": "de", "deu": "de", "spa": "es", "ita": "it", "por": "pt",
        "dut": "nl", "nld": "nl", "jpn": "ja", "kor": "ko", "chi": "zh", "zho": "zh", "ara": "ar", "rus": "ru", "tur": "tr"}
NAMES = {"fr": "Français", "en": "Anglais", "de": "Allemand", "es": "Espagnol", "it": "Italien", "pt": "Portugais",
         "nl": "Néerlandais", "ja": "Japonais", "ko": "Coréen", "zh": "Chinois", "ar": "Arabe", "ru": "Russe", "tr": "Turc"}


def lang2(l):
    l = (l or "und").lower()
    return LANG.get(l, l if len(l) == 2 else "und")


def is_fr(l): return lang2(l) == "fr"


class MKVSession:
    TEXT_SUBS = ("S_TEXT/UTF8", "S_TEXT/ASS", "S_TEXT/SSA", "S_TEXT/WEBVTT", "S_ASS", "S_SSA")

    def __init__(self, url):
        self.f = RemoteFile(url)
        self.ix = open_mkv(self.f)
        tr = self.ix["tracks"]
        self.video = next((t for t in tr if t.type == 1), None)
        if not self.video or self.video.compressed:
            raise IOError("pas d'image lisible")
        self.vset = video_setup(self.video)
        if not self.vset:
            raise IOError("image %s non prise en charge" % self.video.codec)
        all_tracks = {t.num: t for t in tr}
        first = parse_clusters(self.seg_bytes(0, stream=False), all_tracks, self.ix["scale"])
        self.audios = []
        refused = []
        for t in tr:
            if t.type != 2: continue
            s = audio_setup(t, first[t.num][0][1]) if (t.num in first and not t.compressed) else None
            if s: self.audios.append((t, s))
            else: refused.append(t.codec)
        if not self.audios:
            self.f.close()          # libère la connexion du compte avant la conversion du son
            raise IOError("son non pris en charge : " + ", ".join(refused))
        self.audios.sort(key=lambda a: (not is_fr(a[0].lang), not a[0].default))
        self.subs = [t for t in tr if t.type == 17 and not t.compressed and t.codec in self.TEXT_SUBS]
        self.subs.sort(key=lambda t: (not is_fr(t.lang), t.forced))
        self.tracks = {self.video.num: self.video}
        for t, _ in self.audios: self.tracks[t.num] = t
        for t in self.subs: self.tracks[t.num] = t
        self.cache, self.order, self.inflight = {0: {k: v for k, v in first.items() if k in self.tracks}}, [0], {}
        self.lock = threading.Lock()
        STATS.bitrate = (self.f.size * 8 / self.ix["duration"] / 1e6) if self.ix["duration"] > 0 else 0

    @property
    def duration(self): return self.ix["duration"]

    def seg_range(self, i):
        ix = self.ix
        a = ix["seg_start"] + ix["segs"][i][1]
        b = ix["seg_start"] + ix["segs"][i + 1][1] if i + 1 < len(ix["segs"]) else max(a + 1, self.f.size)
        return a, b

    def seg_bytes(self, i, stream=True, can_seek=True):
        a, b = self.seg_range(i)
        return self.f.read_stream(a, b - a, can_seek) if stream else self.f.read_range(a, b - a)

    def seg_dur(self, i):
        s = self.ix["segs"]
        t1 = s[i + 1][0] if i + 1 < len(s) else self.ix["duration"]
        return max(0.1, t1 - s[i][0])

    def frames(self, i, prefetch=False):
        with self.lock:
            if i in self.cache:
                return self.cache[i]
            ev = self.inflight.get(i)
            if ev is None:
                ev = threading.Event()
                self.inflight[i] = ev
                owner = True
            else:
                owner = False
        if not owner:
            ev.wait(90)
            with self.lock:
                if i in self.cache:
                    return self.cache[i]
            raise IOError("morceau indisponible")
        try:
            r = parse_clusters(self.seg_bytes(i, True, not prefetch), self.tracks, self.ix["scale"])
            with self.lock:
                self.cache[i] = r
                self.order.append(i)
                while len(self.order) > 20:
                    self.cache.pop(self.order.pop(0), None)
            return r
        finally:
            with self.lock:
                self.inflight.pop(i, None)
            ev.set()

    def prefetch(self, i):
        for k in range(1, 11):
            j = i + k
            if j < len(self.ix["segs"]):
                with self.lock:
                    busy = j in self.cache or j in self.inflight
                if not busy:
                    threading.Thread(target=lambda j=j: self._quiet(j), daemon=True).start()
                    return              # un seul à la fois : ils s'enchaînent

    def _quiet(self, j):
        try:
            self.frames(j, prefetch=True)
        except Exception:
            pass

    def master(self):
        m = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS"]
        for k, (t, s) in enumerate(self.audios):
            c = lang2(t.lang)
            name = NAMES.get(c, t.lang) + (" · " + t.name if t.name else "") + " (%s)" % s["codecs"]
            m.append('#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="%s",LANGUAGE="%s",DEFAULT=%s,AUTOSELECT=YES,URI="audio%d.m3u8"'
                     % (name.replace('"', "'"), c, "YES" if k == 0 else "NO", k))
        for k, t in enumerate(self.subs):
            c = lang2(t.lang)
            name = NAMES.get(c, t.lang) + (" (forcés)" if t.forced else (" · " + t.name if t.name else "")) + " %d" % (k + 1)
            m.append('#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="sub",NAME="%s",LANGUAGE="%s",DEFAULT=NO,AUTOSELECT=%s,FORCED=%s,URI="subs%d.m3u8"'
                     % (name.replace('"', "'"), c, "YES" if t.forced else "NO", "YES" if t.forced else "NO", k))
        bw = int(self.f.size * 8 / self.duration * 1.3) if self.duration > 0 else 8000000
        inf = '#EXT-X-STREAM-INF:BANDWIDTH=%d,RESOLUTION=%dx%d,AUDIO="aud"' % (max(500000, bw), self.video.w, self.video.h)
        if self.subs: inf += ',SUBTITLES="sub"'
        if self.vset["codecs"]:
            inf += ',CODECS="%s"' % ",".join([self.vset["codecs"]] + sorted({s["codecs"] for _, s in self.audios}))
        m += [inf, "video.m3u8"]
        return "\n".join(m) + "\n"

    def playlist(self, prefix, ext, init=None):
        tgt = math.ceil(max(self.seg_dur(i) for i in range(len(self.ix["segs"]))))
        l = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-TARGETDURATION:%d" % tgt, "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-MEDIA-SEQUENCE:0"]
        if init:
            l += ["#EXT-X-INDEPENDENT-SEGMENTS", '#EXT-X-MAP:URI="%s"' % init]
        for i in range(len(self.ix["segs"])):
            l += ["#EXTINF:%.3f," % self.seg_dur(i), "%s%d.%s" % (prefix, i, ext)]
        l.append("#EXT-X-ENDLIST")
        return "\n".join(l) + "\n"

    def video_seg(self, i, fr):
        pts = [p * 9 // 100000 for p, _, _, _ in fr]
        srt = sorted(pts)
        fb = self.video.defdur * 9 // 100000 if self.video.defdur else 0
        if fb <= 0 and len(srt) > 1: fb = srt[len(srt) // 2] - srt[len(srt) // 2 - 1]
        if fb <= 0: fb = 3600
        smp = []
        for k, (p, (_, d, key, _)) in enumerate(zip(pts, fr)):
            dur = srt[k + 1] - srt[k] if k + 1 < len(srt) else fb
            smp.append((max(1, dur), d, key, p - srt[k]))
        base = srt[0] if srt else int(self.ix["segs"][i][0] * 90000)
        return media_segment(i + 1, base, smp, True)

    def audio_seg(self, i, k, fr):
        s = self.audios[k][1]
        start = fr[0][0] if fr else int(self.ix["segs"][i][0] * 1e9)
        base = max(0, start) * s["timescale"] // 1000000000
        return media_segment(i + 1, base, [(s["fdur"], d, True, 0) for _, d, _, _ in fr], False)

    @staticmethod
    def vtt(fr, codec):
        def st(ns):
            ms = max(0, ns // 1000000)
            return "%02d:%02d:%02d.%03d" % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)
        out = "WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:0,LOCAL:00:00:00.000\n\n"
        for p, d, _, dur in fr:
            txt = d.decode("utf8", "replace")
            if "ASS" in codec or "SSA" in codec:
                parts = txt.split(",", 8)
                if len(parts) == 9: txt = parts[8]
                txt = re.sub(r"\{[^}]*\}", "", txt).replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
            txt = txt.replace("&", "&amp;").replace("\r", "").replace("-->", "→").strip()
            if txt:
                out += "%s --> %s\n%s\n\n" % (st(p), st(p + (dur if dur > 0 else 4000000000)), txt)
        return out

    def get(self, name):
        n = len(self.ix["segs"])
        if name == "master.m3u8": return self.master().encode(), "application/vnd.apple.mpegurl"
        if name == "video.m3u8": return self.playlist("v_", "m4s", "init_v.mp4").encode(), "application/vnd.apple.mpegurl"
        if name == "init_v.mp4": return init_segment(self.vset, True, self.video.w, self.video.h), "video/mp4"
        m = re.fullmatch(r"audio(\d+)\.m3u8", name)
        if m and int(m.group(1)) < len(self.audios):
            k = int(m.group(1))
            return self.playlist("a%d_" % k, "m4s", "init_a%d.mp4" % k).encode(), "application/vnd.apple.mpegurl"
        m = re.fullmatch(r"init_a(\d+)\.mp4", name)
        if m and int(m.group(1)) < len(self.audios):
            return init_segment(self.audios[int(m.group(1))][1], False), "video/mp4"
        m = re.fullmatch(r"subs(\d+)\.m3u8", name)
        if m and int(m.group(1)) < len(self.subs):
            return self.playlist("t%s_" % m.group(1), "vtt").encode(), "application/vnd.apple.mpegurl"
        m = re.fullmatch(r"v_(\d+)\.m4s", name)
        if m and int(m.group(1)) < n:
            i = int(m.group(1))
            fr = self.frames(i)
            self.prefetch(i)
            return self.video_seg(i, fr.get(self.video.num, [])), "video/mp4"
        m = re.fullmatch(r"a(\d+)_(\d+)\.m4s", name)
        if m and int(m.group(1)) < len(self.audios) and int(m.group(2)) < n:
            k, i = int(m.group(1)), int(m.group(2))
            return self.audio_seg(i, k, self.frames(i).get(self.audios[k][0].num, [])), "video/mp4"
        m = re.fullmatch(r"t(\d+)_(\d+)\.vtt", name)
        if m and int(m.group(1)) < len(self.subs) and int(m.group(2)) < n:
            t = self.subs[int(m.group(1))]
            return self.vtt(self.frames(int(m.group(2))).get(t.num, []), t.codec).encode(), "text/vtt"
        raise KeyError(name)

    def close(self): self.f.close()


# ---------------------------------------------------------------- ts (film) → HLS découpé

def ts_sync(b):
    for o in range(188):
        if o + 188 * 5 < len(b) and all(b[o + 188 * k] == 0x47 for k in range(5)):
            return o
    return None


def ts_pid(b, k): return ((b[k + 1] & 0x1F) << 8) | b[k + 2]


def ts_tables(b, s0):
    pat = pmt = None
    pmt_pid = vpid = None
    vtype = 0
    k = s0
    while k + 188 <= len(b) and pmt is None:
        if b[k] == 0x47 and b[k + 1] & 0x40:
            p, q = ts_pid(b, k), k + 5 + b[k + 4]
            if p == 0 and pat is None:
                pat = bytes(b[k:k + 188])
                e = q + 8
                while e + 4 <= k + 184:
                    if (b[e] << 8) | b[e + 1]:
                        pmt_pid = ((b[e + 2] & 0x1F) << 8) | b[e + 3]
                        break
                    e += 4
            elif pmt_pid is not None and p == pmt_pid:
                pmt = bytes(b[k:k + 188])
                ln = ((b[q + 1] & 0x0F) << 8) | b[q + 2]
                end = min(k + 188, q + 3 + ln - 4)
                r = q + 12 + (((b[q + 10] & 0x0F) << 8) | b[q + 11])
                while r + 5 <= end:
                    st, ep = b[r], ((b[r + 1] & 0x1F) << 8) | b[r + 2]
                    if vpid is None and st in (0x1B, 0x24, 0x02):
                        vpid, vtype = ep, st
                    r += 5 + (((b[r + 3] & 0x0F) << 8) | b[r + 4])
        k += 188
    return pat, pmt, vpid, vtype


def ts_pts(b, s0, vpid, last):
    found = None
    k = s0
    while k + 188 <= len(b):
        if b[k] == 0x47 and ts_pid(b, k) == vpid and b[k + 1] & 0x40 and b[k + 3] & 0x10:
            q = k + 4 + ((1 + b[k + 4]) if b[k + 3] & 0x20 else 0)
            if q + 14 <= k + 188 and b[q:q + 3] == b"\0\0\1" and b[q + 7] & 0x80:
                x = q + 9
                v = (((b[x] >> 1) & 7) << 30) | (b[x + 1] << 22) | ((b[x + 2] >> 1) << 15) | (b[x + 3] << 7) | (b[x + 4] >> 1)
                if not last:
                    return v
                found = v
        k += 188
    return found


class TSSession:
    def __init__(self, url):
        self.f = RemoteFile(url)
        head = self.f.read_range(0, 2 << 20)
        s0 = ts_sync(head)
        if s0 is None: raise IOError("fichier ts illisible")
        pat, pmt, vpid, vtype = ts_tables(head, s0)
        if not (pat and pmt and vpid): raise IOError("fichier ts incomplet")
        size = self.f.size
        first = ts_pts(head, s0, vpid, False)
        tl = min(size, 2 << 20)
        tail = self.f.read_range(size - tl, tl)
        t0 = ts_sync(tail)
        lastp = ts_pts(tail, t0, vpid, True) if t0 is not None else None
        if first is None or lastp is None: raise IOError("durée inconnue")
        self.duration = ((lastp - first) % (1 << 33)) / 90000
        if self.duration < 1: raise IOError("durée inconnue")
        self.start = s0
        self.seg = max(188 * 1000, int(size * 4 / self.duration) // 188 * 188)     # ~4 s par morceau
        self.count = math.ceil((size - s0) / self.seg)
        self.header = pat + pmt
        STATS.bitrate = size * 8 / self.duration / 1e6

    def rng(self, i):
        a = self.start + i * self.seg
        b = min(self.f.size, a + self.seg)
        return a, a + (b - a) // 188 * 188

    def get(self, name):
        if name == "master.m3u8":
            total = max(1, self.f.size - self.start)
            l = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:%d" % (math.ceil(self.duration * self.seg / total) + 1),
                 "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-MEDIA-SEQUENCE:0"]
            for i in range(self.count):
                a, b = self.rng(i)
                l += ["#EXTINF:%.3f," % (self.duration * (b - a) / total), "s%d.ts" % i]
            l.append("#EXT-X-ENDLIST")
            return ("\n".join(l) + "\n").encode(), "application/vnd.apple.mpegurl"
        m = re.fullmatch(r"s(\d+)\.ts", name)
        if m and int(m.group(1)) < self.count:
            a, b = self.rng(int(m.group(1)))
            return self.header + self.f.read_stream(a, b - a), "video/mp2t"
        raise KeyError(name)

    def close(self): self.f.close()


# ---------------------------------------------------------------- mp4 : relayé tel quel (plages d'octets)

class Mp4Session:
    """mp4 : une seule connexion continue au serveur (le compte n'en accepte qu'une). Les demandes de plage
    du lecteur sont servies depuis la réserve ; l'index (moov) en fin de fichier est lu une fois au départ."""
    CHUNK = 16 << 20

    def __init__(self, url):
        self.url = url
        self.duration = None
        self.f = RemoteFile(url)
        self.f.WINDOW = 24 << 20        # saut plus loin que ce que la connexion atteint vite : on la relance là-bas
        head = self.f.read_range(0, 64 * 1024)
        if not self.f.size:
            raise IOError("taille du fichier inconnue")
        self.tail = (0, b"")
        # Boîtes de premier niveau : si l'index est après les données, on le garde en mémoire
        pos, data = 0, head
        while pos + 8 <= len(data):
            size, kind = struct.unpack(">I4s", data[pos:pos + 8])
            if size == 1 and pos + 16 <= len(data):
                size = struct.unpack(">Q", data[pos + 8:pos + 16])[0]
            if size < 8:
                break
            if kind == b"mdat":
                moov = pos + size
                if moov < self.f.size and self.f.size - moov <= (64 << 20):
                    self.tail = (moov, self.f.read_range(moov, self.f.size - moov))
                break
            if kind == b"moov":
                break
            pos += size
        self.lock = threading.Lock()

    def read(self, a, b):
        t0, td = self.tail
        if td and a >= t0:
            return td[a - t0:b - t0 + 1]
        with self.lock:                     # une seule lecture à la fois : pas de connexions concurrentes
            return self.f.read_stream(a, b - a + 1)

    def close(self):
        self.f.close()


class ProxySession:
    def __init__(self, url):
        self.url = url
        self.duration = None

    def close(self): pass


# ---------------------------------------------------------------- direct : ffmpeg

class LiveSession:
    def __init__(self, sid, url):
        self.sid, self.url = sid, url
        self.dir = os.path.join(RUN, sid)
        os.makedirs(self.dir, exist_ok=True)
        self.proc = None
        self.stopped = False
        self.restarts = 0
        self.duration = None
        threading.Thread(target=self._supervise, daemon=True).start()

    def _cmd(self, append):
        flags = "delete_segments+independent_segments+omit_endlist+temp_file" + ("+append_list+discont_start" if append else "")
        return ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning",
                "-user_agent", UA, "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_on_network_error", "1",
                "-reconnect_delay_max", "4", "-rw_timeout", "15000000",
                "-fflags", "+genpts+discardcorrupt", "-i", self.url,
                "-map", "0:v:0?", "-map", "0:a?", "-c", "copy", "-sn", "-dn",
                "-f", "hls", "-hls_time", "2", "-hls_list_size", "8", "-hls_flags", flags,
                "-hls_segment_filename", os.path.join(self.dir, "seg_%06d.ts"), os.path.join(self.dir, "live.m3u8")]

    def _supervise(self):
        append = False
        while not self.stopped:
            log("direct", self.sid, "démarrage ffmpeg" + (" (reprise)" if append else ""))
            self.proc = subprocess.Popen(self._cmd(append), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            err = self.proc.stderr.read()
            self.proc.wait()
            if self.stopped:
                break
            self.restarts += 1
            self.gave_up = False
            STATS.retries += 1
            log("direct", self.sid, "ffmpeg arrêté, relance :", (err or "")[-300:])
            append = os.path.exists(os.path.join(self.dir, "live.m3u8"))
            time.sleep(min(5, self.restarts))

    def ready(self):
        p = os.path.join(self.dir, "live.m3u8")
        return os.path.exists(p) and "#EXTINF" in open(p).read()

    def get(self, name):
        if not re.fullmatch(r"live\.m3u8|seg_\d+\.ts", name):
            raise KeyError(name)
        p = os.path.join(self.dir, name)
        if not os.path.exists(p):
            raise KeyError(name)
        with open(p, "rb") as fh:
            return fh.read(), ("application/vnd.apple.mpegurl" if name.endswith(".m3u8") else "video/mp2t")

    def close(self):
        self.stopped = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(3)
            except Exception:
                self.proc.kill()
        shutil.rmtree(self.dir, ignore_errors=True)


# ---------------------------------------------------------------- zapping continu : une seule adresse pour l'Apple TV

HOT = 75.0          # au-dessus : tâches facultatives suspendues (logos, enregistrements de replay)
LOGO_DIR = os.environ.get("TVLIBRE_LOGOS", "/var/cache/tvlibre/logos")


def is_hot():
    t = temperature()
    return t is not None and t >= HOT


class Logos:
    """Courts morceaux « logo de la chaîne sur fond noir », fabriqués une fois puis gardés"""

    def __init__(self):
        self.lock = threading.Lock()
        self.busy = set()

    def path(self, logo):
        import hashlib
        key = hashlib.sha1((logo or "noir").encode()).hexdigest()[:16]
        return os.path.join(LOGO_DIR, key + ".ts")

    def get(self, logo):
        """Chemin du morceau s'il existe ; sinon lancé en fond, et le morceau noir sert en attendant"""
        p = self.path(logo)
        if os.path.exists(p):
            return p
        if logo and not is_hot():
            with self.lock:
                if p not in self.busy:
                    self.busy.add(p)
                    threading.Thread(target=self.make, args=(logo, p), daemon=True).start()
        black = self.path(None)
        if not os.path.exists(black):
            self.make(None, black)
        return black if os.path.exists(black) else None

    def make(self, logo, p):
        os.makedirs(LOGO_DIR, exist_ok=True)
        tmp = p + ".tmp.ts"
        try:
            src = ["-f", "lavfi", "-i", "color=c=black:s=1280x720:r=25:d=1"]
            vf = "format=yuv420p"
            if logo:
                img = p + ".img"
                with http_get(logo, timeout=10) as r, open(img, "wb") as f:
                    f.write(r.read(2 << 20))
                src = ["-f", "lavfi", "-i", "color=c=black:s=1280x720:r=25:d=1", "-i", img]
                vf = "[1:v]scale=420:420:force_original_aspect_ratio=decrease[l];[0:v][l]overlay=(W-w)/2:(H-h)/2,format=yuv420p"
            cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"] + src + [
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "1",
                "-filter_complex" if logo else "-vf", vf, "-c:v", "libx264", "-preset", "ultrafast", "-g", "25",
                "-c:a", "aac", "-b:a", "64k", "-shortest", "-f", "mpegts", tmp]
            subprocess.run(cmd, capture_output=True, timeout=60)
            if os.path.exists(tmp) and os.path.getsize(tmp) > 1000:
                os.replace(tmp, p)
        except Exception as e:
            log("logo :", e)
        finally:
            for f in (tmp, p + ".img"):
                try:
                    os.remove(f)
                except OSError:
                    pass
            with self.lock:
                self.busy.discard(p)


LOGOS = Logos()


class Loudness:
    """Égalisation du son, flux par flux (une chaîne peut avoir plusieurs flux). Au premier visionnage d'un flux,
    le son passe tel quel et le Raspberry mesure la première minute à côté (norme EBU R128, sans toucher à ce que
    reçoit l'Apple TV), puis retient le niveau. Aux visionnages suivants, seul un flux à plus de 2 dB de -23 LUFS
    est corrigé, dès le démarrage, son recalé sur l'horloge de l'image. Nouvelle mesure tous les 30 jours.
    Deux interrupteurs, éteints par défaut, le temps de tester : /loudness?measure=1 et /loudness?on=1."""
    TARGET = -23.0
    MIN_GAP = 2.0
    STALE = 30 * 86400
    FILE = os.path.join(os.path.dirname(LOGO_DIR), "loudness2.json")

    def __init__(self):
        self.lock = threading.Lock()
        try:
            d = json.load(open(self.FILE))
        except Exception:
            d = {}
        self.on = bool(d.get("on", False))
        self.measure = bool(d.get("measure", False))
        self.levels = d.get("levels", {})

    def save(self):
        with self.lock:
            data = {"on": self.on, "measure": self.measure, "levels": dict(self.levels)}
        try:
            os.makedirs(os.path.dirname(self.FILE), exist_ok=True)
            tmp = self.FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, self.FILE)
        except OSError:
            pass

    @staticmethod
    def key(url):
        """Identifiant du flux sans les identifiants du compte (numéro du flux)"""
        base = urllib.parse.urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
        return base.rsplit(".", 1)[0] or url

    def plan(self, key):
        """(gain à appliquer ou None, mesurer ?) pour ce flux"""
        with self.lock:
            lv = self.levels.get(key)
        known = lv is not None and time.time() - lv.get("t", 0) < self.STALE
        gain = None
        if self.on and lv is not None:
            g = max(-10.0, min(10.0, self.TARGET - lv["lufs"]))
            if abs(g) >= self.MIN_GAP:
                gain = g
        return gain, (self.measure and not known and gain is None)

    def listen(self, proc, key):
        """Lit la mesure de ffmpeg : niveau intégré retenu à 60 s de son, puis on laisse filer"""
        done = False
        try:
            for raw in proc.stderr:
                if done:
                    continue                       # (on vide le tuyau, sinon ffmpeg se bloque)
                line = raw.decode("utf-8", "replace")
                if " I:" not in line:
                    continue
                m = re.search(r"t:\s*([\d.]+).*? I:\s*(-?[\d.]+) LUFS", line)
                if not m or float(m.group(1)) < 60:
                    continue
                done = True
                lufs = float(m.group(2))
                if lufs < -60:
                    continue                       # silence (mire, coupure) : pas une mesure
                with self.lock:
                    self.levels[key] = {"lufs": round(lufs, 1), "t": int(time.time())}
                zlog("  niveau sonore du flux", key, ":", lufs, "LUFS")
                self.save()
        except Exception:
            pass

    def describe(self):
        with self.lock:
            lv = dict(self.levels)
        return {"on": self.on, "measure": self.measure, "target": self.TARGET,
                "levels": {k: {"lufs": v["lufs"], "gain": round(max(-10, min(10, self.TARGET - v["lufs"])), 1),
                               "corrigé": self.on and abs(self.TARGET - v["lufs"]) >= self.MIN_GAP,
                               "mesuré": time.strftime("%Y-%m-%d", time.localtime(v["t"]))} for k, v in lv.items()}}


LOUDNESS = Loudness()


ZAPLOG = collections.deque(maxlen=1500)


def zlog(*a):
    """Journal du zapping : commandes reçues, morceaux ajoutés, ce que l'Apple TV demande (/tv/trace)"""
    t = time.time()
    ZAPLOG.append("%s.%03d %s" % (time.strftime("%H:%M:%S", time.localtime(t)), int(t * 1000) % 1000, " ".join(str(x) for x in a)))


def chan(url, logo=None):
    """Nom court d'une chaîne pour le journal (numéro du flux, nom du logo), sans identifiants"""
    k = Loudness.key(url) if url else "?"
    lg = urllib.parse.urlparse(logo).path.rsplit("/", 1)[-1][:30] if logo else ""
    return "%s%s" % (k, ("(" + lg + ")") if lg else "")


# Écran TV Libre (1280×720, JPEG) : affiché sur la télé entre deux lectures
IDLE_JPEG_B64 = (
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAYEBAUEBAYFBQUGBgYHCQ4JCQgICRINDQoOFRIWFhUSFBQXGiEcFxgfGRQUHScdHyIj"
    "JSUlFhwpLCgkKyEkJST/2wBDAQYGBgkICREJCREkGBQYJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQk"
    "JCQkJCQkJCT/wAARCALQBQADASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUF"
    "BAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVW"
    "V1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi"
    "4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAEC"
    "AxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVm"
    "Z2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq"
    "8vP09fb3+Pn6/9oADAMBAAIRAxEAPwD5uooorQAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACii"
    "igAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAo"
    "oooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooA"
    "KKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKK"
    "ACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACii"
    "igAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAo"
    "oooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooA"
    "KKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKK"
    "ACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAopaKAEopaKAEo"
    "paKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKA"
    "EopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopa"
    "KAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEo"
    "paKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKA"
    "EopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKAEopaKACiiigAooooAKKKKACiiigAooooAKKKKACi"
    "iigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigA"
    "ooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAoooo"
    "AKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKK"
    "KACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACi"
    "iigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigA"
    "ooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAoooo"
    "AKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKK"
    "KACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACi"
    "iigAooooAKKKKACiiigBaKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooA"
    "KKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKK"
    "ACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACii"
    "igAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAo"
    "oooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooA"
    "KKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKK"
    "ACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACii"
    "igAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAo"
    "oooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACinUUANop1FADaKdRQA2inUUANo"
    "p1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop1FAD"
    "aKdRQA2inUUANop1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop1FADaKdRQ"
    "A2inUUANop1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop1FADaKdRQA2inU"
    "UANop1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop"
    "1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop1FADaKdRQA2inUUANop1FABRRRQAUUUUAFFFFABRRRQ"
    "AUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUU"
    "UAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFF"
    "FFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFAB"
    "RRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQ"
    "AUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUU"
    "UAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFF"
    "FFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFAB"
    "RRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQ"
    "AUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAtFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFF"
    "FABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABR"
    "RRQAUUUUAFFFIWAoAWimGT0FJvNAElFR7z60bz60ASUVHvPrRvPrQBJRUe8+tG8+tAElFR7z60bz60ASUVHvPrRvPrQBJRUe8+tG"
    "8+tAElFR7z60bz60ASUVHvPrRvPrQBJRUe8+tG8+tAElFR7z60bz60ASUVHvNKJPUUAPopAwNLQAUUUUAFFFFABRRRQAUUUUAFFF"
    "FABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABR"
    "RRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQA"
    "UUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUU"
    "AFFFFABRRRQAUUUUAFFFFABSEgUE4pmc0ABYn2pKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKK"
    "WigBKKWigBKKWigBKUMR70UUAPBBpajzing5oAWiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKK"
    "KACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACi"
    "iigAooooAKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBK"
    "KWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKOlLT"
    "WPOKAGnJpMUtFACYoxS0UAJijFLRQAmKMUtFACYoxS0UAJijFLRQAmKMVunwR4iHhP8A4S06TcrofnCAXhXClj0IHUrnjd0zgZzW"
    "HQAmKMUtFACYoxS0UAJijFLW4vgjxE/hM+LU0m5bQ1mMDXirlVYdSR12543dM8ZoAwsUYpaKAExRilooATFGKWigBMUYpaKAExRi"
    "looATFKMiiigB/WikU84p1ACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtF"
    "ACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUU"
    "tFACUUtFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUA"
    "FFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUzFPPSm0AJijFLRQAmKMUtFAC"
    "YoxS0UAJijFLRQAmKMUtFACYre8DXvh/TvFmm3XinT31DRklH2mBWIyv94gfeAOCV/iAIrCooA/RhbbR/EPh9bZIrS90a9tgixoA"
    "YZYGXgADjbjpjpXxP8ZvhRd/C7xIYYxJPot4WewuW5OO8Tn++v6jB9cdv+zh8Z/+EYvIvB3iC526RdSYsriQ8WczH7hPaNj/AN8s"
    "fQnH0r438GaX498OXeg6vEWgnGVkUfPBIPuyJ6MD+YyDwanYD88sUYrf8c+CtV8AeJLrQdXjAmhO6OVR8lxEfuyJ7H9CCD0rBqgE"
    "xRilrd8E+DNV8feI7XQdIiDTznLyMPkgjH3pH/2R+pwByaAOh+Dfwpu/ij4kFu3mQaPZlXv7peCqnpGh/vt29Bk+mftpbTR/DugG"
    "18m0stHsrYo0bgCGKBV5DZ424znPWqPgbwVpfgDw3a6DpEZEMIy8rD57iQ/ekf8A2ifyGAOBXzf+0h8Z/wDhI7uXwb4fud2k20mL"
    "64jPF3Kp+4D3jUjn+8w9AMzuB5H48vfD2peLdSuvCuntp+jPKfs0LMTx3YA/dDHJC/wggVgYpaKoBMUYpaKAExRilooATFGKWigB"
    "MUYpaKAExRilooATFPptOHSgAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKAC"
    "iiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiig"
    "AooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooo"
    "oAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKAA0lKaTFABRRijFABRRijFABRRijFABRRijFABRRijFABR"
    "RijFAB14PIr6u/Zv+M//AAkVpF4N8QXJOq2yYsbiRubuJR9wnvIo/wC+lHqDn5RxU1pd3Gn3cN5aTyW9zA6yxSxtho3ByGB7EGhg"
    "fcfxj+FVn8UfDZt18uDWLQNJYXTdFbvGx/uNjn0OD25+H9S0280fULnTtQtpLW8tZGimhkGGjcdQa+1/gl8W7f4neHyl20cWvWKh"
    "b2BeBIOgmQf3W7j+E8dMVzX7RXwZ/wCEy09/FGhW4Ou2UX7+FBzfQqOnvIo6eo+X0qUB8madp13q9/b6fYW8l1d3MixQwxjLSOTg"
    "AV9v/Br4U2fwv8OCF/Ln1m8Cvf3S8gt2jQ/3F/U5Ppjkf2dPgx/wh9gnirXrfGuXkf8Ao8Mg5soWHcdpGHX0HHc11Hxr+LVt8MPD"
    "2LZo5tdvlZbG3bkJ2Mzj+6vp/EcD1wMDjv2j/jP/AMIzZy+DvD9zt1e6jxe3EZ5s4mH3Qe0jD/vlTnqRXyf04HAqe9vLnUbye8vJ"
    "5Li5uJGllmkbLSOTksT6k1BiqQBRRijFABRRijFABRRijFABRRijFABRRijFABRRijFABSikxSigAooooAKKKKACiiigAooooAKK"
    "KKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKAC"
    "iiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAdRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUU"
    "AFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFF"
    "FABRRRQAhpKWjFACUUuKMUAJRS4oxQAlFLilAyQAOScD3NADaK7PSPg18Qdct1ubHwjqrQuMq8qCEMPUbypNaH/DP3xP/wChQvP+"
    "/wBD/wDF0XA88or0P/hn74n/APQoXn/f6H/4uj/hn74n/wDQoXn/AH+h/wDi6LgeeUV6H/wz98T/APoULz/v9D/8XR/wz98T/wDo"
    "ULz/AL/Q/wDxdFwPPKK9D/4Z++J//QoXn/f6H/4uj/hn74n/APQoXn/f6H/4ui4HKeEvFeqeCfEFprujzeVd2rZAP3JVP3kcd1Yc"
    "H8+oFfdfw+8eaX8RfDVvrmlttD/JPbscvbSgfNG306g9wQa+P/8Ahn74n/8AQoXn/f6H/wCLrqPAPgf44/DbUpb7QPDVwonUJPbz"
    "vC8MwHTcvmDkc4IIIyfWkwPpnx/460v4d+GrnXdVYssfyQwKcPcyn7sa+57nsAT2r4U8X+LdU8ceIbvXdYm8y6uW+6v3IkH3Y0HZ"
    "VHA/E9Sa9T8f+Cfjj8StRhvNe8MzstupWC2geFIYQeu1fMPJ4ySSeBXLf8M/fE//AKFC8/7/AEP/AMXQgPPKK9D/AOGfvif/ANCh"
    "ef8Af6H/AOLo/wCGfvif/wBChef9/of/AIuncDzyivQ/+Gfvif8A9Chef9/of/i6P+Gfvif/ANChef8Af6H/AOLouB55RXof/DP3"
    "xP8A+hQvP+/0P/xdH/DP3xP/AOhQvP8Av9D/APF0XA88or0P/hn74n/9Chef9/of/i6oat8GfiFodu1zfeENVWFBlniQTBR6nYWN"
    "FwOLopxGCQRgg4I9DSYoASilxRigBKKXFGKAEpRRiigBaKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACii"
    "igAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAo"
    "oooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooA"
    "KKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooFLQAlFLRQAlFLRQAmD6E/QV"
    "9h/Az4Haf4K0u113XbSO58R3CCUeau4WAIyEQH+PH3m654GAOfmz4Q6TDrfxP8MWFyoeF79HdT0YIC+P/HRX3L4h1YaHoGp6uyeZ"
    "9itZbop/e2IWx+OKTAbrHiTRPD4RtZ1jTtO8z7n2u5SMt9Nxyay/+FmeBv8AocfD3/gfF/jXwfruu6j4o1a41jWLp7u+umLySuc9"
    "f4R6KOgA4AqjgegosB9/f8LM8Df9Dj4e/wDA+L/Gj/hZngb/AKHHw9/4Hxf418A4HoKMD0FFgPv7/hZngb/ocfD3/gfF/jR/wszw"
    "N/0OPh7/AMD4v8a+AcD0FGB6CiwH39/wszwN/wBDj4e/8D4v8aP+FmeBv+hx8Pf+B8X+NfAOB6CjA9BRYD7+/wCFmeBv+hx8Pf8A"
    "gfF/jR/wszwN/wBDj4e/8D4v8a+AcD0FGB6CiwH39/wszwN/0OPh7/wPi/xo/wCFmeBv+hx8Pf8AgfF/jXwDgegowPQUWA+/v+Fm"
    "eBv+hx8Pf+B8X+NH/CzPA3/Q4+Hv/A+L/GvgHA9BRgegosB9/f8ACzPA3/Q4+Hv/AAPi/wAaP+FmeBv+hx8Pf+B8X+NfAOB6CjA9"
    "BRYD7+/4WZ4G/wChx8Pf+B8X+NH/AAszwN/0OPh7/wAD4v8AGvgHA9BRgegosB9/f8LM8Df9Dj4e/wDA+L/GtTR/Euh+IN50bWdO"
    "1Hy+X+yXKSFfrtORX524HoKvaHrmo+GdVt9X0i6e0vrVg8UsZwcjsfVT0IPBFFgPrf44/A7T/HGl3Ot6JaR23iS3QyAxKFF+AMlH"
    "A/jx91uueDkHj45IIOCCD6EYIr9E/Desf2/4d0vWRH5X260hutg/hLoGx+BNfD/xj0mHRPil4nsbZQkK3zSIq9FDgSYH4saEBxlF"
    "LRTASilooASilpDQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUU"
    "UAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFLRQAlFLRQAlFLRQA"
    "lFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLR"
    "QAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQAlFLRQACjFKKKAExRilooATFGKWigDvfgMP+Lwe"
    "Fv8Ar7b/ANFPX2J8RP8Akn3ib/sE3X/opq+O/gN/yV/wv/19t/6KevsT4if8k+8S/wDYKuv/AEU1Jgfn6o+UfSjFC/dH0paYCYox"
    "S0UAJijFLRQAmKMUtFACYoxS0UAJijFLRQAmKMUtFACYoxS0UAJijFLRQAmKCOD9KWg9D9KAPv74a/8AJOfC/wD2CbX/ANFLXyD8"
    "fh/xeHxP/wBfKf8AomOvr74a/wDJOfDH/YJtf/RS18g/H3/ksPif/r4T/wBEx1K3A8+xRiloqgExRilooATFBpaDQA2ilooASilo"
    "oASilooASilooASilooASilooASilooASilooASilooASilooASilooASilooASilooASilooASilooASilooASilooASilooASi"
    "looASilooASilooASilooASilooASilooASilooASilooASilooASilooASilooASilooASilooAKKKKACiiigAooooAKKKKACii"
    "igAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAo"
    "oooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKAFWlxSLTqAExRilooATFGKWigDvPgOP+Lv8Ahf8A6+m/9FPX2H8RP+SfeJf+"
    "wVdf+imr49+A/wDyV/wv/wBfTf8Aop6+wviJ/wAk+8S/9gq6/wDRTUmB+fyj5R9KXFC/dH0paYCYoxS0UAJijFLRQAmKMUtFACYo"
    "xW14f8Kah4hctAoit1OGnk+6D6D1NdrafDHSYkH2m4urh+5DBB+QH9a5K2No0nyyep7OAyDG42PPSjaPd6L/ADPMMUYr028+GGmS"
    "ofsl1c279txDr+XB/WuI17w1qHh6ULdIGic4SaPlG9vY+xp0cbSrO0XqLH5FjMFHnqx93utV/wAD5mTijFLRXUeOJijFLRQAmKMU"
    "tFACYoI4P0paQ9D9KAPv34bf8k58Mf8AYJtf/RS18hfH3/ksPif/AK+E/wDRMdfX3w2/5Jz4Y/7BNr/6KWvkH4+/8lh8T/8AXwn/"
    "AKJjqUB5/ijFLRVAJijFLRQAmKRqdTWoASiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACii"
    "igAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAo"
    "oooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooA"
    "KKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAcnenU1O9OxQAUUYoxQAUUYoxQB3vwH/5K/4X"
    "/wCvpv8A0U9fYPxE/wCSfeJf+wVdf+imr4++A4/4u94X/wCvpv8A0U9fYPxE/wCSfeJf+wVdf+impMD4AX7o+lLQo+UfSjFMAoox"
    "RigAooxRigArS8PaO+u6tBZAlUY7pGH8KDqf6fjWbiu6+FkCm61Cc43LGiD6Ekn+QrnxVV06Uprc9PJ8JHF42nQns3r6LX9Dv7W2"
    "hsreO3t41jijXaiL0AqSiivkm76s/aYxUUox2QVBfWNvqVpJaXUYkhkGGB/mPep6KE2ndCnCM4uMldM8P1nTJNG1O4sZTuMTYVv7"
    "ynkH8qpV2XxPhVNYtZVADSW+G98McfzrjcV9dhqjqUozfU/E80wqwuLqUI7J6em6/AKKMUYrc4AooxRigApD0P0pcUEcH6UAffnw"
    "2/5J14Y/7BNr/wCilr5C+Pn/ACWDxP8A9fCf+iY6+vfht/yTrwx/2CbX/wBFLXyH8fB/xeDxP/18J/6JjqUB5/RRijFUAUUYoxQA"
    "U1+1OxTX7UANooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKK"
    "KACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAWiiigAooooAKKKKACiiigAo"
    "oooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooA"
    "KKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigByd6dSJ3p2KAEopcUYoASilxRigDvPgR/yV7wv/wBfTf8Aop6+wfiH/wAk"
    "+8S/9gq6/wDRTV8f/Aj/AJK94X/6+m/9FPX2B8Q/+Sf+Jf8AsFXX/opqTA+AF+6PpS0KPlH0pcUwEopcUYoASilxRigBK634bail"
    "rrUlrI2BdR7V/wB5eQPyzXJ4p8UrwSpLE5SRGDKw6qR0NZV6Sq03B9Tsy/FvCYmGIX2X+HX8D3iiuc8L+MbXXIUgndIL4DDRk4En"
    "uv8Ah2ro6+Sq0pU5cs1qftGExlLFUlVoyun/AFqFFFcv4r8aW+kQva2UiTXzDHy8rD7n39vzp0qMqsuWCFjMbRwlJ1a0rJfj5LzO"
    "R+IWopfeIWjjIK2qCHI/vdW/nj8K5mnMS7FmJZmOSSeSfWkxX1tGmqcFBdD8WxuKliq868t5O4lFLijFaHKJRS4oxQAlB6H6UuKC"
    "OD9KAPvr4bf8k68Mf9gq1/8ARS18h/Hv/ksHif8A6+E/9Ex19efDf/knXhj/ALBVt/6KWvkT49j/AIu/4m/6+E/9Ex1KA8/opcUY"
    "qgEopcUYoASmv2p+Ka/agBlFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUU"
    "UAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFF"
    "FFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFAB"
    "RRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQA+PvT6bF3p9ACUUtFACUUtFAHd/An/kr3hf/AK+m/wDRT19g"
    "fEP/AJJ/4l/7BV1/6KavkD4E/wDJXfDH/X03/op6+v8A4h/8k/8AEv8A2Crr/wBFNSYHwEv3R9KWhfuj6UtMBKKWigBKKWigBKKW"
    "igBK1rTxXrlkgSHUp9o4Ach8f99A1lUVMoRnpJXNaOIq0XzUpOL8m1+Rp3nijWr9Ck+pXBQ9VUhAf++cVl4paKIwjFWirBVr1Kz5"
    "qsnJ+bv+YlFLRVGQlFLRQAlFLRQAlIeh+lOpD0P0oA++fhv/AMk68Mf9gq2/9FLXyL8e/wDkr/ib/r4T/wBEx19dfDf/AJJ34Z/7"
    "BVt/6KWvkX49f8lf8Tf9fCf+iUqUBwFFLRVAJRS0UAJTJO1SUyXtQBHRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFF"
    "FABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABR"
    "RRQAUUUUAFFFFABRRRQAUU6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6i"
    "gBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFO"
    "ooAbRTqKAG0U6igB0XepMUyLvT6ADFGKKKADFGKKKAO7+BI/4u74Y/6+m/8ART19f/EL/kn/AIl/7BV1/wCimr5B+BX/ACV3wx/1"
    "9N/6Kevr74ggnwB4kAGT/ZV1/wCimpMD4EUfKPpS4pF+6PpS0wDFGKKKADFGKKKADFGKKKADFGKKKADFGKKKADFGKKKADFGKKKAD"
    "FGKKKADFIRwfpS0HoaAPvf4b/wDJO/DH/YKtv/RS18jfHof8Xf8AE3/Xwn/olK+uvhwCPh54ZBGD/ZVr/wCilr5G+PX/ACV7xN/1"
    "8J/6KSpW4HAYoxRRVAGKMUUUAGKjl7VJTJe1AEVFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOoo"
    "AbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTq"
    "KAG0U6igBtFOooAbRTqKAG0U6igBtFOooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKK"
    "KKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKAH"
    "xd6kxTIe9SUAJijFLRQAmKMUtFAGv4P19vCvirSNdVS/9n3cc7KOrKD8w/FSRX3xBNY67paTQtHd2F9BuUjlZYnX+RBr88K9a+D/"
    "AMer34eQrourwS6joO4mNUI860JOTszwynrtOOeQR0pNAW/Gf7MPizStVlPhiGLV9LdiYf36xzRL2Vw5AOOm4Hn0Fc9/wz38TP8A"
    "oWH/APAqD/4uvpzSvjf8O9XgWWLxXp9uSMmO8JgdfYhgP0zV/wD4Wt4B/wChz0D/AMDFpXA+VP8Ahnv4mf8AQsP/AOBUH/xdH/DP"
    "fxM/6Fh//AqD/wCLr6r/AOFreAf+hz0D/wADFo/4Wt4B/wChz0D/AMDFouB8qf8ADPfxM/6Fh/8AwKg/+Lo/4Z7+Jn/QsP8A+BUH"
    "/wAXX1X/AMLW8A/9DnoH/gYtH/C1vAP/AEOegf8AgYtFwPlT/hnv4mf9Cw//AIFQf/F0f8M9/Ez/AKFh/wDwKg/+Lr6r/wCFreAf"
    "+hz0D/wMWj/ha3gH/oc9A/8AAxaLgfKn/DPfxM/6Fh//AAKg/wDi6P8Ahnv4mf8AQsP/AOBUH/xdfVf/AAtbwD/0Oegf+Bi0f8LW"
    "8A/9DnoH/gYtFwPlT/hnv4mf9Cw//gVB/wDF0f8ADPfxM/6Fh/8AwKg/+Lr6r/4Wt4B/6HPQP/AxaP8Aha3gH/oc9A/8DFouB8qf"
    "8M9/Ez/oWH/8CoP/AIuj/hnv4mf9Cw//AIFQf/F19V/8LW8A/wDQ56B/4GLR/wALW8A/9DnoH/gYtFwPlT/hnv4mf9Cw/wD4FQf/"
    "ABdH/DPfxM/6Fh//AAKg/wDi6+q/+FreAf8Aoc9A/wDAxaP+FreAf+hz0D/wMWi4Hyp/wz38TP8AoWH/APAqD/4uj/hnv4mf9Cw/"
    "/gVB/wDF19V/8LW8A/8AQ56B/wCBi0f8LW8A/wDQ56B/4GLRcD5U/wCGe/iZ/wBCw/8A4FQf/F10Hg39mHxbquqRf8JLDFo+mKwM"
    "x89JJpV7qioSAT03E8e9fRf/AAtbwD/0Oegf+Bi1R1X43fDvSIGll8V6dcEDIjtGM7t7AKD+uKLgddJJY6HpbPI0dpYWMGWJOFhi"
    "Rf5BRXwT4z8QHxZ4t1fXipUX93JOinqqE4UfgoFehfGD493vxBgfRdHgm07Qt2ZBIR515g5G/HCqDztBOT1PavJKaQCYoxS0UwEx"
    "RilooATFRy9qlqObtQBHRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFAB"
    "RRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQ"
    "AUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUU"
    "UAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUASQ/wAVS1FD94j2qXFABRRijFABRRijFABRRijFABmijFGKACij"
    "FGKACijFGKACijFGKACijFGKACijFGKACijFGKACijFGKACijFGKACjJoxRigAooxRigAooxRigAooxRigAqKb+GpcVFN94D2oAj"
    "ooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAoooo"
    "AKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAWiiigAooooAKKKKACiiigAooooAKKKKACii"
    "igAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAo"
    "oooAKKKKACiiigAooooAKKKKACiiigB0Zw4qeq1WUIZQaACilxRigBKKXFGKAEopcUYoASilxRigBKKXFGKAEopcUYoASilxRigB"
    "KKXFGKAEopcUYoASilxRigBKKXFGKAEopcUYoASilxRigBKKXFGKAEopcUYoASilxRigBKgkOXNTuQqk1WoAKKKKACiiigAooooA"
    "KKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKK"
    "ACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACii"
    "igAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAo"
    "oooAKKKKACiiigAp8T7Tg9DTKKALdFRwybhtJ5/nUtACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUU"
    "tFACUUtFACUUtFACUUtFACUUtFACUUtRTSbRtB5/lQBHK+44HQUyiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACi"
    "iigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigA"
    "ooooAKKKKACiiigAooooAKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBK"
    "KWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWig"
    "BKKWigBKKWigBOlTxzZ4bj3qGigC3ijFV0lZOOo9KmWZW6nB96AHYoxS9aKAExRilooATFGKWigBMUYpaKAExRilooATFGKWigBM"
    "UYpaKAExRilooATFGKWigBMUYpaKAExRilooATFGKWjpQAmKMU1plXocn2qF5WfjoPSgB8k2OF596g60tFACUUtFACUUtFACUUtF"
    "ACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUU"
    "tFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFACUUtFABRRRQAUUUUAFFFFABRRRQAUUU"
    "UAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFF"
    "FFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAoJHQkU4SuP4jTKKAH+c/wDe/Sjzn/vfpTKKAH+c/wDe"
    "/Sjzn/vfpTKKAH+c/wDe/Sjzn/vfpTKKAH+c/wDe/Sjzn/vfpTKKAH+c/wDe/Sjzn/vfpTKKAH+c/wDe/Sjzn/vfpTKKAH+c/wDe"
    "/Sjzn/vfpTKKAH+c/wDe/Sjzn/vfpTKKAH+c/wDe/Sjzn/vfpTKKAH+c/wDe/Sjzn/vfpTKKAHmVz/EaaST1JNJRQAUUUUAFFFFA"
    "BRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRR"
    "QAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUU"
    "UUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAF"
    "FFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFA"
    "BRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRR"
    "QAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQA6i"
    "iigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigA"
    "ooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiuo+Hnw81X4l61No+kXFlBcQ"
    "2zXTNduyoVDKpAKqxzlx29aAOXor2v8A4ZM8cf8AQV8N/wDgRN/8ao/4ZM8cf9BXw3/4ETf/ABqi4HilFe1/8MmeOP8AoK+G/wDw"
    "Im/+NVxkfwi1qT4jS+AG1DSY9WjUESvLIIHPlCXarbN2dp7qOhouBw9Feg/EP4IeJfhrpMGq6tcaZc200wt82ckjlGKkjduRcA7T"
    "Xn1ABRU1lZzaheQWdshknuJFijQdWZjgD8zXqXiT9mzxX4V0G+1vUdW8PC1sojNIEnmLNjoqgxAZJwBkjk0AeT0UUUAFFery/s2+"
    "LovDD+I21HQjaJZG/KCaXzPLEe/GPLxux74z3ryigAoor034IfCO2+Kd/qR1DUJrOy05Y96wAebIz7sAEggAbDk4PagDzKiu5+MP"
    "w3T4Y+K00mC+a8tri3W6hdwBIqlmXa2OM5U8jrW3of7OPizX/DNr4itdR0NLS5t/tKJLNKJAuM4IEZGfxoA8rooooAKKKKACiiig"
    "AooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooo"
    "oAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKK"
    "KKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKAC"
    "iiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACuh8D+O9Z+HurS6robwJcywNbMZow42FlY8eu"
    "UFc9RQB6z/w098RP+fnTf/AQf419P+MddvdF+H2qa5aMgvLbTnuYyy5XeEyMj0zXwPX3R8R/+SQ67/2B5P8A0XSYHzh/w098RP8A"
    "n503/wABB/jXGzfEPWbzx9B43u3jbU47iGdvLXYreWFXbj0Krg/U1zFFMD7p+Iei2/xI+GF/BZYnF7ZreWTAcs4Akjx9cAfQmvha"
    "vsD9mTxZ/b/w9GlzSbrnRpTbkE8mJvmjP/oSj/cr52+NHhX/AIRD4j6xYRx7LaaX7Xb4HHlyfNgewJZf+A0kBtfs4eFv+Ej+Jlpc"
    "yputtJRr18jjeOIx9dzBv+AmvVv2r/Ff9n+GNP8ADcMmJdSm86YA/wDLKPBAP1cqf+AGrX7Kvhb+yvBV3r0qYm1a4whI/wCWMWVH"
    "/jxk/IV4h8efFf8AwlnxL1SWOTfa2BFhBzkbY8hiPq5c/QijqB57RRRTA+6L3/ki8/8A2Ljf+ktfC9fdF7/yRef/ALFxv/SWvhek"
    "gCu5+FFj8QrjVbu5+HpmF5BGPtGyaJF2E8bllIVuR6HFcNX0D+yF/wAhrxH/ANe0P/oTU2B5N8SLHxhZeJ5P+E4Mx1iaNZWMsySH"
    "YchcbCVA4PA6elfXXw0/5I1ov/YJH/oBr59/an/5Ken/AGDof/Qnr6J+E0K3Pwn8OwPkLJpqIcdcEYqWB8deFfhx4t8ao8mgaHdX"
    "sSHaZvljjz6b3IXPtmk8UfDnxZ4MRZNe0K7soWO0TEB4s+m9SVz7Zr2fX/2krbwVef8ACNeC/D9k+k6WfsqTTO2JdpwSoXHGc/MS"
    "SevevVvhx8QNH+MvhS6M+nxoyn7Nf2ExEi/MOD05VhnGQOQfTNO4Hw/Xbap8FvHujaJLrl9oPk6dDEJ3m+1wNhDjnaHJ7jtVb4q+"
    "Cx4B8c6lokRZrVGEtszHJMTjKgnuRnaT6ivtC7s9MvvA6w60VGmCyjkuixwvlooZt3thefbNFwPjTQvg7488S6cupaZ4cuZLR13p"
    "LLJHCHX1XzGXI9xXG19I6z+1tax3MttpHhZprFcoks915TOuMZ2BCF/M1l/swfDOy1ya58X6vbpcQ2UwgsopBlTKAGaQjvtBXHuS"
    "eoFAHmuh/Bvx94itUutO8MXrQONyPMUgDj1HmFcj3FZ3ib4eeK/ByiTXdCvLKInAmZQ0WfTeuVz7Zr334m/tNz+GvEV1ofhrTLO7"
    "axkMM91dlijSA4ZVVSDwcjJPJHTHJ6f4SfF6x+MNnqGi6zpVtDfRQ7prb/WQ3MJOCQG6YJAIOeo59C4HxzRXcfGXwJH8PfHV3pdr"
    "u+wTKt1abjkiJs/LnvtYMv0Arh6YBRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUU"
    "UUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAF"
    "FFFABRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UA"
    "JRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0"
    "UAJRS0UAJX3R8R/+SQ67/wBgeT/0XXwxX3P8Rv8AkkOu/wDYHk/9F0mB8L0UtFMD1j9mjxZ/wj3xFj0+aTba6xEbVsngSj5oz9cg"
    "qP8Afrvf2svCkl2vh/X7WEvMZDpsm0csW+aMfmJPzr5xsL2fTb63vrWQx3FtKs0TjqrqQQfzFfd9n/ZfxK8J6NqcqBoJmtdSjUc7"
    "JEZX2/gQVP40mBma3dw/CX4RSNEyh9J05YIT2ecgIp/Fzk/jXw47s7F3YszHJJOSTX0r+1p4r8q00fwrDJ80rG+uAD/CMrGPoTvP"
    "/ARXzVQgEopaKYH3Pe/8kXn/AOxcb/0lr4Xr750nTE1v4cWelySNEl7o6WzOoyVDwBSR9M15N/wyLon/AEM2o/8AfhKlMD5fr6B/"
    "ZC/5DXiP/r2h/wDQmrQ8Qfsr6Po2g6lqcfiO/keztZbhUaFAGKIWwfyqh+yH/wAhnxH/ANe0P/oTU2Bzv7U//JT0/wCwdD/6E9fQ"
    "3wqWV/hHoCwHbK2mKEPo204/Wvnr9qb/AJKcn/YOh/8AQnr6F+Fd0lj8I9AupAzJBpiyMF6kBSePypAfDTo0bsjqVZTgqRgg+lfQ"
    "v7IUVx/aPiWYA/ZxDbqxxwX3OR+m7863r/4GeCfi1L/wl/hrXp7KHUWM08USLIokPLDaSCjZzkEnnpXoOi6P4R+BngyVWuxa2UbG"
    "We4uGBluZMdgOpwAAoH9TTbA8A/aueJ/iVaLGRuTSohJj+95kp/kRXvnxBYr8GNYIJB/sVhx/wBc6+P/AIgeL5/Hfi/UdfmQxi6k"
    "/dRE58uNQFRfrgDPvmvsD4hf8kY1j/sDH/0WKGB8O19k/sztC3wnsRHjetzcCTH97eT/ACK18b17R+zr8WrLwTeXPh/XZxBpV/IJ"
    "Yrhvu282Ap3eisAoJ7bR2JIGB3us/FH4KWOr31pqPg21a9guJIrhm0SBiZFYhiSepyDzS6V8dfg3oNybrSfDp064KlDNaaTDE5U4"
    "JGVIOOBx7Vq+Pv2efDvxE1JvEOl6u2mXF4BJLJBGs8E5x98AEcnuQcHr1ySvhf4F+BPhrpt5qHia5s9WDptkuNTiRYYl6/IhJwxx"
    "1yT2GOcoDxL49/ETQviPrmmX+hi6C21qYZTcRhDneSMcn1NeX11HxH1Tw3q/iy6n8J6WmnaQgEcKLkebjrIQSduT0HoBxnNcxVAJ"
    "RS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0U"
    "AJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAJRS0UAFFF"
    "FABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABR"
    "RRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABW7c+PPFt5ZyWVz4p12e1k"
    "QxvBJfytG6YxtKlsEY7VhUUAFFFFABW3p3jfxVpFnHZab4m1uytYs7ILe+ljjTJJOFVgBkkn8axKKALmqaxqWuXX2vVdQvNQudoX"
    "zrqZpXwOg3MScVToooAKKKKAOhh+InjO3hSGHxd4hiijUIiJqMwVVAwAAG4Ap3/CyvHH/Q5eJP8AwZzf/FVzlFAHQT/EPxldQSQT"
    "+LfEE0MqlHjk1GZldSMEEFsEEdqz9I8Raz4eeR9G1fUNNeUASNZ3DwlwOgO0jNZ9FAFzVdZ1PXbr7Xq2o3moXO0J511M0r7R0G5i"
    "Tjk8Vft/HPiu0sVsLfxPrkNmieWtvHfSrGqdNoUNgD2rEooAu6ZreqaJKZtL1K9sJG6vaztEx/FSKTU9Z1PWphNqmo3l/KBgPczN"
    "Kw/Fiap0UAFblx478WXdk9jc+KNcmtJE8t7eS/laNkxjaVLYI9qw6KACiiigDT0vxPruhqU0rWtT09SckWt08QJ/4CRUWqa7q2tu"
    "smq6pfag6/da6naUj6Fiao0UAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQA"
    "UUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUU"
    "AFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFF"
    "FABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABR"
    "RRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQA"
    "UUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUU"
    "AFFFFABRRRQAUUUUAFFFFABRRRQAUUUUALRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRR"
    "RQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAU"
    "UUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUA"
    "FFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFF"
    "ABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRR"
    "RQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAU"
    "UUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUA"
    "FFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFF"
    "ABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUU6igBtFOooAb"
    "RTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKA"
    "G0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6i"
    "gBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFO"
    "ooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbR"
    "TqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAbRTqKAG0U6igBtFOooAKKKKACi"
    "iigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigA"
    "ooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAoooo"
    "AKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKK"
    "KACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACi"
    "iigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigA"
    "ooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAoooo"
    "AKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKK"
    "KACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACi"
    "iigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKAFooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooA"
    "KKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKK"
    "ACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACii"
    "igAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAo"
    "oooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooA"
    "KKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKK"
    "ACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACii"
    "igAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAo"
    "oooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooA"
    "KKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWi"
    "gBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKK"
    "WigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigB"
    "KKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWi"
    "gBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigBKKWigAooooAKKKKACiiigAoooo"
    "AKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKK"
    "KACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACi"
    "iigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigA"
    "ooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAoooo"
    "AKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKK"
    "KACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACi"
    "iigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigA"
    "ooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAoooo"
    "AKKKKACiiigAooooAKKKKACiiigAooooA//Z"
)


def idle_clip():
    """Morceau d'une seconde « écran TV Libre », fabriqué une fois (même format que les logos de chaîne)"""
    p = os.path.join(LOGO_DIR, "tvlibre-ecran.ts")
    if os.path.exists(p):
        return p
    import base64
    os.makedirs(LOGO_DIR, exist_ok=True)
    img, tmp = p + ".jpg", p + ".tmp.ts"
    with open(img, "wb") as f:
        f.write(base64.b64decode(IDLE_JPEG_B64))
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-loop", "1", "-framerate", "25",
                    "-i", img, "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "1", "-vf", "format=yuv420p",
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-c:a", "aac", "-b:a", "64k", "-shortest",
                    "-f", "mpegts", tmp], capture_output=True, timeout=60)
    if os.path.exists(tmp) and os.path.getsize(tmp) > 1000:
        os.replace(tmp, p)
    return p if os.path.exists(p) else None


class IdleSession:
    """Écran TV Libre entre deux lectures (flèche vers le bas dans l'app) : direct sans fin du même morceau,
    l'Apple TV reste dans son lecteur au lieu de revenir à l'accueil. Arrêt de lui-même au bout de 10 min."""
    SHOW = 8
    MAX_AGE = 600

    def __init__(self, sid):
        self.t0 = time.time()
        self.clip = idle_clip()
        if not self.clip:
            raise IOError("écran TV Libre impossible à fabriquer")
        with open(self.clip, "rb") as f:
            self.data = f.read()

    def get(self, name):
        if name == "idle.m3u8":
            age = time.time() - self.t0
            last = int(min(age, self.MAX_AGE)) + self.SHOW
            first = last - self.SHOW
            # Chaque morceau repart à zéro : rupture devant chacun, et le compteur des ruptures suit celui des morceaux
            out = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:1",
                   "#EXT-X-MEDIA-SEQUENCE:%d" % first, "#EXT-X-DISCONTINUITY-SEQUENCE:%d" % first]
            for i in range(first, last):
                out += ["#EXT-X-DISCONTINUITY", "#EXTINF:1.000,", "e%d.ts" % i]
            if age > self.MAX_AGE:
                out.append("#EXT-X-ENDLIST")          # l'Apple TV termine et revient à l'accueil
            return ("\n".join(out) + "\n").encode(), "application/vnd.apple.mpegurl"
        if re.fullmatch(r"e\d+\.ts", name):
            return self.data, "video/mp2t"
        raise KeyError(name)

    def close(self):
        pass


class TVSession:
    """Direct à adresse fixe : l'Apple TV lit toujours tv.m3u8 ; au changement de chaîne, le Raspberry
    coupe la connexion, glisse le logo de la nouvelle chaîne, puis enchaîne ses morceaux (marque de rupture)."""
    WINDOW = 10

    def __init__(self, sid, url, logo=None):
        self.sid = sid
        self.dir = os.path.join(RUN, sid)
        os.makedirs(self.dir, exist_ok=True)
        self.lock = threading.Lock()
        self.entries = []            # (nom, durée, rupture avant)
        self.media_seq = 0
        self.disc_seq = 0
        self.gen = 0
        self.proc = None
        self.src = None
        self.seen = set()
        self.stopped = False
        self.files = {}              # nom servi → chemin
        self.last_add = time.time()
        self.live_gen = 0            # dernière chaîne qui a envoyé des images
        self.fillers = 0
        self.switch(url, logo)
        threading.Thread(target=self._watch, daemon=True).start()

    def _append(self, name, dur, path, disc):
        zlog("  + morceau", name, "%.2fs" % dur, "RUPTURE" if disc else "")
        with self.lock:
            self.files[name] = path
            self.entries.append((name, dur, disc))
            self.last_add = time.time()
            while len(self.entries) > self.WINDOW:
                old = self.entries.pop(0)
                self.media_seq += 1
                if old[2]:
                    self.disc_seq += 1
                self.files.pop(old[0], None)

    def switch(self, url, logo=None, filler=True):
        """Change de chaîne sans changer d'adresse"""
        zlog("ZAP demandé par l'app →" if filler else "relance de la chaîne (ffmpeg arrêté) →", chan(url, logo if filler else self.logo))
        with self.lock:
            self.gen += 1
            gen = self.gen
            old = self.proc
            self.proc = None
        if old and old.poll() is None:
            old.terminate()
            try:
                old.wait(3)
            except Exception:
                old.kill()
        if filler:
            self.logo = logo
            self.switched_at = time.time()
            self.fails, self.retry_at = 0, 0
        clip = LOGOS.get(self.logo) if filler else None
        if clip:
            self._append("logo_%d.ts" % gen, 1.0, clip, True)
            # L'Apple TV ne démarre un direct qu'avec ~3 durées cibles (6 s) d'avance dans la liste : avec un seul
            # logo, elle attendait plusieurs secondes en gardant l'ancienne chaîne à l'écran. 6 logos d'emblée :
            # elle a de quoi démarrer tout de suite.
            for _ in range(5):
                self.fillers += 1
                self._append("fill_%d.ts" % self.fillers, 1.0, clip, True)
        src = os.path.join(self.dir, "src%d" % gen)
        os.makedirs(src, exist_ok=True)
        # Son égalisé flux par flux (éteint par défaut, voir Loudness) ; trop chaud ou échecs : copie simple
        key = LOUDNESS.key(url)
        gain, measure = LOUDNESS.plan(key)
        if is_hot() or getattr(self, "fails", 0) >= 2:
            gain, measure = None, False
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "info" if measure else "warning",
               "-user_agent", UA, "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_on_network_error", "1",
               "-reconnect_delay_max", "4", "-rw_timeout", "15000000",
               "-fflags", "+genpts+discardcorrupt", "-i", url,
               "-map", "0:v:0?", "-map", "0:a?", "-c", "copy"]
        if gain is not None:
            # aresample=async : le son réencodé reste calé sur l'horloge de l'image (pas de décalage qui se creuse)
            cmd += ["-c:a:0", "aac", "-b:a:0", "160k", "-ar:a:0", "48000",
                    "-filter:a:0", "aresample=async=1000,volume=%.1fdB" % gain]
            zlog("  son du flux", key, "corrigé de %+.1f dB" % gain)
        cmd += ["-sn", "-dn", "-f", "hls", "-hls_time", "2", "-hls_list_size", "6",
                "-hls_flags", "delete_segments+independent_segments+omit_endlist+temp_file",
                "-hls_segment_filename", os.path.join(src, "seg_%06d.ts"), os.path.join(src, "live.m3u8")]
        if measure:
            # Mesure à côté, sur une copie du son décodée et jetée : le flux envoyé n'est pas touché
            cmd += ["-map", "0:a:0?", "-t", "75", "-af", "ebur128=framelog=info", "-f", "null", "-"]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE if measure else subprocess.DEVNULL)
        if measure:
            threading.Thread(target=LOUDNESS.listen, args=(proc, key), daemon=True).start()
        with self.lock:
            self.proc, self.src, self.url, self.first = proc, (gen, src), url, True
        # Anciennes sources : effacées quand plus aucun de leurs morceaux n'est dans la liste
        threading.Thread(target=self._cleanup, args=(gen,), daemon=True).start()

    def _cleanup(self, gen):
        time.sleep(40)
        for d in os.listdir(self.dir):
            if d.startswith("src") and d[3:].isdigit() and int(d[3:]) < gen - 1:
                shutil.rmtree(os.path.join(self.dir, d), ignore_errors=True)

    def _watch(self):
        """Ajoute à la liste les nouveaux morceaux de la chaîne en cours ; relance ffmpeg s'il s'arrête"""
        while not self.stopped:
            time.sleep(0.3)
            with self.lock:
                src, proc, first = self.src, self.proc, self.first
            if not src:
                continue
            gen, d = src
            pl = os.path.join(d, "live.m3u8")
            try:
                lines = open(pl).read().splitlines()
            except OSError:
                lines = []
            dur = None
            for ln in lines:
                if ln.startswith("#EXTINF:"):
                    dur = float(ln[8:].split(",")[0])
                elif ln and not ln.startswith("#") and dur is not None:
                    name = "c%d_%s" % (gen, ln)
                    if name not in self.seen and gen == self.gen:
                        self.seen.add(name)
                        self._append(name, dur, os.path.join(d, ln), first)
                        self.seg_len = max(dur or 2.0, 0.7 * getattr(self, "seg_len", 2.0))
                        first = False
                        with self.lock:
                            self.first = False
                            self.live_gen = gen
                    dur = None
            # Source muette (chaîne qui démarre, coupure du serveur) : le logo comble le trou.
            # Sans ça la liste cesse d'avancer et l'Apple TV finit par abandonner la lecture.
            with self.lock:
                filling = bool(self.entries) and self.entries[-1][0].startswith(("logo_", "fill_"))
            # Déclenché seulement après un vrai silence : 3 fois la durée des morceaux de la chaîne (au moins 8 s ;
            # certaines chaînes envoient des morceaux de 5 à 6 s, un seuil fixe intercalait des logos en pleine
            # lecture et décalait tout), puis un logo par seconde tant que la chaîne se tait
            limit = 0.95 if filling else max(8.0, 3 * getattr(self, "seg_len", 2.0))
            if time.time() - self.last_add > limit and not self.stopped:
                clip = LOGOS.get(self.logo)
                if clip:
                    self.fillers += 1
                    self._append("fill_%d.ts" % self.fillers, 1.0, clip, True)
                    with self.lock:
                        self.first = True       # la reprise de la chaîne sera précédée d'une rupture
            if proc and proc.poll() is not None and gen == self.gen and not self.stopped:
                now = time.time()
                if not getattr(self, "retry_at", 0):
                    self.fails = getattr(self, "fails", 0) + 1 if self.live_gen != self.gen else 1
                    self.retry_at = now + (1 if self.fails < 5 else 5)    # chaîne muette : on insiste moins souvent
                elif now >= self.retry_at:
                    self.retry_at = 0
                    STATS.retries += 1
                    log("direct continu : relance de la chaîne")
                    self.switch(self.url, filler=False)

    def ready(self):
        with self.lock:
            return any(not e[0].startswith(("logo_", "fill_")) for e in self.entries)

    def state(self):
        """La chaîne demandée envoie-t-elle des images ? (sinon l'app essaie un autre flux)"""
        with self.lock:
            live = self.live_gen == self.gen
            last_real = next((e for e in reversed(self.entries) if not e[0].startswith(("logo_", "fill_"))), None)
        return {"live": live, "since_switch": round(time.time() - self.switched_at, 1),
                "silent": round(time.time() - self.last_add, 1), "real_tail": last_real is not None}

    def get(self, name):
        if name == "tv.m3u8":
            with self.lock:
                target = max([2] + [math.ceil(e[1]) for e in self.entries])
                out = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:%d" % target,
                       "#EXT-X-MEDIA-SEQUENCE:%d" % self.media_seq, "#EXT-X-DISCONTINUITY-SEQUENCE:%d" % self.disc_seq]
                for i, (n, du, disc) in enumerate(self.entries):
                    # Marque de rupture écrite aussi devant le premier morceau : elle ne sort de la liste qu'avec
                    # lui, en même temps que le compteur avance (sinon l'Apple TV recalait les ruptures d'un cran
                    # et mélangeait les horloges des chaînes : image et son décalés après quelques zappings)
                    if disc:
                        out.append("#EXT-X-DISCONTINUITY")
                    out += ["#EXTINF:%.3f," % du, n]
                sig = (self.media_seq, len(self.entries))
            if sig != getattr(self, "_last_sig", None):
                self._last_sig = sig
                zlog("  liste lue par l'Apple TV : seq", sig[0], "ruptures", self.disc_seq, "→", self.entries[-1][0] if self.entries else "vide")
            return ("\n".join(out) + "\n").encode(), "application/vnd.apple.mpegurl"
        with self.lock:
            p = self.files.get(name)
        if not p or not os.path.exists(p):
            zlog("  Apple TV demande", name, "INTROUVABLE")
            raise KeyError(name)
        zlog("  Apple TV lit", name)
        with open(p, "rb") as fh:
            return fh.read(), "video/mp2t"

    def close(self):
        self.stopped = True
        with self.lock:
            proc = self.proc
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(3)
            except Exception:
                proc.kill()
        shutil.rmtree(self.dir, ignore_errors=True)


class TranscodeSession:
    """Film dont le son n'est pas lisible par Apple (DTS, TrueHD…) : l'image est copiée telle quelle,
    seul le son est converti en Dolby Digital (AC3) par ffmpeg. Démarre à la position de reprise."""

    def __init__(self, sid, url, start=0.0, gain=-5.0):
        self.sid, self.url = sid, url
        self.dir = os.path.join(RUN, sid)
        os.makedirs(self.dir, exist_ok=True)
        f = RemoteFile(url)
        try:
            ix = open_mkv(f)
        finally:
            f.close()
        self.duration = ix["duration"]
        audios = [t for t in ix["tracks"] if t.type == 2]
        self.pick = next((i for i, t in enumerate(audios) if is_fr(t.lang)), 0)
        video = next((t for t in ix["tracks"] if t.type == 1), None)
        self.hevc = video is not None and "HEVC" in video.codec
        # Le son converti sortait plus fort que les autres films (AC3 sans réglage de niveau) : baissé de 5 dB par défaut
        self.gain = max(-20.0, min(10.0, gain))
        self.offset = max(0.0, min(start, max(0.0, self.duration - 30))) if start > 0 else 0.0
        self.closed = False
        self.restarts = 0
        self.gave_up = False
        log("film : son converti en AC3", "(reprise à %d s)" % self.offset if self.offset else "", "gain %+.0f dB" % self.gain)
        self.proc = self._launch(self.offset, 0.0)
        threading.Thread(target=self._watch, daemon=True).start()

    def _launch(self, at, ts_offset):
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning", "-user_agent", UA,
               "-reconnect", "1", "-reconnect_on_network_error", "1", "-reconnect_delay_max", "4"]
        if at > 0:
            # Image copiée : elle repart de l'image clé précédente ; le son doit repartir du même point,
            # sinon il est décalé de plusieurs secondes
            cmd += ["-ss", "%.3f" % at, "-noaccurate_seek"]
        cmd += ["-i", self.url, "-map", "0:v:0", "-map", "0:a:%d" % self.pick, "-c:v", "copy"]
        if self.hevc:
            cmd += ["-tag:v", "hvc1"]
        if abs(self.gain) > 0.1:
            cmd += ["-af", "volume=%.1fdB" % self.gain]
        cmd += ["-c:a", "ac3", "-b:a", "448k", "-sn", "-dn"]
        flags = "independent_segments+temp_file"
        if ts_offset <= 0:
            cmd += ["-avoid_negative_ts", "make_zero"]      # (incompatible avec le décalage de la reprise)
        if ts_offset > 0:
            # Reprise après un arrêt de ffmpeg : la liste continue, les horodatages aussi
            cmd += ["-output_ts_offset", "%.3f" % ts_offset]
            flags += "+append_list"
        cmd += ["-f", "hls", "-hls_time", "4", "-hls_playlist_type", "event", "-hls_segment_type", "fmp4",
                "-hls_flags", flags, "-hls_fmp4_init_filename", "init.mp4",
                "-hls_segment_filename", os.path.join(self.dir, "seg_%05d.m4s"), os.path.join(self.dir, "vod.m3u8")]
        return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def covered(self):
        """Durée déjà produite (somme des morceaux de la liste)"""
        try:
            text = open(os.path.join(self.dir, "vod.m3u8")).read()
        except OSError:
            return 0.0, False
        total = sum(float(x) for x in re.findall(r"#EXTINF:([\d.]+)", text))
        return total, "#EXT-X-ENDLIST" in text

    def _watch(self):
        """ffmpeg arrêté avant la fin du film (coupure longue du serveur) : relancé là où il s'était arrêté"""
        while not self.closed:
            time.sleep(2)
            if self.proc.poll() is None or self.closed:
                continue
            done, ended = self.covered()
            if self.offset + done >= self.duration - 30:
                return
            if self.restarts >= 8:
                log("film converti : abandon après 8 relances")
                self.gave_up = True
                return
            self.restarts += 1
            self.gave_up = False
            STATS.retries += 1
            log("film converti : ffmpeg arrêté à %d s, relance n°%d" % (self.offset + done, self.restarts))
            time.sleep(min(10, 2 * self.restarts))
            if not self.closed:
                self.proc = self._launch(self.offset + done, done)

    def ready(self):
        p = os.path.join(self.dir, "vod.m3u8")
        return os.path.exists(p) and "#EXTINF" in open(p).read()

    def get(self, name):
        if not re.fullmatch(r"vod\.m3u8|init\.mp4|seg_\d+\.m4s", name):
            raise KeyError(name)
        p = os.path.join(self.dir, name)
        if not os.path.exists(p):
            raise KeyError(name)
        with open(p, "rb") as fh:
            data = fh.read()
        if name.endswith(".m3u8"):
            # ffmpeg arrêté par une coupure écrit quand même « fin » : le lecteur s'arrêterait là
            if b"#EXT-X-ENDLIST" in data and not self.gave_up:
                done, _ = self.covered()
                if self.offset + done < self.duration - 30:
                    data = data.replace(b"#EXT-X-ENDLIST\n", b"").replace(b"#EXT-X-ENDLIST", b"")
            return data, "application/vnd.apple.mpegurl"
        return data, "video/mp4"

    def close(self):
        self.closed = True
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(3)
            except Exception:
                self.proc.kill()
        shutil.rmtree(self.dir, ignore_errors=True)


# ---------------------------------------------------------------- sessions (une seule active)

class Sessions:
    last_activity = 0.0                  # dernière session fermée (ou ouverte)

    def __init__(self):
        self.lock = threading.Lock()
        self.items = {}          # id → (session, dernier accès)

    def open(self, kind, factory):
        sid = uuid.uuid4().hex[:10]
        self.close_all()                       # le compte n'autorise qu'une connexion
        s = factory(sid)
        with self.lock:
            self.items[sid] = [s, time.time(), kind]
        return sid, s

    def get(self, sid):
        with self.lock:
            it = self.items.get(sid)
            if it:
                it[1] = time.time()
                Sessions.last_activity = it[1]
                return it[0]
        return None

    def close(self, sid):
        with self.lock:
            it = self.items.pop(sid, None)
        if it:
            it[0].close()

    def close_all(self):
        with self.lock:
            items, self.items = list(self.items.values()), {}
        for it in items:
            it[0].close()

    def reap(self):
        while True:
            time.sleep(10)
            now = time.time()
            with self.lock:
                old = [k for k, v in self.items.items() if now - v[1] > IDLE_STOP.get(v[2], IDLE_STOP_VOD)]
            for k in old:
                log("session inactive fermée", k)
                self.close(k)

    remote_busy_until = 0.0

    def busy_upstream(self):
        """Une lecture utilise la connexion du compte (les enregistrements relus depuis la clé ne comptent pas),
        ici ou sur l'iPhone hors de la maison (signalé par /busy)"""
        if time.time() < self.remote_busy_until:
            return True
        with self.lock:
            return any(v[2] not in ("local", "idle") for v in self.items.values())

    def describe(self):
        with self.lock:
            return [{"id": k, "kind": v[2], "idle_s": int(time.time() - v[1])} for k, v in self.items.items()]


SESSIONS = Sessions()


# ---------------------------------------------------------------- garde : VPN et serveur

class Guard:
    def __init__(self):
        self.upstream_host = None
        self.upstream_ok = None
        self.last_check = 0
        self.vpn = {}

    def loop(self):
        fails = 0
        while True:
            try:
                self.vpn = vpn_status()
                if not self.vpn.get("connected") and shutil.which("nordvpn"):
                    log("VPN déconnecté : reconnexion")
                    sh(["nordvpn", "connect", vpn_country()], timeout=60)
                if self.upstream_host:
                    ok = self.reach(self.upstream_host)
                    self.upstream_ok = ok
                    fails = 0 if ok else fails + 1
                    if fails >= 3 and shutil.which("nordvpn"):
                        log("serveur injoignable 3 fois : autre serveur VPN")
                        sh(["nordvpn", "connect", vpn_country()], timeout=60)
                        fails = 0
                self.last_check = time.time()
            except Exception as e:
                log("garde :", e)
            time.sleep(60)

    @staticmethod
    def reach(host):
        h, _, p = host.partition(":")
        try:
            with socket.create_connection((h, int(p or 80)), timeout=8):
                return True
        except Exception:
            return False


GUARD = Guard()

VPN_MTU = 1280   # la ligne ne laisse pas passer les gros paquets du tunnel à 1420 : le HTTPS se bloquait


def mtu_keeper():
    """Remet la taille de paquet du tunnel à chaque (re)connexion du VPN"""
    path = "/sys/class/net/nordlynx/mtu"
    while True:
        try:
            if os.path.exists(path) and int(open(path).read().strip()) > VPN_MTU:
                sh(["ip", "link", "set", "nordlynx", "mtu", str(VPN_MTU)], timeout=10)
                log("taille de paquet du VPN ramenée à", VPN_MTU)
        except Exception as e:
            log("mtu :", e)
        time.sleep(3)


# ---------------------------------------------------------------- clé USB : enregistrements

MOUNT = "/mnt/tvlibre"
LABEL = "TVLIBRE"


class Storage:
    """Clé USB : formatée une fois (ext4, nom TVLIBRE) puis montée ; sans clé, le relais fonctionne comme avant"""

    def __init__(self):
        self.ok = False
        self.device = None
        self.error = None
        self.formatted = set()

    def usb_part(self):
        try:
            data = json.loads(sh(["lsblk", "-J", "-o", "NAME,TRAN,TYPE,FSTYPE,LABEL,MOUNTPOINT,SIZE"], timeout=10) or "{}")
        except Exception:
            return None
        for d in data.get("blockdevices", []):
            if d.get("tran") != "usb" or d.get("type") != "disk":
                continue
            parts = [c for c in d.get("children", []) if c.get("type") == "part"]
            return parts[0] if parts else d
        return None

    def check(self):
        p = self.usb_part()
        if p is None:
            if self.ok:
                log("clé USB retirée")
            if os.path.ismount(MOUNT):
                sh(["umount", "-l", MOUNT], timeout=30)
            self.ok, self.device, self.error = False, None, None
            self.formatted.clear()          # nouvelle clé : on pourra la formater
            return
        dev = "/dev/" + p["name"]
        disk = re.sub(r"\d+$", "", p["name"])
        try:
            try:
                ro = open("/sys/block/%s/ro" % disk).read().strip() == "1"
            except OSError:
                ro = False
            if ro:
                raise IOError("clé protégée en écriture (verrou sur la clé, ou clé usée) : branche une autre clé")
            if p.get("fstype") != "ext4" or p.get("label") != LABEL:
                if dev in self.formatted:
                    raise IOError("formatage déjà tenté sans succès")
                self.formatted.add(dev)
                log("formatage de la clé", dev)
                if p.get("mountpoint"):
                    sh(["umount", p["mountpoint"]], timeout=30)
                r = subprocess.run(["mkfs.ext4", "-F", "-q", "-L", LABEL, dev], capture_output=True, text=True, timeout=600)
                if r.returncode != 0:
                    raise IOError("formatage impossible : " + r.stderr.strip()[:200])
            os.makedirs(MOUNT, exist_ok=True)
            if not os.path.ismount(MOUNT):
                r = subprocess.run(["mount", "-o", "noatime", dev, MOUNT], capture_output=True, text=True, timeout=30)
                if r.returncode != 0:
                    raise IOError("montage impossible : " + r.stderr.strip()[:200])
            os.makedirs(os.path.join(MOUNT, "rec"), exist_ok=True)
            self.ok, self.device, self.error = True, dev, None
        except Exception as e:
            self.ok, self.error = False, str(e)
            log("clé USB :", e)

    def free(self):
        if not self.ok:
            return 0
        st = os.statvfs(MOUNT)
        return st.f_bavail * st.f_frsize

    def total(self):
        if not self.ok:
            return 0
        st = os.statvfs(MOUNT)
        return st.f_blocks * st.f_frsize

    def loop(self):
        while True:
            self.check()
            time.sleep(30)


STORAGE = Storage()


class Recorder:
    """Enregistre les replays demandés sur la clé ; se met en pause dès qu'une lecture utilise le compte"""
    MIN_FREE = 150 << 20

    def __init__(self):
        self.lock = threading.Lock()
        self.jobs = []
        self.loaded = False
        self.current = None
        self.idle_since = time.time()

    def path(self, name=""):
        return os.path.join(MOUNT, "rec", name)

    def file(self, j):
        """Fichier d'un enregistrement (.ts) ou d'un film mis de côté (extension d'origine)"""
        return self.path(j["id"] + "." + j.get("ext", "ts"))

    def load(self):
        if self.loaded or not STORAGE.ok:
            return
        try:
            with open(self.path("jobs.json")) as f:
                self.jobs = json.load(f)
            for j in self.jobs:
                if j["status"] == "en cours":
                    j["status"] = "en attente"
        except Exception:
            self.jobs = []
        self.loaded = True

    def save(self):
        if not STORAGE.ok:
            return
        tmp = self.path("jobs.json.tmp")
        with open(tmp, "w") as f:
            json.dump(self.jobs, f, ensure_ascii=False)
        os.replace(tmp, self.path("jobs.json"))

    def add(self, q):
        if not STORAGE.ok:
            raise IOError("pas de clé USB utilisable")
        if q.get("kind") == "film":
            return self.add_film(q)
        with self.lock:
            self.load()
            j = {"id": uuid.uuid4().hex[:10], "url": q["u"], "title": q.get("title", "Enregistrement"),
                 "channel": q.get("channel", ""), "start": float(q.get("start", "0") or 0),
                 "duration": float(q.get("duration", "0") or 0), "status": "en attente", "bytes": 0,
                 "expires": float(q.get("expires", "0") or 0),
                 "created": time.time(), "error": None}
            self.jobs.append(j)
            self.save()
            return j

    def add_film(self, q):
        """Film ou épisode mis de côté sur la clé (téléchargé tel quel, en pause pendant les lectures)"""
        ext = q.get("ext", "mkv").lower()
        if ext not in ("mkv", "mp4", "m4v", "mov", "ts"):
            raise IOError("format .%s non pris en charge" % ext)
        size = 0
        try:
            with http_get(q["u"], "bytes=0-1", timeout=20) as r:
                cr = r.headers.get("Content-Range", "")
                if "/" in cr and cr.split("/")[-1].isdigit():
                    size = int(cr.split("/")[-1])
        except Exception as e:
            raise IOError("serveur injoignable : %s" % str(e)[:80])
        with self.lock:
            self.load()
            for j in self.jobs:
                if j.get("kind") == "film" and j.get("vid") == q.get("vid") and j["status"] not in ("échec", "arrêté"):
                    return j                         # déjà demandé
            # Place : les films les plus anciens déjà vus de côté laissent la leur (jamais les enregistrements)
            while size and STORAGE.free() - self.MIN_FREE < size:
                old = sorted((j for j in self.jobs if j.get("kind") == "film" and j["status"] == "terminé"),
                             key=lambda j: j.get("created", 0))
                if not old:
                    raise IOError("clé trop petite : %.1f Go libres pour un fichier de %.1f Go"
                                  % (max(0, STORAGE.free() - self.MIN_FREE) / 1e9, size / 1e9))
                victim = old[0]
                log("place libérée sur la clé :", victim["title"])
                try:
                    os.remove(self.file(victim))
                except OSError:
                    pass
                self.jobs.remove(victim)
            j = {"id": uuid.uuid4().hex[:10], "url": q["u"], "title": q.get("title", "Film"), "kind": "film",
                 "ext": ext, "vid": q.get("vid", ""), "subtitle": q.get("subtitle", ""), "poster": q.get("poster", ""),
                 "channel": "", "size": size, "status": "en attente", "bytes": 0, "expires": 0,
                 "created": time.time(), "error": None}
            self.jobs.append(j)
            self.save()
            return j

    def schedule(self, q):
        """Direct à enregistrer à l'heure de diffusion (2 min de marge avant, 5 min après)"""
        if not STORAGE.ok:
            raise IOError("pas de clé USB utilisable")
        start, stop = float(q["start"]), float(q["stop"])
        with self.lock:
            self.load()
            j = {"id": uuid.uuid4().hex[:10], "url": q["u"], "title": q.get("title", "Enregistrement"),
                 "channel": q.get("channel", ""), "start": start, "duration": stop - start, "kind": "live",
                 "rec_from": start - 120, "rec_to": stop + 300,
                 "status": "programmé", "bytes": 0, "created": time.time(), "error": None}
            self.jobs.append(j)
            self.save()
            return j

    def stop(self, jid):
        """Arrêt demandé : le direct garde ce qui est déjà enregistré, un replay en attente est retiré de la file"""
        with self.lock:
            self.load()
            for j in self.jobs:
                if j["id"] != jid:
                    continue
                if j["status"] in ("en cours", "programmé", "en attente", "en pause"):
                    has = os.path.exists(self.file(j)) and os.path.getsize(self.file(j)) > (1 << 20)
                    j["status"] = "terminé" if has else "arrêté"
                    j["error"] = "arrêté avant la fin" if has else None
            if self.current == jid:
                self.current = None
            self.save()

    def recording_now(self):
        with self.lock:
            for j in self.jobs:
                if j["status"] == "en cours":
                    return {"id": j["id"], "title": j["title"], "channel": j.get("channel", ""),
                            "kind": j.get("kind", "replay"), "until": j.get("rec_to")}
        return None

    def live_active(self):
        r = self.recording_now()
        return r if r and r["kind"] == "live" else None

    def delete(self, jid):
        with self.lock:
            self.load()
            self.jobs = [j for j in self.jobs if j["id"] != jid]
            if self.current == jid:
                self.current = None
            for ext in ("ts", "mkv", "mp4", "m4v", "mov"):
                try:
                    os.remove(self.path(jid + "." + ext))
                except OSError:
                    pass
            self.save()

    def listing(self):
        with self.lock:
            self.load()
            out = []
            for j in self.jobs:
                d = {k: v for k, v in j.items() if k != "url"}
                try:
                    d["bytes"] = os.path.getsize(self.file(j))
                except OSError:
                    pass
                out.append(d)
            return out

    def next_job(self):
        """Replay à enregistrer : celui qui sort du replay le plus tôt passe en premier"""
        with self.lock:
            self.load()
            todo = [j for j in self.jobs if j["status"] in ("en attente", "en pause") and j.get("kind") != "live"]
        todo.sort(key=lambda j: j.get("expires") or float("inf"))
        return todo[0] if todo else None

    def check_expiry(self):
        """Replays qui sortent de la fenêtre du serveur : abandon si c'est trop tard, alerte si c'est proche"""
        now = time.time()
        changed = False
        with self.lock:
            for j in self.jobs:
                if j.get("kind") == "live" or j["status"] not in ("en attente", "en pause") or not j.get("expires"):
                    j.pop("urgent", None)
                    continue
                if now >= j["expires"]:
                    j["status"], j["error"] = "échec", "sorti du replay avant la fin de l'enregistrement"
                    j.pop("urgent", None)
                    changed = True
                    try:
                        os.remove(self.file(j))
                    except OSError:
                        pass
                else:
                    # Il faut à peu près la durée du programme pour l'enregistrer (débit du serveur), plus 15 min de marge
                    urgent = j["expires"] - now < j.get("duration", 3600) * 1.15 + 900
                    if urgent != bool(j.get("urgent")):
                        j["urgent"] = urgent
                        changed = True
            if changed:
                self.save()

    def urgent(self):
        with self.lock:
            return [{"id": j["id"], "title": j["title"], "expires": j["expires"]} for j in self.jobs if j.get("urgent")]

    def due_live(self):
        now = time.time()
        with self.lock:
            self.load()
            for j in self.jobs:
                if j.get("kind") == "live" and j["status"] in ("programmé", "en cours"):
                    if now >= j["rec_to"]:
                        has = os.path.exists(self.file(j))
                        j["status"] = "terminé" if has else "échec"
                        j["error"] = None if has else "rien n'a été reçu"
                        self.save()
                    elif now >= j["rec_from"]:
                        return j
        return None

    def set(self, j, **kw):
        with self.lock:
            j.update(kw)
            self.save()

    def loop(self):
        while True:
            time.sleep(5)
            try:
                if not STORAGE.ok:
                    self.loaded = False
                    continue
                self.check_expiry()
                live = self.due_live()
                if live:                                  # le direct à enregistrer passe avant tout
                    SESSIONS.close_all()
                    self.run_live(live)
                    continue
                if SESSIONS.busy_upstream():
                    self.idle_since = time.time()
                    continue
                if is_hot():                              # trop chaud : les replays attendent
                    continue
                if time.time() - self.idle_since < 20:      # lecture tout juste arrêtée : on laisse la main
                    continue
                j = self.next_job()
                if j:
                    self.run(j)
            except Exception as e:
                log("enregistrement :", e)

    def run(self, j):
        f = self.file(j)
        have = os.path.getsize(f) if os.path.exists(f) else 0
        if STORAGE.free() < self.MIN_FREE:
            return self.set(j, status="échec", error="clé pleine")
        self.current = j["id"]
        self.set(j, status="en cours", error=None)
        log("enregistrement", j["title"])
        try:
            r = http_get(j["url"], "bytes=%d-" % have if have else None, timeout=30)
            if have and r.status != 206:
                have = 0                                  # pas de reprise possible : on repart du début
            mode = "ab" if have else "wb"
            with open(f, mode) as out:
                t = time.time()
                while True:
                    if self.current != j["id"]:
                        return                            # supprimé pendant l'enregistrement
                    if SESSIONS.busy_upstream():
                        self.set(j, status="en pause")
                        log("enregistrement en pause (lecture en cours)")
                        return
                    if STORAGE.free() < self.MIN_FREE:
                        self.set(j, status="échec", error="clé pleine")
                        return
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    now = time.time()
                    STATS.add(len(chunk), now - t)
                    t = now
            size = os.path.getsize(f)
            if j.get("size") and size < j["size"]:
                self.set(j, status="en attente", bytes=size, error="coupure du serveur, reprise")
                time.sleep(10)
                return
            self.set(j, status="terminé" if size > (1 << 20) else "échec", bytes=size,
                     error=None if size > (1 << 20) else "le serveur n'a rien envoyé")
            log("enregistrement terminé", j["title"], size)
        except Exception as e:
            self.set(j, status="en attente", error=str(e)[:120])
            log("enregistrement interrompu, nouvel essai plus tard :", e)
            time.sleep(30)
        finally:
            if self.current == j["id"]:
                self.current = None

    def run_live(self, j):
        """Enregistre le direct jusqu'à l'heure de fin ; reconnexion automatique en cas de coupure"""
        f = self.path(j["id"] + ".ts")
        self.current = j["id"]
        self.set(j, status="en cours", error=None)
        log("enregistrement du direct", j["title"])
        try:
            with open(f, "ab") as out:
                while time.time() < j["rec_to"] and self.current == j["id"]:
                    if STORAGE.free() < self.MIN_FREE:
                        self.set(j, status="terminé", error="clé pleine : arrêté avant la fin")
                        return
                    try:
                        r = http_get(j["url"], timeout=20)
                        t = time.time()
                        while time.time() < j["rec_to"] and self.current == j["id"]:
                            chunk = r.read(188 * 1000)
                            if not chunk:
                                break
                            out.write(chunk)
                            now = time.time()
                            STATS.add(len(chunk), now - t)
                            t = now
                        r.close()
                    except Exception as e:
                        log("direct interrompu, reconnexion :", e)
                        time.sleep(3)
            if self.current == j["id"]:
                size = os.path.getsize(f) if os.path.exists(f) else 0
                self.set(j, status="terminé" if size > (1 << 20) else "échec", bytes=size,
                         error=None if size > (1 << 20) else "rien n'a été reçu")
                log("enregistrement du direct terminé", j["title"], size)
        finally:
            if self.current == j["id"]:
                self.current = None

    def summary(self):
        with self.lock:
            return {k: sum(1 for j in self.jobs if j["status"] == k) for k in ("programmé", "en attente", "en cours", "en pause", "terminé", "échec")}


RECORDER = Recorder()


# ---------------------------------------------------------------- survie : journal gardé, chien de garde, réseau

def _write_if_changed(path, text):
    try:
        if open(path).read() == text:
            return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    return True


def survival_setup():
    """Le 02/12 à 20:29 le Raspberry entier a cessé de répondre (relais compris) et le journal, gardé en mémoire
    seulement, a disparu au redémarrage forcé : plus aucune preuve. Désormais :
      - journal gardé sur la carte (80 Mo au plus), lisible après un redémarrage (action journal_precedent) ;
      - chien de garde matériel : si le système se fige, le Raspberry redémarre seul en 15 s ;
      - Wi-Fi sans économie d'énergie (cause connue de décrochages de la puce Wi-Fi du Raspberry)."""
    try:
        os.makedirs("/var/log/journal", exist_ok=True)
        if _write_if_changed("/etc/systemd/journald.conf.d/tvlibre.conf",
                             "[Journal]\nStorage=persistent\nSystemMaxUse=80M\n"):
            sh(["systemctl", "restart", "systemd-journald"], timeout=20)
            log("survie : journal gardé sur la carte")
        if _write_if_changed("/etc/systemd/system.conf.d/tvlibre-watchdog.conf",
                             "[Manager]\nRuntimeWatchdogSec=15s\nRebootWatchdogSec=2min\n"):
            sh(["systemctl", "daemon-reexec"], timeout=30)
            log("survie : chien de garde matériel actif (redémarrage seul si le système se fige)")
    except Exception as e:
        log("survie : réglage impossible :", e)
    # Puce Wi-Fi qui se fige (« brcmf_proto_bcdc_msg failed w/status -110 », 13 pertes de la box en 12 min le 07/12) :
    # réglages connus du pilote (pas d'itinérance, fonctions du micrologiciel en cause coupées) et économie d'énergie
    # coupée aussi côté NetworkManager (il la remettait à chaque connexion : « power save enabled » au démarrage)
    try:
        drv = _write_if_changed("/etc/modprobe.d/tvlibre-brcmfmac.conf",
                                "options brcmfmac roamoff=1 feature_disable=0x82000\n")
        nm = os.path.isdir("/etc/NetworkManager") and _write_if_changed(
            "/etc/NetworkManager/conf.d/tvlibre-wifi.conf", "[connection]\nwifi.powersave = 2\n")
        if nm:
            sh(["systemctl", "reload", "NetworkManager"], timeout=20)
        if drv:
            log("survie : réglages anti-blocage de la puce Wi-Fi, pilote rechargé (coupure de 15 s environ)")
            sh(["modprobe", "-r", "brcmfmac"], timeout=20)
            time.sleep(3)
            sh(["modprobe", "brcmfmac"], timeout=20)
            time.sleep(12)
    except Exception as e:
        log("survie : réglages Wi-Fi impossibles :", e)
    sh(["iw", "dev", "wlan0", "set", "power_save", "off"])
    # numpy pour l'app télé (préparation des images de menu plus rapide ; alignement par le son) : installé une fois
    if subprocess.run(["python3", "-c", "import numpy"], capture_output=True).returncode != 0:
        log("survie : installation de numpy pour l'app télé…")
        r = subprocess.run(["apt-get", "install", "-y", "-q", "python3-numpy"], capture_output=True, timeout=900,
                           env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))
        log("survie : numpy %s" % ("installé" if r.returncode == 0 else "non installé : " + r.stderr.decode()[-200:]))
    # gdb : la boîte noire de l'app télé relève l'endroit exact (code de Qt) où l'interface se fige (09/12)
    if not shutil.which("gdb"):
        r = subprocess.run(["apt-get", "install", "-y", "-q", "--no-install-recommends", "gdb"], capture_output=True,
                           timeout=900, env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))
        log("survie : gdb %s" % ("installé" if r.returncode == 0 else "non installé : " + r.stderr.decode()[-200:]))


def _wifi_stalls():
    """Nombre de blocages de la puce Wi-Fi notés par le noyau depuis le démarrage"""
    return len(re.findall(r"brcmf\S*: .*(-110|failed w/status)", sh(["dmesg"], timeout=10)))


NET_LOG = "/var/lib/tvlibre/reseau.log"
# État du Wi-Fi vu par le gardien, lu par l'app télé (/reseau) pour le dire à l'écran (09/12)
NET_STATE = {"box": True, "coupe_depuis": None, "etape": 0, "puce_figee_5min": 0, "pilotage_box": 0, "verrou": ""}


def _wnm_frames():
    """Demandes de la box au Raspberry de changer de borne (802.11v, « band steering ») auxquelles la puce n'a pas su
    répondre : vues le 08/12 juste avant les coupures (« Unknown Frame: category 0xa »)"""
    return len(re.findall(r"Unknown Frame: category 0xa", sh(["dmesg"], timeout=10)))


WIFI_REFUS = "/var/lib/tvlibre/wifi-24-refuse"
WIFI_STALLS_LOCKED = [0]                       # blocages récents de la puce malgré le verrou (déclenche le 2,4 GHz)


def _net_note(msg):
    log("réseau :", msg)
    try:
        with open(NET_LOG, "a") as f:
            f.write(time.strftime("%d/%m %H:%M:%S ") + msg + "\n")
        if os.path.getsize(NET_LOG) > 400_000:
            os.replace(NET_LOG, NET_LOG + ".1")
    except OSError:
        pass


def net_guard_forever():
    """Le gardien ne doit jamais s'arrêter (08/12 23:20 : une erreur l'a arrêté, plus aucune reprise du Wi-Fi)"""
    while True:
        try:
            net_guard_loop()
        except Exception as e:
            import traceback
            log("réseau : gardien arrêté par une erreur, relancé dans 10 s :", e, traceback.format_exc()[-600:])
            time.sleep(10)


def _wifi_con():
    act = sh(["nmcli", "-t", "-f", "NAME,TYPE,DEVICE", "connection", "show", "--active"])
    return next((l.rsplit(":", 2)[0] for l in act.splitlines() if l.endswith(":wlan0")), None)


def wifi_harden(force24=False):
    """Stabilisation du Wi-Fi (09/12), sans matériel. Preuves du 08/12 : le Raspberry reste associé à la box (même
    borne 5 GHz, -42 dBm) mais sa puce cesse de passer les données (« puce figée », -110 : jusqu'à 4 fois en 5 min),
    alors que le téléphone tient sur le même réseau. La puce de ce Raspberry est connue pour être plus stable en
    2,4 GHz, et la box y a une borne du même nom (débit largement suffisant pour la télé). Donc :
    1. pays réglementaire CH (la puce ne tente plus des canaux qu'elle refuse) ;
    2. IPv6 coupé aussi côté NetworkManager (il est coupé dans le système : NetworkManager réessayait toutes les 2 s) ;
    3. Raspberry accroché à la borne 2,4 GHz de la box.
    Annulé de lui-même si la box n'est plus jointe pendant 90 s dans les 3 min qui suivent."""
    sh(["iw", "reg", "set", "CH"])
    if not shutil.which("nmcli"):
        return
    con = _wifi_con()
    if not con:
        return
    if sh(["nmcli", "-g", "ipv6.method", "connection", "show", con]).strip() != "disabled":
        sh(["nmcli", "connection", "modify", con, "ipv6.method", "disabled"], timeout=20)
        _net_note("Wi-Fi : IPv6 coupé côté NetworkManager (connexion %s)" % con)
    if os.path.exists(WIFI_REFUS):
        NET_STATE["verrou"] = "non"
        return
    cur = sh(["nmcli", "-g", "802-11-wireless.bssid", "connection", "show", con]).replace("\\", "").strip().upper()
    ssid = sh(["nmcli", "-g", "802-11-wireless.ssid", "connection", "show", con]).strip()
    target = None
    for l in sh(["nmcli", "-t", "-f", "BSSID,SSID,FREQ,SIGNAL", "device", "wifi", "list"], timeout=30).splitlines():
        f = l.replace("\\:", "-").split(":")
        if len(f) == 4 and f[1] == ssid and f[2].startswith("24") and int(re.sub(r"\D", "", f[3]) or 0) >= 50:
            target = f[0].replace("-", ":").upper()
    if not target:
        _net_note("Wi-Fi : pas de borne 2,4 GHz de la box assez forte, rien changé")
        return
    if cur:
        # Borne déjà verrouillée (le 08/12 à 22:29 sur la borne 5 GHz : plus aucune « puce figée » ensuite, les
        # recherches de bornes en arrière-plan de NetworkManager semblaient figer la puce). On ne passe en 2,4 GHz
        # que si la puce se fige encore avec ce verrou (3 fois en 10 min).
        NET_STATE["verrou"] = cur
        if cur == target or not (WIFI_STALLS_LOCKED[0] or force24):
            return
        _net_note("Wi-Fi : puce encore figée %d fois en 10 min avec le verrou 5 GHz : essai de la borne 2,4 GHz" % WIFI_STALLS_LOCKED[0])
    # (même pendant une lecture : 09/12 00:20-00:46, la puce 5 GHz se figeait sous la charge du film, coupures de
    #  80 à 140 s toutes les 2 min, et le passage attendait la fin du film ; la reconnexion ne coupe que ~5 s)
    _net_note("Wi-Fi : passage sur la borne 2,4 GHz de la box %s (connexion %s)" % (target, con))
    sh(["nmcli", "connection", "modify", con, "802-11-wireless.bssid", target], timeout=20)
    sh(["nmcli", "connection", "up", con], timeout=60)
    lost, t0 = 0, time.time()
    while time.time() - t0 < 180:
        time.sleep(5)
        gw = re.search(r"default via (\S+) dev wlan0", sh(["ip", "-4", "route"]))
        ok = bool(gw) and subprocess.run(["ping", "-c", "1", "-W", "2", "-I", "wlan0", gw.group(1)],
                                         capture_output=True, timeout=5).returncode == 0
        lost = 0 if ok else lost + 5
        if lost >= 90:
            _net_note("Wi-Fi : box injoignable sur la borne 2,4 GHz, retour au choix automatique")
            sh(["nmcli", "connection", "modify", con, "802-11-wireless.bssid", ""], timeout=20)
            sh(["nmcli", "connection", "up", con], timeout=60)
            open(WIFI_REFUS, "w").close()
            NET_STATE["verrou"] = "non"
            return
    NET_STATE["verrou"] = target
    _net_note("Wi-Fi : borne 2,4 GHz gardée (box jointe) · %s" % sh(["iw", "dev", "wlan0", "link"]).replace("\n", " ")[:160])


def net_guard_loop():
    """Gardien du réseau de la maison : la box (passerelle du Wi-Fi) est jointe toutes les 5 s. Sans réponse :
    20 s → Wi-Fi reconnecté ; 60 s → puce Wi-Fi relancée (pilote rechargé) ; 3 min → Raspberry redémarré (au plus une
    fois par heure, la box elle-même peut être en panne). Chaque étape est notée avec l'état du Wi-Fi et les messages
    du noyau, dans un fichier qui survit au redémarrage."""
    time.sleep(60)
    down_since, step, last_beat, armed = None, 0, 0.0, False
    stalls0, stalls_at_down = _wifi_stalls(), 0
    wnm0, hardened, ok_since = _wnm_frames(), False, None
    while True:
        time.sleep(5)
        try:
            routes = sh(["ip", "-4", "route", "show", "table", "main"])
            if re.search(r"default via \S+ dev eth\d", routes):
                down_since, step = None, 0                    # (Raspberry branché par câble : pas de Wi-Fi à garder)
                continue
            gw = re.search(r"default via (\S+) dev wlan0", routes)
            gw = gw.group(1) if gw else None
            ok = bool(gw) and subprocess.run(["ping", "-c", "1", "-W", "2", "-I", "wlan0", gw],
                                             capture_output=True, timeout=5).returncode == 0
        except Exception:
            ok = False
        now = time.time()
        NET_STATE["box"] = ok or not armed
        NET_STATE["coupe_depuis"] = round(now - down_since) if (down_since and not ok) else None
        NET_STATE["etape"] = step
        ok_since = (ok_since or now) if ok else None
        if armed and not hardened and ok and (
                (ok_since and now - ok_since > 60) or _wifi_stalls() - stalls0 >= 2):
            hardened = True
            try:
                wifi_harden()
            except Exception as e:
                _net_note("Wi-Fi : stabilisation impossible (%s)" % e)
        if now - last_beat > 300:
            last_beat = now
            link = sh(["iw", "dev", "wlan0", "link"]).replace("\n", " ")
            sig = re.search(r"signal: (-?\d+)", link)
            st = _wifi_stalls()
            wn = _wnm_frames()
            try:
                c = _wifi_con()
                NET_STATE["profil_bssid"] = sh(["nmcli", "-g", "802-11-wireless.bssid", "connection", "show", c]).replace("\\", "").strip() if c else ""
                fq = re.search(r"freq: (\d+)", sh(["iw", "dev", "wlan0", "link"]))
                NET_STATE["bande"] = ("2,4 GHz" if fq and int(fq.group(1)) < 3000 else "5 GHz") if fq else "?"
            except Exception:
                pass
            log("battement : box %s · Wi-Fi %s · charge %s · puce figée %d fois en 5 min · box demande de changer de borne %d fois · verrou %s · profil %s · bande %s" % (
                "ok" if ok else "injoignable", (sig.group(1) + " dBm") if sig else "non connecté",
                open("/proc/loadavg").read().split()[0], st - stalls0, wn - wnm0, NET_STATE["verrou"] or "aucun",
                NET_STATE.get("profil_bssid") or "sans borne fixe", NET_STATE.get("bande", "?")))
            NET_STATE["puce_figee_5min"], NET_STATE["pilotage_box"] = st - stalls0, wn - wnm0
            hist = NET_STATE.setdefault("_hist", [])
            hist.append(st - stalls0); del hist[:-2]
            if sum(hist) >= 3 and NET_STATE.get("verrou", "").count(":") == 5 and not os.path.exists(WIFI_REFUS):
                WIFI_STALLS_LOCKED[0] = sum(hist)
                hardened = False                       # (nouvel essai : la borne 2,4 GHz)
            stalls0, wnm0 = st, wn
        if ok and not armed:
            armed = True                       # (la box a répondu au moins une fois : le test est fiable ici)
            log("réseau : gardien actif (box %s)" % gw)
        if not armed:
            continue                           # (ping bloqué par le pare-feu du VPN ? on n'agit jamais à l'aveugle)
        if ok:
            if down_since:
                _net_note("box de nouveau jointe après %.0f s (étape %s)" % (now - down_since, step))
                # Coupures à répétition (3 en 10 min) : la puce 5 GHz ne tient pas, passage sur la borne 2,4 GHz.
                # (09/12 : le compte des « puces figées » lu dans dmesg restait à 0, le tampon du noyau étant saturé
                #  par d'autres messages ; on compte donc les coupures elles-mêmes)
                outs = NET_STATE.setdefault("_outs", [])
                outs.append(now); del outs[:-10]
                recent = [x for x in outs if now - x < 600]
                if len(recent) >= 3 and NET_STATE.get("bande") != "2,4 GHz" and not os.path.exists(WIFI_REFUS):
                    WIFI_STALLS_LOCKED[0] = len(recent)
                    NET_STATE["_outs"] = []
                    _net_note("%d coupures en 10 min sur la borne 5 GHz : passage sur la borne 2,4 GHz" % len(recent))
                    try:
                        wifi_harden(force24=True)
                    except Exception as e:
                        _net_note("Wi-Fi : passage 2,4 GHz impossible (%s)" % e)
            down_since, step = None, 0
            continue
        if down_since is None:
            down_since = now
            stalls_at_down = _wifi_stalls()
            continue
        lost = now - down_since
        # Box injoignable mais Wi-Fi associé et tunnel VPN qui passe (donc la même box, joignable pour le VPN) :
        # ce n'est pas le Wi-Fi, c'est l'accès au réseau de la maison qui est bloqué (pare-feu du VPN). Relancer le
        # Wi-Fi ou la puce ne ferait que tout couper (09/12 00:20-01:12 : coupures en boucle, le téléphone ne
        # joignait plus le Raspberry). Remède : rouvrir le réseau de la maison dans le VPN.
        if lost >= 10 and "Connected to" in sh(["iw", "dev", "wlan0", "link"]) and (
                _tcp_ok("1.1.1.1", 443, 2) or _tcp_ok("8.8.8.8", 443, 2)):
            NET_STATE["cause"] = "lan"
            if step != "lan":
                step = "lan"
                lan = re.search(r"^(\d+\.\d+\.\d+\.\d+/\d+) dev wlan0", sh(["ip", "-4", "route", "show", "table", "main"]), re.M)
                _net_note("box injoignable mais tunnel VPN joignable : réseau de la maison bloqué par le VPN, réouverture (%s) · %s" % (
                    lan.group(1) if lan else "?", sh(["nordvpn", "settings"], timeout=20).replace("\n", " | ")[:500]))
                if shutil.which("nordvpn"):
                    sh(["nordvpn", "set", "lan-discovery", "on"], timeout=30)
                    if lan:
                        sh(["nordvpn", "allowlist", "add", "subnet", lan.group(1)], timeout=30)
            continue
        NET_STATE["cause"] = "wifi"
        if step == "lan":
            step = 0
        detail = "passerelle %s · %s · noyau : %s" % (gw, sh(["iw", "dev", "wlan0", "link"]).replace("\n", " ")[:160],
                                                       " | ".join(sh(["dmesg"]).splitlines()[-6:])[:600])
        if step == 0 and lost >= 20 and _wifi_stalls() > stalls_at_down:
            step = 1                                   # puce figée : se reconnecter ne sert à rien, on la relance
            lost = max(lost, 60)
        if step == 0 and lost >= 20:
            step = 1
            _net_note("box injoignable depuis %.0f s : Wi-Fi reconnecté · %s" % (lost, detail))
            if shutil.which("nmcli"):
                sh(["nmcli", "device", "reconnect", "wlan0"], timeout=40)
            else:
                sh(["ip", "link", "set", "wlan0", "down"]); time.sleep(2); sh(["ip", "link", "set", "wlan0", "up"])
            sh(["iw", "dev", "wlan0", "set", "power_save", "off"])
        elif step == 1 and lost >= 60:
            step = 2
            _net_note("toujours injoignable (%.0f s) : puce Wi-Fi relancée · %s" % (lost, detail))
            sh(["modprobe", "-r", "brcmfmac"], timeout=20)
            time.sleep(3)
            sh(["modprobe", "brcmfmac"], timeout=20)
            time.sleep(10)
            sh(["iw", "dev", "wlan0", "set", "power_save", "off"])
        elif step == 2 and lost >= 180:
            step = 3
            try:
                last = os.path.getmtime("/var/lib/tvlibre/reseau-reboot")
            except OSError:
                last = 0
            if now - last > 3600:
                _net_note("toujours injoignable (%.0f s) : redémarrage du Raspberry · %s" % (lost, detail))
                open("/var/lib/tvlibre/reseau-reboot", "w").close()
                sh(["sync"])
                sh(["systemctl", "reboot"], timeout=30)
            else:
                _net_note("toujours injoignable (%.0f s), déjà redémarré il y a moins d'une heure : la box ?" % lost)


def account_status():
    """Ce que le fournisseur compte lui-même pour le compte : connexions actives et maximum autorisé"""
    try:
        cfg = json.load(open("/etc/tvlibre/tv.json"))
        q = urllib.parse.urlencode({"username": cfg["username"], "password": cfg["password"]})
        req = urllib.request.Request(cfg["server"].rstrip("/") + "/player_api.php?" + q,
                                     headers={"User-Agent": "VLC/3.0.21 LibVLC/3.0.21"})
        ui = json.loads(urllib.request.urlopen(req, timeout=10).read()).get("user_info") or {}
        return {"actives": int(ui.get("active_cons") or 0), "max": int(ui.get("max_connections") or 1),
                "statut": ui.get("status") or ""}
    except Exception as e:
        return {"erreur": _mask(str(e))[:80]}


def free_account(keep_pid=0, hosts=()):
    """Refus « compte déjà utilisé » (HTTP 458) pendant un film : tout ce qui, sur le Raspberry, tient une connexion au
    fournisseur est fermé (ancien intermédiaire des films resté ouvert, enregistrement mis en pause), pour que le
    nouvel essai parte d'un compte libre. Ce qu'on ne coupe pas sans le demander (lecture du téléphone par le relais,
    direct en cours d'enregistrement) est signalé."""
    import socket as _so
    Sessions.remote_busy_until = time.time() + 90                 # enregistrements en pause
    names = {h.split(":")[0] for h in hosts if h}
    try:
        srv = json.load(open("/etc/tvlibre/tv.json")).get("server", "")
        if srv:
            names.add(urllib.parse.urlsplit(srv).hostname or "")
    except Exception:
        pass
    if GUARD.upstream_host:
        names.add(GUARD.upstream_host.split(":")[0])
    ips = set()
    for n in filter(None, names):
        try:
            ips.update(a[4][0] for a in _so.getaddrinfo(n, None))
        except Exception:
            pass
    closed, left = [], []

    def scan():
        found = []
        for line in sh(["ss", "-tnpH", "state", "established"], timeout=5).splitlines():
            f = line.split()
            peer = next((x for x in f[2:4] if ":" in x
                         and x.rsplit(":", 1)[0].strip("[]").replace("::ffff:", "") in ips), None)
            if not peer:
                continue
            for pid in re.findall(r"pid=(\d+)", line):
                found.append(int(pid))
        return found

    for _ in range(3):
        pids = scan()
        for pid in sorted(set(pids)):
            if pid == keep_pid:
                continue
            try:
                cmd = open("/proc/%d/cmdline" % pid).read().replace("\0", " ")
            except OSError:
                continue
            if "vodproxy.py" in cmd:
                try:
                    os.kill(pid, 15)
                    closed.append("ancien intermédiaire des films (%d)" % pid)
                except OSError:
                    pass
            elif pid == os.getpid():
                if RECORDER.current and not SESSIONS.describe():
                    closed.append("enregistrement mis en pause")
                else:
                    kinds = sorted({d["kind"] for d in SESSIONS.describe() if d["kind"] not in ("local", "idle")})
                    left.append("lecture par le relais (téléphone ou enregistrement du direct : %s)" % ", ".join(kinds or ["?"]))
            else:
                # nom parlant : pour un script, le nom du script (« python » seul ne disait rien, 07/12)
                parts = [x for x in cmd.split(" ") if x]
                script = next((x.rsplit("/", 1)[-1] for x in parts[1:] if x.endswith(".py")), None)
                name = script or (parts[0].rsplit("/", 1)[-1] if parts else "") or "processus %d" % pid
                if name == "tvlibre_tv.py":
                    continue                       # (demande d'infos de l'app : le fournisseur ne la compte pas)
                left.append(name)
        if not [p for p in pids if p != keep_pid and p not in (os.getpid(),)] and not left:
            break
        time.sleep(2)
    res = {"hotes": len(ips), "fermees": sorted(set(closed)), "restantes": sorted(set(left)),
           "fournisseur": account_status()}
    log("compte occupé (458) : vérification", json.dumps(res, ensure_ascii=False))
    fz = res["fournisseur"] or {}
    if not res["restantes"] and isinstance(fz.get("actives"), int) and fz["actives"] >= (fz.get("max") or 1):
        threading.Thread(target=ghost_recover, daemon=True).start()
    return res


def ghost_recover():
    """Place prise chez le fournisseur alors que plus rien n'est ouvert ici : connexion fantôme, restée sur l'ancien
    serveur VPN après un changement (le fournisseur la garde de longues minutes). Retour une fois sur l'ancien serveur :
    les paquets du fournisseur pour cette connexion y reviennent, le Raspberry la refuse net, la place se libère."""
    now = time.time()
    prev = PANNE.get("prev_host") or ""
    if not prev or now - PANNE.get("prev_t", 0) > 1800 or now - PANNE.get("ghost_try", 0) < 600:
        return
    if not PANNE["lock"].acquire(blocking=False):
        return
    try:
        PANNE["ghost_try"] = now
        cur = _vpn_host()
        if cur == prev:
            return
        log("compte occupé : place fantôme probable sur l'ancien serveur VPN %s, retour dessus pour la libérer" % prev)
        sh(["nordvpn", "connect", prev.split(".")[0]], timeout=90)
        for i in range(12):
            time.sleep(5)
            st = account_status()
            if isinstance(st.get("actives"), int) and st["actives"] < st.get("max", 1):
                log("compte occupé : place libérée après %d s sur %s" % ((i + 1) * 5, prev))
                break
        else:
            log("compte occupé : place toujours prise sur %s, on y reste (le fournisseur la libérera)" % prev)
        if not (_tcp_ok("1.1.1.1", 443) or _tcp_ok("8.8.8.8", 443)):
            log("compte occupé : %s ne répond plus, retour sur %s" % (prev, cur))
            sh(["nordvpn", "connect", cur.split(".")[0]], timeout=90)
        PANNE["prev_host"] = ""
    finally:
        PANNE["lock"].release()


# ---------------------------------------------------------------- WireGuard : l'app joint le Raspberry de partout

WG_DIR = "/etc/tvlibre/wg"
WG_PORT = 51820
WG_NET = "10.66.0.0/24"


class WireGuard:
    """Serveur WireGuard minimal (10.66.0.1) : l'app de l'iPhone s'y connecte hors de la maison.
    Le port est ouvert sur la box par UPnP si elle le permet."""

    def __init__(self):
        self.ok = False
        self.public_ip = None
        self.upnp = False
        self.error = None
        self.note = None

    def read(self, name):
        with open(os.path.join(WG_DIR, name)) as f:
            return f.read().strip()

    def keys(self):
        os.makedirs(WG_DIR, mode=0o700, exist_ok=True)
        for who in ("server", "client"):
            k = os.path.join(WG_DIR, who + ".key")
            if not os.path.exists(k):
                priv = subprocess.run(["wg", "genkey"], capture_output=True, text=True, check=True).stdout.strip()
                pub = subprocess.run(["wg", "pubkey"], input=priv, capture_output=True, text=True, check=True).stdout.strip()
                with open(k, "w") as f:
                    f.write(priv)
                os.chmod(k, 0o600)
                with open(os.path.join(WG_DIR, who + ".pub"), "w") as f:
                    f.write(pub)

    def setup(self):
        if not shutil.which("wg") or not shutil.which("upnpc"):
            log("installation de WireGuard")
            subprocess.run(["apt-get", "install", "-y", "wireguard-tools", "miniupnpc"],
                           capture_output=True, text=True, timeout=900, env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))
        if not shutil.which("wg"):
            raise IOError("WireGuard non installé")
        self.keys()
        conf = "[Interface]\nAddress = 10.66.0.1/24\nListenPort = %d\nPrivateKey = %s\n\n[Peer]\nPublicKey = %s\nAllowedIPs = 10.66.0.2/32\n" % (
            WG_PORT, self.read("server.key"), self.read("client.pub"))
        path = "/etc/wireguard/tvlibre.conf"
        old = open(path).read() if os.path.exists(path) else ""
        if old != conf:
            os.makedirs("/etc/wireguard", exist_ok=True)
            with open(path, "w") as f:
                f.write(conf)
            os.chmod(path, 0o600)
            sh(["systemctl", "enable", "wg-quick@tvlibre"], timeout=30)
            sh(["systemctl", "restart", "wg-quick@tvlibre"], timeout=60)
        elif "tvlibre" not in sh(["wg", "show", "interfaces"]):
            sh(["systemctl", "restart", "wg-quick@tvlibre"], timeout=60)
        if shutil.which("nordvpn") and not os.path.exists(os.path.join(WG_DIR, "allowlist-ok")):
            sh(["nordvpn", "whitelist", "add", "port", str(WG_PORT), "protocol", "UDP"], timeout=30)
            sh(["nordvpn", "whitelist", "add", "subnet", WG_NET], timeout=30)
            open(os.path.join(WG_DIR, "allowlist-ok"), "w").close()
        self.ok = "tvlibre" in sh(["wg", "show", "interfaces"])

    def map_port(self):
        """Ouverture du port sur la box (UPnP) et adresse publique de la maison"""
        ip = lan_ip()
        if not ip or not shutil.which("upnpc"):
            return
        out = sh(["upnpc", "-e", "TV Libre", "-a", ip, str(WG_PORT), str(WG_PORT), "UDP", "86400"], timeout=30)
        self.upnp = "is redirected to internal" in out
        m = re.search(r"ExternalIPAddress = ([0-9.]+)", out) or re.search(r"ExternalIPAddress = ([0-9.]+)", sh(["upnpc", "-s"], timeout=30))
        if m:
            self.public_ip = m.group(1)
            a = [int(x) for x in self.public_ip.split(".")]
            if a[0] == 10 or (a[0] == 100 and 64 <= a[1] < 128) or (a[0] == 192 and a[1] == 168) or (a[0] == 172 and 16 <= a[1] < 32):
                self.note = "la box n'a pas d'adresse publique (CGNAT) : demande une IPv4 publique à Sunrise"
            else:
                self.note = None if self.upnp else "ouvre le port %d UDP de la box vers %s" % (WG_PORT, ip)
        else:
            self.note = "UPnP indisponible sur la box : ouvre le port %d UDP vers %s et indique l'adresse publique dans l'app" % (WG_PORT, ip)

    def client_config(self):
        return "[Interface]\nPrivateKey = %s\nAddress = 10.66.0.2/32\n\n[Peer]\nPublicKey = %s\nEndpoint = %s:%d\nAllowedIPs = 10.66.0.1/32\nPersistentKeepalive = 25\n" % (
            self.read("client.key"), self.read("server.pub"), self.public_ip or "ADRESSE_PUBLIQUE", WG_PORT)

    def loop(self):
        while True:
            try:
                self.setup()
                self.map_port()
                self.error = None
            except Exception as e:
                self.error = str(e)[:200]
                log("wireguard :", e)
            time.sleep(1800)

    def describe(self):
        return {"ok": self.ok, "public_ip": self.public_ip, "upnp": self.upnp, "port": WG_PORT, "note": self.note, "error": self.error}


WG = WireGuard()


def status():
    return {
        "version": VERSION, "lan_ip": lan_ip(), "port": PORT,
        "temperature_c": temperature(), "throttled": throttled(), "hot": is_hot(),
        "vpn": {k: v for k, v in GUARD.vpn.items() if k != "raw"},
        "upstream": {"host": GUARD.upstream_host, "reachable": GUARD.upstream_ok},
        "load": os.getloadavg()[0] if hasattr(os, "getloadavg") else None,
        "uptime_s": int(float(open("/proc/uptime").read().split()[0])) if os.path.exists("/proc/uptime") else None,
        "sessions": SESSIONS.describe(), "stats": STATS.snapshot(),
        "storage": {"ok": STORAGE.ok, "free": STORAGE.free(), "total": STORAGE.total(), "error": STORAGE.error,
                    "recordings": RECORDER.summary() if STORAGE.ok else {}},
        "recording": RECORDER.recording_now() if STORAGE.ok else None,
        "urgent": RECORDER.urgent() if STORAGE.ok else [],
        "wireguard": WG.describe(),
    }


# ---------------------------------------------------------------- mise à jour : jamais pendant une lecture

UPDATE_SH = """#!/bin/bash
# Récupère la dernière version du relais sur GitHub ; installe seulement si elle se compile.
# Reportée tant qu'une lecture ou un enregistrement est en cours (le relais relance lui-même plus tard).
URL=https://raw.githubusercontent.com/Agly00/tvlibre/main/relay/tvlibre_relay.py
if [ "$1" != "--force" ] && [ "$(curl -s -m 3 http://127.0.0.1:8090/idle)" = "busy" ]; then
  echo "$(date '+%F %T') mise à jour reportée (lecture en cours)" >> /var/log/tvlibre-update.log
  exit 0
fi
TMP=$(mktemp)
if curl -fsSL -m 60 "$URL" -o "$TMP" && python3 -m py_compile "$TMP" 2>/dev/null; then
  if ! cmp -s "$TMP" /opt/tvlibre/tvlibre_relay.py; then
    cp "$TMP" /opt/tvlibre/tvlibre_relay.py
    echo "$(date '+%F %T') relais mis à jour" >> /var/log/tvlibre-update.log
    systemctl restart tvlibre-relay.service
  fi
fi
rm -f "$TMP"
"""


class Downloads:
    """Copies en cours vers l'iPhone (la mise à jour du relais attend qu'elles soient finies)"""
    def __init__(self):
        self.n = 0
        self.lock = threading.Lock()

    def begin(self):
        with self.lock:
            self.n += 1

    def end(self):
        with self.lock:
            self.n -= 1
        Sessions.last_activity = time.time()

    def active(self):
        return self.n > 0


DOWNLOADS = Downloads()


def relay_idle():
    """Rien en cours : ni lecture (même en pause), ni enregistrement, ni copie vers l'iPhone"""
    if SESSIONS.describe() or DOWNLOADS.active():
        return False
    if STORAGE.ok and RECORDER.recording_now():
        return False
    return time.time() - Sessions.last_activity > 600


def updater():
    """Installe le script de mise à jour qui attend la fin des lectures, puis vérifie toutes les heures
    si une nouvelle version attend (elle est installée seulement quand rien n'est en cours)"""
    try:
        cur = open("/opt/tvlibre/update.sh").read() if os.path.exists("/opt/tvlibre/update.sh") else None
        if cur is not None and cur != UPDATE_SH:
            with open("/opt/tvlibre/update.sh", "w") as f:
                f.write(UPDATE_SH)
            os.chmod("/opt/tvlibre/update.sh", 0o755)
            log("script de mise à jour remplacé (reporté pendant les lectures)")
    except Exception as e:
        log("script de mise à jour :", e)
    while True:
        time.sleep(3600)
        if relay_idle() and os.path.exists("/opt/tvlibre/update.sh"):
            subprocess.run(["systemctl", "start", "--no-block", "tvlibre-update.service"], capture_output=True, timeout=20)


# ---------------------------------------------------------------- télé en HDMI : installation, mises à jour, Wi-Fi
#
# Le relais installe lui-même l'interface télé (dossier tv/ du dépôt) dans /opt/tvlibre-tv, la tient à jour
# (vérification toutes les heures, jamais pendant une lecture) et la lance au démarrage. Cohabitation avec
# d'autres projets sur le Raspberry (Pi-hole…) : aucun port partagé (relais 8090, télécommande 8091), services
# séparés, mémoire bornée, priorité à la lecture télé, aucun réglage DNS ou réseau du système modifié.

TV_DIR = "/opt/tvlibre-tv"
TV_LOG = "/var/log/tvlibre-tv-install.log"
TV_REPO = "https://codeload.github.com/Agly00/tvlibre/tar.gz/refs/heads/main"
TV_DEPS_VERSION = "6"           # change → dépendances réinstallées
TV_PYSIDE = "PySide6-Essentials"     # pip choisit la plus récente compatible (Bookworm : ≤ 6.7 ; Trixie : 6.8 et plus)
TV_APT = ["libmpv2", "python3-venv", "cec-utils", "v4l-utils", "libegl1", "libgles2", "libgbm1", "libdrm2",
          "libxkbcommon0", "libfontconfig1", "libfreetype6", "libdbus-1-3", "libglib2.0-0", "libinput10",
          "libmtdev1", "libts0", "libts0t64", "libglib2.0-0t64", "fonts-inter", "fonts-dejavu-core",
          # pilotes graphiques Mesa (sans eux : « Could not initialize egl display »)
          "libegl-mesa0", "libgl1-mesa-dri", "mesa-libgallium", "libgbm1", "libdrm-common",
          # Qt de Debian (les roues pip de PySide6 n'ont pas libQt6EglFsKmsGbmSupport : pas d'image en HDMI sans bureau)
          "qt6-qpa-plugins", "python3-pyside6.qtcore", "python3-pyside6.qtgui", "python3-pyside6.qtqml",
          "python3-pyside6.qtquick", "python3-pyside6.qtopengl", "qml6-module-qtquick", "qml6-module-qtquick-window",
          "qml6-module-qtqml-workerscript",
          # Affichage par un gestionnaire d'écran minimal (cage) : mpv à part, en fenêtre sous l'interface (1.13.0 ;
          # mpv dessiné dans Qt branché sur l'écran laissait un fichier ouvert par image et saccadait)
          "cage", "seatd", "wlr-randr", "mpv", "qt6-wayland",
          "grim"]          # sonde de sortie : capture de l'image envoyée à la télé

BLACKBOX_UNIT = """[Unit]
Description=TV Libre : boîte noire de l'affichage
After=tvlibre-tv.service

[Service]
Environment=QT_QPA_PLATFORM=offscreen
ExecStart=/opt/tvlibre-tv/venv/bin/python /opt/tvlibre-tv/boite_noire.py
Restart=always
RestartSec=5
Nice=5
CPUQuota=40%
MemoryMax=300M

[Install]
WantedBy=multi-user.target
"""

TV_UNIT = """[Unit]
Description=TV Libre sur la télé (HDMI)
After=network-online.target tvlibre-relay.service systemd-user-sessions.service seatd.service
Wants=network-online.target seatd.service
# L'écran est à l'app : pas d'invite de connexion sur la console de la télé
Conflicts=getty@tty1.service

[Service]
Environment=HOME=/root
RuntimeDirectory=tvlibre-tv
RuntimeDirectoryMode=0700
# La télécommande de la télé (HDMI-CEC) : le Raspberry se déclare lecteur, la télé lui transmet les touches
ExecStartPre=-/bin/sh -c 'for d in /dev/cec*; do /usr/bin/cec-ctl -d "$d" --playback --osd-name "TV Libre" --vendor-id 0x001582 -S >/dev/null; done'
# run.sh : gestionnaire d'écran (cage) + mpv à part ; ancien affichage direct si /etc/tvlibre/affichage contient eglfs
ExecStart=/bin/sh /opt/tvlibre-tv/run.sh
Restart=always
RestartSec=5
# Priorité à l'image et au son sur les autres projets du Raspberry ; mémoire bornée
Nice=-5
CPUWeight=400
IOWeight=400
MemoryMax=2500M
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
"""


def _mask(t):
    """Journaux montrés hors du Raspberry : jamais d'identifiant ni de mot de passe IPTV"""
    t = re.sub(r"/(live|movie|series|timeshift)/[^/\s]+/[^/\s]+/", r"/\1/***/***/", t)
    t = re.sub(r"tok_[^/\s'\"]+", "tok_***", t)          # (jeton Netplus)
    return re.sub(r"(username|password|token)=[^&\s\"']+", r"\1=***", t)


class TvInstaller:
    def __init__(self):
        self.step = "en attente"
        self.error = None
        self.running = False
        self.installed = None
        self.lock = threading.Lock()

    def note(self, msg):
        self.step = msg
        log("télé :", msg)
        try:
            with open(TV_LOG, "a") as f:
                f.write(time.strftime("%F %T ") + msg + "\n")
        except OSError:
            pass

    def run(self, cmd, timeout=1800):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"})
        if r.returncode != 0:
            raise RuntimeError("%s : %s" % (" ".join(cmd[:3]), (r.stderr or r.stdout)[-300:].strip()))
        return r.stdout

    def describe(self):
        tail = []
        try:
            tail = open(TV_LOG).read().splitlines()[-25:]
        except OSError:
            pass
        return {"step": self.step, "error": self.error, "running": self.running,
                "installed": self.installed or self._read_marker("version"),
                "service": sh(["systemctl", "is-active", "tvlibre-tv.service"]),
                "enabled": sh(["systemctl", "is-enabled", "tvlibre-tv.service"]),
                "hdmi": self.hdmi_status(), "wifi": wifi_status(), "log": tail}

    @staticmethod
    def _read_marker(name):
        try:
            return open(os.path.join(TV_DIR, "." + name)).read().strip()
        except OSError:
            return None

    @staticmethod
    def hdmi_status():
        out = {}
        for d in sorted(os.listdir("/sys/class/drm")) if os.path.isdir("/sys/class/drm") else []:
            if "HDMI" in d:
                try:
                    out[d] = open("/sys/class/drm/%s/status" % d).read().strip()
                except OSError:
                    pass
        return out

    def loop(self):
        time.sleep(30)
        while True:
            self.check()
            # échec (réseau, DNS : vu le 29/11 à 22:23) : nouvel essai dans 2 min, pas dans une heure
            time.sleep(120 if self.error else 3600)

    def check(self, force=False):
        with self.lock:
            if self.running:
                return
            self.running = True
        try:
            self._check(force)
            self.error = None
        except Exception as e:
            self.error = str(e)[:300]
            self.note("échec : " + self.error)
        finally:
            self.running = False

    def _check(self, force):
        data = urllib.request.urlopen(TV_REPO, timeout=180).read()
        files = {}
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for m in tar.getmembers():
                parts = m.name.split("/", 2)
                if not m.isfile() or len(parts) < 3 or parts[1] != "tv":
                    continue
                rel = parts[2]
                if ".." in rel.split("/") or rel.startswith("/") or rel.startswith("shots/") or "__pycache__" in rel:
                    continue
                files[rel] = tar.extractfile(m).read()
        if "tvlibre_tv.py" not in files:
            raise RuntimeError("dossier tv/ introuvable dans le dépôt")
        digest = hashlib.sha256(b"".join(k.encode() + b"\0" + files[k] for k in sorted(files))).hexdigest()[:12]
        deps_ok = self._read_marker("deps") == TV_DEPS_VERSION and os.path.exists(TV_DIR + "/venv/bin/python")
        def on_disk_ok():
            # Fichiers réellement présents et identiques (une coupure de courant pendant la copie peut les laisser vides)
            for rel, b in files.items():
                try:
                    with open(os.path.join(TV_DIR, rel), "rb") as f:
                        if f.read() != b:
                            return False
                except OSError:
                    return False
            return True
        if not force and deps_ok and self._read_marker("version") == digest and on_disk_ok():
            self.installed = digest
            self.ensure_service(start=False)
            self.step = "à jour (%s)" % digest
            return
        if not deps_ok:
            self.install_deps()
        # Copie (dossier neuf puis échange : jamais de fichiers à moitié écrits)
        new = TV_DIR + "/.new"
        shutil.rmtree(new, ignore_errors=True)
        for rel, b in files.items():
            dst = os.path.join(new, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as f:
                f.write(b)
                f.flush()
                os.fsync(f.fileno())
        for rel in list(files) + ["qml"]:
            top = rel.split("/")[0]
            src, dst = os.path.join(new, top), os.path.join(TV_DIR, top)
            if not os.path.exists(src):
                continue
            if os.path.isdir(dst):
                shutil.rmtree(dst)
            elif os.path.exists(dst):
                os.remove(dst)
            shutil.move(src, dst)
        shutil.rmtree(new, ignore_errors=True)
        os.sync()                                   # tout est sur la carte avant de noter la version
        with open(TV_DIR + "/.version", "w") as f:
            f.write(digest)
            f.flush()
            os.fsync(f.fileno())
        self.installed = digest
        self.note("interface télé copiée (%s)" % digest)
        self.ensure_service(start=True)

    def install_deps(self):
        self.note("installation des paquets (10 à 20 min la première fois)")
        os.makedirs(TV_DIR, exist_ok=True)
        self.run(["apt-get", "update"], timeout=900)
        missing = []
        for pkg in TV_APT:
            try:
                self.run(["apt-get", "install", "-y", "--no-install-recommends", pkg], timeout=900)
            except Exception:
                missing.append(pkg)
        if missing:
            self.note("paquets absents (sans gravité s'il s'agit de polices) : " + ", ".join(missing))
        # Environnement Python qui voit le Qt de Debian ; l'ancien (PySide6 de pip) est remplacé
        cfg = TV_DIR + "/venv/pyvenv.cfg"
        if os.path.exists(cfg) and "include-system-site-packages = true" not in open(cfg).read():
            shutil.rmtree(TV_DIR + "/venv", ignore_errors=True)
        if not os.path.exists(TV_DIR + "/venv/bin/python"):
            self.run(["python3", "-m", "venv", "--system-site-packages", TV_DIR + "/venv"], timeout=300)
        self.note("installation de mpv pour Python (Qt : paquets Debian)")
        self.run([TV_DIR + "/venv/bin/pip", "install", "--no-cache-dir", "python-mpv"], timeout=1200)
        self.run([TV_DIR + "/venv/bin/python", "-c", "import PySide6.QtQuick, PySide6.QtOpenGL, mpv"], timeout=120)
        self.check_libs()
        os.sync()
        with open(TV_DIR + "/.deps", "w") as f:
            f.write(TV_DEPS_VERSION)
        self.note("paquets installés")

    def check_libs(self):
        """Bibliothèques manquantes pour l'affichage plein écran de Qt (noté dans le journal d'installation)"""
        import glob
        miss = set()
        sos = glob.glob("/usr/lib/*/qt6/plugins/egldeviceintegrations/libqeglfs-kms-integration.so") + \
              glob.glob("/usr/lib/*/qt6/plugins/platforms/libqeglfs.so")
        if not sos:
            miss.add("greffons eglfs de Qt (qt6-qpa-plugins)")
        for so in sos:
            for l in sh(["ldd", so], timeout=20).splitlines():
                if "not found" in l:
                    miss.add(l.split()[0])
        if not glob.glob("/usr/lib/*/qt6/plugins/platforms/libqwayland*.so"):
            miss.add("greffon wayland de Qt (qt6-wayland)")
        for exe in ("cage", "seatd-launch", "wlr-randr", "mpv"):
            if not shutil.which(exe):
                miss.add(exe + " (sans lui : ancien affichage direct)")
        self.note("bibliothèques manquantes pour l'écran : " + ", ".join(sorted(miss)) if miss else "bibliothèques de l'écran : toutes présentes")

    def ensure_blackbox(self, restart):
        """Boîte noire de l'affichage : service à part, enregistre en continu et note chaque coupure à la sortie"""
        unit = "/etc/systemd/system/tvlibre-boite-noire.service"
        cur = open(unit).read() if os.path.exists(unit) else None
        if cur != BLACKBOX_UNIT:
            with open(unit, "w") as f:
                f.write(BLACKBOX_UNIT)
            subprocess.run(["systemctl", "daemon-reload"], capture_output=True, timeout=60)
            subprocess.run(["systemctl", "enable", "tvlibre-boite-noire.service"], capture_output=True, timeout=60)
            restart = True
        try:
            w = "/usr/local/bin/boitenoire"
            txt = "#!/bin/sh\nexec /opt/tvlibre-tv/venv/bin/python /opt/tvlibre-tv/boite_noire.py --resume \"$@\"\n"
            if not os.path.exists(w) or open(w).read() != txt:
                with open(w, "w") as f:
                    f.write(txt)
                os.chmod(w, 0o755)
        except OSError:
            pass
        if restart or sh(["systemctl", "is-active", "tvlibre-boite-noire.service"]) != "active":
            subprocess.run(["systemctl", "restart", "tvlibre-boite-noire.service"], capture_output=True, timeout=60)

    def ensure_service(self, start):
        changed = False
        os.makedirs("/etc/tvlibre", exist_ok=True)
        if not os.path.exists("/etc/tvlibre/tv.json"):
            fd = os.open("/etc/tvlibre/tv.json", os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"server": "", "username": "", "password": ""}, f)
        if self.write_eglfs():
            changed = True
        self.force_hdmi()
        unit = "/etc/systemd/system/tvlibre-tv.service"
        cur = open(unit).read() if os.path.exists(unit) else None
        if cur != TV_UNIT:
            with open(unit, "w") as f:
                f.write(TV_UNIT)
            subprocess.run(["systemctl", "daemon-reload"], capture_output=True, timeout=60)
            changed = True
        if sh(["systemctl", "is-enabled", "tvlibre-tv.service"]) != "enabled":
            subprocess.run(["systemctl", "enable", "tvlibre-tv.service"], capture_output=True, timeout=60)
            self.note("lancement au démarrage activé")
        try:
            self.ensure_blackbox(restart=start or changed)
        except Exception as e:
            self.note("boîte noire : %s" % e)
        playing = time.time() < Sessions.remote_busy_until or AIRPLAY_RX.active    # (AirPlay : écran prêté)
        if (start or changed) and not playing:
            subprocess.run(["systemctl", "restart", "tvlibre-tv.service"], capture_output=True, timeout=60)
            self.note("interface télé (re)lancée")
        elif sh(["systemctl", "is-active", "tvlibre-tv.service"]) != "active" and not playing:
            subprocess.run(["systemctl", "start", "tvlibre-tv.service"], capture_output=True, timeout=60)

    @staticmethod
    def hdmi_port():
        """(carte, n° de prise) où la télé est vraiment branchée : celle qui a des données EDID. La sortie forcée
        dans cmdline.txt paraît « branchée » sans télé derrière ; le Raspberry 4 a deux prises (HDMI-A-1 près de
        l'alimentation, HDMI-A-2 à côté)."""
        card, found = None, None
        if os.path.isdir("/sys/class/drm"):
            for d in sorted(os.listdir("/sys/class/drm")):
                m = re.match(r"(card\d+)-HDMI-A-(\d)$", d)
                if not m:
                    continue
                card = card or m.group(1)
                try:
                    # (fichier de sysfs : sa taille annoncée est 0, il faut le lire)
                    with open(os.path.join("/sys/class/drm", d, "edid"), "rb") as f:
                        edid = len(f.read())
                except OSError:
                    edid = 0
                if edid > 0 and found is None:
                    card, found = m.group(1), int(m.group(2))
        if found is not None:                       # dernière prise où la télé a été vue (télé éteinte : rien d'annoncé)
            try:
                open("/etc/tvlibre/hdmi-port", "w").write("%s %d\n" % (card, found))
            except OSError:
                pass
        else:
            try:
                c, n = open("/etc/tvlibre/hdmi-port").read().split()
                card, found = c, int(n)
            except Exception:
                pass
        return card or "card1", found

    def write_eglfs(self):
        card, port = self.hdmi_port()
        if port is None:                            # télé jamais vue et éteinte : on ne touche pas au réglage (30/11 :
            return False                            #  bascule sur la prise 1, vide, écran du Pi resté sur le démarrage)
        # 1080p à 50 Hz : les chaînes européennes sont en 25/50 images/s ; à 60 Hz, une image sur deux restait
        # affichée 3 rafraîchissements au lieu de 2 (saccades visibles, 18 images affichées sur 25)
        outs = [{"name": "HDMI%d" % n, "mode": "1920x1080@50" if n == port else "off"} for n in (1, 2)]
        cfg = {"device": "/dev/dri/%s" % card, "hwcursor": False, "outputs": outs}
        txt = json.dumps(cfg, indent=1)
        p = "/etc/tvlibre/eglfs.json"
        if not os.path.exists(p) or open(p).read() != txt:
            with open(p, "w") as f:
                f.write(txt)
            self.note("écran sur la prise HDMI %d" % port)
            return True
        return False

    def force_hdmi(self):
        """Sortie HDMI en 1080p même si la télé n'est pas branchée au démarrage (sinon l'écran reste noir
        quand on la branche ensuite), sur la prise où la télé a été vue. Pris en compte au prochain redémarrage."""
        _card, port = self.hdmi_port()
        for p in ("/boot/firmware/cmdline.txt", "/boot/cmdline.txt"):
            if not os.path.exists(p):
                continue
            line = open(p).read().strip()
            # prise forcée « branchée » sans imposer de mode (le 1080p ne tient pas sur la liaison d'Agly ; un mode
            # écrit ici est refusé par le pilote, « User-defined mode not supported ») : mpv choisit le 720p50
            if port is None:
                return
            want = "video=HDMI-A-%d:D" % port
            if want in line.split():
                return
            if not os.path.exists(p + ".avant-tvlibre"):
                shutil.copy(p, p + ".avant-tvlibre")
            line = " ".join(t for t in line.split() if not t.startswith("video=HDMI-A-")) + " " + want
            with open(p, "w") as f:
                f.write(line + "\n")
                f.flush()
                os.fsync(f.fileno())
            self.note("sortie HDMI %d en 1080p forcée (au prochain redémarrage)" % (port or 1))
            return


TV_INSTALL = TvInstaller()


# ---------------------------------------------------------------- récepteur AirPlay (UxPlay)
# Le Pi apparaît comme « TV Libre » dans la liste AirPlay (AirFling, Safari…). 29/11 : UxPlay affichait lui-même la
# vidéo et prenait l'écran au démarrage du Pi, avant l'app télé. 28/12 : UxPlay modifié (tv/airplay/) n'affiche rien,
# il transmet l'adresse de la vidéo et les commandes à l'app télé (port 8091), qui garde toujours l'écran.
# Arrêt : touch /etc/tvlibre/airplay-off

AIRPLAY_COMMIT = "026f9ba0a59d41002958e32f594c50d4be12c687"
AIRPLAY_APT = ["cmake", "g++", "make", "patch", "pkg-config", "libplist-dev", "libssl-dev", "libavahi-compat-libdnssd-dev",
               "libgstreamer1.0-dev", "libgstreamer-plugins-base1.0-dev", "gstreamer1.0-plugins-base", "avahi-daemon"]
AIRPLAY_UNIT = "/etc/systemd/system/tvlibre-airplay.service"
AIRPLAY_DIR = "/opt/tvlibre-airplay"
AIRPLAY_OFF = "/etc/tvlibre/airplay-off"


class AirPlayReceiver:
    active = False                         # (l'écran n'est plus jamais prêté)

    def __init__(self):
        self.state = "pas encore installé"

    def describe(self):
        return {"etat": self.state, "session": False}

    UNIT = """[Unit]
Description=TV Libre : récepteur AirPlay (UxPlay, sans affichage)
After=network-online.target avahi-daemon.service
Wants=network-online.target

[Service]
ExecStart=%s/uxplay -n "TV Libre" -nh -d 1 -ext 8091 -vs 0 -as 0 -p 7000
Environment=LANG=fr_FR.UTF-8 HOME=/var/lib/tvlibre-airplay
DynamicUser=yes
StateDirectory=tvlibre-airplay
ProtectHome=yes
NoNewPrivileges=yes
Restart=always
RestartSec=5
MemoryMax=200M

[Install]
WantedBy=multi-user.target
""" % AIRPLAY_DIR

    @staticmethod
    def _run(cmd, cwd=None, timeout=1800):
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        if r.returncode:
            raise RuntimeError("%s : %s" % (os.path.basename(cmd[0]), (r.stderr or r.stdout).strip()[-160:]))

    def build(self, patch, version):
        """Compilé dans un dossier à part ; le programme en place n'est remplacé qu'à la fin, s'il a réussi"""
        self.state = "installation des outils"
        self._run(["apt-get", "install", "-y", "--no-install-recommends"] + AIRPLAY_APT)
        work = AIRPLAY_DIR + "/.build"
        shutil.rmtree(work, ignore_errors=True)
        os.makedirs(work)
        try:
            self.state = "téléchargement"
            data = urllib.request.urlopen("https://codeload.github.com/FDH2/UxPlay/tar.gz/" + AIRPLAY_COMMIT, timeout=180).read()
            with open(work + "/src.tar.gz", "wb") as f:
                f.write(data)
            self._run(["tar", "xzf", "src.tar.gz", "--strip-components=1"], cwd=work)
            self._run(["patch", "-p1", "-i", patch], cwd=work)
            self.state = "compilation"
            os.makedirs(work + "/b")
            low = ["nice", "-n", "19", "ionice", "-c3"]
            self._run(low + ["cmake", "..", "-DNO_X11_DEPS=ON"], cwd=work + "/b")
            self._run(low + ["make", "-j2"], cwd=work + "/b", timeout=3600)
            os.chmod(work + "/b/uxplay", 0o755)
            os.replace(work + "/b/uxplay", AIRPLAY_DIR + "/uxplay")
            with open(AIRPLAY_DIR + "/version", "w") as f:
                f.write(version)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def ensure(self):
        patch = os.path.join(TV_DIR, "airplay", "uxplay-tvlibre.patch")
        if not os.path.exists(patch):
            self.state = "en attente de l'app télé"
            return False
        version = AIRPLAY_COMMIT[:12] + "-" + hashlib.sha256(open(patch, "rb").read()).hexdigest()[:12]
        try:
            cur = open(AIRPLAY_DIR + "/version").read().strip()
        except OSError:
            cur = ""
        new = cur != version or not os.path.exists(AIRPLAY_DIR + "/uxplay")
        if new:
            if time.time() < Sessions.remote_busy_until:
                self.state = "installation dès que la lecture en cours s'arrête"
                return False
            self.build(patch, version)
            log("AirPlay : récepteur compilé (%s)" % version)
        old = open(AIRPLAY_UNIT).read() if os.path.exists(AIRPLAY_UNIT) else None
        if old != self.UNIT:
            with open(AIRPLAY_UNIT, "w") as f:
                f.write(self.UNIT)
            subprocess.run(["systemctl", "daemon-reload"], capture_output=True, timeout=60)
            new = True
        subprocess.run(["systemctl", "enable", "tvlibre-airplay.service"], capture_output=True, timeout=60)
        if new or sh(["systemctl", "is-active", "tvlibre-airplay"]).strip() != "active":
            subprocess.run(["systemctl", "restart", "tvlibre-airplay.service"], capture_output=True, timeout=60)
            log("AirPlay : récepteur « TV Libre » (re)lancé, sans affichage")
        self.state = "prêt"
        return True

    def loop(self):
        time.sleep(90)                     # après l'installation de l'app télé
        fails = 0
        while True:
            wait = 300
            try:
                if os.path.exists(AIRPLAY_OFF):
                    subprocess.run(["systemctl", "disable", "--now", "tvlibre-airplay.service"], capture_output=True, timeout=60)
                    self.state = "arrêté (%s)" % AIRPLAY_OFF
                elif not self.ensure():
                    wait = 60
                else:
                    fails = 0
            except Exception as e:
                fails += 1
                self.state = "échec : %s" % str(e)[:180]
                log("AirPlay : " + self.state)
                wait = min(6 * 3600, 600 * 2 ** fails)
            time.sleep(wait)


AIRPLAY_RX = AirPlayReceiver()

# Annonce sur le réseau local, pour AirFling (28/12) : la télé apparaît dans sa liste d'appareils
CAST_SERVICE = """<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group><name>TV Libre</name>
<service protocol="ipv4"><type>_tvlibre._tcp</type><port>8091</port></service></service-group>
"""


def announce_cast(path="/etc/avahi/services/tvlibre.service"):
    try:
        if os.path.isdir(os.path.dirname(path)) and (not os.path.exists(path) or open(path).read() != CAST_SERVICE):
            with open(path + ".tmp", "w") as f:
                f.write(CAST_SERVICE)
            os.chmod(path + ".tmp", 0o644)
            os.replace(path + ".tmp", path)          # (avahi relit ce dossier de lui-même)
            log("annonce réseau « TV Libre » posée")
    except OSError as e:
        log("annonce réseau : %s" % e)


# ---------------------------------------------------------------- boîte aux lettres de diagnostic (GitHub)
# Claude dépose une demande dans le dépôt privé tvlibre-diag (requests/<id>.json) ; le relais la relève toutes les
# 20 s, exécute une action de la liste fermée ci-dessous (jamais une commande libre) et dépose le résultat
# (results/<id>.txt). Les incidents de la boîte noire y sont aussi envoyés d'eux-mêmes (incidents/), avec un état
# général toutes les 30 min (etat.txt). Clé d'écriture créée sur le Pi (/etc/tvlibre/diag_key), limitée à ce dépôt.

DIAG_REPO = os.environ.get("TVLIBRE_DIAG_REPO", "git@github.com:Agly00/tvlibre-diag.git")
DIAG_KEY = os.environ.get("TVLIBRE_DIAG_KEY", "/etc/tvlibre/diag_key")
DIAG_DIR = os.environ.get("TVLIBRE_DIAG_DIR", "/var/lib/tvlibre/diag-repo")
MPV_SAFE_KEYS = {"drm-mode", "video-sync", "hwdec", "profile", "interpolation", "tscale", "video-sync-max-video-change",
                 "demuxer-max-bytes", "demuxer-readahead-secs", "cache-secs", "hwdec-extra-frames", "deinterlace",
                 "vd-lavc-threads", "audio-buffer", "drm-draw-plane", "drm-drmprime-video-plane", "gpu-hwdec-interop",
                 "msg-level", "framedrop", "vd-lavc-dr", "opengl-swapinterval", "swapchain-depth", "af"}
SAFE_VAL = re.compile(r"^[A-Za-z0-9@x.:=,_\-\[\]/+ ]{1,120}$")

OUTPUT_PROBE = r"""
import time,re,glob
f=[p for p in glob.glob('/sys/kernel/debug/dri/*/state') if 'plane' in open(p).read()][0]
last={};ch={};t0=time.time()
while time.time()-t0<20:
    for pl,fb in re.findall(r'plane\[\d+\]: (\S+)\n\tcrtc=\S+\n\tfb=(\d+)',open(f).read()):
        if fb!='0' and last.get(pl)!=fb: ch.setdefault(pl,[]).append(time.time()); last[pl]=fb
    time.sleep(0.004)
for pl,ts in ch.items():
    g=[b-a for a,b in zip(ts,ts[1:])]
    if len(g)<5: continue
    print(pl,'images/s %.1f'%(len(g)/20),'trous>80ms',sum(x>0.08 for x in g),'plus long %.0f ms'%(max(g)*1000))
"""


LAYERS_PROBE = r"""
import ctypes,fcntl,glob,os,re,struct,time
def IOWR(nr,size): return (3<<30)|(size<<16)|(0x64<<8)|nr
def fmt(v): return struct.pack('<I',v).decode('ascii','replace')
out=[]
for card in sorted(glob.glob('/dev/dri/card*')):
    try: fd=os.open(card,os.O_RDWR)
    except OSError as e: out.append('%s : %s'%(card,e)); continue
    try:
        fcntl.ioctl(fd,(1<<30)|(16<<16)|(0x64<<8)|0x0d,struct.pack('QQ',2,1))   # plans universels
        res=bytearray(struct.pack('QI4x',0,0)); fcntl.ioctl(fd,IOWR(0xB5,16),res,True)
        n=struct.unpack('QI4x',res)[1]
        if not n: continue
        ids=(ctypes.c_uint32*n)(); res=bytearray(struct.pack('QI4x',ctypes.addressof(ids),n)); fcntl.ioctl(fd,IOWR(0xB5,16),res,True)
        out.append('%s : %d plans'%(card,n))
        for pid in ids:
            b=bytearray(struct.pack('6IQ',pid,0,0,0,0,0,0)); fcntl.ioctl(fd,IOWR(0xB6,32),b,True)
            c=struct.unpack('6IQ',b)[5]; fm=(ctypes.c_uint32*c)()
            b=bytearray(struct.pack('6IQ',pid,0,0,0,0,c,ctypes.addressof(fm))); fcntl.ioctl(fd,IOWR(0xB6,32),b,True)
            out.append('  plan %d : %s'%(pid,' '.join(sorted(set(fmt(x) for x in fm if fmt(x) in ('AR24','XR24','AB24','XB24','RA24','BA24','AR30','XR30'))))))
    except OSError as e: out.append('%s : %s'%(card,e))
    finally: os.close(fd)
print('\n'.join(out))
st=[p for p in glob.glob('/sys/kernel/debug/dri/*/state') if 'plane' in open(p).read()][0]
seen=set(); t0=time.time()
while time.time()-t0<90:
    txt=open(st).read()
    blocks=[b for b in re.split(r'(?=plane\[)',txt) if b.startswith('plane[') and 'fb=0' not in b.split('\n')[2]]
    key=tuple(re.sub(r'fb=\d+','',b) for b in blocks)
    if len(blocks)>=2 and key not in seen:
        seen.add(key); print('--- couches actives (%.1f s) ---'%(time.time()-t0))
        for b in blocks: print('\n'.join(l for l in b.strip().split('\n') if re.search(r'plane\[|crtc=|format|zpos|alpha|blend|crtc-pos|src-pos|normalized',l)))
    time.sleep(0.2)
if not seen: print('aucun moment avec 2 couches actives en 90 s (afficher le bandeau ou le volume pendant le relevé)')
"""


def mask_secrets(txt):
    txt = re.sub(r"/(live|movie|series|timeshift)/[^/\s]+/[^/\s]+/", r"/\1/***/***/", txt)
    return re.sub(r"(username|password)=[^&\s]+", r"\1=***", txt)


class DiagMailbox:
    def __init__(self):
        self.state = "pas de clé"
        self.sent = set()
        self.last_status = 0

    def git(self, *args, timeout=60):
        env = dict(os.environ, GIT_SSH_COMMAND="ssh -i %s -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new "
                                               "-o UserKnownHostsFile=/etc/tvlibre/diag_known_hosts" % DIAG_KEY)
        r = subprocess.run(["git", "-C", DIAG_DIR] + list(args), capture_output=True, text=True, timeout=timeout, env=env)
        return r.returncode, (r.stdout + r.stderr).strip()

    def ensure(self):
        if not shutil.which("git"):
            subprocess.run(["apt-get", "install", "-y", "--no-install-recommends", "git"], capture_output=True, timeout=900)
        if not os.path.exists(DIAG_KEY):
            subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-C", "tvlibre-pi", "-f", DIAG_KEY],
                           capture_output=True, timeout=30)
            log("diagnostic : clé créée (à ajouter au dépôt tvlibre-diag) : sudo cat %s.pub" % DIAG_KEY)
        if not os.path.isdir(os.path.join(DIAG_DIR, ".git")):
            os.makedirs(DIAG_DIR, exist_ok=True)
            subprocess.run(["git", "init", "-q", "-b", "main", DIAG_DIR], capture_output=True, timeout=30)
            self.git("remote", "add", "origin", DIAG_REPO)
            self.git("config", "user.name", "Pi TV Libre")
            self.git("config", "user.email", "pi@tvlibre.local")
        rc, out = self.git("fetch", "-q", "origin")
        if rc != 0:
            self.state = "dépôt inaccessible (clé ajoutée au dépôt ?) : " + out[-120:]
            return False
        rc, _ = self.git("rev-parse", "--verify", "-q", "origin/main")
        if rc == 0:
            self.git("checkout", "-q", "-B", "main", "origin/main")
            self.git("reset", "-q", "--hard", "origin/main")
        self.state = "prêt"
        return True

    def run_action(self, req):
        a = str(req.get("action", ""))
        arg = req.get("arg")
        if a == "tvdiag":
            return sh(["/usr/local/bin/tvdiag"], timeout=90)
        if a == "boitenoire":
            return sh(["/usr/local/bin/boitenoire"], timeout=60)
        if a == "boitenoire_detail":
            return sh(["/usr/local/bin/boitenoire", "--detail", str(int(arg or 1))], timeout=60)
        if a == "journal":
            return sh(["journalctl", "-u", "tvlibre-tv", "--since", "-%d min" % min(120, int(arg or 10)), "--no-pager"],
                      timeout=60)[-60000:]
        if a == "journal_relais":
            return sh(["journalctl", "-u", "tvlibre-relay", "--since", "-%d min" % min(120, int(arg or 10)),
                       "--no-pager"], timeout=60)[-30000:]
        if a == "journal_airplay":
            return sh(["journalctl", "-u", "tvlibre-airplay", "--since", "-%d min" % min(120, int(arg or 15)),
                       "--no-pager", "-o", "short"], timeout=60)[-60000:]
        if a == "dmesg":
            return sh(["dmesg", "-T"], timeout=30)[-20000:]
        if a == "diag_vpn":
            out = "=== nordvpn status ===\n" + sh(["nordvpn", "status"], timeout=20)
            out += "\n=== nordvpn settings ===\n" + sh(["nordvpn", "settings"], timeout=20)
            out += "\n=== ip rule ===\n" + sh(["ip", "rule"])
            out += "\n=== routes ===\n" + sh(["ip", "-4", "route", "show", "table", "all"])[:3000]
            out += "\n=== pare-feu (extrait) ===\n" + "\n".join(l for l in sh(["iptables", "-S"], timeout=20).splitlines()
                                                                if "192.168" in l or "DROP" in l or "-P " in l)[:4000]
            out += "\n=== ping box ===\n" + sh(["ping", "-c", "3", "-W", "2", "192.168.0.1"], timeout=15)
            return out
        if a == "journal_wifi":
            # coupures vues par NetworkManager et wpa_supplicant (qui coupe, avec quel code), bornes visibles, lien
            out = sh(["journalctl", "-u", "NetworkManager", "-u", "wpa_supplicant", "--since",
                      "-%d min" % min(240, int(arg or 30)), "--no-pager"], timeout=60)[-40000:]
            out += "\n\n=== lien ===\n" + sh(["iw", "dev", "wlan0", "link"])
            out += "\n=== pays ===\n" + sh(["iw", "reg", "get"])[:600]
            out += "\n=== bornes visibles ===\n" + sh(["nmcli", "-f", "BSSID,SSID,CHAN,FREQ,RATE,SIGNAL,SECURITY,ACTIVE",
                                                       "device", "wifi", "list"], timeout=30)
            return out
        if a == "journal_precedent":
            # ce qui s'est passé avant le dernier redémarrage (noyau, relais, app télé) et le carnet du réseau
            n = str(min(800, int(arg or 200)))
            out = ["--- démarrages ---", sh(["journalctl", "--list-boots", "--no-pager"], timeout=20)[-1500:]]
            for title, extra in (("noyau", ["-k"]), ("relais", ["-u", "tvlibre-relay"]), ("app télé", ["-u", "tvlibre-tv"])):
                out += ["--- %s (démarrage précédent, fin) ---" % title,
                        sh(["journalctl", "-b", "-1", "-n", n, "--no-pager", "-o", "short-iso"] + extra, timeout=60)]
            try:
                out += ["--- carnet du réseau ---", open(NET_LOG).read()[-6000:]]
            except OSError:
                out += ["--- carnet du réseau : vide ---"]
            return _mask("\n".join(out))[-60000:]
        if a == "etat":
            return sh(["curl", "-s", "-m", "5", "http://127.0.0.1:8091/state"], timeout=10)
        if a == "sonde":
            return sh(["curl", "-s", "-m", "10", "http://127.0.0.1:8091/sonde/brut"], timeout=15)[-30000:]
        if a == "mpv_prop" and re.match(r"^[a-z0-9\-/]{1,60}$", str(arg or "")):
            q = json.dumps({"command": ["get_property", arg]}) + "\n"
            try:
                c = socket.socket(socket.AF_UNIX)
                c.settimeout(3)
                c.connect("/run/tvlibre-tv/tvlibre-mpv.sock")
                c.sendall(q.encode())
                return c.recv(65536).decode("utf-8", "replace")
            except OSError as e:
                return "erreur : %s" % e
        if a == "cec_bilan":
            # Bilan HDMI-CEC en lecture seule : identité de l'adaptateur du Pi, puis inventaire du réseau
            # (chaque appareil interrogé : type, fabricant, version du protocole, nom, alimentation)
            out = ["écoute en cours : " + CEC_LISTEN_MODE[0]]
            for d in sorted(glob.glob("/dev/cec*")):
                st = sh(["cec-ctl", "-d", d], timeout=10) or ""
                if re.search(r"Physical Address\s*:\s*f\.f\.f\.f", st):
                    continue
                keep = [l.rstrip() for l in st.splitlines()
                        if re.search(r"Driver|Adapter|Capabilities|Monitor|Physical|Logical|CEC Version|Vendor|OSD|Device Type|Primary|All Device|RC TV|Features|Address Mask", l)]
                out.append("== adaptateur %s" % d)
                out += ["  " + l.strip() for l in keep[:40]]
                topo = sh(["cec-ctl", "-d", d, "-S"], timeout=60) or ""
                out.append("== inventaire du réseau (%s)" % d)
                i = topo.find("System Information")
                out += ["  " + l.rstrip() for l in (topo[i:] if i >= 0 else topo).splitlines() if l.strip()][:120]
            return "\n".join(out)
        if a == "cec_captures":
            fs = sorted(glob.glob(os.path.join(CEC_CAP_DIR, "veille-*.txt")))
            if not fs:
                return "aucune mise en veille captée pour l'instant"
            return "%d capture(s) ; la dernière :\n%s" % (len(fs), open(fs[-1]).read()[-6000:])
        if a == "vpn_changer":
            old, new = _vpn_switch()
            PANNE["last_switch"] = time.time()
            return "serveur VPN %s → %s" % (old, new)
        if a == "logos_garder":
            n = logo_prefetch()
            return "logos : %s (détail dans le journal du relais)" % ("grille indisponible" if n is None else "%d nouveaux" % n)
        if a == "logos":
            # logos des chaînes (Xtream) : quelques-uns téléchargés depuis le Pi, réponse exacte de chaque site
            try:
                cfg = json.load(open("/etc/tvlibre/tv.json"))
                q = urllib.parse.urlencode({"username": cfg["username"], "password": cfg["password"], "action": "get_live_streams"})
                req = urllib.request.Request(cfg["server"].rstrip("/") + "/player_api.php?" + q, headers={"User-Agent": "VLC/3.0.21 LibVLC/3.0.21"})
                sts = json.loads(urllib.request.urlopen(req, timeout=40).read())
            except Exception as e:
                return "liste des chaînes indisponible : %s" % mask_secrets(str(e))[:150]
            hosts = {}
            for st in sts:
                u = st.get("stream_icon") or ""
                h = urllib.parse.urlparse(u).hostname
                if h:
                    hosts.setdefault(h, []).append(u)
            out = ["%d chaînes, logos sur %d sites ; les plus fréquents :" % (len(sts), len(hosts))]
            for h, us in sorted(hosts.items(), key=lambda kv: -len(kv[1]))[:6]:
                u = us[0]
                for label, cmd in (("curl", ["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code} %{http_version} %{time_total}s", "--max-time", "10", u]),
                                   ("curl http1.1", ["curl", "-sS", "--http1.1", "-o", "/dev/null", "-w", "%{http_code} %{time_total}s", "--max-time", "10", u])):
                    r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
                    out.append("  %s (%d logos) · %s : %s %s" % (h, len(us), label, r.stdout.strip(), r.stderr.strip()[:80]))
            return "\n".join(out)
        if a == "cec_essai":
            # Essais d'extinction de la télé (HDMI-CEC), une variante par appel, avec l'état d'alimentation de la
            # télé lu avant et 4 s après (sa propre réponse) : on garde celle qui l'éteint
            v = str(arg or "1")
            out = []
            for d in sorted(glob.glob("/dev/cec*")):
                st = sh(["cec-ctl", "-d", d], timeout=8) or ""
                m = re.search(r"Physical Address\s*:\s*(\S+)", st)
                if not m or m.group(1) in ("f.f.f.f", "15.15.15.15"):
                    continue
                pa = m.group(1)

                def pw():
                    r = sh(["cec-ctl", "-d", d, "--to", "0", "--give-device-power-status"], timeout=8) or ""
                    mm = re.search(r"pwr-state:\s*(\S+)", r)
                    return mm.group(1) if mm else "pas de réponse"
                out.append("%s (%s) · télé avant : %s" % (d, pa, pw()))
                seqs = {
                    "1": [["--to", "15", "--inactive-source", "phys-addr=" + pa], ["--to", "15", "--standby"]],
                    "2": [["--to", "0", "--user-control-pressed", "ui-cmd=power-off-function"], ["--to", "0", "--user-control-released"]],
                    "3": [["--to", "0", "--user-control-pressed", "ui-cmd=power"], ["--to", "0", "--user-control-released"]],
                    "4": [["--playback", "--osd-name", "Apple TV", "--vendor-id", "0x0010fa"], ["--to", "0", "--set-osd-name", "name=Apple TV"],
                          ["--to", "0", "--standby"]],
                }.get(v, [])
                if v in ("6", "7"):
                    # identité calquée sur l'Apple TV (fabricant Apple, mêmes fonctions), nom « TV Libre » gardé,
                    # puis sa séquence exacte : source active, Standby à tous, 2 s, « alimentation : veille » à tous
                    CEC_PAUSE[0] = time.time() + 120
                    p = CEC_FOLLOWERS.pop(d, None)
                    if p and p.poll() is None:
                        p.terminate()
                    seqs = [["--playback", "--osd-name", "Apple TV" if v == "7" else "TV Libre", "--vendor-id", "0x0010fa", "--rc-src-dev-root",
                             "--rc-src-media-top", "--feat-deck-control"],
                            ["--to", "15", "--active-source", "phys-addr=" + pa]]
                    for args in seqs:
                        r = sh(["cec-ctl", "-d", d] + args, timeout=10) or ""
                        bad = [l.strip() for l in r.splitlines() if re.search(r"Nack|Not Ack|Error|Abort|Timeout|invalid|unrecognized", l, re.I)]
                        out.append("  %s → %s" % (" ".join(args), "; ".join(bad)[:120] or "ok"))
                    vid = re.search(r"Vendor ID\s*:\s*(\S+)", sh(["cec-ctl", "-d", d], timeout=8) or "")
                    out.append("  fabricant annoncé : %s" % (vid.group(1) if vid else "?"))
                    time.sleep(3)
                    seqs = [["--to", "15", "--standby"], None, ["--to", "15", "--report-power-status", "pwr-state=standby"]]
                    for args in seqs:
                        if args is None:
                            time.sleep(2)
                            continue
                        r = sh(["cec-ctl", "-d", d] + args, timeout=10) or ""
                        out.append("  %s → %s" % (" ".join(args), "envoyé"))
                    seqs = []
                if v == "5":
                    # libcec (cec-client, celui de Kodi) : module propre aux télés LG (SIMPLINK) ; répondeur arrêté le temps
                    p = CEC_FOLLOWERS.pop(d, None)
                    if p and p.poll() is None:
                        p.terminate()
                    r = subprocess.run(["cec-client", "-s", "-d", "1", "-t", "p", "-o", "TV Libre", d],
                                       input="standby 0\n", capture_output=True, text=True, timeout=40)
                    lines = [l for l in (r.stdout + r.stderr).splitlines() if re.search(r"standby|LG|SL|vendor|ERROR|>>|<<", l)]
                    out.append("  cec-client → " + " / ".join(x.strip()[:90] for x in lines[-6:]))
                for args in seqs:
                    r = sh(["cec-ctl", "-d", d] + args, timeout=10) or ""
                    bad = [l.strip() for l in r.splitlines() if re.search(r"Nack|Not Ack|Error|Abort|Timeout|invalid", l, re.I)]
                    out.append("  %s → %s" % (" ".join(args), "; ".join(bad)[:120] or "envoyé"))
                    time.sleep(0.3)
                time.sleep(4)
                after = pw()
                out.append("  télé après : %s" % after)
                if v in ("6", "7") and after == "on":
                    sh(["cec-ctl", "-d", d] + CEC_IDENT, timeout=10)                 # sans effet : identité normale
                if v == "4":
                    sh(["cec-ctl", "-d", d] + CEC_IDENT, timeout=10)                 # retour à l'identité normale
            return "\n".join(out) or "aucune prise HDMI-CEC avec télé"
        if a == "hdmi_forcer":
            # prise HDMI de la télé déclarée toujours branchée (720p50), même télé éteinte : mpv ne trouve plus jamais
            # de prise « débranchée » au lancement ; réglage du démarrage du Pi, puis redémarrage (une fois)
            p = "/boot/firmware/cmdline.txt" if os.path.exists("/boot/firmware/cmdline.txt") else "/boot/cmdline.txt"
            try:
                line = open(p).read().strip()
            except OSError as e:
                return "cmdline illisible : %s" % e
            conn = "HDMI-A-2"
            try:
                for o in json.load(open("/etc/tvlibre/eglfs.json")).get("outputs", []):
                    conn = o.get("name") or conn
            except Exception:
                pass
            m = re.match(r"^HDMI-?(\d)$", conn)               # nom eglfs (« HDMI2 ») → nom du noyau (« HDMI-A-2 »)
            if m:
                conn = "HDMI-A-%s" % m.group(1)
            want = "video=%s:D" % conn
            if want in line.split():
                return "déjà en place (%s), rien à faire" % want
            parts = [x for x in line.split() if not re.match(r"video=HDMI", x)] + [want]
            shutil.copy(p, p + ".avant-hdmi")
            with open(p, "w") as f:
                f.write(" ".join(parts) + "\n")
            threading.Thread(target=lambda: (time.sleep(5), force_reboot("prise HDMI forcée « branchée » (%s)" % want)),
                             daemon=True).start()
            return "ajouté : %s (sauvegarde %s.avant-hdmi) ; redémarrage du Pi dans 5 s" % (want, p)
        if a == "netplus":
            # liste Netplus envoyée par le téléphone : présente ? téléchargeable par le Pi ? (hôte seul, jamais le jeton)
            try:
                fb = json.load(open("/etc/tvlibre/tv.json")).get("fallback") or []
            except Exception as e:
                return "configuration illisible : %s" % e
            if not fb:
                return "aucune liste Netplus reçue du téléphone (champ « fallback » vide)"
            out = ["%d liste(s) reçue(s)" % len(fb)]
            for u in fb:
                host = urllib.parse.urlparse(u).hostname
                t0 = time.time()
                try:
                    req = urllib.request.Request(u, headers={"User-Agent": "VLC/3.0.21 LibVLC/3.0.21"})
                    txt = urllib.request.urlopen(req, timeout=25).read().decode("utf-8", "replace")
                    out.append("%s : téléchargée en %.1f s, %d chaînes" % (host, time.time() - t0, txt.count("#EXTINF")))
                    # deux flux de la liste essayés par la route actuelle (VPN) : le serveur les donne-t-il ?
                    urls = [l.strip() for l in txt.splitlines() if l.strip().startswith("http")]
                    hosts = {}
                    for su in urls:
                        hosts.setdefault(urllib.parse.urlparse(su).hostname, su)
                    out.append("hôtes des flux : " + ", ".join("%s (%d)" % (h, sum(1 for x in urls if urllib.parse.urlparse(x).hostname == h))
                                                                for h in list(hosts)[:6]))
                    nps = [x for x in urls if "netplus" in (urllib.parse.urlparse(x).hostname or "")]
                    out.append("IPv6 du Pi : " + (sh(["sh", "-c", "ip -6 addr show scope global | grep -c inet6"], timeout=5) or "0").strip()
                               + " adresse(s) ; " + (sh(["sh", "-c", "getent ahostsv6 viamotionhsi.netplus.ch | head -1"], timeout=10) or "netplus sans IPv6").strip()[:80])
                    for su in nps[:6:2]:
                        for fam in ("-4", "-6"):
                            code = sh(["curl", fam, "-sL", "-o", "/dev/null", "-w", "%{http_code} %{num_redirects} redir. vers %{url_effective}", "--max-time", "8", su], timeout=15)
                            code = re.sub(r"(https?://[^/\s]+)\S*", r"\1", code or "")       # hôte seul, jamais le jeton
                            out.append("  netplus %s (%s) : %s" % (urllib.parse.urlparse(su).path.split("/")[1][:25] if "/" in urllib.parse.urlparse(su).path else "?", fam, (code or "?").strip()))
                    opts = sorted({l.split("=", 1)[0] for l in txt.splitlines() if l.startswith("#EXTVLCOPT")})
                    out.append("options d'en-têtes dans la liste : %s" % (", ".join(opts) or "aucune"))
                    for h, su in list(hosts.items())[:3]:
                        for label, hdr in (("VLC", {"User-Agent": "VLC/3.0.21 LibVLC/3.0.21"}),
                                           ("iPhone", {"User-Agent": "AppleCoreMedia/1.0.0.22B83 (iPhone; U; CPU OS 18_1 like Mac OS X; fr_ch)"}),
                                           ("sans", {})):
                            t1 = time.time()
                            try:
                                r = urllib.request.urlopen(urllib.request.Request(su, headers=hdr), timeout=10)
                                n = len(r.read(65536))
                                out.append("  flux sur %s (%s) : HTTP %d, %d octets en %.1f s" % (h, label, r.status, n, time.time() - t1))
                            except Exception as e:
                                out.append("  flux sur %s (%s) : ÉCHEC (%s)" % (h, label, mask_secrets(str(e))[:120]))
                            if "netplus" not in h:
                                break
                except Exception as e:
                    out.append("%s : ÉCHEC après %.1f s (%s)" % (host, time.time() - t0, mask_secrets(str(e))[:150]))
            out.append("VPN : " + (sh(["nordvpn", "status"], timeout=20) or "?").split("\n")[0])
            return "\n".join(out)
        if a == "synchro_caraibes":
            # test de synchronisation du bouquet Canal+ Caraïbes avec la métropole (télé à l'arrêt, ~50 s par chaîne)
            try:
                r = urllib.request.urlopen("http://127.0.0.1:8091/synchro/lancer", timeout=10).read().decode()
            except urllib.error.HTTPError as e:
                r = e.read().decode("utf-8", "replace")
            except Exception as e:
                r = "lancement impossible : %s" % e
            return "test lancé : %s (résultat avec l'action synchro_resultat)" % r
        if a == "synchro_resultat":
            try:
                d = json.loads(urllib.request.urlopen("http://127.0.0.1:8091/synchro", timeout=10).read())
            except Exception as e:
                return "résultat indisponible : %s" % e
            lines = ["%s · %s" % (d.get("date", ""), d.get("bilan", ""))]
            lines += ["%s : %s (corrélation %s)" % (c["chaine"], c["verdict"], c.get("correlation", "-")) for c in d.get("chaines", [])]
            if d.get("interrompu"):
                lines.append("interrompu : " + d["interrompu"])
            return "\n".join(lines)
        if a == "netplus_noms":
            try:
                d = json.loads(urllib.request.urlopen("http://127.0.0.1:8091/netplus?q=" + urllib.parse.quote(arg or ""), timeout=10).read())
            except Exception as e:
                return "liste Netplus indisponible : %s" % e
            return "\n".join("%s\t%s\t%s" % (r["nom"], r["groupe"], r["pays"]) for r in d) or "aucune chaîne Netplus pour « %s »" % arg
        if a == "grille":
            try:
                d = json.loads(urllib.request.urlopen("http://127.0.0.1:8091/grille", timeout=10).read())
            except Exception as e:
                return "grille indisponible : %s" % e
            lines = []
            for g in d:
                lines.append("## %s (%d)" % (g["groupe"], len(g["chaines"])))
                for c in g["chaines"]:
                    lines.append("%s\t%s\t%d flux%s" % (c["num"], c["nom"], c["flux"], " · Netplus" if c["netplus"] else ""))
            return "\n".join(lines)
        if a == "interface_alpha":
            # dernière image d'interface envoyée à mpv : part des pixels transparents / opaques (lecture seule)
            out = []
            for f in sorted(glob.glob("/dev/shm/tvlibre-ui-*.bgra"), key=os.path.getmtime):
                try:
                    data = open(f, "rb").read()
                    al = data[3::4]
                    n = len(al) or 1
                    out.append("%s : %d octets, modifié il y a %.0f s · alpha 0 : %.1f %% · alpha 255 : %.1f %% · autre : %.1f %%" % (
                        os.path.basename(f), len(data), time.time() - os.path.getmtime(f), 100 * al.count(0) / n,
                        100 * al.count(255) / n, 100 * (n - al.count(0) - al.count(255)) / n))
                except OSError as e:
                    out.append("%s : %s" % (f, e))
            return "\n".join(out) or "aucune image d'interface en mémoire"
        if a == "couches":
            return sh(["python3", "-c", LAYERS_PROBE], timeout=120)
        if a == "releve_sortie":
            return sh(["python3", "-c", OUTPUT_PROBE], timeout=40)
        if a == "mire":
            return sh(["curl", "-s", "-m", "5", "http://127.0.0.1:8091/mire"], timeout=10)
        if a == "relancer_app":
            subprocess.run(["systemctl", "restart", "tvlibre-tv"], capture_output=True, timeout=60)
            return "app relancée"
        if a == "mpv_conf":
            lines = []
            for k, v in (arg or {}).items():
                if k not in MPV_SAFE_KEYS or not SAFE_VAL.match(str(v)):
                    return "refusé : %s=%s (hors liste)" % (k, v)
                lines.append("%s=%s" % (k, v))
            with open("/etc/tvlibre/mpv.conf", "w") as f:
                f.write("\n".join(lines) + "\n")
            subprocess.run(["systemctl", "restart", "tvlibre-tv"], capture_output=True, timeout=60)
            return "mpv.conf :\n" + "\n".join(lines) + "\napp relancée"
        if a == "mpv_conf_suppr":
            try:
                os.remove("/etc/tvlibre/mpv.conf")
            except OSError:
                pass
            subprocess.run(["systemctl", "restart", "tvlibre-tv"], capture_output=True, timeout=60)
            return "mpv.conf supprimé, app relancée"
        if a == "vpn_etat":
            return sh(["nordvpn", "status"], timeout=20)
        if a == "vpn_pays" and str(arg or "").lower() in VPN_COUNTRIES:
            with open("/etc/tvlibre/vpn_pays", "w") as f:
                f.write(str(arg).lower())
            out = sh(["nordvpn", "connect", str(arg).lower()], timeout=90)
            return out + "\n\n" + sh(["nordvpn", "status"], timeout=20)
        if a == "reseau":
            # connexion TCP au serveur IPTV (temps d'établissement), 5 essais, sans rien télécharger
            try:
                host = urllib.parse.urlparse(json.load(open("/etc/tvlibre/tv.json"))["server"]).hostname
            except Exception:
                host = None
            lines = []
            for i in range(5):
                t0 = time.time()
                try:
                    c = socket.create_connection((host, 80), timeout=8)
                    c.close()
                    lines.append("connexion %d : %.0f ms" % (i + 1, (time.time() - t0) * 1000))
                except Exception as e:
                    lines.append("connexion %d : échec après %.1f s (%s)" % (i + 1, time.time() - t0, e))
                time.sleep(1)
            return "\n".join(lines)
        if a == "mise_a_jour":
            subprocess.Popen(["/opt/tvlibre/update.sh", "--force"])
            return "mise à jour lancée"
        return "action inconnue : %s" % a

    def cycle(self):
        if not self.ensure():
            return
        changed = False
        req_dir, res_dir, inc_dir = (os.path.join(DIAG_DIR, d) for d in ("requests", "results", "incidents"))
        for d in (res_dir, inc_dir):
            os.makedirs(d, exist_ok=True)
        for p in sorted(glob.glob(os.path.join(req_dir, "*.json"))):
            rid = os.path.basename(p)[:-5]
            out_p = os.path.join(res_dir, rid + ".txt")
            if os.path.exists(out_p):
                continue
            try:
                req = json.load(open(p))
                t0 = time.time()
                out = self.run_action(req)
                out = "action %s · %s · %.1f s\n\n%s" % (req.get("action"), time.strftime("%d/%m %H:%M:%S"),
                                                         time.time() - t0, mask_secrets(out or ""))
            except Exception as e:
                out = "erreur : %s" % e
            with open(out_p, "w") as f:
                f.write(out)
            changed = True
        # incidents de la boîte noire, envoyés d'eux-mêmes
        for p in sorted(glob.glob("/var/lib/tvlibre/boite-noire/*.json"))[-200:]:
            dst = os.path.join(inc_dir, os.path.basename(p))
            if not os.path.exists(dst):
                try:
                    shutil.copy(p, dst)
                    changed = True
                except OSError:
                    pass
        if time.time() - self.last_status > 1800:
            self.last_status = time.time()
            with open(os.path.join(DIAG_DIR, "etat.txt"), "w") as f:
                f.write(mask_secrets(sh(["/usr/local/bin/tvdiag"], timeout=90)))
            changed = True
        if changed:
            self.git("add", "-A")
            self.git("commit", "-q", "-m", "Pi : résultats et incidents %s" % time.strftime("%d/%m %H:%M"))
            rc, out = self.git("push", "-q", "origin", "HEAD:main")
            if rc != 0:
                self.git("pull", "-q", "--rebase", "origin", "main")
                self.git("push", "-q", "origin", "HEAD:main")

    def loop(self):
        time.sleep(60)
        while True:
            try:
                self.cycle()
            except Exception as e:
                self.state = "erreur : %s" % str(e)[:100]
            time.sleep(20)


DIAG = DiagMailbox()


# ---------------------------------------------------------------- DNS épinglé du serveur IPTV
# Comme le « DNS intégré » de l'app iPhone : l'adresse IP du serveur est retenue et écrite dans /etc/hosts.
# Le 29/11, la résolution de nom tombait par moments (« Temporary failure in name resolution ») : connexions du
# film refusées, réserve vidée. L'IP est relue toutes les 10 min par une requête DNS directe (qui ne passe pas par
# /etc/hosts) ; si le DNS ne répond pas, la dernière IP connue reste en place.

HOSTS_MARK = "# tvlibre-dns"


def _dns_query(host, server, timeout=3):
    tid = int(time.time() * 1000) & 0xFFFF
    q = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0)
    for part in host.split("."):
        q += bytes([len(part)]) + part.encode()
    q += b"\x00" + struct.pack(">HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(q, (server, 53))
        data = s.recv(2048)
    finally:
        s.close()
    an = struct.unpack(">H", data[6:8])[0]
    i = 12
    while data[i] != 0:                      # question
        i += data[i] + 1
    i += 5
    ips = []
    for _ in range(an):
        if data[i] & 0xC0 == 0xC0:
            i += 2
        else:
            while data[i] != 0:
                i += data[i] + 1
            i += 1
        typ, _cls, _ttl, ln = struct.unpack(">HHIH", data[i:i + 10])
        i += 10
        if typ == 1 and ln == 4:
            ips.append(".".join(str(b) for b in data[i:i + 4]))
        i += ln
    return ips


def _resolvers():
    out = []
    try:
        for line in open("/etc/resolv.conf"):
            if line.startswith("nameserver"):
                ip = line.split()[1]
                if re.match(r"^\d+\.\d+\.\d+\.\d+$", ip) and not ip.startswith("127."):
                    out.append(ip)
    except OSError:
        pass
    return out + ["103.86.96.100", "103.86.99.100", "1.1.1.1"]     # (DNS NordVPN, puis Cloudflare)


DIRECT_NETS_FILE = "/etc/tvlibre/direct-nets"


def direct_bypass():
    """Diffuseurs officiels qui refusent les VPN (Netplus…) : comme sur le téléphone, lus hors tunnel.
    Les hôtes des listes de repli dont le nom contient un mot « direct » de lineup.json sont résolus, et leurs
    réseaux (/24) mis dans la liste d'exceptions de NordVPN ; tout le reste continue de passer par le VPN."""
    try:
        words = json.load(open(os.path.join(TV_DIR, "lineup.json")))["sources"].get("direct") or ["netplus.ch"]
        fb = json.load(open("/etc/tvlibre/tv.json")).get("fallback") or []
    except Exception:
        return
    hosts, txt_urls = set(), []
    for u in fb:
        try:
            req = urllib.request.Request(u, headers={"User-Agent": "VLC/3.0.21 LibVLC/3.0.21"})
            txt = urllib.request.urlopen(req, timeout=25).read().decode("utf-8", "replace")
        except Exception:
            continue
        txt_urls += [l.strip() for l in txt.splitlines() if l.strip().startswith("http")]
        for line in txt.splitlines():
            h = urllib.parse.urlparse(line.strip()).hostname if line.strip().startswith("http") else None
            if h and any(w in h for w in words):
                hosts.add(h)
    # serveurs de renvoi (« cache1a.netplus.ch »…) : la première adresse redirige ailleurs, à mettre aussi hors VPN
    picks = [x for x in txt_urls if any(w in (urllib.parse.urlparse(x).hostname or "") for w in words)]
    for su in picks[::max(1, len(picks) // 25)][:25]:
        for _ in range(3):                                    # jusqu'à 3 renvois
            p = urllib.parse.urlsplit(su)
            try:
                cls = http.client.HTTPSConnection if p.scheme == "https" else http.client.HTTPConnection
                c = cls(p.hostname, p.port, timeout=8)
                c.request("GET", (p.path or "/") + ("?" + p.query if p.query else ""), headers={"User-Agent": "VLC/3.0.21 LibVLC/3.0.21"})
                r = c.getresponse()
                loc = r.getheader("Location")
                c.close()
            except Exception:
                break
            if r.status not in (301, 302, 303, 307, 308) or not loc:
                break
            su = urllib.parse.urljoin(su, loc)
            h = urllib.parse.urlparse(su).hostname
            if h:
                hosts.add(h)
    nets, pins = set(), {}
    for h in hosts:
        ips = []
        for srv in _resolvers():                       # (réponse fraîche, sans passer par /etc/hosts)
            try:
                ips = _dns_query(h, srv)
                if ips:
                    break
            except Exception:
                continue
        if not ips:
            try:
                ips = [ai[4][0] for ai in socket.getaddrinfo(h, 443, socket.AF_INET)]
            except Exception:
                ips = []
        for ip in ips:
            nets.add("%s.%s.%s.0/24" % tuple(ip.split(".")[:3]))
        if ips:
            pins[h] = ips[0]
    pin_direct_hosts(pins)
    try:
        done = set(open(DIRECT_NETS_FILE).read().split())
    except OSError:
        done = set()
    new = sorted(nets - done)
    for n in new:
        sh(["nordvpn", "allowlist", "add", "subnet", n], timeout=30)
    if new:
        with open(DIRECT_NETS_FILE, "w") as f:
            f.write("\n".join(sorted(done | nets)) + "\n")
        log("hors VPN (diffuseurs qui refusent les VPN, comme sur le téléphone) : %s pour %s" % (", ".join(new), ", ".join(sorted(hosts))))


DIRECT_MARK = "# tvlibre-hors-vpn"


def pin_direct_hosts(pins):
    """Adresses de Netplus gardées dans /etc/hosts : le trafic Netplus passe déjà hors VPN, mais son nom était
    encore cherché par le DNS du VPN, si bien qu'une panne du VPN coupait aussi Netplus (07/12 : « Failed to
    resolve hostname cache1a.netplus.ch »). Mises à jour quand le DNS répond ; la dernière adresse connue reste
    sinon."""
    if not pins:
        return
    try:
        cur = open("/etc/hosts").read()
        keep = [l for l in cur.splitlines() if DIRECT_MARK not in l]
        old = {l.split()[1]: l.split()[0] for l in cur.splitlines() if DIRECT_MARK in l and len(l.split()) >= 2}
        old.update(pins)
        new = "\n".join(keep + ["%s %s %s" % (ip, h, DIRECT_MARK) for h, ip in sorted(old.items())]) + "\n"
        if new != cur:
            with open("/etc/hosts.tvlibre-d", "w") as f:
                f.write(new)
            os.replace("/etc/hosts.tvlibre-d", "/etc/hosts")
            log("hors VPN : adresses gardées pour %s" % ", ".join(sorted(pins)))
    except Exception as e:
        log("hors VPN : adresses non gardées :", e)


def direct_bypass_loop():
    time.sleep(40)
    while True:
        try:
            direct_bypass()
        except Exception as e:
            log("hors VPN : échec", e)
        time.sleep(1800)


def dns_pin_loop():
    time.sleep(30)
    while True:
        try:
            cfg = json.load(open("/etc/tvlibre/tv.json"))
            host = urllib.parse.urlparse(cfg.get("server", "")).hostname
            if host and not re.match(r"^\d+\.\d+\.\d+\.\d+$", host):
                ips = []
                for srv in _resolvers():
                    try:
                        ips = _dns_query(host, srv)
                        if ips:
                            break
                    except Exception:
                        continue
                if ips:
                    lines = [l for l in open("/etc/hosts").read().splitlines() if HOSTS_MARK not in l]
                    lines.append("%s %s %s" % (ips[0], host, HOSTS_MARK))
                    new = "\n".join(lines) + "\n"
                    if new != open("/etc/hosts").read():
                        with open("/etc/hosts.tvlibre", "w") as f:
                            f.write(new)
                        os.replace("/etc/hosts.tvlibre", "/etc/hosts")
                        log("DNS : serveur épinglé sur %s" % ips[0])
                else:
                    log("DNS : aucune réponse, dernière adresse connue gardée")
        except Exception as e:
            log("DNS épinglé : %s" % e)
        time.sleep(600)


# ---------------------------------------------------------------- panne de flux : VPN ou fournisseur ?
PANNE = {"lock": threading.Lock(), "last_switch": 0.0, "last_notice": 0.0, "last": None, "prev_host": "", "prev_t": 0.0,
         "ghost_try": 0.0}


def _tcp_ok(host, port, timeout=3.0):
    try:
        socket.create_connection((host, port), timeout=timeout).close()
        return True
    except Exception:
        return False


def _dns_ok(name="www.google.com", timeout=4.0):
    res = []
    t = threading.Thread(target=lambda: res.append(bool(socket.getaddrinfo(name, 443))), daemon=True)
    t.start()
    t.join(timeout)                                   # (getaddrinfo n'a pas de délai propre)
    return bool(res and res[0])


def _vpn_host():
    m = re.search(r"Hostname:\s*(\S+)", sh(["nordvpn", "status"], timeout=20) or "")
    return m.group(1) if m else ""


def _box_ok():
    gw = re.search(r"default via (\S+) dev (wlan0|eth\d)", sh(["ip", "-4", "route", "show", "table", "main"]))
    return bool(gw) and subprocess.run(["ping", "-c", "1", "-W", "2", gw.group(1)], capture_output=True,
                                       timeout=5).returncode == 0


def _direct_ok():
    """Internet de la maison hors VPN : une des adresses épinglées hors VPN (Netplus) répond-elle ?"""
    try:
        ips = [l.split()[0] for l in open("/etc/hosts") if DIRECT_MARK in l]
    except OSError:
        ips = []
    return any(_tcp_ok(ip, 443, 3) for ip in ips[:3]) if ips else None


def _vpn_same():
    """Même serveur NordVPN, reconnecté : même adresse de sortie ; les anciennes connexions au fournisseur qui
    reviennent par ce serveur sont refusées net par le Raspberry, le fournisseur libère la place tout de suite
    (un autre serveur la laisse occupée de longues minutes : 458 « compte déjà utilisé », vu le 09/12 00:06)"""
    host = _vpn_host()
    if not host:
        return "", False
    sh(["nordvpn", "connect", host.split(".")[0]], timeout=90)
    time.sleep(3)
    return host, (_tcp_ok("1.1.1.1", 443) or _tcp_ok("8.8.8.8", 443)) and _dns_ok()


def _vpn_switch():
    """Autre serveur NordVPN du même pays (pas le même que l'actuel)"""
    old = _vpn_host()
    PANNE["prev_host"], PANNE["prev_t"] = old, time.time()
    sh(["nordvpn", "connect", vpn_country()], timeout=90)
    new = _vpn_host()
    m = re.match(r"([a-z]+)(\d+)\.", old)
    # (1/12 : « connect switzerland » a donné fr-ch2, serveur relais via la France, 113 ms et refusé par le
    #  fournisseur : on veut un serveur du pays même, « ch123 »)
    if new and not re.match(r"[a-z]{2}\d+\.", new) and m:
        new = old
    if new == old and m:
        for d in (1, -1, 2, -2, 3, -3):
            sh(["nordvpn", "connect", "%s%d" % (m.group(1), int(m.group(2)) + d)], timeout=60)
            new = _vpn_host()
            if new and new != old:
                break
    return old, new


def _tv_notice(text):
    try:
        urllib.request.urlopen("http://127.0.0.1:8091/notice?" + urllib.parse.urlencode({"t": text}), timeout=3).read()
    except Exception:
        pass


def diagnose_outage(source=""):
    """Flux muet (film ou direct) : trois vérifications sans ouvrir de flux, puis le remède qui correspond.
    1. le tunnel VPN joint deux sites neutres et le DNS répond ; 2. le serveur IPTV accepte une connexion ;
    3. le compte répond à une demande d'infos. Tunnel ou route en panne : autre serveur VPN (1 fois / 10 min) ;
    tout répond mais le flux reste muet : le fournisseur bride, on ne touche pas au VPN et on espace les essais."""
    if not PANNE["lock"].acquire(blocking=False):
        return PANNE["last"] or {"verdict": "en cours"}
    try:
        t0 = time.time()
        tunnel = _tcp_ok("1.1.1.1", 443) or _tcp_ok("8.8.8.8", 443)
        dns = _dns_ok()
        try:
            cfg = json.load(open("/etc/tvlibre/tv.json"))
            u = urllib.parse.urlparse(cfg["server"])
            iptv = _tcp_ok(u.hostname, u.port or (443 if u.scheme == "https" else 80), 5)
        except Exception:
            cfg, iptv = None, False
        api = False
        if iptv and cfg:
            try:
                q = urllib.parse.urlencode({"username": cfg["username"], "password": cfg["password"]})
                req = urllib.request.Request(cfg["server"].rstrip("/") + "/player_api.php?" + q,
                                             headers={"User-Agent": "VLC/3.0.21 LibVLC/3.0.21"})
                api = b"user_info" in urllib.request.urlopen(req, timeout=8).read(4096)
            except Exception:
                api = False
        box = direct = None
        if not tunnel or not dns:
            box = _box_ok()
            direct = _direct_ok() if box else False
        if box is False:
            verdict = "wifi"                         # (le Wi-Fi du Raspberry : le gardien du réseau s'en charge)
        elif direct is False:
            verdict = "internet"                     # (la box n'a plus internet : changer de VPN ne sert à rien)
        elif not tunnel or not dns:
            verdict = "vpn"
        elif not iptv:
            verdict = "route"
        else:
            verdict = "fournisseur" if api else "compte"
        remede = "aucun"
        now = time.time()
        if verdict in ("wifi", "internet"):
            remede = "attente (Wi-Fi du Raspberry)" if verdict == "wifi" else "attente (internet de la box coupé)"
            if now - PANNE["last_notice"] > 120:
                PANNE["last_notice"] = now
                _tv_notice("Wi-Fi du Raspberry coupé, reprise automatique" if verdict == "wifi"
                           else "Internet de la box coupé, reprise dès son retour")
        elif verdict in ("vpn", "route"):
            if now - PANNE["last_switch"] > 600:
                PANNE["last_switch"] = now
                # d'abord le même serveur (même adresse de sortie : pas de place fantôme chez le fournisseur)
                host, ok = _vpn_same() if verdict == "vpn" else ("", False)
                if ok:
                    remede = "même serveur VPN %s reconnecté" % host
                else:
                    _tv_notice("Connexion lente : changement de serveur VPN…")
                    old, new = _vpn_switch()
                    remede = "serveur VPN %s → %s" % (old or "?", new or "?")
            else:
                remede = "VPN déjà changé il y a moins de 10 min"
        elif now - PANNE["last_notice"] > 120:
            PANNE["last_notice"] = now
            _tv_notice("Le fournisseur ne répond plus, nouvel essai en cours" if verdict == "fournisseur"
                       else "Le compte IPTV ne répond plus, nouvel essai en cours")
            remede = "essais espacés"
        res = {"verdict": verdict, "tunnel": tunnel, "dns": dns, "iptv": iptv, "compte": api, "remede": remede,
               "box": box, "internet_direct": direct,
               "source": source, "duree_s": round(time.time() - t0, 1), "t": now}
        PANNE["last"] = res
        log("panne de flux (%s) : verdict %s · tunnel %s, DNS %s, serveur IPTV %s, compte %s%s · remède : %s" % (
            source, verdict, "ok" if tunnel else "HS", "ok" if dns else "HS", "ok" if iptv else "HS",
            "ok" if api else "HS", "" if box is None else ", box %s, internet hors VPN %s" % (
                "ok" if box else "HS", "?" if direct is None else ("ok" if direct else "HS")), remede))
        return res
    finally:
        PANNE["lock"].release()


# ---------------------------------------------------------------- identité HDMI-CEC (SIMPLINK)
# Les LG n'obéissent à la veille que des appareils inscrits dans SIMPLINK, c'est-à-dire qui répondent à leurs
# questions (nom, fabricant, état d'alimentation…), comme l'Apple TV. Le Pi prend une identité complète (« TV Libre »,
# fabricant Pulse-Eight, celui de libcec / Kodi) et un répondeur (cec-follower) tourne en continu sur chaque prise.
CEC_IDENT = ["--playback", "--osd-name", "TV Libre", "--vendor-id", "0x001582"]
CEC_FOLLOWERS = {}
CEC_PAUSE = [0.0]                # veille : répondeurs suspendus jusqu'à cette heure (ils diraient « allumé »)


def cec_identity_loop():
    time.sleep(20)
    warned = False
    while True:
        for d in sorted(glob.glob("/dev/cec*")):
            try:
                st = sh(["cec-ctl", "-d", d], timeout=8) or ""
                if "TV Libre" not in st:
                    sh(["cec-ctl", "-d", d] + CEC_IDENT, timeout=10)
                    log("HDMI-CEC : identité « TV Libre » prise sur", d)
                p = CEC_FOLLOWERS.get(d)
                if time.time() < CEC_PAUSE[0]:
                    continue
                if p is None or p.poll() is not None:
                    if not shutil.which("cec-follower"):
                        if not warned:
                            log("HDMI-CEC : cec-follower absent (paquet v4l-utils)")
                            warned = True
                        continue
                    CEC_FOLLOWERS[d] = subprocess.Popen(["cec-follower", "-d", d], stdout=subprocess.DEVNULL,
                                                        stderr=subprocess.DEVNULL)
                    log("HDMI-CEC : répondeur lancé sur", d)
            except Exception as e:
                log("HDMI-CEC : identité", d, e)
        time.sleep(60)


# ---------------------------------------------------------------- logos : serveur du fournisseur joignable ?
# Certains serveurs NordVPN sont refusés par le serveur de logos du fournisseur (1/12 : Zurich #519, 3 498 logos
# muets). Vérifié toutes les 20 min et au démarrage : logo muet 2 fois de suite alors que le tunnel répond →
# autre serveur NordVPN (au plus 1 fois par heure pour cette raison), noté au journal.
LOGO_STATE = {"url": "", "t_list": 0.0, "fails": 0, "last_switch": 0.0}


def _logo_sample():
    if LOGO_STATE["url"] and time.time() - LOGO_STATE["t_list"] < 86400:
        return LOGO_STATE["url"]
    try:
        cfg = json.load(open("/etc/tvlibre/tv.json"))
        q = urllib.parse.urlencode({"username": cfg["username"], "password": cfg["password"], "action": "get_live_streams"})
        req = urllib.request.Request(cfg["server"].rstrip("/") + "/player_api.php?" + q, headers={"User-Agent": "VLC/3.0.21 LibVLC/3.0.21"})
        sts = json.loads(urllib.request.urlopen(req, timeout=40).read())
    except Exception:
        return ""
    hosts = {}
    for st in sts:
        u = st.get("stream_icon") or ""
        h = urllib.parse.urlparse(u).hostname
        if h:
            hosts.setdefault(h, []).append(u)
    if not hosts:
        return ""
    LOGO_STATE["url"] = max(hosts.values(), key=len)[0]          # site qui porte le plus de logos
    LOGO_STATE["t_list"] = time.time()
    return LOGO_STATE["url"]


def _logo_ok(u):
    r = subprocess.run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "10", u],
                       capture_output=True, text=True, timeout=15)
    return r.stdout.strip() not in ("", "000")


LOGO_DIR = "/var/lib/tvlibre/logos"


def _logo_fetch(u, path):
    r = subprocess.run(["curl", "-sfL", "--connect-timeout", "4", "--max-time", "8", "-A", "Mozilla/5.0", "-o", path + ".part", u],
                       capture_output=True, timeout=20)
    if r.returncode == 0 and os.path.exists(path + ".part") and os.path.getsize(path + ".part") > 0:
        os.replace(path + ".part", path)
        return True
    try:
        os.remove(path + ".part")
    except OSError:
        pass
    return False


def logo_prefetch():
    """Logos de la grille gardés une fois pour toutes sur la carte. D'abord par le VPN ; les sites qui ne répondent
    pas par le VPN (serveur de logos du fournisseur, qui bloque des serveurs NordVPN) sont lus une seule fois hors
    VPN, comme le téléphone qui charge ses logos hors VPN, puis l'exception est retirée."""
    import hashlib
    try:
        d = json.loads(urllib.request.urlopen("http://127.0.0.1:8091/grille", timeout=10).read())
    except Exception:
        return None
    os.makedirs(LOGO_DIR, exist_ok=True)

    def path(u):
        return os.path.join(LOGO_DIR, hashlib.sha1(u.encode()).hexdigest() + ".img")
    # une chaîne = plusieurs logos possibles (Xtream, Netplus…) : il en suffit d'un, le premier qui se télécharge
    chans = []
    for g in d:
        for c in g["chaines"]:
            cands = [u for u in (c.get("logos") or [c.get("logo")]) if (u or "").startswith("http")]
            if cands and not any(os.path.exists(path(u)) for u in cands):
                chans.append(cands)
    if not chans:
        return 0
    got, failed = 0, []
    for cands in chans:
        if any(_logo_fetch(u, path(u)) for u in cands):
            got += 1
        else:
            failed.append((cands[0], path(cands[0])))
    direct = 0                                  # (règle stricte, 2/12 : jamais hors VPN pour les logos)
    log("logos gardés sur la carte : %d par le VPN, %d introuvables (le VPN seulement, règle stricte)" % (got, len(failed)))
    try:
        urllib.request.urlopen("http://127.0.0.1:8091/logos/rafraichir", timeout=10).read()
    except Exception:
        pass
    return got + direct


def logo_watch_loop():
    time.sleep(120)
    while True:
        try:
            logo_prefetch()
        except Exception as e:
            log("logos : échec", e)
        time.sleep(6 * 3600)                       # (nouvelles chaînes : vérifié toutes les 6 h ; rien de redemandé)


# ---------------------------------------------------------------- écoute HDMI-CEC (séquence de veille de l'Apple TV)
# Écoute seule, rien n'est envoyé : quand un autre appareil (l'Apple TV) met la télé en veille, les messages des
# 10 s autour sont gardés (/var/lib/tvlibre/cec), pour reproduire sa séquence exacte dans Veille.
CEC_CAP_DIR = "/var/lib/tvlibre/cec"
CEC_LISTEN_MODE = ["?"]


def cec_listen_loop():
    time.sleep(30)
    while True:
        devs = [d for d in sorted(glob.glob("/dev/cec*"))
                if re.search(r"Physical Address\s*:\s*(?!f\.f\.f\.f)\S+", sh(["cec-ctl", "-d", d], timeout=8) or "")]
        if not devs:
            time.sleep(60)
            continue
        d = devs[0]
        p = None
        for flag in ("-M", "-m"):                       # tout le réseau si l'adaptateur le permet, sinon le nôtre
            p = subprocess.Popen(["cec-ctl", "-d", d, flag], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
            time.sleep(2)
            if p.poll() is None:
                break
        CEC_LISTEN_MODE[0] = "tout le réseau (-M)" if flag == "-M" else "messages du Pi et diffusés seulement (-m)"
        log("HDMI-CEC : écoute", CEC_LISTEN_MODE[0], "sur", d)
        ring, pending = collections.deque(maxlen=400), None
        try:
            for line in p.stdout:
                now = time.time()
                ring.append((now, line.rstrip()))
                own = "TV Libre" in line or "(4 to" in line
                if pending is None and not own and re.search(r"STANDBY|INACTIVE_SOURCE|Standby|Inactive Source", line):
                    pending = now
                if pending and now - pending > 10:
                    os.makedirs(CEC_CAP_DIR, exist_ok=True)
                    f = os.path.join(CEC_CAP_DIR, time.strftime("veille-%Y%m%d-%H%M%S.txt"))
                    with open(f, "w") as fh:
                        fh.write("\n".join("%s %s" % (time.strftime("%H:%M:%S", time.localtime(t)), l)
                                            for t, l in ring if t > pending - 10))
                    log("HDMI-CEC : mise en veille par un autre appareil captée →", f)
                    pending = None
        except Exception as e:
            log("HDMI-CEC : écoute interrompue", e)
        try:
            p.kill()
        except Exception:
            pass
        time.sleep(10)


REBOOT_MARK = "/var/lib/tvlibre/dernier-redemarrage"
POWER_PRESSES = []
POWER_TAKEOVER = [0.0]


def force_reboot(why, auto=False):
    """Dernier recours : redémarrage complet du Raspberry. Automatique au plus une fois par heure
    (pas de boucle de redémarrages) ; demandé à la télécommande, toujours exécuté."""
    try:
        if auto and time.time() - os.path.getmtime(REBOOT_MARK) < 3600:
            log("redémarrage automatique évité (déjà un il y a moins d'une heure) :", why)
            return False
    except OSError:
        pass
    try:
        os.makedirs(os.path.dirname(REBOOT_MARK), exist_ok=True)
        with open(REBOOT_MARK, "w") as f:
            f.write("%s %s\n" % (time.strftime("%d/%m %H:%M:%S"), why))
    except OSError:
        pass
    log("REDÉMARRAGE DU RASPBERRY :", why)
    subprocess.run(["sync"], capture_output=True, timeout=20)
    subprocess.Popen(["systemctl", "reboot"])
    return True


def _app_alive(timeout=3):
    try:
        urllib.request.urlopen("http://127.0.0.1:8091/state", timeout=timeout).read()
        return True
    except Exception:
        return False


def remote_guard():
    """La télécommande de la télé garde la main même quand l'app est plantée (lue ici, à côté de l'app) :
    - une touche alors que l'app ne répond plus : app relancée ;
    - Retour appuyé 8 fois en 5 s : redémarrage complet du Raspberry, quoi qu'il arrive."""
    import glob
    import struct
    fmt = "llHHi"
    size = struct.calcsize(fmt)
    back = {1, 14, 158, 174, 128}
    lock = threading.Lock()
    presses = []
    last_restart = [0.0]

    def on_key(code):
        now = time.time()
        with lock:
            if code in back:
                presses.append(now)
                del presses[:-8]
                if len(presses) == 8 and now - presses[0] <= 5:
                    presses.clear()
                    threading.Thread(target=force_reboot, args=("Retour ×8 à la télécommande",), daemon=True).start()
                    return
            if now - last_restart[0] < 60:
                return
        if sh(["systemctl", "is-active", "tvlibre-tv.service"]) == "active" and not _app_alive(2):
            if not _app_alive(4):
                last_restart[0] = time.time()
                log("télécommande de la télé : app figée, relancée")
                subprocess.run(["systemctl", "restart", "tvlibre-tv.service"], capture_output=True, timeout=60)

    seen = []

    def reader(path):
        try:
            name = open("/sys/class/input/%s/device/name" % os.path.basename(path)).read().strip()
        except OSError:
            name = os.path.basename(path)
        try:
            f = open(path, "rb", buffering=0)
        except OSError as e:
            log("télécommande : %s illisible (%s)" % (path, e))
            return
        log("télécommande : écoute de %s (%s)" % (path, name))
        while True:
            try:
                data = f.read(size)
            except OSError:
                return
            if len(data) < size:
                return
            _s, _u, typ, code, val = struct.unpack(fmt, data)
            if typ == 1 and val in (1, 2):
                # trace de chaque touche reçue (code, appareil, appui ou répétition), 40 par minute au plus
                now = time.time()
                seen[:] = [t for t in seen if now - t < 60]
                if len(seen) < 40:
                    seen.append(now)
                    log("touche reçue : code %d (%s) sur %s" % (code, "appui" if val == 1 else "répétition", name))
            if typ == 1 and val == 1:
                threading.Thread(target=on_key, args=(code,), daemon=True).start()

    started = set()
    while True:
        for p in glob.glob("/dev/input/event*"):
            if p not in started:
                started.add(p)
                threading.Thread(target=reader, args=(p,), daemon=True).start()
        time.sleep(10)


def tv_watchdog():
    """L'app télé ne répond plus pendant 30 s (figée) : relancée d'office"""
    time.sleep(120)
    misses = 0
    restarts = []
    while True:
        time.sleep(10)
        if sh(["systemctl", "is-active", "tvlibre-tv.service"]) != "active":
            misses = 0
            continue
        try:
            urllib.request.urlopen("http://127.0.0.1:8091/state", timeout=4).read()
            misses = 0
        except Exception:
            misses += 1
            if misses >= 3:
                misses = 0
                now = time.time()
                restarts = [t for t in restarts if now - t < 600] + [now]
                if len(restarts) >= 3:
                    restarts = []
                    if force_reboot("app figée malgré 2 relances en 10 min", auto=True):
                        return
                log("télé : app figée depuis 30 s, relancée")
                subprocess.run(["systemctl", "restart", "tvlibre-tv.service"], capture_output=True, timeout=60)
                time.sleep(60)


# ---------------------------------------------------------------- tvdiag : tout le diagnostic en une commande
TVDIAG = r"""#!/bin/sh
# tvdiag : état complet de TV Libre sur le Raspberry, à copier-coller tel quel (aucun identifiant IPTV)
mask() { sed -E 's#/(live|movie|series|timeshift)/[^/ ]+/[^/ ]+/#/\1/***/***/#g; s#(username|password|token)=[^& "]+#\1=***#g'; }
echo "=== TV LIBRE · $(date '+%d/%m %H:%M:%S') · $(hostname) ==="
echo "relais : $(curl -s -m 5 http://127.0.0.1:8090/status | grep -o '"version": *"[^"]*"')"
echo "app télé : $(systemctl is-active tvlibre-tv) · relais : $(systemctl is-active tvlibre-relay) · airplay : $(systemctl is-active tvlibre-airplay 2>/dev/null)"
echo "état télé : $(curl -s -m 3 http://127.0.0.1:8091/state)"
echo "temp : $(vcgencmd measure_temp 2>/dev/null) · $(vcgencmd get_throttled 2>/dev/null) · charge : $(cut -d' ' -f1-3 /proc/loadavg)"
echo "affichage : $(cat /etc/tvlibre/affichage 2>/dev/null || echo 'cage (mpv à part)') · réglage : $(tr -d '\n ' < /etc/tvlibre/eglfs.json 2>/dev/null)"
for P in $(cat /sys/fs/cgroup/system.slice/tvlibre-tv.service/cgroup.procs 2>/dev/null); do
  echo "  $(cat /proc/$P/comm 2>/dev/null) $P : fichiers $(ls /proc/$P/fd 2>/dev/null | wc -l) (dont sync_file $(ls -l /proc/$P/fd 2>/dev/null | grep -c sync_file)) · mémoire $(ps -o rss= -p $P | awk '{printf "%d Mo", $1/1024}') · cpu $(ps -o %cpu= -p $P | tr -d ' ')%"
done
for f in /sys/class/drm/card*-HDMI-A-*; do echo "  $(basename $f) : $(cat $f/status) · EDID $(cat $f/edid 2>/dev/null | wc -c) o"; done
echo "wifi : $(iwgetid -r 2>/dev/null) $(awk 'NR==3{print $4" dBm"}' /proc/net/wireless)"
echo; echo "--- sonde (rapport) ---"; curl -s -m 10 http://127.0.0.1:8091/sonde/rapport | head -25
echo; echo "--- sonde (dernières mesures) ---"
curl -s -m 10 http://127.0.0.1:8091/sonde/brut | grep -vE '"ev": "(mesure)"' | tail -8 | cut -c1-400
curl -s -m 10 http://127.0.0.1:8091/sonde/brut | grep '"ev": "mesure"' | tail -3 | cut -c1-400
echo; echo "--- app télé (journal, 15 min) ---"
journalctl -u tvlibre-tv --since "-15 min" --no-pager -o short-iso | grep -v cec-ctl | grep -vE "Export failed|libcuda" | tail -25 | mask
echo; echo "--- boîte noire ($(systemctl is-active tvlibre-boite-noire)) ---"; /usr/local/bin/boitenoire 2>&1 | head -14
echo "écrans noirs vus à la sortie (sonde, 15 min) : $(curl -s -m 10 http://127.0.0.1:8091/sonde/brut | grep '"écran noir"' | awk -v t=$(($(date +%s)-900)) -F'"t": ' '{split($2,a,","); if (a[1]>t) n++} END{print n+0}')"
echo "--- affichage (cage / HDMI, 15 min) ---"
journalctl -u tvlibre-tv --since "-15 min" --no-pager | grep -E "\[(ERROR|INFO)\] \[backend|drm|atomic|modeset|HDMI" | grep -v "Supported" | tail -10
dmesg 2>/dev/null | grep -iE "vc4|hdmi" | tail -5
echo "boîte aux lettres GitHub : clé $( [ -f /etc/tvlibre/diag_key.pub ] && cat /etc/tvlibre/diag_key.pub || echo 'pas encore créée')"
echo "Export failed (15 min) : $(journalctl -u tvlibre-tv --since '-15 min' --no-pager | grep -c 'Export failed') · plantages : $(journalctl -u tvlibre-tv --since '-15 min' --no-pager | grep -cE 'SEGV|ABRT')"
echo; echo "--- relais (journal, 15 min) ---"
journalctl -u tvlibre-relay --since "-15 min" --no-pager -o short-iso | tail -15 | mask
echo "=== fin ==="
"""


def install_tvdiag():
    try:
        p = "/usr/local/bin/tvdiag"
        if not os.path.exists(p) or open(p).read() != TVDIAG:
            with open(p, "w") as f:
                f.write(TVDIAG)
            os.chmod(p, 0o755)
    except OSError as e:
        log("tvdiag non installé :", e)


# ---------------------------------------------------------------- grille pour VLC sur l'Apple TV (sans câble HDMI)
# L'Apple TV refuse les adresses envoyées par le Pi en AirPlay (tvOS 26). À la place, l'app VLC de l'Apple TV
# ouvre http://tvlibre.local:8090/tv.m3u : la grille de la télé, chaque chaîne pointant vers le relais
# (/ch/<clé>.m3u8), qui ouvre le direct par le VPN du Pi et renvoie vers son HLS. Aucun mot de passe dans la liste.

class VlcLineup:
    TTL = 900
    HEAVY = re.compile(r"4k|uhd|hevc|h\.?265|2160|ᵁᴴᴰ", re.I)

    def __init__(self):
        self.lock = threading.Lock()
        self.at = 0
        self.items = []            # [(clé, section, nom, logo, [urls])]
        self.by_key = {}
        self.current = (None, None)   # (clé, session)

    def _lineup(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("tv_lineup", os.path.join(TV_DIR, "lineup.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    @staticmethod
    def _json(url):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8", "replace") or "null")

    def _build(self):
        cfg = json.load(open("/etc/tvlibre/tv.json"))
        srv, user, pw = cfg["server"].rstrip("/"), cfg["username"], cfg["password"]
        if not user:
            raise RuntimeError("compte de la télé absent : « Envoyer le compte à la télé » depuis l'iPhone")
        lu = self._lineup()
        base = "%s/player_api.php?%s" % (srv, urllib.parse.urlencode({"username": user, "password": pw}))
        cats = {str(c["category_id"]): c.get("category_name") or "" for c in (self._json(base + "&action=get_live_categories") or [])}
        flat = []
        for st in self._json(base + "&action=get_live_streams") or []:
            name = st.get("name") or ""
            cat = cats.get(str(st.get("category_id")), "")
            flat.append({"name": name, "group": cat, "country": lu.country_of(cat, name), "xtream": True,
                         "url": "%s/live/%s/%s/%s.ts" % (srv, user, pw, st.get("stream_id")), "logo": st.get("stream_icon") or ""})
        for u in cfg.get("fallback") or []:            # Netplus : seulement en secours
            try:
                txt = urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": UA}), timeout=25).read().decode("utf-8", "replace")
            except Exception:
                continue
            info = None
            for line in txt.splitlines():
                line = line.strip()
                if line.startswith("#EXTINF"):
                    info = line
                elif line and not line.startswith("#") and info:
                    attrs = dict(re.findall(r'([A-Za-z0-9\-]+)="([^"]*)"', info))
                    name = info.rsplit(",", 1)[-1].strip()
                    flat.append({"name": name, "group": attrs.get("group-title", ""), "xtream": False, "url": line,
                                 "country": lu.country_of(attrs.get("group-title", ""), name), "logo": attrs.get("tvg-logo", "")})
                    info = None
        try:
            g = json.load(open("/etc/tvlibre/grille.json"))
        except Exception:
            g = {}
        secs = lu.build(flat, set(g.get("excluded") or []), g.get("moved") or {}, g.get("merged") or {})
        items, by_key = [], {}
        for _sid, title, chans in secs:
            for c in chans:
                streams = [x for x in c["streams"] if x.get("url")]
                # 1080p au plus : les flux 4K/HEVC passent en dernier (l'Apple TV HD ne les lit pas bien)
                streams.sort(key=lambda x: (0 if x.get("xtream") else 1, 1 if self.HEAVY.search(x["name"]) else 0))
                if not streams:
                    continue
                k = hashlib.sha1(c["gid"].encode()).hexdigest()[:10]
                items.append((k, title, c["name"], c.get("logo") or "", [x["url"] for x in streams]))
                by_key[k] = items[-1]
        return items, by_key

    def refresh(self, force=False):
        with self.lock:
            if force or not self.items or time.time() - self.at > self.TTL:
                self.items, self.by_key = self._build()
                self.at = time.time()
                log("grille VLC : %d chaînes" % len(self.items))
            return self.items

    def m3u(self, host):
        out = ["#EXTM3U"]
        for k, sec, name, logo, _ in self.refresh():
            out.append('#EXTINF:-1 tvg-logo="%s" group-title="%s",%s' % (logo.replace('"', ""), sec.replace('"', ""), name))
            out.append("http://%s/ch/%s.m3u8" % (host, k))
        return ("\n".join(out) + "\n").encode()


VLC = VlcLineup()


def wifi_status():
    out = {"radio": sh(["nmcli", "radio", "wifi"]), "ip": None, "ssid": None}
    for l in sh(["nmcli", "-t", "-f", "ACTIVE,SSID", "dev", "wifi"]).splitlines():
        if l.startswith("yes:"):
            out["ssid"] = l[4:]
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", sh(["ip", "-4", "addr", "show", "wlan0"]))
    out["ip"] = m.group(1) if m else None
    return out


def wifi_connect(ssid, password):
    """Wi-Fi du Raspberry : pays CH, puce débloquée, connexion gardée ; l'Ethernet reste prioritaire s'il est branché.
    Le mot de passe n'est jamais écrit dans un journal."""
    steps = []
    subprocess.run(["rfkill", "unblock", "wifi"], capture_output=True, timeout=10)
    if shutil.which("raspi-config"):
        subprocess.run(["raspi-config", "nonint", "do_wifi_country", "CH"], capture_output=True, timeout=30)
    else:
        subprocess.run(["iw", "reg", "set", "CH"], capture_output=True, timeout=10)
    if not shutil.which("nmcli"):
        return {"ok": False, "error": "NetworkManager absent (Raspberry Pi OS antérieur à Bookworm)"}
    subprocess.run(["nmcli", "radio", "wifi", "on"], capture_output=True, timeout=10)
    subprocess.run(["nmcli", "connection", "delete", "tvlibre-wifi"], capture_output=True, timeout=10)
    subprocess.run(["nmcli", "device", "wifi", "rescan"], capture_output=True, timeout=15)
    time.sleep(4)
    r = subprocess.run(["nmcli", "connection", "add", "type", "wifi", "ifname", "wlan0", "con-name", "tvlibre-wifi",
                        "ssid", ssid, "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password,
                        "connection.autoconnect", "yes", "ipv4.route-metric", "600", "ipv6.route-metric", "600"],
                       capture_output=True, text=True, timeout=20)
    if r.returncode != 0:
        return {"ok": False, "error": (r.stderr or r.stdout).strip()[-200:]}
    r = subprocess.run(["nmcli", "connection", "up", "tvlibre-wifi"], capture_output=True, text=True, timeout=60)
    st = wifi_status()
    ok = r.returncode == 0 and st["ip"] is not None
    log("Wi-Fi :", "connecté à %s (%s)" % (st["ssid"], st["ip"]) if ok else "échec")
    return {"ok": ok, **st, **({} if ok else {"error": (r.stderr or r.stdout).strip()[-200:]})}


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "TVLibreRelay/" + VERSION

    def log_message(self, fmt, *args):
        pass

    def send(self, code, body=b"", ctype="text/plain; charset=utf-8", extra=None, head=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def js(self, obj, code=200):
        self.send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def do_POST(self):
        """Compte IPTV de la télé (Raspberry branché en HDMI), envoyé par l'iPhone à la maison"""
        u = urllib.parse.urlparse(self.path)
        ip = self.client_address[0]
        if u.path not in ("/tv/config", "/tv/grille", "/wifi", "/tv/install"):
            return self.send(404, b"introuvable")
        if not (ip.startswith("192.168.") or ip.startswith("172.") or (ip.startswith("10.") and not ip.startswith("10.66."))):
            return self.js({"error": "seulement depuis le réseau de la maison"}, 403)
        if u.path == "/wifi":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                d = json.loads(self.rfile.read(min(n, 4000)) or b"{}")
                ssid, pw = str(d["ssid"])[:64], str(d["password"])[:128]
            except Exception:
                return self.js({"error": "il faut ssid et password"}, 400)
            return self.js(wifi_connect(ssid, pw))
        if u.path == "/tv/install":
            threading.Thread(target=TV_INSTALL.check, kwargs={"force": True}, daemon=True).start()
            return self.js({"ok": True, "message": "installation de l'interface télé relancée"})
        if u.path == "/tv/grille":
            # Chaînes retirées de la grille sur l'iPhone : la télé applique le même choix
            try:
                n = int(self.headers.get("Content-Length") or 0)
                d = json.loads(self.rfile.read(min(n, 200000)) or b"{}")
                ex = sorted({str(x)[:200] for x in (d.get("excluded") or [])})[:2000]
                mv = {str(k)[:200]: str(v)[:200] for k, v in (d.get("moved") or {}).items()}
                mg = {str(k)[:200]: str(v)[:200] for k, v in (d.get("merged") or {}).items()}
                os.makedirs("/etc/tvlibre", exist_ok=True)
                with open("/etc/tvlibre/grille.json.tmp", "w") as f:
                    json.dump({"excluded": ex, "moved": mv, "merged": mg, "at": int(time.time())}, f)
                os.replace("/etc/tvlibre/grille.json.tmp", "/etc/tvlibre/grille.json")
            except Exception as e:
                return self.js({"error": str(e)[:100]}, 400)
            try:
                urllib.request.urlopen("http://127.0.0.1:8091/reload", timeout=3).read()
            except Exception:
                pass                                  # télé éteinte : elle lira le fichier au démarrage
            log("grille de la télé : %d chaîne(s) ou section(s) retirée(s)" % len(ex))
            return self.js({"ok": True, "count": len(ex)})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            d = json.loads(self.rfile.read(min(n, 10000)) or b"{}")
            cfg = {"server": str(d["server"]).rstrip("/"), "username": str(d["username"]), "password": str(d["password"]),
                   "fallback": [str(x) for x in (d.get("fallback") or []) if str(x).startswith("http")][:4]}
        except Exception:
            return self.js({"error": "compte incomplet"}, 400)
        try:
            os.makedirs("/etc/tvlibre", exist_ok=True)
            tmp = "/etc/tvlibre/tv.json.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)     # lisible par root seulement
            with os.fdopen(fd, "w") as f:
                json.dump(cfg, f)
            os.replace(tmp, "/etc/tvlibre/tv.json")
        except OSError as e:
            return self.js({"error": str(e)}, 500)
        log("compte de la télé reçu de", ip)
        threading.Thread(target=lambda: (direct_bypass() if True else None), daemon=True).start()
        subprocess.run(["systemctl", "try-restart", "tvlibre-tv.service"], capture_output=True, timeout=20)
        return self.js({"ok": True})

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if u.path == "/cec/veille":
                if not self.client_address[0].startswith("127."):
                    return self.js({"error": "local seulement"}, 403)
                CEC_PAUSE[0] = time.time() + 120
                for p in list(CEC_FOLLOWERS.values()):
                    try:
                        p.terminate()
                    except Exception:
                        pass
                return self.js({"ok": True})
            if u.path == "/diag/panne":
                if not self.client_address[0].startswith("127."):
                    return self.js({"error": "local seulement"}, 403)
                return self.js(diagnose_outage(q.get("source", "")))
            if u.path == "/tv/power":
                # Télécommande du téléphone : allumer (priorité à la télé), veille (priorité au téléphone), relancer
                if not self.lan():
                    return self.js({"error": "seulement depuis le réseau de la maison"}, 403)
                act = q.get("do", "")
                if act == "restart":
                    subprocess.run(["systemctl", "restart", "tvlibre-tv.service"], capture_output=True, timeout=60)
                    return self.js({"ok": True})
                if act == "reboot":
                    force_reboot("demandé depuis le téléphone")
                    return self.js({"ok": True, "redemarrage": True})
                # Allumer appuyé 5 fois en 15 s : redémarrage complet (sortie de secours sans nouveau bouton).
                # (Veille n'en fait plus partie : des essais de veille répétés ont redémarré le Pi le 1/12)
                now = time.time()
                if act == "on":
                    POWER_PRESSES[:] = [t for t in POWER_PRESSES if now - t < 15] + [now]
                if act == "on" and len(POWER_PRESSES) >= 5:
                    POWER_PRESSES.clear()
                    force_reboot("Allumer/Veille ×5 au téléphone")
                    return self.js({"ok": True, "redemarrage": True})
                if act in ("on", "off"):
                    try:
                        json.loads(urllib.request.urlopen("http://127.0.0.1:8091/state", timeout=3).read() or b"{}")
                        alive = True
                    except Exception:
                        alive = False
                    if not alive and time.time() - POWER_TAKEOVER[0] < 120:
                        # déjà relancée il y a moins de 2 min et toujours figée : redémarrage complet
                        force_reboot("app toujours figée après une relance par la télécommande")
                        return self.js({"ok": True, "redemarrage": True})
                    if not alive and sh(["systemctl", "is-active", "tvlibre-tv.service"]) == "active":
                        POWER_TAKEOVER[0] = time.time()
                        # L'app ne répond plus : la télécommande reprend la main (relance ; en veille si demandé)
                        if act == "off":
                            os.makedirs("/root/.local/share/tvlibre-tv", exist_ok=True)
                            open("/root/.local/share/tvlibre-tv/veille", "w").close()
                        subprocess.run(["systemctl", "restart", "tvlibre-tv.service"], capture_output=True, timeout=60)
                        log("télécommande : app figée, relancée%s" % (" en veille" if act == "off" else ""))
                        return self.js({"ok": True, "relancee": True})
                log("télécommande : %s depuis %s (%s)" % ({"on": "Allumer", "off": "Veille"}.get(act, act), self.client_address[0],
                                                          (self.headers.get("User-Agent") or "?")[:50]))
                if act == "on":
                    if sh(["systemctl", "is-active", "tvlibre-tv.service"]) != "active":
                        subprocess.run(["systemctl", "start", "tvlibre-tv.service"], capture_output=True, timeout=60)
                    else:
                        # Déjà allumée (pas en veille) : « Allumer » sert de « Relancer »
                        try:
                            st = json.loads(urllib.request.urlopen("http://127.0.0.1:8091/state", timeout=3).read() or b"{}")
                        except Exception:
                            st = {}
                        if st and not st.get("standby") and not st.get("playing"):
                            subprocess.run(["systemctl", "restart", "tvlibre-tv.service"], capture_output=True, timeout=60)
                            log("télé relancée depuis la télécommande")
                        elif st.get("playing"):
                            log("« Allumer » pendant une lecture : pas de relance")
                if act in ("on", "off"):
                    for _ in range(20):
                        try:
                            r = urllib.request.urlopen("http://127.0.0.1:8091/power?on=%d&from=%s" % (
                                act == "on", urllib.parse.quote(self.client_address[0] + " " + (self.headers.get("User-Agent") or "")[:60])),
                                timeout=3).read()
                            return self.send(200, r, "application/json")
                        except Exception:
                            time.sleep(1)
                    return self.js({"error": "l'app télé ne répond pas"}, 504)
                return self.js({"error": "do=on|off|restart"}, 400)
            if u.path == "/tv.m3u":
                if not self.lan():
                    return self.js({"error": "seulement depuis le réseau de la maison"}, 403)
                return self.send(200, VLC.m3u(self.headers.get("Host") or "tvlibre.local:8090"), "audio/x-mpegurl", head=head)
            m = re.fullmatch(r"/ch/([0-9a-f]{10})\.m3u8", u.path)
            if m:
                return self.vlc_channel(m.group(1))
            if u.path == "/status":
                return self.js(status())
            if u.path == "/api":
                return self.api(q["u"])
            if u.path == "/live/open":
                return self.live_open(q["u"])
            if u.path == "/vod/open":
                return self.vod_open(q["u"], q.get("ext", "mkv").lower(), float(q.get("start", "0") or 0),
                                     float(q.get("gain", "-5") or -5))
            if u.path == "/loudness":
                changed = False
                for k in ("on", "measure"):
                    if k in q:
                        setattr(LOUDNESS, k, q[k] in ("1", "true", "oui"))
                        changed = True
                if "forget" in q:
                    with LOUDNESS.lock:
                        LOUDNESS.levels.pop(q["forget"], None)
                    changed = True
                if changed:
                    LOUDNESS.save()
                    log("égalisation du son :", "corrige" if LOUDNESS.on else "ne corrige pas", "/",
                        "mesure" if LOUDNESS.measure else "ne mesure pas")
                return self.js(LOUDNESS.describe())
            if u.path == "/idle/open":
                # Écran TV Libre : ferme la lecture en cours (connexion du compte libérée) et boucle le logo de l'app
                sid, _ = SESSIONS.open("idle", lambda sid: IdleSession(sid))
                zlog("ÉCRAN TV LIBRE (flèche vers le bas)")
                return self.js({"id": sid, "url": "/s/%s/idle.m3u8" % sid})
            if u.path == "/tv/trace":
                n = int(q.get("n", "400") or 400)
                return self.send(200, ("\n".join(list(ZAPLOG)[-n:]) + "\n").encode(), "text/plain; charset=utf-8")
            if u.path == "/tv/open":
                zlog("OUVERTURE du direct continu →", chan(q.get("u"), q.get("logo")))
                return self.tv_open(q["u"], q.get("logo"))
            if u.path == "/tv/switch":
                return self.tv_switch(q.get("id", ""), q["u"], q.get("logo"))
            if u.path == "/probe":
                return self.probe(q["u"])
            if u.path == "/rec/add":
                try:
                    return self.js({k: v for k, v in RECORDER.add(q).items() if k != "url"})
                except Exception as e:
                    return self.js({"error": str(e)}, 409)
            if u.path == "/rec/schedule":
                try:
                    return self.js(RECORDER.schedule(q))
                except Exception as e:
                    return self.js({"error": str(e)}, 409)
            if u.path == "/rec/stop":
                RECORDER.stop(q.get("id", ""))
                return self.js({"ok": True})
            if u.path == "/wg/client":
                # Donnée seulement aux appareils du réseau de la maison
                ip = self.client_address[0]
                if not (ip.startswith("192.168.") or ip.startswith("172.") or (ip.startswith("10.") and not ip.startswith("10.66."))):
                    return self.js({"error": "seulement depuis le réseau de la maison"}, 403)
                if not WG.ok:
                    return self.js({"error": WG.error or "WireGuard pas encore prêt"}, 503)
                return self.js({"config": WG.client_config(), **WG.describe()})
            if u.path == "/tv/install":
                return self.js(dict(TV_INSTALL.describe(), airplay=AIRPLAY_RX.describe()))
            if u.path == "/tv/log":
                ip = self.client_address[0]
                if not (ip.startswith("192.168.") or ip.startswith("172.") or (ip.startswith("10.") and not ip.startswith("10.66."))):
                    return self.js({"error": "seulement depuis le réseau de la maison"}, 403)
                txt = sh(["journalctl", "-u", "tvlibre-tv.service", "-n", "150", "--no-pager", "-o", "short-iso"], timeout=15)
                return self.send(200, _mask(txt).encode())
            if u.path == "/reseau":
                return self.js({k: v for k, v in NET_STATE.items() if not k.startswith("_")})
            if u.path == "/busy":
                Sessions.remote_busy_until = time.time() + 90
                return self.js({"ok": True})
            if u.path == "/compte/etat":
                if self.client_address[0] != "127.0.0.1":
                    return self.js({"error": "local seulement"}, 403)
                return self.js(account_status())
            if u.path == "/compte/liberer":
                if self.client_address[0] != "127.0.0.1":
                    return self.js({"error": "local seulement"}, 403)
                q = urllib.parse.parse_qs(u.query)
                keep = int((q.get("garder") or ["0"])[0] or 0)
                return self.js(free_account(keep, (q.get("hotes") or [""])[0].split(",")))
            if u.path == "/rec/list":
                return self.js({"storage": status()["storage"], "items": RECORDER.listing()})
            if u.path == "/rec/delete":
                RECORDER.delete(q.get("id", ""))
                return self.js({"ok": True})
            m = re.fullmatch(r"/rec/file/([0-9a-f]{10})\.(ts|mkv|mp4|m4v|mov)", u.path)
            if m:
                return self.local_file(RECORDER.path(m.group(1) + "." + m.group(2)), head)
            m = re.fullmatch(r"/dl/([0-9a-f]{10})\.mp4", u.path)
            if m:
                return self.download(m.group(1), head)
            if u.path == "/tv/state":
                s = SESSIONS.get(q.get("id", ""))
                if not isinstance(s, TVSession):
                    return self.js({"error": "session terminée"}, 410)
                return self.js(s.state())
            if u.path == "/idle":
                return self.send(200, b"idle" if relay_idle() else b"busy")
            if u.path == "/close":
                SESSIONS.close(q.get("id", ""))
                return self.js({"ok": True})
            m = re.fullmatch(r"/s/([0-9a-f]{10})/(.+)", u.path)
            if m:
                return self.serve(m.group(1), m.group(2), head)
            self.send(404, b"introuvable")
        except KeyError as e:
            self.send(404, ("introuvable : %s" % e).encode())
        except Exception as e:
            log("erreur", u.path, e)
            self.js({"error": str(e)}, 502)

    def lan(self):
        ip = self.client_address[0]
        return ip.startswith("192.168.") or ip.startswith("172.") or ip.startswith("127.") or (ip.startswith("10.") and not ip.startswith("10.66."))

    def vlc_channel(self, k):
        """Chaîne choisie dans VLC (Apple TV) : direct ouvert par le Pi, puis renvoi vers son HLS.
        VLC redemande cette adresse en cours de lecture : on garde la session déjà ouverte pour la même chaîne."""
        if not self.lan():
            return self.js({"error": "seulement depuis le réseau de la maison"}, 403)
        host = self.headers.get("Host") or "tvlibre.local:8090"
        ck, csid = VLC.current
        if ck == k and SESSIONS.get(csid or "") is not None:
            return self.send(302, b"", extra={"Location": "http://%s/s/%s/live.m3u8" % (host, csid)})
        it = VLC.by_key.get(k)
        if not it:
            VLC.refresh(force=True)
            it = VLC.by_key.get(k)
        if not it:
            return self.send(404, b"chaine inconnue")
        if self.recording_conflict():
            return
        for url in it[4][:3]:
            self.note_upstream(url)
            STATS.reset("direct pour VLC sur l'Apple TV")
            sid, s = SESSIONS.open("live", lambda sid: LiveSession(sid, url))
            t = time.time()
            while time.time() - t < 15 and not s.ready():
                time.sleep(0.3)
            if s.ready():
                VLC.current = (k, sid)
                log("VLC :", it[2], "prêt en %.1f s" % (time.time() - t))
                return self.send(302, b"", extra={"Location": "http://%s/s/%s/live.m3u8" % (host, sid)})
            log("VLC :", it[2], "ce flux ne démarre pas, essai du suivant")
            SESSIONS.close(sid)
        VLC.current = (None, None)
        return self.js({"error": "le direct ne démarre pas"}, 504)

    def probe(self, url):
        """Replay : le serveur donne-t-il la taille et accepte-t-il les plages ? (lecture façon film)"""
        try:
            with http_get(url, "bytes=0-1", timeout=20) as r:
                cr = r.headers.get("Content-Range", "")
                total = int(cr.split("/")[-1]) if r.status == 206 and "/" in cr and cr.split("/")[-1].isdigit() else 0
                return self.js({"range": total > 0, "size": total, "status": r.status})
        except Exception as e:
            return self.js({"range": False, "error": str(e)[:120]})

    def local_file(self, path, head):
        """Fichier enregistré sur la clé, avec plages d'octets"""
        if not os.path.exists(path):
            return self.send(404, b"introuvable")
        size = os.path.getsize(path)
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        a, b = 0, size - 1
        if m:
            a = int(m.group(1))
            b = min(size - 1, int(m.group(2)) if m.group(2) else size - 1)
            if a >= size:
                return self.send(416, b"", "text/plain", {"Content-Range": "bytes */%d" % size}, head)
        self.send_response(206 if m else 200)
        ext = path.rsplit(".", 1)[-1]
        self.send_header("Content-Type", {"ts": "video/mp2t", "mkv": "video/x-matroska"}.get(ext, "video/mp4"))
        self.send_header("Content-Length", str(b - a + 1))
        self.send_header("Accept-Ranges", "bytes")
        if m:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (a, b, size))
        self.end_headers()
        if head:
            return
        Sessions.last_activity = time.time()
        with open(path, "rb") as f:
            f.seek(a)
            left = b - a + 1
            while left > 0:
                chunk = f.read(min(left, 256 * 1024))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def download(self, jid, head):
        """Copie vers l'iPhone d'un film mis de côté : mp4 tel quel ; mkv et ts réemballés en mp4 lisible
        partout (image copiée, son converti en AC3 s'il n'est pas lisible par Apple, sous-titres texte gardés)"""
        j = next((x for x in RECORDER.listing() if x["id"] == jid), None)
        if not j or j.get("status") != "terminé":
            return self.send(404, b"pas encore sur la cle")
        src = RECORDER.path(jid + "." + j.get("ext", "ts"))
        if j.get("ext") in ("mp4", "m4v", "mov"):
            return self.local_file(src, head)
        try:
            info = json.loads(sh(["ffprobe", "-v", "error", "-show_streams", "-of", "json", src], timeout=30) or "{}")
        except Exception:
            info = {}
        streams = info.get("streams", [])
        audios = [x for x in streams if x.get("codec_type") == "audio"]
        subs = [x for x in streams if x.get("codec_type") == "subtitle"]
        video = next((x for x in streams if x.get("codec_type") == "video"), {})
        pick = next((i for i, a in enumerate(audios) if is_fr((a.get("tags") or {}).get("language", ""))), 0)
        # Basse priorité, 2 cœurs : la lecture en cours et la température passent avant
        cmd = ["nice", "-n", "15", "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "2",
               "-i", src, "-map", "0:v:0"]
        if audios:
            cmd += ["-map", "0:a:%d" % pick]
        text = [i for i, x in enumerate(subs) if x.get("codec_name") in ("subrip", "ass", "ssa", "webvtt", "mov_text", "text")]
        for i in text[:4]:
            cmd += ["-map", "0:s:%d" % i]
        cmd += ["-c:v", "copy"]
        if video.get("codec_name") == "hevc":
            cmd += ["-tag:v", "hvc1"]
        if audios:
            if audios[pick].get("codec_name") in ("aac", "ac3", "eac3", "mp3", "alac"):
                cmd += ["-c:a", "copy"] + (["-bsf:a", "aac_adtstoasc"] if audios[pick].get("codec_name") == "aac" else [])
            else:
                cmd += ["-af", "volume=-5dB", "-c:a", "ac3", "-b:a", "448k"]
        if text:
            cmd += ["-c:s", "mov_text"]
        cmd += ["-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof+delay_moov",
                "-frag_duration", "4000000", "pipe:1"]
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if head:
            return
        DOWNLOADS.begin()
        log("copie vers l'iPhone :", j["title"])
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            while True:
                chunk = proc.stdout.read(256 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)
        finally:
            if proc.poll() is None:
                proc.kill()
            DOWNLOADS.end()

    def note_upstream(self, url):
        p = urllib.parse.urlparse(url)
        if p.hostname not in ("127.0.0.1", "localhost"):
            GUARD.upstream_host = p.netloc

    def api(self, url):
        self.note_upstream(url)
        last = None
        for attempt in range(2):
            try:
                with http_get(url, timeout=25) as r:
                    body = r.read()
                    return self.send(r.status, body, r.headers.get("Content-Type", "application/json"))
            except urllib.error.HTTPError as e:
                return self.send(e.code, e.read() or b"", "text/plain")
            except Exception as e:
                last = e
        raise last

    def recording_conflict(self):
        r = RECORDER.live_active()
        if r:
            self.js({"error": "Enregistrement en cours de « %s » : arrête-le pour regarder autre chose." % r["title"]}, 423)
            return True
        return False

    def live_open(self, url):
        if self.recording_conflict():
            return
        self.note_upstream(url)
        STATS.reset("direct ts découpé par le Raspberry (ffmpeg)")
        sid, s = SESSIONS.open("live", lambda sid: LiveSession(sid, url))
        t = time.time()
        while time.time() - t < 20 and not s.ready():
            time.sleep(0.3)
        if not s.ready():
            SESSIONS.close(sid)
            return self.js({"error": "le direct ne démarre pas"}, 504)
        return self.js({"id": sid, "url": "/s/%s/live.m3u8" % sid})

    def tv_open(self, url, logo):
        if self.recording_conflict():
            return
        self.note_upstream(url)
        STATS.reset("direct continu par le Raspberry (zapping sans coupure)")
        sid, s = SESSIONS.open("live", lambda sid: TVSession(sid, url, logo))
        # Réponse immédiate dès que le logo de la chaîne est en tête : l'Apple TV l'affiche pendant que la chaîne
        # démarre (le logo est répété chaque seconde), au lieu d'un écran noir de 2 à 5 s. Sans logo : on attend la chaîne.
        with s.lock:
            has_logo = any(e[0].startswith("logo_") for e in s.entries)
        t = time.time()
        while not has_logo and time.time() - t < 20 and not s.ready():
            time.sleep(0.3)
        if not has_logo and not s.ready():
            SESSIONS.close(sid)
            return self.js({"error": "le direct ne démarre pas"}, 504)
        zlog("  réponse à l'app après %.1f s" % (time.time() - t), "(logo d'abord)" if has_logo else "(chaîne prête)")
        return self.js({"id": sid, "url": "/s/%s/tv.m3u8" % sid})

    # Zapping continu (même adresse, l'Apple TV enchaîne) : coupé. L'Apple TV garde 15 à 30 s d'avance de l'ancienne
    # chaîne et les lit avant la nouvelle, puis le retard s'accumule d'un zapping à l'autre. En le refusant, l'app
    # rouvre une session neuve à chaque chaîne (changement immédiat, logo de la chaîne au démarrage).
    ZAP_CONTINUOUS = False

    def tv_switch(self, sid, url, logo):
        if not self.ZAP_CONTINUOUS:
            zlog("ZAP →", chan(url, logo), ": zapping continu coupé, l'app rouvre une session")
            return self.js({"error": "zapping continu désactivé"}, 410)
        if self.recording_conflict():
            return
        s = SESSIONS.get(sid)
        if not isinstance(s, TVSession):
            return self.js({"error": "session terminée"}, 410)
        self.note_upstream(url)
        s.switch(url, logo)
        return self.js({"ok": True})

    def vod_open(self, url, ext, start=0.0, gain=-5.0):
        local = urllib.parse.urlparse(url).hostname in ("127.0.0.1", "localhost")
        if not local and self.recording_conflict():
            return
        self.note_upstream(url)
        if ext in ("mp4", "m4v", "mov"):
            m = re.search(r"/rec/file/([0-9a-f]{10})\.\w+$", url) if local else None
            if m:
                # Film mis de côté sur la clé : lu directement, sans session
                STATS.reset("film lu depuis la clé du Raspberry")
                return self.js({"id": "0000000000", "url": "/rec/file/%s.%s" % (m.group(1), ext)})
            STATS.reset("mp4 relayé tel quel par le Raspberry")
            sid, _ = SESSIONS.open("mp4", lambda sid: Mp4Session(url))
            return self.js({"id": sid, "url": "/s/%s/file.%s" % (sid, ext)})
        if ext == "mkv":
            STATS.reset("mkv lu depuis la clé du Raspberry" if local else "mkv réemballé par le Raspberry")
            kind = "local" if local else "mkv"
            try:
                sid, s = SESSIONS.open(kind, lambda sid: MKVSession(url))
            except IOError as e:
                if "son non pris en charge" not in str(e):
                    raise
                # Son DTS ou autre : conversion du son seul en AC3
                STATS.reset("mkv : son converti en AC3 par le Raspberry (" + str(e).split(":")[-1].strip() + ")")
                sid, s = SESSIONS.open(kind, lambda sid: TranscodeSession(sid, url, start, gain))
                t0 = time.time()
                while not s.ready() and time.time() - t0 < 30:
                    time.sleep(0.3)
                return self.js({"id": sid, "url": "/s/%s/vod.m3u8" % sid, "duration": s.duration, "offset": s.offset,
                                "converted": True, "gain": s.gain})
            s.start_offset = start
            return self.js({"id": sid, "url": "/s/%s/master.m3u8" % sid, "duration": s.duration})
        if ext == "ts":
            local = urllib.parse.urlparse(url).hostname in ("127.0.0.1", "localhost")
            STATS.reset("enregistrement relu depuis la clé" if local else "ts découpé par le Raspberry")
            sid, s = SESSIONS.open("local" if local else "ts", lambda sid: TSSession(url))
            s.start_offset = start
            return self.js({"id": sid, "url": "/s/%s/master.m3u8" % sid, "duration": s.duration})
        return self.js({"error": "format .%s non pris en charge" % ext}, 415)

    def serve(self, sid, name, head):
        s = SESSIONS.get(sid)
        if s is None:
            return self.send(404, b"session terminee")
        if isinstance(s, ProxySession):
            return self.proxy(s.url, head)
        if isinstance(s, Mp4Session):
            return self.mp4(s, head)
        body, ctype = s.get(name)
        off = getattr(s, "start_offset", 0)
        if off > 0 and name.endswith(".m3u8") and body.startswith(b"#EXTM3U\n"):
            # Reprise : le lecteur commence directement à cette position
            body = b"#EXTM3U\n" + ("#EXT-X-START:TIME-OFFSET=%.3f,PRECISE=YES\n" % off).encode() + body[8:]
        rng = self.headers.get("Range")
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", rng or "")
        if m and int(m.group(1)) < len(body):
            a = int(m.group(1))
            b = min(len(body) - 1, int(m.group(2)) if m.group(2) else len(body) - 1)
            return self.send(206, body[a:b + 1], ctype, {"Content-Range": "bytes %d-%d/%d" % (a, b, len(body)), "Accept-Ranges": "bytes"}, head)
        self.send(200, body, ctype, {"Accept-Ranges": "bytes"}, head)

    def mp4(self, s, head):
        size = s.f.size
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        a = int(m.group(1)) if m else 0
        if a >= size:
            return self.send(416, b"", "text/plain", {"Content-Range": "bytes */%d" % size}, head)
        b = min(size - 1, int(m.group(2)) if m and m.group(2) else size - 1, a + s.CHUNK - 1)
        if head:
            self.send_response(200)
            for k, v in (("Content-Type", "video/mp4"), ("Content-Length", str(size)), ("Accept-Ranges", "bytes")):
                self.send_header(k, v)
            self.end_headers()
            return
        # Envoi au fil de l'eau : le lecteur reçoit les premiers octets tout de suite
        # (avant : il attendait que tout le morceau soit arrivé, jusqu'à 10 s, et se croyait bloqué)
        first = s.read(a, min(b, a + (256 << 10) - 1))
        self.send_response(206)
        for k, v in (("Content-Type", "video/mp4"), ("Content-Length", str(b - a + 1)), ("Accept-Ranges", "bytes"),
                     ("Content-Range", "bytes %d-%d/%d" % (a, b, size))):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(first)
        pos = a + len(first)
        while pos <= b:
            data = s.read(pos, min(b, pos + (256 << 10) - 1))
            if not data:
                break
            self.wfile.write(data)
            pos += len(data)
        if pos <= b:
            self.close_connection = True

    def proxy(self, url, head):
        """mp4 : la demande de plage du lecteur est transmise au serveur, la réponse renvoyée au fil de l'eau."""
        req = urllib.request.Request(url, headers={"User-Agent": UA}, method="HEAD" if head else "GET")
        if self.headers.get("Range"):
            req.add_header("Range", self.headers["Range"])
        try:
            r = urllib.request.urlopen(req, timeout=30)
        except urllib.error.HTTPError as e:
            r = e
        self.send_response(r.status)
        for k in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
            if r.headers.get(k):
                self.send_header(k, r.headers[k])
        self.end_headers()
        if head:
            return
        t = time.time()
        while True:
            chunk = r.read(256 * 1024)
            if not chunk:
                break
            now = time.time()
            STATS.add(len(chunk), now - t)
            t = now
            self.wfile.write(chunk)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        e = sys.exc_info()[1]
        if isinstance(e, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            return                       # lecteur qui abandonne une requête : normal
        super().handle_error(request, client_address)


def main():
    os.makedirs(RUN, exist_ok=True)
    threading.Thread(target=SESSIONS.reap, daemon=True).start()
    threading.Thread(target=GUARD.loop, daemon=True).start()
    threading.Thread(target=mtu_keeper, daemon=True).start()
    threading.Thread(target=STORAGE.loop, daemon=True).start()
    threading.Thread(target=RECORDER.loop, daemon=True).start()
    threading.Thread(target=WG.loop, daemon=True).start()
    threading.Thread(target=updater, daemon=True).start()
    threading.Thread(target=TV_INSTALL.loop, daemon=True).start()
    threading.Thread(target=AIRPLAY_RX.loop, daemon=True).start()
    announce_cast()
    threading.Thread(target=DIAG.loop, daemon=True).start()
    threading.Thread(target=tv_watchdog, daemon=True).start()
    threading.Thread(target=remote_guard, daemon=True).start()
    threading.Thread(target=dns_pin_loop, daemon=True).start()
    threading.Thread(target=cec_identity_loop, daemon=True).start()
    threading.Thread(target=logo_watch_loop, daemon=True).start()
    threading.Thread(target=cec_listen_loop, daemon=True).start()
    threading.Thread(target=direct_bypass_loop, daemon=True).start()
    threading.Thread(target=survival_setup, daemon=True).start()
    threading.Thread(target=net_guard_forever, daemon=True).start()
    # Journaux gardés d'un démarrage à l'autre : après un plantage du Pi, on voit ce qui l'a précédé
    if not os.path.isdir("/var/log/journal"):
        try:
            os.makedirs("/var/log/journal", exist_ok=True)
            subprocess.run(["systemd-tmpfiles", "--create", "--prefix", "/var/log/journal"], capture_output=True, timeout=30)
            subprocess.run(["systemctl", "restart", "systemd-journald"], capture_output=True, timeout=30)
            log("journaux : conservés d'un démarrage à l'autre")
        except Exception as e:
            log("journaux permanents : échec", e)
    install_tvdiag()
    srv = Server(("0.0.0.0", PORT), Handler)
    log("TV Libre relais %s sur le port %d" % (VERSION, PORT))
    srv.serve_forever()


if __name__ == "__main__":
    main()
