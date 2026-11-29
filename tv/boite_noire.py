#!/usr/bin/env python3
"""Boîte noire de l'affichage TV Libre (service tvlibre-boite-noire, indépendant de l'app télé).

Enregistre en continu, dans une mémoire tournante de 30 s :
  - l'image réellement envoyée à la télé (miniature de l'écran composé par cage, ~8 fois/s) : luminosité, mouvement ;
  - l'état de mpv 10 fois/s (images affichées/jetées/en retard, réserve, position, format) par son canal de commandes ;
  - les octets reçus par le réseau (10 fois/s) ;
  - les messages de l'app, de mpv, de cage et du noyau (journal) ;
  - le système chaque seconde (température, ralentissement, mémoire vidéo CMA, fichiers ouverts, processus).
Déclencheurs, sans intervention : écran noir, image figée alors que la vidéo avance, rafale d'images jetées,
redémarrage d'un processus, message d'erreur de l'affichage ou du noyau. À chaque déclenchement, un dossier
d'incident est écrit : les 30 s d'avant, les 10 s d'après, et une capture de la fenêtre de mpv au moment du noir
(si elle est normale alors que l'écran est noir, le noir vient de la composition cage/Qt, pas de mpv).

  boitenoire              résumé des incidents (24 h)
  boitenoire --detail N   détail du N-ième incident (le plus récent : 1)
"""
import collections
import glob
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time

DIR = os.environ.get("BN_DIR", "/var/lib/tvlibre/boite-noire")
RUN = os.environ.get("BN_RUN", "/run/tvlibre-tv")
KEEP_S = 30
AFTER_S = 10
MASK = re.compile(r"/(live|movie|series|timeshift)/[^/ ]+/[^/ ]+/")

ring = collections.deque()          # (t, type, données)
lock = threading.Lock()
pending = []                        # incidents en attente de leurs 10 s d'après
last_trigger = {}


def now():
    return time.time()


def push(kind, data):
    t = now()
    with lock:
        ring.append((t, kind, data))
        while ring and t - ring[0][0] > KEEP_S + AFTER_S + 5:
            ring.popleft()


def trigger(kind, **info):
    t = now()
    if t - last_trigger.get(kind, 0) < 5:       # une rafale = un incident
        return
    last_trigger[kind] = t
    inc = {"t": t, "type": kind, "info": info}
    if kind == "écran noir":
        inc["fenetre_mpv"] = mpv_window_luma()
    with lock:
        pending.append(inc)
    print("incident :", kind, json.dumps(info, ensure_ascii=False)[:200], flush=True)


def flush_pending():
    os.makedirs(DIR, exist_ok=True)
    t = now()
    with lock:
        ready = [i for i in pending if t - i["t"] >= AFTER_S]
        for i in ready:
            pending.remove(i)
            i["avant_apres"] = [(round(x[0] - i["t"], 2), x[1], x[2]) for x in ring
                                if -KEEP_S <= x[0] - i["t"] <= AFTER_S]
    for i in ready:
        name = time.strftime("%Y%m%d-%H%M%S", time.localtime(i["t"])) + "-" + re.sub(r"\W+", "_", i["type"]) + ".json"
        with open(os.path.join(DIR, name), "w") as f:
            json.dump(i, f, ensure_ascii=False)
    # 7 jours gardés
    for p in glob.glob(os.path.join(DIR, "*.json")):
        try:
            if t - os.path.getmtime(p) > 7 * 86400:
                os.remove(p)
        except OSError:
            pass


# ---------------------------------------------------------------- mpv (canal de commandes, client à part)

