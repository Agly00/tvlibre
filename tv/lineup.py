"""Grille TV Libre (même règles que l'app iPhone, fichier lineup.json commun).

Ordre : TNT, autres chaînes françaises par thème, Suisse romande, Royaume-Uni, États-Unis.
Chaînes de la grille : le flux qui marche d'abord (mémorisé par l'app), sinon Xtream puis Netplus (guide et replay restent sur Xtream).
"""
import json
import os
import re
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
DEF = json.load(open(os.path.join(HERE, "lineup.json"), encoding="utf-8"))
QUALITY = {"hd", "fhd", "uhd", "sd", "4k", "hevc", "h265", "h264", "raw", "backup", "vip", "low", "multi",
           "1080p", "720p", "576p", "50fps", "60fps", "hdr", "plus", "full", "ʜᴅ"}
PREFIX = re.compile(r"^\s*[|\[(]?\s*(FR|FRA|CH|SUI|UK|GB|US|USA|EN|BE|CA|RE|AR|DE|IT|ES)\s*[|\])\:\-]\s*", re.I)
REU = re.compile(r"^\s*(C\+\s*)?R[ÉE]U(NION)?\s*[|:\-]\s*", re.I)
# Bouquet Canal+ Caraïbes (« C+ CAR| TF1 ») : préfixe retiré, pour que ses chaînes rejoignent les chaînes standard
# (08/12 : TF1, M6, BFM TV… en double dans « Autres chaînes françaises ») ; ses flux passent en secours
CAR = re.compile(r"^\s*(C\+\s*)?(CAR|CARA[IÏ]BES|ANTILLES)\s*[|:\-]\s*", re.I)
GLUED = re.compile(r"(?<=[A-Za-z])\+\d{1,2}(?=$|[\s)\]|_])")
PREFIX2 = re.compile(r"^[\W_]*(FR|FRA|CH|SUI|UK|GB|US|USA|EN|BE|CA|RE)[\W_]+", re.I)
CODES = {"fr", "fra", "ch", "sui", "uk", "gb", "us", "usa", "en", "be", "ca", "re"}
SHIFTED = re.compile(r"(^|[\s(\[|_])(h\s?)?[+\-−–]\s?\d{1,2}\s?(h|hr|hrs|heures?)?(?=$|[\s)\]|_])", re.I)


def fold(s):
    s = unicodedata.normalize("NFKC", s)          # ᴴᴰ, ᶠᴴᴰ, 𝐓𝐅𝟏… ramenés aux lettres ordinaires
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn").lower()


def clean(raw):
    s, n = PREFIX.subn("", raw.strip(), count=1)
    if not n:
        m = PREFIX2.match(s)
        if m and any(not (ch.isspace() or ch.isalpha()) for ch in m.group(0)):
            s = s[m.end():]       # « FR ➾ TF1 », « FR★ TF1 », « [FR] TF1 »
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]", "", s).strip()
    return s or raw


def shifted(raw):
    """Chaîne décalée (« TF1 -2 », « M6 +1 ») : doublon du direct, le replay fait mieux"""
    s = unicodedata.normalize("NFKC", raw)
    return bool(SHIFTED.search(s) or GLUED.search(s))


def strip_reunion(s):
    """« C+ RÉU| TF1 HD » → « TF1 HD », « C+ CAR| TF1 » → « TF1 » : versions d'outre-mer, en secours de la chaîne"""
    for rx in (REU, CAR):
        m = rx.match(s)
        if m and s[m.end():].strip():
            return s[m.end():]
    return s


def is_caribbean(c):
    return CAR.match(unicodedata.normalize("NFKC", c["name"])) is not None


def key(raw):
    tokens = [t for t in re.split(r"[^0-9a-z+ʜᴅ]+", fold(clean(strip_reunion(unicodedata.normalize("NFKC", raw))))) if t]
    if len(tokens) > 1 and tokens[0] in CODES:
        tokens.pop(0)
    # « F » en fin de nom = version française chez Netplus (« arte F HD », « euronews F HD ») : retiré pour rejoindre
    # la chaîne ; « D » (version allemande) est gardé, la chaîne reste donc à part (10/12)
    while len(tokens) > 1 and (tokens[-1] in QUALITY or tokens[-1] in CODES or tokens[-1] == "f"):
        tokens.pop()
    return "".join(tokens).replace("+", "plus")


def display(raw):
    """Nom affiché : sans préfixe de pays ni HD/FHD/4K à la fin"""
    words = clean(strip_reunion(unicodedata.normalize("NFKC", raw))).split()
    while len(words) > 1 and fold(words[-1]).strip("+") in QUALITY:
        words.pop()
    return " ".join(words)


def text(raw):
    return " " + " ".join(fold(clean(raw)).split()) + " "


def matches(k, keys):
    return any(k.startswith(x[:-1]) if x.endswith("*") else k == x for x in keys)


