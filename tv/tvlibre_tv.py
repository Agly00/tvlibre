#!/usr/bin/env python3
"""TV Libre pour la télé : interface plein écran sur le Raspberry branché en HDMI.

Prototype. L'interface (QML) reprend l'organisation de l'app iPhone : Direct, Films, Séries, Enregistrés.
La vidéo est décodée par le Raspberry lui-même (mpv, décodage matériel), le son part en HDMI.
Pilotage : télécommande de la télé (HDMI-CEC), clavier, ou iPhone (petit serveur de commandes sur le port 8091).

Lancement :
  python3 tvlibre_tv.py                 # avec /etc/tvlibre/tv.json (serveur, identifiant, mot de passe)
  python3 tvlibre_tv.py --demo          # catalogue fictif, sans compte
  python3 tvlibre_tv.py --demo --shot sortie.png --page films   # capture d'écran (sans écran, sans vidéo)
"""
import argparse
import hashlib
import json
import looplive
import soundalign
import synccheck
import os
import random
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PySide6.QtCore import QObject, Property, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication

import lineup

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.environ.get("TVLIBRE_TV_CONFIG", "/etc/tvlibre/tv.json")
DATA = os.path.expanduser(os.environ.get("TVLIBRE_TV_DATA", "~/.local/share/tvlibre-tv"))
RELAY = "http://127.0.0.1:8090"
EXTERNAL_VIDEO = os.environ.get("TVLIBRE_VIDEO") in ("processus", "drm")
# mpv seul maître de l'écran (sans cage) : l'interface est dessinée hors écran et posée par mpv au-dessus de la vidéo
DRM_VIDEO = os.environ.get("TVLIBRE_VIDEO") == "drm"
# Même identité que l'app iPhone et le relais (lecteur courant de ce type de serveur) : un nom inconnu se fait
# remarquer, voire brider
UA = "VLC/3.0.21 LibVLC/3.0.21"


