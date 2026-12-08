"""Alignement par le son au changement de source (direct).

Pendant la lecture, mpv écrit l'empreinte du son (volume sonore de chaque petit bloc, avec son horodatage) dans un
fichier en mémoire vive, par un filtre léger placé avant le reste de la chaîne du son. Au changement de source, on
garde l'empreinte des 30 dernières secondes de l'ancienne source, puis on cherche où les premières secondes de la
nouvelle s'y placent. Calcul en Python pur (le Raspberry n'a pas toujours numpy) : quelques millisecondes.
"""
import math
import os

# Validé le 08/12 sur un vrai lecteur et un faux direct Netplus : reprise à 0,00 / 0,00 / 0,05 s de la dernière image
# vue, écran noir 2,6 à 7 s ; une fausse correspondance est refusée par le contrôle (reprise en direct, comme avant)
ENABLED = True

ENV_FILE = "/dev/shm/tvlibre-son.txt" if os.path.isdir("/dev/shm") else "/tmp/tvlibre-son.txt"
RATE = 20.0                      # points d'empreinte par seconde (grille régulière)
FLOOR = -70.0                    # silence (dB)

# filtre mpv : blocs de 1024 échantillons, volume RMS de chacun, écrit avec son horodatage
AF = ("lavfi=[asetnsamples=n=1024:p=0,astats=metadata=1:reset=1,"
      "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=%s:direct=1]" % ENV_FILE)


def read_env(path=ENV_FILE, tail_bytes=400_000):
    """[(horodatage, dB)] des derniers blocs écrits par mpv"""
    out = []
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - tail_bytes))
            data = f.read().replace(b"\0", b"").decode("utf-8", "replace")
    except OSError:
        return out
    t = None
    for line in data.splitlines():
        if line.startswith("frame:"):
            i = line.find("pts_time:")
            try:
                t = float(line[i + 9:].split()[0]) if i >= 0 else None
            except ValueError:
                t = None
        elif line.startswith("lavfi.astats.Overall.RMS_level=") and t is not None:
            v = line.split("=", 1)[1].strip()
            try:
                db = float(v)
            except ValueError:
                db = FLOOR
            if not math.isfinite(db):
                db = FLOOR
            out.append((t, max(FLOOR, db)))
            t = None
    # (après un redémarrage du filtre, l'horodatage repart : on garde la dernière suite croissante)
    k = len(out) - 1
    while k > 0 and out[k - 1][0] < out[k][0]:
        k -= 1
    return out[k:]


def grid(env, seconds=None):
    """Empreinte ramenée sur une grille régulière (RATE par seconde) ; renvoie (t0, valeurs)"""
    if len(env) < 2:
        return None, []
    t_end = env[-1][0]
    t0 = env[0][0] if seconds is None else max(env[0][0], t_end - seconds)
    n = int((t_end - t0) * RATE)
    vals, j = [], 0
    for i in range(n):
        t = t0 + i / RATE
        while j < len(env) - 2 and env[j + 1][0] < t:
            j += 1
        (ta, a), (tb, b) = env[j], env[j + 1]
        w = 0.0 if tb <= ta else min(1.0, max(0.0, (t - ta) / (tb - ta)))
        vals.append(a + (b - a) * w)
    return t0, vals


def _z(x):
    m = sum(x) / len(x)
    sd = math.sqrt(sum((v - m) ** 2 for v in x) / len(x)) or 1.0
    return [(v - m) / sd for v in x]


def locate(old, new, min_corr=0.6):
    """Où le début de `new` se place dans `old` (deux grilles RATE) : (index dans old, corrélation) ou (None, c).
    Corrélation normalisée glissante ; on exige un pic net (≥ min_corr et au-dessus du second pic éloigné)."""
    n = len(new)
    if n < RATE * 4 or len(old) < n:
        return None, 0.0
    zn = _z(new)
    best = []
    for lag in range(0, len(old) - n + 1):
        seg = old[lag:lag + n]
        zs = _z(seg)
        c = sum(a * b for a, b in zip(zs, zn)) / n
        best.append((c, lag))
    best.sort(reverse=True)
    c1, lag1 = best[0]
    second = next((c for c, l in best[1:] if abs(l - lag1) > RATE * 2), -1.0)
    if c1 >= min_corr and c1 - second >= 0.08:
        return lag1, c1
    return None, c1
