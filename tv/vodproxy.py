"""Intermédiaire local des films et séries (même principe que Remux.swift dans l'app iPhone, et que le cache de Kodi).

Une seule connexion au serveur à la fois, qui lit le film en avance (jusqu'à ~15 min ou 400 Mo) dans des morceaux
de 4 Mo en mémoire. mpv lit toujours dans cette réserve, par http://127.0.0.1:8093/v/<jeton>.<ext> (avec Range).

Le serveur accorde une rafale à chaque nouvelle connexion puis bride (observé par Agly, confirmé par la boîte noire
le 29/11 : 3,9 Mo/s juste après une reconnexion). La connexion n'est donc relancée, toujours à l'endroit exact où
la réserve s'arrête et jamais en double, que :
  - quand elle est muette (8 s sans données), avec un délai croissant si ça se répète ;
  - quand la situation devient critique (moins de 60 s d'avance ET débit sous 1,3 fois celui du film depuis 15 s),
    au plus une fois toutes les 3 minutes, pour ne pas se faire repérer par le serveur ;
  - quand la réserve est pleine : la connexion est fermée, puis rouverte quand elle redescend (nouvelle rafale).
Une lecture loin de la réserve (index en fin de fichier, saut) est servie par la même connexion repositionnée ;
la réserve déjà chargée n'est pas jetée tant qu'elle reste proche d'une lecture récente."""

import collections
import json
import os
import subprocess
import sys
import http.client
import http.server
import socket
import socketserver
import struct
import threading
import time
import urllib.parse
import urllib.request
import uuid

CHUNK = 4 << 20
AHEAD_MAX_BYTES = 400 << 20
AHEAD_MAX_S = 900
REFILL_BELOW = 0.75              # la réserve pleine est rouverte quand elle redescend sous 75 %
BACK_BYTES = 48 << 20
SILENT_S = 12                    # (app iPhone : 12 s de silence avant relance)
CONNECT_S = 30                   # (app iPhone : 30 s pour qu'une connexion réponde ; le serveur est parfois lent)
CRITICAL_AHEAD_S = 60
CRITICAL_RATE = 1.3
CYCLE_MIN_INTERVAL = 180
URGENT_AHEAD_S = 15              # réserve presque vide et débit bridé : relance d'urgence, même avant les 3 min
URGENT_MIN_INTERVAL = 45
PORT = 8093
RELAY = "http://127.0.0.1:8090"


