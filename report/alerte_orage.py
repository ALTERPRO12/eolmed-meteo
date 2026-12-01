#!/usr/bin/env python3
"""
EolMed — Alerte orage en temps réel (prototype, 01/12/2026)
===========================================================
Source : satellite EUMETSAT MTG-I1, Lightning Imager (LI), produit L2 « Lightning Flashes »
(collection EO:EUM:DAT:0691 du Data Store EUMETSAT, gratuit avec un compte EUMETSAT).

Principe (format des messages StormGeo, en anglais) : cercles autour du site (43.023°N / 3.320°E)
  - Lightning Proximity Alert « 90 km perimeter » : éclair à moins de 90 km (information)
  - Lightning Proximity Alert « 30 km perimeter » : éclair à moins de 30 km (préparer le repli)
  - Lightning Proximity Alert « 15 km perimeter » : éclair à moins de 15 km (arrêt des travaux exposés)
  - Lightning Proximity All Clear : aucun éclair dans le cercle pendant 30 min (temps observé)
  Cercles réglables par ORAGE_RINGS_KM (défaut « 90,30,15 »).
Un mail part à chaque changement de niveau, et si la surveillance est interrompue
(données satellite trop anciennes) puis rétablie.

AIDE À LA DÉCISION : détection satellite (précision de quelques km, retard de mise à
disposition de plusieurs minutes). Décision finale : coordinateur marine.

Exécution : GitHub Actions (.github/workflows/alerte-orage.yml), déclenché toutes les 5 min
par cron-job.org. L'état (niveau en cours, éclairs récents) est conservé dans etat_orage.json
(cache GitHub Actions entre deux passages).

Variables d'environnement :
  EUMDAC_USER / EUMDAC_PW                            identifiant + mot de passe EUMETSAT (secrets GitHub)
  (EUMETSAT_CONSUMER_KEY / _SECRET : ancienne méthode, refusée depuis la migration OAuth2 d'EUMETSAT)
  EOLMED_SMTP_SERVER / _PORT / _USER / _PASSWORD     même boîte d'envoi que le rapport
  EOLMED_ALERT_TO                                    destinataires des alertes (virgules)
  EOLMED_MF_API_KEY                                  clé API Météo-France (vigilance)

VIGILANCE ORANGE / ROUGE (01/12/2026) : à chaque passage (au plus toutes les 15 min), lecture de la
vigilance Météo-France de l'Aude (11) pour aujourd'hui et demain. Mail dès qu'un phénomène utile au
site passe en orange ou rouge (vent violent, orages, vagues-submersion, pluie-inondation), puis à la fin.

Usage :
  python3 alerte_orage.py                    # passage normal
  python3 alerte_orage.py --dry-run          # calcule et affiche le mail, sans envoi
  python3 alerte_orage.py --simulate         # scénario simulé complet (approche puis fin), sans réseau
"""

import os, sys, io, json, math, smtplib, argparse, zipfile
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

try:
    from zoneinfo import ZoneInfo
    PARIS = ZoneInfo("Europe/Paris")
except Exception:  # pragma: no cover
    PARIS = timezone(timedelta(hours=1))

CFG = {
    "lat": 43.023, "lon": 3.320, "site": "EolMed (Gruissan)",
    # Cercles d'alerte, du plus large au plus serré (format StormGeo : « 90 km perimeter alert »)
    "rings_km": [float(x) for x in os.environ.get("ORAGE_RINGS_KM", "90,30,15").split(",")],
    "hold_min": int(os.environ.get("ORAGE_HOLD_MIN", "30")),       # délai de fin d'alerte
    "stale_min": int(os.environ.get("ORAGE_STALE_MIN", "45")),     # au-delà : surveillance interrompue
    "lookback_min": 60,                                            # fenêtre de recherche des produits
    "keep_min": 180,                                               # éclairs conservés dans l'état
    "collection": "EO:EUM:DAT:0691",                               # MTG LI L2 Lightning Flashes
    "state_file": os.environ.get("ORAGE_STATE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "etat_orage.json")),
    "smtp_server": os.environ.get("EOLMED_SMTP_SERVER", "ssl0.ovh.net"),
    "smtp_port": int(os.environ.get("EOLMED_SMTP_PORT", "587") or 587),
    "smtp_user": os.environ.get("EOLMED_SMTP_USER", ""),
    "smtp_password": os.environ.get("EOLMED_SMTP_PASSWORD", ""),
    "to": [x.strip() for x in os.environ.get("EOLMED_ALERT_TO", "").split(",") if x.strip()],
    # avis techniques (surveillance interrompue / rétablie) : à l'administrateur seulement
    "admin_to": [x.strip() for x in os.environ.get("EOLMED_ADMIN_TO", "nicolasdalmon@alterproject.fr").split(",") if x.strip()],
    "web": "https://alterpro12.github.io/eolmed-meteo/",
}

LEVELS = ["CALME"] + ["R%d" % int(r) for r in CFG["rings_km"]]   # CALME, R90, R30, R15
VIG_PHEN = {"1": "Strong wind", "2": "Heavy rain / flooding", "3": "Thunderstorms", "9": "Waves / coastal flooding"}
VIG_COL = {3: "ORANGE", 4: "RED"}
LI_EPOCH = datetime(2000, 1, 1, tzinfo=timezone.utc)

# =============================================================================
# Géométrie
# =============================================================================

def dist_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))

