"""Portefeuille virtuel — argent fictif, vrais cours de bourse.

Chaque joueur reçoit un capital fictif de départ. Il achète des titres (actions,
indices, matières premières, cryptos...), peut les revendre, et compare la valeur
de son portefeuille avec les autres dans un classement commun.
Aucune transaction réelle : c'est une simulation ("paper trading").
"""
from datetime import datetime
import hashlib
import hmac
import secrets
import sqlite3
import time

import altair as alt
import pandas as pd
import streamlit as st
import yfinance as yf

DB_PATH = "investissements.db"
CAPITAL_DEPART = 10_000.0  # € fictifs donnés à chaque joueur

MDP_LONGUEUR_MIN = 8
ESSAIS_MAX = 5  # mots de passe faux à la suite avant blocage temporaire
BLOCAGE_SECONDES = 60

# Certaines bourses cotent en sous-unités (pence à Londres, etc.)
SOUS_UNITES = {"GBp": ("GBP", 100), "GBX": ("GBP", 100), "ZAc": ("ZAR", 100), "ILA": ("ILS", 100)}

PERIODES = {"Aujourd'hui": "1d", "5 jours": "5d", "1 mois": "1mo", "6 mois": "6mo", "1 an": "1y", "5 ans": "5y"}
# Précision des points : toutes les 5 min sur la journée, 30 min sur 5 jours, sinon un point par jour/semaine
INTERVALLES = {"1d": "5m", "5d": "30m", "1mo": "1d", "6mo": "1d", "1y": "1d", "5y": "1wk"}

# Colonnes ajoutées par rapport à la première version (migration automatique)
COLONNES_AJOUTEES = {
    "statut": "TEXT NOT NULL DEFAULT 'ouvert'",
    "prix_vente": "REAL",
    "taux_change_vente": "REAL",
    "euros_recuperes": "REAL",
    "date_vente": "TEXT",
}


# ---------------- Base de données ----------------

def get_connexion():
    return sqlite3.connect(DB_PATH, check_same_thread=False)


def initialise_base():
    with get_connexion() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS investissements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pseudo TEXT NOT NULL,
                ticker TEXT NOT NULL,
                nom_affiche TEXT,
                euros_investis REAL NOT NULL,
                prix_investissement REAL NOT NULL,
                devise TEXT NOT NULL,
                taux_change_investissement REAL NOT NULL,
                parts REAL NOT NULL,
                date_investissement TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS joueurs (
                pseudo TEXT PRIMARY KEY,
                sel BLOB NOT NULL,
                empreinte BLOB NOT NULL,
                essais_rates INTEGER NOT NULL DEFAULT 0,
                bloque_jusqua REAL NOT NULL DEFAULT 0,
                date_creation TEXT NOT NULL
            )
        """)
        existantes = {row[1] for row in conn.execute("PRAGMA table_info(investissements)")}
        for colonne, definition in COLONNES_AJOUTEES.items():
            if colonne not in existantes:
                conn.execute(f"ALTER TABLE investissements ADD COLUMN {colonne} {definition}")


def charger_positions():
    with get_connexion() as conn:
        return pd.read_sql("SELECT * FROM investissements", conn)


def enregistrer_achat(pseudo, ticker, nom, euros, prix, devise, taux):
    parts = euros / (prix * taux)
    with get_connexion() as conn:
        conn.execute(
            "INSERT INTO investissements (pseudo, ticker, nom_affiche, euros_investis, "
            "prix_investissement, devise, taux_change_investissement, parts, "
            "date_investissement, statut) VALUES (?,?,?,?,?,?,?,?,?, 'ouvert')",
            (pseudo, ticker, nom, euros, prix, devise, taux, parts, datetime.now().isoformat()),
        )


def enregistrer_vente(id_position, pseudo, prix, taux, euros_recuperes):
    with get_connexion() as conn:
        conn.execute(
            "UPDATE investissements SET statut='vendu', prix_vente=?, taux_change_vente=?, "
            "euros_recuperes=?, date_vente=? WHERE id=? AND pseudo=? AND statut='ouvert'",
            (prix, taux, euros_recuperes, datetime.now().isoformat(), id_position, pseudo),
        )


# ---------------- Comptes joueurs ----------------

def calculer_empreinte(mot_de_passe, sel):
    """Empreinte irréversible : le mot de passe lui-même n'est jamais enregistré."""
    return hashlib.scrypt(mot_de_passe.encode("utf-8"), salt=sel, n=2**14, r=8, p=1)