class Mpv:
    def __init__(self, events=True):
        self.s, self.buf, self.rid, self.events = None, b"", 0, events

    def _connect(self):
        try:
            s = socket.socket(socket.AF_UNIX)
            s.settimeout(0.5)
            s.connect(os.path.join(RUN, "tvlibre-mpv.sock"))
            self.s, self.buf = s, b""
            if not self.events:          # (un client qui ne lit pas ses évènements finirait par gêner mpv)
                s.sendall(b'{"command": ["disable_event", "all"]}\n')
        except OSError:
            self.s = None

    def get(self, names):
        if self.s is None:
            self._connect()
            if self.s is None:
                return None
        out = {}
        try:
            for n in names:
                self.rid += 1
                self.s.sendall((json.dumps({"command": ["get_property", n], "request_id": self.rid}) + "\n").encode())
            want = set(range(self.rid - len(names) + 1, self.rid + 1))
            ids = dict(zip(range(self.rid - len(names) + 1, self.rid + 1), names))
            deadline = now() + 0.5
            while want and now() < deadline:
                while b"\n" not in self.buf:
                    self.buf += self.s.recv(65536)
                line, self.buf = self.buf.split(b"\n", 1)
                m = json.loads(line)
                if "event" in m and m["event"] not in ("property-change",):
                    push("mpv_evenement", {k: v for k, v in m.items() if k in ("event", "reason", "file_error")})
                r = m.get("request_id")
                if r in want:
                    want.discard(r)
                    if m.get("error") == "success":
                        out[ids[r]] = m.get("data")
            return out
        except (OSError, ValueError):
            self.s = None
            return None

    def command(self, cmd, async_=False):
        if self.s is None:
            self._connect()
        try:
            self.rid += 1
            msg = {"command": cmd, "request_id": self.rid}
            if async_:
                msg["async"] = True                 # (sans bloquer la lecture)
            self.s.sendall((json.dumps(msg) + "\n").encode())
            self.s.recv(65536)                       # réponse lue (et jetée)
        except (OSError, AttributeError):
            self.s = None


MPV = Mpv()
SHOT = Mpv(events=False)
app_state = {}
MPV_PROPS = ["time-pos", "pause", "paused-for-cache", "frame-drop-count", "decoder-frame-drop-count",
             "vo-delayed-frame-count", "mistimed-frame-count", "demuxer-cache-duration", "estimated-vf-fps",
             "container-fps", "video-params/w", "video-params/h", "hwdec-current", "video-bitrate",
             "estimated-display-fps", "vsync-jitter", "idle-active"]
mpv_state = {}


def mpv_window_luma():
    """Capture de ce que mpv a dessiné dans sa fenêtre (avant la composition par cage)"""
    p = os.path.join(RUN, "boite-noire-mpv.png")
    try:
        os.remove(p)
    except OSError:
        pass
    SHOT.command(["screenshot-to-file", p, "window"], async_=True)
    for _ in range(20):
        time.sleep(0.05)
        if os.path.exists(p) and os.path.getsize(p) > 0:
            break
    try:
        from PySide6.QtGui import QImage
        img = QImage(p)
        if img.isNull():
            return None
        img = img.scaled(48, 27)
        tot = 0
        for y in range(img.height()):
            for x in range(img.width()):
                c = img.pixel(x, y)
                tot += ((c >> 16) & 255) + ((c >> 8) & 255) + (c & 255)
        return round(tot / (3 * img.width() * img.height()), 1)
    except Exception as e:
        return "erreur : %s" % e