SWISS_NAMES = re.compile(r"(^|[^A-Z])(RTS ?(UN|DEUX|1|2|INFO|SPORT)|RSI ?(LA ?)?[12]|SRF ?(1|2|INFO|ZWEI)|LEMAN ?BLEU|LA ?TELE|"
                         r"CANAL ?9|CANAL ?ALPHA|CARAC ?TV|TVM ?3|ROUGE ?TV|TELEBIELINGUE|TELE ?TICINO|TELEZ(U|UE)RI|"
                         r"TELEBASEL|TELEBARN|TELE ?TOP)([^A-Z]|$)")
CODE_COUNTRY = {"FR": "fr", "FRA": "fr", "CH": "ch", "CHE": "ch", "SUI": "ch", "SUISSE": "ch", "US": "us", "USA": "us",
                "UK": "uk", "GB": "uk", "EN": "uk", "ENG": "uk"}


def _up(s):
    s = unicodedata.normalize("NFKC", s or "")
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn").upper()


def _detect(s):
    u = _up(s)
    m = re.match(r"^[^A-Z0-9]*[A-Z]{2,3}(?![A-Z0-9])", u)
    if m:
        c = CODE_COUNTRY.get("".join(ch for ch in m.group(0) if ch.isalpha()))
        if c:
            return c
    for pat, c in ((r"(^|[^A-Z])TNT([^A-Z]|$)", "fr"), (r"(^|[^A-Z])(FRANCE|FRENCH|FRANCAIS|FRANCAISE)([^A-Z]|$)", "fr"),
                   (r"(^|[^A-Z])(SUISSE|SWISS|SCHWEIZ|SWITZERLAND)([^A-Z]|$)", "ch"),
                   (r"(^|[^A-Z])(USA|UNITED STATES|AMERICA|AMERICAN)([^A-Z]|$)", "us"),
                   (r"(^|[^A-Z])(UK|UNITED KINGDOM|BRITISH|ENGLAND)([^A-Z]|$)", "uk")):
        if re.search(pat, u):
            return c
    return None


def country_of(category, name):
    """Pays, règle identique au téléphone (Xtream.swift countryFor) : chaînes suisses connues par leur nom,
    puis code en tête de la catégorie ou du nom (« FR | », « [FR] », « FR★ »), puis mots (TNT, FRANCE, SUISSE…)"""
    if SWISS_NAMES.search(_up(name)):
        return "ch"
    return _detect(category) or _detect(name) or "other"


def is_event(c):
    """Emplacements d'événements (« Next | 2026-11-07 | … », « - EVENT 12 - », « FFF TV 3 PPV ») : masqués"""
    n = unicodedata.normalize("NFKC", c["name"])
    return (n.count("|") >= 2 or re.search(r"^\W*(next|live)\s*\||^\W*event\s*\d|^\W*no event|\bppv\b", n, re.I) is not None
            or re.search(r"EVENT|EVENEMENT|EVENMENT|ÉVÉNEMENT|PPV|EQUIPE LIVE", c.get("group", ""), re.I) is not None)


def is_reunion(c):
    """Réunion (catégorie ou nom) : seulement en secours des chaînes gardées"""
    t = fold(c.get("group", "") + " " + c["name"])
    g = fold(c.get("group", ""))
    return "reunion" in t or re.search(r"(^|[^0-9])974([^0-9]|$)", t) is not None or re.match(r"^[^a-z0-9]*re([^a-z0-9]|$)", g) is not None


STANDARD_KEYS = {x.rstrip("*") for b in DEF["main"] + DEF["after_themes"] for e in b["channels"] for x in e["keys"]}