def bearing(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360

def card_fr(deg):
    names = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSO", "SO", "OSO", "O", "ONO", "NO", "NNO"]
    return names[int((deg % 360) / 22.5 + 0.5) % 16]

def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def parse_iso(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)

def hl(dt):
    """Heure locale de Paris, HH:MM."""
    return dt.astimezone(PARIS).strftime("%H:%M")

# =============================================================================
# Données MTG-LI (EUMETSAT Data Store)
# =============================================================================

def parse_lfl_netcdf(raw, lat0, lon0, radius_km):
    """Lit un fichier BODY LI-2-LFL (octets). Retourne [(temps, lat, lon, dist_km)] dans le rayon."""
    import numpy as np
    import netCDF4
    out = []
    with netCDF4.Dataset("lfl.nc", mode="r", memory=raw) as ds:
        if "latitude" not in ds.variables:
            return out
        lat = np.ma.filled(ds.variables["latitude"][:].astype("f8"), np.nan)
        lon = np.ma.filled(ds.variables["longitude"][:].astype("f8"), np.nan)
        tv = "flash_time" if "flash_time" in ds.variables else None
        if tv is None:
            return out
        sec = np.ma.filled(ds.variables[tv][:].astype("f8"), np.nan)
    parse_lfl_netcdf.last_total = int(np.isfinite(lat).sum())   # éclairs dans tout le fichier (contrôle de lecture)
    ok = np.isfinite(lat) & np.isfinite(lon) & np.isfinite(sec) & (np.abs(sec) < 1e10)
    # pré-filtre rapide en degrés, puis distance exacte
    dlat = radius_km / 111.0 + 0.05
    dlon = radius_km / (111.0 * math.cos(math.radians(lat0))) + 0.05
    ok &= (np.abs(lat - lat0) <= dlat) & (np.abs(lon - lon0) <= dlon)
    for la, lo, s in zip(lat[ok], lon[ok], sec[ok]):
        d = dist_km(lat0, lon0, float(la), float(lo))
        if d <= radius_km:
            out.append((LI_EPOCH + timedelta(seconds=float(s)), float(la), float(lo), d))
    return out

def eumetsat_datastore():
    """Connexion au Data Store EUMETSAT.
    Méthode actuelle (2026) : identifiant + mot de passe du compte EUMETSAT (OAuth2), secrets
    EUMDAC_USER / EUMDAC_PW. Repli : anciennes clés « consumer key / secret » si encore valides."""
    import eumdac
    user, pw = os.environ.get("EUMDAC_USER", "").strip(), os.environ.get("EUMDAC_PW", "")
    if user and pw:
        from eumdac.token import OAuth2Token
        from eumdac.auth import Creds
        tok = OAuth2Token().set_credentials(Creds(user=user, pw=pw))
        try:
            str(tok)                                   # demande effective du jeton
            print("  ✅ connexion EUMETSAT (identifiant %s) : OK" % user)
        except Exception as e:
            msg = "".join(ch for ch in str(e)[:200] if ch.isprintable()).replace(pw, "***")
            raise RuntimeError("connexion EUMETSAT refusée pour l'identifiant %s : %s" % (user, msg))
        return eumdac.DataStore(tok)
    raw_k, raw_s = os.environ.get("EUMETSAT_CONSUMER_KEY", ""), os.environ.get("EUMETSAT_CONSUMER_SECRET", "")
    key, secret = "".join(raw_k.split()), "".join(raw_s.split())
    if not key or not secret:
        raise RuntimeError("identifiants EUMETSAT absents (EUMDAC_USER / EUMDAC_PW)")
    key, secret = check_eumetsat_keys(key, secret)
    return eumdac.DataStore(eumdac.AccessToken((key, secret)))

def check_eumetsat_keys(key, secret):
    """Teste les clés sur le serveur de jetons EUMETSAT ; essaie aussi l'ordre inverse (clés inversées).
    Affiche le code et le message d'erreur du serveur, jamais les clés."""
    import requests
    url = "https://api.eumetsat.int/token"
    for label, pair in (("ordre normal", (key, secret)), ("ordre inversé", (secret, key))):
        try:
            r = requests.post(url, data={"grant_type": "client_credentials"}, auth=pair, timeout=20)
        except Exception as e:
            print("  test jeton EUMETSAT (%s) : erreur réseau %s" % (label, e))
            continue
        if r.status_code == 200:
            print("  ✅ jeton EUMETSAT obtenu (%s)" % label)
            if label != "ordre normal":
                print("  ⚠ les deux clés sont inversées dans GitHub : utilisées dans le bon ordre automatiquement")
            return pair
        body = "".join(ch for ch in r.text[:200] if ch.isprintable())
        print("  ✗ jeton EUMETSAT refusé (%s) : HTTP %s · %s" % (label, r.status_code, body))
    raise RuntimeError("clés EUMETSAT refusées dans les deux ordres")

def fetch_new_flashes(state, now):
    """Télécharge les produits LFL pas encore traités. Retourne (éclairs, fin_données_la_plus_récente)."""
    import eumdac
    ds = eumetsat_datastore()
    coll = ds.get_collection(CFG["collection"])
    start = now - timedelta(minutes=CFG["lookback_min"])
    seen = state.setdefault("seen", {})
    flashes, newest = [], None
    for p in coll.search(dtstart=start.replace(tzinfo=None), dtend=now.replace(tzinfo=None)):
        end = p.sensing_end
        end = end.replace(tzinfo=timezone.utc) if end.tzinfo is None else end
        newest = end if newest is None or end > newest else newest
        pid = str(p)
        if pid in seen:
            continue
        bodies = [e for e in p.entries if "BODY" in os.path.basename(e) and e.endswith(".nc")]
        n, tot = 0, 0
        for entry in bodies:
            with p.open(entry=entry) as f:
                raw = f.read()
            if raw[:2] == b"PK":   # archive zip (selon la version du Data Store)
                with zipfile.ZipFile(io.BytesIO(raw)) as z:
                    raw = z.read([m for m in z.namelist() if m.endswith(".nc")][0])
            got = parse_lfl_netcdf(raw, CFG["lat"], CFG["lon"], max(CFG["rings_km"]))
            flashes += got
            n += len(got)
            tot += getattr(parse_lfl_netcdf, "last_total", 0)
        seen[pid] = iso(end)
        print("  produit %s (fin %s) : %d éclair(s) < %d km · %d sur tout le disque (%d fichier(s))"
              % (pid[-40:], hl(end), n, max(CFG["rings_km"]), tot, len(bodies)))
    return flashes, newest

# =============================================================================
# Logique d'alerte
# =============================================================================

def load_state():
    try:
        with open(CFG["state_file"], encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_state(state):
    with open(CFG["state_file"], "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, ensure_ascii=False)

def update(state, new_flashes, newest, now):
    """Met à jour l'état ; retourne la liste des événements à notifier."""
    events = []
    fl = state.setdefault("flashes", [])
    for t, la, lo, d in new_flashes:
        fl.append([iso(t), round(la, 4), round(lo, 4), round(d, 1)])
    keep_from = now - timedelta(minutes=CFG["keep_min"])
    state["flashes"] = fl = sorted([x for x in fl if parse_iso(x[0]) >= keep_from])
    state["seen"] = {k: v for k, v in state.get("seen", {}).items() if parse_iso(v) >= keep_from}
    if newest is not None:
        if not state.get("data_end") or newest > parse_iso(state["data_end"]):
            state["data_end"] = iso(newest)

    # --- surveillance interrompue / rétablie
    data_end = parse_iso(state["data_end"]) if state.get("data_end") else None
    age = (now - data_end).total_seconds() / 60 if data_end else None
    stale = age is None or age > CFG["stale_min"]
    was_stale = state.get("stale", False)
    if stale and not was_stale and state.get("initialised"):
        events.append(("PANNE", None))
    if not stale and was_stale and state.get("initialised"):
        events.append(("RETABLI", None))
    state["stale"] = stale
    state["age_min"] = round(age, 1) if age is not None else None

    # --- niveau, compté en temps observé (fin des données) pour neutraliser le retard satellite
    ref = data_end or now
    recent = [x for x in fl if parse_iso(x[0]) >= ref - timedelta(minutes=CFG["hold_min"])]
    dmin = min([x[3] for x in recent], default=None)
    level = "CALME"
    for r in CFG["rings_km"]:                       # du plus large au plus serré
        if dmin is not None and dmin <= r:
            level = "R%d" % int(r)
    old = state.get("level", "CALME")
    if level != old and (state.get("initialised") or level != "CALME"):
        events.append((level, old))
        state["since"] = iso(now)
    state["level"] = level
    state["initialised"] = True
    return events

def summary(state, now):
    """Résumé des éclairs récents pour le mail."""
    fl = state.get("flashes", [])
    data_end = parse_iso(state["data_end"]) if state.get("data_end") else now
    win = [x for x in fl if parse_iso(x[0]) >= data_end - timedelta(minutes=CFG["hold_min"])]
    s = {"n30": len(win), "per_ring": [(int(r), sum(1 for x in win if x[3] <= r)) for r in CFG["rings_km"]],
         "data_end": data_end, "age": state.get("age_min")}
    if win:
        near = min(win, key=lambda x: x[3])
        last = max(win, key=lambda x: x[0])
        s["near_d"], s["near_t"] = near[3], parse_iso(near[0])
        s["near_dir"] = card_fr(bearing(CFG["lat"], CFG["lon"], near[1], near[2]))
        s["last_t"], s["last_d"] = parse_iso(last[0]), last[3]
        # tendance : distance moyenne des 10 dernières minutes vs les 10 précédentes
        a = [x[3] for x in win if parse_iso(x[0]) >= data_end - timedelta(minutes=10)]
        b = [x[3] for x in win if data_end - timedelta(minutes=20) <= parse_iso(x[0]) < data_end - timedelta(minutes=10)]
        if a and b:
            diff = sum(a) / len(a) - sum(b) / len(b)
            s["trend"] = "se rapproche" if diff < -3 else "s'éloigne" if diff > 3 else "stationnaire"
    return s

# =============================================================================
# Vigilance Météo-France (orange / rouge)
# =============================================================================

def parse_vigilance_all(js, dept="11"):
    """{(echeance 'J'/'J1', id phénomène): couleur 1-4} pour le département (et ses domaines côtiers 11xx)."""
    out = {}
    for per in (js.get("product") or js).get("periods") or []:
        ech = str(per.get("echeance", "")).upper().replace("+", "")
        if ech not in ("J", "J1"):
            continue
        for dom in (per.get("timelaps") or {}).get("domain_ids") or []:
            did = str(dom.get("domain_id"))
            if not (did == dept or (did.startswith(dept) and len(did) == 4)):
                continue
            for ph in dom.get("phenomenon_items") or []:
                pid = str(ph.get("phenomenon_id"))
                try:
                    col = int(float(ph.get("phenomenon_max_color_id") or 1))
                except (TypeError, ValueError):
                    col = 1
                out[(ech, pid)] = max(out.get((ech, pid), 1), col)
    return out

def check_vigilance(state, now):
    """Retourne les événements de vigilance à notifier : [('VIG', (début, fin))]."""
    key = os.environ.get("EOLMED_MF_API_KEY", "")
    last = state.get("vig_checked")
    if not key or (last and now - parse_iso(last) < timedelta(minutes=15)):
        return []
    import requests
    try:
        r = requests.get("https://public-api.meteofrance.fr/public/DPVigilance/v1/cartevigilance/encours",
                         headers={"apikey": key, "accept": "application/json"}, timeout=20)
        r.raise_for_status()
        vig = parse_vigilance_all(r.json())
    except Exception as e:
        print("  ⚠ vigilance Météo-France indisponible : %s" % e)
        return []
    state["vig_checked"] = iso(now)
    print("  vigilance Météo-France lue : %d phénomène(s) pour l'Aude (J et J+1), couleur max %s"
          % (len(vig), max(vig.values()) if vig else "—"))
    today = now.astimezone(PARIS).date()
    cur = {}
    for (ech, pid), col in vig.items():
        if pid in VIG_PHEN and col >= 3:
            d = today if ech == "J" else today + timedelta(days=1)
            cur["%s|%s" % (d.isoformat(), pid)] = col
    old = state.get("vig_active", {})
    # on oublie les jours passés
    old = {k: v for k, v in old.items() if k.split("|")[0] >= today.isoformat()}
    new = {k: v for k, v in cur.items() if old.get(k, 0) < v}
    gone = {k: v for k, v in old.items() if k not in cur and k.split("|")[0] == today.isoformat()}
    state["vig_active"] = cur
    print("  vigilance orange/rouge : %s" % (", ".join("%s %s %s" % (k.split("|")[0], VIG_PHEN[k.split("|")[1]], VIG_COL[v]) for k, v in cur.items()) or "aucune"))
    return [("VIG", (new, gone, cur))] if (new or gone) else []

def compose_vigilance(data, now):
    new, gone, cur = data
    def lab(k, v):
        d, pid = k.split("|")
        dd = datetime.strptime(d, "%Y-%m-%d").date()
        when = "today" if dd == now.astimezone(PARIS).date() else "tomorrow " + dd.strftime("%d/%m")
        return "%s — %s warning (%s)" % (VIG_PHEN[pid], VIG_COL[v], when)
    if new:
        worst = max(new.values())
        subj = "⚠ EolMed has issued a Météo-France %s Warning for EolMed site - offshore (Aude): %s" % (VIG_COL[worst], ", ".join(sorted({VIG_PHEN[k.split('|')[1]] for k in new})))
        color = "#D4321A" if worst == 4 else "#E07B00"
        head = "Météo-France %s warning in force or forecast for the Aude (EolMed site area)" % VIG_COL[worst]
        action = ("Check the offshore operations plan, the EolMed weather report and the Météo-France bulletin. "
                  "Final decision: marine coordinator.")
    else:
        subj = "EolMed has issued a Météo-France Warning All Clear for EolMed site - offshore (Aude)"
        color, head = "#2E9E50", "Orange/red warning lifted for: " + ", ".join(VIG_PHEN[k.split("|")[1]] for k in gone)
        action = "Back to yellow or green. Operations as per the EolMed weather report and the marine coordinator's decision."
    items = [lab(k, v) for k, v in sorted(cur.items())] or ["no orange or red warning in force"]
    link = "https://vigilance.meteofrance.fr/fr/aude"
    html = ("<html><body style='font-family:Helvetica,Arial,sans-serif;font-size:13px;color:#1E2433'>"
            "<div style='background:%s;color:#fff;padding:10px 12px;font-size:16px;font-weight:bold'>%s</div>"
            "<p><b>%s</b></p><ul>%s</ul><p>%s</p>"
            "<p>Official details: <a href='%s'>%s</a> · EolMed live map: <a href='%s'>%s</a></p>"
            "<p style='color:#6B7385;font-size:11px'>Source: Météo-France vigilance (public API). Issued %s (Paris time) · "
            "EolMed MetOcean — automated alert</p></body></html>") % (
        color, subj, head, "".join("<li>%s</li>" % x for x in items), action, link, link, CFG["web"], CFG["web"],
        now.astimezone(PARIS).strftime("%d/%m/%Y %H:%M"))
    text = "%s\n\n%s\n- %s\n\n%s\n\nDetails: %s\n" % (subj, head, "\n- ".join(items), action, link)
    return subj, text, html

# =============================================================================
# Mails
# =============================================================================

RING_COL = ["#1B3A8C", "#E07B00", "#D4321A"]      # 90 km, 30 km, 15 km

def ring_of(level):
    return int(level[1:]) if level.startswith("R") else None

def compose(event, old, state, now):
    """Message au format StormGeo (anglais) : Lightning Proximity Alert / All Clear, périmètre en km."""
    s = summary(state, now)
    H = CFG["hold_min"]
    rings = [int(r) for r in CFG["rings_km"]]
    issue = now.astimezone(timezone.utc).strftime("%a %d/%m/%y %H:%M UTC")
    new_r, old_r = ring_of(event) if event not in ("PANNE", "RETABLI") else None, ring_of(old) if old else None
    if event in ("PANNE", "RETABLI"):
        if event == "PANNE":
            subj = "EolMed has issued a Lightning Monitoring Outage notice for EolMed site - offshore"
            head = "Satellite lightning data unavailable or delayed (%s min). No automatic alert until restored." % (s["age"] if s["age"] is not None else "?")
            col = "#5B6478"
        else:
            subj = "EolMed has issued a Lightning Monitoring Restored notice for EolMed site - offshore"
            head = "Monitoring restored. Current status: %s." % (("%d km perimeter alert" % ring_of(state["level"])) if ring_of(state.get("level", "CALME")) else "all clear")
            col = "#1B3A8C"
        lines = [head]
    elif new_r is not None and (old_r is None or new_r < old_r):      # escalade
        head = "%d km perimeter alert" % new_r
        subj = "⚡ EolMed has issued a Lightning Proximity Alert for EolMed site - offshore — %s" % head
        col = RING_COL[min(rings.index(new_r), len(RING_COL) - 1)]
        lines = [head,
                 "Nearest lightning: %.0f km %s of site at %s UTC" % (s["near_d"], s["near_dir"], s["near_t"].strftime("%H:%M")),
                 "Trend: %s" % {"se rapproche": "approaching", "s'éloigne": "moving away", "stationnaire": "stationary"}.get(s.get("trend"), "—")]
        if new_r == min(rings):
            lines.append("Stop exposed work (at height, nacelle, deck) and take shelter as per site procedure.")
    else:                                                             # désescalade
        cleared = old_r if new_r is not None else max(rings)     # fin totale = « 90 km perimeter » comme StormGeo
        head = "%d km perimeter alert" % cleared
        subj = "EolMed has issued a Lightning Proximity All Clear for EolMed site - offshore — %s" % head
        col = "#2E9E50"
        lines = [head, "No lightning within %d km for %d min." % (cleared, H)]
        if new_r is not None:
            lines.append("Lightning still detected within %d km: %d km perimeter alert remains active." % (new_r, new_r))
    lines += ["", "End of message", "", "Issue time: %s" % issue]
    detail = ["Lightning in last %d min: %s" % (H, " · ".join("%d within %d km" % (n, r) for r, n in s["per_ring"])),
              "Satellite data up to %s UTC (delay %s min)" % (s["data_end"].strftime("%H:%M"), s["age"] if s["age"] is not None else "?"),
              "Live map: %s" % CFG["web"]]
    foot = ("Decision support only — EUMETSAT MTG Lightning Imager satellite detection (accuracy a few km, data delayed by several "
            "minutes). Final decision: marine "
            "coordinator. Perimeters %s km, all clear after %d min without lightning. Site %.3f°N %.3f°E."
            % (" / ".join(str(r) for r in rings), H, CFG["lat"], CFG["lon"]))
    html = ("<html><body style='font-family:Helvetica,Arial,sans-serif;font-size:13px;color:#1E2433'>"
            "<div style='background:%s;color:#fff;padding:10px 12px;font-size:15px;font-weight:bold'>%s</div>"
            "<p style='font-size:14px'>%s</p><p style='color:#6B7385;font-size:12px'>%s</p>"
            "<p style='color:#6B7385;font-size:11px'>%s<br/>EolMed MetOcean — automated lightning alert</p></body></html>") % (
        col, subj, "<br/>".join(("<b>%s</b>" % x) if i == 0 else x for i, x in enumerate(lines)),
        "<br/>".join(detail), foot)
    text = subj + "\n\n" + "\n".join(lines) + "\n\n" + "\n".join(detail) + "\n\n" + foot + "\n"
    return subj, text, html

def send(subj, text, html, to=None):
    to = to or CFG["to"]
    if not to:
        print("  ⚠ EOLMED_ALERT_TO vide : mail non envoyé")
        return
    msg = MIMEMultipart("alternative")
    msg["From"], msg["To"], msg["Subject"] = CFG["smtp_user"], ", ".join(to), subj
    msg["X-Priority"] = "1"
    import email.utils as _eu
    msg["Date"] = _eu.formatdate(localtime=True)
    msg["Message-ID"] = _eu.make_msgid(domain=(CFG["smtp_user"].split("@")[-1] or "alterproject.fr"))
    msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))
    with smtplib.SMTP(CFG["smtp_server"], CFG["smtp_port"], timeout=30) as s:
        s.ehlo(); s.starttls(); s.ehlo()
        s.login(CFG["smtp_user"], CFG["smtp_password"])
        s.sendmail(CFG["smtp_user"], to, msg.as_string())
    print("  ✅ mail envoyé : %s" % subj)

# =============================================================================
# Simulation (sans réseau)
# =============================================================================

def simulate():
    """Orage arrivant de l'ouest à ~40 km/h, passant à 5 km du site, puis s'éloignant."""
    state = {}
    t0 = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    out = []
    for step in range(0, 30):                      # passages toutes les 5 min pendant 2 h 30
        now = t0 + timedelta(minutes=5 * step)
        data_end = now - timedelta(minutes=8)      # retard satellite simulé
        fl = []
        if step < 14:                              # l'orage produit des éclairs pendant ~70 min
            for k in range(5):
                tt = data_end - timedelta(minutes=k)
                x_km = -45 + 40 * (tt - t0).total_seconds() / 3600.0     # position est-ouest
                la = CFG["lat"] + 5 / 111.0
                lo = CFG["lon"] + x_km / (111.0 * math.cos(math.radians(CFG["lat"])))
                fl.append((tt, la, lo, dist_km(CFG["lat"], CFG["lon"], la, lo)))
        if 18 <= step <= 27:
            data_end = None                        # panne de données simulée
            fl = []
        ev = update(state, fl, data_end, now)
        for e, old in ev:
            subj, text, html = compose(e, old, state, now)
            out.append((now, subj))
            print("%s  %-11s  %s" % (hl(now), state["level"], subj))
    return out

# =============================================================================

def write_status(state, now, path):
    """Fichier d'état public lu par la page web / app Eolmet (carte foudre + bandeau d'alerte)."""
    data_end = state.get("data_end")
    ref = parse_iso(data_end) if data_end else now
    recent = [x for x in state.get("flashes", []) if parse_iso(x[0]) >= ref - timedelta(minutes=60)]
    st = {
        "updated": iso(now),
        "site": {"lat": CFG["lat"], "lon": CFG["lon"]},
        "rings_km": [int(r) for r in CFG["rings_km"]],
        "hold_min": CFG["hold_min"],
        "level": state.get("level", "CALME"),
        "ring_km": ring_of(state.get("level", "CALME")),
        "since": state.get("since"),
        "data_end": data_end,
        "stale": bool(state.get("stale", True)),
        "flashes": recent,                                   # [heure UTC, lat, lon, distance km], 60 dernières min, < 90 km
        "vigilance": [{"date": k.split("|")[0], "phenomenon": VIG_PHEN[k.split("|")[1]], "color": VIG_COL[v]}
                      for k, v in sorted(state.get("vig_active", {}).items())],
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, separators=(",", ":"))

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="n'envoie pas de mail")
    ap.add_argument("--simulate", action="store_true", help="scénario simulé, sans réseau")
    args = ap.parse_args()
    if args.simulate:
        simulate()
        return
    now = datetime.now(timezone.utc)
    state = load_state()
    print("EolMed alerte orage — %s (Paris) — niveau précédent : %s" % (hl(now), state.get("level", "—")))
    try:
        fl, newest = fetch_new_flashes(state, now)
    except Exception as e:
        print("  ⚠ données MTG-LI indisponibles : %s" % e)
        fl, newest = [], None
    events = update(state, fl, newest, now)
    events += check_vigilance(state, now)
    print("  niveau : %s · données jusqu'à %s · retard %s min · %d éclair(s) < %d km en mémoire"
          % (state["level"], hl(parse_iso(state["data_end"])) if state.get("data_end") else "—",
             state.get("age_min"), len(state["flashes"]), max(CFG["rings_km"])))
    for ev, old in events:
        subj, text, html = compose_vigilance(old, now) if ev == "VIG" else compose(ev, old, state, now)
        if args.dry_run:
            print("---- (dry-run) ----\n" + text)
        else:
            send(subj, text, html, CFG["admin_to"] if ev in ("PANNE", "RETABLI") else None)
    save_state(state)
    if os.environ.get("ORAGE_STATUS_OUT"):
        write_status(state, now, os.environ["ORAGE_STATUS_OUT"])

if __name__ == "__main__":
    main()