class Film:
    def __init__(self, url, ua, log, delay=0.0):
        self.url, self.ua, self.log = url, ua, log
        self.start_delay = delay             # (laisse au lecteur le temps de fermer la chaîne d'avant : une seule connexion)
        self.token = uuid.uuid4().hex[:12]
        self.chunks = {}                     # index -> bytearray (plein ou en cours)
        self.total = None
        self.cond = threading.Condition()
        self.want = 0                        # position que la connexion doit servir (première donnée manquante utile)
        self.reads = collections.deque()     # (t, position lue par mpv)
        self.delivered = collections.deque() # (t, octets livrés à mpv)
        self.received = collections.deque()  # (t, octets reçus du serveur)
        self.conn_pos = None                 # position courante de la connexion (None : fermée)
        self.closed = False
        self.waiting = None                  # position attendue par une lecture bloquée
        self.stats = {"connexions": 0, "relances_critiques": 0, "relances_muettes": 0, "pleine": 0,
                      "derniere_relance": 0.0, "erreurs": 0}
        self.last_data = time.time()
        self.slow_until = 0.0                # fournisseur qui bride : essais espacés jusque-là
        # état montré à l'écran (bandeau d'état du film)
        self.fails = 0                       # échecs de connexion d'affilée
        self.last_error = ""
        self.hosts = set()                   # serveurs contactés (redirections comprises)
        self.refus = 0                       # refus « compte déjà utilisé » (HTTP 458) d'affilée
        self.compte = None                   # (heure, vérification du relais)
        self.compte_etat = None              # ce que le fournisseur compte (actives, max, depuis)
        self.retry_at = 0.0                  # prochain essai prévu
        self.diag_running = False
        self.diag = None                     # (heure, verdict, remède)
        threading.Thread(target=self._fetch_loop, daemon=True).start()
        threading.Thread(target=self._outage_watch, daemon=True).start()

    def _account_state(self):
        try:
            return json.loads(urllib.request.urlopen(RELAY + "/compte/etat", timeout=12).read())
        except Exception as e:
            return {"erreur": str(e)[:60]}

    def _wait_account_free(self, limit=180):
        t0 = time.time()
        while not self.closed and time.time() - t0 < limit:
            st = self._account_state()
            self.compte_etat = dict(st, depuis=round(time.time() - t0))
            act, mx = st.get("actives"), st.get("max")
            if isinstance(act, int) and isinstance(mx, int) and act < mx:
                self.log("films : le fournisseur compte %d connexion(s) sur %d, place libre : reconnexion" % (act, mx))
                return
            self.retry_at = time.time() + 5
            time.sleep(5)
        self.log("films : place toujours prise après %d s, nouvel essai quand même" % (time.time() - t0))

    def _free_account(self):
        try:
            q = urllib.parse.urlencode({"garder": os.getpid(), "hotes": ",".join(sorted(self.hosts))})
            r = json.loads(urllib.request.urlopen(RELAY + "/compte/liberer?" + q, timeout=20).read())
        except Exception as e:
            r = {"erreur": str(e)[:80]}
        self.log("films : compte occupé (458), vérification : %s" % json.dumps(r, ensure_ascii=False))
        return r

    def _outage_watch(self):
        """Flux muet depuis 20 s alors que la réserve est basse (ou qu'une lecture attend) : le relais fait le
        diagnostic VPN / fournisseur et applique le remède ; ici, essais espacés si c'est le fournisseur"""
        last = 0.0
        while not self.closed:
            time.sleep(2)
            now = time.time()
            with self.cond:
                low = self.waiting is not None or self.ahead_bytes() / self.film_rate() < 60
                if self.total is not None and self._contig_end(self.reader_pos()) >= self.total:
                    low = False                       # (tout est déjà là)
            if not low or now - self.last_data < 20 or now - last < 90:
                continue
            last = now
            self.diag_running = True
            try:
                r = json.loads(urllib.request.urlopen(RELAY + "/diag/panne?source=film", timeout=150).read())
            except Exception as e:
                self.log("films : diagnostic de panne impossible (%s)" % e)
                continue
            finally:
                self.diag_running = False
            self.stats["diagnostic"] = "%s (%s)" % (r.get("verdict"), r.get("remede"))
            self.diag = (time.time(), r.get("verdict") or "", r.get("remede") or "")
            if r.get("verdict") in ("fournisseur", "compte"):
                self.slow_until = time.time() + 180

    # -------------------------------------------------- réserve
    def _have(self, pos):
        c = self.chunks.get(pos // CHUNK)
        return c is not None and pos % CHUNK < len(c)

    def _contig_end(self, pos):
        """Fin de la partie chargée sans trou à partir de pos"""
        while True:
            c = self.chunks.get(pos // CHUNK)
            if c is None:
                return pos
            end = (pos // CHUNK) * CHUNK + len(c)
            if pos >= end:
                return pos
            if len(c) < CHUNK:
                return end
            pos = end

    def _rate(self, dq, window):
        now = time.time()
        while dq and now - dq[0][0] > 120:
            dq.popleft()
        n = sum(b for t, b in dq if now - t <= window)
        return n / window

    # Réserve confortable : téléchargement modéré, au plus 3 fois le débit du film (09/12 : à pleine vitesse, la puce
    # Wi-Fi 5 GHz du Raspberry se figeait sous la charge, coupures de 1 à 2 min ; et le flux d'un film n'a pas besoin
    # de plus une fois 2 min d'avance prises)
    PACE_AHEAD_S, PACE_FACTOR = 120, 3.0

    def _pace(self):
        fr = self.film_rate()
        if self.ahead_bytes() / fr < self.PACE_AHEAD_S:
            return 0.0
        rate = self._rate(self.received, 5)
        return 0.0 if rate <= self.PACE_FACTOR * fr else min(0.5, (64 << 10) / (self.PACE_FACTOR * fr))

    def film_rate(self):
        """Débit du film (octets/s), d'après ce que mpv consomme sur 60 s (au moins 150 ko/s par prudence)"""
        return max(150e3, self._rate(self.delivered, 60))

    def reader_pos(self):
        return self.reads[-1][1] if self.reads else 0

    def ahead_bytes(self):
        p = self.reader_pos()
        return self._contig_end(p) - p

    def snapshot(self):
        with self.cond:
            fr = self.film_rate()
            ab = self.ahead_bytes()
            now = time.time()
            p = self.reader_pos()
            done = self.total is not None and self._contig_end(p) >= self.total
            return dict(self.stats, avance_s=round(ab / fr, 1), avance_mo=round(ab / 1e6, 1),
                        debit_ko_s=round(self._rate(self.received, 10) / 1e3), film_ko_s=round(fr / 1e3),
                        connexion_ouverte=self.conn_pos is not None,
                        memoire_mo=round(sum(len(c) for c in self.chunks.values()) / 1e6),
                        muet_s=round(now - self.last_data, 1), echecs=self.fails,
                        reessai_dans_s=round(max(0.0, self.retry_at - now), 1),
                        attente_lecture=self.waiting is not None, tout_charge=done,
                        diag_en_cours=self.diag_running, derniere_erreur=self.last_error if self.fails else "",
                        refus_458=self.refus, compte=self.compte[1] if self.compte and self.refus else None,
                        compte_etat=self.compte_etat if self.refus else None,
                        diag_verdict=self.diag[1] if self.diag else "", diag_remede=self.diag[2] if self.diag else "",
                        diag_age_s=round(now - self.diag[0]) if self.diag else None)

    def _prune(self):
        """Ne garde que ce qui est proche des lectures de la dernière minute (index de fin de fichier compris)"""
        now = time.time()
        while self.reads and now - self.reads[0][0] > 60 and len(self.reads) > 1:
            self.reads.popleft()
        keep = set()
        for _, p in list(self.reads)[-50:] + [(0, self.want)]:
            lo, hi = max(0, p - BACK_BYTES), p + AHEAD_MAX_BYTES + CHUNK
            keep.update(range(lo // CHUNK, hi // CHUNK + 1))
        for i in list(self.chunks):
            if i not in keep:
                del self.chunks[i]

    # -------------------------------------------------- connexion unique au serveur
    def _align(self, pos):
        """Début de connexion valable pour servir pos : la suite exacte de ce qu'on a dans son morceau"""
        i = pos // CHUNK
        c = self.chunks.get(i)
        return i * CHUNK + (len(c) if c is not None else 0)

    def _target(self):
        """Où la connexion doit être, ou None si rien à charger (réserve pleine)"""
        if self.waiting is not None and not self._have(self.waiting):
            return self._align(self.waiting)                          # une lecture attend : priorité
        p = self.reader_pos()
        end = self._contig_end(p)
        limit = min(AHEAD_MAX_BYTES, int(self.film_rate() * AHEAD_MAX_S))
        if self.total is not None and end >= self.total:
            return None
        if end - p >= limit:
            return None
        if self.conn_pos is None and end - p >= limit * REFILL_BELOW:
            return None                                               # (réserve encore haute : on ne rouvre pas)
        return end

    def _fetch_loop(self):
        backoff = 1.0
        if self.start_delay:
            time.sleep(self.start_delay)
        while not self.closed:
            with self.cond:
                target = self._target()
                while target is None and not self.closed:
                    if self.conn_pos is not None:
                        self.stats["pleine"] += 1
                    self.conn_pos = None
                    self.cond.wait(2)
                    target = self._target()
                if self.closed:
                    return
            try:
                self._stream_from(target)
                backoff = 1.0
                self.fails = 0
                self.refus = 0
            except Exception as e:
                self.stats["erreurs"] += 1
                self.fails += 1
                self.last_error = str(e)[:80]
                if "HTTP 458" in str(e):
                    # Compte déjà utilisé : notre connexion est fermée (r.close dans _open), le relais ferme tout ce qui
                    # tient encore le compte sur le Raspberry, puis essais espacés (le fournisseur garde la session
                    # quelques dizaines de secondes ; des essais rapprochés la prolongent)
                    self.refus += 1
                    self.compte = (time.time(), self._free_account())
                    # Le fournisseur dit lui-même combien de connexions il compte (active_cons / max_connections) :
                    # on attend qu'il libère la place, puis on reconnecte aussitôt, sans essais à l'aveugle
                    self._wait_account_free()
                    backoff = 1.0
                    self.retry_at = 0.0
                    continue
                if "timed out" in str(e).lower():
                    self.stats["relances_muettes"] += 1
                self.log("films : connexion interrompue (%s), reprise dans %.0f s" % (str(e)[:80], backoff))
                wait = max(backoff, 15.0) if time.time() < self.slow_until else backoff
                self.retry_at = time.time() + wait
                time.sleep(wait)
                # (attente courte : avec 30 s, une fois le serveur revenu, le film restait figé jusqu'à 30 s de plus,
                #  vu le 29/11 à 22:10 ; le silence de 12 s espace déjà les essais)
                backoff = min(5.0, backoff * 2)
            with self.cond:
                self.conn_pos = None
            time.sleep(0.5)                      # (le serveur voit la fermeture avant la connexion suivante)

    def _open(self, start):
        """Connexion au serveur (redirections suivies), 30 s pour répondre, puis 12 s de silence au plus"""
        url = self.url
        for _ in range(6):
            u = urllib.parse.urlsplit(url)
            self.hosts.add(u.netloc)
            cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
            conn = cls(u.hostname, u.port, timeout=CONNECT_S)
            path = (u.path or "/") + ("?" + u.query if u.query else "")
            conn.request("GET", path, headers={"User-Agent": self.ua, "Range": "bytes=%d-" % start})
            sock = conn.sock           # (gardée : quand le serveur annonce « Connection: close », http.client
            r = conn.getresponse()     #  la détache de la connexion après la réponse)
            if r.status in (301, 302, 303, 307, 308) and r.getheader("Location"):
                url = urllib.parse.urljoin(url, r.getheader("Location"))
                conn.close()
                continue
            if r.status >= 400:
                conn.close()
                raise IOError("HTTP %d" % r.status)
            sock.settimeout(SILENT_S)
            r.headers = r.msg
            self._sock = sock
            return r
        raise IOError("trop de redirections")

    def _reset_stale(self):
        """Connexions restées muettes (coupure du Wi-Fi) : fermées net (RST) maintenant que le réseau répond, avant
        d'en ouvrir une nouvelle. Fermées pendant la coupure, leur fin ne parvenait pas au fournisseur, qui gardait
        une session fantôme et refusait la suivante (« compte déjà utilisé », 458, 07/12)."""
        stale, self._stale = getattr(self, "_stale", []), []
        for sk in stale:
            try:
                sk.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                sk.close()
                self.stats["fermetures_nettes"] = self.stats.get("fermetures_nettes", 0) + 1
            except OSError:
                pass
        if stale:
            self.log("films : %d ancienne(s) connexion(s) fermée(s) net avant de reconnecter" % len(stale))
            time.sleep(0.5)

    def _stream_from(self, start):
        # au plus une ouverture de connexion par seconde et demie (sauts en rafale : le Wi-Fi du Raspberry et le
        # fournisseur supportent mal une série de connexions ouvertes coup sur coup)
        gap = time.time() - getattr(self, "_last_open", 0.0)
        if gap < 1.5:
            time.sleep(1.5 - gap)
        self._last_open = time.time()
        self._reset_stale()
        r = self._open(start)
        with self.cond:
            self.stats["connexions"] += 1
            self.fails = 0                   # (le serveur a répondu)
            self.refus = 0
            if r.status == 206:
                cr = r.headers.get("Content-Range", "")
                if "/" in cr and cr.rsplit("/", 1)[1].isdigit():
                    self.total = int(cr.rsplit("/", 1)[1])
            elif r.status == 200:
                if start != 0:
                    raise IOError("le serveur ignore la position demandée")
                cl = r.headers.get("Content-Length")
                if cl and cl.isdigit():
                    self.total = int(cl)
            self.conn_pos = start
        opened = time.time()
        slow_since = None
        pos = start
        pace = 0.0
        while not self.closed:
            if pace:
                time.sleep(pace)             # (hors du verrou : mpv continue de lire pendant la pause)
            try:
                data = r.read(64 << 10)      # (délai de lecture : SILENT_S, connexion muette → exception)
            except (socket.timeout, TimeoutError):
                # muette : pas fermée tout de suite (le réseau est peut-être coupé, la fin se perdrait) ; elle le
                # sera net juste avant la prochaine connexion
                sk = getattr(self, "_sock", None)
                if sk is not None:
                    self._stale = (getattr(self, "_stale", []) + [sk])[-4:]
                    self._sock = None
                raise
            if not data:
                r.close()
                return
            now = time.time()
            self.last_data = now
            with self.cond:
                self.received.append((now, len(data)))
                off = 0
                while off < len(data):
                    i, o = pos // CHUNK, pos % CHUNK
                    c = self.chunks.get(i)
                    if c is None and o == 0:
                        c = self.chunks[i] = bytearray()
                    if c is None or len(c) < o:
                        r.close()            # (morceau élagué entre-temps : on repart d'une position valable)
                        return
                    if len(c) > o:           # déjà là (relecture d'une zone connue) : on avance
                        n = min(len(c) - o, len(data) - off)
                    else:
                        n = min(CHUNK - o, len(data) - off)
                        c.extend(data[off:off + n])
                    off += n
                    pos += n
                self.conn_pos = pos
                self.cond.notify_all()
                pace = self._pace()
                target = self._target()
                if target is None or target != pos:
                    r.close()                # réserve pleine, ou lecture ailleurs : on se repositionne
                    return
                # situation critique : peu d'avance et débit bridé → nouvelle connexion (rafale), rarement
                fr = self.film_rate()
                rate = self._rate(self.received, 10)
                ahead_s = self.ahead_bytes() / fr
                if ahead_s < CRITICAL_AHEAD_S and rate < CRITICAL_RATE * fr and now - opened > 15:
                    slow_since = slow_since or now
                else:
                    slow_since = None
                since = now - self.stats["derniere_relance"]
                urgent = (ahead_s < URGENT_AHEAD_S and rate < fr and now - opened > 10 and since > URGENT_MIN_INTERVAL)
                if (slow_since and now - slow_since > 15 and since > CYCLE_MIN_INTERVAL) or urgent:
                    if urgent:
                        self.stats["relances_urgentes"] = self.stats.get("relances_urgentes", 0) + 1
                    self.stats["relances_critiques"] += 1
                    self.stats["derniere_relance"] = now
                    self.log("films : avance %.0f s, débit %.0f ko/s pour %.0f ko/s : nouvelle connexion" % (
                        ahead_s, rate / 1e3, fr / 1e3))
                    r.close()
                    return
                if len(self.received) % 64 == 0:
                    self._prune()

    # -------------------------------------------------- lecture par mpv
    def read(self, pos, n, timeout=45):
        """Jusqu'à n octets à partir de pos (attend qu'ils arrivent)"""
        deadline = time.time() + timeout
        with self.cond:
            self.reads.append((time.time(), pos))
            while not self._have(pos):
                if self.total is not None and pos >= self.total:
                    return b""
                self.waiting = pos
                self.cond.notify_all()
                left = deadline - time.time()
                if left <= 0 or self.closed:
                    self.waiting = None
                    raise TimeoutError("données absentes")
                self.cond.wait(min(1.0, left))
            if self.waiting == pos:
                self.waiting = None
            c = self.chunks[pos // CHUNK]
            o = pos % CHUNK
            out = bytes(c[o:o + n])
            self.delivered.append((time.time(), len(out)))
            self.reads.append((time.time(), pos + len(out)))
            self.cond.notify_all()
            return out

    def close(self):
        with self.cond:
            self.closed = True
            self.chunks.clear()
            self.cond.notify_all()
        # connexion au serveur fermée tout de suite (avant : à la lecture suivante, voire au ramasse-miettes),
        # pour que le fournisseur la voie finie avant la prochaine lecture
        for sk in [getattr(self, "_sock", None)] + list(getattr(self, "_stale", [])):
            if sk is None:
                continue
            try:
                sk.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sk.close()
            except OSError:
                pass


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_HEAD(self):
        self._serve(head=True)

    def do_GET(self):
        self._serve(head=False)

    def _ctl(self):
        """Commandes de l'app télé (programme à part depuis le 29/11 : l'interface ne partage plus le processeur)"""
        u = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        if u.path == "/ctl/open":
            body = PROXY.open(q.get("url", ""), q.get("ua", ""), q.get("ext", "mkv"), float(q.get("delay") or 0))
        elif u.path == "/ctl/close":
            PROXY.close()
            body = "ok"
        elif u.path == "/ctl/snapshot":
            body = json.dumps(PROXY.snapshot())
        else:
            body = "ok"
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _serve(self, head):
        if self.path.startswith("/ctl/"):
            return self._ctl()
        tok = self.path.split("/")[-1].split(".")[0]
        film = PROXY.films.get(tok)
        if film is None:
            self.send_error(404)
            return
        start = 0
        rng = self.headers.get("Range", "")
        if rng.startswith("bytes="):
            try:
                start = int(rng[6:].split("-")[0] or 0)
            except ValueError:
                start = 0
        # taille du film : connue après la première réponse du serveur
        t0 = time.time()
        while film.total is None and time.time() - t0 < 30 and not film.closed:
            with film.cond:
                if film.waiting is None and not film.reads:
                    film.waiting = start
                    film.cond.notify_all()
                film.cond.wait(0.5)
        total = film.total
        if total is not None and start >= total:
            self.send_response(416)
            self.send_header("Content-Range", "bytes */%d" % total)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(206 if (rng or start) else 200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", "application/octet-stream")
        if total is not None:
            self.send_header("Content-Length", str(total - start))
            if rng or start:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, total - 1, total))
        self.end_headers()
        if head:
            return
        pos = start
        try:
            while total is None or pos < total:
                data = film.read(pos, 256 << 10)
                if not data:
                    break
                self.wfile.write(data)
                pos += len(data)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            return


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class VodProxy:
    def __init__(self):
        self.films = {}
        self.current = None
        self.log = print
        self._srv = None

    def start(self, log=print):
        self.log = log
        if self._srv is None:
            self._srv = _Server(("127.0.0.1", PORT), _Handler)
            threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def open(self, url, ua, ext="mkv", delay=0.0):
        """Adresse locale à donner à mpv ; la lecture précédente est fermée (une seule connexion au serveur)"""
        self.close()
        f = Film(url, ua, self.log, delay)
        self.films[f.token] = f
        self.current = f
        return "http://127.0.0.1:%d/v/%s.%s" % (PORT, f.token, ext or "mkv")

    def close(self):
        for t, f in list(self.films.items()):
            f.close()
            del self.films[t]
        self.current = None

    def snapshot(self):
        return self.current.snapshot() if self.current else None


PROXY = VodProxy()


class ProxyClient:
    """Côté app télé : l'intermédiaire tourne dans son propre programme (python3 vodproxy.py), lancé à la première
    demande et relancé s'il s'arrête ; mêmes appels que PROXY (start, open, close, snapshot)."""
    def __init__(self):
        self.proc = None
        self.log = print
        self.lock = threading.Lock()

    def _get(self, path, timeout):
        return urllib.request.urlopen("http://127.0.0.1:%d%s" % (PORT, path), timeout=timeout).read().decode()

    def _alive(self):
        try:
            return self._get("/ctl/ping", 1) == "ok"
        except Exception:
            return False

    def start(self, log=print):
        self.log = log
        with self.lock:
            if self._alive():
                return
            self.proc = subprocess.Popen([sys.executable, os.path.abspath(__file__), str(os.getpid())],
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
            threading.Thread(target=self._forward, args=(self.proc,), daemon=True).start()
            for _ in range(50):
                if self._alive():
                    return
                time.sleep(0.1)

    def _forward(self, proc):
        for line in proc.stdout:
            self.log(line.rstrip())

    def open(self, url, ua, ext="mkv", delay=0.0):
        self.start(self.log)
        q = urllib.parse.urlencode({"url": url, "ua": ua, "ext": ext or "mkv", "delay": delay})
        return self._get("/ctl/open?" + q, 10)

    def close(self):
        if self.proc is None and not self._alive():
            return
        try:
            self._get("/ctl/close", 2)
        except Exception:
            pass

    def snapshot(self):
        try:
            return json.loads(self._get("/ctl/snapshot", 1))
        except Exception:
            return None


CLIENT = ProxyClient()


if __name__ == "__main__":
    # Programme à part : s'arrête avec l'app télé qui l'a lancé
    parent = int(sys.argv[1]) if len(sys.argv) > 1 else None
    PROXY.start(log=lambda *a: print(*a, flush=True))
    while True:
        time.sleep(2)
        if parent and os.getppid() != parent:
            os._exit(0)