def build(channels, excluded=(), moved=None, merged=None, car_ok=None):
    """channels : dicts {name, country, xtream (bool), ...} → [(id, titre, [chaîne de la grille avec 'streams'])]
    excluded : chaînes (« tnt/TF1 », « theme/<clé> ») et sections (« section/<id> ») retirées, communes avec l'iPhone"""
    excluded = set(excluded)
    blocks = DEF["main"] + DEF["after_themes"]
    slots, themed, order = {}, {}, {}
    # versions Réunion en dernier : seulement en secours, après les flux de métropole
    # Canal+ Caraïbes : fusionné avec la chaîne standard seulement si le test de synchronisation (même image au même
    # moment que la métropole, mesuré par le son) l'a prouvé pour cette chaîne ; sinon gardé à part (08/12)
    car_ok = set(car_ok or ())
    rank = lambda c: 2 if is_reunion(c) else (1 if is_caribbean(c) else 0)
    for c in sorted(channels, key=rank):
        if shifted(c["name"]):
            continue
        # (08/12 : is_event ici écartait aussi « FR| TF1 | FHD » — deux barres — et toutes les versions de qualité :
        #  2 flux par chaîne au lieu de 8. Seuls les emplacements vides d'événements sont écartés avant le regroupement.)
        if re.search(r"^\W*(no event|event\s*\d)", unicodedata.normalize("NFKC", c["name"]), re.I):
            continue
        k, cc = key(c["name"]), c.get("country", "other")
        # Versions Réunion et Caraïbes écartées des chaînes standard (10/12 : « cela n'apporte rien », décalées ou
        # avec une autre programmation) ; les chaînes propres aux Caraïbes (Guadeloupe 1ère…) restent, à part
        if is_reunion(c) or REU.match(unicodedata.normalize("NFKC", c["name"])) or (is_caribbean(c) and k in STANDARD_KEYS):
            continue
        placed = False
        for b in ([] if is_caribbean(c) else blocks):
            if cc not in b["countries"]:
                continue
            for i, e in enumerate(b["channels"]):
                if matches(k, e["keys"]):
                    slot = slots.setdefault(b["id"], {}).setdefault(i, {"name": e["name"], "logo": "", "logos": [], "streams": [],
                                                                        "section": b["title"], "gid": "%s/%s" % (b["id"], e["name"])})
                    slot["streams"].append(c)
                    slot["logo"] = slot["logo"] or c.get("logo", "")
                    if c.get("logo") and c["logo"] not in slot["logos"]:
                        slot["logos"].append(c["logo"])        # toutes les sources : repli si un site de logos est en panne
                    placed = True
                    break
            if placed:
                break
        if placed or cc not in DEF["themes"]["countries"] or not c.get("xtream") or is_reunion(c) or is_event(c):
            continue
        t = text(c["name"])
        for g in DEF["themes"]["groups"]:
            if any(m == "" or m in t for m in g["match"]):
                d = themed.setdefault(g["title"], {})
                car = is_caribbean(c)
                dk = ("car:" + k) if car else k             # (version Caraïbes non vérifiée : chaîne à part)
                if dk not in d:
                    d[dk] = {"name": display(c["name"]) + (" (Caraïbes)" if car and k in STANDARD_KEYS else ""),
                             "logo": c.get("logo", ""), "streams": [], "section": g["title"], "gid": "theme/" + dk}
                    order.setdefault(g["title"], []).append(dk)
                d[dk]["streams"].append(c)
                break

    def ordered(ch):
        # Plus de priorité à Netplus (07/12 : « cela n'apporte rien ») : Xtream d'abord, Netplus en secours ; l'app
        # met ensuite en tête le flux qui a marché la dernière fois pour cette chaîne
        # (versions d'outre-mer, Caraïbes puis Réunion, en tout dernier secours)
        # (10/12 : Arte démarrait sur une version allemande, rangée au même niveau que la française : les flux
        #  français passent maintenant devant ceux d'autres pays, Suisse, Belgique, Allemagne…)
        def french(s):
            return s.get("country") == "fr" or bool(re.match(r"^\W*(FR|FRA)\W", s.get("name", ""), re.I))
        ch["streams"].sort(key=lambda s: (2 if is_reunion(s) else 1 if is_caribbean(s) else 0,
                                          0 if french(s) else 1, 0 if s.get("xtream") else 1))
        return ch

    out = []

    def add(sid, title, lst):
        lst = [ordered(c) for c in lst if c["gid"] not in excluded]
        if lst and "section/" + sid not in excluded:
            out.append((sid, title, lst))

    for b in DEF["main"]:
        add(b["id"], b["title"], [slots[b["id"]][i] for i in range(len(b["channels"])) if i in slots.get(b["id"], {})])
    for g in DEF["themes"]["groups"]:
        add("theme/" + g["title"], g["title"],
            sorted((themed[g["title"]][k] for k in order.get(g["title"], [])), key=lambda c: fold(c["name"])))
    for b in DEF["after_themes"]:
        add(b["id"], b["title"], [slots[b["id"]][i] for i in range(len(b["channels"])) if i in slots.get(b["id"], {})])
    return overrides(out, moved or {}, merged or {})


def overrides(secs, moved, merged):
    """Choix faits sur l'iPhone : chaîne en secours d'une autre, ou rangée dans une autre section"""
    secs = [[sid, title, list(lst)] for sid, title, lst in secs]

    def find(k):
        for si, s in enumerate(secs):
            for ci, c in enumerate(s[2]):
                if c["gid"] == k:
                    return si, ci
        return None
    for src, dst in merged.items():
        a, b = find(src), find(dst)
        if a and b and src != dst:
            c = secs[a[0]][2][a[1]]
            secs[b[0]][2][b[1]]["streams"] += c["streams"]
            del secs[a[0]][2][a[1]]
    titles = {b["id"]: b["title"] for b in DEF["main"] + DEF["after_themes"]}
    titles.update({"theme/" + g["title"]: g["title"] for g in DEF["themes"]["groups"]})
    for k, target in moved.items():
        a = find(k)
        if not a:
            continue
        ti = next((i for i, s in enumerate(secs) if s[0] == target), None)
        if ti is None and target in titles:
            secs.append([target, titles[target], []])
            ti = len(secs) - 1
        if ti is not None and ti != a[0]:
            secs[ti][2].append(secs[a[0]][2].pop(a[1]))
    return [(sid, title, lst) for sid, title, lst in secs if lst]
