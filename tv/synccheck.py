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

SECONDS = 90                                 # (Netplus a son propre retard sur le direct, ~20-30 s)
MAX_OFFSET = 15.0
MERGE_CORR = 0.8   # fusion seulement sur une preuve solide, des deux côtés (métropole et Caraïbes)
RULE = 2           # version de la règle : un résultat d'une règle plus ancienne est ignoré par l'app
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
    w = 20 * RATE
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


def measure(np_url, x_url, ua, tmp):
    """Décalage d'un flux Xtream par rapport à Netplus (enregistrés en même temps) : (décalage, corrélation, net, erreur)"""
    res = {}
    a, b = os.path.join(tmp, "np.raw"), os.path.join(tmp, "x.raw")
    th = [threading.Thread(target=record, args=(np_url, ua, a, res, "np")),
          threading.Thread(target=record, args=(x_url, ua, b, res, "x"))]
    for t in th:
        t.start()
    for t in th:
        t.join()
    try:
        ra, rb = open(a, "rb").read(), open(b, "rb").read()
    except OSError:
        ra = rb = b""
    for f in (a, b):
        try:
            os.remove(f)
        except OSError:
            pass
    if len(ra) < SR * 2 * 40 or len(rb) < SR * 2 * 40:
        return None, 0.0, False, "enregistrement incomplet (%s / %s)" % (
            (res.get("np") or {}).get("err", "")[:50] or "%d s" % (len(ra) // (SR * 2)),
            (res.get("x") or {}).get("err", "")[:50] or "%d s" % (len(rb) // (SR * 2)))
    off, c, sharp = offset(envelope(ra), envelope(rb))
    if off is not None:
        off += res.get("x", {}).get("t0", 0) - res.get("np", {}).get("t0", 0)
    return off, c, sharp, None


def run(pairs, ua, busy, log=print):
    """pairs : [(clé, nom, url_netplus, url_metropole_xtream, url_caraibes)] → rapport ; Netplus sert d'étalon commun
    (un seul flux Xtream à la fois : compte limité à une connexion). S'arrête si `busy()` devient vrai."""
    report = {"date": time.strftime("%d/%m %H:%M"), "chaines": [], "synchrones": [], "regle": RULE}
    tmp = tempfile.mkdtemp(prefix="tvlibre-sync-")
    for k, name, np_url, metro_url, car_url in pairs:
        if busy():
            report["interrompu"] = "lecture lancée sur la télé"
            break
        entry = {"chaine": name}
        om, cm, sm, em = measure(np_url, metro_url, ua, tmp)
        if busy():
            report["interrompu"] = "lecture lancée sur la télé"
            break
        oc, cc, sc, ec = measure(np_url, car_url, ua, tmp)
        entry.update(metropole_s=None if om is None else round(om, 1), caraibes_s=None if oc is None else round(oc, 1),
                     correlation="%.2f / %.2f" % (cm, cc))
        if em or ec:
            entry["verdict"] = "mesure impossible : " + (em or ec)
        elif not sm:
            entry["verdict"] = "métropole non retrouvée face à Netplus (mesure non concluante)"
        elif not sc:
            entry["verdict"] = "Caraïbes : pas le même passage à ±35 s de la métropole (décalage horaire ou autre programme) : gardée à part"
        else:
            d = oc - om
            entry["ecart_s"] = round(d, 1)
            if min(cm, cc) < MERGE_CORR:
                entry["verdict"] = "ressemblance trop faible (%.2f, il faut %.2f) : gardée à part" % (min(cm, cc), MERGE_CORR)
            elif abs(d) <= MAX_OFFSET:
                entry["verdict"] = "synchrone avec la métropole (écart %.1f s)" % d
                report["synchrones"].append(k)
            else:
                entry["verdict"] = "même programme mais décalé de %.0f s : gardée à part" % d
        report["chaines"].append(entry)
        log("synchro Caraïbes : %s : %s" % (name, entry["verdict"]))
    try:
        os.rmdir(tmp)
    except OSError:
        pass
    n, ok = len(report["chaines"]), len(report["synchrones"])
    report["bilan"] = "%d chaîne(s) testée(s), %d synchrone(s) avec la métropole" % (n, ok)
    return report
