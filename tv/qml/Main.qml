import QtQuick
import QtQuick.Window

// TV Libre sur la télé : même organisation que l'app iPhone (Direct, Films, Séries, Enregistrés),
// pensée pour la télécommande (flèches, OK, retour). Dessinée en 1920×1080, mise à l'échelle de l'écran.
Window {
    id: win
    visible: true
    width: offscreenUi ? 1280 : 1920; height: offscreenUi ? 720 : 1080   // (sur le Pi : dessinée directement en 720p, taille de l'écran ; 2,25 fois moins de points à calculer à chaque image)
    visibility: (demoMode || offscreenUi) ? Window.Windowed : Window.FullScreen
    // (vidéo à part sous l'interface : fond transparent, sinon il la cacherait)
    color: offscreenUi ? "#010001" : (externalVideo ? "transparent" : "black")   // (#010001 : clé rendue transparente avant mpv)
    // Vidéo à part : pendant la lecture sans rien à montrer par-dessus, l'interface se retire (cage affiche la
    // vidéo seule, sans recomposition ; flashs noirs et saccades vus avec l'interface transparente au-dessus)
    readonly property bool overlayNeeded: mode === "menu" || tracksOpen || bannerVisible || browsing || player.netAlert !== "" || player.paused || remote.updateReady
                                          || noticeText !== "" || remote.standby || !player.playing
                                          || volBox.opacity > 0 || toast !== "" || vodBusy || browsing
    // (les coupures en série du 29/11 venaient de l'affichage direct, désactivé depuis dans run.sh)
    // (retrait de l'interface désactivé : coupures irrégulières, deux fois le 29/11, même sans affichage direct)
    title: "TV Libre"

    readonly property color bg: "#0e0e11"
    readonly property color panel: "#1a1a1f"
    readonly property color line: "#2a2a31"
    readonly property color fg: "#f4f4f6"
    readonly property color dim: "#9a9aa3"
    readonly property color accent: "#ff453a"

    // ---------------------------------------------------------------- état
    property string mode: "menu"            // menu | live | vod
    onModeChanged: if (mode === "menu") remote.backToMenus()
    property int page: 0                    // 0 Direct, 1 Films, 2 Séries, 3 Enregistrés
    property string area: "rail"            // rail | groups | grid | rows | episodes
    property int groupIndex: 0
    property int gridIndex: 0
    property int rowIndex: 0
    property var colIndex: ({})
    property var groupChannels: catalog.channels(groupIndex)
    property var liveList: []
    property int liveIndex: 0
    property bool bannerVisible: true
    // Film, épisode, replay : image arrêtée sans pause demandée → état réel à l'écran (calculé par l'app)
    readonly property bool vodBusy: (mode === "vod" || mode === "live") && !!player.vodState.show && !remote.standby
    property int spinStep: 0
    Timer { interval: 250; repeat: true; running: vodBusy; onTriggered: spinStep = (spinStep + 1) % 8 }
    // Fiche film : synopsis, Lire / Télécharger
    property var detailItem: null
    property var detailInfo: ({})
    property int detailBtn: 0
    property string noticeText: ""
    function openMovie(it) { console.log("fiche film : " + it.name + " (" + it.id + ")")
                             detailVersions = catalog.versionsOf("movie", String(it.id)); subPref = "no"; subsTouched = false
                             sheetFocus = ""
                             showMovie(it); detailBtn = 0; area = "detail" }
    function showMovie(it) { detailItem = it; detailInfo = ({}); catalog.requestInfo(it.id)
                             detailResume = catalog.resumeOf("movie", String(it.id)) }
    // Versions du même titre (VF, VOSTFR, VO…) et sous-titres, sur la fiche (16/12). Préférence : la version de
    // l'affiche ouverte, sans sous-titres (une VO passe en sous-titres français tant qu'on n'y a pas touché).
    property var detailVersions: []
    property var seriesVersions: []
    property string subPref: "no"
    property bool subsTouched: false
    property string sheetFocus: ""            // "" (boutons ou épisodes), "subs", "version"
    property var pendingEp: null              // (changement de version de série : même saison, même épisode)
    function versionIndex(list, it) {
        for (var i = 0; i < list.length; i++) if (it && String(list[i].id) === String(it.id)) return i
        return 0
    }
    function verLabel(list, it) { return list.length ? list[versionIndex(list, it)].vlabel : "" }
    function subLabel() { return subPref === "fr" ? "Français" : "Aucun" }
    function sheetUp() {
        var vs = area === "detail" ? detailVersions : seriesVersions
        if (sheetFocus === "") sheetFocus = "subs"
        else if (sheetFocus === "subs" && vs.length > 1) sheetFocus = "version"
    }
    function sheetDown() { sheetFocus = sheetFocus === "version" ? "subs" : "" }
    function setSubs(v) { subPref = v; subsTouched = true }
    function pickVersion(i) {
        var vs = area === "detail" ? detailVersions : seriesVersions
        var v = vs[i]
        if (!v) return
        if (!subsTouched) subPref = v.lang === "VO" ? "fr" : "no"
        if (area === "detail") { if (String(v.id) !== String(detailItem.id)) showMovie(v) }
        else if (openSeries && String(v.id) !== String(openSeries.id)) {
            var cur = seriesEpisodes[epIndex]
            pendingEp = cur ? {season: cur.season, episode: cur.episode} : null
            openSeriesSheet(v, true)
        }
    }
    function sheetSide(d) {
        if (sheetFocus === "subs") setSubs(subPref === "fr" ? "no" : "fr")
        else if (sheetFocus === "version") {
            var vs = area === "detail" ? detailVersions : seriesVersions
            var cur = area === "detail" ? detailItem : openSeries
            pickVersion((versionIndex(vs, cur) + d + vs.length) % vs.length)
        }
    }
    function withSubs(it) { return Object.assign({}, it, {_subs: subPref}) }
    // Film déjà commencé : « Reprendre à … », « Depuis le début » (08/12). Retirer d'« En cours » : appui long sur
    // l'affiche dans la rangée (09/12), plus sur la fiche.
    property var detailResume: ({})
    property var detailButtons: detailResume.pos
        ? [{k: "resume", t: "▶  Reprendre à " + detailResume.label}, {k: "start", t: "↺  Depuis le début"},
           {k: "dl", t: "⬇  Télécharger"}]
        : [{k: "play", t: "▶  Lire"}, {k: "dl", t: "⬇  Télécharger"}]
    // (position relue au retour sur la fiche, une fois la lecture arrêtée et notée)
    Timer { id: resumeRefresh; interval: 1500; onTriggered: if (detailItem && area === "detail") detailResume = catalog.resumeOf("movie", String(detailItem.id)) }
    onAreaChanged: if (area === "detail" && detailItem) resumeRefresh.restart()
    property bool seriesForgetFocus: false
    // Appui long (pavé du téléphone) sur une affiche d'« En cours » : fenêtre Retirer / Annuler sur l'affiche
    property var holdItem: null
    property int holdBtn: 0
    // La rangée « En cours » change à l'arrêt d'une lecture : la sélection reste sur la même affiche (09/12 : elle
    // restait à la même place, l'affiche arrivée en tête se retrouvait sous le curseur)
    property var rowsPrev: []
    property int rowsPrevPage: -1
    onRowsChanged: {
        if (rowsPrevPage === page && rowsPrev.length) {
            var o = {}, ri = rowIndex, prevAt = {}
            var curTitle = rowsPrev[rowIndex] ? rowsPrev[rowIndex].title : ""
            for (var q = 0; q < rowsPrev.length; q++) prevAt[rowsPrev[q].title] = q
            for (var i = 0; i < rows.length; i++) {
                var t = rows[i].title, j = prevAt.hasOwnProperty(t) ? prevAt[t] : -1
                if (j < 0) { o[i] = 0; continue }
                if (t === curTitle) ri = i
                var c = col(j)
                if (t !== "En cours") { o[i] = c; continue }      // (seule « En cours » change de contenu)
                var old = rowsPrev[j].items[c], items = rows[i].items, idx = -1
                if (old) for (var x = 0; x < items.length; x++)
                    if (String(items[x].id) === String(old.id) && items[x].kind === old.kind) { idx = x; break }
                o[i] = idx >= 0 ? idx : Math.max(0, Math.min(c, items.length - 1))
            }
            // « En cours » qui apparaît alors qu'on était tout en haut : on reste tout en haut (sur elle)
            if (rowIndex === 0 && !prevAt.hasOwnProperty("En cours") && rows.length && rows[0].title === "En cours") ri = 0
            colIndex = o
            rowIndex = Math.max(0, Math.min(ri, rows.length - 1))
        }
        rowsPrev = rows; rowsPrevPage = page
    }
    property var openSeries: null
    property string returnArea: ""          // fiche d'où la lecture a été lancée (« detail », « episodes »)
    // Images (logos, affiches) qui n'ont pas pu se charger (VPN encore en connexion au démarrage…) : redemandées
    // toutes les 30 s ; le suffixe « #rN » change l'adresse vue par le cache sans changer la requête
    property int imgEpoch: 0
    property bool imgFailed: false
    function imgUrl(u) { return u ? (imgEpoch ? u + "#r" + imgEpoch : u) : "" }
    Timer { interval: 30000; repeat: true; running: true; onTriggered: if (imgFailed) { imgFailed = false; imgEpoch++ } }
    // Catégorie entière (« Tout (N) ») : ouverte depuis le nom de la rangée
    property var allList: []
    property string allTitle: ""
    property int allIndex: 0
    readonly property int allCols: 7
    property string backArea: "rows"         // où revenir en quittant une fiche (rangée ou catégorie entière)
    function openAll(r) {
        allList = r.key ? catalog.allItems(r.key) : r.items; allTitle = r.title + "  ·  " + allList.length
        allIndex = 0; area = "all"
    }
    function openItem(it) {
        if (!it) return
        if (it.kind === "series") { openSeriesSheet(it) }
        else if (it.kind === "live") { player.play(it); mode = "live"; showBanner() }
        else if (it.kind === "movie") openMovie(it)
        else { player.play(it); mode = "vod"; showBanner() }
    }
    property var seriesEpisodes: []
    property var seriesInfo: ({})
    property var seriesResumeEp: ({})
    // Fiche série (comme le téléphone) : affiche, synopsis, épisode à reprendre, épisodes avec leur résumé
    // La fiche s'ouvre tout de suite ; les épisodes arrivent du fournisseur sans bloquer la télécommande
    property bool seriesLoading: false
    property string seriesError: ""
    function openSeriesSheet(it, keep) {
        if (!keep) { seriesVersions = catalog.versionsOf("series", String(it.id)); subPref = "no"; subsTouched = false
                     sheetFocus = ""; pendingEp = null }
        openSeries = it
        seriesForgetFocus = false
        seriesEpisodes = []
        seriesInfo = catalog.seriesMeta(it.id)
        seriesResumeEp = ({})
        seriesLoading = true; seriesError = ""
        epIndex = 0
        area = "episodes"
        catalog.requestEpisodes(String(it.id))
    }
    function episodesArrived(id, list, err) {
        if (!openSeries || String(openSeries.id) !== String(id)) return
        seriesLoading = false; seriesError = err
        seriesEpisodes = list
        seriesInfo = catalog.seriesMeta(id)
        seriesResumeEp = catalog.seriesResume(id)
        epIndex = 0
        if (pendingEp) {
            for (var j = 0; j < seriesEpisodes.length; j++)
                if (seriesEpisodes[j].season === pendingEp.season && seriesEpisodes[j].episode === pendingEp.episode) { epIndex = j; break }
            pendingEp = null
        } else if (seriesResumeEp.id)
            for (var i = 0; i < seriesEpisodes.length; i++) if (seriesEpisodes[i].id === seriesResumeEp.id) { epIndex = i; break }
    }
    property int epIndex: 0
    // Saisons (16/12, comme le téléphone) : sélecteur ◀ ▶ au-dessus de la liste, qui ne montre que la saison choisie
    readonly property var seasonList: {
        var out = []
        for (var i = 0; i < seriesEpisodes.length; i++) {
            var sn = String(seriesEpisodes[i].season || "1")
            if (out.indexOf(sn) < 0) out.push(sn)
        }
        return out
    }
    readonly property string curSeason: seriesEpisodes[epIndex] ? String(seriesEpisodes[epIndex].season || "1") : (seasonList[0] || "1")
    readonly property var seasonEps: {
        var out = []
        for (var i = 0; i < seriesEpisodes.length; i++)
            if (String(seriesEpisodes[i].season || "1") === curSeason) out.push({ep: seriesEpisodes[i], gi: i})
        return out
    }
    function seasonPos() { for (var i = 0; i < seasonEps.length; i++) if (seasonEps[i].gi === epIndex) return i; return 0 }
    function goSeason(d) {
        var si = seasonList.indexOf(curSeason) + d
        if (si < 0 || si >= seasonList.length) return false
        var sn = seasonList[si], first = -1
        for (var i = 0; i < seriesEpisodes.length; i++) {
            if (String(seriesEpisodes[i].season || "1") !== sn) continue
            if (first < 0) first = i
            if (seriesResumeEp.id && seriesEpisodes[i].id === seriesResumeEp.id) { first = i; break }
        }
        if (first >= 0) epIndex = first
        return first >= 0
    }
    function epTitle(e) {
        var t = String(e.name || e.title || "").replace(/^.*?S\d+\s*E\d+\s*[-–:·]?\s*/i, "").trim()
        return t.length ? t : "Épisode " + (e.episode || "")
    }
    property int epgTick: 0

    readonly property int gridCols: 4
    readonly property var pages: ["Direct", "Films", "Séries", "Enregistrés", "Programme TV", "Rechercher"]
    // Programme TV : ligne (chaîne), curseur (heure visée), début de la fenêtre affichée
    property int guideRow: 0
    property real guideCursor: Date.now() / 1000
    property real guideT0: Math.floor(Date.now() / 1800000) * 1800 - 1800
    readonly property real guideSpan: 3 * 3600
    property int guideTick: 0
    property string toast: ""
    readonly property bool searchActive: page === 5
    // rangées du catalogue lues une fois par chargement ; « En cours » ajoutée devant (seule recalculée au retrait)
    // (listes demandées par catalog.listOf, une seule conversion ; une propriété Python serait reconvertie à chaque case)
    property var movieBase: catalog.listOf("movies")
    property var seriesBase: catalog.listOf("series")
    property var searchBase: catalog.listOf("search")
    property var flatChannels: catalog.listOf("flat")
    property var groupList: catalog.listOf("groups")
    property int progTick: 0
    readonly property var movieCont: { progTick; return catalog.listOf("movieCont") }
    readonly property var seriesCont: { progTick; return catalog.listOf("seriesCont") }
    readonly property var contRows: page === 1 ? movieCont : page === 2 ? seriesCont : []
    readonly property var baseRows: page === 5 ? searchBase : page === 1 ? movieBase : page === 2 ? seriesBase : []
    // temps d'affichage d'une section (boîte noire : vérifie la lenteur au changement Direct / Films / Séries)
    property real tPage: 0
    onPageChanged: { tPage = Date.now(); Qt.callLater(function() { var d = Date.now() - tPage; if (d > 300) console.log("section " + pages[page] + " affichée en " + d + " ms") }) }
    readonly property var rows: contRows.concat(baseRows)       // (navigation : « En cours » puis le catalogue)

    Connections {
        target: catalog
        function onInfoReady(id, info) { if (detailItem && String(detailItem.id) === String(id)) detailInfo = info }
        function onEpisodesReady(id, list, err) { episodesArrived(id, list, err) }
        function onNotice(t) { noticeText = t; noticeTimer.restart() }
        function onChanged() {
            groupList = catalog.listOf("groups"); flatChannels = catalog.listOf("flat"); searchBase = catalog.listOf("search")
            groupChannels = catalog.channels(groupIndex)
        }
        function onVodChanged() { movieBase = catalog.listOf("movies"); seriesBase = catalog.listOf("series") }
        function onProgressChanged() { progTick++ }
        function onEpgReady(sid) { epgTick++ }
        function onGuideReady(sid) { guideTick++ }
    }
    Connections {
        target: remote
        function onKey(k) { handle(k) }
        // « Regarder sur la télé » depuis l'iPhone
        function onPlayRequest(q) {
            if (q.kind === "live") {
                var all = flatChannels
                for (var i = 0; i < all.length; i++)
                    for (var j = 0; j < all[i].streams.length; j++)
                        if (all[i].streams[j].id === q.stream) { playLive(all, i); return }
                player.play({ kind: "live", id: q.stream, name: q.name || "" }); mode = "live"; showBanner()
            } else if (q.kind === "airplay") {
                // vidéo envoyée en AirPlay : remplace ce qui joue, retour au menu à la fin
                returnArea = ""; tracksOpen = false
                player.play({ kind: "airplay", id: q.id, url: q.url, name: q.name, host: q.host, _start: q.start > 0 ? q.start + 3 : 0,
                              _aid: q.aid, _sid: q.sid, _sub: q.sub || "" })
                mode = "vod"; showBanner()
            } else {
                player.play({ kind: q.kind, id: q.id, ext: q.ext, name: q.name || "" }); mode = "vod"; showBanner()
            }
        }
        function onStopRequest() { player.stop(); mode = "menu" }
        // Recherche tapée sur le téléphone : résultats (chaînes, films, séries) à la place des rangées
        function onMireRequest() { player.playTest(); mode = "vod"; showBanner() }
        function onSearchRequest(q) {
            catalog.search(q)
            // recherche effacée : rien d'autre ne change (avant, elle arrêtait le film en cours, 07/12)
            if (q.length === 0) { if (mode === "menu" && page === 5) { rowIndex = 0; area = "rail" } return }
            if (player.playing && player.item.kind !== "live") player.stop()
            detailItem = null; openSeries = null; returnArea = ""
            mode = "menu"; page = 5; rowIndex = 0; area = (searchBase.length && searchBase[0].items.length) ? "rows" : "rail"
        }
    }

    // Reprendre l'émission en cours à son début (replay du serveur)
    function startOver(ch) {
        if (!ch || !(ch.archive > 0)) { showToast("Pas de replay sur cette chaîne"); return false }
        var l = catalog.guide(ch.id), now = Date.now() / 1000
        for (var i = 0; i < l.length; i++) if (l[i].start <= now && l[i].stop > now) {
            player.playReplay(ch, l[i].start, l[i].stop, l[i].title); mode = "vod"; showBanner(); return true
        }
        showToast("Programme en cours de chargement, réessaie dans un instant")
        return false
    }

    onGroupIndexChanged: { groupChannels = catalog.channels(groupIndex); gridIndex = 0 }

    function col(r) { return colIndex[r] || 0 }
    function setCol(r, c) { var o = Object.assign({}, colIndex); o[r] = c; colIndex = o }
    function epg(id) { epgTick; return catalog.epg(id) }
    // programmes relus chaque minute (fin d'émission, progression)
    Timer { interval: 60000; repeat: true; running: true; onTriggered: epgTick++ }

    // ---------------------------------------------------------------- télécommande
    Item {
        id: keys
        focus: true
        Keys.onPressed: function(e) {
            var map = {}
            map[Qt.Key_Up] = "up"; map[Qt.Key_Down] = "down"; map[Qt.Key_Left] = "left"; map[Qt.Key_Right] = "right"
            map[Qt.Key_Return] = "ok"; map[Qt.Key_Enter] = "ok"; map[Qt.Key_Select] = "ok"; map[Qt.Key_Space] = "play"
            map[Qt.Key_Escape] = "back"; map[Qt.Key_Back] = "back"; map[Qt.Key_Backspace] = "back"; map[Qt.Key_Exit] = "back"
            map[Qt.Key_MediaPlay] = "play"; map[Qt.Key_MediaPause] = "play"; map[Qt.Key_MediaTogglePlayPause] = "play"
            map[Qt.Key_Menu] = "menu"
            if (map[e.key] !== undefined) { handle(map[e.key]); e.accepted = true }
        }
    }

    function handle(k) {
        if (remote.standby) return                    // veille : réveil seulement depuis le téléphone
        if (remote.updateReady) {                     // mise à jour proposée : OK maintenant, Retour plus tard
            if (k === "ok" || k === "play") remote.applyUpdate()
            else if (k === "back" || k === "menu") remote.laterUpdate()
            return
        }
        if (mode === "live") return liveKey(k)
        if (mode === "vod") return vodKey(k)
        menuKey(k)
    }

    // ------------------------------------------------ télécommande adaptative du téléphone
    // Ce que la télé montre, envoyé au téléphone à chaque changement : il affiche les commandes utiles à cet écran
    property var phoneCtx: {
        epgTick
        var c = {mode: mode, page: page, area: area, maj: remote.updateReady, veille: remote.standby}
        if (openSeries && (area === "episodes" || (mode === "vod" && returnArea === "episodes"))) {
            var eps = []
            for (var i = 0; i < seriesEpisodes.length; i++) {
                var e = seriesEpisodes[i]
                eps.push({titre: String(e.title || e.name || ""), saison: String(e.season || ""), ep: String(e.episode || "")})
            }
            c.serie = {nom: openSeries.name || "", episodes: eps, index: epIndex, chargement: seriesLoading}
        }
        if (detailItem && area === "detail") c.fiche = {nom: detailItem.name || ""}
        // versions et sous-titres (fiche, ou lecture en cours) pour les boutons du téléphone
        var vl = [], vi = 0
        if (mode === "vod") {
            var pv = playVersions(), pit = player.item || {}
            for (var q = 0; q < pv.length; q++) {
                vl.push(pv[q].vlabel)
                if (String(pv[q].id) === String(pit.kind === "movie" ? pit.id : pit.series)) vi = q
            }
        } else if (area === "detail" && detailItem) {
            for (var q2 = 0; q2 < detailVersions.length; q2++) vl.push(detailVersions[q2].vlabel)
            vi = versionIndex(detailVersions, detailItem)
        } else if (area === "episodes" && openSeries) {
            for (var q3 = 0; q3 < seriesVersions.length; q3++) vl.push(seriesVersions[q3].vlabel)
            vi = versionIndex(seriesVersions, openSeries)
        }
        if (vl.length > 1 || (mode !== "vod" && (area === "detail" || area === "episodes")))
            c.versions = {liste: vl, index: vi, soustitres: subPref, fiche: mode !== "vod"}
        if (mode === "live" && liveList.length) {
            var ch = liveList[liveIndex] || {}, g = epg(ch.id || "")
            var v = []
            for (var d = -3; d <= 3; d++) {
                var j = (liveIndex + d + liveList.length) % liveList.length
                if (liveList.length < 7 && d !== 0 && Math.abs(d) > Math.floor(liveList.length / 2)) continue
                var cj = liveList[j] || {}
                v.push({index: j, nom: cj.name || "", num: String(cj.num || ""), maintenant: epg(cj.id || "").now || "", actuelle: d === 0})
            }
            c.direct = {nom: ch.name || "", num: String(ch.num || ""), maintenant: g.now || "", ensuite: g.next || "",
                        debut: g.start || "", fin: g.end || "", voisines: v}
        }
        return c
    }
    onPhoneCtxChanged: remote.setContext(phoneCtx)
    Connections {
        target: remote
        function onEpisodeRequest(i) {
            if (!openSeries || i < 0 || i >= seriesEpisodes.length) return
            epIndex = i; returnArea = "episodes"
            if (area !== "episodes") area = "episodes"
            player.play(withSubs(seriesEpisodes[i])); mode = "vod"; showBanner()
        }
        function onVersionRequest(i) {
            if (mode === "vod") { playVersion(i); return }
            if (area === "detail" || area === "episodes") pickVersion(i)
        }
        function onSubsRequest(v) { if (area === "detail" || area === "episodes") setSubs(v) }
        function onZapRequest(i) {
            if (!liveList.length || i < 0 || i >= liveList.length) return
            playLive(liveList, i)
        }
    }

    function playLive(list, i) {
        liveList = list; liveIndex = i
        player.play(list[i]); mode = "live"; showBanner()
    }

    // ------------------------------------------------ parcours des chaînes (08/12)
    // ▲▼ (ou glisser haut/bas sur le pavé du téléphone) : une colonne de chaînes défile à gauche, la chaîne calée sur
    // la case du logo du bandeau montre son programme ; ◀▶ programme précédent / suivant de cette chaîne ; OK passe
    // dessus ; Retour referme. Ordre de la liste : première chaîne en haut, comme l'appli téléphone (09/12).
    // Chaîne +/− (téléphone) : changement direct, sans colonne.
    property bool browsing: false
    property var browseList: []
    property int browseIndex: 0
    property int progOffset: 0          // 0 : émission en cours ; ±n : n-ième avant / après
    Timer { id: browseTimer; interval: 15000; onTriggered: { browsing = false; progOffset = 0 } }
    function browseMove(d) {
        if (!browsing) { browseList = liveList; browseIndex = liveIndex; browsing = true; d = 0 }
        if (!browseList.length) return
        browseIndex = (browseIndex + d + browseList.length) % browseList.length
        progOffset = 0
        browseTimer.restart(); showBanner()
    }
    // Émission n° `off` (0 = en cours) d'une chaîne, d'après la grille complète (passé compris)
    function progAt(ch, off) {
        guideTick
        if (!ch || !ch.id) return { state: "none" }
        var l = catalog.guide(ch.id), now = Date.now() / 1000
        if (!l.length) return { state: "loading" }
        var i = -1
        for (var k = 0; k < l.length; k++) if (l[k].start <= now && l[k].stop > now) { i = k; break }
        if (i < 0) for (k = 0; k < l.length; k++) if (l[k].start > now) { i = k; break }
        if (i < 0) return { state: "none" }
        var j = i + off
        if (j < 0 || j >= l.length) return { state: "none" }
        var p = l[j]
        function hm(t) { var d = new Date(t * 1000); return ("0" + d.getHours()).slice(-2) + ":" + ("0" + d.getMinutes()).slice(-2) }
        var day = new Date(p.start * 1000).toDateString() !== new Date().toDateString()
        return { state: "ok", title: p.title, desc: p.desc || "", start: hm(p.start), end: hm(p.stop),
                 day: day ? new Date(p.start * 1000).toLocaleDateString(Qt.locale("fr_FR"), "ddd d") : "",
                 past: p.stop <= now, archive: p.archive }
    }
    function browseTo(num) {
        if (mode !== "live") return
        var lists = [liveList, flatChannels]
        for (var l = 0; l < lists.length; l++)
            for (var i = 0; i < lists[l].length; i++)
                if (String(lists[l][i].num) === String(num)) {
                    if (!browsing && lists[l] === liveList && i === liveIndex) return   // (chaîne déjà regardée)
                    browseList = lists[l]; browseIndex = i; browsing = true; progOffset = 0
                    browseTimer.restart(); showBanner(); return
                }
    }
    function browseOk() {
        browsing = false; browseTimer.stop(); progOffset = 0
        if (browseList === liveList && browseIndex === liveIndex) return
        playLive(browseList, browseIndex)
    }
    function zapBy(d) {
        browsing = false; progOffset = 0
        if (liveList.length < 2) return
        liveIndex = (liveIndex + d + liveList.length) % liveList.length
        player.play(liveList[liveIndex]); showBanner()
    }
    Connections { target: remote; function onBrowseRequest(n) { browseTo(n) } }

    function liveKey(k) {
        if (tracksOpen) { trackKey(k); return }
        if (k === "hold" && !browsing) { trackIndex = 0; tracksOpen = true; return }   // appui long : flux, son, sous-titres
        if (k === "up" || k === "down") {
            browseMove(k === "down" ? 1 : -1)     // première chaîne en haut : ▼ = suivante
        } else if (k === "chup" || k === "chdown") {
            zapBy(k === "chup" ? 1 : -1)
        } else if ((k === "left" || k === "right") && browsing) {
            progOffset += k === "right" ? 1 : -1
            browseTimer.restart()
        } else if (k === "left" || k === "right") {
            var n = groupList.length
            if (n < 2) return
            groupIndex = (groupIndex + (k === "left" ? -1 : 1) + n) % n
            playLive(catalog.channels(groupIndex), 0)
        } else if (k === "play") {
            startOver(liveList[liveIndex])
        } else if (k === "ok") {
            if (browsing) { browseOk(); return }
            bannerVisible ? bannerTimer.stop() : null
            bannerVisible = !bannerVisible
        } else if (k === "back" && browsing) {
            browsing = false; browseTimer.stop(); progOffset = 0
        } else if (k === "back" || k === "menu") {
            browsing = false
            player.stop(); mode = "menu"; page = 0; area = "grid"      // menus : la chaîne s'arrête net
        }
    }

    // Pistes son / sous-titres (▼ pendant un film ou un épisode), comme le lecteur du téléphone
    property bool tracksOpen: false
    property int trackIndex: 0
    // (09/12) + Flux de la chaîne en direct, avec mode automatique activable ; + Vidéo quand le fichier en a plusieurs
    // Version pendant la lecture (VF ↔ VO…) : l'autre fichier repart à la même minute
    function playVersions() {
        var it = player.item || {}
        if (it.kind === "movie") return catalog.versionsOf("movie", String(it.id))
        if (it.kind === "episode" && it.series) return catalog.versionsOf("series", String(it.series))
        return []
    }
    function playVersion(i) {
        var it = player.item || {}, vs = playVersions(), v = vs[i]
        if (!v) return
        var subs = it._subs || subPref
        if (it.kind === "movie") {
            if (String(v.id) === String(it.id)) return
            if (returnArea === "detail") detailItem = v
            showToast("Version " + v.vlabel + "…")
            player.play(Object.assign({}, v, {_start: player.position, _subs: subs}))
        } else {
            if (String(v.id) === String(it.series)) return
            showToast("Version " + v.vlabel + "…")
            pendingSwitch = {series: v, subs: subs}
            catalog.requestSiblingEpisode(String(v.id), it.season, it.episode, player.position)
        }
    }
    property var pendingSwitch: null
    Connections {
        target: catalog
        function onSiblingEpisodeReady(ep, err) {
            var ps = pendingSwitch; pendingSwitch = null
            if (!ps || mode !== "vod") return
            if (!ep.id) { showToast("Pas cet épisode dans la version " + ps.series.vlabel); return }
            if (returnArea === "episodes") {
                var cur = player.item || {}
                pendingEp = {season: cur.season, episode: cur.episode}
                seriesVersions = catalog.versionsOf("series", String(ps.series.id))
                openSeriesSheet(ps.series, true)
            }
            player.play(Object.assign({}, ep, {_subs: ps.subs}))
        }
    }
    function trackItems() {
        var t = player.tracks, v = [], a = [], subs = [], anySub = false, head = []
        for (var i = 0; i < t.length; i++) {
            if (!t[i]) continue
            if (t[i].type === "video") v.push(t[i])
            else if (t[i].type === "audio") a.push(t[i])
            else { subs.push(t[i]); if (t[i].selected) anySub = true }
        }
        if (mode === "live") {
            head = [{ type: "auto", id: 0, label: "Automatique (selon les pannes)", selected: player.autoStream }]
                .concat(player.streamChoices)
        } else {
            var pv = playVersions(), it = player.item || {}
            for (var j = 0; j < pv.length; j++)
                head.push({ type: "version", id: j, label: pv[j].vlabel + "  ·  " + pv[j].name,
                            selected: String(pv[j].id) === String(it.kind === "movie" ? it.id : it.series) })
            if (v.length > 1) head = head.concat([{ type: "video", id: -1, label: "Automatique", selected: false }]).concat(v)
        }
        return head.concat(a).concat([{ type: "sub", id: 0, label: "Sous-titres désactivés", selected: !anySub }]).concat(subs)
    }
    function sect(t) { return t === "auto" || t === "stream" ? "Flux" : t === "version" ? "Version" : t === "video" ? "Image" : t === "audio" ? "Langue" : "Sous-titres" }
    function trackKey(k) {
        var items = trackItems()
        if (k === "up") trackIndex = Math.max(0, trackIndex - 1)
        else if (k === "down") trackIndex = Math.min(items.length - 1, trackIndex + 1)
        else if (k === "ok") {
            var it = items[trackIndex]
            if (!it) return
            if (it.type === "auto") player.setAutoStream(!player.autoStream)
            else if (it.type === "stream") player.selectStream(it.id)
            else if (it.type === "version") { tracksOpen = false; playVersion(it.id) }
            else if (it.type === "video" && it.id < 0) player.selectTrack("video", 1)
            else player.selectTrack(it.type, it.id)
        }
        else if (k === "back" || k === "left" || k === "right" || k === "hold") tracksOpen = false
    }
    function vodKey(k) {
        if (tracksOpen) { trackKey(k); return }
        if (k === "left" || k === "right") { scrubKey(k === "right" ? 1 : -1); return }
        if (scrubbing && (k === "ok" || k === "play")) { commitScrub(); return }
        if (scrubbing && k === "back") { scrubbing = false; scrubTimer.stop(); player.scrubHold(false); showBanner(); return }
        if (k === "ok" || k === "play") { player.togglePause(); showBanner() }
        else if (k === "down") { trackIndex = 0; tracksOpen = true }
        else if (k === "up") showBanner()
        else if (k === "back" || k === "menu") {
            // le menu revient tout de suite ; l'arrêt du flux suit sans bloquer (serveur muet…)
            tracksOpen = false; mode = "menu"
            if (k === "menu") returnArea = ""          // (Menu : rail des sections, comme dans les menus)
            // film ou épisode lancé depuis sa fiche : retour sur la fiche (07/12 : depuis la recherche, on retombait
            // dans la recherche) ; un second Retour ramène là d'où la fiche avait été ouverte
            if (returnArea === "detail" && detailItem) area = "detail"
            else if (returnArea === "episodes" && openSeries) area = "episodes"
            else area = page === 0 ? "rail" : backArea
            returnArea = ""
            Qt.callLater(player.stop)
        }
    }

    // Fin d'un épisode : le suivant s'enchaîne ; fin d'un film ou de la série : retour à la fiche (09/12)
    function leavePlayer() {
        tracksOpen = false; mode = "menu"
        if (returnArea === "detail" && detailItem) area = "detail"
        else if (returnArea === "episodes" && openSeries) area = "episodes"
        else area = page === 0 ? "rail" : backArea
        returnArea = ""
        Qt.callLater(player.stop)
    }
    Connections {
        target: player
        function onEpisodeFinished(ep) {
            showToast("Épisode suivant…")
            catalog.requestNextEpisode(ep)
        }
        function onFinished() { if (mode === "vod") leavePlayer() }
    }
    Connections {
        target: catalog
        function onNextEpisodeReady(ep, err) {
            if (mode !== "vod") return                       // (sorti entre-temps : on n'enchaîne pas)
            if (!ep || !ep.id) { showToast(err === "dernier épisode" ? "Fin de la série" : "Épisode suivant introuvable : " + err); leavePlayer(); return }
            console.log("épisode suivant : S" + ep.season + "E" + ep.episode + " « " + ep.name + " »")
            if (openSeries && String(openSeries.id) === String(ep.series))
                for (var i = 0; i < seriesEpisodes.length; i++) if (String(seriesEpisodes[i].id) === String(ep.id)) { epIndex = i; break }
            player.play(ep); showBanner()
        }
    }

    function menuKey(k) {
        // Touche Menu : retour direct au rail des sections (Direct, Films…), d'où qu'on soit dans les menus
        if (k === "menu") { detailItem = null; openSeries = null; area = "rail"; return }
        if (area === "detail") {
            if (k === "up") { sheetUp(); return }
            if (k === "down") { sheetDown(); return }
            if (sheetFocus !== "" && (k === "left" || k === "right")) { sheetSide(k === "right" ? 1 : -1); return }
            if (sheetFocus !== "" && (k === "ok" || k === "play")) { sheetFocus = ""; return }
            if (k === "left") detailBtn = Math.max(0, detailBtn - 1)
            else if (k === "right") detailBtn = Math.min(detailButtons.length - 1, detailBtn + 1)
            else if (k === "ok" || k === "play") {
                // la fiche reste ouverte derrière la lecture : Retour y ramène (synopsis, Lire), d'où qu'on soit venu
                var b = (detailButtons[detailBtn] || {}).k
                if (b === "play" || b === "resume") { returnArea = "detail"; player.play(withSubs(detailItem)); mode = "vod"; showBanner() }
                else if (b === "start") {
                    var it0 = withSubs(detailItem); it0._from_start = true
                    returnArea = "detail"; player.play(it0); mode = "vod"; showBanner()
                }
                else catalog.download(detailItem)
            }
            else if (k === "back") { area = backArea; detailItem = null }
            return
        }
        if (area === "episodes") {
            var sp = seasonPos()
            if (sheetFocus !== "") {
                if (k === "up") sheetUp()
                else if (k === "down") sheetDown()
                else if (k === "left" || k === "right") sheetSide(k === "right" ? 1 : -1)
                else if (k === "ok" || k === "play") sheetFocus = ""
                else if (k === "back") { openSeries = null; area = backArea }
                return
            }
            if (k === "up") { if (sp > 0) epIndex = seasonEps[sp - 1].gi; else sheetUp() }
            else if (k === "down") { if (sp < seasonEps.length - 1) epIndex = seasonEps[sp + 1].gi }
            else if (k === "right") goSeason(1)
            else if (k === "left") { if (!goSeason(-1)) { openSeries = null; area = backArea } }
            else if ((k === "ok" || k === "play") && seriesEpisodes.length) { returnArea = "episodes"; player.play(withSubs(seriesEpisodes[epIndex])); mode = "vod"; showBanner() }
            else if (k === "back") { openSeries = null; area = backArea }
            return
        }
        if (area === "rail") {
            if (k === "up") page = Math.max(0, page - 1)
            else if (k === "down") page = Math.min(pages.length - 1, page + 1)
            else if (k === "right" || k === "ok") area = page === 0 ? "groups" : page === 4 ? "guide" : (rows.length ? "rows" : "rail")
            else if (k === "back" && player.playing) mode = player.item.kind === "live" ? "live" : "vod"
            return
        }
        if (area === "groups") {
            var n = groupList.length
            if (k === "left") { if (groupIndex === 0) area = "rail"; else groupIndex-- }
            else if (k === "right") groupIndex = Math.min(n - 1, groupIndex + 1)
            else if (k === "down" || k === "ok") area = "grid"
            else if (k === "back") area = "rail"
            return
        }
        if (area === "grid") {
            var c = groupChannels.length
            if (k === "left") { if (gridIndex % gridCols === 0) area = "rail"; else gridIndex-- }
            else if (k === "right") gridIndex = Math.min(c - 1, gridIndex + 1)
            else if (k === "up") { if (gridIndex < gridCols) area = "groups"; else gridIndex -= gridCols }
            else if (k === "down") gridIndex = Math.min(c - 1, gridIndex + gridCols)
            else if (k === "ok" && c) playLive(groupChannels, gridIndex)
            else if (k === "back") area = "groups"
            return
        }
        if (area === "guide") return guideKey(k)
        if (area === "rowtitle") {               // nom de la rangée sélectionné : OK ouvre la catégorie entière
            var rt = rows[rowIndex]
            if (!rt) { area = "rail"; return }
            if (k === "right") area = "rows"
            else if (k === "up") rowIndex = Math.max(0, rowIndex - 1)
            else if (k === "down") rowIndex = Math.min(rows.length - 1, rowIndex + 1)
            else if (k === "ok") { backArea = "all"; openAll(rt) }
            else if (k === "left" || k === "back") area = "rail"
            return
        }
        if (area === "all") {
            var n2 = allList.length
            if (k === "left") { if (allIndex % allCols === 0) area = "rowtitle"; else allIndex-- }
            else if (k === "right") allIndex = Math.min(n2 - 1, allIndex + 1)
            else if (k === "up") { if (allIndex >= allCols) allIndex -= allCols }
            else if (k === "down") allIndex = Math.min(n2 - 1, allIndex + allCols)
            else if (k === "ok") { backArea = "all"; openItem(allList[allIndex]) }
            else if (k === "back") { backArea = "rows"; area = "rowtitle" }
            return
        }
        if (area === "rows") {
            var r = rows[rowIndex]
            if (!r) { area = "rail"; return }
            if (holdItem) {                       // fenêtre Retirer / Annuler ouverte sur l'affiche
                if (k === "up" || k === "down" || k === "left" || k === "right") holdBtn = 1 - holdBtn
                else if (k === "ok") {
                    if (holdBtn === 0) {
                        var hk = holdItem.kind === "series" ? "series" : "movie"
                        console.log("retiré d'En cours : " + holdItem.name)
                        catalog.forgetProgress(hk, String(holdItem.id))
                        showToast((hk === "series" ? "Série" : "Film") + " retiré d'En cours")
                    }
                    holdItem = null
                } else if (k === "back" || k === "hold") holdItem = null
                return
            }
            if (k === "hold") {
                var hi = r.items[col(rowIndex)]
                if (r.title === "En cours" && hi) { holdItem = hi; holdBtn = 0 }
                else showToast("Appui long : pour retirer une affiche de la rangée En cours")
                return
            }
            if (k === "left") { if (col(rowIndex) === 0) area = "rowtitle"; else setCol(rowIndex, col(rowIndex) - 1) }
            else if (k === "right") setCol(rowIndex, Math.min(r.items.length - 1, col(rowIndex) + 1))
            else if (k === "up") rowIndex = Math.max(0, rowIndex - 1)
            else if (k === "down") rowIndex = Math.min(rows.length - 1, rowIndex + 1)
            else if (k === "ok") { backArea = "rows"; openItem(r.items[col(rowIndex)]) }
            else if (k === "back") area = "rail"
        }
    }

    function guideList(i) { guideTick; var c = flatChannels[i]; return c ? catalog.guide(c.id) : [] }
    function guideProg(i, t) {
        var l = guideList(i)
        for (var j = 0; j < l.length; j++) if (l[j].start <= t && l[j].stop > t) return { p: l[j], j: j }
        return null
    }
    function keepVisible() {
        if (guideCursor < guideT0) guideT0 = Math.floor(guideCursor / 1800) * 1800
        if (guideCursor > guideT0 + guideSpan - 600) guideT0 = Math.floor(guideCursor / 1800) * 1800 - guideSpan + 3600
    }
    function guideKey(k) {
        var n = flatChannels.length
        if (k === "up") { if (guideRow > 0) guideRow--; else area = "rail" }
        else if (k === "down") guideRow = Math.min(n - 1, guideRow + 1)
        else if (k === "left" || k === "right") {
            var cur = guideProg(guideRow, guideCursor)
            var l = guideList(guideRow)
            if (k === "left") {
                if (cur && cur.j > 0) guideCursor = (l[cur.j - 1].start + l[cur.j - 1].stop) / 2
                else if (guideCursor - 1800 < Date.now() / 1000 - 7 * 86400) area = "rail"
                else guideCursor -= 1800
            } else {
                if (cur && cur.j + 1 < l.length) guideCursor = (l[cur.j + 1].start + l[cur.j + 1].stop) / 2
                else guideCursor += 1800
            }
            keepVisible()
        }
        else if (k === "ok") {
            var ch = flatChannels[guideRow], hit = guideProg(guideRow, guideCursor), now = Date.now() / 1000
            if (!ch) return
            if (!hit || (hit.p.start <= now && hit.p.stop > now)) {
                // Émission en cours : reprise à son début si la chaîne a le replay, sinon le direct
                if (!(hit && ch.archive > 0 && startOver(ch))) playLive(flatChannels, guideRow)
            }
            else if (hit.p.archive) { player.playReplay(ch, hit.p.start, hit.p.stop, hit.p.title); mode = "vod"; showBanner() }
            else if (hit.p.start > now) { showToast(catalog.record(ch.id, hit.p.start, hit.p.stop, hit.p.title) + " : " + hit.p.title) }
        }
        else if (k === "play") {
            var c2 = flatChannels[guideRow], h2 = guideProg(guideRow, guideCursor)
            if (c2 && h2) showToast(catalog.record(c2.id, h2.p.start, h2.p.stop, h2.p.title) + " : " + h2.p.title)
        }
        else if (k === "back") area = "rail"
    }
    function showToast(t) { toast = t; toastTimer.restart() }
    Timer { id: toastTimer; interval: 3500; onTriggered: toast = "" }
    function hm(ts) { var d = new Date(ts * 1000); return (d.getHours() < 10 ? "0" : "") + d.getHours() + ":" + (d.getMinutes() < 10 ? "0" : "") + d.getMinutes() }

    function showBanner() { bannerVisible = true; bannerTimer.restart() }
    // Avance rapide : ◀▶ déplacent un curseur sur la barre sans toucher à la lecture. Appui simple : 10 s ; touche
    // maintenue (ou appuis enchaînés à moins de 0,4 s) : 30 s par pas. Le saut part une seule fois, sur OK ou 1,5 s
    // après le dernier appui (une seule reconnexion au lieu d'une par appui). Retour annule.
    property bool scrubbing: false
    property real scrubPos: 0
    property double scrubLastKey: 0
    property double scrubLastStep: 0
    function scrubKey(dir) {
        var now = Date.now()
        if (!scrubbing) { scrubbing = true; scrubPos = player.position; player.scrubHold(true) }   // (figé tout de suite)
        var held = now - scrubLastKey < 400
        scrubLastKey = now
        if (held && now - scrubLastStep < 200) { scrubTimer.restart(); return }   // (répétition rapide de la touche)
        scrubLastStep = now
        var maxPos = player.duration > 0 ? player.duration - 5 : scrubPos + 3600
        scrubPos = Math.max(0, Math.min(maxPos, scrubPos + dir * (held ? 30 : 10)))
        scrubTimer.restart(); showBanner()
    }
    function commitScrub() {
        if (!scrubbing) return
        scrubbing = false; scrubTimer.stop()
        player.seekTo(scrubPos); showBanner()
    }
    Timer { id: scrubTimer; interval: 1500; onTriggered: commitScrub() }
    Timer { id: bannerTimer; interval: 5000; onTriggered: bannerVisible = false }

    function hms(s) {
        s = Math.max(0, Math.floor(s))
        var h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60
        return (h > 0 ? h + ":" + (m < 10 ? "0" : "") : "") + m + ":" + (x < 10 ? "0" : "") + x
    }

    // ---------------------------------------------------------------- dessin (1920×1080 mis à l'échelle)
    property int volLevel: 100
    property bool volMuted: false

    Item {
        id: stage
        width: 1920; height: 1080
        anchors.centerIn: parent
        scale: Math.min(win.width / 1920, win.height / 1080)

        // Vidéo (mpv) ; en démonstration, une image fictive
        // (toujours affichée : mpv doit avoir sa surface avant la première lecture)
        Loader {
            anchors.fill: parent
            visible: (player.playing || !demoMode) && !externalVideo
            sourceComponent: demoMode ? demoFrame : (externalVideo ? null : videoFrame)
        }
        Component { id: videoFrame; Item { Loader { anchors.fill: parent; source: "Video.qml" } } }
        Component {
            id: demoFrame
            Rectangle {
                gradient: Gradient {
                    GradientStop { position: 0; color: Qt.hsla((player.item.hue || 0.6), 0.45, 0.32, 1) }
                    GradientStop { position: 1; color: Qt.hsla((player.item.hue || 0.6) + 0.1, 0.5, 0.12, 1) }
                }
                Text { anchors.centerIn: parent; text: "image de « " + (player.item.name || "") + " »"; color: "#55ffffff"; font.pixelSize: 40 }
            }
        }

        // Écran TV Libre quand rien ne joue
        Image {
            anchors.fill: parent
            source: "ecran.jpg"
            visible: !player.playing && mode === "menu"
            opacity: 0.35
            fillMode: Image.PreserveAspectCrop
        }

        // ------------------------------------------------ menus
        Rectangle {
            anchors.fill: parent
            visible: mode === "menu"
            color: player.playing ? "#cc0e0e11" : bg

            // Rail de gauche
            Rectangle {
                id: rail
                width: 300; height: parent.height
                color: area === "rail" ? "#16161b" : "#101014"
                Behavior on color { ColorAnimation { duration: 150 } }
                Row {
                    x: 40; y: 50; spacing: 16
                    Image { source: "icon.png"; width: 56; height: 56; smooth: true }
                    Text { text: "TV Libre"; color: fg; font.pixelSize: 34; font.weight: Font.DemiBold; anchors.verticalCenter: parent.verticalCenter }
                }
                Column {
                    y: 180; width: parent.width; spacing: 8
                    Repeater {
                        model: pages
                        Rectangle {
                            width: 260; height: 70; x: 20; radius: 14
                            color: page === index ? (area === "rail" ? "#ffffff" : "#2c2c33") : "transparent"
                            Text {
                                x: 26; anchors.verticalCenter: parent.verticalCenter
                                text: modelData; font.pixelSize: 30; font.weight: page === index ? Font.DemiBold : Font.Normal
                                color: page === index && area === "rail" ? "#111" : (page === index ? fg : dim)
                            }
                        }
                    }
                }
                Text {
                    visible: player.playing
                    x: 40; anchors.bottom: parent.bottom; anchors.bottomMargin: 50; width: 230; wrapMode: Text.WordWrap
                    text: "En lecture : " + (player.item.name || "") + "\nRetour pour y revenir"
                    color: dim; font.pixelSize: 20
                }
            }

            Item {
                id: content
                x: rail.width + 40; y: 50
                width: parent.width - x - 40; height: parent.height - 50

                Text {
                    visible: catalog.loading
                    text: "Chargement du catalogue…"; color: dim; font.pixelSize: 28
                }

                // -------- Direct : groupes puis grille de chaînes
                Item {
                    anchors.fill: parent
                    visible: page === 0 && !catalog.loading
                    ListView {
                        id: groupsView
                        width: parent.width; height: 64
                        orientation: ListView.Horizontal; spacing: 14
                        model: groupList
                        currentIndex: groupIndex
                        highlightMoveDuration: 200
                        preferredHighlightBegin: 0; preferredHighlightEnd: width * 0.6
                        highlightRangeMode: ListView.ApplyRange
                        delegate: Rectangle {
                            height: 60; radius: 30; width: gt.implicitWidth + 56
                            color: index === groupIndex ? (area === "groups" ? "#ffffff" : accent) : panel
                            Text {
                                id: gt; anchors.centerIn: parent; text: modelData.name; font.pixelSize: 26
                                font.weight: index === groupIndex ? Font.DemiBold : Font.Normal
                                color: index === groupIndex && area === "groups" ? "#111" : fg
                            }
                        }
                    }
                    GridView {
                        id: grid
                        y: 100; width: parent.width; height: parent.height - 100
                        cellWidth: width / gridCols; cellHeight: 250
                        model: groupChannels
                        currentIndex: gridIndex
                        clip: true
                        highlightMoveDuration: 200
                        preferredHighlightBegin: 0; preferredHighlightEnd: 500
                        highlightRangeMode: GridView.ApplyRange
                        delegate: Item {
                            width: grid.cellWidth; height: grid.cellHeight
                            property bool sel: index === gridIndex && area === "grid"
                            property var e: epg(modelData.id)
                            Rectangle {
                                id: card
                                x: 10; y: 10; width: parent.width - 20; height: 160; radius: 18
                                color: modelData.logo ? "#26262c" : Qt.hsla(modelData.hue || 0.6, 0.35, 0.28, 1)
                                border.width: sel ? 5 : 0; border.color: "white"
                                scale: sel ? 1.05 : 1
                                Behavior on scale { NumberAnimation { duration: 120 } }
                                Image {
                                    anchors.fill: parent; anchors.margins: 26; onStatusChanged: if (status === Image.Error) imgFailed = true; source: imgUrl(modelData.logo || "")
                                    fillMode: Image.PreserveAspectFit; asynchronous: true; visible: !!modelData.logo; sourceSize.height: 160
                                }
                                Text {
                                    visible: !modelData.logo; anchors.centerIn: parent
                                    text: modelData.name; color: "white"; font.pixelSize: 34; font.weight: Font.Bold
                                }
                                Rectangle {
                                    visible: (e.progress || 0) > 0
                                    anchors.bottom: parent.bottom; x: 0; height: 6; radius: 3
                                    width: parent.width * (e.progress || 0); color: accent
                                }
                            }
                            Text {
                                x: 14; y: 180; width: parent.width - 28; elide: Text.ElideRight
                                text: (modelData.num ? modelData.num + "  " : "") + modelData.name
                                color: sel ? fg : dim; font.pixelSize: 24; font.weight: Font.DemiBold
                            }
                            Text {
                                x: 14; y: 212; width: parent.width - 28; elide: Text.ElideRight
                                text: e.now || ""; color: dim; font.pixelSize: 21
                            }
                        }
                    }
                }

                // -------- Rechercher : on écrit avec le clavier du téléphone
                Text {
                    visible: page === 5 && rows.length === 0 && !catalog.loading
                    anchors.centerIn: parent; width: parent.width * 0.7; horizontalAlignment: Text.AlignHCenter
                    wrapMode: Text.WordWrap; color: dim; font.pixelSize: 32
                    text: "Tape ta recherche sur le téléphone\n(Télécommande → « Rechercher sur la télé »)\n\nchaînes, films et séries"
                }

                // -------- Films / Séries : rangées d'affiches
                // « En cours » en tête de liste, à part des rangées du catalogue (09/12) : retirer une affiche ou
                // arrêter une lecture ne reconstruit que cette rangée (avant : toutes, plusieurs secondes figées)
                Component {
                    id: rowComp
                    Column {
                        id: rowItem
                        property int r: 0
                        property var rowData: ({items: []})
                        width: rowsView.width; spacing: 14
                        Rectangle {
                            property bool tsel: rowItem.r === rowIndex && area === "rowtitle"
                            width: titleTxt.implicitWidth + 28; height: titleTxt.implicitHeight + 10; radius: 10
                            color: tsel ? "white" : "transparent"
                            Text {
                                id: titleTxt; x: 14; y: 5
                                text: rowData.title + ((rowData.total || 0) > 7
                                      ? "   ·  Tout (" + rowData.total + ")  ›" : "")
                                color: parent.tsel ? "black" : fg; font.pixelSize: 30; font.weight: Font.DemiBold
                            }
                        }
                        ListView {
                            width: parent.width; height: 380
                            orientation: ListView.Horizontal; spacing: 24
                            model: rowData.items
                            currentIndex: col(rowItem.r)
                            highlightMoveDuration: 200
                            preferredHighlightBegin: 0; preferredHighlightEnd: width * 0.7
                            highlightRangeMode: ListView.ApplyRange
                            delegate: Item {
                                width: 220; height: 380
                                property bool sel: rowItem.r === rowIndex && index === col(rowItem.r) && area === "rows"
                                Rectangle {
                                    x: 0; y: 10; width: 220; height: 330; radius: 14; clip: true
                                    color: Qt.hsla(modelData.hue || 0.55, 0.4, 0.3, 1)
                                    border.width: sel ? 5 : 0; border.color: "white"
                                    scale: sel ? 1.06 : 1
                                    Behavior on scale { NumberAnimation { duration: 120 } }
                                    // affiche décodée à la taille affichée (09/12 : en pleine résolution, des affiches de plusieurs
                                    // millions de points redimensionnées à chaque image par le rendu logiciel : Films et Séries
                                    // figés plus de 10 s à l'ouverture)
                                    Image { anchors.fill: parent; onStatusChanged: if (status === Image.Error) imgFailed = true; source: imgUrl(modelData.poster || ""); fillMode: Image.PreserveAspectCrop; asynchronous: true
                                            sourceSize.width: 240 }
                                    Text {
                                        visible: !modelData.poster; anchors.fill: parent; anchors.margins: 18
                                        text: modelData.name; color: "white"; wrapMode: Text.WordWrap
                                        font.pixelSize: 28; font.weight: Font.Bold; verticalAlignment: Text.AlignBottom
                                    }
                                    Rectangle {
                                        visible: (modelData.progress || 0) > 0
                                        anchors.bottom: parent.bottom; height: 8; width: parent.width * (modelData.progress || 0); color: accent
                                    }
                                    // appui long : Retirer d'En cours / Annuler, validé au pavé (créé seulement à la demande)
                                    Loader {
                                        anchors.fill: parent
                                        active: sel && holdItem !== null && String(holdItem.id) === String(modelData.id)
                                        sourceComponent: Rectangle {
                                            color: "#e0101014"
                                            Column {
                                                anchors.centerIn: parent; spacing: 14
                                                Repeater {
                                                    model: ["✕  Retirer", "Annuler"]
                                                    Rectangle {
                                                        width: 180; height: 58; radius: 12
                                                        color: holdBtn === index ? "white" : "#2c2c33"
                                                        Text { anchors.centerIn: parent; text: modelData; font.pixelSize: 24; font.weight: Font.DemiBold
                                                               color: holdBtn === index ? "#111" : "white" }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                                Text {
                                    y: 350; width: 220; elide: Text.ElideRight; text: modelData.name
                                    color: sel ? fg : dim; font.pixelSize: 21
                                }
                            }
                        }
                    }
                }
                Component {
                    id: contHeader
                    Item {
                        width: rowsView.width; height: (hl.item ? hl.item.height : 0) + 30
                        Loader {
                            id: hl; width: parent.width; sourceComponent: rowComp
                            onLoaded: { item.r = 0; item.rowData = Qt.binding(function() { return contRows[0] || ({items: []}) }) }
                        }
                    }
                }
                ListView {
                    id: rowsView
                    anchors.fill: parent
                    visible: (page === 1 || page === 2 || page === 5) && !catalog.loading && area !== "all"
                    model: baseRows
                    header: contRows.length ? contHeader : null
                    currentIndex: rowIndex - contRows.length
                    onCurrentIndexChanged: if (currentIndex < 0) positionViewAtBeginning()
                    // (rangée « En cours » apparue ou changée : remise en vue si elle est sélectionnée)
                    function showHead() { if (rowIndex < contRows.length) positionViewAtBeginning() }
                    onHeaderItemChanged: Qt.callLater(showHead)
                    onVisibleChanged: if (visible) Qt.callLater(showHead)
                    spacing: 30; clip: true
                    highlightMoveDuration: 250
                    preferredHighlightBegin: 0; preferredHighlightEnd: 200
                    highlightRangeMode: ListView.ApplyRange
                    delegate: Loader {
                        width: rowsView.width
                        sourceComponent: rowComp
                        property int rr: index + contRows.length
                        property var rd: modelData
                        onLoaded: { item.r = Qt.binding(function() { return rr }); item.rowData = Qt.binding(function() { return rd }) }
                    }
                }

                // -------- Catégorie entière (« Tout (N) »)
                Item {
                    anchors.fill: parent
                    visible: area === "all" || (backArea === "all" && (area === "detail" || area === "episodes"))
                    Text { id: allHead; text: allTitle; color: fg; font.pixelSize: 34; font.weight: Font.DemiBold }
                    GridView {
                        id: allGrid
                        anchors.top: allHead.bottom; anchors.topMargin: 20
                        anchors.left: parent.left; anchors.right: parent.right; anchors.bottom: parent.bottom
                        cellWidth: width / allCols; cellHeight: cellWidth * 1.75
                        model: allList; currentIndex: allIndex; clip: true
                        highlightMoveDuration: 200
                        preferredHighlightBegin: 0; preferredHighlightEnd: cellHeight * 1.2
                        highlightRangeMode: GridView.ApplyRange
                        cacheBuffer: 0
                        delegate: Item {
                            width: allGrid.cellWidth; height: allGrid.cellHeight
                            property bool sel: index === allIndex && area === "all"
                            Rectangle {
                                x: 10; y: 10; width: parent.width - 20; height: (parent.width - 20) * 1.5; radius: 12; clip: true
                                color: Qt.hsla(modelData.hue || 0.55, 0.4, 0.3, 1)
                                border.width: sel ? 5 : 0; border.color: "white"
                                scale: sel ? 1.06 : 1
                                Image { anchors.fill: parent; onStatusChanged: if (status === Image.Error) imgFailed = true; source: imgUrl(modelData.poster || ""); fillMode: Image.PreserveAspectCrop
                                        asynchronous: true; sourceSize.width: 240 }
                                Text {
                                    visible: !modelData.poster; anchors.fill: parent; anchors.margins: 12
                                    text: modelData.name; color: "white"; wrapMode: Text.WordWrap
                                    font.pixelSize: 22; font.weight: Font.Bold; verticalAlignment: Text.AlignBottom
                                }
                            }
                            Text {
                                x: 10; y: (parent.width - 20) * 1.5 + 18; width: parent.width - 20; elide: Text.ElideRight
                                text: modelData.name; color: sel ? fg : dim; font.pixelSize: 19
                            }
                        }
                    }
                }

                // -------- Programme TV : chaînes en lignes, heures en colonnes
                Item {
                    id: guidePage
                    anchors.fill: parent
                    visible: page === 4 && !catalog.loading
                    readonly property real nameW: 250
                    readonly property real lineW: width - nameW
                    readonly property real pps: lineW / guideSpan
                    Row {
                        x: guidePage.nameW; height: 40
                        Repeater {
                            model: 6
                            Text {
                                width: guidePage.lineW / 6
                                text: hm(guideT0 + index * 1800); color: dim; font.pixelSize: 22
                            }
                        }
                    }
                    Text {
                        x: 0; y: 4; text: new Date(guideCursor * 1000).toLocaleDateString(Qt.locale("fr_FR"), "dddd d MMMM")
                        color: fg; font.pixelSize: 22; font.weight: Font.DemiBold
                    }
                    ListView {
                        id: guideView
                        y: 50; width: parent.width; height: parent.height - 110
                        model: flatChannels
                        currentIndex: guideRow
                        clip: true; spacing: 6
                        highlightMoveDuration: 150
                        preferredHighlightBegin: 120; preferredHighlightEnd: height - 220
                        highlightRangeMode: ListView.ApplyRange
                        delegate: Item {
                            id: grow
                            width: guideView.width; height: 92
                            property int ri: index
                            property var progs: { guideTick; return catalog.guide(modelData.id) }
                            Rectangle {
                                width: guidePage.nameW - 14; height: parent.height; radius: 12
                                color: ri === guideRow && area === "guide" ? "#2c2c33" : panel
                                Text { x: 18; anchors.verticalCenter: parent.verticalCenter; width: parent.width - 30; elide: Text.ElideRight
                                       text: modelData.num + "  " + modelData.name; color: fg; font.pixelSize: 24; font.weight: Font.DemiBold }
                            }
                            Item {
                                x: guidePage.nameW; width: guidePage.lineW; height: parent.height; clip: true
                                Repeater {
                                    model: grow.progs
                                    Rectangle {
                                        visible: modelData.stop > guideT0 && modelData.start < guideT0 + guideSpan
                                        property bool isNow: modelData.start <= Date.now() / 1000 && modelData.stop > Date.now() / 1000
                                        property bool sel: ri === guideRow && area === "guide" && modelData.start <= guideCursor && modelData.stop > guideCursor
                                        x: Math.max(0, (modelData.start - guideT0) * guidePage.pps)
                                        width: Math.max(4, Math.min(guidePage.lineW, (modelData.stop - guideT0) * guidePage.pps) - x - 6)
                                        height: parent.height; radius: 12
                                        color: sel ? "#ffffff" : isNow ? "#4a2a2a" : (modelData.stop < Date.now() / 1000 ? "#17171b" : panel)
                                        Column {
                                            x: 14; y: 12; width: parent.width - 24
                                            Text { width: parent.width; elide: Text.ElideRight; font.pixelSize: 23; font.weight: Font.DemiBold
                                                   text: (modelData.archive ? "↺ " : "") + modelData.title; color: parent.parent.sel ? "#111" : fg }
                                            Text { width: parent.width; elide: Text.ElideRight; font.pixelSize: 19
                                                   text: hm(modelData.start) + " – " + hm(modelData.stop); color: parent.parent.sel ? "#444" : dim }
                                        }
                                    }
                                }
                                Rectangle {
                                    property real nx: (Date.now() / 1000 - guideT0) * guidePage.pps
                                    visible: nx > 0 && nx < guidePage.lineW
                                    x: nx; width: 3; height: parent.height; color: accent
                                }
                            }
                        }
                    }
                    Text {
                        anchors.bottom: parent.bottom; anchors.bottomMargin: 10; anchors.right: parent.right
                        text: "◀▶ émission   OK regarder / revoir / enregistrer   ▶❙❙ enregistrer"
                        color: dim; font.pixelSize: 20
                    }
                }

                Text {
                    visible: page === 3
                    text: "Enregistrements et films mis de côté sur la clé du Raspberry\n(à brancher sur le relais : liste /rec/list)"
                    color: dim; font.pixelSize: 28
                }
            }

            // -------- Fiche série : affiche, synopsis, reprise, épisodes (comme le téléphone)
            Rectangle {
                id: seriesSheet
                visible: area === "episodes" && openSeries !== null
                anchors.fill: parent
                color: "#0e0e11"
                property var ep: seriesEpisodes[epIndex] || ({})
                Rectangle {
                    id: sPoster
                    x: 20; y: 10; width: 300; height: 450; radius: 16; clip: true
                    color: Qt.hsla(openSeries ? (openSeries.hue || 0.6) : 0.6, 0.35, 0.28, 1)
                    Image { anchors.fill: parent; fillMode: Image.PreserveAspectCrop; asynchronous: true; sourceSize.width: 360
                            onStatusChanged: if (status === Image.Error) imgFailed = true; source: imgUrl(seriesInfo.poster || (openSeries ? openSeries.poster || "" : "")) }
                }
                Column {
                    x: 350; y: 10; width: parent.width - 370; spacing: 12
                    Text { width: parent.width; elide: Text.ElideRight; text: seriesInfo.name || (openSeries ? openSeries.name : "")
                           color: fg; font.pixelSize: 44; font.weight: Font.Bold }
                    Text { text: [seriesInfo.year, seriesInfo.genre, seriesInfo.rating ? "★ " + seriesInfo.rating : ""].filter(function(x){ return x }).join("   ·   ")
                           color: dim; font.pixelSize: 24 }
                    Text { width: parent.width; text: seriesInfo.plot || "Pas de résumé."; color: fg; font.pixelSize: 24
                           wrapMode: Text.WordWrap; maximumLineCount: 6; elide: Text.ElideRight; lineHeight: 1.15 }
                    Text { visible: !!seriesResumeEp.id; color: accent; font.pixelSize: 24; font.weight: Font.DemiBold
                           text: "▶  Reprendre S" + seriesResumeEp.season + " É" + seriesResumeEp.episode + "  " + (seriesResumeEp.name || "")
                                 + "  (" + Math.round((seriesResumeEp.progress || 0) * 100) + " %)" }
                    Row {
                        spacing: 16
                        OptRow { visible: seriesVersions.length > 1; label: "Version"; value: verLabel(seriesVersions, openSeries)
                                 focused: sheetFocus === "version" }
                        OptRow { label: "Sous-titres"; value: subLabel(); focused: sheetFocus === "subs" }
                        Text { anchors.verticalCenter: parent.verticalCenter
                               text: sheetFocus ? "◀ ▶ changer · ▼ revenir aux épisodes" : "▲ depuis le 1er épisode : version, sous-titres"
                               color: dim; font.pixelSize: 20 }
                    }
                }
                Text {
                    visible: seriesLoading || seriesEpisodes.length === 0
                    x: 40; y: 520; width: parent.width - 80; wrapMode: Text.WordWrap
                    color: dim; font.pixelSize: 28
                    text: seriesLoading ? "Chargement des épisodes…  (Retour pour revenir)"
                          : seriesError ? "Le fournisseur n'a pas répondu (" + seriesError + ").  Retour, puis rouvrir la série."
                          : "Aucun épisode."
                }
                // sélecteur de saisons (◀ ▶)
                Row {
                    id: seasonRow
                    visible: seasonList.length > 1
                    x: 20; y: 486; spacing: 12
                    Repeater {
                        model: seasonList
                        Rectangle {
                            property bool cur: modelData === curSeason
                            width: sTxt.implicitWidth + 44; height: 52; radius: 26
                            color: cur ? "white" : "#26262c"
                            Text { id: sTxt; anchors.centerIn: parent; text: "Saison " + modelData
                                   color: cur ? "#111" : fg; font.pixelSize: 24; font.weight: cur ? Font.Bold : Font.Normal }
                        }
                    }
                    Text { anchors.verticalCenter: parent.verticalCenter; leftPadding: 10; text: "◀ ▶ saison"; color: dim; font.pixelSize: 20 }
                }
                ListView {
                    id: epList
                    x: 20; y: seasonList.length > 1 ? 552 : 490; width: parent.width - 40; height: parent.height - y - 10
                    model: seasonEps; currentIndex: seasonPos(); clip: true; spacing: 6
                    highlightMoveDuration: 0
                    preferredHighlightBegin: 70; preferredHighlightEnd: 270; highlightRangeMode: ListView.ApplyRange
                    delegate: Rectangle {
                        property var e: modelData.ep
                        property bool sel: modelData.gi === epIndex
                        property bool isResume: !!seriesResumeEp.id && e.id === seriesResumeEp.id
                        property var w: catalog.watchedOf("episode", String(e.id))
                        width: epList.width; height: sel ? 124 : 64; radius: 14
                        color: sel ? (sheetFocus === "" ? "white" : "#d8d8dc") : "#17171c"
                        // numéro de l'épisode
                        Text { x: 22; y: 14; width: 60; text: e.episode || ""; color: sel ? "#111" : accent; font.pixelSize: 30; font.weight: Font.Bold }
                        Text {
                            x: 86; y: 16; width: parent.width - 230; elide: Text.ElideRight
                            text: (isResume ? "▶  " : "") + epTitle(e)
                            color: sel ? "#111" : fg; font.pixelSize: 26; font.weight: isResume || sel ? Font.DemiBold : Font.Normal
                        }
                        Text {
                            anchors.right: parent.right; anchors.rightMargin: 22; y: 18
                            text: (w.done ? "✓ vu   " : "") + (e.duration ? String(e.duration).replace(/^00:/, "") : "")
                            color: sel ? "#444" : dim; font.pixelSize: 22
                        }
                        Text {
                            visible: sel; x: 86; y: 56; width: parent.width - 110
                            text: e.plot || ""; wrapMode: Text.WordWrap; maximumLineCount: 2; elide: Text.ElideRight
                            color: "#333"; font.pixelSize: 21
                        }
                        // avancement (épisode commencé)
                        Rectangle {
                            visible: !!w.progress && !w.done
                            anchors.bottom: parent.bottom; anchors.bottomMargin: 6; x: 86
                            width: (parent.width - 110) * (w.progress || 0); height: 5; radius: 2; color: accent
                        }
                    }
                }
            }
        }

        // ------------------------------------------------ pistes son / sous-titres (film, épisode)
        Rectangle {
            visible: tracksOpen && (mode === "vod" || mode === "live")
            z: 60
            anchors.right: parent.right; anchors.top: parent.top; anchors.bottom: parent.bottom; anchors.margins: 40
            width: 620; radius: 22; color: "#0e0e11"
            Column {
                anchors.fill: parent; anchors.margins: 30; spacing: 8
                Text { text: mode === "live" ? "Flux, son et sous-titres" : "Image, son et sous-titres"; color: fg; font.pixelSize: 34; font.weight: Font.Bold }
                Text { text: "▲▼ choisir · OK appliquer · Retour fermer"; color: dim; font.pixelSize: 20 }
                Item { width: 1; height: 10 }
                Repeater {
                    model: tracksOpen ? trackItems() : []
                    delegate: Column {
                        width: 560
                        Text {
                            property var prevIt: index > 0 ? trackItems()[index - 1] : null
                            visible: !!modelData && (index === 0 || !prevIt || sect(modelData.type) !== sect(prevIt.type))
                            text: modelData ? sect(modelData.type) : ""; color: accent; font.pixelSize: 22
                            topPadding: 10; bottomPadding: 4
                        }
                        Rectangle {
                            width: 560; height: 54; radius: 12
                            color: index === trackIndex ? "white" : "transparent"
                            Text {
                                x: 18; anchors.verticalCenter: parent.verticalCenter; width: parent.width - 36; elide: Text.ElideRight
                                text: modelData ? (modelData.selected ? "✓  " : "     ") + modelData.label : ""
                                color: index === trackIndex ? "#111" : fg; font.pixelSize: 25
                            }
                        }
                    }
                }
                Text { visible: tracksOpen && trackItems().length <= 1; text: "Aucune autre piste dans ce fichier."; color: dim; font.pixelSize: 22 }
            }
        }

        // ------------------------------------------------ bandeau du direct
        Rectangle {
            id: liveBanner
            visible: mode === "live" && (bannerVisible || browsing)
            // en parcours, le bandeau remonte d'un cran pour laisser voir la chaîne suivante sous lui
            anchors.bottom: parent.bottom; anchors.bottomMargin: browsing ? 200 : 50
            anchors.horizontalCenter: parent.horizontalCenter
            width: 1700; height: 220; radius: 30
            color: "#e6141418"
            property var ch: browsing ? (browseList[browseIndex] || ({})) : (liveList[liveIndex] || ({}))
            property var e: epg(ch.id || "")
            // ◀▶ en parcours : autre émission de la chaîne surlignée
            property bool other: browsing && progOffset !== 0
            property var p: other ? progAt(ch, progOffset) : ({})
            Rectangle {
                x: 30; y: 30; width: 260; height: 160; radius: 18
                color: liveBanner.ch.logo ? "#000000" : Qt.hsla(liveBanner.ch.hue || 0.6, 0.35, 0.28, 1)
                Image { anchors.fill: parent; anchors.margins: 22; onStatusChanged: if (status === Image.Error) imgFailed = true; source: imgUrl(liveBanner.ch.logo || ""); fillMode: Image.PreserveAspectFit; sourceSize.height: 160 }
                Text { visible: !liveBanner.ch.logo; anchors.centerIn: parent; text: liveBanner.ch.name || ""; color: "white"; font.pixelSize: 30; font.weight: Font.Bold }
            }
            Column {
                x: 330; y: 28; width: 1330; spacing: 8
                Row {
                    spacing: 18
                    Text { text: liveBanner.ch.num || ""; color: accent; font.pixelSize: 34; font.weight: Font.Bold }
                    Text { text: liveBanner.ch.name || ""; color: fg; font.pixelSize: 34; font.weight: Font.Bold }
                    Text { text: browsing ? "Aperçu  ·  OK pour regarder" : ((groupList[groupIndex] || {}).name || "")
                           color: browsing ? accent : dim; font.pixelSize: 24; font.weight: browsing ? Font.DemiBold : Font.Normal
                           anchors.bottom: parent.bottom; anchors.bottomMargin: 4 }
                    Text { text: player.source; color: accent; font.pixelSize: 24; anchors.bottom: parent.bottom; anchors.bottomMargin: 4 }
                }
                Text {
                    width: parent.width; elide: Text.ElideRight; font.pixelSize: 30; color: fg
                    text: !liveBanner.other ? (liveBanner.e.now || " ")
                        : liveBanner.p.state === "ok" ? liveBanner.p.title
                        : liveBanner.p.state === "loading" ? "Programme en cours de chargement…"
                        : (progOffset < 0 ? "Programme précédent indisponible" : "Programme suivant indisponible")
                }
                // autre émission : horaire, position (avant / après) et résumé
                Text {
                    visible: liveBanner.other; width: parent.width; elide: Text.ElideRight; font.pixelSize: 24; color: accent
                    text: liveBanner.p.state !== "ok" ? (progOffset < 0 ? "◀ " + (-progOffset) + " avant" : (progOffset) + " après ▶")
                        : (liveBanner.p.day ? liveBanner.p.day + "  " : "") + liveBanner.p.start + " – " + liveBanner.p.end
                          + "     " + (progOffset < 0 ? "◀ " + (-progOffset) + " émission" + (progOffset < -1 ? "s" : "") + " avant"
                                                       : progOffset + " émission" + (progOffset > 1 ? "s" : "") + " après ▶")
                          + (liveBanner.p.past && liveBanner.p.archive ? "     replay disponible" : "")
                }
                Text {
                    visible: liveBanner.other && liveBanner.p.state === "ok"; width: parent.width; height: 56
                    wrapMode: Text.WordWrap; elide: Text.ElideRight; maximumLineCount: 2; font.pixelSize: 22; color: dim
                    text: liveBanner.p.desc || ""
                }
                Item {
                    visible: !liveBanner.other
                    width: parent.width; height: 26
                    Text { text: liveBanner.e.start || ""; color: dim; font.pixelSize: 20; anchors.verticalCenter: parent.verticalCenter }
                    Rectangle {
                        x: 80; width: parent.width - 160; height: 8; radius: 4; color: line; anchors.verticalCenter: parent.verticalCenter
                        Rectangle { height: parent.height; radius: 4; color: accent; width: parent.width * (liveBanner.e.progress || 0) }
                    }
                    Text { text: liveBanner.e.end || ""; color: dim; font.pixelSize: 20; anchors.right: parent.right; anchors.verticalCenter: parent.verticalCenter }
                }
                Text { visible: !liveBanner.other; text: liveBanner.e.next ? "Ensuite : " + liveBanner.e.next : ""; color: dim; font.pixelSize: 24 }
            }
            Text {
                anchors.right: parent.right; anchors.rightMargin: 36; anchors.top: parent.top; anchors.topMargin: 30
                text: browsing ? "▲▼ chaînes   ◀▶ programmes   OK regarder   Retour fermer" : "▲▼ chaînes   ◀▶ groupe   ▶❙❙ au début"
                color: dim; font.pixelSize: 20
            }
        }

        // ------------------------------------------------ Wi-Fi coupé (09/12) : dit à l'écran, dans tous les modes
        Rectangle {
            visible: player.netAlert !== ""
            z: 50
            anchors.top: parent.top; anchors.topMargin: 30; anchors.horizontalCenter: parent.horizontalCenter
            width: Math.min(1760, netT.implicitWidth + 80); height: 86; radius: 22
            color: "#f0a01822"; border.color: "#ff5c6c"; border.width: 2
            Text { id: netT; anchors.centerIn: parent; width: Math.min(1680, implicitWidth); elide: Text.ElideRight
                   text: "📶  " + player.netAlert; color: "white"; font.pixelSize: 26; font.weight: Font.DemiBold }
        }

        // ------------------------------------------------ colonne des chaînes en parcours (09/12)
        // Calée sur la case du logo du bandeau : la chaîne surlignée y arrive, les précédentes au-dessus, la suivante
        // en dessous ; défilement court animé.
        ListView {
            id: browseView
            visible: mode === "live" && browsing && browseList.length > 0
            x: liveBanner.x + 30; y: 0; width: 760; height: parent.height
            model: browseList
            currentIndex: browseIndex
            interactive: false
            spacing: 20
            highlightRangeMode: ListView.StrictlyEnforceRange
            preferredHighlightBegin: liveBanner.y + 30
            preferredHighlightEnd: liveBanner.y + 30 + 160
            // sans animation (09/12 : lent et saccadé sur le Pi, chaque image de l'interface est copiée vers l'écran)
            highlightMoveDuration: 0; highlightMoveVelocity: -1
            cacheBuffer: 400
            // à l'ouverture : calée tout de suite sur la chaîne regardée (sans défiler depuis la première)
            // (un changement de liste remet l'index à 0 sans repasser par la liaison : on la rétablit)
            function sync() {
                currentIndex = Qt.binding(function() { return browseIndex })
                positionViewAtIndex(browseIndex, ListView.SnapPosition)
            }
            onVisibleChanged: if (visible) Qt.callLater(sync)
            onModelChanged: Qt.callLater(sync)
            delegate: Item {
                width: browseView.width; height: 160
                property bool cur: index === browseIndex
                property int dist: Math.abs(index - browseIndex)
                opacity: cur ? 1 : Math.max(0.35, 1 - 0.2 * dist)
                Rectangle {
                    width: 260; height: 160; radius: 18
                    color: modelData.logo ? "#000000" : Qt.hsla(modelData.hue || 0.6, 0.35, 0.28, 1)
                    border.color: cur ? "white" : "transparent"; border.width: 4
                    Image { anchors.fill: parent; anchors.margins: 22; fillMode: Image.PreserveAspectFit; source: imgUrl(modelData.logo || ""); sourceSize.height: 160 }
                    Text { visible: !modelData.logo; anchors.centerIn: parent; text: modelData.name || ""; color: "white"; font.pixelSize: 26; font.weight: Font.Bold }
                }
                // nom des autres chaînes (celui de la chaîne surlignée est dans le bandeau)
                Rectangle {
                    visible: !cur
                    x: 280; anchors.verticalCenter: parent.verticalCenter
                    width: Math.min(480, nameT.implicitWidth + 40); height: 64; radius: 14; color: "#e6141418"
                    Text { id: nameT; x: 20; anchors.verticalCenter: parent.verticalCenter; width: 440; elide: Text.ElideRight
                           text: (modelData.num ? modelData.num + "   " : "") + (modelData.name || ""); color: fg; font.pixelSize: 26; font.weight: Font.DemiBold }
                }
            }
        }

        // ------------------------------------------------ barre des films et épisodes
        Rectangle {
            visible: mode === "vod" && (bannerVisible || player.paused)
            anchors.bottom: parent.bottom; anchors.bottomMargin: 50
            anchors.horizontalCenter: parent.horizontalCenter
            width: 1700; height: 210; radius: 30
            color: "#e6141418"
            Text { visible: !scrubbing; x: 40; y: 26; width: 1080; elide: Text.ElideRight; text: player.item.name || ""; color: fg; font.pixelSize: 34; font.weight: Font.Bold }
            // langue et sous-titres en cours, et comment les changer
            Text {
                x: 40; y: 150; width: parent.width - 80; elide: Text.ElideRight; font.pixelSize: 24; color: dim
                text: {
                    if (scrubbing) return "◀ ▶  déplacer (maintenir : 30 s par pas)     OK  aller ici     Retour  annuler"
                    var t = player.tracks, a = "", sub = "désactivés"
                    for (var i = 0; i < t.length; i++) {
                        if (t[i].selected && t[i].type === "audio") a = t[i].label
                        if (t[i].selected && t[i].type === "sub") sub = t[i].label
                    }
                    return (a ? "Langue : " + a + "   ·   " : "") + "Sous-titres : " + sub + "        ▼  changer la langue ou les sous-titres"
                }
            }
            Text { anchors.right: parent.right; anchors.rightMargin: 40; y: 30; text: player.paused ? "En pause" : ""; color: accent; font.pixelSize: 26; font.weight: Font.DemiBold }
            // réserve chargée en avance (rouge sous 1 min : une coupure peut arriver)
            Text {
                anchors.right: parent.right; anchors.rightMargin: 40; y: player.paused ? 66 : 34
                text: player.vodState.reserve || ""; color: player.vodState.low ? accent : dim; font.pixelSize: 22
            }
            Item {
                x: 40; y: 96; width: parent.width - 80; height: 40
                Text { text: hms(player.position); color: dim; font.pixelSize: 24; anchors.verticalCenter: parent.verticalCenter }
                Rectangle {
                    id: vodBar
                    x: 110; width: parent.width - 220; height: 10; radius: 5; color: line; anchors.verticalCenter: parent.verticalCenter
                    function at(t) { return player.duration > 0 ? width * Math.max(0, Math.min(1, t / player.duration)) : 0 }
                    // partie déjà chargée (saut instantané dedans)
                    Rectangle {
                        x: vodBar.at(player.position); height: parent.height; radius: 5; color: "#70ffffff"
                        width: Math.max(0, vodBar.at(player.position + (player.vodState.ahead || 0)) - x)
                    }
                    Rectangle { height: parent.height; radius: 5; color: accent; width: vodBar.at(player.position) }
                    // curseur d'avance rapide et heure visée
                    Rectangle {
                        visible: scrubbing; width: 6; height: 34; radius: 3; color: "white"
                        x: vodBar.at(scrubPos) - 3; anchors.verticalCenter: parent.verticalCenter
                        Rectangle {
                            anchors.bottom: parent.top; anchors.bottomMargin: 8; anchors.horizontalCenter: parent.horizontalCenter
                            width: scrubLabel.implicitWidth + 28; height: 44; radius: 10; color: "white"
                            Text {
                                id: scrubLabel; anchors.centerIn: parent; color: "#111"; font.pixelSize: 26; font.weight: Font.DemiBold
                                text: hms(scrubPos) + "   " + (scrubPos >= player.position ? "+" : "−") + hms(Math.abs(scrubPos - player.position))
                            }
                        }
                    }
                }
                Text { text: hms(player.duration); color: dim; font.pixelSize: 24; anchors.right: parent.right; anchors.verticalCenter: parent.verticalCenter }
            }
        }
    }

    // Bandeaux et fenêtres par-dessus tout (même échelle que le dessin)
    Item {
        id: hud
        width: 1920; height: 1080
        anchors.centerIn: parent
        scale: stage.scale
        z: 1

        Rectangle {
            visible: toast !== ""
            anchors.top: parent.top; anchors.topMargin: 40; anchors.horizontalCenter: parent.horizontalCenter
            width: toastText.implicitWidth + 60; height: 70; radius: 35; color: "#ee1c1c22"
            Text { id: toastText; anchors.centerIn: parent; text: toast; color: "white"; font.pixelSize: 26 }
        }

        Component.onCompleted: {
            if (startPage === "films") { page = 1; area = "rows" }
            else if (startPage === "series") { page = 2; area = "rows" }
            else if (startPage === "lecture") { gridDemo.start() }
            else if (startPage === "programme") { page = 4; area = "guide" }
            else { page = 0; area = "grid" }
        }
        Timer {
            id: gridDemo; interval: 800
            onTriggered: { if (groupChannels.length) { gridIndex = 2; playLive(groupChannels, 2) } }
        }

        // Ligne de réglage de fiche (Version, Sous-titres) : ◀ valeur ▶, en blanc quand elle a le focus
        component OptRow: Rectangle {
            property string label: ""
            property string value: ""
            property bool focused: false
            property bool many: true
            width: optTxt.implicitWidth + 60; height: 58; radius: 29
            color: focused ? "white" : "#26262c"
            Text {
                id: optTxt; anchors.centerIn: parent
                text: label + "   " + (many ? "◀  " : "") + value + (many ? "  ▶" : "")
                color: parent.focused ? "#111" : "white"; font.pixelSize: 25; font.weight: Font.DemiBold
            }
        }

        // Fiche film
        Rectangle {
            anchors.fill: parent; color: "#f00c0c10"; z: 900
            visible: area === "detail" && detailItem !== null && mode === "menu"
            Row {
                anchors.fill: parent; anchors.margins: 90; spacing: 60
                Image {
                    width: 420; height: 630; fillMode: Image.PreserveAspectCrop; asynchronous: true; sourceSize.width: 440
                    // (vidée à la fermeture : sinon l'affiche du film précédent restait le temps du chargement)
                    source: area === "detail" ? (detailInfo.cover || (detailItem ? detailItem.poster || "" : "")) : ""
                }
                Column {
                    width: parent.width - 480; spacing: 24
                    Text { width: parent.width; text: detailItem ? detailItem.name : ""; color: "white"; font.pixelSize: 52; font.weight: Font.Bold; wrapMode: Text.WordWrap }
                    Text {
                        width: parent.width; color: "#aaa"; font.pixelSize: 26
                        text: [detailInfo.year, detailInfo.genre, detailInfo.duration, detailInfo.rating ? "★ " + detailInfo.rating : ""].filter(function(x){ return x }).join("  ·  ")
                    }
                    Text {
                        width: parent.width; color: "#ddd"; font.pixelSize: 28; wrapMode: Text.WordWrap; maximumLineCount: 9; elide: Text.ElideRight
                        text: detailInfo.plot === undefined ? "Chargement du résumé…" : (detailInfo.plot || "Pas de résumé sur le serveur pour ce film.")
                    }
                    Text {
                        width: parent.width; color: "#888"; font.pixelSize: 22; wrapMode: Text.WordWrap; maximumLineCount: 2; elide: Text.ElideRight
                        visible: !!(detailInfo.director || detailInfo.cast)
                        text: (detailInfo.director ? "Réalisation : " + detailInfo.director + "   " : "") + (detailInfo.cast ? "Avec : " + detailInfo.cast : "")
                    }
                    Row {
                        spacing: 16
                        OptRow { visible: detailVersions.length > 1; label: "Version"; value: verLabel(detailVersions, detailItem)
                                 focused: sheetFocus === "version" }
                        OptRow { label: "Sous-titres"; value: subLabel(); focused: sheetFocus === "subs" }
                        Text { anchors.verticalCenter: parent.verticalCenter; text: sheetFocus ? "◀ ▶ changer · ▼ revenir" : "▲ version, sous-titres"
                               color: "#888"; font.pixelSize: 20 }
                    }
                    Row {
                        spacing: detailButtons.length > 2 ? 16 : 30
                        Repeater {
                            model: detailButtons
                            Rectangle {
                                width: detailButtons.length > 2 ? 305 : 300; height: 80; radius: 16
                                color: detailBtn === index && sheetFocus === "" ? "white" : "#2c2c33"
                                Text { anchors.centerIn: parent; text: modelData.t; font.pixelSize: detailButtons.length > 2 ? 23 : 30; font.weight: Font.DemiBold
                                       color: detailBtn === index && sheetFocus === "" ? "#111" : "white" }
                            }
                        }
                    }
                }
            }
        }

        // Message court (téléchargement ajouté…)
        Rectangle {
            z: 950; visible: noticeText !== ""; radius: 14; color: "#e0202028"
            anchors.horizontalCenter: parent.horizontalCenter; anchors.bottom: parent.bottom; anchors.bottomMargin: 80
            width: noticeLabel.implicitWidth + 60; height: 70
            Text { id: noticeLabel; anchors.centerIn: parent; text: noticeText; color: "white"; font.pixelSize: 28 }
        }

        // écran masqué pendant le recalage par le son (la nouvelle source repasse en accéléré un passage déjà vu)
        Rectangle {
            anchors.fill: parent; color: "black"; z: 930
            visible: vodBusy && !!player.vodState.cover
        }
        // ------------------------------------------------ état du film quand l'image s'arrête
        Rectangle {
            z: 940; visible: vodBusy && !tracksOpen
            anchors.horizontalCenter: parent.horizontalCenter
            anchors.verticalCenter: parent.verticalCenter; anchors.verticalCenterOffset: -140
            width: 1240; height: vodStateCol.height + 60; radius: 26
            color: "#e6141418"
            Column {
                id: vodStateCol
                anchors.centerIn: parent; width: parent.width - 80; spacing: 16
                Row {
                    anchors.horizontalCenter: parent.horizontalCenter; spacing: 14
                    Repeater {
                        model: 8
                        Rectangle {
                            width: 16; height: 16; radius: 8
                            color: index === spinStep ? accent : (index === (spinStep + 7) % 8 ? "#a0ff453a" : "#40ffffff")
                        }
                    }
                }
                Text {
                    width: parent.width; horizontalAlignment: Text.AlignHCenter; wrapMode: Text.WordWrap
                    text: player.vodState.title || ""; color: fg; font.pixelSize: 34; font.weight: Font.DemiBold
                }
                Text {
                    visible: text !== ""
                    width: parent.width; horizontalAlignment: Text.AlignHCenter; wrapMode: Text.WordWrap
                    text: player.vodState.detail || ""; color: dim; font.pixelSize: 22
                }
            }
        }
        Timer { id: noticeTimer; interval: 4000; onTriggered: noticeText = "" }

        // Volume : barre affichée 2,5 s à chaque Son +, Son − ou Muet
        Connections {
            target: remote
            function onVolumeShown(v, m) { volLevel = v; volMuted = m; volBox.opacity = 1; volTimer.restart() }
        }
        Timer { id: volTimer; interval: 2500; onTriggered: volBox.opacity = 0 }
        Rectangle {
            id: volBox
            z: 980; opacity: 0; visible: opacity > 0
            Behavior on opacity { NumberAnimation { duration: 200 } }
            // (mode mpv seul à l'écran : en bas, sous la vidéo réduite ; sinon en haut à droite)
            anchors.right: parent.right; anchors.margins: 60
            anchors.top: parent.top
            width: 460; height: 96; radius: 20; color: "#e0181820"
            Row {
                anchors.centerIn: parent; spacing: 24
                Text { text: volMuted ? "Muet" : "Son"; color: fg; font.pixelSize: 30; width: 80; anchors.verticalCenter: parent.verticalCenter }
                Rectangle {
                    width: 240; height: 14; radius: 7; color: "#40ffffff"; anchors.verticalCenter: parent.verticalCenter
                    Rectangle { width: parent.width * Math.min(1, volLevel / 130); height: parent.height; radius: 7
                                color: volMuted ? "#80ffffff" : accent }
                }
                Text { text: volMuted ? "" : volLevel; color: fg; font.pixelSize: 30; width: 60; anchors.verticalCenter: parent.verticalCenter }
            }
        }

        // Mise à jour prête (le relais ne relance jamais l'app pendant une lecture)
        Rectangle {
            z: 990; visible: remote.updateReady && !remote.standby
            anchors.centerIn: parent; width: 1100; height: 360; radius: 24
            color: "#f0202028"; border.color: accent; border.width: 3
            Column {
                anchors.centerIn: parent; spacing: 22
                Text { anchors.horizontalCenter: parent.horizontalCenter; text: "Mise à jour prête"; color: fg; font.pixelSize: 44; font.weight: Font.Bold }
                Text { anchors.horizontalCenter: parent.horizontalCenter; text: "Pour installer : touche le grand pavé de la télécommande du téléphone"; color: fg; font.pixelSize: 28 }
                Text { anchors.horizontalCenter: parent.horizontalCenter; text: "(ou Lecture ⏯) · l'image revient en 10 secondes"; color: dim; font.pixelSize: 24 }
                Text { anchors.horizontalCenter: parent.horizontalCenter; text: "Retour : plus tard"; color: dim; font.pixelSize: 28 }
            }
        }

        // Veille : écran noir par-dessus tout (le téléviseur est aussi mis en veille par HDMI)
        Rectangle {
            anchors.fill: parent; color: "black"; z: 1000
            visible: remote.standby
            Text { anchors.centerIn: parent; text: "TV Libre · veille"; color: "#333"; font.pixelSize: 28 }
        }
    }
}