def mpv_loop():
    """mpv interrogé 10 fois/s ; le temps de réponse est lui-même mesuré : quand toute la lecture se fige (son et
    image, vu le 29/11), mpv ne répond plus, et c'est ce silence qui est noté (avant, il passait inaperçu)."""
    prev = None
    stalled_since = None
    while True:
        time.sleep(0.1)
        t0 = now()
        d = MPV.get(MPV_PROPS)
        lat = now() - t0
        playing = mpv_state.get("idle-active") is False and not mpv_state.get("pause")
        if (d is None or lat > 0.25) and playing and os.path.exists(os.path.join(RUN, "tvlibre-mpv.sock")):
            if stalled_since is None:
                stalled_since = t0
                push("mpv sans réponse", {"latence_ms": round(lat * 1000)})
            continue
        if stalled_since is not None:
            dur = now() - stalled_since
            push("mpv répond de nouveau", {"duree_s": round(dur, 2)})
            if dur >= 0.3:
                trigger("lecture figée (mpv ne répondait plus)", duree_s=round(dur, 2), pos=mpv_state.get("time-pos"))
            stalled_since = None
        if d is None:
            continue
        d["latence_ms"] = round(lat * 1000)
        mpv_state.clear()
        mpv_state.update(d)
        push("mpv", d)
        if prev:
            dt = 0.1
            jet = (d.get("frame-drop-count") or 0) - (prev.get("frame-drop-count") or 0)
            if jet >= 3:                                     # 3 images jetées en 0,1 s
                trigger("rafale d'images jetées", jetees=jet, pos=d.get("time-pos"))
            if d.get("paused-for-cache") and not prev.get("paused-for-cache"):
                trigger("attente de données", reserve=d.get("demuxer-cache-duration"))
        prev = d


# ---------------------------------------------------------------- image envoyée à la télé

def wayland_env():
    socks = sorted(glob.glob(os.path.join(RUN, "wayland-*")))
    socks = [s for s in socks if not s.endswith(".lock")]
    if not socks:
        return None
    return dict(os.environ, XDG_RUNTIME_DIR=RUN, WAYLAND_DISPLAY=os.path.basename(socks[0]))


SHOT2 = Mpv(events=False)


def drm_capture():
    """Mode « mpv seul à l'écran » : la vidéo passe par un calque direct de la sortie HDMI, que mpv ne peut pas
    capturer (une capture ne montrerait que l'interface, d'où de faux « écrans noirs »). La surveillance s'y fait par
    les comptes de mpv (images jetées, en retard) et les journaux."""
    return b""
    p = os.path.join(RUN, "boite-noire-sortie.jpg")
    try:
        os.remove(p)
    except OSError:
        pass
    SHOT2.command(["screenshot-to-file", p, "window"], async_=True)
    for _ in range(15):
        time.sleep(0.05)
        if os.path.exists(p) and os.path.getsize(p) > 0:
            break
    try:
        from PySide6.QtGui import QImage
        img = QImage(p)
        if img.isNull():
            return b""
        img = img.scaled(77, 43).convertToFormat(QImage.Format_RGB888)
        return bytes(img.constBits())[: img.sizeInBytes()]
    except Exception:
        return b""


def screen_loop():
    bright, black_since, same, last = False, None, 0, None
    while True:
        env = wayland_env()
        if env is None:
            # pas de cage : capture par mpv (mode par défaut depuis le 29/11)
            time.sleep(1.0)
            px = drm_capture()
            if not px:
                continue
        else:
            time.sleep(0.12)
            try:
                r = subprocess.run(["grim", "-t", "ppm", "-s", "0.04", "-"], capture_output=True, timeout=2, env=env)
                parts = r.stdout.split(b"\n", 3)
                px = parts[3] if len(parts) == 4 else b""
            except Exception:
                continue
            if not px:
                push("sortie", {"erreur": (r.stderr or b"")[:120].decode("utf-8", "replace")})
                continue
        luma = sum(px) / len(px)
        sig = px[::7]
        moved = None if last is None else sum(abs(a - b) for a, b in zip(sig, last)) / max(1, len(sig))
        last = sig
        push("sortie", {"luma": round(luma, 1), "mouvement": round(moved, 2) if moved is not None else None})
        t = now()
        playing = mpv_state.get("idle-active") is False and not mpv_state.get("pause")
        # noir : l'image devient noire alors qu'elle ne l'était pas (menus ou lecture)
        loading = mpv_state.get("idle-active") is False and (mpv_state.get("video-params/w") is None
                                                             or (mpv_state.get("time-pos") or 0) < 2.5)
        if luma < 8:
            if bright and black_since is None:
                black_since = t
                if not app_state.get("standby") and not loading:     # (veille et ouverture d'une chaîne : noir normal)
                    trigger("écran noir", luma=round(luma, 1), en_lecture=playing, pos=mpv_state.get("time-pos"),
                            titre=app_state.get("name"))
        else:
            if black_since is not None:
                push("fin écran noir", {"duree_s": round(t - black_since, 2)})
            black_since = None
            bright = True
        # gel : image strictement identique pendant 1,5 s alors que la vidéo avance
        if moved is not None and moved < 0.05 and playing and luma >= 8:
            same += 1
            if same == (12 if env is not None else 2):
                trigger("image figée à l'écran", pos=mpv_state.get("time-pos"))
        else:
            same = 0