def creer_compte(pseudo, mot_de_passe):
    """Crée le compte. Renvoie un message d'erreur, ou None si tout va bien."""
    if not pseudo:
        return "Choisissez un pseudo."
    if len(mot_de_passe) < MDP_LONGUEUR_MIN:
        return f"Le mot de passe doit contenir au moins {MDP_LONGUEUR_MIN} caractères."
    with get_connexion() as conn:
        inscrits = {row[0] for row in conn.execute("SELECT pseudo FROM joueurs")}
        anciens = {row[0] for row in conn.execute("SELECT DISTINCT pseudo FROM investissements")}
        # Un joueur d'avant les mots de passe garde son pseudo exact ; sinon on refuse
        # un pseudo qui ne diffère d'un autre que par les majuscules ("eliott" / "Eliott")
        ressemblants = {p.casefold() for p in inscrits | anciens}
        if pseudo in inscrits or (pseudo not in anciens and pseudo.casefold() in ressemblants):
            return "Ce pseudo est déjà pris (respectez les majuscules si vous jouiez déjà)."
        sel = secrets.token_bytes(16)
        try:
            conn.execute(
                "INSERT INTO joueurs (pseudo, sel, empreinte, date_creation) VALUES (?,?,?,?)",
                (pseudo, sel, calculer_empreinte(mot_de_passe, sel), datetime.now().isoformat()),
            )
        except sqlite3.IntegrityError:
            return "Ce pseudo est déjà pris."
    return None


def verifier_connexion(pseudo, mot_de_passe):
    """Renvoie un message d'erreur, ou None si le mot de passe est bon."""
    with get_connexion() as conn:
        compte = conn.execute(
            "SELECT sel, empreinte, bloque_jusqua FROM joueurs WHERE pseudo=?", (pseudo,)
        ).fetchone()
        if compte is None:
            return "Pseudo ou mot de passe incorrect."
        sel, empreinte, bloque_jusqua = compte
        if time.time() < bloque_jusqua:
            return "Trop d'essais ratés. Réessayez dans une minute."
        if hmac.compare_digest(calculer_empreinte(mot_de_passe, sel), empreinte):
            conn.execute("UPDATE joueurs SET essais_rates=0, bloque_jusqua=0 WHERE pseudo=?", (pseudo,))
            return None
        conn.execute("UPDATE joueurs SET essais_rates=essais_rates+1 WHERE pseudo=?", (pseudo,))
        conn.execute(
            "UPDATE joueurs SET essais_rates=0, bloque_jusqua=? WHERE pseudo=? AND essais_rates>=?",
            (time.time() + BLOCAGE_SECONDES, pseudo, ESSAIS_MAX),
        )
    return "Pseudo ou mot de passe incorrect."


# ---------------- Cours de bourse (mis en cache) ----------------

@st.cache_data(ttl=3600, show_spinner=False)
def rechercher_tickers(requete):
    """Renvoie une liste de (symbole, nom, description)."""
    resultats = []
    try:
        for q in yf.Search(requete, max_results=8).quotes:
            symbole = q.get("symbol")
            if not symbole:
                continue
            nom = q.get("shortname") or q.get("longname") or symbole
            details = " · ".join(x for x in (q.get("typeDisp"), q.get("exchDisp")) if x)
            resultats.append((symbole, nom, details))
    except Exception:
        pass
    if not resultats and requete.strip():
        symbole = requete.upper().strip()
        resultats.append((symbole, symbole, "ticker saisi"))
    return resultats


@st.cache_data(ttl=60, show_spinner=False)
def cours(ticker):
    """Dernier cours (prix, devise), converti des sous-unités. None si indisponible."""
    try:
        t = yf.Ticker(ticker)
        h = t.history(period="5d")
    except Exception:
        return None
    if h.empty or h["Close"].dropna().empty:
        return None
    prix = float(h["Close"].dropna().iloc[-1])

    devise = None
    try:
        devise = getattr(t.fast_info, "currency", None)
    except Exception:
        pass
    if not devise:
        try:
            devise = t.info.get("currency")
        except Exception:
            pass
    devise = devise or "USD"

    if devise in SOUS_UNITES:
        devise, diviseur = SOUS_UNITES[devise]
        prix /= diviseur
    return prix, devise


