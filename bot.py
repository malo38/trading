import asyncio
import csv
import io
import json
import math
import os
import time
from datetime import datetime, time as heure, timezone
from zoneinfo import ZoneInfo

import discord
import requests
from discord import app_commands
from discord.ext import tasks

# Le token est lu depuis une variable d'environnement (ne jamais l'écrire dans le code)
TOKEN = os.environ["DISCORD_TOKEN"]

# Dossier où le journal est sauvegardé. Sur Railway, monte un volume et mets DATA_DIR=/data
# pour que le journal survive aux redéploiements. En local, le dossier courant suffit.
DATA_DIR = os.environ.get("DATA_DIR", ".")
FICHIER_TRADES = os.path.join(DATA_DIR, "trades.json")
FICHIER_REGLES = os.path.join(DATA_DIR, "regles.json")
FICHIER_ALERTES = os.path.join(DATA_DIR, "alertes_prix.json")
FICHIER_SIGNAUX = os.path.join(DATA_DIR, "signaux.json")
FICHIER_HISTORIQUE = os.path.join(DATA_DIR, "historique_prix.json")

# Taille d'un contrat standard (1 lot) sur MT5 chez la plupart des courtiers.
# Vérifie chez le tien : MT5 > clic droit sur le symbole > Spécification.
CONTRATS = {"XAUUSD": 100, "EURUSD": 100_000}
PLAGES_PRIX = {"XAUUSD": (200, 20_000), "EURUSD": (0.5, 2.0)}  # pour repérer les fautes de frappe
# Leviers maximum pour les particuliers en Europe (règles ESMA). À vérifier chez ton courtier.
LEVIER_DEFAUT = {"EURUSD": 30, "XAUUSD": 20}
AVERTISSEMENT = "Outil éducatif : pas un conseil financier."

intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)

try:
    PARIS = ZoneInfo("Europe/Paris")
except Exception:  # fuseaux horaires indisponibles : on se rabat sur UTC
    PARIS = timezone.utc


# =====================================================================
#  Sauvegarde
# =====================================================================