# ---------------------------------------------------------------- réseau, système, processus

def net_loop():
    prev = None
    while True:
        time.sleep(0.1)
        try:
            rx = sum(int(l.split(":")[1].split()[0]) for l in open("/proc/net/dev") if ":" in l and "lo:" not in l)
        except Exception:
            continue
        if prev is not None:
            push("reseau", {"ko_par_s": round((rx - prev) / 102.4, 1)})
        prev = rx


def procs():
    out = {}
    for p in open("/sys/fs/cgroup/system.slice/tvlibre-tv.service/cgroup.procs").read().split() \
            if os.path.exists("/sys/fs/cgroup/system.slice/tvlibre-tv.service/cgroup.procs") else []:
        try:
            name = open("/proc/%s/comm" % p).read().strip()
            out[name] = (int(p), len(os.listdir("/proc/%s/fd" % p)))
        except OSError:
            pass
    return out


def sys_loop():
    prev = {}
    while True:
        time.sleep(1)
        d = {}
        try:
            mi = dict(l.split(":", 1) for l in open("/proc/meminfo"))
            d["cma_libre_mo"] = int(mi.get("CmaFree", "0 kB").split()[0]) // 1024
            d["mem_dispo_mo"] = int(mi.get("MemAvailable", "0 kB").split()[0]) // 1024
        except Exception:
            pass
        try:
            d["temp"] = int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000
        except Exception:
            pass
        try:
            d["charge"] = float(open("/proc/loadavg").read().split()[0])
        except Exception:
            pass
        try:
            import urllib.request
            app_state.clear()
            app_state.update(json.loads(urllib.request.urlopen("http://127.0.0.1:8091/state", timeout=1).read()))
            d["app"] = {k: app_state.get(k) for k in ("playing", "name", "kind", "standby", "reserve_film")}
        except Exception:
            d["app"] = "ne répond pas"
        ps = procs()
        d["processus"] = {k: {"pid": v[0], "fichiers": v[1]} for k, v in ps.items()}
        push("systeme", d)
        for k, v in ps.items():
            if k in prev and prev[k] != v[0]:
                trigger("redémarrage", processus=k)
        for k in prev:
            if k not in ps and k in ("cage", "mpv", "python3", "python"):
                trigger("processus arrêté", processus=k)
        prev = {k: v[0] for k, v in ps.items()}
        if d.get("cma_libre_mo") is not None and d["cma_libre_mo"] < 16:
            trigger("mémoire vidéo presque pleine", cma_libre_mo=d["cma_libre_mo"])
        flush_pending()


LOG_ALERT = re.compile(r"error|fail|timeout|underrun|flip|modeset|hotplug|ELD|swiotlb|Invalid video timestamp|"
                       r"lost|disconnect|EGL|interface bloquée|interface → écran|réglage lent", re.I)