@st.cache_data(ttl=300, show_spinner=False)
def taux_vers_euro(devise):
    if devise == "EUR":
        return 1.0
    try:
        h = yf.Ticker(f"{devise}EUR=X").history(period="5d")
        if not h.empty:
            return float(h["Close"].dropna().iloc[-1])
    except Exception:
        pass
    return None


@st.cache_data(ttl=300, show_spinner=False)
def etat_marche(ticker):
    if ticker.endswith("=F") or ticker.endswith("-USD") or ticker.endswith("-EUR"):
        return "🟢 quasi continue"
    try:
        etat = yf.Ticker(ticker).info.get("marketState", "")
    except Exception:
        return "inconnu"
    return {
        "REGULAR": "🟢 ouverte", "PRE": "🟡 pré-ouverture", "PREPRE": "🟡 pré-ouverture",
        "POST": "🟠 post-clôture", "POSTPOST": "🟠 post-clôture", "CLOSED": "🔴 fermée",
    }.get(etat, "inconnu")


@st.cache_data(ttl=120, show_spinner=False)
def historique(ticker, periode):
    try:
        h = yf.Ticker(ticker).history(period=periode, interval=INTERVALLES.get(periode, "1d"))
    except Exception:
        return pd.DataFrame()
    if h.empty:
        return h
    devise = (cours(ticker) or (None, None))[1]
    h = h[["Close"]].copy()
    # history() renvoie la sous-unité brute : on aligne sur cours()
    try:
        brute = getattr(yf.Ticker(ticker).fast_info, "currency", None)
    except Exception:
        brute = None
    if brute in SOUS_UNITES:
        h["Close"] /= SOUS_UNITES[brute][1]
    h.columns = [f"Cours ({devise})" if devise else "Cours"]
    return h


def prix_en_euros(ticker):
    """(prix, devise, taux) ou None si le cours ou le change est indisponible."""
    c = cours(ticker)
    if c is None:
        return None
    prix, devise = c
    taux = taux_vers_euro(devise)
    if taux is None:
        return None
    return prix, devise, taux


# ---------------- Calculs ----------------

def valoriser(df):
    """Ajoute valeur / gain / gain_pct à chaque position (vendue = valeur réalisée)."""
    df = df.copy()
    valeurs = []
    for _, ligne in df.iterrows():
        if ligne["statut"] == "vendu":
            valeurs.append(ligne["euros_recuperes"])
            continue
        c = cours(ligne["ticker"])
        if c is None:
            valeurs.append(None)
            continue
        prix, devise = c
        taux = taux_vers_euro(devise) or ligne["taux_change_investissement"]
        valeurs.append(ligne["parts"] * prix * taux)
    df["valeur"] = pd.to_numeric(pd.Series(valeurs, index=df.index), errors="coerce")
    df["gain"] = df["valeur"] - df["euros_investis"]
    df["gain_pct"] = df["gain"] / df["euros_investis"] * 100
    return df


def liquidites(df, pseudo):
    p = df[df["pseudo"] == pseudo]
    return CAPITAL_DEPART - p["euros_investis"].sum() + p["euros_recuperes"].fillna(0).sum()


def resume_joueurs(dfv):
    lignes = []
    for pseudo, p in dfv.groupby("pseudo"):
        ouvertes = p[p["statut"] == "ouvert"]
        # Si un cours manque, on garde la mise de départ pour ne pas fausser le total
        valeur_ouverte = ouvertes["valeur"].fillna(ouvertes["euros_investis"]).sum()
        cash = liquidites(dfv, pseudo)
        total = cash + valeur_ouverte
        lignes.append({
            "Joueur": pseudo,
            "Valeur totale (€)": total,
            "Performance (%)": (total / CAPITAL_DEPART - 1) * 100,
            "Liquidités (€)": cash,
            "Positions ouvertes": len(ouvertes),
            "Ventes": int((p["statut"] == "vendu").sum()),
        })
    resume = pd.DataFrame(lignes).sort_values("Valeur totale (€)", ascending=False)
    medailles = ["🥇", "🥈", "🥉"]
    resume.insert(0, "Rang", [medailles[i] if i < 3 else f"{i + 1}" for i in range(len(resume))])
    return resume


