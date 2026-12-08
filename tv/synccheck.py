"""Test de synchronisation du bouquet Canal+ Caraïbes avec la métropole (08/12).

Pour chaque chaîne qui existe à la fois en version Caraïbes (flux Xtream) et en version Netplus (métropole, hors du
compte Xtream : deux connexions simultanées sans refus « compte déjà utilisé »), on enregistre 40 s de son des deux
en même temps, puis on cherche par le son le décalage entre les deux. Une chaîne n'est déclarée synchrone que si le
même passage est retrouvé nettement, à moins de 15 s d'écart. Les chaînes synchrones sont seules fusionnées.
"""
import json
import math
import os
import struct
import subprocess
import tempfile
import threading
import time

SECONDS = 40
MAX_OFFSET = 15.0
RATE = 20                                    # points d'empreinte par seconde
SR = 8000


def envelope(raw):
    """son brut (16 bits, 8 kHz, mono) → volume en dB, 20 points par seconde"""
    step = SR // RATE
    n = len(raw) // 2
    vals = struct.unpack("<%dh" % n, raw[: n * 2])
    out = []
    for i in range(0, n - step + 1, step):
        blk = vals[i:i + step]
        rms = math.sqrt(sum(v * v for v in blk) / step) or 1.0
        out.append(max(-70.0, 20 * math.log10(rms / 32768.0)))
    return out


def _z(x):
    m = sum(x) / len(x)
    sd = math.sqrt(sum((v - m) ** 2 for v in x) / len(x)) or 1.0
    return [(v - m) / sd for v in x]


def offset(ref, other):
    """Décalage (s) de `other` par rapport à `ref` : un morceau du milieu de `other` est cherché dans `ref`.
    Renvoie (décalage, corrélation, net) ; décalage > 0 : `other` montre l'image plus tard que `ref`."""
    w = 15 * RATE
    if len(other) < w + 2 * RATE or len(ref) < w:
        return None, 0.0, False
    a = (len(other) - w) // 2
    seg = _z(other[a:a + w])
    best = []
    for lag in range(0, len(ref) - w + 1):
        zr = _z(ref[lag:lag + w])
        best.append((sum(p * q for p, q in zip(zr, seg)) / w, lag))
    best.sort(reverse=True)
    c1, lag1 = best[0]
    second = next((c for c, l in best[1:] if abs(l - lag1) > 2 * RATE), -1.0)
    return (a - lag1) / RATE, c1, (c1 >= 0.6 and c1 - second >= 0.08)


def record(url, ua, out_path, results, key):
    t0 = time.time()
    cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-user_agent", ua, "-rw_timeout", "15000000",
           "-i", url, "-t", str(SECONDS), "-vn", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-y", out_path]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=SECONDS + 40)
        results[key] = {"rc": p.returncode, "err": p.stderr.decode("utf-8", "replace")[-200:], "t0": t0}
    except Exception as e:
        results[key] = {"rc": -1, "err": str(e)[:200], "t0": t0}


def run(pairs, ua, busy, log=print):
    """pairs : [(clé, nom, url_netplus, url_caraibes)] → rapport (dict) ; s'arrête si `busy()` devient vrai"""
    report = {"date": time.strftime("%d/%m %H:%M"), "chaines": [], "synchrones": []}
    tmp = tempfile.mkdtemp(prefix="tvlibre-sync-")
    for k, name, np_url, car_url in pairs:
        if busy():
            report["interrompu"] = "lecture lancée sur la télé"
            break
        res = {}
        a, b = os.path.join(tmp, "np.raw"), os.path.join(tmp, "car.raw")
        th = [threading.Thread(target=record, args=(np_url, ua, a, res, "np")),
              threading.Thread(target=record, args=(car_url, ua, b, res, "car"))]
        for t in th:
            t.start()
        for t in th:
            t.join()
        entry = {"chaine": name}
        try:
            ra, rb = open(a, "rb").read(), open(b, "rb").read()
        except OSError:
            ra = rb = b""
        if len(ra) < SR * 2 * 20 or len(rb) < SR * 2 * 20:
            entry["verdict"] = "enregistrement impossible (%s / %s)" % (
                (res.get("np") or {}).get("err", "")[:60] or "%d s" % (len(ra) // (SR * 2)),
                (res.get("car") or {}).get("err", "")[:60] or "%d s" % (len(rb) // (SR * 2)))
        else:
            off, c, sharp = offset(envelope(ra), envelope(rb))
            # (les deux enregistrements n'ont pas démarré exactement au même instant : écart de départ corrigé)
            start_gap = (res.get("car", {}).get("t0", 0) - res.get("np", {}).get("t0", 0))
            if off is not None:
                off = off + start_gap
            entry.update(decalage_s=None if off is None else round(off, 1), correlation=round(c, 2))
            if sharp and abs(off) <= MAX_OFFSET:
                entry["verdict"] = "synchrone (écart %.1f s)" % off
                report["synchrones"].append(k)
            elif sharp:
                entry["verdict"] = "même programme mais décalé de %.0f s : gardée à part" % off
            else:
                entry["verdict"] = "pas le même passage dans la fenêtre de ±%d s (décalage horaire ou programme différent) : gardée à part" % SECONDS
        report["chaines"].append(entry)
        log("synchro Caraïbes : %s : %s" % (name, entry["verdict"]))
        for f in (a, b):
            try:
                os.remove(f)
            except OSError:
                pass
    try:
        os.rmdir(tmp)
    except OSError:
        pass
    n, ok = len(report["chaines"]), len(report["synchrones"])
    report["bilan"] = "%d chaîne(s) testée(s), %d synchrone(s) avec la métropole" % (n, ok)
    return report
