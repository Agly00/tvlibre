"""Boucle du fournisseur sur un direct (28/12, LCI flux 3) : le serveur a perdu la chaîne et renvoie sans fin le même
morceau (2,23 s ce jour-là). Les données arrivent sans arrêt : ni coupure, ni image figée, ni silence.

Deux preuves exigées ensemble, pour ne jamais écarter un vrai direct :
  1. l'horodatage de l'image recule à intervalle constant (mpv : « Invalid video timestamp a -> b ») ;
  2. le son se répète à l'identique à ce même intervalle (empreinte de soundalign), ou il est absent / plat.
"""
import re
import statistics

import soundalign

EV = re.compile(r"Invalid video timestamp: ([\d.]+) -> ([\d.]+)")
P_MIN, P_MAX = 0.8, 20.0      # durée du morceau répété (s)
N_MIN, SPAN_MIN = 5, 8.0      # au moins 5 répétitions, sur 8 s
TOL = 0.06                    # régularité (s)
CORR = 0.85


def recoil(line):
    """Horodatage (s) d'un recul de l'image annoncé par mpv, sinon None"""
    m = EV.search(line)
    if not m:
        return None
    a, b = float(m.group(1)), float(m.group(2))
    return a if a - b >= 0.05 else None


def period(ts):
    """Reculs réguliers → durée du morceau répété (s), sinon None. ts : horodatages dans l'ordre d'arrivée"""
    g = []
    for t in ts:
        if g and t < g[-1] - 1:
            g = []                                   # (horodatage reparti de plus bas : nouvelle suite)
        if not g or t - g[-1] > 0.6:                 # (mpv écrit 2 lignes par recul)
            g.append(t)
    d = [b - a for a, b in zip(g, g[1:])][-12:]
    if len(d) < N_MIN:
        return None
    p = statistics.median(d)
    if not P_MIN <= p <= P_MAX or max(abs(x - p) for x in d[-N_MIN:]) > TOL or p * len(d) < SPAN_MIN:
        return None
    return p


def repeats(env, p):
    """Le son se répète-t-il à l'identique tous les p s ? True / False ; None : pas de son exploitable"""
    t_end = env[-1][0] if env else 0.0
    e = [x for x in env if x[0] >= t_end - max(4 * p, 16.0)]
    if len(e) < 50 or e[-1][0] - e[0][0] < p + 4:
        return None
    # lissage sur ~0,1 s : l'empreinte est faite de blocs de 21 ms, jamais calés de la même façon d'un tour à l'autre
    v = [x[1] for x in e]
    v = [sum(v[max(0, i - 2):i + 3]) / len(v[max(0, i - 2):i + 3]) for i in range(len(v))]
    if statistics.pstdev(v) < 1.0:
        return None                                  # (silence ou son plat)
    _, g = soundalign.grid(list(zip([x[0] for x in e], v)), None)
    best = -1.0
    for off in range(-4, 5):
        L = p * soundalign.RATE + off * 0.5
        i0, f = int(L), L - int(L)
        x = g[i0 + 1:]
        y = [g[i + 1] * (1 - f) + g[i] * f for i in range(len(x))]
        zx, zy = soundalign._z(x), soundalign._z(y)
        best = max(best, sum(a * b for a, b in zip(zx, zy)) / len(x))
    return best >= CORR