def eur(x):
    return f"{x:,.2f} €".replace(",", "\u202f").replace(".", ",")


def message_apres_rerun(texte):
    st.session_state["flash"] = texte
    st.rerun()


def afficher_connexion():
    onglet_connexion, onglet_creation = st.tabs(["🔑 Se connecter", "🆕 Créer un compte"])
    with onglet_connexion, st.form("connexion"):
        pseudo = st.text_input("Pseudo", max_chars=20).strip()
        mdp = st.text_input("Mot de passe", type="password", max_chars=100)
        if st.form_submit_button("Se connecter", type="primary"):
            erreur = verifier_connexion(pseudo, mdp)
            if erreur:
                st.error(erreur)
            else:
                st.session_state["joueur"] = pseudo
                message_apres_rerun(f"👋 Bonjour {pseudo} !")
    with onglet_creation, st.form("creation"):
        pseudo = st.text_input("Pseudo", max_chars=20, placeholder="ex: Eliott").strip()
        mdp = st.text_input(f"Mot de passe ({MDP_LONGUEUR_MIN} caractères minimum)", type="password", max_chars=100)
        mdp2 = st.text_input("Confirmer le mot de passe", type="password", max_chars=100)
        st.caption("Vous jouiez déjà ? Reprenez exactement le même pseudo pour retrouver votre portefeuille.")
        if st.form_submit_button("Créer mon compte", type="primary"):
            erreur = "Les deux mots de passe sont différents." if mdp != mdp2 else creer_compte(pseudo, mdp)
            if erreur:
                st.error(erreur)
            else:
                st.session_state["joueur"] = pseudo
                message_apres_rerun(f"✅ Compte créé. Bienvenue {pseudo} !")


# ---------------- Interface ----------------

st.set_page_config(page_title="Portefeuille virtuel", page_icon="📈", layout="wide")
initialise_base()

st.title("📈 Portefeuille virtuel")
st.caption(
    f"Chaque joueur démarre avec {eur(CAPITAL_DEPART)} fictifs. Cours réels (Yahoo Finance, "
    "parfois avec un léger délai), aucune transaction réelle. Information éducative, "
    "pas un conseil en investissement."
)

if "flash" in st.session_state:
    st.success(st.session_state.pop("flash"))

df = charger_positions()

# Pseudo du joueur connecté (None pour un visiteur) : seule la connexion peut le définir
pseudo = st.session_state.get("joueur")
cash = liquidites(df, pseudo) if pseudo else None
if pseudo:
    c1, c2 = st.columns([4, 1])
    c1.metric(f"Liquidités disponibles de {pseudo}", eur(cash))
    if c2.button("Se déconnecter"):
        del st.session_state["joueur"]
        st.rerun()
else:
    afficher_connexion()

onglet_investir, onglet_portefeuille, onglet_classement, onglet_graphique = st.tabs(
    ["💰 Investir", "💼 Mon portefeuille", "🏆 Classement", "📊 Graphiques"]
)

# ----- Investir -----
with onglet_investir:
    requete = st.text_input(
        "Rechercher une action, un indice, une matière première ou une crypto",
        placeholder="ex: Apple, LVMH, or, pétrole, CAC 40, bitcoin...",
    )

    choix = None
    if requete:
        with st.spinner("Recherche..."):
            resultats = rechercher_tickers(requete)
        options = [f"{nom} ({symb})" + (f" — {det}" if det else "") for symb, nom, det in resultats]
        selection = st.selectbox("Résultat trouvé", options)
        choix = resultats[options.index(selection)]

    infos = None
    if choix:
        with st.spinner("Récupération du cours..."):
            infos = prix_en_euros(choix[0])
        if infos is None:
            st.error("Cours ou taux de change indisponible pour ce titre. Essayez-en un autre.")
        else:
            prix, devise, taux = infos
            c1, c2, c3 = st.columns(3)
            c1.metric("Cours actuel", f"{prix:,.2f} {devise}".replace(",", "\u202f").replace(".", ","))
            c2.metric("Soit en euros", eur(prix * taux))
            c3.metric("Bourse", etat_marche(choix[0]))

    if not pseudo:
        st.info("Connectez-vous en haut pour investir.")
    elif cash < 1:
        st.warning("Vous n'avez plus de liquidités. Vendez une position pour réinvestir.")
    else:
        euros = st.number_input(
            "Montant fictif à investir (€)",
            min_value=1.0, max_value=float(cash), value=min(1000.0, float(cash)), step=100.0,
        )
        if st.button("Investir", type="primary", disabled=infos is None):
            prix, devise, taux = infos
            enregistrer_achat(pseudo, choix[0], choix[1], euros, prix, devise, taux)
            message_apres_rerun(f"✅ {eur(euros)} fictifs investis sur {choix[1]} au cours de {prix:.2f} {devise}.")