def charger(fichier, defaut):
    try:
        with open(fichier, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return defaut


def sauver(fichier, donnees):
    os.makedirs(os.path.dirname(fichier) or ".", exist_ok=True)
    with open(fichier, "w", encoding="utf-8") as f:
        json.dump(donnees, f, ensure_ascii=False, indent=2)


trades = charger(FICHIER_TRADES, [])
regles = charger(FICHIER_REGLES, {})
alertes_prix = charger(FICHIER_ALERTES, [])
signaux = charger(FICHIER_SIGNAUX, {})
historique_prix = charger(FICHIER_HISTORIQUE, {"XAUUSD": [], "EURUSD": []})


# =====================================================================
#  Taux EUR/USD
# =====================================================================

def get_eurusd():
    """Taux EUR/USD de la BCE via Frankfurter (publié une fois par jour ouvré). None si échec."""
    essais = [
        ("https://api.frankfurter.dev/v2/rates", {"base": "EUR", "quotes": "USD"}),
        ("https://api.frankfurter.app/latest", {"from": "EUR", "to": "USD"}),
    ]
    for url, params in essais:
        try:
            r = requests.get(url, params=params, timeout=10)
            r.raise_for_status()
            data = r.json()
            if isinstance(data, list):
                return float(data[0]["rate"])
            return float(data["rates"]["USD"])
        except (requests.RequestException, KeyError, IndexError, ValueError, TypeError):
            continue
    return None


# =====================================================================
#  Calculs : lot, marge, ratio risque/gain
# =====================================================================

def calcul_lot(paire, risque_eur, entree, stop, eurusd):
    """Taille de lot (arrondie au 0,01 inférieur) pour risquer un montant donné."""
    distance = abs(entree - stop)
    if distance == 0:
        raise ValueError("L'entrée et le stop sont identiques.")
    perte_par_lot_usd = distance * CONTRATS[paire]
    perte_par_lot_eur = perte_par_lot_usd / eurusd
    lot_brut = risque_eur / perte_par_lot_eur
    lot = math.floor(lot_brut * 100 + 1e-9) / 100
    return {
        "distance": distance,
        "sens": "achat" if stop < entree else "vente",
        "perte_par_lot_usd": perte_par_lot_usd,
        "perte_par_lot_eur": perte_par_lot_eur,
        "lot_brut": lot_brut,
        "lot": lot,
        "risque_reel": lot * perte_par_lot_eur,
        "risque_min_lot": 0.01 * perte_par_lot_eur,
    }


def marge_requise(paire, lot, prix, levier, eurusd):
    """Marge (en euros) bloquée pour ouvrir `lot` lots avec ce levier."""
    if paire == "EURUSD":
        return lot * CONTRATS["EURUSD"] / levier  # 1 lot = 100 000 EUR
    return lot * CONTRATS["XAUUSD"] * prix / levier / eurusd  # valeur en $, convertie en €


def lot_max_marge(paire, marge_libre, prix, levier, eurusd):
    par_lot = marge_requise(paire, 1, prix, levier, eurusd)
    return math.floor(marge_libre / par_lot * 100 + 1e-9) / 100


def ratio_risque_gain(entree, stop, objectif):
    """Ratio gain/risque et taux de réussite minimal pour être à l'équilibre (hors frais)."""
    risque = abs(entree - stop)
    gain = abs(objectif - entree)
    ratio = gain / risque
    return {"ratio": ratio, "equilibre_pct": 100 / (1 + ratio)}


def valider_niveaux(entree, stop, objectif=None):
    """Vérifie la cohérence des niveaux et renvoie le sens ('achat' ou 'vente')."""
    if entree == stop:
        raise ValueError("L'entrée et le stop sont identiques.")
    sens = "achat" if stop < entree else "vente"
    if objectif is not None:
        if sens == "achat" and objectif <= entree:
            raise ValueError("Pour un achat, l'objectif doit être au-dessus de l'entrée.")
        if sens == "vente" and objectif >= entree:
            raise ValueError("Pour une vente, l'objectif doit être en-dessous de l'entrée.")
    return sens


def prix_valides(paire, *prix):
    mini, maxi = PLAGES_PRIX[paire]
    return all(mini <= p <= maxi for p in prix)


# =====================================================================
#  Journal de trades
# =====================================================================

def maintenant():
    return datetime.now(timezone.utc)


def creer_trade(liste, user_id, paire, entree, stop, objectif, lot, source, en_attente=False, attente_sens=None):
    sens = valider_niveaux(entree, stop, objectif)
    ids = [t["id"] for t in liste if t["user_id"] == user_id]
    trade = {
        "id": max(ids, default=0) + 1, "user_id": user_id, "paire": paire, "sens": sens,
        "entree": entree, "stop": stop, "objectif": objectif, "lot": lot,
        "source": (source or "perso").strip()[:40] or "perso",
        "statut": "ouvert", "date_ouverture": maintenant().isoformat(),
        "en_attente": en_attente, "attente_sens": attente_sens,
        "sortie": None, "raison_sortie": None, "r": None, "pnl_eur": None,
        "date_cloture": None, "jour_cloture": None,
    }
    liste.append(trade)
    return trade


def trouver_trade(liste, user_id, numero):
    for t in liste:
        if t["user_id"] == user_id and t["id"] == numero:
            return t
    return None


def cloturer_trade(trade, raison, prix_sortie, eurusd):
    """Clôture un trade et calcule le résultat en R (multiples du risque) et en euros si possible."""
    if raison == "objectif":
        if trade["objectif"] is None:
            raise ValueError("Ce trade n'a pas d'objectif enregistré : utilise « sortie manuelle ».")
        sortie = trade["objectif"]
    elif raison == "stop":
        sortie = trade["stop"]
    else:
        if prix_sortie is None:
            raise ValueError("Indique le prix de sortie avec l'option `prix_sortie`.")
        sortie = prix_sortie
    direction = 1 if trade["sens"] == "achat" else -1
    risque_unitaire = abs(trade["entree"] - trade["stop"])
    r = direction * (sortie - trade["entree"]) / risque_unitaire
    pnl = None
    if trade["lot"] and eurusd:
        pnl_usd = direction * (sortie - trade["entree"]) * CONTRATS[trade["paire"]] * trade["lot"]
        pnl = pnl_usd / eurusd
    now = maintenant()
    trade.update({
        "statut": "clos", "sortie": sortie, "raison_sortie": raison, "r": r, "pnl_eur": pnl,
        "date_cloture": now.isoformat(), "jour_cloture": now.astimezone(PARIS).strftime("%Y-%m-%d"),
    })
    return trade


def pnl_du_jour(liste, user_id, jour):
    return sum(
        t["pnl_eur"] for t in liste
        if t["user_id"] == user_id and t["statut"] == "clos"
        and t["jour_cloture"] == jour and t["pnl_eur"] is not None
    )


def calculer_stats(clos):
    """Statistiques sur une liste de trades clos (résultats exprimés en R)."""
    if not clos:
        return None
    ordonnes = sorted(clos, key=lambda t: t["date_cloture"])
    rs = [t["r"] for t in ordonnes]
    gains = [r for r in rs if r > 0]
    pertes = [r for r in rs if r < 0]
    somme_pertes = -sum(pertes)
    cumul = sommet = pire_baisse = 0.0
    serie = pire_serie = 0
    for r in rs:
        cumul += r
        sommet = max(sommet, cumul)
        pire_baisse = min(pire_baisse, cumul - sommet)
        serie = serie + 1 if r < 0 else 0
        pire_serie = max(pire_serie, serie)
    gain_moy = sum(gains) / len(gains) if gains else 0.0
    perte_moy = somme_pertes / len(pertes) if pertes else 0.0
    equilibre = perte_moy / (gain_moy + perte_moy) * 100 if gains and pertes else None
    pnls = [t["pnl_eur"] for t in ordonnes if t["pnl_eur"] is not None]
    return {
        "n": len(rs), "gagnants": len(gains), "taux": len(gains) / len(rs) * 100,
        "esperance": sum(rs) / len(rs), "total_r": sum(rs),
        "gain_moy": gain_moy, "perte_moy": perte_moy,
        "facteur_profit": (sum(gains) / somme_pertes) if somme_pertes > 0 else None,
        "pire_serie": pire_serie, "pire_baisse": pire_baisse, "equilibre": equilibre,
        "pnl_total": sum(pnls) if pnls else None, "nb_pnl": len(pnls),
    }


def par_source(clos):
    groupes = {}
    for t in clos:
        groupes.setdefault(t["source"], []).append(t)
    lignes = []
    for source, liste in groupes.items():
        s = calculer_stats(liste)
        lignes.append((source, s["n"], s["taux"], s["total_r"], s["esperance"]))
    lignes.sort(key=lambda x: x[3], reverse=True)
    return lignes


def texte_stats(titre, s, sources=None):
    lignes = [f"📊 **Statistiques : {titre}**"]
    lignes.append(f"Trades clos : {s['n']}  (gagnants : {s['gagnants']}, soit {s['taux']:.0f} %)")
    lignes.append(f"Espérance : {s['esperance']:+.2f} R par trade  |  Total : {s['total_r']:+.1f} R")
    lignes.append(f"Gain moyen : {s['gain_moy']:+.2f} R  |  Perte moyenne : {-s['perte_moy']:+.2f} R")
    fp = "∞ (aucune perte)" if s["facteur_profit"] is None and s["gagnants"] else \
        (f"{s['facteur_profit']:.2f}" if s["facteur_profit"] is not None else "n/a")
    lignes.append(f"Facteur de profit : {fp}")
    lignes.append(f"Pire série de pertes : {s['pire_serie']}  |  Plus forte baisse : {s['pire_baisse']:.1f} R")
    if s["equilibre"] is not None:
        lignes.append(f"Taux de réussite nécessaire pour l'équilibre (avec tes gains/pertes moyens) : {s['equilibre']:.0f} %")
    if s["pnl_total"] is not None:
        lignes.append(f"Résultat en euros : {s['pnl_total']:+,.2f} € (sur {s['nb_pnl']} trade(s) avec un lot renseigné)")
    if sources and len(sources) > 1:
        lignes.append("")
        lignes.append("**Par source** (classées par total en R) :")
        for source, n, taux, total, esp in sources[:8]:
            lignes.append(f"• {source} : {n} trade(s), {taux:.0f} % gagnants, {total:+.1f} R")
    if s["n"] < 30:
        lignes.append("")
        lignes.append("⚠️ Moins de 30 trades : l'échantillon est trop petit pour tirer des conclusions fiables. "
                      "Quelques gains ou pertes de suite peuvent être du pur hasard.")
    return "\n".join(lignes)


# =====================================================================
#  Règles de discipline
# =====================================================================

def verifier_regles(regle, liste, user_id, paire, entree, stop, lot, eurusd, jour):
    """Renvoie une liste d'avertissements (jamais bloquants) selon les règles de l'utilisateur."""
    alertes = []
    risque = None
    if lot and eurusd:
        risque = lot * abs(entree - stop) * CONTRATS[paire] / eurusd
    capital = regle.get("capital")
    pct = regle.get("risque_max_pct")
    if risque is not None and capital and pct and risque > capital * pct / 100 + 1e-9:
        alertes.append(f"⚠️ Ce trade risque {risque:,.2f} € ({risque / capital * 100:.1f} % du capital), "
                       f"au-dessus de ta limite de {pct:g} % ({capital * pct / 100:,.2f} €).")
    limite = regle.get("perte_max_jour")
    if limite:
        pnl = pnl_du_jour(liste, user_id, jour)
        if pnl <= -limite:
            alertes.append(f"⛔ Ta limite de perte du jour ({limite:,.2f} €) est déjà atteinte ({pnl:+,.2f} € aujourd'hui).")
        elif risque is not None and pnl - risque < -limite:
            alertes.append(f"⚠️ Si ce trade touche son stop, tu dépasserais ta limite de perte du jour "
                           f"({limite:,.2f} €) : résultat du jour actuel {pnl:+,.2f} €.")
    return alertes


# =====================================================================
#  Prix en direct et alertes
# =====================================================================
#
# XAUUSD : Gold API (cours spot gratuit, sans clé).
# EURUSD : Binance EURUSDT en approximation, ou Twelve Data avec une clé gratuite.
# Ces cours indicatifs peuvent différer du bid/ask de ton courtier MT5.

CLE_TWELVE = os.environ.get("TWELVEDATA_KEY")
BINANCE_SYMBOLES = {"EURUSD": "EURUSDT"}
TWELVE_SYMBOLES = {"EURUSD": "EUR/USD"}
MAX_ALERTES = 20


class ErreurPrix(Exception):
    pass


def libelle_source(paire=None):
    sources = []
    if paire in (None, "XAUUSD"):
        sources.append("XAUUSD : Gold API (spot)")
    if paire in (None, "EURUSD"):
        sources.append("EURUSD : Twelve Data" if CLE_TWELVE else "EURUSD : Binance EURUSDT (approximation)")
    return "Sources : " + ", ".join(sources) + ". Vérifie le cours bid/ask dans MT5."


def prix_or():
    r = requests.get("https://api.gold-api.com/price/XAU", timeout=10)
    r.raise_for_status()
    data = r.json()
    if data.get("symbol") != "XAU" or data.get("currency") != "USD":
        raise ErreurPrix("réponse Gold API inattendue")
    date_prix = datetime.fromisoformat(data["updatedAt"].replace("Z", "+00:00"))
    if date_prix.tzinfo is None or (forex_ouvert(maintenant()) and abs((maintenant() - date_prix).total_seconds()) > 300):
        raise ErreurPrix("cours de l'or périmé")
    valeur = float(data["price"])
    if not math.isfinite(valeur) or valeur <= 0:
        raise ErreurPrix("cours de l'or invalide")
    return valeur


def prix_binance(paires):
    symboles = [BINANCE_SYMBOLES[p] for p in paires]
    r = requests.get("https://api.binance.com/api/v3/ticker/price",
                     params={"symbols": json.dumps(symboles, separators=(",", ":"))}, timeout=10)
    r.raise_for_status()
    par_symbole = {x["symbol"]: float(x["price"]) for x in r.json()}
    return {p: par_symbole[BINANCE_SYMBOLES[p]] for p in paires if BINANCE_SYMBOLES[p] in par_symbole}


def prix_twelvedata(paires):
    params = {"symbol": ",".join(TWELVE_SYMBOLES[p] for p in paires), "apikey": CLE_TWELVE}
    r = requests.get("https://api.twelvedata.com/price", params=params, timeout=10)
    r.raise_for_status()
    data = r.json()
    if isinstance(data, dict) and data.get("status") == "error":
        raise ErreurPrix(data.get("message", "erreur Twelve Data"))
    if len(paires) == 1 and "price" in data:  # une seule paire : réponse à plat
        return {paires[0]: float(data["price"])}
    resultat = {}
    for p in paires:
        element = data.get(TWELVE_SYMBOLES[p])
        if isinstance(element, dict) and "price" in element:
            resultat[p] = float(element["price"])
    return resultat


def get_prix(paires):
    """Prix actuels {paire: prix}. Lève une exception si la source est injoignable."""
    paires = list(paires)
    donnees = {}
    if "XAUUSD" in paires:
        donnees["XAUUSD"] = prix_or()
    if "EURUSD" in paires:
        resultat_eur = prix_twelvedata(["EURUSD"]) if CLE_TWELVE else prix_binance(["EURUSD"])
        if "EURUSD" not in resultat_eur:
            raise ErreurPrix("cours EURUSD indisponible")
        donnees.update(resultat_eur)
    for paire, valeur in donnees.items():
        if not math.isfinite(valeur) or not prix_valides(paire, valeur):
            raise ErreurPrix(f"cours {paire} incohérent")
    return donnees


def ajouter_releve(historique, paire, valeur, instant):
    """Garde au plus deux heures de relevés et ignore les valeurs aberrantes évidentes."""
    points = historique.setdefault(paire, [])
    if points and instant - points[-1][0] < 55:
        return False
    if points and instant - points[-1][0] < 180:
        saut = abs(valeur / points[-1][1] - 1)
        if saut > (0.02 if paire == "EURUSD" else 0.05):
            return False
    points.append([instant, valeur])
    historique[paire] = [p for p in points if instant - p[0] <= 7200][-120:]
    return True


def detecter_configuration(points, instant):
    """Repère un dépassement confirmé du range des 30 relevés précédents."""
    recents = [p for p in points if instant - p[0] <= 7200][-32:]
    if len(recents) < 32 or any(b[0] - a[0] > 300 for a, b in zip(recents, recents[1:])):
        return None
    base = [p[1] for p in recents[:-2]]
    precedent, actuel = recents[-2][1], recents[-1][1]
    moyenne_10 = sum(p[1] for p in recents[-10:]) / 10
    moyenne_30 = sum(p[1] for p in recents[-30:]) / 30
    haut, bas = max(base), min(base)
    if precedent > haut and actuel > haut and moyenne_10 > moyenne_30:
        return {"sens": "hausse", "niveau": haut, "prix": actuel}
    if precedent < bas and actuel < bas and moyenne_10 < moyenne_30:
        return {"sens": "baisse", "niveau": bas, "prix": actuel}
    return None


ERREURS_PRIX = (requests.RequestException, ErreurPrix, ValueError, KeyError)


def intervalle_min(nb_paires):
    """Secondes minimales entre deux relevés de prix. Avec Twelve Data, on reste sous ~700 crédits par jour."""
    if CLE_TWELVE:
        return max(60, math.ceil(86400 / 700))  # seul EURUSD utilise Twelve Data
    return 60 if signaux else 30


def sens_alerte(niveau, prix_actuel):
    if niveau > prix_actuel:
        return "au-dessus"
    if niveau < prix_actuel:
        return "en-dessous"
    return None


def alerte_atteinte(a, prix):
    return (a["sens"] == "au-dessus" and prix >= a["niveau"]) or (a["sens"] == "en-dessous" and prix <= a["niveau"])


def creer_alerte(liste, user_id, channel_id, paire, niveau, sens, note):
    ids = [a["id"] for a in liste if a["user_id"] == user_id]
    a = {
        "id": max(ids, default=0) + 1, "user_id": user_id, "channel_id": channel_id,
        "paire": paire, "niveau": niveau, "sens": sens,
        "note": (note or "").strip()[:150] or None, "cree": maintenant().isoformat(),
    }
    liste.append(a)
    return a


def evenements_trades(liste, prix):
    """Repère les événements des trades ouverts : entrée atteinte (ordres en attente), stop, objectif.
    Chaque événement n'est notifié qu'une seule fois."""
    evenements = []
    for t in liste:
        if t["statut"] != "ouvert" or t["paire"] not in prix:
            continue
        p = prix[t["paire"]]
        achat = t["sens"] == "achat"
        if t.get("en_attente"):
            sens = t.get("attente_sens")
            if (sens == "au-dessus" and p >= t["entree"]) or (sens == "en-dessous" and p <= t["entree"]):
                t["en_attente"] = False
                evenements.append((t, "entree", p))
            continue  # on surveille stop et objectif seulement une fois l'ordre exécuté
        if t.get("notif_stop") or t.get("notif_objectif"):
            continue  # un trade ne se termine qu'une fois : on ne signale que le premier niveau atteint
        if (achat and p <= t["stop"]) or (not achat and p >= t["stop"]):
            t["notif_stop"] = True
            evenements.append((t, "stop", p))
        elif t["objectif"] is not None and ((achat and p >= t["objectif"]) or (not achat and p <= t["objectif"])):
            t["notif_objectif"] = True
            evenements.append((t, "objectif", p))
    return evenements


def chiffres_paire(paire):
    return 5 if paire == "EURUSD" else 2


def texte_alerte(a, prix_actuel):
    c = chiffres_paire(a["paire"])
    lignes = [f"🔔 **Alerte {a['paire']}** : le prix a atteint {a['niveau']:.{c}f} (actuel : {prix_actuel:.{c}f})"]
    if a.get("note"):
        lignes.append(f"📝 {a['note']}")
    lignes.append(libelle_source(a["paire"]))
    return "\n".join(lignes)


def texte_evenement_trade(t, genre, prix_actuel):
    c = chiffres_paire(t["paire"])
    if genre == "entree":
        lignes = [f"🔵 **Trade n°{t['id']}** ({t['paire']} {t['sens']}) : le prix a atteint ton **entrée** "
                  f"{t['entree']:.{c}f} (actuel : {prix_actuel:.{c}f}). Ton ordre est probablement exécuté : "
                  "je surveille maintenant ton stop et ton objectif."]
    elif genre == "stop":
        lignes = [f"🔴 **Trade n°{t['id']}** ({t['paire']} {t['sens']}) : le prix a atteint ton **stop** "
                  f"{t['stop']:.{c}f} (actuel : {prix_actuel:.{c}f})."]
        lignes.append(f"Vérifie dans MT5 (le prix de ton courtier peut différer), puis enregistre le résultat : "
                      f"`/trade cloturer numero:{t['id']} raison:Stop touché`")
    else:
        lignes = [f"🟢 **Trade n°{t['id']}** ({t['paire']} {t['sens']}) : le prix a atteint ton **objectif** "
                  f"{t['objectif']:.{c}f} (actuel : {prix_actuel:.{c}f})."]
        lignes.append(f"Vérifie dans MT5 (le prix de ton courtier peut différer), puis enregistre le résultat : "
                      f"`/trade cloturer numero:{t['id']} raison:Objectif atteint`")
    lignes.append(libelle_source(t["paire"]))
    return "\n".join(lignes)


# =====================================================================
#  Sessions de marché
# =====================================================================

SESSIONS = [
    ("Sydney", "Australia/Sydney", heure(7), heure(16)),
    ("Tokyo", "Asia/Tokyo", heure(9), heure(18)),
    ("Londres", "Europe/London", heure(8), heure(17)),
    ("New York", "America/New_York", heure(8), heure(17)),
]


def forex_ouvert(now_utc):
    """Le marché des changes est ouvert du dimanche 17h au vendredi 17h, heure de New York."""
    ny = now_utc.astimezone(ZoneInfo("America/New_York"))
    jour, h = ny.weekday(), ny.time()
    if jour == 5:
        return False
    if jour == 4 and h >= heure(17):
        return False
    if jour == 6 and h < heure(17):
        return False
    return True


def etat_sessions(now_utc):
    paris = ZoneInfo("Europe/Paris")
    ouvert = forex_ouvert(now_utc)
    resultat = []
    for nom, tz, ouv, ferm in SESSIONS:
        z = ZoneInfo(tz)
        local = now_utc.astimezone(z)
        debut = datetime.combine(local.date(), ouv, tzinfo=z)
        fin = datetime.combine(local.date(), ferm, tzinfo=z)
        ouverte = ouvert and local.weekday() < 5 and debut <= local < fin
        resultat.append((nom, ouverte, debut.astimezone(paris), fin.astimezone(paris)))
    return resultat


def chevauchement(etat):
    londres = next(x for x in etat if x[0] == "Londres")
    new_york = next(x for x in etat if x[0] == "New York")
    debut, fin = max(londres[2], new_york[2]), min(londres[3], new_york[3])
    return (debut, fin) if debut < fin else None


def texte_sessions(now_utc):
    etat = etat_sessions(now_utc)
    paris = ZoneInfo("Europe/Paris")
    lignes = [f"🕒 **Sessions de marché** (heure de Paris, il est {now_utc.astimezone(paris):%H:%M})"]
    if not forex_ouvert(now_utc):
        lignes.append("🔴 **Le marché des changes est fermé** (week-end). Il rouvre le dimanche soir.")
    for nom, ouverte, debut, fin in etat:
        pastille = "🟢" if ouverte else "⚪"
        lignes.append(f"{pastille} {nom} : {debut:%H:%M}-{fin:%H:%M} ({'ouverte' if ouverte else 'fermée'})")
    ch = chevauchement(etat)
    if ch:
        lignes.append(f"\n🔀 Chevauchement Londres / New York : {ch[0]:%H:%M}-{ch[1]:%H:%M}")
    lignes.append("\nEn général, les échanges sont plus nombreux quand Londres et New York sont ouvertes en même temps, "
                  "et les écarts de prix (spreads) s'élargissent souvent aux heures creuses et lors des grosses annonces. "
                  "Horaires indicatifs : ils varient selon ton courtier et les changements d'heure.")
    return "\n".join(lignes)


# =====================================================================
#  Mise en forme : /lot
# =====================================================================

def texte_lot(paire, risque_eur, entree, stop, objectif, eurusd, capital, levier, r):
    chiffres = 5 if paire == "EURUSD" else 2
    distance_txt = f"{r['distance']:.{chiffres}f}"
    if paire == "EURUSD":
        distance_txt += f" = {r['distance'] / 0.0001:.1f} pips"
    lignes = [
        f"🧮 **Taille de position : {paire} ({r['sens']})**",
        f"Entrée {entree:.{chiffres}f} → Stop {stop:.{chiffres}f} (distance {distance_txt})",
        f"Risque visé : {risque_eur:,.2f} €",
        f"Perte pour 1 lot : {r['perte_par_lot_usd']:,.0f} $ ≈ {r['perte_par_lot_eur']:,.2f} € (EUR/USD {eurusd:.4f})",
        "",
    ]
    lot_ref = r["lot"] if r["lot"] >= 0.01 else 0.01
    if r["lot"] >= 0.01:
        lignes.append(f"👉 **Lot à saisir dans MT5 : {r['lot']:.2f}**")
        detail = f"Risque réel avec {r['lot']:.2f} lot : {r['risque_reel']:,.2f} €"
        risque_pct = r["risque_reel"]
    else:
        lignes.append("⛔ **Même le plus petit lot (0.01) dépasse ton risque visé.**")
        detail = f"Avec 0.01 lot, tu risquerais {r['risque_min_lot']:,.2f} €"
        risque_pct = r["risque_min_lot"]
    if capital:
        detail += f" ({risque_pct / capital * 100:.1f} % de ton capital)"
    lignes.append(detail)
    if r["lot"] < 0.01:
        lignes.append("Resserre le stop ou augmente le risque.")

    if objectif is not None:
        rr = ratio_risque_gain(entree, stop, objectif)
        gain_par_lot = abs(objectif - entree) * CONTRATS[paire] / eurusd
        lignes.append("")
        lignes.append(f"🎯 Objectif {objectif:.{chiffres}f} : ratio risque/gain **1:{rr['ratio']:.1f}**, "
                      f"gain potentiel ≈ {gain_par_lot * lot_ref:,.2f} € avec {lot_ref:.2f} lot")
        lignes.append(f"Avec ce ratio, il faut gagner plus de {rr['equilibre_pct']:.0f} % de tes trades pour être à l'équilibre (hors frais).")

    prix_marge = entree
    marge = marge_requise(paire, lot_ref, prix_marge, levier, eurusd)
    lignes.append("")
    ligne_marge = f"🏦 Marge requise pour {lot_ref:.2f} lot : ≈ {marge:,.2f} € (levier 1:{levier:g})"
    lignes.append(ligne_marge)
    if capital and marge > capital:
        lignes.append(f"⛔ Cette marge dépasse ton capital de {capital:,.0f} € : ton courtier refuserait probablement l'ordre. "
                      f"Lot maximum possible : {lot_max_marge(paire, capital, prix_marge, levier, eurusd):.2f}.")
    if capital and risque_pct / capital > 0.05:
        lignes.append("ℹ️ Beaucoup de traders limitent le risque à 1-2 % du capital par trade (règle de prudence courante).")
    lignes.append("")
    lignes.append("Hors spread et glissement de prix : la perte réelle peut dépasser un peu. " + AVERTISSEMENT)
    return "\n".join(lignes)


# =====================================================================
#  Commandes
# =====================================================================

PAIRES = [
    app_commands.Choice(name="XAUUSD (or)", value="XAUUSD"),
    app_commands.Choice(name="EURUSD", value="EURUSD"),
]


def regle_de(user_id):
    return regles.get(str(user_id), {})


def aujourdhui():
    return maintenant().astimezone(PARIS).strftime("%Y-%m-%d")


async def taux_ou_none(taux_fourni=None):
    if taux_fourni:
        return taux_fourni
    return await asyncio.to_thread(get_eurusd)


# ---------- /lot ----------

@tree.command(name="lot", description="Calcule le lot pour risquer un montant précis (marge et ratio inclus)")
@app_commands.describe(
    paire="XAUUSD ou EURUSD",
    entree="Prix d'entrée, ex : 3560 (or) ou 1.1700",
    stop="Prix du stop loss, ex : 3550 ou 1.1680",
    risque="Montant à risquer en €. Si omis : capital x risque max en % de /regles",
    objectif="(facultatif) Prix de ton objectif (take profit) pour voir le ratio risque/gain",
    capital="(facultatif) Ton capital en € (sinon celui de /regles)",
    levier="(facultatif) Levier de ton compte, ex : 30 (sinon 30 pour EURUSD, 20 pour l'or)",
    taux_eurusd="(facultatif) Taux EUR/USD à utiliser à la place de celui de la BCE",
)
@app_commands.choices(paire=PAIRES)
async def lot(
    interaction: discord.Interaction,
    paire: app_commands.Choice[str],
    entree: float,
    stop: float,
    risque: float = None,
    objectif: float = None,
    capital: float = None,
    levier: float = None,
    taux_eurusd: float = None,
):
    await interaction.response.defer(ephemeral=True)
    nom = paire.value
    regle = regle_de(interaction.user.id)
    capital = capital or regle.get("capital")
    if risque is None:
        if capital and regle.get("risque_max_pct"):
            risque = capital * regle["risque_max_pct"] / 100
        else:
            await interaction.followup.send(
                "Indique le montant à risquer (`risque`), ou enregistre ton capital et ton risque max avec `/regles`.",
                ephemeral=True)
            return
    if risque <= 0:
        await interaction.followup.send("Le risque doit être un montant positif.", ephemeral=True)
        return
    prix = [entree, stop] + ([objectif] if objectif is not None else [])
    if not prix_valides(nom, *prix):
        mini, maxi = PLAGES_PRIX[nom]
        await interaction.followup.send(
            f"Les prix semblent incohérents pour {nom} (attendu entre {mini:g} et {maxi:g}). Vérifie ta saisie.",
            ephemeral=True)
        return
    try:
        valider_niveaux(entree, stop, objectif)
    except ValueError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    taux = await taux_ou_none(taux_eurusd)
    if not taux or taux <= 0:
        await interaction.followup.send(
            "Je n'arrive pas à récupérer le taux EUR/USD. Réessaie, ou donne-le avec l'option `taux_eurusd`.",
            ephemeral=True)
        return
    r = calcul_lot(nom, risque, entree, stop, taux)
    texte = texte_lot(nom, risque, entree, stop, objectif, taux, capital, levier or LEVIER_DEFAUT[nom], r)
    await interaction.followup.send(texte, ephemeral=True)


# ---------- /marge ----------

@tree.command(name="marge", description="Marge nécessaire pour un lot donné, et lot maximum selon ta marge libre")
@app_commands.describe(
    paire="XAUUSD ou EURUSD",
    lot="Taille du lot, ex : 0.05",
    prix="Prix actuel de la paire, ex : 3560 ou 1.1700",
    marge_libre="(facultatif) Ta marge libre en € pour connaître le lot maximum",
    levier="(facultatif) Levier du compte (sinon 30 pour EURUSD, 20 pour l'or)",
    taux_eurusd="(facultatif) Taux EUR/USD à utiliser",
)
@app_commands.choices(paire=PAIRES)
async def marge(
    interaction: discord.Interaction,
    paire: app_commands.Choice[str],
    lot: float,
    prix: float,
    marge_libre: float = None,
    levier: float = None,
    taux_eurusd: float = None,
):
    await interaction.response.defer(ephemeral=True)
    nom = paire.value
    if lot <= 0 or not prix_valides(nom, prix):
        await interaction.followup.send("Vérifie le lot et le prix saisis.", ephemeral=True)
        return
    taux = await taux_ou_none(taux_eurusd)
    if not taux or taux <= 0:
        await interaction.followup.send("Taux EUR/USD indisponible : donne-le avec `taux_eurusd`.", ephemeral=True)
        return
    lev = levier or LEVIER_DEFAUT[nom]
    m = marge_requise(nom, lot, prix, lev, taux)
    texte = [f"🏦 **Marge pour {lot:.2f} lot de {nom}** : ≈ {m:,.2f} € (levier 1:{lev:g})"]
    if marge_libre:
        maxi = lot_max_marge(nom, marge_libre, prix, lev, taux)
        texte.append(f"Avec {marge_libre:,.0f} € de marge libre, lot maximum : **{maxi:.2f}**")
        if m > marge_libre:
            texte.append("⛔ Ce lot dépasse ta marge libre.")
    texte.append("Les leviers dépendent de ton courtier (en Europe, les particuliers sont limités à 30:1 sur les grandes paires "
                 "et 20:1 sur l'or). Garde de la marge libre : une position qui évolue contre toi la consomme.")
    await interaction.followup.send("\n".join(texte), ephemeral=True)


# ---------- /regles ----------

@tree.command(name="regles", description="Définis ou affiche tes règles de discipline (capital, risque max, perte max/jour)")
@app_commands.describe(
    capital="Ton capital en €",
    risque_max_pct="Risque maximum par trade en % du capital, ex : 2",
    perte_max_jour="Perte maximale par jour en €, au-delà de laquelle tu t'arrêtes",
)
async def regles_cmd(
    interaction: discord.Interaction,
    capital: float = None,
    risque_max_pct: float = None,
    perte_max_jour: float = None,
):
    cle = str(interaction.user.id)
    actuel = regles.setdefault(cle, {})
    if capital is not None:
        if capital <= 0:
            await interaction.response.send_message("Le capital doit être positif.", ephemeral=True)
            return
        actuel["capital"] = capital
    if risque_max_pct is not None:
        if not 0 < risque_max_pct <= 100:
            await interaction.response.send_message("Le risque max doit être entre 0 et 100 %.", ephemeral=True)
            return
        actuel["risque_max_pct"] = risque_max_pct
    if perte_max_jour is not None:
        if perte_max_jour <= 0:
            await interaction.response.send_message("La perte max par jour doit être positive.", ephemeral=True)
            return
        actuel["perte_max_jour"] = perte_max_jour
    sauver(FICHIER_REGLES, regles)
    if not actuel:
        await interaction.response.send_message(
            "Aucune règle enregistrée. Exemple : `/regles capital:200 risque_max_pct:2 perte_max_jour:10`", ephemeral=True)
        return
    lignes = ["📏 **Tes règles**"]
    if "capital" in actuel:
        lignes.append(f"• Capital : {actuel['capital']:,.2f} €")
    if "risque_max_pct" in actuel:
        ligne = f"• Risque max par trade : {actuel['risque_max_pct']:g} %"
        if "capital" in actuel:
            ligne += f" ({actuel['capital'] * actuel['risque_max_pct'] / 100:,.2f} €)"
        lignes.append(ligne)
    if "perte_max_jour" in actuel:
        lignes.append(f"• Perte max par jour : {actuel['perte_max_jour']:,.2f} €")
    lignes.append("\nLe bot te prévient quand un trade dépasse ces limites. Les alertes ne bloquent rien : c'est toi qui décides.")
    await interaction.response.send_message("\n".join(lignes), ephemeral=True)


# ---------- /trade ajouter | cloturer | liste | supprimer ----------

trade_groupe = app_commands.Group(name="trade", description="Journal de tes trades et des signaux que tu testes")


@trade_groupe.command(name="ajouter", description="Enregistre un trade ou un signal dans ton journal")
@app_commands.describe(
    paire="XAUUSD ou EURUSD",
    entree="Prix d'entrée",
    stop="Prix du stop loss (le sens achat/vente est déduit)",
    objectif="(facultatif) Prix de l'objectif (take profit)",
    lot="(facultatif) Taille du lot, pour calculer le résultat en euros",
    source="D'où vient le trade ? ex : perso, ou le nom d'un groupe de signaux",
    ordre="Déjà ouvert (par défaut) ou en attente que le prix atteigne ton entrée (ordre limit/stop)",
)
@app_commands.choices(paire=PAIRES, ordre=[
    app_commands.Choice(name="Déjà ouvert", value="marche"),
    app_commands.Choice(name="En attente d'entrée (limit/stop)", value="attente"),
])
async def trade_ajouter(
    interaction: discord.Interaction,
    paire: app_commands.Choice[str],
    entree: float,
    stop: float,
    objectif: float = None,
    lot: float = None,
    source: str = "perso",
    ordre: app_commands.Choice[str] = None,
):
    await interaction.response.defer(ephemeral=True)
    nom = paire.value
    prix = [entree, stop] + ([objectif] if objectif is not None else [])
    if not prix_valides(nom, *prix):
        mini, maxi = PLAGES_PRIX[nom]
        await interaction.followup.send(f"Prix incohérents pour {nom} (attendu entre {mini:g} et {maxi:g}).", ephemeral=True)
        return
    if lot is not None and lot <= 0:
        await interaction.followup.send("Le lot doit être positif.", ephemeral=True)
        return
    en_attente, attente_sens = False, None
    if ordre is not None and ordre.value == "attente":
        try:
            actuel = (await asyncio.to_thread(get_prix, [nom]))[nom]
        except (*ERREURS_PRIX, KeyError):
            await interaction.followup.send("Pour un ordre en attente, j'ai besoin du prix actuel et je n'y arrive pas pour le moment : réessaie dans un instant.", ephemeral=True)
            return
        attente_sens = sens_alerte(entree, actuel)
        en_attente = attente_sens is not None
    try:
        t = creer_trade(trades, interaction.user.id, nom, entree, stop, objectif, lot, source, en_attente, attente_sens)
    except ValueError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    sauver(FICHIER_TRADES, trades)

    chiffres = 5 if nom == "EURUSD" else 2
    lignes = [f"✅ **Trade n°{t['id']} enregistré** : {nom} {t['sens']} à {entree:.{chiffres}f}, stop {stop:.{chiffres}f}"
              + (f", objectif {objectif:.{chiffres}f}" if objectif is not None else "")
              + f" (source : {t['source']})"]
    if objectif is not None:
        rr = ratio_risque_gain(entree, stop, objectif)
        lignes.append(f"Ratio risque/gain : 1:{rr['ratio']:.1f}  (équilibre à {rr['equilibre_pct']:.0f} % de réussite, hors frais)")
    regle = regle_de(interaction.user.id)
    if regle:
        taux = await asyncio.to_thread(get_eurusd) if lot else None
        lignes += verifier_regles(regle, trades, interaction.user.id, nom, entree, stop, lot, taux, aujourdhui())
    if t["en_attente"]:
        lignes.append("⏳ Ordre en attente : je te préviens quand le prix atteint ton entrée. "
                      f"S'il n'est jamais exécuté, supprime-le avec `/trade supprimer numero:{t['id']}`.")
    else:
        lignes.append("👀 Je te préviens quand ton stop ou ton objectif est atteint.")
    lignes.append(f"Quand il est terminé : `/trade cloturer numero:{t['id']}`")
    await interaction.followup.send("\n".join(lignes), ephemeral=True)


@trade_groupe.command(name="cloturer", description="Clôture un trade et enregistre son résultat")
@app_commands.describe(
    numero="Numéro du trade (voir /trade liste)",
    raison="Comment le trade s'est terminé",
    prix_sortie="Prix de sortie (obligatoire pour une sortie manuelle)",
)
@app_commands.choices(raison=[
    app_commands.Choice(name="Objectif atteint", value="objectif"),
    app_commands.Choice(name="Stop touché", value="stop"),
    app_commands.Choice(name="Sortie manuelle", value="manuel"),
])
async def trade_cloturer(
    interaction: discord.Interaction,
    numero: int,
    raison: app_commands.Choice[str],
    prix_sortie: float = None,
):
    await interaction.response.defer(ephemeral=True)
    t = trouver_trade(trades, interaction.user.id, numero)
    if t is None or t["statut"] != "ouvert":
        await interaction.followup.send("Aucun trade ouvert avec ce numéro (voir `/trade liste`).", ephemeral=True)
        return
    if t.get("en_attente"):
        await interaction.followup.send(
            "Ce trade est encore en attente d'entrée. Si l'ordre n'a jamais été exécuté, supprime-le avec `/trade supprimer`.",
            ephemeral=True)
        return
    if raison.value == "manuel" and prix_sortie is not None and not prix_valides(t["paire"], prix_sortie):
        await interaction.followup.send("Prix de sortie incohérent pour cette paire.", ephemeral=True)
        return
    taux = await asyncio.to_thread(get_eurusd) if t["lot"] else None
    try:
        cloturer_trade(t, raison.value, prix_sortie, taux)
    except ValueError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    sauver(FICHIER_TRADES, trades)
    emoji = "🟢" if t["r"] > 0 else ("🔴" if t["r"] < 0 else "⚪")
    ligne = f"{emoji} **Trade n°{t['id']} clôturé** : {t['r']:+.2f} R"
    if t["pnl_eur"] is not None:
        ligne += f" ({t['pnl_eur']:+,.2f} €)"
    elif t["lot"]:
        ligne += " (résultat en € indisponible : taux EUR/USD injoignable)"
    lignes = [ligne, "1 R = le montant que tu risquais sur ce trade (distance entrée-stop)."]
    regle = regle_de(interaction.user.id)
    limite = regle.get("perte_max_jour")
    if limite:
        pnl = pnl_du_jour(trades, interaction.user.id, aujourdhui())
        if pnl <= -limite:
            lignes.append(f"⛔ Ta limite de perte du jour ({limite:,.2f} €) est atteinte ({pnl:+,.2f} €). Tu t'étais fixé de t'arrêter.")
    await interaction.followup.send("\n".join(lignes), ephemeral=True)


@trade_groupe.command(name="liste", description="Affiche tes trades ouverts et les derniers clôturés")
async def trade_liste(interaction: discord.Interaction):
    mes = [t for t in trades if t["user_id"] == interaction.user.id]
    if not mes:
        await interaction.response.send_message("Ton journal est vide. Commence avec `/trade ajouter`.", ephemeral=True)
        return
    ouverts = [t for t in mes if t["statut"] == "ouvert"]
    clos = sorted([t for t in mes if t["statut"] == "clos"], key=lambda t: t["date_cloture"], reverse=True)[:5]
    lignes = []
    if ouverts:
        lignes.append("📂 **Trades ouverts**")
        for t in ouverts:
            c = 5 if t["paire"] == "EURUSD" else 2
            lignes.append(f"• n°{t['id']} {t['paire']} {t['sens']} @ {t['entree']:.{c}f} | SL {t['stop']:.{c}f}"
                          + (f" | TP {t['objectif']:.{c}f}" if t["objectif"] is not None else "")
                          + (f" | {t['lot']:.2f} lot" if t["lot"] else "") + f" | {t['source']}"
                          + (" | ⏳ en attente d'entrée" if t.get("en_attente") else ""))
    if clos:
        if lignes:
            lignes.append("")
        lignes.append("📁 **Derniers clôturés**")
        for t in clos:
            lignes.append(f"• n°{t['id']} {t['paire']} {t['sens']} : {t['r']:+.2f} R | {t['source']}")
    texte = "\n".join(lignes)
    await interaction.response.send_message(texte[:1900], ephemeral=True)


@trade_groupe.command(name="supprimer", description="Supprime un trade de ton journal")
@app_commands.describe(numero="Numéro du trade à supprimer")
async def trade_supprimer(interaction: discord.Interaction, numero: int):
    t = trouver_trade(trades, interaction.user.id, numero)
    if t is None:
        await interaction.response.send_message("Aucun trade avec ce numéro.", ephemeral=True)
        return
    trades.remove(t)
    sauver(FICHIER_TRADES, trades)
    await interaction.response.send_message(f"🗑️ Trade n°{numero} supprimé.", ephemeral=True)


tree.add_command(trade_groupe)


# ---------- /stats ----------

@tree.command(name="stats", description="Statistiques de ton journal : réussite, espérance, drawdown, par source")
@app_commands.describe(source="(facultatif) Ne garder qu'une source, ex : un groupe de signaux", paire="(facultatif) Une seule paire")
@app_commands.choices(paire=PAIRES)
async def stats(interaction: discord.Interaction, source: str = None, paire: app_commands.Choice[str] = None):
    clos = [t for t in trades if t["user_id"] == interaction.user.id and t["statut"] == "clos"]
    titre = "tout ton journal"
    if source:
        clos = [t for t in clos if t["source"].lower() == source.strip().lower()]
        titre = f"source « {source.strip()} »"
    if paire:
        clos = [t for t in clos if t["paire"] == paire.value]
        titre += f" · {paire.value}"
    s = calculer_stats(clos)
    if s is None:
        await interaction.response.send_message("Aucun trade clôturé correspondant. Clôture des trades avec `/trade cloturer`.", ephemeral=True)
        return
    sources = par_source(clos) if not source else None
    await interaction.response.send_message(texte_stats(titre, s, sources)[:1950], ephemeral=True)


# ---------- /sessions ----------

@tree.command(name="sessions", description="Quelles sessions de marché sont ouvertes maintenant (heure de Paris)")
async def sessions(interaction: discord.Interaction):
    await interaction.response.send_message(texte_sessions(maintenant()), ephemeral=True)


# ---------- /prix ----------

@tree.command(name="prix", description="Prix actuel de l'or (XAUUSD) et de l'EURUSD")
@app_commands.describe(paire="(facultatif) Une seule paire")
@app_commands.choices(paire=PAIRES)
async def prix_cmd(interaction: discord.Interaction, paire: app_commands.Choice[str] = None):
    await interaction.response.defer(ephemeral=True)
    paires = [paire.value] if paire else ["XAUUSD", "EURUSD"]
    try:
        prix = await asyncio.to_thread(get_prix, paires)
    except ERREURS_PRIX:
        await interaction.followup.send("Impossible de récupérer le prix pour le moment, réessaie dans un instant.", ephemeral=True)
        return
    lignes = [f"💱 **{p}** : {v:.{chiffres_paire(p)}f}" for p, v in prix.items()]
    if not forex_ouvert(maintenant()):
        lignes.append("🔴 Marché des changes fermé (week-end) : le prix affiché est le dernier connu.")
    lignes.append(libelle_source(paires[0] if len(paires) == 1 else None))
    await interaction.followup.send("\n".join(lignes), ephemeral=True)


# ---------- /alerte ajouter | liste | supprimer ----------

alerte_groupe = app_commands.Group(name="alerte", description="Alertes quand un prix est atteint")


@alerte_groupe.command(name="ajouter", description="Sois prévenu en message privé quand le prix atteint un niveau")
@app_commands.describe(
    paire="XAUUSD ou EURUSD",
    niveau="Prix à surveiller, ex : 3600 ou 1.1750",
    note="(facultatif) Rappel affiché avec l'alerte, ex : zone de vente",
)
@app_commands.choices(paire=PAIRES)
async def alerte_ajouter(interaction: discord.Interaction, paire: app_commands.Choice[str], niveau: float, note: str = None):
    await interaction.response.defer(ephemeral=True)
    nom = paire.value
    if not prix_valides(nom, niveau):
        mini, maxi = PLAGES_PRIX[nom]
        await interaction.followup.send(f"Niveau incohérent pour {nom} (attendu entre {mini:g} et {maxi:g}).", ephemeral=True)
        return
    if len([a for a in alertes_prix if a["user_id"] == interaction.user.id]) >= MAX_ALERTES:
        await interaction.followup.send(f"Tu as déjà {MAX_ALERTES} alertes : supprime-en avec `/alerte supprimer`.", ephemeral=True)
        return
    try:
        actuel = (await asyncio.to_thread(get_prix, [nom]))[nom]
    except (*ERREURS_PRIX, KeyError):
        await interaction.followup.send("Impossible de récupérer le prix actuel pour le moment, réessaie dans un instant.", ephemeral=True)
        return
    sens = sens_alerte(niveau, actuel)
    if sens is None:
        await interaction.followup.send("Le prix est déjà à ce niveau.", ephemeral=True)
        return
    a = creer_alerte(alertes_prix, interaction.user.id, interaction.channel_id, nom, niveau, sens, note)
    sauver(FICHIER_ALERTES, alertes_prix)
    c = chiffres_paire(nom)
    paires_utiles = {x["paire"] for x in alertes_prix} | {t["paire"] for t in trades if t["statut"] == "ouvert"}
    lignes = [
        f"🔔 **Alerte n°{a['id']} créée** : je te préviens en message privé quand **{nom}** passe "
        f"{sens} de **{niveau:.{c}f}** (prix actuel : {actuel:.{c}f}).",
        f"Le prix est relevé environ toutes les {intervalle_min(len(paires_utiles))} secondes : un mouvement très bref "
        "entre deux relevés peut passer inaperçu.",
    ]
    if not forex_ouvert(maintenant()):
        lignes.append("🔴 Le marché est fermé : l'alerte sera surveillée à la réouverture.")
    lignes.append(libelle_source(nom))
    await interaction.followup.send("\n".join(lignes), ephemeral=True)


@alerte_groupe.command(name="liste", description="Affiche tes alertes de prix en cours")
async def alerte_liste(interaction: discord.Interaction):
    mes = [a for a in alertes_prix if a["user_id"] == interaction.user.id]
    if not mes:
        await interaction.response.send_message("Tu n'as aucune alerte de prix. Crée-en une avec `/alerte ajouter`.", ephemeral=True)
        return
    lignes = ["🔔 **Tes alertes de prix**"]
    for a in mes:
        c = chiffres_paire(a["paire"])
        lignes.append(f"• n°{a['id']} {a['paire']} {a['sens']} de {a['niveau']:.{c}f}" + (f" — {a['note']}" if a.get("note") else ""))
    await interaction.response.send_message("\n".join(lignes)[:1900], ephemeral=True)


@alerte_groupe.command(name="supprimer", description="Supprime une alerte (ou toutes)")
@app_commands.describe(numero="Numéro de l'alerte, ou laisse vide pour supprimer toutes tes alertes")
async def alerte_supprimer(interaction: discord.Interaction, numero: int = None):
    avant = len(alertes_prix)
    if numero is None:
        alertes_prix[:] = [a for a in alertes_prix if a["user_id"] != interaction.user.id]
    else:
        alertes_prix[:] = [a for a in alertes_prix if not (a["user_id"] == interaction.user.id and a["id"] == numero)]
    sauver(FICHIER_ALERTES, alertes_prix)
    n = avant - len(alertes_prix)
    await interaction.response.send_message(f"🗑️ {n} alerte(s) supprimée(s)." if n else "Aucune alerte correspondante.", ephemeral=True)


tree.add_command(alerte_groupe)


# ---------- Tableau de bord privé ----------

def nombre_decimal(texte):
    return float(str(texte).strip().replace(",", "."))


def paire_saisie(texte):
    paire = str(texte).strip().upper().replace("/", "")
    if paire not in CONTRATS:
        raise ValueError("Choisis XAUUSD ou EURUSD.")
    return paire


def texte_tableau(user_id):
    mes_trades = [t for t in trades if t["user_id"] == user_id]
    ouverts = sum(t["statut"] == "ouvert" for t in mes_trades)
    mes_alertes = sum(a["user_id"] == user_id for a in alertes_prix)
    clos = [t for t in mes_trades if t["statut"] == "clos"]
    statistiques = calculer_stats(clos)
    regle = regle_de(user_id)
    actif = str(user_id) in signaux
    lignes = ["📊 **Mon tableau de bord**"]
    if regle.get("capital"):
        lignes.append(f"Capital déclaré : {regle['capital']:,.2f} €")
    lignes.append(f"Trades ouverts : **{ouverts}** · Alertes : **{mes_alertes}**")
    lignes.append(f"Journal : **{len(clos)}** trades clos" + (f" · résultat **{statistiques['total_r']:+.2f} R**" if statistiques else ""))
    lignes.append(f"Configurations à regarder : **{'activées' if actif else 'désactivées'}**")
    lignes.append("Appuie sur un bouton ci-dessous. Les réponses restent privées.")
    return "\n".join(lignes)


class AlerteModal(discord.ui.Modal, title="Créer une alerte de prix"):
    paire = discord.ui.TextInput(label="Paire", placeholder="XAUUSD ou EURUSD", max_length=10)
    niveau = discord.ui.TextInput(label="Prix à surveiller", placeholder="Ex. 3700 ou 1,1750", max_length=20)
    note = discord.ui.TextInput(label="Note facultative", required=False, max_length=150)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            paire = paire_saisie(self.paire.value)
            niveau = nombre_decimal(self.niveau.value)
            if not math.isfinite(niveau) or not prix_valides(paire, niveau):
                raise ValueError("Vérifie le prix saisi.")
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        if sum(a["user_id"] == interaction.user.id for a in alertes_prix) >= MAX_ALERTES:
            await interaction.response.send_message("Tu as déjà 20 alertes. Supprime-en avec `/alerte supprimer`.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            actuel = (await asyncio.to_thread(get_prix, [paire]))[paire]
        except ERREURS_PRIX:
            await interaction.followup.send("Cours indisponible pour le moment. Réessaie plus tard.", ephemeral=True)
            return
        sens = sens_alerte(niveau, actuel)
        if sens is None:
            await interaction.followup.send("Le cours est déjà à ce niveau.", ephemeral=True)
            return
        alerte = creer_alerte(alertes_prix, interaction.user.id, interaction.channel_id, paire, niveau, sens, self.note.value)
        sauver(FICHIER_ALERTES, alertes_prix)
        c = chiffres_paire(paire)
        await interaction.followup.send(
            f"🔔 Alerte n°{alerte['id']} créée : {paire} {sens} de {niveau:.{c}f}. "
            "Tu recevras un message privé si le niveau est observé.", ephemeral=True)


class PlanModal(discord.ui.Modal, title="Préparer un trade"):
    paire = discord.ui.TextInput(label="Paire", placeholder="XAUUSD ou EURUSD", max_length=10)
    entree = discord.ui.TextInput(label="Entrée envisagée", max_length=20)
    stop = discord.ui.TextInput(label="Stop loss", max_length=20)
    objectif = discord.ui.TextInput(label="Objectif facultatif", required=False, max_length=20)
    raison = discord.ui.TextInput(label="Pourquoi ce trade ?", required=False, max_length=150)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            paire = paire_saisie(self.paire.value)
            entree, stop = nombre_decimal(self.entree.value), nombre_decimal(self.stop.value)
            objectif = nombre_decimal(self.objectif.value) if (self.objectif.value or "").strip() else None
            valeurs = [entree, stop] + ([objectif] if objectif is not None else [])
            if not all(math.isfinite(v) for v in valeurs) or not prix_valides(paire, *valeurs):
                raise ValueError("Vérifie les prix saisis.")
            sens = valider_niveaux(entree, stop, objectif)
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        c = chiffres_paire(paire)
        lignes = [f"📝 **Plan {paire} {sens}**", f"Entrée {entree:.{c}f} · Stop {stop:.{c}f}"]
        if objectif is not None:
            ratio = ratio_risque_gain(entree, stop, objectif)
            lignes.append(f"Objectif {objectif:.{c}f} · Ratio risque/gain 1:{ratio['ratio']:.2f} (hors frais)")
        regle = regle_de(interaction.user.id)
        if regle.get("capital") and regle.get("risque_max_pct"):
            montant = regle["capital"] * regle["risque_max_pct"] / 100
            lignes.append(f"Risque maximal selon tes règles : {montant:,.2f} €")
        if (self.raison.value or "").strip():
            lignes.append(f"Raison : {discord.utils.escape_markdown(self.raison.value.strip())}")
        lignes.append("Vérifie le spread et les niveaux dans MT5. Ce plan n'ouvre pas de position et n'est pas ajouté au journal.")
        await interaction.response.send_message("\n".join(lignes), ephemeral=True)


class TableauView(discord.ui.View):
    def __init__(self, user_id):
        super().__init__(timeout=1800)
        self.user_id = user_id

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Ouvre ton propre tableau avec `/tableau`.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Préparer un trade", style=discord.ButtonStyle.primary, row=0)
    async def plan(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(PlanModal())

    @discord.ui.button(label="Créer une alerte", style=discord.ButtonStyle.primary, row=0)
    async def creer_alerte_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AlerteModal())

    @discord.ui.button(label="Mes alertes", row=1)
    async def mes_alertes(self, interaction: discord.Interaction, button: discord.ui.Button):
        mes = [a for a in alertes_prix if a["user_id"] == self.user_id]
        lignes = ["🔔 **Alertes actives**"]
        for a in mes:
            c = chiffres_paire(a["paire"])
            lignes.append(f"n°{a['id']} · {a['paire']} {a['sens']} de {a['niveau']:.{c}f}")
        await interaction.response.send_message("\n".join(lignes) if mes else "Aucune alerte active.", ephemeral=True)

    @discord.ui.button(label="Mon journal", row=1)
    async def journal(self, interaction: discord.Interaction, button: discord.ui.Button):
        mes = [t for t in trades if t["user_id"] == self.user_id]
        ouverts = [t for t in mes if t["statut"] == "ouvert"]
        clos = [t for t in mes if t["statut"] == "clos"][-5:]
        lignes = ["📒 **Journal**", f"{len(ouverts)} ouverts · {len(mes) - len(ouverts)} clos"]
        for t in ouverts + clos:
            lignes.append(f"n°{t['id']} · {t['paire']} {t['sens']} · {t['statut']}" + (f" · {t['r']:+.2f} R" if t['r'] is not None else ""))
        lignes.append("Pour ajouter ou clôturer un trade : `/trade ajouter` ou `/trade cloturer`.")
        await interaction.response.send_message("\n".join(lignes)[:1900], ephemeral=True)

    @discord.ui.button(label="Statistiques", row=1)
    async def statistiques(self, interaction: discord.Interaction, button: discord.ui.Button):
        clos = [t for t in trades if t["user_id"] == self.user_id and t["statut"] == "clos"]
        stats = calculer_stats(clos)
        await interaction.response.send_message(texte_stats("tout ton journal", stats, par_source(clos))[:1900] if stats else "Pas encore de trades clôturés.", ephemeral=True)

    @discord.ui.button(label="Cours", row=2)
    async def cours(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        try:
            prix = await asyncio.to_thread(get_prix, ["XAUUSD", "EURUSD"])
        except ERREURS_PRIX:
            await interaction.followup.send("Cours indisponibles pour le moment.", ephemeral=True)
            return
        await interaction.followup.send(
            f"XAUUSD : {prix['XAUUSD']:.2f} · EURUSD : {prix['EURUSD']:.5f}\n{libelle_source()}", ephemeral=True)

    @discord.ui.button(label="Signaux : activer / pause", style=discord.ButtonStyle.success, row=2)
    async def basculer_signaux(self, interaction: discord.Interaction, button: discord.ui.Button):
        cle = str(self.user_id)
        if cle in signaux:
            del signaux[cle]
            message = "🔕 Surveillance des configurations mise en pause."
        else:
            signaux[cle] = {"dernier": {}}
            message = "🔎 Surveillance activée pour XAUUSD et EURUSD. Il faut 32 relevés continus (environ 30 à 70 minutes) avant le premier signal. Garde tes messages privés ouverts."
        sauver(FICHIER_SIGNAUX, signaux)
        await interaction.response.edit_message(content=texte_tableau(self.user_id), view=self)
        await interaction.followup.send(message, ephemeral=True)


@tree.command(name="tableau", description="Ouvre ton tableau de bord privé avec boutons")
async def tableau(interaction: discord.Interaction):
    await interaction.response.send_message(texte_tableau(interaction.user.id), view=TableauView(interaction.user.id), ephemeral=True)


# ---------- /export ----------

@tree.command(name="export", description="Télécharge ton journal en fichier CSV (ouvrable dans Excel)")
async def export(interaction: discord.Interaction):
    mes = [t for t in trades if t["user_id"] == interaction.user.id]
    if not mes:
        await interaction.response.send_message("Ton journal est vide.", ephemeral=True)
        return
    champs = ["id", "paire", "sens", "source", "statut", "entree", "stop", "objectif", "lot",
              "sortie", "raison_sortie", "r", "pnl_eur", "date_ouverture", "date_cloture"]
    tampon = io.StringIO()
    ecrivain = csv.DictWriter(tampon, fieldnames=champs, extrasaction="ignore")
    ecrivain.writeheader()
    ecrivain.writerows(mes)
    fichier = discord.File(io.BytesIO(tampon.getvalue().encode("utf-8-sig")), filename="journal_trades.csv")
    await interaction.response.send_message("📤 Voici ton journal :", file=fichier, ephemeral=True)


# ---------- /aide ----------

@tree.command(name="aide", description="Liste toutes les commandes du bot et à quoi elles servent")
async def aide(interaction: discord.Interaction):
    texte = (
        "📖 **Commandes du bot**\n"
        "**/tableau** : interface privée avec boutons et formulaires (recommandé)\n"
        "**/lot** : lot à saisir pour risquer un montant, avec marge et ratio risque/gain\n"
        "**/marge** : marge nécessaire pour un lot, et lot maximum selon ta marge libre\n"
        "**/regles** : capital, risque max par trade, perte max par jour\n"
        "**/trade ajouter** : note un trade ou un signal à tester (avec sa source)\n"
        "**/trade cloturer** : enregistre le résultat (objectif, stop ou sortie manuelle)\n"
        "**/trade liste** et **/trade supprimer** : gérer ton journal\n"
        "**/stats** : taux de réussite, espérance, pire série, par source\n"
        "**/sessions** : sessions de marché ouvertes (heure de Paris)\n"
        "**/prix** : prix actuel de l'or et de l'EURUSD\n"
        "**/alerte ajouter**, **/alerte liste**, **/alerte supprimer** : alertes quand un prix est atteint\n"
        "Le bot te prévient aussi quand le stop ou l'objectif d'un de tes trades ouverts est atteint. "
        "Dans `/tableau`, tu peux activer les configurations de marché à examiner.\n"
        "**/export** : ton journal en CSV\n\n" + AVERTISSEMENT
    )
    await interaction.response.send_message(texte, ephemeral=True)


async def prevenir(user_id, channel_id, texte):
    """Message privé, ou dans le salon d'origine si les messages privés sont fermés."""
    try:
        utilisateur = await client.fetch_user(user_id)
        await utilisateur.send(texte)
        return True
    except (discord.Forbidden, discord.HTTPException):
        if channel_id is not None:
            salon = client.get_channel(channel_id)
            if salon:
                try:
                    await salon.send(f"<@{user_id}>\n" + texte)
                    return True
                except (discord.Forbidden, discord.HTTPException):
                    pass
    return False


dernier_releve = 0.0


@tasks.loop(seconds=15)
async def surveiller_prix():
    """Relève le prix de temps en temps (seulement si utile et marché ouvert) et prévient quand un niveau est atteint."""
    global dernier_releve
    paires = {a["paire"] for a in alertes_prix} | {t["paire"] for t in trades if t["statut"] == "ouvert"}
    if signaux:
        paires.update(("XAUUSD", "EURUSD"))
    if not paires or not forex_ouvert(maintenant()):
        return
    if time.monotonic() - dernier_releve < intervalle_min(len(paires)):
        return
    dernier_releve = time.monotonic()
    prix = {}
    for paire in sorted(paires):
        try:
            prix.update(await asyncio.to_thread(get_prix, [paire]))
        except ERREURS_PRIX:
            continue
    if not prix:
        return

    if signaux:
        instant = int(time.time())
        nouveaux = False
        for paire, valeur in prix.items():
            nouveaux |= ajouter_releve(historique_prix, paire, valeur, instant)
        if nouveaux:
            sauver(FICHIER_HISTORIQUE, historique_prix)
        for paire in prix:
            configuration = detecter_configuration(historique_prix.get(paire, []), instant)
            if not configuration:
                continue
            c = chiffres_paire(paire)
            sens = configuration["sens"]
            texte = (f"🔎 **{paire} : configuration {sens} à examiner**\n"
                     f"Le cours {configuration['prix']:.{c}f} a franchi pendant deux relevés le "
                     f"{'plus haut' if sens == 'hausse' else 'plus bas'} des 30 relevés précédents "
                     f"({configuration['niveau']:.{c}f}). La moyenne des 10 derniers relevés va dans le même sens "
                     "que celle des 30 derniers.\n"
                     "Regarde le graphique M15 dans MT5 : tendance, niveau, spread, annonce économique et place possible "
                     "du stop. C'est une observation, pas un ordre d'achat ou de vente. " + libelle_source(paire))
            for user_id, parametres in list(signaux.items()):
                cle = f"{paire}:{sens}"
                if instant - parametres.get("dernier", {}).get(cle, 0) < 7200:
                    continue
                if await prevenir(int(user_id), None, texte):
                    parametres.setdefault("dernier", {})[cle] = instant
                    sauver(FICHIER_SIGNAUX, signaux)

    declenchees = [(a, prix[a["paire"]]) for a in alertes_prix if a["paire"] in prix and alerte_atteinte(a, prix[a["paire"]])]
    envoyees = []
    for a, p in declenchees:
        if await prevenir(a["user_id"], a["channel_id"], texte_alerte(a, p)):
            alertes_prix.remove(a)
            envoyees.append(a)
    if envoyees:
        sauver(FICHIER_ALERTES, alertes_prix)

    evenements = evenements_trades(trades, prix)
    for t, genre, p in evenements:
        await prevenir(t["user_id"], None, texte_evenement_trade(t, genre, p))
    if evenements:
        sauver(FICHIER_TRADES, trades)


@client.event
async def on_ready():
    await tree.sync()
    if not surveiller_prix.is_running():
        surveiller_prix.start()
    print(f"Connecté en tant que {client.user}")


if __name__ == "__main__":
    client.run(TOKEN)