def log_loop(args):
    p = subprocess.Popen(["journalctl", "-f", "-n", "0", "-o", "cat"] + args,
                         stdout=subprocess.PIPE, text=True, errors="replace")
    for line in p.stdout:
        line = MASK.sub(r"/\1/***/***/", line.rstrip())[:300]
        if "cec-ctl" in line or "drm.c:1688" in line:
            continue
        push("journal", line)
        if LOG_ALERT.search(line) and "Supported" not in line:
            trigger("message d'alerte", ligne=line[:200])


# ---------------------------------------------------------------- lecture des incidents

def summary(detail=None):
    files = sorted(glob.glob(os.path.join(DIR, "*.json")), reverse=True)
    since = now() - 86400
    incs = []
    for p in files:
        try:
            i = json.load(open(p))
        except Exception:
            continue
        if i["t"] >= since:
            incs.append(i)
    if detail:
        i = incs[detail - 1]
        print("INCIDENT %s · %s · %s" % (time.strftime("%d/%m %H:%M:%S", time.localtime(i["t"])), i["type"],
                                         json.dumps(i["info"], ensure_ascii=False)))
        if "fenetre_mpv" in i:
            print("fenêtre de mpv au même moment : luminosité %s (noir < 8)" % i["fenetre_mpv"])
        for dt, k, d in i["avant_apres"]:
            if k in ("mpv", "reseau") and int(dt * 10) % 5:
                continue                                    # 2 fois/s suffisent à l'affichage
            print("%+6.1f s  %-8s %s" % (dt, k, json.dumps(d, ensure_ascii=False)[:230]))
        return
    c = collections.Counter(i["type"] for i in incs)
    print("BOÎTE NOIRE · 24 h : %d incident(s)" % len(incs) + ("  ·  " + ", ".join("%s %d" % kv for kv in c.most_common()) if c else ""))
    for n, i in enumerate(incs[:12], 1):
        aa = i.get("avant_apres", [])
        before = [d for dt, k, d in aa if k == "mpv" and -3 <= dt < 0]
        net = [d.get("ko_par_s", 0) for dt, k, d in aa if k == "reseau" and -3 <= dt < 0]
        dur = [d.get("duree_s") for dt, k, d in aa if k == "fin écran noir" and dt >= 0] or \
              ([i["info"]["duree_s"]] if "duree_s" in i.get("info", {}) else [])
        jet = (before[-1].get("frame-drop-count", 0) - before[0].get("frame-drop-count", 0)) if len(before) > 1 else None
        alerts = [d for dt, k, d in aa if k == "journal" and -5 <= dt <= 2 and LOG_ALERT.search(d)]
        sysd = [d for dt, k, d in aa if k == "systeme" and dt < 0]
        print("%2d. %s  %-28s %s" % (n, time.strftime("%H:%M:%S", time.localtime(i["t"])), i["type"],
              " · ".join(x for x in [
                  "durée %s s" % dur[0] if dur else "",
                  "fenêtre mpv %s" % i["fenetre_mpv"] if "fenetre_mpv" in i else "",
                  "3 s avant : %s images jetées" % jet if jet is not None else "",
                  "réseau %d ko/s" % (sum(net) / len(net)) if net else "",
                  "CMA libre %s Mo" % sysd[-1].get("cma_libre_mo") if sysd else "",
                  "journal : " + alerts[-1][:90] if alerts else ""] if x)))


def main():
    a = sys.argv[1:]
    if "--detail" in a:
        i = a.index("--detail")
        return summary(int(a[i + 1]) if len(a) > i + 1 else 1)
    if a or sys.stdout.isatty():
        return summary()
    os.makedirs(DIR, exist_ok=True)
    print("boîte noire : démarrée", flush=True)
    for fn in (mpv_loop, screen_loop, net_loop):
        threading.Thread(target=fn, daemon=True).start()
    threading.Thread(target=log_loop, args=(["-u", "tvlibre-tv"],), daemon=True).start()     # app, mpv, cage
    threading.Thread(target=log_loop, args=(["-k"],), daemon=True).start()                   # noyau
    sys_loop()


if __name__ == "__main__":
    main()