# Valorisation commune aux onglets suivants
dfv = valoriser(df) if not df.empty else df

# ----- Mon portefeuille -----
with onglet_portefeuille:
    if not pseudo:
        st.info("Connectez-vous en haut pour voir votre portefeuille.")
    else:
        mes = dfv[dfv["pseudo"] == pseudo] if not dfv.empty else dfv
        ouvertes = mes[mes["statut"] == "ouvert"] if not mes.empty else mes
        valeur_ouverte = ouvertes["valeur"].fillna(ouvertes["euros_investis"]).sum() if not ouvertes.empty else 0.0
        total = cash + valeur_ouverte

        c1, c2, c3 = st.columns(3)
        c1.metric("Valeur totale", eur(total), f"{(total / CAPITAL_DEPART - 1) * 100:+.2f} %")
        c2.metric("Investi en ce moment", eur(valeur_ouverte))
        c3.metric("Liquidités", eur(cash))

        if ouvertes is None or ouvertes.empty:
            st.info("Aucune position ouverte. Allez dans l'onglet « Investir » !")
        else:
            st.subheader("Positions ouvertes")
            for _, pos in ouvertes.sort_values("gain_pct", ascending=False).iterrows():
                with st.container(border=True):
                    a, b, c, d = st.columns([3, 2, 2, 1.3])
                    a.markdown(f"**{pos['nom_affiche'] or pos['ticker']}**  \n`{pos['ticker']}` · "
                               f"depuis le {pos['date_investissement'][:10]}")
                    b.metric("Investi", eur(pos["euros_investis"]))
                    if pd.isna(pos["valeur"]):
                        c.metric("Valeur", "cours indisponible")
                    else:
                        c.metric("Valeur", eur(pos["valeur"]), f"{pos['gain_pct']:+.2f} %")
                    if d.button("Vendre", key=f"vendre_{pos['id']}"):
                        infos_vente = prix_en_euros(pos["ticker"])
                        if infos_vente is None:
                            st.error("Cours indisponible, réessayez dans un instant.")
                        else:
                            prix, devise, taux = infos_vente
                            recupere = pos["parts"] * prix * taux
                            enregistrer_vente(int(pos["id"]), pseudo, prix, taux, recupere)
                            gain = recupere - pos["euros_investis"]
                            message_apres_rerun(
                                f"💸 {pos['nom_affiche'] or pos['ticker']} vendu pour {eur(recupere)} "
                                f"({'+' if gain >= 0 else ''}{eur(gain)})."
                            )

        vendues = mes[mes["statut"] == "vendu"] if not mes.empty else mes
        if not vendues.empty:
            st.subheader("Historique des ventes")
            st.dataframe(
                pd.DataFrame({
                    "Titre": vendues["nom_affiche"].fillna(vendues["ticker"]),
                    "Investi (€)": vendues["euros_investis"],
                    "Récupéré (€)": vendues["euros_recuperes"],
                    "Gain (%)": vendues["gain_pct"],
                    "Acheté le": vendues["date_investissement"].str[:10],
                    "Vendu le": vendues["date_vente"].str[:10],
                }),
                hide_index=True,
                column_config={
                    "Investi (€)": st.column_config.NumberColumn(format="%.2f €"),
                    "Récupéré (€)": st.column_config.NumberColumn(format="%.2f €"),
                    "Gain (%)": st.column_config.NumberColumn(format="%+.2f %%"),
                },
            )