def fetch_json(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace") or "null")


# ---------------------------------------------------------------- compte Xtream

class Xtream:
    def __init__(self, server, user, password):
        self.server = server.rstrip("/")
        self.user, self.password = user, password

    def api(self, action=None, **kw):
        q = {"username": self.user, "password": self.password}
        if action:
            q["action"] = action
        q.update({k: str(v) for k, v in kw.items()})
        return fetch_json("%s/player_api.php?%s" % (self.server, urllib.parse.urlencode(q)))

    def live_url(self, sid):
        return "%s/live/%s/%s/%s.ts" % (self.server, self.user, self.password, sid)

    def movie_url(self, sid, ext):
        return "%s/movie/%s/%s/%s.%s" % (self.server, self.user, self.password, sid, ext or "mp4")

    def episode_url(self, sid, ext):
        return "%s/series/%s/%s/%s.%s" % (self.server, self.user, self.password, sid, ext or "mp4")

    tz = None          # fuseau du serveur : les adresses de replay sont exprimées dans son heure

    def timeshift_url(self, sid, start, stop):
        """Replay d'une émission (heure du serveur), 5 min de marge"""
        try:
            from zoneinfo import ZoneInfo
            import datetime
            t = datetime.datetime.fromtimestamp(start, ZoneInfo(self.tz)) if self.tz else datetime.datetime.fromtimestamp(start)
        except Exception:
            import datetime
            t = datetime.datetime.fromtimestamp(start)
        minutes = int((stop - start) / 60) + 5
        return "%s/timeshift/%s/%s/%d/%s/%s.ts" % (self.server, self.user, self.password, minutes, t.strftime("%Y-%m-%d:%H-%M"), sid)


# ---------------------------------------------------------------- reprise de lecture

GRILLE = os.environ.get("TVLIBRE_TV_GRILLE", "/etc/tvlibre/grille.json")


def grille():
    """Choix faits sur l'iPhone, partagés avec la télé : chaînes et sections retirées, chaînes rangées ailleurs,
    chaînes servant de secours à d'autres"""
    try:
        d = json.load(open(GRILLE))
    except Exception:
        d = {}
    return {"excluded": set(d.get("excluded", [])), "moved": d.get("moved") or {}, "merged": d.get("merged") or {}}


def excluded():
    return grille()["excluded"]


CARAIBES = os.path.join(DATA, "caraibes.json")     # résultat du test de synchronisation du bouquet Caraïbes


def car_ok():
    try:
        r = json.load(open(CARAIBES))
        # résultat d'une règle plus ancienne (seuil 0,6) : ignoré, tout le bouquet reste à part
        return set(r.get("synchrones") or []) if r.get("regle", 1) >= 2 else set()
    except Exception:
        return set()


def build_lineup(flat):
    g = grille()
    return lineup.build(flat, g["excluded"], g["moved"], g["merged"], car_ok())


# Logos gardés une fois pour toutes sur le Pi (téléchargés par le relais, au besoin une seule fois hors VPN :
# le serveur de logos du fournisseur bloque des serveurs NordVPN) ; l'app les lit sur la carte, sans rien redemander
LOGO_DIR = "/var/lib/tvlibre/logos"


def logo_local(url):
    if not url or not url.startswith("http"):
        return url or ""
    import hashlib
    p = os.path.join(LOGO_DIR, hashlib.sha1(url.encode()).hexdigest() + ".img")
    return "file://" + p if os.path.exists(p) else url


def logo_pick(cands):
    """Premier logo de la chaîne déjà gardé sur la carte, toutes sources confondues (Xtream, Netplus…), sinon le premier"""
    cands = [c for c in cands if c]
    for c in cands:
        loc = logo_local(c)
        if loc.startswith("file://"):
            return loc
    return cands[0] if cands else ""


class WatchStore:
    def __init__(self):
        self.path = os.path.join(DATA, "watch.json")
        try:
            self.items = json.load(open(self.path))
        except Exception:
            self.items = {}
        self.lock = threading.Lock()

    def get(self, key):
        return self.items.get(key)

    def save(self, key, entry):
        with self.lock:
            self.items[key] = entry
            os.makedirs(DATA, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.items, f)
            os.replace(tmp, self.path)

    def remove(self, pred):
        """Retire les lectures en cours choisies (étiquettes « En cours »)"""
        with self.lock:
            keep = {k: v for k, v in self.items.items() if not pred(k, v)}
            n = len(self.items) - len(keep)
            if n:
                self.items = keep
                os.makedirs(DATA, exist_ok=True)
                tmp = self.path + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(self.items, f)
                os.replace(tmp, self.path)
            return n

    def in_progress(self, kind):
        out = [v for v in self.items.values() if v.get("kind") == kind and 60 < v.get("pos", 0) < v.get("dur", 1) * 0.95]
        return sorted(out, key=lambda v: -v.get("t", 0))


WATCH = WatchStore()


# ---------------------------------------------------------------- catalogue

# ---------------------------------------------------------------- versions d'un même titre (VF, VOSTFR, VO…)
# 16/12 : sur la fiche d'un film ou d'une série, les autres versions du même titre (même nom sans marque de langue
# ni de qualité, même année) ; règle reprise du téléphone (VOD.swift seriesKey / language), étendue aux films
_V_LANG = re.compile(r"(?:^|[^a-z0-9])(vostfr|vost|vff|vfq|vfi|vf|truefrench|french|multi|vo|eng|english)(?=$|[^a-z0-9])")
_V_QUAL = re.compile(r"(?:^|[^a-z0-9])(4k|uhd|2160p|fhd|1080p|hd|720p|sd|hdr|hdr10|dv|x265|x264|hevc|h265|bluray|webrip|web-dl|3d)(?=$|[^a-z0-9])")
_V_YEAR = re.compile(r"(?:^|[^0-9])((?:19|20)\d\d)(?=$|[^0-9])")
_V_PREFIX = re.compile(r"^\s*[\[\(|]?\s*(fr|en|us|uk|vf|vo)\s*[\]\)|:\-]")  # (« EN - Titre », « |FR| Titre »)
_V_RANK = {"VF": 0, "MULTI": 1, "VOSTFR": 2, "VO": 3}


def version_lang(name, cat=""):
    """Langue d'une entrée du catalogue : marque dans le nom, sinon dans la catégorie (« VOSTFR », « US MOVIES »)"""
    for src in (lineup.fold(name or ""), lineup.fold(cat or "")):
        toks = _V_LANG.findall(src)
        m = _V_PREFIX.match(src)
        if m:
            toks.append({"fr": "vf", "en": "vo", "us": "vo", "uk": "vo"}.get(m.group(1), m.group(1)))
        if "vostfr" in toks or "vost" in toks:
            return "VOSTFR"
        if "multi" in toks:
            return "MULTI"
        if any(t in ("vo", "eng", "english", "en") for t in toks):
            return "VO"
        if toks:
            return "VF"
    if cat and lineup.country_of(cat, "") in ("us", "uk"):
        return "VO"
    return "VF"


def version_quality(name):
    q = _V_QUAL.findall(lineup.fold(name or ""))
    for want, lab in ((("4k", "uhd", "2160p"), "4K"), (("fhd", "1080p"), "FHD"), (("hd", "720p"), "HD"), (("sd",), "SD")):
        if any(t in want for t in q):
            return lab
    return ""


def version_key(name):
    """Titre sans langue, qualité, préfixe pays ni ponctuation, + année : « FR - Dune (2021) 4K » = « Dune VOSTFR 2021 »"""
    f = lineup.fold(name or "")
    y = _V_YEAR.findall(f)
    f = re.sub(r"^\s*[\[\(|]?\s*[a-z]{2,3}\s*[\]\)|:\-]+\s*", " ", f)    # (« FR - », « |EN| », « [FR] »)
    for _ in range(2):                                   # (marques collées : « vostfr 4k »)
        f = _V_LANG.sub(" ", _V_QUAL.sub(" ", f))
    if y:
        f = f.replace(y[-1], " ")
    return re.sub(r"[^a-z0-9]+", "", f) + "|" + (y[-1] if y else "")


class Catalog(QObject):
    changed = Signal()
    epgReady = Signal(str)
    status = Signal(str)
    episodesReady = Signal(str, "QVariantList", str)
    regroupRequest = Signal()   # (série, épisodes, erreur) : chargés hors de l'interface
    infoReady = Signal(str, "QVariantMap")      # fiche d'un film (synopsis…), demandée à l'ouverture de la fiche
    notice = Signal(str)                        # message court à l'écran (téléchargement ajouté…)

    siblingEpisodeReady = Signal("QVariantMap", str)

    def _index_versions(self):
        idx, by = {}, {}
        for kind, lst in (("movie", getattr(self, "_all_movies", [])), ("series", getattr(self, "_all_series", []))):
            for it in lst:
                k = (kind, version_key(it.get("name")))
                if k[1].startswith("|"):
                    continue
                if str(it["id"]) not in {str(x["id"]) for x in idx.get(k, [])}:
                    idx.setdefault(k, []).append(it)
                by[(kind, str(it["id"]))] = k
        self._vidx, self._vby = idx, by

    @Slot(str, str, result="QVariantList")
    def versionsOf(self, kind, vid):
        """Toutes les versions du titre (lui compris), VF d'abord ; libellé « VF », « VOSTFR · 4K »…"""
        k = getattr(self, "_vby", {}).get((kind, str(vid)))
        lst = list(getattr(self, "_vidx", {}).get(k, [])) if k else []
        if len(lst) < 2:
            return []
        lst.sort(key=lambda it: (_V_RANK.get(it.get("lang") or version_lang(it.get("name")), 9), it.get("name")))
        langs = [it.get("lang") or version_lang(it.get("name")) for it in lst]
        out = []
        for it, lg in zip(lst, langs):
            lab = lg
            if langs.count(lg) > 1:
                q = version_quality(it.get("name"))
                lab = lg + (" · " + q if q else "")       # (« VF » et « VF · 4K », pas « VF · 1 »)
            out.append(dict(it, lang=lg, vlabel=lab))
        for o in out:                                       # (même libellé deux fois : numérotés)
            same = [x for x in out if x["vlabel"] == o["vlabel"]]
            if len(same) > 1:
                for n, x in enumerate(same, 1):
                    x["vlabel"] = "%s · %d" % (x["vlabel"].split(" · #")[0], n)
        return out

    @Slot(str, int, int, float)
    def requestSiblingEpisode(self, series_id, season, episode, start):
        """Même épisode dans une autre version de la série (changement de version pendant la lecture)"""
        def work():
            try:
                for e in self.episodes(series_id):
                    if int(e.get("season") or 0) == season and int(e.get("episode") or 0) == episode:
                        self.siblingEpisodeReady.emit(dict(e, _start=start), "")
                        return
                self.siblingEpisodeReady.emit({}, "épisode absent de cette version")
            except Exception as ex:
                self.siblingEpisodeReady.emit({}, str(ex)[:80])
        threading.Thread(target=work, daemon=True).start()

    @Slot(str)
    def requestInfo(self, vid):
        cache = self.__dict__.setdefault("_infos", {})
        if vid in cache:
            self.infoReady.emit(vid, cache[vid])
            return

        def work():
            d = {}
            try:
                if self.xt:
                    r = self.xt.api("get_vod_info", vod_id=vid) or {}
                    i = r.get("info") or {}
                    rel = str(i.get("releasedate") or i.get("release_date") or "")
                    d = {"plot": i.get("plot") or i.get("description") or "", "year": rel[:4] or str(i.get("year") or ""),
                         "genre": i.get("genre") or "", "duration": i.get("duration") or "",
                         "rating": str(i.get("rating") or ""), "director": i.get("director") or "",
                         "cast": i.get("cast") or i.get("actors") or "",
                         "cover": i.get("cover_big") or i.get("movie_image") or ""}
            except Exception as e:
                d = {"plot": "", "error": str(e)[:80]}
            cache[vid] = d
            self.infoReady.emit(vid, d)
        threading.Thread(target=work, daemon=True).start()

    @Slot("QVariantMap")
    def download(self, it):
        """Télécharger sur la clé du Pi (le relais s'en charge, en pause pendant les lectures)"""
        def work():
            try:
                url = self.xt.movie_url(it["id"], it.get("ext")) if it.get("kind") == "movie" else self.xt.episode_url(it["id"], it.get("ext"))
                q = urllib.parse.urlencode({"kind": "film", "u": url, "ext": it.get("ext") or "mkv", "title": it.get("name") or "Film"})
                fetch_json(RELAY + "/rec/add?" + q, timeout=40)
                self.notice.emit("Ajouté aux téléchargements (clé du Pi)")
            except urllib.error.HTTPError as e:
                try:
                    msg = json.loads(e.read().decode() or "{}").get("error") or str(e)
                except Exception:
                    msg = str(e)
                self.notice.emit("Téléchargement impossible : " + msg[:90])
            except Exception as e:
                self.notice.emit("Téléchargement impossible : " + str(e)[:90])
        threading.Thread(target=work, daemon=True).start()

    def __init__(self, xt, demo=False, fallback=()):
        super().__init__()
        self.regroupRequest.connect(self.reapply)
        self.xt, self.demo = xt, demo
        self.fallback = list(fallback)
        self._groups, self._channels, self._flat = [], {}, []
        self._movie_rows, self._series_rows = [], []
        self._epg = {}
        self._guides = {}
        self._guides_t = {}
        from concurrent.futures import ThreadPoolExecutor
        self._pool = ThreadPoolExecutor(max_workers=4)
        self._loading = True
        threading.Thread(target=self._load, daemon=True).start()

    # -- chargement (en fond) --
    def _load(self):
        try:
            if self.demo:
                self._load_demo()
            else:
                self._load_xtream()
        except Exception as e:
            self.status.emit("Catalogue injoignable : %s" % str(e)[:80])
        self._loading = False
        self.changed.emit()
        self.epgReady.emit("*")

    def _load_xtream(self):
        try:
            self.xt.tz = ((self.xt.api() or {}).get("server_info") or {}).get("timezone")
        except Exception:
            pass
        cats = {str(c["category_id"]): c.get("category_name") or "" for c in (self.xt.api("get_live_categories") or [])}
        streams = self.xt.api("get_live_streams") or []
        flat = []
        for st in streams:
            name = st.get("name") or ""
            if lineup.shifted(name):
                continue                              # chaîne décalée (-2H, +1…) : le replay la remplace
            cat = cats.get(str(st.get("category_id")), "")
            flat.append({"name": name, "group": cat, "country": lineup.country_of(cat, name),
                         "xtream": True, "id": str(st.get("stream_id")), "logo": st.get("stream_icon") or "",
                         "archive_days": int(st.get("tv_archive_duration") or 0) if str(st.get("tv_archive")) == "1" else 0})
        flat += self._load_fallback()
        self._raw = flat
        self._set_lineup(build_lineup(flat))
        self.changed.emit()
        vcats = {str(c["category_id"]): c.get("category_name") for c in (self.xt.api("get_vod_categories") or [])}
        vods = self.xt.api("get_vod_streams") or []
        rows = {}
        for v in vods:
            nm, cn = v.get("name") or "", vcats.get(str(v.get("category_id"))) or ""
            rows.setdefault(str(v.get("category_id")), []).append({
                "id": str(v.get("stream_id")), "name": nm, "poster": v.get("stream_icon") or "",
                "ext": v.get("container_extension") or "mp4", "kind": "movie", "added": int(v.get("added") or 0),
                "lang": version_lang(nm, cn)})
        self._all_movies = sum(rows.values(), [])
        recent = sorted(self._all_movies, key=lambda m: -m["added"])[:40]
        # rangées : les 30 premiers pour la fluidité (09/12 : 100, l'interface se figeait 13 s à l'ouverture des Films) ; la catégorie entière via « Tout (N) » (nom de la rangée)
        self._full = {}
        self._movie_rows = [{"title": "Ajoutés récemment", "items": recent, "total": len(recent), "key": "m:recent"}]
        self._full["m:recent"] = recent
        for k, v in rows.items():
            self._full["m:" + k] = v
            self._movie_rows.append({"title": vcats.get(k, "Films"), "items": v[:30], "total": len(v), "key": "m:" + k})
        scats = {str(c["category_id"]): c.get("category_name") for c in (self.xt.api("get_series_categories") or [])}
        series = self.xt.api("get_series") or []
        srows = {}
        for s in series:
            nm, cn = s.get("name") or "", scats.get(str(s.get("category_id"))) or ""
            srows.setdefault(str(s.get("category_id")), []).append({
                "id": str(s.get("series_id")), "name": nm, "poster": s.get("cover") or "", "kind": "series",
                "lang": version_lang(nm, cn)})
        self._all_series = sum(srows.values(), [])
        self._index_versions()
        self._series_rows = []
        for k, v in srows.items():
            self._full["s:" + k] = v
            self._series_rows.append({"title": scats.get(k, "Séries"), "items": v[:30], "total": len(v), "key": "s:" + k})

    def _load_fallback(self):
        """Liste Netplus (M3U) : repli pour les chaînes de la grille"""
        out = []
        for url in self.fallback:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                text = urllib.request.urlopen(req, timeout=25).read().decode("utf-8", "replace")
            except Exception as e:
                print("liste Netplus (%s) non chargée : %s" % (urllib.parse.urlparse(url).hostname, str(e)[:120]), flush=True)
                continue
            info = None
            for line in text.splitlines():
                line = line.strip()
                if line.startswith("#EXTINF"):
                    info = line
                elif line and not line.startswith("#") and info:
                    attrs = dict(re.findall(r'([A-Za-z0-9\-]+)="([^"]*)"', info))
                    name = info.rsplit(",", 1)[-1].strip()
                    if lineup.shifted(name):
                        info = None
                        continue
                    out.append({"name": name, "group": attrs.get("group-title", ""),
                                "country": lineup.country_of(attrs.get("group-title", ""), name),
                                "xtream": False, "url": line, "logo": attrs.get("tvg-logo", "")})
                    info = None
        return out

    def _load_demo(self):
        rnd = random.Random(4)
        fake = []
        n = 0
        for b in lineup.DEF["main"] + lineup.DEF["after_themes"]:
            cc = {"suisse": "ch", "uk": "uk", "us": "us"}.get(b["id"], "fr")
            for e in b["channels"]:
                n += 1
                fake.append({"name": e["name"], "country": cc, "xtream": True, "id": "d%d" % n, "logo": "", "archive_days": 7})
        for nm in ["Canal+ Sport", "beIN Sports 1", "Eurosport 1", "Planète+", "Ushuaïa TV", "Disney Channel", "Piwi+",
                   "France 24", "Euronews", "TCM Cinéma", "OCS Max", "MTV Hits", "Téva", "AB1", "KTO"]:
            n += 1
            fake.append({"name": nm, "country": "fr", "xtream": True, "id": "d%d" % n, "logo": "", "archive_days": 7})
        self._raw = fake
        self._set_lineup(build_lineup(fake), rnd)
        words = ["Le dernier", "Nuit", "Retour", "Horizon", "Les ombres", "Rivière", "Grand nord", "L'été", "Silence",
                 "Le passage", "Cœur", "Frontière", "Lumière", "Le phare", "Vertige"]
        def film(i, k):
            return {"id": "%s%d" % (k, i), "name": ("%s %s" % (rnd.choice(words), rnd.choice(["noir", "perdu", "", "d'avril", "rouge"]))).strip(),
                    "poster": "", "ext": "mkv", "kind": k, "hue": rnd.random(), "progress": 0}
        self._movie_rows = [{"title": t, "items": [film(i + 10 * j, "movie") for i in range(14)]}
                            for j, t in enumerate(["Ajoutés récemment", "Action", "Comédie", "Drame", "Documentaires"])]
        self._movie_rows[0]["items"][0]["progress"] = 0.42
        self._movie_rows[0]["items"][2]["progress"] = 0.8
        self._series_rows = [{"title": t, "items": [film(i + 10 * j, "series") for i in range(14)]}
                             for j, t in enumerate(["Nouveautés", "Policier", "Comédie"])]
        for row in self._movie_rows + self._series_rows:      # (démo : versions VOSTFR et VO du premier titre)
            a = row["items"][0]
            a["lang"] = "VF"
            row["items"][1:1] = [dict(a, id=a["id"] + "st", name=a["name"] + " VOSTFR", lang="VOSTFR"),
                                 dict(a, id=a["id"] + "vo", name=a["name"] + " (VO)", lang="VO")]
        self._all_movies = sum((r["items"] for r in self._movie_rows), [])
        self._all_series = sum((r["items"] for r in self._series_rows), [])
        self._index_versions()
        for chans in self._channels.values():
            for c in chans:
                self._epg[c["id"]] = {"now": rnd.choice(["Journal", "Magazine", "Film : " + rnd.choice(words), "Série", "Match en direct", "Documentaire"]),
                                      "next": rnd.choice(["Météo", "Jeu", "Talk-show", "Film", "Reportage"]),
                                      "start": "20:30", "end": "22:10", "progress": rnd.random()}

    def _set_lineup(self, sections, rnd=None):
        """Grille TV Libre → groupes et chaînes numérotées comme une télé (1, 2, 3…)"""
        self._groups, self._channels, self._flat = [], {}, []
        num = 0
        for gi, (_sid, title, chans) in enumerate(sections):
            lst = []
            for c in chans:
                num += 1
                st = [{"id": x.get("id", ""), "url": x.get("url", ""), "archive_days": x.get("archive_days", 0),
                       "name": x.get("name", ""), "xtream": bool(x.get("xtream") or (x.get("id") and not x.get("url"))),
                       "country": x.get("country", "")}
                      for x in c["streams"] if x.get("id") or x.get("url")]
                if not st:
                    continue
                # (identifiant : le premier flux Xtream, pour le guide et le replay, même si Netplus passe d'abord)
                xid = next((x["id"] for x in st if x["id"]), "")
                ch = {"id": xid or st[0]["url"], "url": st[0]["url"], "streams": st, "name": c["name"], "gid": c.get("gid") or c["name"], "logo": logo_pick(c.get("logos") or [c.get("logo", "")]),
                      "logo_src": c.get("logo", ""), "logos": [x for x in (c.get("logos") or [c.get("logo", "")]) if x], "num": num,
                      "kind": "live", "group": title, "archive": max(x["archive_days"] for x in st),
                      "hue": rnd.random() if rnd else 0.6}
                lst.append(ch)
                self._flat.append(ch)
            self._channels[str(gi)] = lst
            self._groups.append({"id": str(gi), "name": title, "count": len(lst)})
        self.changed.emit()

    # -- test de synchronisation Canal+ Caraïbes / métropole (lancé par la boîte aux lettres, télé à l'arrêt) --
    def sync_pairs(self):
        raw = getattr(self, "_raw", None) or []
        np, metro = {}, {}
        for c in raw:
            k = lineup.key(c["name"])
            if c.get("url") and "netplus" in c["url"].lower():
                np.setdefault(k, c["url"])
            elif c.get("xtream") and not lineup.is_caribbean(c) and not lineup.is_reunion(c) and c.get("country") == "fr":
                metro.setdefault(k, c["id"])
        pairs, seen = [], set()
        for c in raw:
            k = lineup.key(c["name"])
            if lineup.is_caribbean(c) and k in np and k in metro and k not in seen and self.xt:
                seen.add(k)
                pairs.append((k, lineup.display(c["name"]), np[k], self.xt.live_url(metro[k]), self.xt.live_url(c["id"])))
        return pairs[:5]

    def run_sync_check(self, busy):
        pairs = self.sync_pairs()
        if not pairs:
            rep = {"date": time.strftime("%d/%m %H:%M"), "bilan": "aucune chaîne à la fois Caraïbes et Netplus", "chaines": [],
                   "synchrones": []}
        else:
            rep = synccheck.run(pairs, UA, busy, log=lambda m: print(m, flush=True))
        try:
            os.makedirs(DATA, exist_ok=True)
            json.dump(rep, open(CARAIBES, "w"), ensure_ascii=False)
        except OSError:
            pass
        self.regroupRequest.emit()                 # (grille refaite sur le fil de l'interface)
        return rep

    def reapply(self):
        """Chaînes retirées depuis l'iPhone : grille refaite sans recharger le serveur"""
        if getattr(self, "_raw", None) is not None:
            self._set_lineup(build_lineup(self._raw))

    # -- accès depuis l'interface --
    @Property(bool, notify=changed)
    def loading(self):
        return self._loading

    @Property("QVariantList", notify=changed)
    def groups(self):
        return self._groups

    @Slot(int, result="QVariantList")
    def channels(self, gi):
        if 0 <= gi < len(self._groups):
            return self._channels.get(self._groups[gi]["id"], [])
        return []

    # « En cours » à part des autres rangées (09/12) : le retrait d'une affiche ou l'arrêt d'une lecture ne recalcule
    # plus tout le catalogue (des milliers d'affiches converties pour l'interface : 20 s figée sur le Raspberry)
    progressChanged = Signal()

    @Property("QVariantList", notify=changed)
    def movieRows(self):
        return self._movie_rows

    @Property("QVariantList", notify=progressChanged)
    def movieContinue(self):
        cont = [dict(v["item"], progress=v["pos"] / max(1, v["dur"])) for v in WATCH.in_progress("movie") if "item" in v]
        return [{"title": "En cours", "items": cont}] if cont else []

    @Property("QVariantList", notify=changed)
    def seriesRows(self):
        return self._series_rows

    @Property("QVariantList", notify=progressChanged)
    def seriesContinue(self):
        # « En cours » comme sur le téléphone : une affiche par série, sur l'épisode le plus récent. Un épisode vu
        # jusqu'au bout garde la série dans « En cours », sur l'épisode suivant (09/12 : S01E01 vu en entier depuis la
        # recherche, la série n'apparaissait nulle part)
        cont, seen = [], set()
        eps = sorted((v for v in WATCH.items.values() if v.get("kind") == "episode" and v.get("pos", 0) > 60),
                     key=lambda v: -v.get("t", 0))
        for v in eps:
            it = v.get("item") or {}
            sid = it.get("series")
            if not sid or sid in seen:
                continue
            seen.add(sid)
            done = v["pos"] >= v.get("dur", 1) * 0.95
            cont.append({"id": sid, "name": it.get("seriesName") or it.get("name"), "poster": it.get("poster") or "",
                         "kind": "series", "hue": 0.6, "progress": 0 if done else v["pos"] / max(1, v["dur"]),
                         "sub": ("après S%s É%s" if done else "S%s É%s") % (it.get("season"), it.get("episode"))})
        return [{"title": "En cours", "items": cont, "total": len(cont)}] if cont else []

    @Slot(str, result="QVariantList")
    def allItems(self, key):
        """Catégorie entière (ouverte depuis le nom de la rangée), comme « Tout (N) » sur le téléphone"""
        return list(getattr(self, "_full", {}).get(key, []))

    # -- recherche (texte tapé sur le téléphone) --
    @Slot(str)
    def search(self, q):
        words = [w for w in lineup.fold(q or "").split() if w]
        def hit(name):
            n = lineup.fold(name or "")
            return all(w in n for w in words)
        rows = []
        if words:
            chans = []
            for blk in self._groups:
                for c in self._channels.get(blk["id"], []):
                    if hit(c.get("name")) and c.get("streams"):
                        st = c["streams"][0]
                        chans.append({"kind": "live", "id": st.get("id"), "url": st.get("url") or "", "name": c["name"],
                                      "poster": c.get("logo") or "", "streams": c["streams"]})
            mv = [m for m in getattr(self, "_all_movies", []) if hit(m["name"])][:60]
            se = [x for x in getattr(self, "_all_series", []) if hit(x["name"])][:60]
            for title, items in (("Chaînes", chans[:40]), ("Films", mv), ("Séries", se)):
                if items:
                    rows.append({"title": "%s · « %s »" % (title, q), "items": items})
            if not rows:
                rows = [{"title": "Aucun résultat pour « %s »" % q, "items": []}]
        self._search_rows = rows
        self.changed.emit()

    @Property("QVariantList", notify=changed)
    def searchRows(self):
        return getattr(self, "_search_rows", [])

    @Slot(str, result="QVariantMap")
    def epg(self, sid):
        """Programme en cours et suivant (chargé en fond la première fois)"""
        if self.demo:
            return self._epg.get(sid, {})
        e = self._epg.get(sid)
        now = time.time()
        # rechargé à la fin de l'émission en cours, et au plus tard toutes les 15 min (2/12 : le titre restait
        # figé sur la première émission chargée) ; la progression est recalculée à chaque lecture
        # (au plus une fois par minute : guide sans émission en cours = rechargement à chaque affichage, vu le 08/12)
        stale = e is None or (not e.get("_loading") and now - e.get("_t", 0) > 60 and (
            now > e.get("_stop", 0) > 0 or now - e.get("_t", 0) > 900))
        if stale and self.xt:
            self._epg[sid] = dict(e or {}, _loading=True, _t=now)
            threading.Thread(target=self._load_epg, args=(sid,), daemon=True).start()
        e = self._epg.get(sid) or {}
        if e.get("_start") and e.get("_stop"):
            e["progress"] = max(0.0, min(1.0, (now - e["_start"]) / max(1, e["_stop"] - e["_start"])))
        return e

    def _load_epg(self, sid):
        import base64
        try:
            d = self.xt.api("get_short_epg", stream_id=sid, limit=6)
            lst = d.get("epg_listings", []) if isinstance(d, dict) else []
            def title(e):
                try:
                    return base64.b64decode(e.get("title", "")).decode("utf-8", "replace")
                except Exception:
                    return e.get("title", "")
            # L'émission en cours est celle dont l'horaire contient l'heure actuelle (08/12 : la première de la
            # liste était prise d'office ; le serveur renvoie parfois l'émission précédente en tête, d'où un titre
            # qui ne correspondait pas à l'image sur plusieurs chaînes)
            def ts(e, k):
                try:
                    return int(e.get(k) or 0)
                except (TypeError, ValueError):
                    return 0
            lst = sorted(lst, key=lambda e: ts(e, "start_timestamp"))
            t_now = time.time()
            i = next((j for j, e in enumerate(lst) if ts(e, "start_timestamp") <= t_now < ts(e, "stop_timestamp")), None)
            if i is None and lst:
                first = lst[0]
                print("guide : aucune émission en cours pour %s (première à %+.0f min) : guide décalé ?" % (
                    sid, (ts(first, "start_timestamp") - t_now) / 60), flush=True)
                i = next((j for j, e in enumerate(lst) if ts(e, "start_timestamp") > t_now), len(lst) - 1)
            now = lst[i] if lst else {}
            nxt = lst[i + 1] if lst and i + 1 < len(lst) else {}
            out = {"now": title(now) if now else "", "next": title(nxt) if nxt else ""}
            if now.get("start_timestamp"):
                a, b = int(now["start_timestamp"]), int(now["stop_timestamp"])
                out.update(start=time.strftime("%H:%M", time.localtime(a)), end=time.strftime("%H:%M", time.localtime(b)),
                           progress=max(0.0, min(1.0, (time.time() - a) / max(1, b - a))), _start=a, _stop=b)
            out["_t"] = time.time()
            self._epg[sid] = out
            self.epgReady.emit(sid)
        except Exception:
            e = self._epg.get(sid) or {}
            e.pop("_loading", None)
            self._epg[sid] = e

    @Property("QVariantList", notify=changed)
    def allChannels(self):
        return self._flat

    guideReady = Signal(str)

    @Slot(str, result="QVariantList")
    def guide(self, sid):
        """Programmes d'une chaîne (passés et à venir), demandés au serveur la première fois"""
        g = self._guides.get(sid)
        # grille rechargée au bout d'une heure (09/12 : le parcours des chaînes la consulte pour ◀▶ programmes)
        if g is not None and time.time() - self._guides_t.get(sid, 0) < 3600:
            return g
        self._guides_t[sid] = time.time()
        if g:
            self._pool.submit(self._load_guide, sid)
            return g
        self._guides[sid] = []
        if self.demo:
            self._guides[sid] = self._fake_guide(sid)
            return self._guides[sid]
        self._pool.submit(self._load_guide, sid)
        return []

    def _load_guide(self, sid):
        import base64
        try:
            d = self.xt.api("get_simple_data_table", stream_id=sid) or {}
            now = time.time()
            ch = next((c for c in self._flat if c["id"] == sid), {})
            days = ch.get("archive", 0)
            out = []
            for e in d.get("epg_listings", []) if isinstance(d, dict) else []:
                try:
                    a, b = int(e["start_timestamp"]), int(e["stop_timestamp"])
                except Exception:
                    continue
                def dec(v):
                    try:
                        return base64.b64decode(v or "").decode("utf-8", "replace")
                    except Exception:
                        return v or ""
                arch = days > 0 and b < now and a > now - days * 86400 and str(e.get("has_archive", "1")) != "0"
                out.append({"start": a, "stop": b, "title": dec(e.get("title")), "desc": dec(e.get("description")), "archive": arch})
            out.sort(key=lambda x: x["start"])
            self._guides[sid] = out
            self.guideReady.emit(sid)
        except Exception:
            pass

    def _fake_guide(self, sid):
        rnd = random.Random(sid)
        t = (int(time.time()) // 1800) * 1800 - 6 * 3600
        out = []
        titles = ["Journal", "Magazine", "Film", "Série", "Match en direct", "Documentaire", "Jeu", "Météo", "Talk-show", "Reportage"]
        while t < time.time() + 12 * 3600:
            d = rnd.choice([1800, 1800, 3600, 5400, 2700])
            out.append({"start": t, "stop": t + d, "title": rnd.choice(titles), "desc": "", "archive": t + d < time.time()})
            t += d
        return out

    @Slot(str, float, float, str, result=str)
    def record(self, sid, start, stop, title):
        """Enregistrement demandé sur un fil à part (le relais peut mettre du temps) ; résultat en notice"""
        threading.Thread(target=lambda: self.notice.emit(self._record(sid, start, stop, title) + " : " + title),
                         daemon=True).start()
        return "Demande d'enregistrement envoyée"

    def _record(self, sid, start, stop, title):
        """Enregistrement par le relais (clé USB) : à venir = à l'heure de diffusion, passé = depuis le replay"""
        if self.demo or not self.xt:
            return "démonstration"
        ch = next((c for c in self._flat if c["id"] == sid), {})
        try:
            if stop > time.time():
                q = {"u": self.xt.live_url(sid), "title": title, "channel": ch.get("name", ""), "start": int(start), "stop": int(stop)}
                path = "/rec/schedule"
            else:
                q = {"u": self.xt.timeshift_url(sid, start, stop), "title": title, "channel": ch.get("name", ""),
                     "start": int(start), "duration": int(stop - start),
                     "expires": int(start + ch.get("archive", 7) * 86400)}
                path = "/rec/add"
            d = fetch_json(RELAY + path + "?" + urllib.parse.urlencode(q), timeout=20)
            return "Enregistrement prévu" if d.get("id") else (d.get("error") or "refusé")
        except Exception as e:
            return "Raspberry : %s" % str(e)[:60]

    @Slot(str)
    def requestEpisodes(self, series_id):
        """Épisodes demandés au fournisseur sur un fil à part (07/12 : demandés sur le fil de l'interface, le
        fournisseur muet a figé les menus 36,6 s, plus aucune touche). Gardés 15 min."""
        sid = str(series_id)
        cache = self.__dict__.setdefault("_eps", {})
        hit = cache.get(sid)
        if hit and time.time() - hit[0] < 900:
            QTimer.singleShot(0, lambda: self.episodesReady.emit(sid, hit[1], ""))
            return

        def work():
            try:
                eps = self.episodes(sid)
                cache[sid] = (time.time(), eps)
                self.episodesReady.emit(sid, eps, "")
            except Exception as e:
                self.episodesReady.emit(sid, [], str(e)[:80])
        threading.Thread(target=work, daemon=True).start()

    nextEpisodeReady = Signal("QVariantMap", str)

    @Slot("QVariantMap")
    def requestNextEpisode(self, cur):
        """Épisode qui suit celui qui vient de finir (enchaînement automatique, 09/12 : rien ne s'enchaînait, l'écran
        restait sur « Ouverture de l'épisode… » après la fin). Demandé hors de l'interface."""
        cur = dict(cur)
        sid = str(cur.get("series") or "")

        def work():
            try:
                hit = self.__dict__.setdefault("_eps", {}).get(sid)
                eps = hit[1] if hit and time.time() - hit[0] < 900 else self.episodes(sid)
                self._eps[sid] = (time.time(), eps)
                ids = [str(e.get("id")) for e in eps]
                i = ids.index(str(cur.get("id"))) if str(cur.get("id")) in ids else -1
                if i < 0:
                    self.nextEpisodeReady.emit({}, "épisode introuvable dans la série")
                elif i + 1 >= len(eps):
                    self.nextEpisodeReady.emit({}, "dernier épisode")
                else:
                    self.nextEpisodeReady.emit(dict(eps[i + 1]), "")
            except Exception as e:
                self.nextEpisodeReady.emit({}, str(e)[:80])
        if not sid:
            QTimer.singleShot(0, lambda: self.nextEpisodeReady.emit({}, "série inconnue"))
            return
        threading.Thread(target=work, daemon=True).start()

    def episodes(self, series_id):
        """Épisodes d'une série, toutes saisons à la suite (appelé hors de l'interface)"""
        if self.demo:
            return [{"id": "%se%d" % (series_id, i), "name": "Épisode %d" % (i + 1), "season": 1 + i // 8, "episode": 1 + i % 8,
                     "ext": "mkv", "kind": "episode"} for i in range(16)]
        info = self.xt.api("get_series_info", series_id=series_id) or {}
        meta = info.get("info") or {}
        # fiche de la série (comme le téléphone) : synopsis, affiche, genre, année, note
        if not hasattr(self, "_smeta"):
            self._smeta = {}
        self._smeta[str(series_id)] = {
            "name": meta.get("name") or "", "plot": (meta.get("plot") or "").strip(), "poster": meta.get("cover") or "",
            "genre": meta.get("genre") or "", "year": (meta.get("releaseDate") or meta.get("release_date") or "")[:4],
            "rating": str(meta.get("rating") or "")}
        out = []
        for season, eps in sorted((info.get("episodes") or {}).items(), key=lambda kv: int(kv[0])):
            for e in eps:
                ei = e.get("info") or {}
                out.append({"id": str(e.get("id")), "name": e.get("title") or "", "season": int(season),
                            "episode": int(e.get("episode_num") or 0), "ext": e.get("container_extension") or "mp4",
                            "kind": "episode", "plot": (ei.get("plot") or "").strip(), "duration": ei.get("duration") or "",
                            "series": str(series_id), "seriesName": meta.get("name") or "", "poster": meta.get("cover") or ""})
        return out

    @Slot(str, result="QVariantMap")
    def seriesMeta(self, series_id):
        return dict(getattr(self, "_smeta", {}).get(str(series_id), {}))

    @Slot(str, str, result="QVariantMap")
    def resumeOf(self, kind, vid):
        """Lecture déjà commencée de ce film ou épisode : position, pour « Reprendre à … » sur la fiche"""
        w = WATCH.get("%s:%s" % (kind, vid))
        if w and 60 < w.get("pos", 0) < w.get("dur", 1) * 0.95:
            p = int(w["pos"])
            return {"pos": p, "dur": w.get("dur", 0),
                    "label": ("%d:%02d:%02d" % (p // 3600, p % 3600 // 60, p % 60)) if p >= 3600 else "%d:%02d" % (p // 60, p % 60)}
        return {}

    @Slot(str, str, result="QVariantMap")
    def watchedOf(self, kind, vid):
        """Avancement d'un épisode pour la liste de la fiche série : part vue (0 à 1), vu en entier"""
        w = WATCH.get("%s:%s" % (kind, vid))
        if not w or w.get("pos", 0) < 30:
            return {}
        f = min(1.0, w.get("pos", 0) / max(1, w.get("dur", 1)))
        return {"progress": f, "done": f >= 0.95}

    @Slot(str, str)
    def forgetProgress(self, kind, vid):
        """Retire l'étiquette « En cours » d'un film, ou de toute une série (kind « series »)"""
        if kind == "series":
            WATCH.remove(lambda k, v: v.get("kind") == "episode" and str((v.get("item") or {}).get("series")) == str(vid))
        else:
            WATCH.remove(lambda k, v: k == "%s:%s" % (kind, vid))
        t0 = time.time()
        self.progressChanged.emit()
        print("En cours : %s %s retiré (interface %.2f s)" % (kind, vid, time.time() - t0), flush=True)

    @Slot(str)
    def forgetAll(self, kind):
        """Vide « En cours » des films (« movie ») ou des séries (« episode »)"""
        WATCH.remove(lambda k, v: v.get("kind") == kind)
        self.progressChanged.emit()

    @Slot(str, result="QVariantMap")
    def seriesResume(self, series_id):
        """Épisode en cours de la série (le plus récent), pour « Reprendre »"""
        for v in WATCH.in_progress("episode"):
            it = v.get("item") or {}
            if it.get("series") == str(series_id):
                return dict(it, progress=v["pos"] / max(1, v["dur"]))
        return {}


# ---------------------------------------------------------------- lecture (mpv)

# ---------------------------------------------------------------- sonde (un mois et plus)
# Note tout ce qui se passe pendant une lecture : délai avant l'image, attentes et coupures, image figée,
# saccades, définition et débit, décodeur, reprise de lecture, erreurs, flux changé ; et la santé du Raspberry
# (température, ralentissement, Wi-Fi, VPN). « Signaler » (iPhone) fige les 2 dernières minutes avec le contexte.
# Rapport : http://tvlibre.local:8091/sonde/rapport  (aucun identifiant IPTV dedans)

import collections
import datetime
import statistics
import subprocess

SONDE = os.path.join(DATA, "sonde")
KEEP_DAYS = 45


def _sh(cmd, timeout=5):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except Exception:
        return ""


def _mask(u):
    u = re.sub(r"/(live|movie|series|timeshift)/[^/]+/[^/]+/", r"/\1/***/***/", u or "")
    return re.sub(r"tok_[^/\s'\"]+", "tok_***", u)          # (jeton Netplus : jamais hors du Raspberry)


class Probe:
    STEP = 2.0

    def __init__(self):
        self.player = None
        self.renders = 0                      # compteur d'images dessinées (incrémenté par le rendu vidéo)
        self._r0 = (time.time(), 0, 0, 0, 0)
        self._fd_alarm = {}
        self._cpu0 = None
        self._jerky = 0
        self._fds = {}
        self.lock = threading.Lock()
        self.s = None                         # lecture en cours
        self.ring = collections.deque(maxlen=60)   # 2 min d'échantillons
        self.sys = {}
        self._sys_at = 0
        os.makedirs(SONDE, exist_ok=True)
        self._purge()
        threading.Thread(target=self._loop, daemon=True).start()
        # (capture de la sortie : faite désormais par la boîte noire, service à part)

    # -- écriture --
    def write(self, _ev, **kw):
        rec = {"t": round(time.time(), 1), "ev": _ev}
        rec.update(kw)
        try:
            day = datetime.date.today().isoformat()
            with open(os.path.join(SONDE, day + ".jsonl"), "a") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _purge(self):
        lim = time.time() - KEEP_DAYS * 86400
        for n in os.listdir(SONDE):
            p = os.path.join(SONDE, n)
            try:
                if os.path.getmtime(p) < lim:
                    os.remove(p)
            except OSError:
                pass

    # -- cycle de vie d'une lecture --
    def begin(self, it, start, url):
        with self.lock:
            if self.s:
                self._end_locked("autre lecture")
            self.s = {"kind": it.get("kind"), "name": it.get("name") or it.get("title"), "id": str(it.get("id")),
                      "ext": it.get("ext"), "url": _mask(url), "t0": time.time(), "start": start, "first": None,
                      "stall_since": None, "stalls": [], "frozen_since": None, "frozen": 0, "drops0": None,
                      "flags": collections.Counter(), "low_since": None, "last_pos": None, "last_pos_t": time.time(),
                      "w": None, "h": None, "codec": None, "hwdec": None, "streams_tried": 1}
        self.write("ouverture", kind=it.get("kind"), name=self.s["name"], url=self.s["url"], ext=it.get("ext"),
                   reprise=round(start, 1) if start else 0)

    def event(self, _ev, **kw):
        with self.lock:
            s = self.s
            if s and _ev == "flux suivant":
                s["streams_tried"] += 1
        self.write(_ev, name=(s or {}).get("name"), **kw)

    def end(self, reason):
        with self.lock:
            self._end_locked(reason)

    def _end_locked(self, reason):
        s, self.s = self.s, None
        if not s:
            return
        if s["stall_since"]:
            s["stalls"].append(time.time() - s["stall_since"])
        self.write("fin", name=s["name"], kind=s["kind"], raison=reason, duree=round(time.time() - s["t0"]),
                   image_apres=round(s["first"] - s["t0"], 1) if s["first"] else None,
                   attentes=len(s["stalls"]), attente_totale=round(sum(s["stalls"]), 1), fige_s=round(s["frozen"]),
                   definition="%sx%s" % (s["w"], s["h"]) if s["w"] else None, codec=s["codec"], hwdec=s["hwdec"],
                   flux_essayes=s["streams_tried"], drapeaux=dict(s["flags"]),
                   son={k: v for k, v in (s.get("son") or {}).items() if k in ("codec", "frequence", "canaux", "format")}
                   | ({"kbps_moyen": round(sum(s["son"]["kbps"]) / len(s["son"]["kbps"]))} if (s.get("son") or {}).get("kbps") else {}))

    def mark(self, origin="iPhone"):
        """« Signaler » : ce que voyait l'utilisateur, avec les 2 dernières minutes"""
        with self.lock:
            s = dict(self.s or {})
            ring = list(self.ring)
        self.write("signalé", origine=origin, name=s.get("name"), kind=s.get("kind"), url=s.get("url"),
                   en_lecture_depuis=round(time.time() - s["t0"]) if s.get("t0") else None,
                   systeme=self.sys, echantillons=ring)

    # -- mesures --
    def _system(self):
        now = time.time()
        if now - self._sys_at < 60:
            return self.sys
        self._sys_at = now
        d = {}
        try:
            d["temp"] = round(int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000, 1)
        except Exception:
            pass
        thr = _sh(["vcgencmd", "get_throttled"])
        if "=" in thr:
            d["ralenti"] = thr.split("=")[1]
        try:
            for line in open("/proc/net/wireless").read().splitlines()[2:]:
                parts = line.split()
                d["wifi_qualite"] = float(parts[2].rstrip("."))
                d["wifi_signal_dbm"] = float(parts[3].rstrip("."))
        except Exception:
            pass
        try:
            d["charge"] = os.getloadavg()[0]
        except Exception:
            pass
        try:
            st = fetch_json(RELAY + "/status", timeout=4) or {}
            v = st.get("vpn") or {}
            d["vpn"] = bool(v.get("connected"))
            if v.get("server"):
                d["vpn_serveur"] = v.get("server")
        except Exception:
            d["vpn"] = None
        if self.sys.get("vpn") and d.get("vpn") is False:
            self.write("vpn coupé")
        if d.get("ralenti") not in (None, "0x0") and d.get("ralenti") != self.sys.get("ralenti"):
            self.write("raspberry ralenti", code=d.get("ralenti"), temp=d.get("temp"))
        self.sys = d
        return d

    def _get(self, m, name):
        # (m["…"] lit une OPTION de mpv, pas une propriété : time-pos, video-params… restaient vides, d'où une sonde
        #  aveugle — aucune image notée, « démarrage lent » partout. Les propriétés se lisent en attribut.)
        try:
            return getattr(m, name.replace("-", "_"))
        except Exception:
            return None

    def _loop(self):
        last_sample_write = 0
        last_purge = time.time()
        while True:
            time.sleep(self.STEP)
            try:
                self._tick()
                if time.time() - last_sample_write > 30 and self.s:
                    last_sample_write = time.time()
                    if self.ring:
                        self.write("mesure", **self.ring[-1])
                if time.time() - last_purge > 86400:
                    last_purge = time.time()
                    self._purge()
            except Exception as e:
                self.write("erreur sonde", detail=str(e)[:200])

    def _fd_watch(self, p):
        """Fichiers ouverts de l'app, de mpv et du gestionnaire d'écran : une fuite (cause des plantages et saccades
        du 28-29/11) est notée dès 400, puis à chaque doublement"""
        procs = {"app": os.getpid()}
        if p is not None and getattr(p, "external", False) and getattr(p.mpv, "proc", None):
            procs["mpv"] = p.mpv.pid
            if not DRM_VIDEO:
                procs["ecran"] = os.getppid()
        out = {}
        for k, pid in procs.items():
            try:
                fds = os.listdir("/proc/%d/fd" % pid)
            except OSError:
                continue
            out[k] = len(fds)
            if len(fds) >= self._fd_alarm.get(k, 400):
                self._fd_alarm[k] = len(fds) * 2
                kinds = collections.Counter()
                for f in fds:
                    try:
                        kinds[re.sub(r"\d+", "N", os.readlink("/proc/%d/fd/%s" % (pid, f)))] += 1
                    except OSError:
                        pass
                self.write("fuite de fichiers", processus=k, ouverts=len(fds), types=dict(kinds.most_common(4)))
        self._fds = out

    def _tick(self):
        sysd = self._system()
        p = self.player
        m = p.mpv if p else None
        self._fd_watch(p)
        with self.lock:
            s = self.s
        if not s or m is None:
            return
        now = time.time()
        pos = self._get(m, "time-pos")
        vp = self._get(m, "video-params") or {}
        buffering = bool(self._get(m, "paused-for-cache"))
        paused = bool(self._get(m, "pause"))
        cache = self._get(m, "demuxer-cache-duration")
        drops = (self._get(m, "frame-drop-count") or 0) + (self._get(m, "decoder-frame-drop-count") or 0)
        vbr = self._get(m, "video-bitrate")
        fps = self._get(m, "estimated-vf-fps")
        w, h = vp.get("w"), vp.get("h")
        # fluidité : images dessinées par seconde, comparées à la cadence de la vidéo
        vfps = self._get(m, "container-fps") or fps
        mistimed = self._get(m, "mistimed-frame-count") or 0
        delayed = self._get(m, "vo-delayed-frame-count") or 0
        vo_drops = self._get(m, "frame-drop-count") or 0
        t0, r0, vd0, mt0, dl0 = self._r0
        dt = max(0.5, now - t0)
        self._r0 = (now, self.renders, vo_drops, mistimed, delayed)
        if getattr(p, "external", False):
            # mpv à part : images affichées = cadence de la vidéo moins les images jetées par l'affichage
            drawn = max(0.0, vfps - max(0, vo_drops - vd0) / dt) if vfps else 0.0
        else:
            drawn = (self.renders - r0) / dt
        mist_rate = max(0, mistimed - mt0) / dt          # images affichées au mauvais moment, par seconde
        del_rate = max(0, delayed - dl0) / dt            # images en retard sur l'écran, par seconde
        # charge du processeur par l'app (%)
        cpu = None
        try:
            st = open("/proc/self/stat").read().split(")")[-1].split()
            ticks = int(st[11]) + int(st[12])
            if self._cpu0:
                cpu = round(100.0 * (ticks - self._cpu0[1]) / os.sysconf("SC_CLK_TCK") / max(0.5, now - self._cpu0[0]))
            self._cpu0 = (now, ticks)
        except Exception:
            pass
        smp = {"pos": round(pos, 1) if pos is not None else None, "attente": buffering, "pause": paused,
               "affiche_ips": round(drawn, 1), "video_ips": round(vfps, 1) if vfps else None, "cpu": cpu,
               "decalees": mistimed, "retardees": delayed, "decalees_s": round(mist_rate, 1),
               "retardees_s": round(del_rate, 1), "fichiers": self._fds,
               "reserve_s": round(cache, 1) if cache is not None else None, "def": "%sx%s" % (w, h) if w else None,
               "debit_kbps": int(vbr / 1000) if vbr else None, "ips": round(fps, 1) if fps else None,
               "pertes": drops, "temp": sysd.get("temp"), "wifi": sysd.get("wifi_signal_dbm"), "vpn": sysd.get("vpn")}
        self.ring.append(smp)
        with self.lock:
            if self.s is not s:
                return
            if w and not s["w"]:
                s["w"], s["h"] = w, h
                s["codec"] = self._get(m, "video-codec")
                s["hwdec"] = self._get(m, "hwdec-current")
            # première image
            if s["first"] is None and pos is not None and w:
                s["first"] = now
                self.write("image", name=s["name"], apres_s=round(now - s["t0"], 1), definition="%sx%s" % (w, h),
                           codec=s["codec"], hwdec=s["hwdec"])
                if s["start"] and abs((pos or 0) - s["start"]) > 15:
                    s["flags"]["reprise ratée"] += 1
                    self.write("reprise ratée", name=s["name"], demandee=round(s["start"]), obtenue=round(pos or 0))
            if s["first"] is None and now - s["t0"] > 20 and not s["flags"]["démarrage lent"]:
                s["flags"]["démarrage lent"] += 1
                self.write("démarrage lent", name=s["name"], attente_s=round(now - s["t0"]))
            # attentes (réserve vide)
            if buffering and not s["stall_since"] and s["first"]:
                s["stall_since"] = now
            elif not buffering and s["stall_since"]:
                d = now - s["stall_since"]
                s["stalls"].append(d)
                s["stall_since"] = None
                self.write("attente", name=s["name"], duree_s=round(d, 1), reserve_s=smp["reserve_s"])
            # image figée : la position n'avance plus sans pause ni attente annoncée
            if pos is not None and s["last_pos"] is not None and abs(pos - s["last_pos"]) < 0.05 and not paused and not buffering:
                if s["frozen_since"] is None:
                    s["frozen_since"] = now
            elif s["frozen_since"] is not None:
                d = now - s["frozen_since"]
                if d > 4:
                    s["frozen"] += d
                    s["flags"]["image figée"] += 1
                    self.write("image figée", name=s["name"], duree_s=round(d, 1))
                s["frozen_since"] = None
            if pos is not None:
                s["last_pos"] = pos
            # saccades d'affichage : moins de 85 % des images de la vidéo réellement dessinées, 3 mesures de suite (6 s)
            if s["first"] and vfps and not paused and not buffering and pos is not None:
                # (trois indices, chacun suffit : images manquantes, images au mauvais moment, images en retard)
                if drawn < 0.85 * vfps or mist_rate > 2 or del_rate > 1:
                    self._jerky += 1
                    if self._jerky == 3:
                        s["flags"]["saccades"] += 1
                        self.write("saccades", name=s["name"], affiche_ips=round(drawn, 1), video_ips=round(vfps, 1),
                                   cpu=cpu, hwdec=s["hwdec"], decalees=mistimed, retardees=delayed,
                                   decalees_s=round(mist_rate, 1), retardees_s=round(del_rate, 1), temp=sysd.get("temp"))
                else:
                    self._jerky = 0
            # saccades : images perdues par minute
            if s["drops0"] is None:
                s["drops0"] = (now, drops)
            elif now - s["drops0"][0] >= 60:
                rate = drops - s["drops0"][1]
                if rate > 30:
                    s["flags"]["saccades"] += 1
                    self.write("saccades", name=s["name"], pertes_par_min=rate, hwdec=s["hwdec"], temp=sysd.get("temp"))
                s["drops0"] = (now, drops)
            # image de mauvaise qualité (direct) : basse définition ou débit trop faible pendant 20 s
            low = None
            if s["first"] and h:
                if h < 700:
                    low = "basse définition (%sp)" % h
                elif vbr and h >= 700 and vbr < 1_200_000:
                    low = "débit faible (%d kb/s en %sp)" % (vbr / 1000, h)
            if low:
                s["low_since"] = s["low_since"] or now
                if now - s["low_since"] > 20:
                    s["low_since"] = None
                    s["flags"]["qualité faible"] += 1
                    self.write("qualité faible", name=s["name"], detail=low)
                    if s["kind"] == "live" and p is not None:
                        p.qualityLow.emit()           # flux suivant de la chaîne, s'il y en a un
            else:
                s["low_since"] = None
        self._audio_tick(m, s, now)

    # -- capteur de son (08/12 : son métallique sans aucune trace dans la boîte noire) --
    # Ce qu'il relève : format du son à la source (codec, débit, fréquence, canaux) et à la sortie, correction de
    # vitesse appliquée pour suivre l'écran, erreurs du décodeur son, coupures de la sortie, paquets de son abîmés.
    # Tout écart devient un événement « son » daté, avec sa cause probable, et un drapeau de la séance.
    SON_MIN_KBPS = 64

    def _audio_tick(self, m, s, now):
        a = s.setdefault("son", {"vu": False, "kbps": [], "corr": [], "alerte": {}})
        if not a["vu"] and s["first"]:
            ap = self._get(m, "audio-params") or {}
            ao = self._get(m, "audio-out-params") or {}
            if ap:
                a["vu"] = True
                a.update(codec=self._get(m, "audio-codec-name"), frequence=ap.get("samplerate"),
                         canaux=ap.get("channel-count"), format=ap.get("format"),
                         sortie_frequence=ao.get("samplerate"), sortie_canaux=ao.get("channel-count"))
                self.write("son", name=s["name"], codec=a["codec"], frequence=a["frequence"], canaux=a["canaux"],
                           sortie="%s Hz, %s canaux" % (a["sortie_frequence"], a["sortie_canaux"]))
        kb = self._get(m, "audio-bitrate")
        if kb:
            a["kbps"] = (a["kbps"] + [kb / 1000])[-15:]
        corr = self._get(m, "audio-speed-correction")
        if corr:
            a["corr"] = (a["corr"] + [corr])[-8:]
        recent = [e for e in list(AUDIO_EV) if e[0] > now - 20 and e[0] >= s["t0"]]
        dec = [e for e in recent if e[1] == "décodeur"]
        und = [e for e in recent if e[1] == "sortie"]
        bad = [e for e in recent if e[1] == "paquet"]
        issues = []
        if len(dec) >= 3:
            issues.append(("décodeur", "%d erreurs du décodeur son en 20 s (son abîmé à la source ou paquets perdus) : %s"
                           % (len(dec), dec[-1][2][:120])))
        if len(und) >= 2:
            issues.append(("sortie", "%d coupures de la sortie son en 20 s (le Pi ne fournit pas le son à temps)" % len(und)))
        if len(bad) >= 3:
            issues.append(("paquets", "%d paquets abîmés en 20 s dans le flux (pertes réseau)" % len(bad)))
        if len(a["corr"]) >= 5 and all(abs(c - 1) > 0.005 for c in a["corr"][-5:]):
            issues.append(("vitesse", "son accéléré ou ralenti de %.1f %% pour suivre l'écran (peut donner un son métallique)"
                           % ((a["corr"][-1] - 1) * 100)))
        if len(a["kbps"]) >= 10 and now - s["t0"] > 20:
            avg = sum(a["kbps"]) / len(a["kbps"])
            if avg < self.SON_MIN_KBPS:
                issues.append(("débit", "son très compressé à la source : %.0f kbit/s (%s) ; sonne métallique sur tout appareil"
                               % (avg, a.get("codec") or "?")))
        for kind, detail in issues:
            if now - a["alerte"].get(kind, 0) > 120:     # (une alerte par cause toutes les 2 min au plus)
                a["alerte"][kind] = now
                s["flags"]["son : " + kind] += 1
                self.write("son abîmé", name=s["name"], cause=kind, detail=detail,
                           codec=a.get("codec"), frequence=a.get("frequence"), canaux=a.get("canaux"))
                print("son abîmé (%s) : %s" % (s["name"], detail), flush=True)

    # -- sonde de sortie : ce qui part réellement vers la télé (image finale composée par cage) --
    def _screen_loop(self):
        """4 captures/s de l'écran final, en miniature : un « écran noir » est noté (avec sa durée) quand l'image envoyée
        à la télé devient noire pendant une lecture alors qu'elle ne l'était pas, quelle qu'en soit la cause."""
        import shutil as _sh
        if not _sh.which("grim"):
            return
        black_since, bright = None, False
        while True:
            time.sleep(0.25)
            with self.lock:
                s = self.s
            if not s or not s.get("first"):
                black_since, bright = None, False
                continue
            try:
                r = subprocess.run(["grim", "-t", "ppm", "-s", "0.05", "-"], capture_output=True, timeout=3)
                data = r.stdout
                parts = data.split(b"\n", 3)
                px = parts[3] if len(parts) == 4 else b""
                if not px:
                    continue
                luma = sum(px) / len(px)
            except Exception:
                continue
            now = time.time()
            if luma < 10:
                if bright and black_since is None:
                    black_since = now
            else:
                if black_since is not None:
                    d = now - black_since
                    with self.lock:
                        if self.s is s:
                            s["flags"]["écran noir"] += 1
                    self.write("écran noir", name=s.get("name"), duree_s=round(d, 2))
                    black_since = None
                bright = True

    # -- rapport --
    def report(self, days=31):
        lines, recs = [], []
        since = time.time() - days * 86400
        for n in sorted(os.listdir(SONDE)):
            try:
                for l in open(os.path.join(SONDE, n)):
                    r = json.loads(l)
                    if r.get("t", 0) >= since:
                        recs.append(r)
            except Exception:
                continue
        ends = [r for r in recs if r["ev"] == "fin"]
        imgs = [r["apres_s"] for r in recs if r["ev"] == "image"]
        evc = collections.Counter(r["ev"] for r in recs)
        lines.append("RAPPORT DE LA SONDE TV LIBRE (Raspberry) : %d jours, du %s au %s" % (
            days, datetime.date.fromtimestamp(since).isoformat(), datetime.date.today().isoformat()))
        lines.append("lectures : %d | image après (s) : médiane %s, 90e centile %s, max %s" % (
            len(ends), round(statistics.median(imgs), 1) if imgs else "-",
            round(sorted(imgs)[int(len(imgs) * 0.9)], 1) if imgs else "-", round(max(imgs), 1) if imgs else "-"))
        lines.append("évènements : " + ", ".join("%s %d" % (k, v) for k, v in evc.most_common() if k not in ("mesure",)))
        per = collections.defaultdict(collections.Counter)
        for r in recs:
            if r["ev"] in ("attente", "image figée", "saccades", "qualité faible", "démarrage lent", "reprise ratée",
                           "erreur", "flux suivant", "signalé", "reconnexion", "écran noir"):
                per[r.get("name") or "?"][r["ev"]] += 1
        lines.append("\nPAR CHAÎNE / TITRE (problèmes)")
        for name, c in sorted(per.items(), key=lambda x: -sum(x[1].values()))[:40]:
            lines.append("  %-30s %s" % (name[:30], ", ".join("%s %d" % kv for kv in c.most_common())))
        lines.append("\nSIGNALEMENTS (ce que tu as vu)")
        for r in [r for r in recs if r["ev"] == "signalé"]:
            ring = r.get("echantillons") or []
            att = sum(1 for x in ring if x.get("attente"))
            res = [x.get("reserve_s") for x in ring if x.get("reserve_s") is not None]
            lines.append("  %s  %s (%s) : %d/%d mesures en attente, réserve min %s s, déf %s, débit %s kb/s, pertes %s, "
                         "temp %s, wifi %s dBm, vpn %s" % (
                datetime.datetime.fromtimestamp(r["t"]).strftime("%d/%m %H:%M"), r.get("name"), r.get("kind"), att,
                len(ring), min(res) if res else "-", (ring[-1] if ring else {}).get("def"),
                (ring[-1] if ring else {}).get("debit_kbps"), (ring[-1] if ring else {}).get("pertes"),
                (r.get("systeme") or {}).get("temp"), (r.get("systeme") or {}).get("wifi_signal_dbm"),
                (r.get("systeme") or {}).get("vpn")))
        lines.append("\nERREURS")
        for r in [r for r in recs if r["ev"] in ("erreur", "erreur sonde")][-30:]:
            lines.append("  %s  %s : %s" % (datetime.datetime.fromtimestamp(r["t"]).strftime("%d/%m %H:%M"),
                                            r.get("name"), r.get("detail")))
        temps = [r.get("temp") for r in recs if r["ev"] == "mesure" and r.get("temp")]
        lines.append("\nRASPBERRY : température max %s °C, ralentissements %d, coupures VPN %d" % (
            max(temps) if temps else "-", evc["raspberry ralenti"], evc["vpn coupé"]))
        lines.append("\nDÉTAIL BRUT : http://tvlibre.local:8091/sonde/brut (jsonl)")
        return "\n".join(lines) + "\n"

    def raw(self, days=31):
        out = []
        since = time.time() - days * 86400
        for n in sorted(os.listdir(SONDE)):
            try:
                for l in open(os.path.join(SONDE, n)):
                    if json.loads(l).get("t", 0) >= since:
                        out.append(l)
            except Exception:
                continue
        return "".join(out)


PROBE = Probe()


def screen_hz():
    """Fréquence de la sortie HDMI choisie par le relais (/etc/tvlibre/eglfs.json, « 1920x1080@50 »)"""
    try:
        for o in json.load(open("/etc/tvlibre/eglfs.json")).get("outputs", []):
            m = re.search(r"@(\d+)", o.get("mode", ""))
            if m:
                return int(m.group(1))
    except Exception:
        pass
    return 60


def hdmi_audio_device():
    """Son par la prise HDMI où la télé est branchée (sinon ALSA envoie vers la prise casque du Raspberry).
    Prise HDMI-A-1 → carte vc4hdmi0, HDMI-A-2 → vc4hdmi1 ; la télé est celle qui a des données EDID."""
    try:
        for d in sorted(os.listdir("/sys/class/drm")):
            m = re.match(r"card\d+-HDMI-A-(\d)$", d)
            if not m:
                continue
            try:
                with open(os.path.join("/sys/class/drm", d, "edid"), "rb") as f:
                    if f.read():
                        return "alsa/hdmi:CARD=vc4hdmi%d,DEV=0" % (int(m.group(1)) - 1)
            except OSError:
                pass
    except OSError:
        pass
    return "auto"


# ---------------------------------------------------------------- mpv en processus séparé (affichage par cage)

# Reconnexion au serveur IPTV sans arrêter la lecture (il coupe régulièrement les directs : même principe que
# l'app iPhone) ; en direct, une fin de flux est traitée comme une coupure.
LAVF_VOD = "reconnect=1,reconnect_streamed=1,reconnect_on_network_error=1,reconnect_delay_max=4"
LAVF_LIVE = LAVF_VOD + ",reconnect_at_eof=1"
# HLS (Netplus et autres listes en .m3u8) : sans reconnect_at_eof ni reconnect_streamed, sinon chaque lecture de la
# liste de segments (finie par nature) relance une connexion en boucle (« parse_playlist error », « Empty segment »)
# (sans « reconnect=1 » non plus : à chaque fin de segment ffmpeg retentait une lecture au-delà de la fin, refusée
#  en « 416 », un aller-retour perdu par segment au démarrage, vu sur Netplus le 30/11)
LAVF_HLS = "reconnect_on_network_error=1,reconnect_delay_max=2"


class _EndEv:
    def __init__(self, reason, error=None):
        self.data = type("D", (), {"reason": reason, "error": error})()


class MpvProc:
    """mpv lancé à part, dans sa propre fenêtre sous l'interface (cage, gestionnaire d'écran minimal). Pilotage par son
    canal de commandes (JSON) ; mêmes appels que python-mpv pour le reste de l'app. Raison du changement : mpv dessiné
    dans Qt branché directement sur l'écran laissait un « sync_file » ouvert par image (4 271 après quelques minutes,
    vu le 29/11) et l'image saccadait (20 affichées sur 25)."""

    def __init__(self, opts, sock):
        d = self.__dict__
        d["_lock"], d["_pending"], d["_rid"] = threading.Lock(), {}, 0
        d["_obs"], d["_ev"] = {}, collections.defaultdict(list)
        try:
            os.unlink(sock)
        except OSError:
            pass
        args = ["mpv"]
        for k, v in opts.items():
            k = k.replace("_", "-")
            args.append("--%s=%s" % (k, ("yes" if v else "no") if isinstance(v, bool) else v))
        if os.path.exists("/etc/tvlibre/mpv.conf"):          # réglages d'essai sans mise à jour de l'app
            args.append("--include=/etc/tvlibre/mpv.conf")
        args.append("--input-ipc-server=" + sock)
        d["proc"] = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, bufsize=1, errors="replace")
        threading.Thread(target=self._log, daemon=True).start()
        deadline = time.time() + 20
        while True:
            try:
                c = socket.socket(socket.AF_UNIX)
                c.connect(sock)
                break
            except OSError:
                if self.proc.poll() is not None or time.time() > deadline:
                    raise RuntimeError("mpv ne démarre pas")
                time.sleep(0.1)
        d["_s"] = c
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._watch, daemon=True).start()
        d["version"] = self.get("mpv-version") or ""

    @property
    def pid(self):
        return self.proc.pid

    def _log(self):
        for line in self.proc.stdout:
            line = _mask(line.rstrip())
            print("[mpv]", line, flush=True)
            if re.search(r"failed|Failed|timed out|Error|error|Server returned|refused", line) and "subtitle" not in line:
                MPV_ERR[:] = [line, time.time()]                  # (cause montrée dans le bandeau d'état du direct)
            # capteur de son : erreurs du décodeur son, coupures de la sortie, paquets abîmés
            if "[ffmpeg/audio]" in line or line.startswith("[ad]") or "[ad]" in line[:8]:
                AUDIO_EV.append((time.time(), "décodeur", line))
            elif "underrun" in line.lower():
                AUDIO_EV.append((time.time(), "sortie", line))
            elif "Packet corrupt" in line or "PES packet size mismatch" in line or "Continuity check failed" in line:
                AUDIO_EV.append((time.time(), "paquet", line))
            m_pts = re.search(r"Invalid audio PTS: ([\d.]+) -> ([\d.]+)", line)
            if m_pts:
                back = float(m_pts.group(1)) - float(m_pts.group(2))
                if 2.5 <= back <= 90:
                    LIVE_REWIND.append((time.time(), back))
                    PROBE.event("retour en arrière", recul_s=round(back, 1))
                elif -60 <= back <= -1.5:
                    LIVE_JUMP.append(time.time())          # (trou dans le son : voir _jump_check)
            rc = looplive.recoil(line)
            if rc is not None:
                LIVE_RECOIL.append((time.time(), rc))
            if "Will reconnect" in line and time.time() - self.__dict__.get("_last_rc", 0) > 5:
                self.__dict__["_last_rc"] = time.time()            # (une note toutes les 5 s au plus)
                PROBE.event("reconnexion", detail=line[-160:])

    def _watch(self):
        code = self.proc.wait()
        PROBE.write("erreur", detail="mpv arrêté (code %s)" % code)
        cb = self.__dict__.get("on_death")
        if cb:
            print("mpv arrêté (code %s) : relancé sans arrêter l'app" % code, flush=True)
            cb()
            return
        print("mpv arrêté (code %s) : l'app redémarre" % code, flush=True)
        time.sleep(0.5)
        os._exit(1)

    def _read(self):
        buf = b""
        while True:
            try:
                chunk = self._s.recv(65536)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                rid = msg.get("request_id")
                if rid is not None and "error" in msg and "event" not in msg:
                    w = self._pending.get(rid)
                    if w:
                        w[1] = msg
                        w[0].set()
                    continue
                ev = msg.get("event")
                try:
                    if ev == "property-change":
                        fn = self._obs.get(msg.get("id"))
                        if fn:
                            fn(msg.get("name"), msg.get("data"))
                    elif ev == "client-message":
                        a = msg.get("args") or []
                        if len(a) == 2 and a[0] == "tvkey":
                            for fn in self._ev["tvkey"]:
                                fn(a[1])
                    elif ev == "end-file":
                        for fn in self._ev["end-file"]:
                            fn(_EndEv(msg.get("reason"), msg.get("file_error")))
                except Exception as e:
                    print("mpv : rappel en échec :", e, flush=True)

    def _req(self, cmd, timeout=3.0):
        w = [threading.Event(), None]
        with self._lock:
            self.__dict__["_rid"] += 1
            rid = self._rid
            self._pending[rid] = w
            try:
                self._s.sendall(json.dumps({"command": cmd, "request_id": rid}).encode() + b"\n")
            except OSError:
                self._pending.pop(rid, None)
                return None
        w[0].wait(timeout)
        self._pending.pop(rid, None)
        return w[1]

    def send(self, cmd):
        """Commande sans attendre la réponse de mpv (volume : mpv peut être occupé quelques secondes à relancer le son,
        la commande s'applique dès qu'il est libre ; la télécommande, elle, ne doit jamais attendre)"""
        with self._lock:
            self.__dict__["_rid"] += 1
            try:
                self._s.sendall(json.dumps({"command": cmd, "request_id": self._rid}).encode() + b"\n")
            except OSError:
                pass

    def get(self, name):
        r = self._req(["get_property", name], timeout=1.5)
        return r.get("data") if r and r.get("error") == "success" else None

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self.get(name.replace("_", "-"))

    def __setattr__(self, name, value):
        self._req(["set_property", name.replace("_", "-"), value])

    def command(self, *args):
        return self._req([str(a) if isinstance(a, float) else a for a in args])

    def play(self, url):
        self._req(["loadfile", url, "replace"])

    def loadfile(self, url, start=None):
        if start is None:
            return self.play(url)
        opt = "start=%s" % start
        r = self._req(["loadfile", url, "replace", -1, opt])           # mpv ≥ 0.38
        if not r or r.get("error") != "success":
            self._req(["loadfile", url, "replace", opt])

    def seek(self, s, reference="relative", precision="keyframes"):
        self._req(["seek", s, "%s+%s" % (reference, precision)])

    def property_observer(self, name):
        def deco(fn):
            i = len(self._obs) + 1
            self._obs[i] = fn
            self._req(["observe_property", i, name])
            return fn
        return deco

    def event_callback(self, name):
        def deco(fn):
            self._ev[name].append(fn)
            return fn
        return deco


def wayland_screen():
    """Sortie HDMI de la télé en 1080p 50 Hz (cage prend sinon le mode préféré de la télé, souvent 60 Hz : saccades
    sur les chaînes à 25 images/s) ; l'autre prise éteinte. Mêmes choix que le relais (/etc/tvlibre/eglfs.json)."""
    try:
        outs = json.load(open("/etc/tvlibre/eglfs.json")).get("outputs", [])
    except Exception:
        return
    outs = sorted(outs, key=lambda o: o.get("mode") == "off")          # la télé d'abord, puis la prise éteinte
    for o in outs:
        name = re.sub(r"^HDMI(\d)$", r"HDMI-A-\1", o.get("name", ""))
        m = re.match(r"(\d+x\d+)@(\d+)", o.get("mode", ""))
        tries = [["--output", name, "--off"]] if not m else \
            [["--output", name, "--mode", "%s@%sHz" % (m.group(1), m.group(2))],
             ["--output", name, "--mode", "%s@%s.000000Hz" % (m.group(1), m.group(2))],
             ["--output", name, "--custom-mode", "%s@%sHz" % (m.group(1), m.group(2))]]
        for a in tries:
            try:
                r = subprocess.run(["wlr-randr"] + a, capture_output=True, text=True, timeout=10)
            except Exception as e:
                print("écran :", a, "→", e, flush=True)
                break
            print("écran :", " ".join(a), "→", "ok" if r.returncode == 0 else r.stderr.strip()[:160], flush=True)
            if r.returncode == 0:
                break
    try:
        cur = subprocess.run(["wlr-randr"], capture_output=True, text=True, timeout=10).stdout
        print("écran (état) :", " | ".join(l.strip() for l in cur.splitlines() if "current" in l or l[:1] not in " \t"), flush=True)
    except Exception:
        pass



def drm_output():
    """Prise HDMI de la télé et mode (mêmes choix que le relais : /etc/tvlibre/eglfs.json)"""
    conn, mode = "HDMI-A-2", "1280x720@50"
    try:
        cfg = json.load(open("/etc/tvlibre/eglfs.json"))
        drm_output.device = cfg.get("device") or "/dev/dri/card1"
        for o in cfg.get("outputs", []):
            if o.get("mode", "off") != "off":
                conn = re.sub(r"^HDMI(\d)$", r"HDMI-A-\1", o["name"])
                # (720p 50 Hz : la liaison HDMI d'Agly, avec adaptateur, ne tient pas la 1080p 50 Hz — mire, 29/11)
    except Exception:
        pass
    # La prise que le noyau voit réellement branchée avec une télé (EDID) prime sur le réglage enregistré
    # (1/12 : réglage resté sur la prise 1, vide, mpv « connecteur débranché », écran du Pi sur le démarrage)
    import glob
    for st in sorted(glob.glob("/sys/class/drm/card*-HDMI-A-*/status")):
        try:
            d = os.path.dirname(st)
            if open(st).read().strip() == "connected" and len(open(os.path.join(d, "edid"), "rb").read()) > 0:
                conn = re.search(r"(HDMI-A-\d)$", d).group(1)
                drm_output.device = "/dev/dri/" + re.search(r"(card\d+)-", os.path.basename(d)).group(1)
                break
        except Exception:
            pass
    return conn, mode


class UiOverlay(QObject):
    """Interface dessinée hors écran (processeur) et posée par mpv au-dessus de la vidéo (overlay-add), à chaque
    changement, au plus 20 fois par seconde. Deux fichiers en mémoire alternés pour ne jamais montrer une image
    à moitié écrite."""
    def __init__(self, win, player):
        super().__init__()
        self.win, self.player = win, player
        self.dirty, self.n, self.grabbing, self.last, self.shown = True, 0, False, None, False
        self.paths = ["/dev/shm/tvlibre-ui-%d.bgra" % i for i in (0, 1)]
        win.afterRendering.connect(self._mark, Qt.DirectConnection)
        import queue
        self._job, self._working = queue.Queue(maxsize=1), False
        threading.Thread(target=self._worker, daemon=True).start()
        self.t = QTimer(self)
        self.t.timeout.connect(self._push)
        self.t.start(50)

    def _mark(self):
        if not self.grabbing:               # (la capture elle-même redessine : ne pas boucler)
            self.dirty = True

    def force(self):
        self.dirty, self.last, self.shown = True, None, False

    # Chemin d'une image d'interface vers l'écran. Seule la capture (grabWindow) reste sur le fil de l'interface ;
    # transparence, empreinte, écriture et envoi à mpv se font sur un fil à part. Avant (07/12), tout se faisait
    # sur le fil de l'interface : 250 ms et plus par image, les touches attendaient derrière (menus très lents).
    def _push(self):
        if not self.player.mpv:
            return
        needed = bool(self.win.property("overlayNeeded"))
        # Lecture sans rien à montrer (ni menu, ni bandeau, ni volume) : aucun calque d'interface
        if not needed:
            if self.shown and not self._working:
                self.shown, self.last = False, None
                self.player.mpv.send(["overlay-remove", 0])
            return
        if (not self.dirty and self.shown) or self._working:
            return
        self.dirty = False
        t0 = time.monotonic()
        self.grabbing = True
        try:
            img = self.win.grabWindow()
        except Exception as e:
            print("interface → mpv :", e, flush=True)
            return
        finally:
            self.grabbing = False
        self._grab_ms = (time.monotonic() - t0) * 1000
        self._working = True
        self._job.put((img, t0))

    def _worker(self):
        import queue
        while True:
            img, t0 = self._job.get()
            try:
                self._send_image(img, t0)
            except Exception as e:
                print("interface → mpv :", e, flush=True)
            finally:
                self._working = False

    def _send_image(self, img, t0):
        from PySide6.QtGui import QImage
        import zlib
        mpv = self.player.mpv
        if not mpv:
            return
        now = time.time()
        if now - getattr(self, "_osd_at", 0) > 3:            # taille d'affichage de mpv (720p ou 1080p)
            self._osd_at = now
            w, h = mpv.get("osd-width"), mpv.get("osd-height")
            if w and h and (int(w), int(h)) != getattr(self, "osd", None):
                self.osd = (int(w), int(h))
                self.last = None
        if not getattr(self, "_fmt_noted", False):
            self._fmt_noted = True
            print("interface : image %s, %dx%d, alpha %s" % (img.format(), img.width(), img.height(),
                                                            img.hasAlphaChannel()), flush=True)
        osd = getattr(self, "osd", None)
        if osd and (img.width(), img.height()) != osd:
            img = img.scaled(osd[0], osd[1], Qt.IgnoreAspectRatio, Qt.FastTransformation)
        # Fond de l'interface = couleur clé (#010001) rendue transparente : sur le Pi, Qt hors écran dessine sans
        # canal alpha (RGB32). Le reste est opaque, donc BGRA prémultiplié = mêmes octets, clé mise à zéro.
        img = img.convertToFormat(QImage.Format_RGB32)
        w, h, bpl = img.width(), img.height(), img.bytesPerLine()
        raw = bytes(img.constBits())[: img.sizeInBytes()]
        try:
            import numpy as np
            px = np.frombuffer(raw, dtype=np.uint32).copy()
            px[(px & 0x00FFFFFF) == 0x010001] = 0
            empty = not px.any()
            data = px.tobytes()
        except ImportError:
            from PySide6.QtGui import qRgb
            mask = img.createMaskFromColor(qRgb(1, 0, 1), Qt.MaskOutColor).convertToFormat(QImage.Format_Grayscale8)
            img = img.convertToFormat(QImage.Format_ARGB32)
            img.setAlphaChannel(mask)
            img = img.convertToFormat(QImage.Format_ARGB32_Premultiplied)
            data = bytes(img.constBits())[: img.sizeInBytes()]
            empty = data.count(0) == len(data)
        sig = zlib.crc32(data)
        if sig == self.last:                    # rien n'a changé à l'écran : mpv n'a rien à refaire
            return
        self.last = sig
        if empty:                               # interface entièrement transparente (lecture sans bandeau)
            if self.shown:
                mpv.command("overlay-remove", 0)
                self.shown = False
            return
        path = self.paths[self.n % 2]
        self.n += 1
        with open(path, "wb") as f:
            f.write(data)
        mpv.command("overlay-add", 0, 0, 0, path, 0, "bgra", w, h, bpl)
        self.shown = True
        self.pushes = getattr(self, "pushes", 0) + 1
        cost = time.monotonic() - t0
        lag = time.monotonic() - LAST_KEY[0]
        first = LAST_KEY[0] != getattr(self, "_seen_key", None)
        self._seen_key = LAST_KEY[0]
        if cost > 0.25 or (first and 0.6 < lag < 10):
            print("interface → écran : image %.0f ms (capture %.0f ms), %.1f s après la dernière touche" % (
                cost * 1000, getattr(self, "_grab_ms", 0), lag), flush=True)

LAST_KEY = [0.0]
AUDIO_EV = collections.deque(maxlen=300)   # (heure, type, ligne) : événements du son vus dans le journal de mpv
ESCAPE_KEY = [0.0]                    # dernier appui sur Retour ou Menu (téléphone ou télécommande de la télé)
APP_T0 = time.monotonic()
RESCUE_LOG = os.path.join(DATA, "secours.log")


def stall_watch(app):
    """Boîte noire de l'interface : la boucle de l'app ne tourne plus pendant plus de 0,4 s (menu qui rame, touches
    sans effet) : on note la durée et l'endroit exact du code où elle est bloquée (pile), dans le journal et la sonde."""
    import traceback
    beat = [time.monotonic()]
    t = QTimer(app)
    t.timeout.connect(lambda: beat.__setitem__(0, time.monotonic()))
    t.start(100)
    app._stall_timer = t
    main_id = threading.main_thread().ident

    import shutil
    native_t = [0.0]

    def native_stack():
        """Pile native du fil de l'interface (code de Qt), relevée par gdb en plein blocage : la pile Python ne
        montre que « main », le temps est passé dans Qt (09/12 : sections affichées en 3 à 13 s)"""
        try:
            out = subprocess.run(["gdb", "-p", str(os.getpid()), "-batch", "-nx", "-ex", "thread 1", "-ex", "bt 40"],
                                 capture_output=True, text=True, timeout=25).stdout
        except Exception as e:
            return "gdb indisponible (%s)" % e
        fr = re.findall(r"^#\d+\s+(?:0x[0-9a-f]+ in )?([^\s(]+)", out, re.M)
        return " < ".join(fr[:28]) or out[-300:]

    def watch():
        stuck_at, stack, by_key, sampled = None, "", False, None
        while True:
            time.sleep(0.1)
            b = beat[0]
            late = time.monotonic() - b
            if late > 2.0 and sampled != b and time.monotonic() - native_t[0] > 60 and shutil.which("gdb"):
                sampled, native_t[0] = b, time.monotonic()
                nat = native_stack()
                print("interface bloquée, pile native : %s" % nat, flush=True)
                PROBE.event("interface lente (pile native)", pile=nat[:1500])
            if late > 0.4:
                if stuck_at != b:                      # début du blocage : l'endroit du code où l'app est arrêtée
                    stuck_at, by_key = b, time.monotonic() - LAST_KEY[0] < 3
                    fr = sys._current_frames().get(main_id)
                    stack = " < ".join("%s:%d %s" % (os.path.basename(f.filename), f.lineno, f.name)
                                       for f in reversed(traceback.extract_stack(fr)[-6:])) if fr else "?"
            elif stuck_at is not None and b != stuck_at:   # reprise : durée totale
                total = b - stuck_at
                stuck_at = None
                if total > 1.0 or by_key:
                    print("interface bloquée %.1f s : %s" % (total, stack), flush=True)
                    PROBE.event("interface lente", bloque_s=round(total, 1), pile=stack[:400])
    threading.Thread(target=watch, daemon=True).start()
    threading.Thread(target=rescue_watch, args=(beat, main_id), daemon=True).start()


def rescue_watch(beat, main_id):
    """Garde de secours, indépendant de l'interface : Retour et Menu doivent toujours ramener au menu. Si l'interface
    ne répond plus et qu'on appuie sur Retour ou Menu (3 s de blocage suffisent), ou si elle reste figée plus de 20 s,
    l'endroit exact du blocage est noté (journal, sonde, carnet de secours gardé sur la carte), puis l'app est
    relancée : retour au menu en 10 s environ, sans intervention (07/12 : Retour sans effet pendant 36 s)."""
    import traceback
    while True:
        time.sleep(0.5)
        late = time.monotonic() - beat[0]
        # (09/12 : 3 s après Retour relançait l'app à chaque retour au menu, l'interface mettant 4 à 13 s à
        #  afficher une section : seuils relevés le temps de corriger cette lenteur)
        if late < 15 or time.monotonic() - APP_T0 < 40:
            continue
        pressed = ESCAPE_KEY[0] > beat[0]
        if not pressed and late < 45:
            continue
        fr = sys._current_frames().get(main_id)
        stack = " < ".join("%s:%d %s" % (os.path.basename(f.filename), f.lineno, f.name)
                           for f in reversed(traceback.extract_stack(fr)[-8:])) if fr else "?"
        why = "Retour/Menu sans effet" if pressed else "interface figée"
        msg = "secours : %s, interface bloquée depuis %.1f s : %s → app relancée" % (why, late, stack)
        print(msg, flush=True)
        try:
            PROBE.event("secours", raison=why, bloque_s=round(late, 1), pile=stack[:500])
        except Exception:
            pass
        try:
            os.makedirs(DATA, exist_ok=True)
            with open(RESCUE_LOG, "a") as f:
                f.write(time.strftime("%d/%m %H:%M:%S ") + msg + "\n")
        except OSError:
            pass
        try:
            p = PLAYER[0]
            if p is not None and getattr(p, "mpv", None) is not None and hasattr(p.mpv, "proc"):
                p.mpv.proc.kill()
        except Exception:
            pass
        sys.stdout.flush()
        os._exit(75)                                  # (systemd relance l'app : Restart=always)


PLAYER = [None]


def evdev_keys(emit):
    """Touches de la télécommande de la télé (HDMI-CEC) et d'un éventuel clavier, lues directement : l'interface
    hors écran ne reçoit plus le clavier"""
    import glob
    import struct
    codes = {103: "up", 108: "down", 105: "left", 106: "right", 402: "up", 403: "down",
             28: "ok", 96: "ok", 352: "ok", 353: "ok", 57: "play",
             1: "back", 14: "back", 158: "back", 174: "back", 128: "back",
             139: "menu", 102: "menu", 172: "menu",
             164: "play", 207: "play", 119: "play", 201: "play"}
    fmt = "llHHi"
    size = struct.calcsize(fmt)

    def reader(path):
        try:
            f = open(path, "rb", buffering=0)
        except OSError:
            return
        while True:
            try:
                data = f.read(size)
            except OSError:
                return
            if len(data) < size:
                return
            _s, _u, typ, code, val = struct.unpack(fmt, data)
            if typ == 1 and val in (1, 2) and code in codes:
                LAST_KEY[0] = time.monotonic()
                if codes[code] in ("back", "menu"):
                    ESCAPE_KEY[0] = time.monotonic()
                emit(codes[code])

    started = set()
    while True:
        for p in glob.glob("/dev/input/event*"):
            if p not in started:
                started.add(p)
                threading.Thread(target=reader, args=(p,), daemon=True).start()
        time.sleep(10)                           # (appareils branchés plus tard)


def _quiet(fn):
    try:
        fn()
    except Exception:
        pass


def _proxy_snapshot():
    try:
        from vodproxy import CLIENT as PROXY
        return PROXY.snapshot()
    except Exception:
        return None

VOLUME_FILE = os.path.join(DATA, "volume.json")


class StreamMemory:
    """Flux qui a marché la dernière fois, par chaîne : mis en tête à l'ouverture suivante (07/12 : « le canal qui
    fonctionne » plutôt que Netplus d'abord). Retenu dès la première image ; un flux qui échoue cède sa place au
    premier qui donne une image."""
    PATH = os.path.join(DATA, "flux-ok.json")

    BAD_PATH = os.path.join(DATA, "flux-ecartes.json")

    def __init__(self):
        self.lock = threading.Lock()
        try:
            self.d = json.load(open(self.PATH))
        except Exception:
            self.d = {}
        try:
            self.bad = json.load(open(self.BAD_PATH))     # (gardés après une relance de l'app, 10/12)
        except Exception:
            self.bad = {}

    def is_bad(self, s):
        v = self.bad.get(self.key(s), 0)
        return v < 0 or time.time() - v < self.BAD_S        # (valeur négative : écarté pour toujours)

    def banned(self, s):
        return self.bad.get(self.key(s), 0) < 0
    @staticmethod
    def key(s):
        if s.get("id"):
            return "xt:%s" % s["id"]
        return "np:" + hashlib.sha1((s.get("url") or "").encode()).hexdigest()[:12]

    BAD_S = 6 * 3600          # flux en panne (vidéo de remplacement) : essayé en dernier pendant 6 h

    @staticmethod
    def french(s):
        """Flux français de métropole (10/12 : France 2 démarrait sur la version Réunion retenue par la mémoire)"""
        n = s.get("name", "")
        try:
            nn = lineup.unicodedata.normalize("NFKC", n)
            outremer = bool(lineup.REU.match(nn)) or lineup.is_reunion({"name": n, "group": s.get("group", "")}) \
                or lineup.is_caribbean({"name": n})
        except Exception:
            outremer = False
        return not outremer and (s.get("country") == "fr" or bool(re.match(r"^\W*(FR|FRA)\W", n, re.I)))

    def order(self, gid, streams):
        k = self.d.get(gid)
        bad = self.bad
        now = time.time()
        # (10/12 : un flux d'un autre pays, Arte en allemand, retenu comme « celui qui marche » repassait en tête ;
        #  la mémoire ne le remet plus devant les flux français)
        # flux écartés pour toujours (mauvais son) : retirés de la liste, sauf s'il ne reste rien d'autre
        kept = [s for s in streams if not self.banned(s)]
        streams = kept or streams
        anyfr = any(self.french(s) for s in streams)
        def rank(s):
            if self.is_bad(s):
                return 3
            if self.key(s) == k and (self.french(s) or not anyfr):
                return 0
            return 1 if (self.french(s) or not anyfr) else 2
        return sorted(streams, key=rank)

    def mark_bad(self, gid, s, forever=False):
        """forever : mauvais son (trop compressé, autre langue) : flux retiré de la chaîne pour toujours (10/12 :
        « les éliminer définitivement ») ; sinon (vidéo de remplacement, panne) : en dernier pendant 6 h"""
        k = self.key(s)
        with self.lock:
            self.bad[k] = -1 if forever else (time.time() if self.bad.get(k, 0) >= 0 else -1)
            try:
                tmp = self.BAD_PATH + ".tmp"
                json.dump({x: t for x, t in self.bad.items() if t < 0 or time.time() - t < self.BAD_S}, open(tmp, "w"))
                os.replace(tmp, self.BAD_PATH)
            except OSError:
                pass
            if self.d.get(gid) == k:
                del self.d[gid]
                try:
                    tmp = self.PATH + ".tmp"
                    json.dump(self.d, open(tmp, "w"))
                    os.replace(tmp, self.PATH)
                except OSError:
                    pass

    def mark(self, gid, s):
        k = self.key(s)
        with self.lock:
            if self.d.get(gid) == k:
                return
            self.d[gid] = k
            try:
                os.makedirs(DATA, exist_ok=True)
                tmp = self.PATH + ".tmp"
                json.dump(self.d, open(tmp, "w"))
                os.replace(tmp, self.PATH)
            except OSError:
                pass


FLUX_OK = StreamMemory()
MPV_ERR = ["", 0.0]                   # dernière erreur réseau de mpv (texte, heure)
# Retours en arrière du direct (08/12) : quand la connexion au flux du fournisseur expire, ffmpeg se reconnecte et le
# serveur renvoie le direct à partir de sa réserve, ~15 s plus tôt ; mpv le voit (« Invalid audio PTS a -> b ») et
# rejoue ces secondes. (heure, recul en s)
LIVE_REWIND = collections.deque(maxlen=50)
# Trous réguliers dans le son du direct (17/12 LCI flux 1 : « Invalid audio PTS 6.3 -> 10 », « 16.3 -> 20 »… toutes
# les 10 s ; le son revenait par à-coups sur une image qui semblait chercher le signal, sans changement de flux).
LIVE_JUMP = collections.deque(maxlen=50)
# Reculs de l'image (heure, horodatage) : boucle du fournisseur, voir looplive.py
LIVE_RECOIL = collections.deque(maxlen=80)
# Wi-Fi du Raspberry vu par le gardien du relais (09/12 : coupé, la télécommande du téléphone ne passait plus et
# l'image restait figée sans un mot). {"down": bool, "since": s, "etape": n}
NET = {"down": False, "since": 0, "etape": 0, "cause": "wifi"}
NET_STEPS = {0: "attente", 1: "Wi-Fi reconnecté", 2: "puce Wi-Fi relancée", 3: "redémarrage du Raspberry"}


def net_text():
    if not NET["down"]:
        return ""
    if NET.get("cause") == "lan":
        return "Réseau de la maison bloqué par le VPN depuis %d s · la télécommande du téléphone ne peut plus joindre le Raspberry · réouverture automatique" % NET["since"]
    return "Wi-Fi du Raspberry coupé depuis %d s · la télécommande du téléphone ne peut plus le joindre · reconnexion automatique (%s)" % (
        NET["since"], NET_STEPS.get(NET["etape"], ""))


def net_cause(line):
    """Erreur de mpv → cause en clair"""
    l = line.lower()
    if "resolve hostname" in l or "name resolution" in l:
        return "nom du serveur introuvable (DNS en panne)"
    if "timed out" in l:
        return "serveur injoignable (délai dépassé)"
    if "refused" in l:
        return "connexion refusée par le serveur"
    if "tls" in l:
        return "connexion sécurisée interrompue"
    m = re.search(r"\b(4\d\d|5\d\d)\b", line)
    if m:
        c = m.group(1)
        return {"403": "accès refusé par le serveur (403)", "404": "flux absent chez le fournisseur (404)",
                "458": "compte déjà utilisé ailleurs (458)", "401": "compte refusé (401)"}.get(c, "erreur du serveur (%s)" % c)
    if "first segment" in l or "initialization section" in l:
        return "le serveur n'envoie pas les premières images"
    return "flux illisible"


def load_volume():
    """Volume gardé d'une lecture, d'une reconnexion et d'un redémarrage à l'autre"""
    try:
        v = json.load(open(VOLUME_FILE))
        return {"volume": max(0.0, min(130.0, float(v.get("volume", 100)))), "mute": bool(v.get("mute"))}
    except Exception:
        return {"volume": 100.0, "mute": False}


def save_volume(v):
    try:
        os.makedirs(DATA, exist_ok=True)
        with open(VOLUME_FILE + ".tmp", "w") as f:
            json.dump(v, f)
        os.replace(VOLUME_FILE + ".tmp", VOLUME_FILE)
    except OSError:
        pass


class Player(QObject):
    streamFailed = Signal()
    liveStuck = Signal(str)
    tracksChanged = Signal()
    wakeReady = Signal()
    vodStateChanged = Signal()
    ended = Signal(str)
    episodeFinished = Signal("QVariantMap")
    finished = Signal()
    mpvDied = Signal()
    qualityLow = Signal()
    """Une seule lecture à la fois : le compte n'accepte qu'une connexion. Le relais est prévenu (/busy) pour que
    ses téléchargements de fond se mettent en pause pendant qu'on regarde."""
    changed = Signal()
    tick = Signal()
    netChanged = Signal()
    progressSaved = Signal()       # lecture arrêtée et notée : la rangée « En cours » est recalculée (09/12)

    def __init__(self, xt, demo=False):
        super().__init__()
        self.xt, self.demo = xt, demo
        self.mpv = None
        self._item = None
        self._pos = self._dur = 0.0
        self._paused = False
        self._playing = False
        self.external = EXTERNAL_VIDEO and not demo
        self._recon = []
        self._cur_url = None
        self._t_load = 0.0                      # début du chargement du flux en cours (direct)
        self._cycles = 0
        self._tpos = None                       # position lue par mpv (None tant que l'image n'a pas démarré)
        self._cache_wait = False                # mpv attend des données (paused-for-cache)
        self._vod_state = {}
        self.liveStuck.connect(self._on_stuck)
        threading.Thread(target=self._net_poll, daemon=True).start()
        self.wakeReady.connect(self._finish_wake)
        if not demo:
            threading.Thread(target=self._live_watch, daemon=True).start()
            threading.Thread(target=self._vod_watch, daemon=True).start()
            if DRM_VIDEO:
                threading.Thread(target=self._hdmi_watch, daemon=True).start()
        if not demo:
            common = dict(
                audio_device=hdmi_audio_device(),
                # Vidéo calée sur les rafraîchissements de l'écran (50 Hz), le son légèrement ajusté
                video_sync="display-resample",
                # Circuits vidéo du Raspberry sans recopie ; copie gardée en repli
                hwdec="drm,v4l2m2m,drm-copy,v4l2m2m-copy,auto-safe",
                cache="yes", demuxer_max_bytes="150MiB", demuxer_readahead_secs="30",
                network_timeout="20", user_agent=UA, stream_lavf_o=LAVF_VOD,
                slang="fr,fre,fra", alang="fr,fre,fra",
                keep_open="no", idle="yes", input_default_bindings=False, osc=False)
        self._vol = load_volume()
        self._deaths = []
        self.window = None
        if not demo:
            common["volume"] = "%g" % self._vol["volume"]
            common["mute"] = "yes" if self._vol["mute"] else "no"
            # Volume égalisé : compresseur léger, sans retard du son (les pubs et chaînes trop fortes sont ramenées)
            # (avant : empreinte du son pour l'alignement au changement de source, voir soundalign.py)
            common["af"] = ((soundalign.AF + ",") if soundalign.ENABLED else "") + \
                "lavfi=[acompressor=threshold=0.1:ratio=3:attack=20:release=300:makeup=2]"
            self._common = common
        if not demo and self.external:
            self._spawn_external()
        elif not demo:
            import mpv
            self.mpv = mpv.MPV(
                vo="libmpv", display_fps_override=screen_hz(),
                log_handler=lambda lvl, comp, msg: print("[mpv]", comp, msg.strip()) if lvl in ("error", "warn") or "hardware decoding" in msg else None,
                **common)
            self._attach()
        self.ended.connect(self._on_end)
        self.mpvDied.connect(self._respawn)
        self.streamFailed.connect(self._next_stream)
        self.qualityLow.connect(self._next_stream)
        PROBE.player = self
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._on_tick)
        self._timer.start(1000)
        self._last_busy = 0.0

    def _on_tick(self):
        if not self._playing:
            return
        if self.demo:
            self._pos += 1
            self._dur = self._dur or 5400
        self.tick.emit()
        now = time.time()
        if now - self._last_busy > 60:
            self._last_busy = now
            threading.Thread(target=self._busy, daemon=True).start()
        it = self._item
        if it and it.get("kind") in ("movie", "episode") and int(self._pos) % 10 == 0 and self._dur > 0:
            WATCH.save(it["kind"] + ":" + it["id"], {"kind": it["kind"], "item": it, "pos": self._pos, "dur": self._dur, "t": now})

    def _busy(self):
        try:
            urllib.request.urlopen(RELAY + "/busy", timeout=3).read()
        except Exception:
            pass

    def _url(self, it):
        if it["kind"] == "airplay" and not self.demo:
            return it.get("url")
        if self.demo or not self.xt:
            return None
        if it["kind"] == "replay":
            return self.xt.timeshift_url(it["id"], it["start"], it["stop"])
        if it["kind"] == "live":
            return it.get("url") or self.xt.live_url(it["id"])
        if it["kind"] == "movie":
            return self.xt.movie_url(it["id"], it.get("ext"))
        return self.xt.episode_url(it["id"], it.get("ext"))

    @Slot("QVariantMap")
    def play(self, it):
        it = dict(it)
        # même lecture demandée plusieurs fois de suite (09/12 14:11:18 : épisode suivant lancé 3 fois dans la même
        # seconde, chaque lancement fermait le précédent chez le fournisseur : erreurs 404, image figée)
        key = (it.get("kind"), str(it.get("id")), bool(it.get("_from_start")))
        if self._playing and key == getattr(self, "_last_play", (None,))[0] and time.time() - self._last_play[1] < 3:
            print("lecture : « %s » déjà demandée il y a moins de 3 s, ignorée" % it.get("name", ""), flush=True)
            return
        self._last_play = (key, time.time())
        if it.get("kind") == "episode" and "_subs" not in it and (self._item or {}).get("kind") == "episode":
            it["_subs"] = self._item.get("_subs") or "no"     # (épisode suivant : mêmes sous-titres)
        # (11/12 : un flux choisi à la main sur Arte laissait le mode automatique coupé pour toutes les chaînes
        #  suivantes : TF1 restait sur un son à 9 kbit/s ; chaque nouvelle chaîne repart en automatique)
        if it.get("kind") != "live" or (it.get("gid") or it.get("name")) != ((self._item or {}).get("gid") or (self._item or {}).get("name")):
            self._manual_stream = False
        prev = (self._item or {}).get("kind") if self._playing else None
        self._acct_wait = False
        self._align_cancel()
        self._item, self._playing, self._paused = it, True, False
        self.since = time.time()
        self._pos, self._dur = 0.0, 0.0
        self._pos_last = self._dur_last = 0.0
        self._tpos, self._cache_wait = None, False
        self._live_st, self._live_err = {}, ("", 0.0)
        if it.get("kind") == "live" and len(it.get("streams") or []) > 1:
            it["streams"] = FLUX_OK.order(it.get("gid") or it.get("name", ""), it["streams"])
            it["id"], it["url"], it["_tried"] = it["streams"][0]["id"] or it["id"], it["streams"][0]["url"], 1
        start = 0.0
        self._subs_done = False
        if it.get("_start"):
            start = max(0.0, float(it["_start"]) - 3)      # (changement de version : même minute)
        elif it["kind"] in ("movie", "episode") and not it.get("_from_start"):
            w = WATCH.get(it["kind"] + ":" + it["id"])
            if w and 60 < w.get("pos", 0) < w.get("dur", 1) * 0.95:
                start = w["pos"] - 5
        url = self._url(it)
        if it["kind"] == "live":
            st = it.get("streams") or []
            k = max(1, it.get("_tried", 1))
            print("direct : %s, flux %d/%d (%s)" % (it.get("name", ""), k, len(st),
                  (st[k - 1].get("name", "") if st and k <= len(st) else "")), flush=True)
        if it["kind"] in ("movie", "episode", "replay", "airplay"):
            print("lecture : %s « %s » (%s)%s" % (it["kind"], it.get("name", ""), it.get("id", ""),
                  " reprise à %d:%02d" % (start // 60, start % 60) if start else " depuis le début"), flush=True)
        PROBE.begin(it, start, url or "")
        if url and self.external and it["kind"] in ("movie", "episode"):
            # Films et séries par l'intermédiaire local (réserve en avance, une seule connexion, reprise exacte)
            from vodproxy import CLIENT as PROXY
            PROXY.start(log=lambda *a: print(*a, flush=True))
            ext = (url.rsplit(".", 1)[-1] if "." in url.rsplit("/", 1)[-1] else "mkv")[:5]
            # Une seule connexion au fournisseur : la chaîne en cours est arrêtée d'abord, et l'intermédiaire attend
            # 1 s avant d'ouvrir le film (avant, le film s'ouvrait pendant que la chaîne tenait encore la place : 458)
            delay = 0.0
            if prev in ("live", "replay") and self.mpv:
                self.mpv.send(["stop"])
                delay = 1.0
            url = PROXY.open(url, UA, ext, delay)
        else:
            try:
                from vodproxy import CLIENT as PROXY
                PROXY.close()                       # (direct : la connexion du film précédent est libérée)
            except Exception:
                pass
        self._cur_url, self._recon = url, []
        self._t_load, self._cycles = time.time(), 0
        if url and self.mpv and prev in ("movie", "episode") and it["kind"] in ("live", "replay"):
            # du film à la chaîne : l'intermédiaire ferme la connexion du film, la chaîne part 1,2 s après
            self.mpv.send(["stop"])
            def go(it=it, url=url):
                if self._item is it and self._playing and self.mpv:
                    self._lavf(it)
                    self._t_load = time.time()
                    self.mpv.play(url)
                    self.mpv.pause = False
            QTimer.singleShot(1200, go)
            self._t_load = time.time() + 1.2
        elif url and self.mpv:
            self._lavf(it)
            self.mpv.play(url) if not start else self.mpv.loadfile(url, start="%.1f" % start)
            self.mpv.pause = False
        elif self.demo:
            self._pos = start
        threading.Thread(target=self._busy, daemon=True).start()
        self.changed.emit()

    @Slot("QVariantMap", float, float, str)
    def playReplay(self, ch, start, stop, title):
        """Revoir une émission passée (replay du serveur)"""
        it = {"kind": "replay", "id": ch["id"], "name": "%s · %s" % (title, ch.get("name", "")), "start": start, "stop": stop,
              "logo": ch.get("logo", ""), "hue": ch.get("hue", 0.6)}
        self.play(it)

    def _spawn_external(self):
        """Fenêtre vidéo à part, plein écran, sous l'interface (ouverte avant elle : cage empile les fenêtres).
        Sortie dmabuf-wayland : mpv remet à cage les images du décodeur, rangées dans la mémoire que la sortie HDMI
        sait lire (sous 1 Go). Avec la sortie gpu, les images faites par la puce graphique pouvaient être au-dessus :
        recopie impossible (« swiotlb buffer is full »), image non affichée, d'où les noirs (boîte noire, 29/11)."""
        conf = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "tvlibre-input.conf")
        with open(conf, "w") as f:
            for keys, k in (("UP", "up"), ("DOWN", "down"), ("LEFT", "left"), ("RIGHT", "right"),
                            ("ENTER KP_ENTER SPACE", "ok"), ("ESC BS", "back"), ("MENU HOME", "menu"),
                            ("PLAY PAUSE PLAYPAUSE p", "play")):
                for key in keys.split():
                    f.write("%s script-message tvkey %s\n" % (key, k))
        if DRM_VIDEO:
            # mpv tient l'écran (DRM) : ses images sont allouées par la sortie HDMI elle-même (mémoire basse), les
            # images du décodeur aussi : aucune recopie impossible, aucun programme intermédiaire (29/11 : cage)
            conn, mode = drm_output()
            # (carte d'affichage explicite : sur le Pi 4, card0 est la puce de calcul sans écran, mpv la prenait)
            opts = dict(self._common, vo="gpu", gpu_context="drm", drm_device=getattr(drm_output, "device",
                        "/dev/dri/card1"), drm_connector=conn, drm_mode=mode,
                        # Modèle Kodi/LibreELEC : images du décodeur posées telles quelles sur le calque vidéo de la
                        # sortie HDMI (y compris le format SAND du HEVC, que la puce graphique ne sait pas lire
                        # vite : 154 % de processeur et image absente le 29/11) ; mpv dessine l'interface sur le
                        # calque du dessus, transparent ailleurs
                        # Vidéo sur le calque du dessus, interface sur le calque du fond (celui-ci n'accepte pas la
                        # transparence : posé au-dessus, il cachait la vidéo). Quand l'interface doit se voir pendant
                        # la lecture (bandeau, volume), la vidéo se réduit vers le haut et l'interface apparaît dessous.
                        # (1.17.6 : vidéo au-dessus = vidéo invisible chez Agly ; retour à la disposition qui
                        # marche : vidéo sur le calque du fond, interface au-dessus, opaque quand elle s'affiche)
                        gpu_hwdec_interop="drmprime-overlay", drm_draw_plane="overlay",
                        drm_drmprime_video_plane="primary",
                        profile="fast", force_window="yes", osd_level=0, input_vo_keyboard=False,
                        terminal=True, term_osd="no", term_status_msg="",
                        msg_level="all=warn,vd=info,cplayer=warn")
        else:
            opts = dict(self._common, vo="dmabuf-wayland,gpu", profile="fast", gpu_context="wayland",
                        fullscreen=True, force_window="yes", input_conf=conf,
                        title="TV Libre vidéo", osd_level=0, input_vo_keyboard=True,
                        cursor_autohide="always", terminal=True, term_osd="no", term_status_msg="",
                        msg_level="all=warn,vd=info,cplayer=warn")
        if DRM_VIDEO and opts.get("drm_connector", "").startswith("HDMI-A-"):
            # Son par la même prise HDMI que l'image, choisie à chaque lancement de mpv. Avant (07/12), la prise du
            # son était fixée au démarrage de l'app : démarrée télé en veille (pas d'EDID), elle restait sur
            # « auto », c'est-à-dire la prise casque du Raspberry, et la télé n'avait plus de son.
            opts["audio_device"] = "alsa/hdmi:CARD=vc4hdmi%d,DEV=0" % (int(opts["drm_connector"][-1]) - 1)
        print("son : %s" % opts.get("audio_device"), flush=True)
        if os.environ.get("TVLIBRE_TEST_VO"):            # (essais hors du Pi)
            for k in ("gpu_context", "drm_device", "drm_connector", "drm_mode", "audio_device", "hwdec",
                      "gpu_hwdec_interop", "drm_draw_plane", "drm_drmprime_video_plane"):
                opts.pop(k, None)
            opts["vo"], opts["ao"] = os.environ["TVLIBRE_TEST_VO"], "null"
        self.mpv = MpvProc(opts, os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "tvlibre-mpv.sock"))
        t0 = time.time()
        while not DRM_VIDEO and time.time() - t0 < 8 and not self.mpv.get("display-names"):
            time.sleep(0.2)
        print("vidéo : mpv à part (%s), pid %s, sortie %s, écran %s après %.1f s" % (
            self.mpv.version, self.mpv.pid, self.mpv.get("current-vo"), self.mpv.get("display-names"),
            time.time() - t0), flush=True)
        self.mpv.__dict__["on_death"] = self.mpvDied.emit
        self._attach()
        for fn in getattr(self, "_key_cbs", []):
            self.mpv.event_callback("tvkey")(fn)

    def on_mpv_key(self, fn):
        self.__dict__.setdefault("_key_cbs", []).append(fn)
        if self.mpv is not None and self.external:
            self.mpv.event_callback("tvkey")(fn)

    def _attach(self):
        @self.mpv.property_observer("time-pos")
        def _pos(_n, v):
            # Après un saut, mpv annonce encore un moment l'ancienne position (ou 0) : le curseur revenait en arrière
            # avant d'aller au bon endroit (16/12). On garde la cible jusqu'à ce que mpv y soit, 8 s au plus.
            tgt = getattr(self, "_seek_target", None)
            if tgt is not None:
                if v is not None and abs(v - tgt) < 4:
                    self._seek_target = None
                elif time.monotonic() - self._seek_t < 8:
                    self._tpos = v
                    return
                else:
                    self._seek_target = None
            self._pos = v or 0.0
            self._tpos = v
            if v:
                self._pos_last = v          # (à la fin du fichier, mpv remet la position à 0 avant d'annoncer la fin)

        @self.mpv.property_observer("paused-for-cache")
        def _cachew(_n, v):
            self._cache_wait = bool(v)

        @self.mpv.property_observer("duration")
        def _dur(_n, v):
            self._dur = v or 0.0
            if v:
                self._dur_last = v

        @self.mpv.property_observer("pause")
        def _pause(_n, v):
            self._paused = bool(v)

        @self.mpv.property_observer("track-list")
        def _tracks(_n, v):
            self._tracks = v or []
            self._apply_subs()
            self.tracksChanged.emit()

        @self.mpv.event_callback("end-file")
        def _end(ev):
            try:
                reason = ev.data.reason if hasattr(ev, "data") else ev["event"]["reason"]
                err = getattr(ev.data, "error", None) if hasattr(ev, "data") else None
            except Exception:
                reason, err = None, None
            r = str(reason).lower()
            if r.endswith("error") or reason == 4:
                self.ended.emit("erreur%s" % (" : %s" % err if err else ""))   # (fil de mpv : relayé au fil de l'interface)
            elif r.endswith("eof") or reason == 0:
                self.ended.emit("fin du flux")

    # Veille : signal HDMI coupé, comme l'Apple TV qui s'endort (la LG refuse la veille HDMI-CEC d'un autre appareil) :
    # mpv arrêté, puis l'écran de secours du noyau éteint (« blank » 4 = sortie coupée) ; la télé affiche « pas de
    # signal » et s'éteint seule selon son réglage. Réveil : sortie rallumée et mpv relancé.
    def sleep_output(self):
        if not (DRM_VIDEO and self.mpv) or getattr(self, "_asleep", False):
            return
        self._asleep = True
        try:
            self.mpv.proc.terminate()
            self.mpv.proc.wait(timeout=5)
        except Exception:
            pass
        time.sleep(1)
        self._blank("4")
        print("veille : signal HDMI coupé", flush=True)

    @Slot()
    def sleepLater(self):
        # signal coupé seulement après la séquence HDMI-CEC (source active, veille, alimentation) : ~6 s
        QTimer.singleShot(7000, lambda: threading.Thread(target=self.sleep_output, daemon=True).start())

    @Slot()
    def wakeNow(self):
        if not getattr(self, "_asleep", False):
            return
        self._blank("0")

        def wait_screen():
            # télé rallumée par HDMI-CEC : attendre qu'elle propose de nouveau son mode (jusqu'à 25 s), sinon mpv
            # échoue à ouvrir l'écran ; en fond, l'interface reste libre
            for _ in range(50):
                if self._hdmi_modes_ok():
                    break
                time.sleep(0.5)
            self.wakeReady.emit()
        threading.Thread(target=wait_screen, daemon=True).start()

    @Slot()
    def _finish_wake(self):
        self.wake_output()

    def wake_output(self):
        if not getattr(self, "_asleep", False):
            return
        self._blank("0")
        self._asleep = False
        self._respawn()
        print("réveil : signal HDMI rétabli", flush=True)

    @staticmethod
    def _blank(v):
        import glob
        for f in glob.glob("/sys/class/graphics/fb*/blank"):
            try:
                open(f, "w").write(v)
            except OSError:
                pass

    def _respawn(self):
        """mpv s'est arrêté : relancé (environ 2 s), l'interface remise au-dessus, la lecture reprise au même point.
        Au-delà de 3 arrêts par minute, l'app entière redémarre."""
        if getattr(self, "_asleep", False):
            return                                   # (veille : mpv arrêté exprès, signal coupé)
        now = time.time()
        self._deaths = [t for t in self._deaths if now - t < 60] + [now]
        if len(self._deaths) > 3:
            print("mpv s'arrête en boucle : l'app redémarre", flush=True)
            os._exit(1)
        pos, url, it = self._pos, self._cur_url, self._item
        self._tpos, self._cache_wait, self._t_load = None, False, time.time()
        self._seek_target = None
        self._spawn_external()
        if self.window is not None and not DRM_VIDEO:  # cage met la nouvelle fenêtre au-dessus : on remonte l'interface
            self.window.hide()
            self.window.showFullScreen()
        if DRM_VIDEO and getattr(self, "overlay", None):
            self.overlay.force()                        # l'interface est reposée sur le nouveau mpv
        if self._playing and url:
            self._lavf(it or {})
            if it and it.get("kind") == "live":
                self.mpv.play(url)
            else:
                self.mpv.loadfile(url, start="%.1f" % max(0.0, pos - 2))
        PROBE.event("mpv relancé", pos=round(pos, 1))

    def set_volume(self, volume=None, mute=None):
        if not self.mpv:
            return self._vol
        # Volume tenu par l'app (pas relu dans mpv) et envoyé sans attendre : un appui = une réponse immédiate,
        # même quand mpv est occupé (relance du son sur un flux aux horodatages cassés : plusieurs secondes)
        v = dict(self._vol)
        if volume is not None:
            v["volume"], v["mute"] = float(max(0, min(130, volume))), False
        if mute is not None:
            v["mute"] = bool(mute)
        self._vol = v
        self.mpv.send(["set_property", "volume", v["volume"]])
        self.mpv.send(["set_property", "mute", v["mute"]])
        threading.Thread(target=save_volume, args=(v,), daemon=True).start()
        return v

    def _diagnose(self, source):
        """Direct qui décroche 3 fois en une minute : diagnostic VPN / fournisseur par le relais (en fond)"""
        now = time.time()
        if now - getattr(self, "_last_diag", 0) < 90:
            return
        self._last_diag = now
        threading.Thread(target=lambda: _quiet(lambda: urllib.request.urlopen(
            RELAY + "/diag/panne?source=" + source, timeout=150).read()), daemon=True).start()

    # Direct : aucun blocage ne doit rester à l'écran. Surveillance hors de l'interface (mpv peut mettre des secondes
    # à répondre) : pas d'image 12 s après le lancement d'un flux, ou image figée 8 s en lecture → flux suivant de la
    # chaîne, sans attendre que le serveur coupe (Netplus en HLS qui boucle, serveur muet…). Fait seul, sans choix.
    # Délais de changement de source (08/12, mesurés : première image en 2,1 s en moyenne, 2,9 s au pire) : 6 s sans
    # première image, 4 s d'image figée (8 s si les données arrivent encore), tout de suite sur une erreur sans espoir
    START_S, FROZEN_S, FROZEN_FED_S = 6, 4, 8
    FATAL = re.compile(r"HTTP error 40[134]|Server returned 40[134]|resolve hostname|Connection refused|"
                       r"Error when loading first segment|avformat_open_input\(\) failed|\b458\b")

    def _hdmi_modes_ok(self):
        import glob
        conn, mode = drm_output()
        want = (mode or "1280x720").split("@")[0]
        for f in glob.glob("/sys/class/drm/card*-%s/modes" % conn):
            try:
                if want in open(f).read().split():
                    return True
            except OSError:
                pass
        return False

    def _hdmi_watch(self):
        """mpv sans écran → relancé dès que l'écran est utilisable. Télé éteinte, la prise (forcée « branchée »)
        ne propose plus le mode 1280x720 de la télé : mpv échoue (« Could not find mode matching 1280x720@50 »,
        1/12 23:08, écran du Pi resté sur le démarrage) et ne réessayait jamais. Surveillé ici : le mode
        réapparaît (télé rallumée), ou mpv tourne sans sortie vidéo alors que le mode est là → mpv relancé."""
        last_ok, last_restart, n = None, 0.0, 0
        while True:
            time.sleep(2)
            n += 1
            if getattr(self, "_asleep", False) or not self.mpv:
                last_ok = None
                continue
            ok = self._hdmi_modes_ok()
            restart = False
            if ok and last_ok is False:
                restart, why = True, "écran de nouveau disponible (télé rallumée)"
            elif ok and n % 5 == 0 and time.time() - last_restart > 15:
                try:
                    vo = self.mpv.get("current-vo")
                except Exception:
                    vo = "?"
                if vo is None:
                    restart, why = True, "mpv tournait sans écran"
            last_ok = ok
            if restart:
                last_restart = time.time()
                print("affichage : %s, mpv relancé" % why, flush=True)
                PROBE.event("mpv relancé (écran)", raison=why)
                try:
                    self.mpv.proc.terminate()          # → relance automatique (_respawn), lecture reprise
                except Exception:
                    pass

    def _live_watch(self):
        last_val, last_move = None, time.time()
        while True:
            time.sleep(1)
            it, m = self._item, self.mpv
            if not (self._playing and it and it.get("kind") == "live" and m) or self._paused:
                last_val, last_move = None, time.time()
                self._live_st = {}
                continue
            try:
                v = (m.get("estimated-frame-number"), m.get("time-pos"))
            except Exception:
                v = None
            now = time.time()
            if v != last_val and v is not None and any(x is not None for x in v):
                last_val, last_move = v, now
            if last_move < self._t_load:
                last_move = self._t_load
            started = last_val is not None and any(x is not None for x in last_val)
            idle = now - last_move
            try:
                if os.path.getsize(soundalign.ENV_FILE) > 8_000_000 and not getattr(self, "_align", None):
                    os.truncate(soundalign.ENV_FILE, 0)     # (empreinte du son : seules les dernières minutes servent)
            except OSError:
                pass
            st = it.get("streams") or []
            k = max(1, it.get("_tried", 1))
            if started and idle < 2 and st and k <= len(st) and getattr(self, "_filler_url", None) != self._cur_url \
                    and getattr(self, "_loop_load", None) != self._t_load:
                FLUX_OK.mark(it.get("gid") or it.get("name", ""), st[k - 1])
            if NET["down"]:
                # Wi-Fi coupé : changer de flux ne sert à rien, on attend son retour (la chaîne repart seule)
                self._live_st = {"show": True, "title": "Wi-Fi du Raspberry coupé depuis %d s" % NET["since"],
                                 "detail": "reconnexion automatique (%s) · la chaîne reprend dès son retour" % NET_STEPS.get(NET["etape"], ""),
                                 "reserve": "", "low": False, "ahead": 0}
                last_move, self._t_load = now, max(self._t_load, now - 1)
                continue
            self._live_st = self._live_state(it, started, idle, now)
            if getattr(self, "_loop_load", None) == self._t_load:      # (tous les flux en boucle : dit à l'écran)
                self._live_st = {"show": True, "title": "%s en panne chez le fournisseur" % it.get("name", "Chaîne"),
                                 "detail": "il renvoie le même extrait en boucle, sur tous les flux de la chaîne",
                                 "reserve": "", "low": False, "ahead": 0}
            self._rewind_check(it, m, now)
            if started:
                self._audio_check(it, m, now)
                if (self._loop_check(it, m, now) or self._filler_check(it, m, now) or self._lang_check(it, m, now) or self._abr_check(it, m, now)
                        or self._jump_check(it, m, now)):
                    continue
            err, et = MPV_ERR
            fatal = bool(err) and et >= self._t_load and self.FATAL.search(err) and (
                (not started and now - self._t_load > 1.5) or (started and idle > 1.5))
            frozen_lim = self.FROZEN_S
            if started and idle > self.FROZEN_S:
                try:
                    if (m.get("cache-speed") or 0) > 20000:      # données qui arrivent encore : un peu de patience
                        frozen_lim = self.FROZEN_FED_S
                except Exception:
                    pass
            if fatal or (not started and now - self._t_load > self.START_S) or (started and idle > frozen_lim):
                why = ("erreur : " + net_cause(err)) if fatal else (
                    "pas d'image après %d s" % self.START_S if not started else "image figée depuis %.0f s" % idle)
                self._t_load = now + 30                  # (pas de second signal avant que le flux suivant ait sa chance)
                last_val, last_move = None, now + 30
                self.liveStuck.emit(why)

    # Retour en arrière après reconnexion : on saute les secondes déjà vues dès qu'elles sont en réserve ; au 3e retour
    # en 2 min, le flux est jugé instable et la chaîne passe au flux suivant (recalé par le son comme d'habitude)
    REWIND_MAX, REWIND_WIN = 3, 120

    # Son absent à la sortie (09/12 BFM TV : piste son décodable, volume 65, pas muet, mais plus aucun son joué
    # (« audio-pts » indisponible) après une série de reconnexions) : après 6 s sans son joué alors que l'image
    # avance, la chaîne est rechargée sur le même flux (au plus une fois par minute)
    def _audio_check(self, it, m, now):
        if now - getattr(self, "_ao_t", 0) < 2:
            return
        self._ao_t = now
        try:
            aid = m.get("aid")
            ap = m.get("audio-pts") if aid not in (None, False, "no") else 0
        except Exception:
            return
        if ap is not None:
            self._ao_miss = None
            return
        if getattr(self, "_ao_miss", None) is None:
            self._ao_miss = now
            return
        if now - self._ao_miss >= 6 and now - getattr(self, "_ao_fix", 0) > 60 and self._cur_url:
            self._ao_fix, self._ao_miss = now, None
            print("son : plus rien n'est joué depuis 6 s (piste %s) : chaîne rechargée" % aid, flush=True)
            PROBE.event("son coupé à la sortie", piste=aid, remede="rechargement")
            self._t_load = now
            self.mpv.play(self._cur_url)

    # Vidéo de remplacement du fournisseur (09/12 BFM TV) : quand le flux d'une chaîne ne marche pas, le serveur
    # Xtream renvoie à sa place un petit fichier MP4 de 29 s (image et son), rejoué en boucle à chaque reconnexion.
    # Signature sûre : un direct n'a jamais de durée ni de conteneur MP4. → flux suivant tout de suite.
    def _filler_check(self, it, m, now):
        if getattr(self, "_filler_seen", None) == self._t_load:
            return False
        try:
            dur = m.get("duration")
            fmt = str(m.get("file-format") or "")
        except Exception:
            return False
        if dur is None and not fmt:
            return False
        self._filler_seen = self._t_load
        # (un TS ou un HLS en direct n'est jamais pris pour une vidéo de remplacement, même avec une durée estimée)
        live_fmt = "mpegts" in fmt or "hls" in fmt or "applehttp" in fmt
        if ("mp4" in fmt or "mov" in fmt) or (not live_fmt and isinstance(dur, (int, float)) and 0 < dur < 120):
            print("direct : vidéo de remplacement du fournisseur (%s, %.0f s) : flux suivant" % (fmt or "?", dur or 0), flush=True)
            PROBE.event("vidéo de remplacement", format=fmt, duree_s=round(dur or 0, 1))
            self._filler_url = self._cur_url
            st = it.get("streams") or []
            k = max(1, it.get("_tried", 1))
            if st and k <= len(st):
                FLUX_OK.mark_bad(it.get("gid") or it.get("name", ""), st[k - 1])
            self.liveStuck.emit("vidéo de remplacement du fournisseur (flux en panne)")
            return True
        return False

    # Son dans une autre langue (09/12 Arte : un flux en allemand, son métallique) : le lecteur choisit déjà le
    # français quand le flux en a un ; si la piste jouée est d'une autre langue déclarée, ce flux n'a pas le
    # français. En automatique : flux suivant, et ce flux passe en dernier pour 6 h. (langue non déclarée : gardé)
    FOREIGN = {"de", "deu", "ger", "en", "eng", "it", "ita", "es", "spa", "pt", "por", "nl", "nld", "dut", "ar", "ara",
               "tr", "tur", "pl", "pol", "ru", "rus"}

    def _lang_check(self, it, m, now):
        if getattr(self, "_lang_seen", None) == self._t_load or now - self._t_load < 3:
            return False
        try:
            lang = str(m.get("current-tracks/audio/lang") or "").lower()
        except Exception:
            return False
        self._lang_seen = self._t_load
        if lang not in self.FOREIGN:
            return False
        st = it.get("streams") or []
        k = max(1, it.get("_tried", 1))
        print("direct : son en langue étrangère (%s) sur le flux %d/%d%s" % (
            lang, k, len(st), "" if getattr(self, "_manual_stream", False) else " : flux suivant"), flush=True)
        PROBE.event("son en langue étrangère", langue=lang, flux=k)
        if st and k <= len(st):
            FLUX_OK.mark_bad(it.get("gid") or it.get("name", ""), st[k - 1], forever=True)
        if getattr(self, "_manual_stream", False) or len(st) < 2:
            return False
        self._filler_url = self._cur_url                 # (pas noté « flux qui marche »)
        self.liveStuck.emit("son en langue étrangère (%s)" % lang)
        return True

    # Son trop compressé à la source (10/12 Arte, flux « |FR| ARTE UHD » : 16 kbit/s, voix métallique, en allemand,
    # langue non déclarée) : moyenne du débit son sur les 12 premières secondes ; sous 48 kbit/s en automatique,
    # flux suivant et ce flux en dernier pour 6 h (un son normal fait 96 à 256 kbit/s)
    ABR_MIN = 48

    def _loop_check(self, it, m, now):
        """Même morceau renvoyé sans fin par le fournisseur (28/12 LCI) → flux suivant, même si le flux avait été
        choisi à la main (il n'y a plus de direct dessus) ; écarté 6 h. Tous en boucle : on le dit, sans recharger."""
        if getattr(self, "_loop_load", None) == self._t_load or now - getattr(self, "_loop_t", 0) < 2:
            return False
        self._loop_t = now
        p = looplive.period([ts for t, ts in list(LIVE_RECOIL) if t >= max(self._t_load + 1, now - 150)])
        if p is None:
            self._loop_no = None
            return False
        same = looplive.repeats(soundalign.read_env(), p)
        if same is False:
            if getattr(self, "_loop_no", None) != self._t_load:
                self._loop_no = self._t_load
                print("direct : image qui recule toutes les %.2f s, mais le son ne se répète pas : flux gardé" % p, flush=True)
            return False
        st = it.get("streams") or []
        k = max(1, it.get("_tried", 1))
        last = len(st) < 2 or (k >= len(st) and self._cycles >= 1)
        print("direct : le fournisseur renvoie le même extrait de %.2f s en boucle, flux %d/%d (%s)%s%s" % (
            p, k, len(st), st[k - 1].get("name", "") if st and k <= len(st) else "",
            "" if same else " · son plat", " : tous essayés" if last else " : flux suivant"), flush=True)
        PROBE.event("boucle du fournisseur", periode_s=round(p, 2), son_identique=bool(same), flux=k)
        if st and k <= len(st):
            FLUX_OK.mark_bad(it.get("gid") or it.get("name", ""), st[k - 1])
        if last:
            self._loop_load = self._t_load
            return False
        self._manual_stream = False
        self._filler_url = self._cur_url
        self.liveStuck.emit("extrait en boucle : chaîne en panne chez le fournisseur sur ce flux")
        return True

    JUMP_N, JUMP_WIN = 3, 45

    def _jump_check(self, it, m, now):
        """3 trous dans le son en 45 s sur le même flux : flux cassé (morceaux de son tronqués) → flux suivant ;
        écarté 6 h, pas pour toujours (panne passagère du fournisseur)"""
        if getattr(self, "_jump_done", None) == self._t_load:
            return False
        recent = [t for t in LIVE_JUMP if t >= max(self._t_load + 2, now - self.JUMP_WIN)]
        if len(recent) < self.JUMP_N:
            return False
        self._jump_done = self._t_load
        st = it.get("streams") or []
        k = max(1, it.get("_tried", 1))
        manual = getattr(self, "_manual_stream", False)
        print("direct : %d trous dans le son en %d s sur le flux %d/%d (%s)%s" % (
            len(recent), self.JUMP_WIN, k, len(st), st[k - 1].get("name", "") if st and k <= len(st) else "",
            "" if manual or len(st) < 2 else " : flux suivant"), flush=True)
        PROBE.event("son haché", trous=len(recent), flux=k)
        if st and k <= len(st):
            FLUX_OK.mark_bad(it.get("gid") or it.get("name", ""), st[k - 1])
        if manual or len(st) < 2:
            return False
        self._filler_url = self._cur_url
        self.liveStuck.emit("son haché : flux en panne chez le fournisseur")
        return True

    def _abr_check(self, it, m, now):
        if getattr(self, "_abr_load", None) != self._t_load:
            self._abr_load, self._abr = self._t_load, []
        if self._abr is None or now - self._t_load < 3:
            return False
        try:
            kb = m.get("audio-bitrate")
        except Exception:
            kb = None
        if kb:
            self._abr.append(kb / 1000)
        if now - self._t_load < 12 or len(self._abr) < 4:
            return False
        avg = sum(self._abr) / len(self._abr)
        self._abr = None                                 # (une seule fois par chargement)
        if avg >= self.ABR_MIN:
            return False
        st = it.get("streams") or []
        k = max(1, it.get("_tried", 1))
        manual = getattr(self, "_manual_stream", False)
        print("direct : son à %.0f kbit/s sur le flux %d/%d (%s)%s" % (avg, k, len(st), st[k - 1].get("name", "") if st and k <= len(st) else "",
              "" if manual or len(st) < 2 else " : flux suivant"), flush=True)
        PROBE.event("son trop compressé", kbps=round(avg), flux=k)
        if st and k <= len(st):
            FLUX_OK.mark_bad(it.get("gid") or it.get("name", ""), st[k - 1], forever=True)
        if manual or len(st) < 2:
            return False
        self._filler_url = self._cur_url
        self.liveStuck.emit("son trop compressé (%.0f kbit/s)" % avg)
        return True

    def _rewind_check(self, it, m, now):
        seen = getattr(self, "_rw_seen", 0.0)
        new = [(t, d) for t, d in list(LIVE_REWIND) if t > seen and t >= self._t_load - 1]
        if not new:
            return
        self._rw_seen = new[-1][0]
        if getattr(self, "_align", None):
            return                                  # (recalage par le son en cours : il s'en charge)
        t_ev, back = new[-1]
        recent = [t for t, d in LIVE_REWIND if t >= max(self._t_load - 1, now - self.REWIND_WIN)]
        st = it.get("streams") or []
        if len(recent) >= self.REWIND_MAX and len(st) > 1 and not getattr(self, "_align", None):
            print("direct : %d retours en arrière en %d s : flux instable" % (len(recent), self.REWIND_WIN), flush=True)
            self.liveStuck.emit("flux instable : %d retours en arrière en %d min" % (len(recent), self.REWIND_WIN // 60))
            return
        threading.Thread(target=self._rewind_skip, args=(it, m, back), daemon=True).start()

    def _rewind_skip(self, it, m, back):
        t0, ahead = time.time(), 0.0
        while time.time() - t0 < 20 and self._item is it and self._playing and self.mpv is m:
            try:
                ahead = float(m.get("demuxer-cache-time") or 0) - float(m.get("time-pos") or 0)
            except Exception:
                ahead = 0.0
            if ahead >= back + 0.5:
                try:
                    p0 = float(m.get("time-pos") or 0)
                    m.command("seek", round(back, 2), "relative+exact")
                    time.sleep(0.6)
                    moved = float(m.get("time-pos") or 0) - p0
                except Exception as e:
                    moved, p0 = 0.0, None
                    print("direct : rattrapage impossible :", e, flush=True)
                ok = moved >= back - 1.5          # (vérifié : la position a vraiment avancé, avant on le supposait)
                print("direct : retour en arrière de %.1f s %s (avancé de %.1f s, après %.1f s)" % (
                    back, "rattrapé" if ok else "NON rattrapé, le lecteur a refusé", moved, time.time() - t0), flush=True)
                PROBE.event("retour en arrière rattrapé" if ok else "retour en arrière non rattrapé",
                            recul_s=round(back, 1), avance_s=round(moved, 1))
                return
            time.sleep(0.5)
        print("direct : retour en arrière de %.1f s non rattrapé (réserve %.1f s)" % (back, ahead), flush=True)
        PROBE.event("retour en arrière non rattrapé", recul_s=round(back, 1), reserve_s=round(ahead, 1))

    def _live_account_wait(self, it):
        t0 = time.time()
        self._acct_info = {"depuis": 0}
        try:
            r = json.loads(urllib.request.urlopen(RELAY + "/compte/liberer", timeout=25).read())
            self._acct_info["fermees"] = r.get("fermees") or []
            self._acct_info["restantes"] = r.get("restantes") or []
        except Exception:
            pass
        while self._item is it and self._playing and time.time() - t0 < 180:
            try:
                st = json.loads(urllib.request.urlopen(RELAY + "/compte/etat", timeout=12).read())
            except Exception as e:
                st = {"erreur": str(e)[:60]}
            self._acct_info.update(st, depuis=round(time.time() - t0))
            if isinstance(st.get("actives"), int) and isinstance(st.get("max"), int) and st["actives"] < st["max"]:
                break
            time.sleep(5)
        if self._item is it and self._playing and self.mpv and self._cur_url:
            print("direct : place libre chez le fournisseur après %d s, reprise" % (time.time() - t0), flush=True)
            MPV_ERR[:] = ["", 0.0]
            self._t_load = time.time()
            self.mpv.play(self._cur_url)
        self._acct_wait = False

    def _live_state(self, it, started, idle, now):
        """Direct : bandeau d'état comme pour les films dès que l'image manque (recherche du signal, image arrêtée),
        avec le flux essayé, sa source et la cause réseau vue par mpv"""
        if getattr(self, "_align", None):
            return {"show": True, "cover": True, "title": "Changement de source · recalage sur la dernière image vue",
                    "detail": "mesure par le son en cours · Retour pour revenir au menu", "reserve": "", "low": False,
                    "ahead": 0}
        if getattr(self, "_acct_wait", False):
            a = getattr(self, "_acct_info", {}) or {}
            if isinstance(a.get("actives"), int):
                d = "le fournisseur compte %d connexion(s) sur %d · vérifié toutes les 5 s depuis %d s" % (
                    a["actives"], a.get("max", 1), a.get("depuis", 0))
            else:
                d = "vérification auprès du fournisseur"
            if a.get("restantes"):
                d += " · encore ouvert sur le Raspberry : " + ", ".join(a["restantes"])
            return {"show": True, "title": "Le fournisseur refuse : compte déjà utilisé · reprise dès que la place est libre",
                    "detail": d + " · Retour pour revenir au menu", "reserve": "", "low": False, "ahead": 0}
        since_load = now - self._t_load
        frozen = (not started and since_load > 1.5) or (started and idle >= 2.5)
        if not frozen or self._paused or since_load < 0:
            return {}
        st = it.get("streams") or []
        k, n = max(1, it.get("_tried", 1)), max(1, len(st))
        cur = st[k - 1] if 0 < k <= len(st) else {}
        src = "Netplus" if "netplus" in (cur.get("url") or "").lower() else "fournisseur"
        if not started:
            title = "Recherche du signal · flux %d sur %d (%s) · %d s" % (k, n, src, since_load)
        else:
            title = "Image arrêtée depuis %d s · flux %d sur %d (%s)" % (idle, k, n, src)
        nxt = (self.START_S if not started else self.FROZEN_S) - (since_load if not started else idle)
        if self._cycles > 2:
            title = "Aucun flux de la chaîne ne répond · nouvel essai du même flux"
        detail = []
        err, t = MPV_ERR
        if err and now - t < 20 and t >= self._t_load - 1:
            detail.append(net_cause(err))
        if n > 1 and self._cycles <= 2 and nxt > 0:
            detail.append("flux suivant dans %d s" % max(1, round(nxt)))
        detail.append("Retour pour revenir au menu")
        return {"show": True, "title": title, "detail": " · ".join(detail), "reserve": "", "low": False, "ahead": 0}

    # Films, épisodes, replays : l'état réel affiché dès que l'image s'arrête sans pause demandée (bandeau d'état),
    # et la réserve en avance dans la barre du film. Lu hors de l'interface, sans jamais interroger mpv (il peut
    # être occupé) : position observée et état de l'intermédiaire (/ctl/snapshot, local).
    VOD_SHOW_S, VOD_FROZEN_S, VOD_KICK_GAP = 2.5, 10, 45
    DIAG_TEXT = {"vpn": "Tunnel VPN en panne · changement de serveur VPN",
                 "route": "Réseau coupé · reconnexion",
                 "fournisseur": "Serveur du fournisseur en difficulté · essais espacés",
                 "compte": "Compte refusé par le fournisseur · essais espacés"}

    def _vod_watch(self):
        last_pos, last_move, last_kick = None, time.time(), 0.0
        while True:
            time.sleep(1)
            try:
                st, last_pos, last_move, last_kick = self._vod_step(last_pos, last_move, last_kick)
            except Exception as e:
                print("état du film :", e, flush=True)
                st = {}
            if st.get("show") and NET["down"] and (self._item or {}).get("kind") != "live":
                st = dict(st, title="Wi-Fi du Raspberry coupé depuis %d s · le film reprend dès son retour" % NET["since"])
            if st != self._vod_state:
                self._vod_state = st
                self.vodStateChanged.emit()

    @staticmethod
    def _dur_txt(s):
        s = int(s)
        if s < 120:
            return "%d s" % (s // 5 * 5 if s >= 10 else s)
        return "%d min" % (s // 60) if s < 3600 else "%d h %02d" % (s // 3600, s % 3600 // 60)

    def _vod_step(self, last_pos, last_move, last_kick):
        it = self._item
        kind = it.get("kind") if it else None
        if kind == "live" and self._playing and not getattr(self, "_asleep", False):
            return dict(getattr(self, "_live_st", {}) or {}), None, time.time(), last_kick
        if not (self._playing and kind in ("movie", "episode", "replay", "airplay")) or getattr(self, "_asleep", False):
            return {}, None, time.time(), last_kick
        now = time.time()
        pos = self._tpos
        if pos != last_pos:
            last_pos, last_move = pos, now
        last_move = max(last_move, self._t_load)
        started = pos is not None
        idle = now - last_move
        snap = _proxy_snapshot() if kind not in ("replay", "airplay") else None
        st = {"show": False, "title": "", "detail": "", "reserve": "", "low": False, "ahead": 0}
        if snap:
            ahead = snap.get("avance_s") or 0
            st["ahead"] = int(ahead // 5 * 5)
            if snap.get("tout_charge"):
                st["reserve"] = "Réserve : film entièrement chargé"
            else:
                slow = (snap.get("debit_ko_s") or 0) < (snap.get("film_ko_s") or 0) and snap.get("connexion_ouverte")
                st["reserve"] = "Réserve : %s d'avance%s" % (self._dur_txt(ahead), " · débit faible" if slow else "")
                st["low"] = ahead < 60
        frozen = not self._paused and ((not started and now - self._t_load > 1.5)
                                       or (started and (self._cache_wait or idle >= self.VOD_SHOW_S)))
        if not frozen:
            return st, last_pos, last_move, last_kick
        st["show"] = True
        what = {"movie": "du film", "episode": "de l'épisode", "replay": "du replay", "airplay": "de la vidéo"}[kind]
        if snap is None:
            st["title"] = ("Ouverture %s…" % what) if not started else "Chargement…"
            if kind == "airplay":
                st["detail"] = "envoyée par %s" % (it.get("host") or "un appareil du réseau")
            elif kind != "replay":
                st["detail"] = "intermédiaire des films en cours de relance"
            return st, last_pos, last_move, last_kick
        ahead, muet = snap.get("avance_s") or 0, snap.get("muet_s") or 0
        rate, need = snap.get("debit_ko_s") or 0, snap.get("film_ko_s") or 0
        st["detail"] = "réserve %s · reçu %d ko/s pour %d ko/s nécessaires · connexion %s" % (
            self._dur_txt(ahead), rate, need, "ouverte" if snap.get("connexion_ouverte") else "fermée")
        verdict, age = snap.get("diag_verdict"), snap.get("diag_age_s")
        err = snap.get("derniere_erreur") or ""
        if "458" in err and (snap.get("echecs") or 0) > 0:
            c = snap.get("compte") or {}
            wait = max(1, round(snap.get("reessai_dans_s") or 0))
            st["title"] = "Le fournisseur refuse : compte déjà utilisé (une seule connexion) · nouvel essai dans %d s" % wait
            if c.get("restantes"):
                d = "compte encore pris par : " + ", ".join(c["restantes"])
            elif c.get("erreur"):
                d = "vérification des connexions impossible (%s)" % c["erreur"]
            elif c:
                d = "aucune connexion du Raspberry ouverte" + (" (fermé : " + ", ".join(c["fermees"]) + ")" if c.get("fermees") else "") \
                    + " · le fournisseur garde une ancienne session (coupure du Wi-Fi) ou un autre appareil lit · libérée en général en quelques minutes"
            else:
                d = "vérification des connexions en cours"
            ce = snap.get("compte_etat") or {}
            if isinstance(ce.get("actives"), int):
                st["title"] = "Le fournisseur refuse : compte déjà utilisé · reprise dès que la place est libre"
                d = "le fournisseur compte %d connexion(s) sur %d · vérifié toutes les 5 s depuis %d s · %s" % (
                    ce["actives"], ce.get("max", 1), ce.get("depuis", 0), d)
            st["detail"] = d + " · Retour pour revenir au menu"
        elif snap.get("diag_en_cours"):
            st["title"] = "Serveur muet depuis %d s · diagnostic VPN / fournisseur en cours" % muet
        elif verdict and age is not None and age < 120 and muet > 5:
            st["title"] = self.DIAG_TEXT.get(verdict, "Panne : %s" % verdict)
        elif (snap.get("reessai_dans_s") or 0) > 0:
            st["title"] = "Connexion interrompue · nouvel essai dans %d s (essai %d)" % (
                max(1, round(snap["reessai_dans_s"])), (snap.get("echecs") or 0) + 1)
        elif muet >= 4 and snap.get("connexion_ouverte"):
            st["title"] = "Serveur muet depuis %d s · relance automatique à 12 s" % muet
        elif started and ahead >= 20 and not self._cache_wait and idle >= self.VOD_FROZEN_S:
            # réserve pleine mais image arrêtée : c'est le lecteur, pas le réseau → relancé à la même position
            st["title"] = "Lecteur bloqué · relance à la même position"
            st["detail"] = "réserve %s, image arrêtée depuis %d s" % (self._dur_txt(ahead), idle)
            if self.external and self.mpv and now - last_kick > self.VOD_KICK_GAP:
                last_kick = now
                PROBE.event("film : lecteur bloqué, relancé", pos=round(self._pos, 1), avance=ahead)
                print("film : image arrêtée %d s avec %d s de réserve : mpv relancé" % (idle, ahead), flush=True)
                try:
                    self.mpv.proc.terminate()          # → _respawn : reprise 2 s avant
                except Exception:
                    pass
        elif not started:
            st["title"] = "Ouverture %s…" % what
        elif not snap.get("connexion_ouverte") and ahead < 5:
            st["title"] = "Connexion au serveur…"
        else:
            st["title"] = "Chargement…" if rate >= need or ahead >= 20 else "Chargement · débit du serveur insuffisant"
        return st, last_pos, last_move, last_kick

    @Property("QVariantMap", notify=vodStateChanged)
    def vodState(self):
        return self._vod_state

    @Property(str, notify=netChanged)
    def netAlert(self):
        return getattr(self, "_net_alert", "")

    def _net_poll(self):
        """État du Wi-Fi demandé au relais (local, joignable même sans Wi-Fi) toutes les 2 s"""
        was = False
        while True:
            time.sleep(2)
            try:
                r = json.loads(urllib.request.urlopen(RELAY + "/reseau", timeout=2).read())
                down = not r.get("box", True) and (r.get("coupe_depuis") or 0) >= 5
                NET.update(down=down, since=r.get("coupe_depuis") or 0, etape=r.get("etape") or 0, cause=r.get("cause") or "wifi")
            except Exception:
                continue
            if down and not was:
                print("réseau : Wi-Fi coupé, annoncé à l'écran", flush=True)
                PROBE.event("wifi coupé")
            if was and not down:
                print("réseau : Wi-Fi revenu", flush=True)
                PROBE.event("wifi revenu")
                it = self._item
                if self._playing and it and it.get("kind") == "live" and self.mpv and self._cur_url:
                    MPV_ERR[:] = ["", 0.0]
                    self._t_load, self._cycles = time.time(), 0
                    self.mpv.play(self._cur_url)        # (la chaîne reprend sur le flux où elle était)
            was = down
            txt = net_text()
            if txt != getattr(self, "_net_alert", ""):
                self._net_alert = txt
                self.netChanged.emit()

    def _on_stuck(self, why):
        it = self._item
        if not (self._playing and it and it.get("kind") == "live"):
            return
        st = it.get("streams") or []
        err, t = MPV_ERR
        if "458" in err and time.time() - t < 30 and not getattr(self, "_acct_wait", False):
            # Refus « compte déjà utilisé » : changer de flux ne sert à rien (même compte) et chaque essai
            # prolonge le refus. On arrête tout, le relais ferme ce qui reste, et on attend que le fournisseur
            # compte la place libre avant de relancer la même chaîne.
            PROBE.event("direct : compte occupé (458)")
            print("direct : compte occupé (458), attente de la place libre", flush=True)
            self._acct_wait = True
            if self.mpv:
                self.mpv.send(["stop"])
            threading.Thread(target=self._live_account_wait, args=(it,), daemon=True).start()
            return
        if getattr(self, "_acct_wait", False):
            return
        if getattr(self, "_manual_stream", False):
            # flux choisi à la main : on le garde (rechargé), la panne reste affichée
            PROBE.event("direct bloqué (flux choisi à la main, gardé)", raison=why)
            print("direct bloqué (%s) : flux choisi à la main, rechargé" % why, flush=True)
            self._t_load = time.time()
            if self.mpv and self._cur_url:
                self.mpv.play(self._cur_url)
            return
        PROBE.event("direct bloqué", raison=why, flux=it.get("_tried", 1), sur=len(st))
        print("direct bloqué (%s) : flux suivant" % why, flush=True)
        self._recon = []
        if it.get("_tried", 1) >= len(st):            # tous essayés : on repart du premier (au plus 2 tours)
            self._cycles += 1
            if self._cycles > 2 or len(st) < 2:
                self._t_load = time.time()
                if self.mpv and self._cur_url:
                    self.mpv.play(self._cur_url)
                return
            it["_tried"] = 0
        self._t_load = time.time()
        self._next_stream()

    def _on_end(self, why):
        """Fin de lecture inattendue. Direct : le serveur coupe régulièrement la connexion, on se reconnecte au même flux
        (jusqu'à 3 fois par minute), puis on passe au flux suivant de la chaîne."""
        it = self._item
        if not self._playing or not it:
            return
        if why.startswith("erreur"):
            PROBE.event("erreur", detail="fin de lecture : %s" % why)
        if it.get("kind") == "live" and self.mpv and self._cur_url and getattr(self, "_filler_url", None) == self._cur_url:
            return                                     # (vidéo de remplacement : le changement de flux est déjà demandé)
        if it.get("kind") == "live" and self.mpv and self._cur_url:
            now = time.time()
            self._recon = [t for t in self._recon if now - t < 60]
            if len(self._recon) < 3:
                self._recon.append(now)
                print("direct : flux coupé (%s), reconnexion %d/3" % (why[:80], len(self._recon)), flush=True)
                PROBE.event("reconnexion", raison=why, essai=len(self._recon))
                self._t_load = time.time()
                self.mpv.play(self._cur_url)
                return
            self._recon = []
            print("direct : flux coupé 4 fois en 1 min (%s)%s" % (why[:80], " : flux gardé (choisi à la main)" if getattr(self, "_manual_stream", False) else ""), flush=True)
            self._diagnose("direct")
            if getattr(self, "_manual_stream", False):
                self._t_load = time.time()
                self.mpv.play(self._cur_url)
            else:
                self._next_stream()
        elif it.get("kind") == "airplay":
            # Vidéo reçue en AirPlay : fin du film, ou appareil parti ; retour au menu (l'appareil le voit et s'arrête)
            print("vidéo du réseau : fin (%s) à %d:%02d" % (why[:80], (self._pos or self._pos_last) // 60, (self._pos or self._pos_last) % 60), flush=True)
            self.finished.emit()
        elif why.startswith("erreur"):
            self._next_stream()
        elif it.get("kind") in ("movie", "episode", "replay"):
            # (10/12 : « fin à 0:00 sur 0:00 » : position déjà remise à 0 par mpv, pris pour une fin prématurée,
            #  l'épisode repartait du début au lieu d'enchaîner ; on prend la dernière position connue)
            pos = self._pos or getattr(self, "_pos_last", 0.0)
            dur = self._dur or getattr(self, "_dur_last", 0.0)
            self._pos, self._dur = pos, dur
            near = dur > 0 and pos >= dur - 150
            print("fin de lecture : %s « %s » à %d:%02d sur %d:%02d%s" % (
                it["kind"], it.get("name", ""), self._pos // 60, self._pos % 60, self._dur // 60, self._dur % 60,
                "" if near else " (fin prématurée : reprise)"), flush=True)
            PROBE.event("fin de lecture", pos=round(self._pos, 1), dur=round(self._dur, 1), fin_normale=near)
            if near:
                WATCH.save(it["kind"] + ":" + it["id"], {"kind": it["kind"], "item": it, "pos": dur, "dur": dur, "t": time.time()})
                if it["kind"] == "episode":
                    self.episodeFinished.emit(dict(it))       # (épisode suivant enchaîné par l'interface)
                else:
                    self.finished.emit()
            elif self.mpv and it.get("_reprises", 0) < 3:
                # flux coupé avant la fin : on reprend là où on en était (3 fois au plus)
                it["_reprises"] = it.get("_reprises", 0) + 1
                self._t_load = time.time()
                self.mpv.loadfile(self._url(it), start="%.1f" % max(0, self._pos - 2))

    # Films et séries : même principe que l'app iPhone (Remux.swift) et que Kodi (cache lu en avance à plusieurs fois
    # le débit) : grosse réserve lue le plus loin possible devant la lecture, connexion muette coupée vite et reprise
    # au bout de la réserve ; après une panne sèche, on attend d'avoir 6 s d'avance avant de repartir (au lieu de
    # repartir à 1 s et recaler aussitôt : 17 arrêts en 2 min le 29/11, boîte noire).
    # (la grosse réserve est tenue par l'intermédiaire local vodproxy : mpv ne garde que 15 s devant lui, pour que
    #  l'intermédiaire voie la vraie avance et décide d'une nouvelle connexion à bon escient)
    VOD_CACHE = {"demuxer-readahead-secs": "15", "demuxer-max-bytes": "80MiB", "demuxer-max-back-bytes": "40MiB",
                 "cache-pause-wait": "6", "cache-pause-initial": "yes", "network-timeout": "60"}
    LIVE_CACHE = {"demuxer-readahead-secs": "20", "demuxer-max-bytes": "150MiB", "demuxer-max-back-bytes": "50MiB",
                  "cache-pause-wait": "2", "cache-pause-initial": "no", "network-timeout": "8",
                  # (14/12 : le rattrapage des retours en arrière était refusé, « Cannot seek in this stream » : un
                  #  direct TS n'est pas déplaçable, sa réserve l'est quand on l'autorise)
                  "demuxer-seekable-cache": "yes"}

    def _lavf(self, it):
        if self.mpv and self.external:
            live = it.get("kind") == "live"
            hls = live and bool(it.get("url"))         # flux de liste (Netplus…) : HLS ; Xtream : TS continu
            lavf = LAVF_HLS if hls else (LAVF_LIVE if live else LAVF_VOD)
            self.mpv.command("set", "stream-lavf-o", lavf)
            # départ en arrière dans la réserve HLS : option du démultiplexeur (pas du flux)
            self.mpv.command("set", "demuxer-lavf-o", ("live_start_index=-%d" % it["_back"]) if hls and it.get("_back") else "")
            # HLS : analyse des pistes limitée à 1 s (ffmpeg lit sinon ~5 s de chaque rendu, vidéo et son, avant
            # la première image) ; les autres flux gardent l'analyse par défaut
            self.mpv.command("set", "demuxer-lavf-analyzeduration", "1" if hls else "0")
            for k, v in (self.LIVE_CACHE if live else self.VOD_CACHE).items():
                self.mpv.command("set", k, v)
            # Cadence (09/12) : un film à 23,976 i/s sur l'écran à 50 Hz ne peut pas être « recalé » à l'écran
            # (écart de 4 %) : 2 images jetées par seconde, saccades. Films et séries calés sur le son ; le direct
            # (25/50 i/s) reste calé sur l'écran.
            self.mpv.command("set", "video-sync", "display-resample" if live else "audio")

    def _next_stream(self):
        """Flux en panne : le suivant de la même chaîne (Xtream d'abord, repli ensuite)"""
        it = self._item or {}
        st = it.get("streams") or []
        tried = it.setdefault("_tried", 1)
        if it.get("kind") == "live" and tried < len(st):
            # flux écartés (son trop compressé, autre langue, vidéo de remplacement) sautés tant qu'il en reste d'autres
            # (10/12 : Arte passait du flux 1 au 3, le faux « FR » allemand à 16 kbit/s)
            rest = list(range(tried, len(st)))
            good = [j for j in rest if not FLUX_OK.is_bad(st[j])]
            j = (good or rest)[0]
            print("direct : %s, flux %d/%d → flux %d/%d (%s)%s" % (
                it.get("name", ""), tried, len(st), j + 1, len(st), st[j].get("name", ""),
                "" if good else " · tous les suivants sont écartés"), flush=True)
            it["_tried"] = j + 1
            it["id"], it["url"] = st[j]["id"], st[j]["url"]
            PROBE.event("flux suivant", essai=j + 1, sur=len(st))
            self._align_prepare(it)
            if self.mpv:
                self._lavf(it)                         # (Netplus ↔ Xtream : options réseau du bon type de flux)
                self._t_load = time.time()
                self._cur_url = it["url"] or self.xt.live_url(it["id"])
                self.mpv.play(self._cur_url)
            self.changed.emit()

    # -- Alignement par le son au changement de source (08/12) --
    # L'ancienne source a laissé l'empreinte de ses 30 dernières secondes de son. Si la nouvelle est Netplus, elle
    # démarre ~40 s en arrière (sa réserve le permet), muette et cachée, en accéléré ; dès 7 s d'empreinte, on la
    # place dans l'ancienne et on saute exactement à la dernière image vue. Sinon (flux Xtream continu, qui ne garde
    # que le présent), pas de retour en arrière possible : reprise en direct, comme avant.
    # (historique de 60 s : la nouvelle source démarre ~40 s en arrière, il faut qu'elle tombe dedans)
    ALIGN_MAX_S, ALIGN_MEASURE_S, ALIGN_HIST_S = 30, 7, 60

    def _align_prepare(self, it):
        self._align = None
        if not soundalign.ENABLED:
            it.pop("_back", None)
            return
        nxt = (it.get("url") or "").lower()
        env = soundalign.read_env()
        t0, old = soundalign.grid(env, self.ALIGN_HIST_S)
        if "netplus" not in nxt or len(old) < soundalign.RATE * 10:
            if len(old) >= soundalign.RATE * 10:
                PROBE.event("recalage impossible", raison="nouvelle source sans réserve (direct seul)")
            it.pop("_back", None)
            return
        it["_back"] = 6                                   # (≈ 6 morceaux de ~6 s)
        try:
            os.remove(soundalign.ENV_FILE)                # (la nouvelle source écrit dans un fichier neuf)
        except OSError:
            pass
        self._align = {"old": old, "t0": t0, "end": env[-1][0], "it": it, "t": time.time(),
                       "mute": bool(self._vol.get("mute"))}
        if self.mpv:
            self.mpv.send(["set_property", "mute", True])
            self.mpv.send(["set_property", "speed", 4.0])
        threading.Thread(target=self._align_run, args=(self._align,), daemon=True).start()

    def _align_cancel(self):
        a = getattr(self, "_align", None)
        if a:
            self._align_finish(a, "annulé (autre chaîne ou arrêt)")

    def _align_finish(self, a, note):
        if getattr(self, "_align", None) is not a:
            return
        self._align = None
        if self.mpv:
            self.mpv.send(["set_property", "speed", 1.0])
            self.mpv.send(["set_property", "mute", a["mute"]])
        print("recalage par le son : %s" % note, flush=True)
        PROBE.event("recalage", resultat=note)

    def _align_run(self, a):
        deadline = time.time() + 20
        while time.time() < deadline and getattr(self, "_align", None) is a and self._item is a["it"]:
            time.sleep(0.4)
            env = soundalign.read_env()
            if len(env) < 2 or env[-1][0] - env[0][0] < self.ALIGN_MEASURE_S:
                continue
            n0, new = soundalign.grid(env, None)
            # la nouvelle source (lue en accéléré) peut démarrer avant la fenêtre gardée de l'ancienne : on fait
            # glisser le morceau comparé, de 2 s en 2 s, jusqu'à ce qu'il y tombe
            w = int(self.ALIGN_MEASURE_S * soundalign.RATE)
            found = None
            for k in range(a.get("k", 0), len(new) - w + 1, int(2 * soundalign.RATE)):
                lag, c = soundalign.locate(a["old"], new[k:k + w], min_corr=0.75)
                a["k"], a["c"] = k, c
                if lag is not None:
                    found = (k, lag, c)
                    break
            if not found:
                continue
            k, lag, c = found
            # ce morceau (nouvelle, à n0 + k) = ancienne à t0 + lag ; dernière image vue = ancienne fin
            target = n0 + k / soundalign.RATE + (a["end"] - (a["t0"] + lag / soundalign.RATE))
            ok, why = self._align_verify(a, target)
            if ok:
                self._align_finish(a, "repris à la dernière image vue (corrélation %.2f, contrôle %s)" % (c, why))
            else:
                if self.mpv:
                    self.mpv.send(["seek", 100, "absolute-percent"])   # (retour au direct, comme avant)
                self._align_finish(a, "contrôle du saut négatif (%s) : reprise en direct" % why)
            return
        self._align_finish(a, "pas de correspondance (corrélation %.2f) : reprise en direct" % a.get("c", 0))

    def _align_verify(self, a, target):
        """Saut 4 s avant la cible, relu en accéléré : ces 4 s doivent être les 4 dernières vues sur l'ancienne
        source. Sinon le saut a échoué (réserve trop courte, serveur) : on ne reprend jamais au mauvais endroit."""
        if not self.mpv:
            return False, "pas de lecteur"
        try:
            os.remove(soundalign.ENV_FILE)
        except OSError:
            pass
        self.mpv.send(["seek", target - 4, "absolute+exact"])
        t0 = time.time()
        while time.time() - t0 < 6:
            time.sleep(0.3)
            env = [x for x in soundalign.read_env() if x[0] >= target - 4.2]
            if env and env[-1][0] >= target:
                break
        else:
            return False, "pas de son après le saut"
        _, mine = soundalign.grid([x for x in env if x[0] <= target + 0.05], None)
        tail = a["old"][-len(mine):] if mine else []
        if len(mine) < soundalign.RATE * 3 or len(tail) != len(mine):
            return False, "trop peu de son relu"
        za, zb = soundalign._z(mine), soundalign._z(tail)
        c = sum(p * q for p, q in zip(za, zb)) / len(za)
        self.mpv.send(["set_property", "speed", 1.0])
        return c >= 0.7, "%.2f" % c

    @Slot()
    def playTest(self):
        """Mire : image animée avec compteur d'images et bip chaque seconde, fabriquées par mpv. Tout arrêt, saut du
        compteur ou bip manquant vient de la liaison Pi → télé (ni serveur, ni décodeur)."""
        if not self.mpv:
            return
        self._item = {"kind": "vod", "name": "Mire de test", "id": "mire"}
        self._cur_url = None
        self._playing = True
        self.mpv.command("loadfile", "av://lavfi:testsrc2=s=1280x720:r=25", "replace", -1,
                         "audio-files-append=av://lavfi:sine=f=440:b=4")
        PROBE.event("mire")
        self.changed.emit()

    @Slot()
    def stop(self):
        self._align_cancel()

        def close_proxy():
            try:
                from vodproxy import CLIENT as PROXY
                PROXY.close()                       # connexion au serveur libérée (en fond : ne bloque pas le menu)
            except Exception:
                pass
        threading.Thread(target=close_proxy, daemon=True).start()
        self._stop_inner()
        if self.external and self.mpv:
            threading.Thread(target=self._stop_guard, args=(self.mpv,), daemon=True).start()

    def _stop_guard(self, m):
        """Retour au menu : mpv bloqué dans une reconnexion (serveur muet, refus du fournisseur) n'obéit plus à « stop »
        et, comme il affiche aussi l'interface, le menu restait invisible (vu le 02/12 à 19:45). S'il n'est pas revenu
        au repos en 3 s, il est relancé à vide : le menu réapparaît."""
        time.sleep(3)
        if self._playing or m is not self.mpv:
            return                                     # (nouvelle lecture entre-temps, ou mpv déjà relancé)
        idle = m.get("idle-active")
        if idle is True:
            return
        print("retour au menu : mpv ne répond pas (%s), relancé à vide" % idle, flush=True)
        PROBE.event("mpv relancé (retour bloqué)")
        try:
            m.proc.terminate()
        except Exception:
            pass

    def _stop_inner(self):
        PROBE.end("arrêt")
        it = self._item
        if it and it.get("kind") in ("movie", "episode") and self._dur > 0 and self._pos > 5:
            WATCH.save(it["kind"] + ":" + it["id"], {"kind": it["kind"], "item": it, "pos": self._pos, "dur": self._dur, "t": time.time()})
            print("arrêt : %s « %s » à %d:%02d sur %d:%02d" % (it["kind"], it.get("name", ""), self._pos // 60, self._pos % 60,
                                                             self._dur // 60, self._dur % 60), flush=True)
            QTimer.singleShot(1500, self.progressSaved.emit)   # (après le retour au menu, pas pendant)
        if self.mpv:
            # sans attendre mpv (serveur muet, mpv occupé : le retour au menu ne doit jamais rester bloqué)
            self.mpv.send(["set_property", "mute", True])
            self.mpv.send(["stop"])
            self.mpv.send(["set_property", "mute", False])
        self._playing = False
        self._cur_url = None
        self.changed.emit()

    # Pistes son et sous-titres (comme le lecteur du téléphone) : liste tenue à jour par mpv, choix envoyé sans attendre
    @Property("QVariantList", notify=tracksChanged)
    def tracks(self):
        out = []
        tl = getattr(self, "_tracks", []) or []
        vids = [t for t in tl if t.get("type") == "video" and not t.get("albumart")]
        if len(vids) > 1:                  # (plusieurs images dans le fichier : versions, qualités)
            for t in vids:
                q = "%sx%s" % (t.get("demux-w") or "?", t.get("demux-h") or "?")
                extra = " · ".join(x for x in (t.get("title") or "", (t.get("codec") or "").upper(), q) if x)
                out.append({"type": "video", "id": t.get("id"), "label": "Vidéo %s (%s)" % (t.get("id"), extra),
                            "selected": bool(t.get("selected"))})
        for t in tl:
            if t.get("type") not in ("audio", "sub"):
                continue
            lang = (t.get("lang") or "").lower()
            name = {"fre": "Français", "fra": "Français", "fr": "Français", "eng": "Anglais", "en": "Anglais",
                    "ger": "Allemand", "deu": "Allemand", "ita": "Italien", "spa": "Espagnol", "por": "Portugais",
                    "ara": "Arabe", "jpn": "Japonais"}.get(lang, lang.upper() or "Piste %s" % t.get("id"))
            extra = " · ".join(x for x in (t.get("title") or "", (t.get("codec") or "").upper() if t.get("type") == "audio" else "",
                                           "forcés" if t.get("forced") else "") if x)
            out.append({"type": t["type"], "id": t.get("id"), "label": name + (" (" + extra + ")" if extra else ""),
                        "selected": bool(t.get("selected"))})
        return out

    def _apply_subs(self):
        """Sous-titres choisis sur la fiche (16/12) : « no » = aucun (sauf sous-titres forcés : passages en langue
        étrangère), « fr » = français complets. Appliqué une fois par lecture, dès que mpv connaît les pistes."""
        it = self._item or {}
        if it.get("kind") == "airplay" and not getattr(self, "_subs_done", True) and self.mpv and \
                any(t.get("type") == "video" for t in (self._tracks or [])):
            self._subs_done = True
            if it.get("_sid") is not None:           # (AirFling : pistes choisies sur le Mac)
                self.castTracks(it.get("_aid"), it["_sid"], it.get("_sub"))
            return
        if getattr(self, "_subs_done", True) or it.get("kind") not in ("movie", "episode") or not self.mpv:
            return
        subs = [t for t in (self._tracks or []) if t.get("type") == "sub"]
        if not any(t.get("type") in ("audio", "video") for t in (self._tracks or [])):
            return                                   # (pistes pas encore connues)
        self._subs_done = True
        fr = [t for t in subs if (t.get("lang") or "").lower() in ("fr", "fre", "fra")]
        want = it.get("_subs") or "no"
        if want == "fr":
            full = [t for t in fr if not t.get("forced")] or fr
            sid = full[0]["id"] if full else None
        else:
            forced = [t for t in fr if t.get("forced")]
            sid = forced[0]["id"] if forced else None
        self.mpv.send(["set_property", "sid", sid if sid else "no"])
        print("sous-titres : %s → %s" % (want, sid or "aucun"), flush=True)

    def castTracks(self, aid, sid, sub=""):
        """Pistes désignées par leur rang dans le fichier (0 = première), -1 = aucun sous-titre / son par défaut"""
        def nth(kind, n):
            l = [t for t in (self._tracks or []) if t.get("type") == kind and not t.get("external")]
            n = int(n) if n is not None else -1
            return l[n]["id"] if 0 <= n < len(l) else None
        a = nth("audio", aid)
        if a:
            self.mpv.send(["set_property", "aid", a])
        if sub:
            self.mpv.send(["sub-add", sub, "select"])
        else:
            self.mpv.send(["set_property", "sid", nth("sub", sid) or "no"])

    @Slot(str, int)
    def selectTrack(self, kind, tid):
        """kind « audio » ou « sub » ; tid 0 = sous-titres désactivés"""
        if self.mpv:
            prop = {"audio": "aid", "video": "vid"}.get(kind, "sid")
            self.mpv.send(["set_property", prop, tid if tid > 0 else "no"])

    # Flux d'une chaîne en direct (▼ Pistes, 09/12) : choix à la main, ou mode automatique (changement de flux en cas
    # de panne). Choisi à la main, le flux est gardé même en panne (état affiché), jusqu'au retour en automatique.
    @Property("QVariantList", notify=changed)
    def streamChoices(self):
        it = self._item or {}
        if it.get("kind") != "live":
            return []
        cur = max(1, it.get("_tried", 1)) - 1
        out = []
        for i, st in enumerate(it.get("streams") or []):
            raw = st.get("name") or ""
            src = "Xtream" if (st.get("xtream") or (st.get("id") and not st.get("url"))) else "Netplus"
            pays = raw.split("|")[0].strip().upper() if "|" in raw else ""
            q = next((w for w in reversed(raw.replace("|", " ").split()) if lineup.fold(w).strip("+") in lineup.QUALITY), "")
            try:
                c = dict(st, name=raw)
                reg = " · Réunion" if lineup.is_reunion(c) else (" · Caraïbes" if lineup.is_caribbean(c) else "")
            except Exception:
                reg = ""
            out.append({"type": "stream", "id": i, "label": "%d. %s%s%s%s" % (i + 1, src, (" " + q.upper()) if q else "", reg,
                                                                    (" · " + pays) if pays and pays not in ("FR", "FRANCE") else ""),
                        "selected": i == cur})
        return out

    @Property(bool, notify=changed)
    def autoStream(self):
        return not getattr(self, "_manual_stream", False)

    @Slot(bool)
    def setAutoStream(self, on):
        self._manual_stream = not on
        print("direct : choix du flux %s" % ("automatique" if on else "à la main"), flush=True)
        self.changed.emit()

    @Slot(int)
    def selectStream(self, i):
        it = self._item or {}
        st = it.get("streams") or []
        if it.get("kind") != "live" or not (0 <= i < len(st)) or not self.mpv:
            return
        self._manual_stream = True
        it["_tried"] = i + 1
        it["id"], it["url"] = st[i]["id"], st[i]["url"]
        print("direct : flux %d/%d choisi à la main (%s)" % (i + 1, len(st), st[i].get("name", "")), flush=True)
        PROBE.event("flux choisi", flux=i + 1, sur=len(st))
        self._align_prepare(it)
        self._lavf(it)
        self._t_load, self._cycles, self._recon = time.time(), 0, []
        self._cur_url = it["url"] or self.xt.live_url(it["id"])
        self.mpv.play(self._cur_url)
        self.changed.emit()

    @Slot()
    def togglePause(self):
        if self.mpv:
            self.mpv.send(["cycle", "pause"])
            self._paused = not self._paused
        else:
            self._paused = not self._paused
        self.changed.emit()

    @Slot(float)
    def seekTo(self, s):
        """Saut à une position absolue (curseur d'avance rapide, curseur du téléphone) : un seul saut, donc une seule
        nouvelle connexion au fournisseur quand on sort de la réserve. La lecture repart si le curseur l'avait figée."""
        s = max(0.0, float(s))
        if self._dur > 0:
            s = min(s, self._dur - 3)
        print("saut : %d:%02d → %d:%02d" % (self._pos // 60, self._pos % 60, s // 60, s % 60), flush=True)
        PROBE.event("saut", vers=round(s, 1), depuis=round(self._pos, 1))
        if self.mpv:
            self.mpv.send(["seek", s, "absolute+keyframes"])
            if getattr(self, "_scrub_held", False):
                self.mpv.send(["set_property", "pause", False])
        self._scrub_held = False
        self._pos = s
        self._seek_target, self._seek_t = s, time.monotonic()
        self.tick.emit()

    @Slot(bool)
    def scrubHold(self, on):
        """Curseur déplacé (télé ou téléphone) : lecture figée tout de suite, image et son, jusqu'au saut ou à
        l'annulation (09/12 : le film continuait pendant qu'on choisissait l'endroit)"""
        if not self.mpv or not self._playing or (self._item or {}).get("kind") == "live":
            return
        if on and not self._paused and not getattr(self, "_scrub_held", False):
            self._scrub_held = True
            self.mpv.send(["set_property", "pause", True])
        elif not on and getattr(self, "_scrub_held", False):
            self._scrub_held = False
            self.mpv.send(["set_property", "pause", False])

    @Slot(float)
    def seekBy(self, s):
        if self.mpv:
            self.mpv.send(["seek", s, "relative+keyframes"])
        else:
            self._pos = max(0, self._pos + s)
        self.tick.emit()

    @Property("QVariantMap", notify=changed)
    def item(self):
        return self._item or {}

    @Property(str, notify=changed)
    def source(self):
        """Source du direct en cours, pour le bandeau : « Netplus » ou « Xtream », et quel flux sur combien"""
        it = self._item or {}
        if it.get("kind") != "live":
            return ""
        st = it.get("streams") or []
        name = "Netplus" if it.get("url") and "netplus" in it.get("url", "").lower() else ("liste M3U" if it.get("url") else "Xtream")
        return name + ("  ·  flux %d/%d" % (it.get("_tried", 1), len(st)) if len(st) > 1 else "")

    @Property(bool, notify=changed)
    def playing(self):
        return self._playing

    @Property(bool, notify=changed)
    def paused(self):
        return self._paused

    @Property(float, notify=tick)
    def position(self):
        return self._pos

    @Property(float, notify=tick)
    def duration(self):
        return self._dur


# ---------------------------------------------------------------- image vidéo dans l'interface

def register_video_item():
    """Élément QML « Video » : mpv dessine dans l'interface (rendu OpenGL), menus par-dessus la vidéo"""
    import ctypes
    import mpv
    from PySide6.QtGui import QOpenGLContext
    from PySide6.QtOpenGL import QOpenGLFramebufferObject
    from PySide6.QtQml import qmlRegisterType
    from PySide6.QtQuick import QQuickFramebufferObject

    def get_proc_address(_ctx, name):
        ctx = QOpenGLContext.currentContext()
        addr = ctx.getProcAddress(name.decode("utf-8")) if ctx else 0
        return int(addr or 0)

    proc = mpv.MpvGlGetProcAddressFn(get_proc_address)

    class Renderer(QQuickFramebufferObject.Renderer):
        def __init__(self, item):
            super().__init__()
            self.item = item
            self.ctx = None
            self.keep = []

        def createFramebufferObject(self, size):
            # Qt devient propriétaire de l'image ; on garde l'enveloppe Python, sinon elle est libérée aussitôt
            fbo = QOpenGLFramebufferObject(size)
            self.keep.append(fbo)
            return fbo

        def render(self):
            p = self.item.player
            if p is None or p.mpv is None:
                return
            if self.ctx is None:
                self.ctx = mpv.MpvRenderContext(p.mpv, "opengl", opengl_init_params={"get_proc_address": proc})
                self.ctx.update_cb = self.item.frameReady.emit       # appelé hors du fil de l'interface
            fbo = self.framebufferObject()
            self.ctx.render(flip_y=False, opengl_fbo={"w": fbo.width(), "h": fbo.height(), "fbo": fbo.handle()})
            PROBE.renders += 1                       # images réellement dessinées (mesure de fluidité)
            win = self.item.window()
            if win is not None and not getattr(self, "_swap_hooked", False):
                # mpv cadence ses images sur les vrais rafraîchissements de l'écran (sans ça : saccades)
                self._swap_hooked = True
                ctx = self.ctx
                win.frameSwapped.connect(lambda: ctx.report_swap(), Qt.DirectConnection)

    class Video(QQuickFramebufferObject):
        frameReady = Signal()
        player = None

        def __init__(self, parent=None):
            super().__init__(parent)
            self.frameReady.connect(self.update)
            # Pas de miroir : mpv dessine déjà dans le sens d'OpenGL que Qt affiche (avec, l'image était à l'envers)

        def createRenderer(self):
            self._renderer = Renderer(self)           # gardé : sinon Python le libère sous les pieds de Qt
            return self._renderer

    qmlRegisterType(Video, "TVLibre", 1, 0, "Video")
    return Video


# ---------------------------------------------------------------- télécommande par l'iPhone

class Remote(QObject):
    _ctx = {}

    # Réception AirPlay (28/12) : UxPlay, modifié (airplay/), n'affiche rien ; il passe ici l'adresse de la vidéo et
    # les commandes. L'écran reste donc toujours à l'app (le 29/11, UxPlay le prenait au démarrage du Pi).
    _air = None                              # {"id", "t"} : dernière vidéo demandée

    def air_play(self, url, start, host, **more):
        """more : titre, aid et sid (rang de la piste dans le fichier, -1 = aucune), sub (sous-titres à part)"""
        vid = "air%d" % int(time.time() * 1000)
        self._air = {"id": vid, "t": time.time()}
        name = urllib.parse.unquote(urllib.parse.urlparse(url).path.rsplit("/", 1)[-1])
        name = re.sub(r"\.(mp4|m4v|mov|mkv|avi|ts|m3u8)$", "", name, flags=re.I)
        if re.fullmatch(r"[0-9A-Fa-f-]{32,36}", name):
            name = ""                        # (fichier servi par le lecteur d'Apple : nom interne, sans intérêt)
        name = (more.pop("titre", "") or re.sub(r"[._]+", " ", name)).strip()[:80] or "Vidéo AirPlay"
        q = dict({"kind": "airplay", "id": vid, "url": url, "name": name, "start": start, "host": host}, **more)
        print("vidéo du réseau : « %s » reçue de %s%s" % (name, host, " à %d s" % start if start > 1 else ""), flush=True)
        PROBE.event("airplay reçu", depuis=host)

        def go():
            if self.standby:
                self.set_standby(False)
            t0 = time.time()
            while getattr(self.player, "_asleep", False) and time.time() - t0 < 40:
                time.sleep(0.5)
                self._air_touch(vid)
            if self._air and self._air["id"] == vid:
                self.playRequest.emit(q)
        threading.Thread(target=go, daemon=True).start()
        return vid

    def _air_touch(self, vid):
        if self._air and self._air["id"] == vid:
            self._air["t"] = time.time()

    def air_state(self):
        """« phase durée position en_pause » : attente (ouverture), lecture, fin"""
        a, p = self._air, self.player
        if not a:
            return "fin 0 0 1"
        it = p._item or {}
        if p._playing and it.get("id") == a["id"]:
            a["vu"] = True
            if p._dur > 0:
                return "lecture %.3f %.3f %d" % (p._dur, max(0.0, p._pos), 1 if p._paused else 0)
            return "attente 0 0 0"
        if not a.get("vu") and time.time() - a["t"] < 10:
            return "attente 0 0 0"
        self._air = None
        return "fin 0 0 1"

    def air_mine(self):
        p = self.player
        return bool(self._air and p._playing and (p._item or {}).get("id") == self._air["id"])

    @Slot("QVariantMap")
    def setContext(self, ctx):
        """Écran affiché sur la télé (poussé par l'interface à chaque changement), lu par le téléphone"""
        self._ctx = dict(ctx or {})

    key = Signal(str)
    reload = Signal()
    playRequest = Signal("QVariantMap")
    searchRequest = Signal(str)
    # télécommande adaptative du téléphone : ce que la télé montre, et les commandes propres à chaque écran
    episodeRequest = Signal(int)
    versionRequest = Signal(int)        # (téléphone : version choisie sur la fiche ou pendant la lecture)
    subsRequest = Signal(str)           # (téléphone : sous-titres « no » ou « fr » sur la fiche)
    browseRequest = Signal(str)          # chaîne centrée dans la liste du téléphone : aperçu sur la télé
    zapRequest = Signal(int)
    mireRequest = Signal()
    stopRequest = Signal()
    airPause = Signal()
    standbyChanged = Signal()
    outputSleep = Signal()
    outputWake = Signal()

    # Veille (télécommande du téléphone) : l'app lâche la connexion du compte, écran noir, téléviseur en veille
    # par HDMI-CEC ; le téléphone a alors la priorité. Réveil : téléviseur rallumé sur cette entrée.
    STANDBY_FILE = os.path.join(DATA, "veille")

    updateChanged = Signal()
    volumeShown = Signal(int, bool)
    VERSION_FILE = os.path.join(HERE, ".version")          # écrit par le relais après chaque copie de l'app

    def __init__(self):
        super().__init__()
        self._standby = os.path.exists(self.STANDBY_FILE)
        self.awake_since = 0.0 if self._standby else time.time()
        self.version = self._disk_version()
        self._update_ready = False
        self._later_until = 0.0
        self.player = None
        t = QTimer(self)
        t.timeout.connect(self._check_update)
        t.start(30000)
        self._upd_timer = t

    def _disk_version(self):
        try:
            return open(self.VERSION_FILE).read().strip()
        except OSError:
            return ""

    def _check_update(self):
        """Nouvelle version copiée par le relais (qui ne relance jamais l'app pendant une lecture) : en veille, on
        l'applique aussitôt ; sinon on la propose à l'écran (OK : maintenant, Retour : plus tard, redemandé 30 min après
        ou au retour aux menus)."""
        v = self._disk_version()
        if not v or v == self.version:
            return
        if self._standby:
            print("mise à jour appliquée en veille (%s → %s)" % (self.version, v), flush=True)
            self.applyUpdate()
            return
        ready = time.time() >= self._later_until
        if ready != self._update_ready:
            self._update_ready = ready
            self.updateChanged.emit()

    @Property(bool, notify=updateChanged)
    def updateReady(self):
        return self._update_ready

    @Slot()
    def applyUpdate(self):
        PROBE.write("mise à jour", de=self.version, vers=self._disk_version())
        try:
            if self.player is not None:
                self.player.stop()
        except Exception:
            pass
        sys.stdout.flush()
        os._exit(0)            # systemd relance l'app (nouvelle version) en quelques secondes

    @Slot()
    def laterUpdate(self):
        self._later_until = time.time() + 1800
        self._update_ready = False
        self.updateChanged.emit()

    @Slot()
    def backToMenus(self):
        """Retour aux menus : bon moment pour reproposer une mise à jour mise de côté"""
        if self._later_until and self._disk_version() not in ("", self.version):
            self._later_until = 0.0
            self._check_update()

    @Property(bool, notify=standbyChanged)
    def standby(self):
        return self._standby

    @staticmethod
    def _cec(*args):
        import glob
        for d in sorted(glob.glob("/dev/cec*")):
            threading.Thread(target=_sh, args=(["cec-ctl", "-d", d, "--to", "0"] + list(args),), kwargs={"timeout": 8},
                             daemon=True).start()

    @staticmethod
    def _cec_active():
        """Au réveil, le Pi s'annonce source active (comme l'Apple TV) : la LG le lie à sa synchronisation d'alimentation"""
        import glob
        time.sleep(3)
        for d in sorted(glob.glob("/dev/cec*")):
            m = re.search(r"Physical Address\s*:\s*([0-9a-f.]+)", _sh(["cec-ctl", "-d", d], timeout=8) or "")
            if m and m.group(1) not in ("f.f.f.f", "15.15.15.15"):
                _sh(["cec-ctl", "-d", d, "--to", "15", "--active-source", "phys-addr=" + m.group(1)], timeout=8)

    @staticmethod
    def _cec_off():
        """Éteindre la télé : mise en veille demandée à la télé (HDMI-CEC) ; réponse notée par la sonde."""
        import glob
        for d in sorted(glob.glob("/dev/cec*")):
            # (adresse physique lue dans l'état de l'adaptateur ; « --phys-addr » sert à la CHANGER : rien n'était
            #  envoyé, d'où « Veille » sans effet sur la télé, vu le 30/11)
            pa = _sh(["cec-ctl", "-d", d], timeout=8) or ""
            m = re.search(r"Physical Address\s*:\s*([0-9a-f]+\.[0-9a-f]+\.[0-9a-f]+\.[0-9a-f]+)", pa)
            if not m or m.group(1) in ("15.15.15.15", "f.f.f.f"):
                PROBE.write("veille télé (HDMI-CEC)", prise=d, adresse=m.group(1) if m else "introuvable")
                continue                                    # prise sans télé
            out = []
            # adresse logique : réclamée à chaque fois (au démarrage télé éteinte, l'adaptateur restait « non
            # enregistré » et la télé ignore une mise en veille venant d'un appareil non enregistré)
            la = re.search(r"Logical Address(?:es)?\s*:\s*(.*)", pa)
            if not la or "Not Configured" in pa or "15" in (la.group(1) if la else ""):
                _sh(["cec-ctl", "-d", d, "--playback", "--osd-name", "TV Libre", "--vendor-id", "0x001582"], timeout=10)
            # Séquence exacte de l'Apple TV, captée sur ce réseau HDMI le 1/12 à 22:36 : « Standby » à tous, puis 2 s
            # plus tard « mon alimentation : veille » à tous ; la LG s'éteint à ce second message. Le répondeur
            # du Pi (qui dirait « allumé ») est suspendu pendant ce temps par le relais.
            try:
                urllib.request.urlopen("http://127.0.0.1:8090/cec/veille", timeout=5).read()
            except Exception:
                pass
            # (source active d'abord, comme l'était l'Apple TV quand elle a éteint la télé)
            out.append(_sh(["cec-ctl", "-d", d, "--to", "15", "--active-source", "phys-addr=" + m.group(1)], timeout=8))
            time.sleep(3)
            out.append(_sh(["cec-ctl", "-d", d, "--to", "15", "--standby"], timeout=8))
            time.sleep(2)
            out.append(_sh(["cec-ctl", "-d", d, "--to", "15", "--report-power-status", "pwr-state=standby"], timeout=8))
            PROBE.write("veille télé (HDMI-CEC)", prise=d, adresse=m.group(1),
                        logique=(la.group(1).strip()[:40] if la else "?"),
                        retour=" | ".join(" / ".join(l.strip() for l in (o or "").splitlines()
                                                     if re.search(r"Transmit|Tx|Nack|Not Ack|Error|Timeout|Abort", l))[:160]
                                          for o in out))

    def set_standby(self, on):
        if on == self._standby:
            return
        self._standby = on
        try:
            if on:
                os.makedirs(DATA, exist_ok=True)
                open(self.STANDBY_FILE, "w").close()
            elif os.path.exists(self.STANDBY_FILE):
                os.remove(self.STANDBY_FILE)
        except OSError:
            pass
        if on:
            self.stopRequest.emit()
            threading.Thread(target=self._cec_off, daemon=True).start()
            self.outputSleep.emit()                  # (signal : traité dans le fil de l'interface)
            PROBE.write("veille")
        else:
            self.awake_since = time.time()
            self.outputWake.emit()
            self._cec("--image-view-on")
            threading.Thread(target=self._cec_active, daemon=True).start()
            PROBE.write("réveil")
        self.standbyChanged.emit()


def serve_remote(remote, player, port=8091):
    """Commandes de l'iPhone à la maison :
    /key?k=up|down|left|right|ok|back|play|menu   touches de la télécommande
    /state                                         la télé lit-elle ? (priorité à la télé sur le compte)
    /play?kind=live&stream=…  /play?kind=movie|episode&id=…&ext=…   « Regarder sur la télé »
    /stop                                          « Arrêter la télé et regarder ici »"""
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def cast(self, what, q):
            """Envoi direct d'un ordinateur du réseau (AirFling, 28/12). Le film est lu chez celui qui l'envoie, nulle
            part ailleurs ; les commandes ne touchent que cette vidéo, jamais une chaîne mise entre-temps."""
            host = self.client_address[0].replace("::ffff:", "")

            def num(k, d=0.0):
                try:
                    v = float(q.get(k, d))
                    return v if v == v and abs(v) < 1e7 else d
                except ValueError:
                    return d
            if what == "appareil":
                return self.reply(200, {"nom": "TV Libre", "type": "tvlibre", "version": 1})
            if what == "lire":
                for k in ("url", "sub"):
                    if (k == "url" or q.get(k)) and not (re.match(r"http://", q.get(k, "")) and
                                                         urllib.parse.urlparse(q[k]).hostname == host):
                        return self.reply(403, {"error": "la vidéo doit venir de l'appareil qui l'envoie"})
                vid = remote.air_play(q["url"], max(0.0, num("v")), host, titre=q.get("titre", ""),
                                      aid=int(num("aid", -1)), sid=int(num("sid", -1)), sub=q.get("sub", ""))
                return self.reply(200, {"id": vid})
            mine = bool(remote._air) and remote._air["id"] == q.get("id")
            if what == "etat":
                phase, dur, pos, pause = (remote.air_state() if mine else "fin 0 0 1").split()
                vol = player._vol
                return self.reply(200, {"phase": phase, "duree": float(dur), "position": float(pos),
                                        "pause": pause == "1", "volume": 0 if vol["mute"] else min(100, vol["volume"])})
            if not mine:
                return self.reply(409, {"error": "la télé lit autre chose"})
            if what == "stop":
                live = remote.air_mine()
                remote._air = None
                if live:
                    remote.stopRequest.emit()
            elif not remote.air_mine():
                return self.reply(409, {"error": "pas encore en lecture"})
            elif what == "aller":
                player.seekTo(num("v"))
            elif what == "pause":
                if (num("v") > 0) != bool(player._paused):
                    remote.airPause.emit()
            elif what == "volume":
                v = player.set_volume(volume=max(0, min(100, num("v"))))
                remote.volumeShown.emit(int(round(v["volume"])), v["mute"])
            elif what == "pistes":
                player.castTracks(num("aid", -1), num("sid", -1))
            else:
                return self.reply(404, {"error": "inconnu"})
            return self.reply(200, {"ok": True})

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            q = dict(urllib.parse.parse_qsl(u.query))
            if u.path == "/key" and q.get("k") in ("volup", "voldown", "mute") and player.mpv:
                k = q["k"]
                if k == "mute":
                    v = player.set_volume(mute=not player._vol["mute"])
                else:
                    v = player.set_volume(volume=player._vol["volume"] + (5 if k == "volup" else -5))
                remote.volumeShown.emit(int(round(v["volume"])), v["mute"])     # barre de volume à l'écran
                return self.reply(200, {"ok": True, "volume": v["volume"], "muet": v["mute"]})
            if u.path == "/notice" and q.get("t"):
                print("panne : " + q["t"][:120], flush=True)        # (journal de l'app : vu par la boîte noire)
                cat = getattr(remote, "catalog", None)
                if cat is not None:
                    cat.notice.emit(q["t"][:120])
                return self.reply(200, {"ok": True})
            if u.path == "/logos/rafraichir":
                # logos nouvellement gardés sur la carte par le relais : la grille les prend
                cat = getattr(remote, "catalog", None)
                n = 0
                for lst in (cat._channels.values() if cat else []):
                    for c in lst:
                        loc = logo_pick(c.get("logos") or [c.get("logo_src") or ""])
                        if loc != c.get("logo"):
                            c["logo"] = loc
                            n += 1
                if n and cat is not None:
                    cat.changed.emit()
                return self.reply(200, {"ok": True, "mis_a_jour": n})
            if u.path == "/synchro/lancer":
                cat = getattr(remote, "catalog", None)
                if cat is None or player._playing:
                    return self.reply(409, {"error": "télé en lecture : test remis à plus tard"})
                if getattr(cat, "_sync_running", False):
                    return self.reply(200, {"ok": True, "deja": True})
                cat._sync_running = True

                def job():
                    try:
                        cat.run_sync_check(lambda: player._playing)
                    finally:
                        cat._sync_running = False
                threading.Thread(target=job, daemon=True).start()
                return self.reply(200, {"ok": True, "duree_s": 200 * len(cat.sync_pairs())})
            if u.path == "/synchro":
                try:
                    return self.reply(200, json.load(open(CARAIBES)))
                except Exception:
                    return self.reply(200, {"bilan": "pas encore de test" + (" (en cours)" if getattr(
                        getattr(remote, "catalog", None), "_sync_running", False) else "")})
            if u.path == "/netplus":
                # noms de la liste Netplus (sans adresse), pour vérifier ce qui est rattaché ou non (10/12)
                qq = lineup.fold(q.get("q", ""))
                rows = [{"nom": c["name"], "groupe": c.get("group", ""), "pays": c.get("country", "")}
                        for c in (getattr(getattr(remote, "catalog", None), "_raw", None) or [])
                        if not c.get("xtream") and qq in lineup.fold(c["name"])]
                return self.reply(200, rows[:200])
            if u.path == "/grille":
                # grille affichée sur la télé (noms et nombre de flux, sans adresse ni identifiant), pour le tri
                cat = getattr(remote, "catalog", None)
                out = []
                for g in (cat._groups if cat else []):
                    out.append({"groupe": g["name"], "chaines": [
                        {"num": c.get("num"), "nom": c.get("name"), "flux": len(c.get("streams") or []),
                         "logo": c.get("logo_src") or "", "logos": c.get("logos") or [],
                         "netplus": any(x.get("url") and "netplus" in x.get("url", "").lower() for x in c.get("streams") or [])}
                        for c in cat._channels.get(g["id"], [])]})
                return self.reply(200, out)
            if u.path == "/mire":
                remote.mireRequest.emit()
                return self.reply(200, {"ok": True})
            if u.path == "/search":
                remote.searchRequest.emit(q.get("q", "")[:80])
                return self.reply(200, {"ok": True})
            if u.path == "/key" and q.get("k") == "signal":
                PROBE.mark("iPhone")
                return self.reply(200, {"ok": True})
            if u.path == "/sonde/rapport":
                body = PROBE.report(int(q.get("jours", "31") or 31)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if u.path == "/sonde/brut":
                body = PROBE.raw(int(q.get("jours", "31") or 31)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if u.path == "/chaines":
                # liste des chaînes pour la télécommande du téléphone (même ordre et mêmes numéros que la télé) ;
                # programme en cours seulement s'il est déjà connu (aucune demande au fournisseur ici)
                cat = getattr(remote, "catalog", None)
                out = []
                for g in (cat._groups if cat else []):
                    out.append({"groupe": g["name"], "chaines": [
                        {"num": str(c.get("num") or ""), "nom": c.get("name") or "",
                         "maintenant": ((cat._epg.get(c.get("id")) or {}).get("now") or "") if cat else ""}
                        for c in cat._channels.get(g["id"], [])]})
                return self.reply(200, out)
            if u.path == "/logo" and q.get("n"):
                # logo gardé sur la carte du Pi : le téléphone ne va pas le chercher chez le fournisseur (règle stricte)
                cat = getattr(remote, "catalog", None)
                c = next((c for c in (cat._flat if cat else []) if str(c.get("num")) == q["n"]), None)
                loc = logo_pick(c.get("logos") or [c.get("logo_src") or ""]) if c else ""
                if loc.startswith("file://") and os.path.exists(loc[7:]):
                    body = open(loc[7:], "rb").read()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Cache-Control", "max-age=86400")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                return self.reply(404, {"error": "pas de logo gardé"})
            if u.path == "/parcours" and q.get("n"):
                remote.browseRequest.emit(q["n"])
                return self.reply(200, {"ok": True})
            if u.path == "/key" and q.get("k") in ("up", "down", "left", "right", "ok", "back", "play", "menu", "chup", "chdown", "hold"):
                LAST_KEY[0] = time.monotonic()
                if q["k"] in ("back", "menu"):
                    ESCAPE_KEY[0] = time.monotonic()
                if q["k"] in ("back", "menu") and player._playing:
                    print("touche %s pendant la lecture (téléphone)" % q["k"], flush=True)
                remote.key.emit(q["k"])
                return self.reply(200, {"ok": True})
            if u.path == "/scrub":
                player.scrubHold(q.get("on", "1") == "1")
                return self.reply(200, {"ok": True})
            if u.path == "/seek" and q.get("to"):
                try:
                    player.seekTo(float(q["to"]))
                except ValueError:
                    return self.reply(400, {"error": "position"})
                return self.reply(200, {"ok": True})
            if u.path == "/state":
                it = player._item or {}
                return self.reply(200, {"playing": player._playing, "name": it.get("name"), "kind": it.get("kind"),
                                        "pos": round(player._pos, 1), "dur": round(player._dur, 1),
                                        "paused": player._paused, "ahead": (player._vod_state or {}).get("ahead", 0),
                                        "since": getattr(player, "since", 0), "standby": remote.standby,
                                        "awake_since": remote.awake_since, "version": remote.version,
                                        "mise_a_jour_prete": remote._disk_version() not in ("", remote.version),
                                        "reserve_film": _proxy_snapshot(),
                                        "ecran": remote._ctx, "pistes": player.tracks if player._playing else [],
                                        "etat": {k: v for k, v in (player._vod_state or {}).items()
                                                 if k in ("show", "title", "detail")}})
            if u.path == "/version" and q.get("i", "").isdigit():
                remote.versionRequest.emit(int(q["i"]))
                return self.reply(200, {"ok": True})
            if u.path == "/soustitres" and q.get("v") in ("no", "fr"):
                remote.subsRequest.emit(q["v"])
                return self.reply(200, {"ok": True})
            if u.path == "/piste" and q.get("type") in ("audio", "sub"):
                player.selectTrack(q["type"], int(q.get("id") or 0))
                return self.reply(200, {"ok": True})
            if u.path == "/episode" and q.get("i", "").isdigit():
                remote.episodeRequest.emit(int(q["i"]))
                return self.reply(200, {"ok": True})
            if u.path == "/zap" and q.get("i", "").lstrip("-").isdigit():
                remote.zapRequest.emit(int(q["i"]))
                return self.reply(200, {"ok": True})
            if u.path == "/miseajour":
                if q.get("maintenant") == "1":
                    remote.key.emit("ok")                 # (fenêtre de mise à jour : OK installe)
                else:
                    remote.laterUpdate()
                return self.reply(200, {"ok": True})
            if u.path == "/power":
                # « Allumer » reçu moins de 10 s après « Veille » : ignoré (1/12 : un réveil arrivait 2 à 4 s après
                # chaque veille et l'annulait avant la coupure du signal), noté dans la sonde avec son origine
                if q.get("on") == "1" and remote.standby and time.time() - getattr(remote, "_t_sleep", 0) < 10:
                    PROBE.write("réveil ignoré", apres_s=round(time.time() - remote._t_sleep, 1),
                                origine=q.get("from", self.client_address[0]))
                    return self.reply(200, {"ok": True, "standby": True, "ignore": True})
                if q.get("on") == "0":
                    remote._t_sleep = time.time()
                remote.set_standby(q.get("on") == "0")
                return self.reply(200, {"ok": True, "standby": remote.standby})
            if u.path.startswith("/airplay/"):
                # (réservé au récepteur AirPlay de ce Raspberry)
                if self.client_address[0] not in ("127.0.0.1", "::1"):
                    return self.reply(403, {"error": "local"})
                if u.path == "/airplay/etat":
                    return self.reply(200, remote.air_state())
                try:
                    v = float(q.get("v") or 0)
                except ValueError:
                    v = 0.0
                if u.path == "/airplay/lire":
                    if not re.match(r"https?://", q.get("url", "")):
                        return self.reply(400, {"error": "adresse"})
                    remote.air_play(q["url"], max(0.0, v), urllib.parse.urlparse(q["url"]).hostname or "")
                elif remote.air_mine():
                    if u.path == "/airplay/aller":
                        player.seekTo(v)
                    elif u.path == "/airplay/vitesse" and (v == 0) != bool(player._paused):
                        remote.airPause.emit()
                    elif u.path == "/airplay/stop":
                        remote._air = None
                        remote.stopRequest.emit()
                elif u.path == "/airplay/stop":
                    remote._air = None
                return self.reply(200, "ok")
            if u.path.startswith("/cast/"):
                return self.cast(u.path[6:], q)
            if u.path == "/reload":
                remote.reload.emit()
                return self.reply(200, {"ok": True})
            if u.path == "/stop":
                remote.stopRequest.emit()
                return self.reply(200, {"ok": True})
            if u.path == "/play" and q.get("kind") in ("live", "movie", "episode"):
                remote.playRequest.emit(q)
                return self.reply(200, {"ok": True})
            self.reply(404, {"error": "inconnu"})

    srv = ThreadingHTTPServer(("0.0.0.0", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# ---------------------------------------------------------------- démarrage

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="catalogue fictif, sans compte ni vidéo")
    ap.add_argument("--shot", help="capture d'écran PNG puis quitte (avec --demo)")
    ap.add_argument("--page", default="direct", help="page de la capture : direct, films, series, lecture")
    ap.add_argument("--keys", default="", help="touches jouées avant la capture (essai), ex. right,down,ok")
    args = ap.parse_args()

    if args.shot:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    # Rendu dans le fil principal : avec mpv dans Qt, le rendu en fil séparé pouvait se bloquer (vu en essai)
    if not EXTERNAL_VIDEO:
        os.environ.setdefault("QSG_RENDER_LOOP", "basic")
    from PySide6.QtQml import QQmlApplicationEngine
    from PySide6.QtQuick import QQuickWindow, QSGRendererInterface
    external = EXTERNAL_VIDEO and not args.demo
    if external:
        if not DRM_VIDEO:
            wayland_screen()                              # 1080p 50 Hz avant d'ouvrir la vidéo
        QQuickWindow.setDefaultAlphaBuffer(True)          # interface transparente : la vidéo de mpv se voit dessous
        # (et surface avec canal alpha pour toutes les fenêtres : sur le Pi, l'image d'interface sortait 100 % opaque,
        #  fond noir derrière le bandeau, relevé du 30/11 ; sans alpha, la plateforme hors écran dessine en RGB32)
        from PySide6.QtGui import QSurfaceFormat
        f = QSurfaceFormat.defaultFormat()
        f.setAlphaBufferSize(8)
        QSurfaceFormat.setDefaultFormat(f)
    elif not args.demo:
        QQuickWindow.setGraphicsApi(QSGRendererInterface.GraphicsApi.OpenGL)   # mpv dessine en OpenGL
    app = QGuiApplication(sys.argv)
    app.setApplicationName("TV Libre")

    xt, cfg = None, {}
    if not args.demo:
        cfg = json.load(open(CONFIG))
        xt = Xtream(cfg["server"], cfg["username"], cfg["password"])
    catalog = Catalog(xt, demo=args.demo, fallback=cfg.get("fallback", []) if not args.demo else ())
    player = Player(xt, demo=args.demo)
    player.progressSaved.connect(catalog.progressChanged)
    remote = Remote()
    remote.player = player
    remote.catalog = catalog                     # (messages de panne envoyés par le relais)
    if not remote.standby and not args.demo:
        threading.Thread(target=remote._cec_active, daemon=True).start()   # source active dès le démarrage
    remote.outputSleep.connect(player.sleepLater)          # (slots du lecteur : exécutés dans le fil de l'interface)
    remote.outputWake.connect(player.wakeNow)
    if remote.standby and not args.demo:
        QTimer.singleShot(4000, lambda: threading.Thread(target=player.sleep_output, daemon=True).start())
    if player.external:
        player.on_mpv_key(lambda k: remote.key.emit(k))
    remote.reload.connect(catalog.reapply)
    remote.airPause.connect(player.togglePause)
    if not args.shot:
        serve_remote(remote, player)

    if not args.demo and not external:
        Video = register_video_item()
        Video.player = player

    engine = QQmlApplicationEngine()
    ctx = engine.rootContext()
    ctx.setContextProperty("catalog", catalog)
    ctx.setContextProperty("player", player)
    ctx.setContextProperty("remote", remote)
    ctx.setContextProperty("demoMode", args.demo)
    ctx.setContextProperty("externalVideo", external)
    ctx.setContextProperty("offscreenUi", external and DRM_VIDEO)
    ctx.setContextProperty("startPage", args.page)
    engine.load(QUrl.fromLocalFile(os.path.join(HERE, "qml", "Main.qml")))
    if not engine.rootObjects():
        sys.exit("interface introuvable ou invalide")
    player.window = engine.rootObjects()[0]          # (remise au-dessus après une relance de mpv)
    PLAYER[0] = player
    # outils disponibles pour l'alignement par le son au changement de source (préparation)
    try:
        import numpy  # noqa: F401
        has_np = "oui"
    except ImportError:
        has_np = "non"
    import shutil as _shu
    print("outils : numpy %s, ffmpeg %s" % (has_np, "oui" if _shu.which("ffmpeg") else "non"), flush=True)
    stall_watch(app)
    if external and DRM_VIDEO:
        player.overlay = UiOverlay(player.window, player)
        threading.Thread(target=evdev_keys, args=(remote.key.emit,), daemon=True).start()

    if args.shot:
        win = engine.rootObjects()[0]
        keys = [k for k in args.keys.split(",") if k]
        def shoot():
            win.grabWindow().save(args.shot)
            app.quit()
        for i, k in enumerate(keys):
            QTimer.singleShot(1500 + 250 * i, lambda k=k: remote.key.emit(k))
        QTimer.singleShot(2500 + 250 * len(keys), shoot)
    code = app.exec()
    sys.stdout.flush()
    os._exit(code)            # sans attendre les demandes au serveur encore en route


if __name__ == "__main__":
    main()