# ----- Classement -----
with onglet_classement:
    if st.button("🔄 Actualiser les cours"):
        cours.clear()
        taux_vers_euro.clear()
        st.rerun()

    if dfv.empty:
        st.info("Personne n'a encore investi. Allez dans l'onglet « Investir » !")
    else:
        st.subheader("Joueurs")
        st.dataframe(
            resume_joueurs(dfv),
            hide_index=True,
            column_config={
                "Valeur totale (€)": st.column_config.NumberColumn(format="%.2f €"),
                "Performance (%)": st.column_config.NumberColumn(format="%+.2f %%"),
                "Liquidités (€)": st.column_config.NumberColumn(format="%.2f €"),
            },
        )

        st.subheader("Meilleurs coups")
        coups = dfv.dropna(subset=["valeur"]).sort_values("gain_pct", ascending=False)
        st.dataframe(
            pd.DataFrame({
                "Joueur": coups["pseudo"],
                "Titre": coups["nom_affiche"].fillna(coups["ticker"]),
                "Statut": coups["statut"].map({"ouvert": "en cours", "vendu": "vendu"}),
                "Investi (€)": coups["euros_investis"],
                "Valeur (€)": coups["valeur"],
                "Gain (%)": coups["gain_pct"],
                "Bourse": [etat_marche(t) if s == "ouvert" else "—"
                           for t, s in zip(coups["ticker"], coups["statut"])],
            }),
            hide_index=True,
            column_config={
                "Investi (€)": st.column_config.NumberColumn(format="%.2f €"),
                "Valeur (€)": st.column_config.NumberColumn(format="%.2f €"),
                "Gain (%)": st.column_config.NumberColumn(format="%+.2f %%"),
            },
        )
        manquants = dfv[(dfv["statut"] == "ouvert") & dfv["valeur"].isna()]
        if not manquants.empty:
            st.caption(f"⚠️ Cours indisponible pour : {', '.join(manquants['ticker'].unique())} "
                       "(comptés à leur prix d'achat en attendant).")

# ----- Graphiques -----
with onglet_graphique:
    tickers = list(df["ticker"].unique()) if not df.empty else []
    if choix and choix[0] not in tickers:
        tickers.insert(0, choix[0])
    if not tickers:
        st.info("Aucun titre à afficher pour l'instant.")
    else:
        noms = dict(zip(df["ticker"], df["nom_affiche"].fillna(df["ticker"]))) if not df.empty else {}
        if choix:
            noms[choix[0]] = choix[1]
        titre = st.selectbox("Titre", tickers, format_func=lambda t: f"{noms.get(t, t)} ({t})")
        periode = st.radio("Période", list(PERIODES), index=0, horizontal=True)
        h = historique(titre, PERIODES[periode])
        if h.empty:
            st.warning("Historique indisponible pour ce titre.")
        else:
            # Ligne du prix d'achat moyen si le joueur détient ce titre
            if pseudo and not df.empty:
                mes = df[(df["pseudo"] == pseudo) & (df["ticker"] == titre) & (df["statut"] == "ouvert")]
                if not mes.empty:
                    pru = (mes["parts"] * mes["prix_investissement"]).sum() / mes["parts"].sum()
                    h["Mon prix d'achat moyen"] = pru
            # Axe vertical ajusté aux prix (sinon il part de 0 et la courbe paraît plate)
            donnees = h.reset_index()
            colonne_date = donnees.columns[0]
            donnees = donnees.melt(colonne_date, var_name="Série", value_name="Prix")
            graphique = alt.Chart(donnees).mark_line().encode(
                x=alt.X(f"{colonne_date}:T", title=None),
                y=alt.Y("Prix:Q", scale=alt.Scale(zero=False), title=None),
                color=alt.Color("Série:N", legend=alt.Legend(orient="bottom", title=None)),
                tooltip=[alt.Tooltip(f"{colonne_date}:T", title="Date", format="%d/%m %H:%M"),
                         "Série:N", alt.Tooltip("Prix:Q", format=".2f")],
            ).interactive()
            st.altair_chart(graphique)
            debut, fin = h.iloc[0, 0], h.iloc[-1, 0]
            if periode == "Aujourd'hui":
                st.caption(f"Séance du {h.index[-1]:%d/%m} (dernière séance si la bourse est fermée aujourd'hui).")
            st.caption(f"Variation sur la période : {(fin / debut - 1) * 100:+.2f} %")
