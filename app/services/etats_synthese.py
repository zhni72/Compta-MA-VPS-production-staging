"""Etats de synthese CGNC : bilan (brut / amortissements / net), ESG, ETIC.

Ces calculs **completent** `services/reporting.py` sans le modifier : ils
reutilisent `reporting.movements`, seule source des montants affiches a l'ecran,
ce qui garantit que les PDF presentent des montants **identiques au centime**
a l'interface.

Reference : **CGNC — Titre I (etats de synthese)** du modele normal :
1. Bilan (actif brut / amortissements / net — passif) ;
2. CPC (compte de produits et charges) — deja calcule par `reporting` ;
3. **ESG** — Etat des Soldes de Gestion (marge brute, valeur ajoutee, EBE,
   resultat d'exploitation, resultat courant, resultat net) ;
4. **ETIC** — Etat des Informations Complementaires (notes annexes).

La presentation retenue est celle du modele CGNC ; elle reste a valider par
l'expert-comptable (CDC GLOBAL, regle permanente n° 2 : aucune donnee fiscale
n'est devinee).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.rates_ma import money
from app.models import FiscalYear
from app.services.reporting import balance_sheet, income_statement, movements

# ---------------------------------------------------------------------------
# Bibliotheques de postes (racines du PCGE) utilisees pour la presentation
# ---------------------------------------------------------------------------
# Familles de charges/produits de l'ESG (racines a 3 chiffres du PCGE marocain).
FAMILLES_ESG: dict[str, str] = {
    "711": "Ventes de marchandises",
    "611": "Achats de marchandises",
    "712": "Ventes de biens et services produits",
    "713": "Variation des stocks de produits",
    "714": "Immobilisations produites",
    "716": "Subventions d'exploitation",
    "718": "Autres produits d'exploitation",
    "612": "Achats de matieres et fournitures consommables",
    "613": "Autres charges externes (locations, entretien, assurances...)",
    "614": "Autres charges externes (transports, honoraires, telecom, banque)",
    "616": "Impots et taxes",
    "617": "Charges de personnel",
    "618": "Autres charges d'exploitation",
    "619": "Dotations d'exploitation",
    "719": "Reprises d'exploitation",
}
# Postes d'actif : (racine, libelle CGNC). Regroupement par racine de compte.
POSTES_ACTIF_IMMOBILISE: tuple[tuple[str, str], ...] = (
    ("21", "Immobilisations en non-valeurs"),
    ("22", "Immobilisations incorporelles"),
    ("23", "Immobilisations corporelles"),
    ("24", "Creances immobilisees"),
    ("25", "Titres immobilises"),
    ("27", "Ecarts de conversion - actif immobilise"),
)
POSTES_STOCKS_ET_CREANCES: tuple[tuple[str, str], ...] = (
    ("31", "Stocks de marchandises"),
    ("37", "Ecarts de conversion - actif circulant"),
    ("345", "Etat - TVA recuperable (creance sur l'Etat)"),
    ("34", "Creances de l'actif circulant"),
    ("35", "Titres et valeurs de placement"),
    ("44", "Soldes debiteurs de tiers a reclasser"),
)
POSTES_TRESORERIE_ACTIF: tuple[tuple[str, str], ...] = (
    ("51", "Tresorerie-actif (banques, caisses, valeurs a encaisser)"),
)
# Postes venant en DEDUCTION de l'actif (presentation CGNC).
POSTES_DEDUCTIONS_ACTIF: tuple[tuple[str, str], ...] = (
    ("28", "Amortissements des immobilisations"),
    ("29", "Provisions pour depreciation des immobilisations"),
    ("391", "Provisions pour depreciation des stocks"),
    ("394", "Provisions pour depreciation des creances"),
    ("395", "Provisions pour depreciation des titres et valeurs de placement"),
    ("39", "Autres provisions pour depreciation de l’actif circulant"),
    ("49", "Comptes de deduction historiques hors PCGE standard - a justifier"),
    ("59", "Provisions pour depreciation de la tresorerie"),
)
POSTES_PASSIF: tuple[tuple[str, str], ...] = (
    ("11", "Capital, primes, reserves et report a nouveau"),
    ("13", "Subventions d'investissement et provisions reglementees"),
    ("14", "Dettes de financement"),
    ("15", "Provisions durables pour risques et charges"),
    ("16", "Comptes de liaison"),
    ("44", "Dettes du passif circulant (fournisseurs, sociales, fiscales)"),
    ("45", "Autres provisions pour risques et charges"),
    ("47", "Ecarts de conversion - passif circulant"),
    ("34", "Soldes crediteurs de tiers a reclasser"),
    ("51", "Tresorerie - soldes crediteurs (decouverts bancaires)"),
    ("55", "Tresorerie (credits de tresorerie et decouverts)"),
)


RACINES_DEDUCTIONS_ACTIF = ("28", "29", "39", "49", "59")

# ---------------------------------------------------------------------------
# Conventions de PRESENTATION (CGNC) : aucun signe brut affiche, aucune valeur
# absolue globale.
# ---------------------------------------------------------------------------
# Un solde comptable est « debiteur positif » (debit - credit). La presentation
# d'un etat de synthese depend de la NATURE du poste et non de son signe :
#   * actif  : montant affiche = solde    (un actif crediteur s'affiche negatif) ;
#   * passif : montant affiche = -solde   (un capital social est positif, un
#     report deficitaire reste negatif et diminue donc reellement les capitaux
#     propres : la compensation CGNC est interdite, `abs()` n'est jamais applique
#     au total d'un cote du bilan).
SENS_DEBIT = "debit"
SENS_CREDIT = "credit"

# Comptes de capitaux propres, subventions, dettes de financement, provisions
# durables, comptes de liaison et ecarts de conversion (11 a 17) : **toujours au
# passif**, meme lorsque le solde est debiteur (report a nouveau deficitaire 119x).
# Un resultat deficitulaire n'est pas un emploi : il ne peut pas figurer a l'actif.
PREFIXES_PASSIF_STABLE = ("11", "13", "14", "15", "16", "17")


# ---------------------------------------------------------------------------
# Aides
# ---------------------------------------------------------------------------
def exercice_clos(db: Session, company_id: int, year: int) -> bool:
    """Vrai si l'exercice est cloture (statut « closed » ou « locked »).

    Sert a apposer la mention « provisoire / brouillon » sur les documents tant
    que l'exercice n'est pas cloture.
    """
    statut = db.execute(
        select(FiscalYear.status).where(
            FiscalYear.company_id == company_id, FiscalYear.year == year
        )
    ).scalar_one_or_none()
    return statut in ("closed", "locked")


def _est_deduction(numero: str) -> bool:
    """Vrai si le compte vient en deduction de l'actif (amortissements, provisions)."""
    return numero[:2] in RACINES_DEDUCTIONS_ACTIF


def montant_presente(solde: Decimal, sens: str) -> Decimal:
    """Montant d'etat de synthese selon la **nature** du poste (aucune valeur absolue).

    ``sens`` vaut `SENS_DEBIT` pour un poste d'actif (solde debiteur positif) et
    `SENS_CREDIT` pour un poste de passif (solde crediteur positif).
    """
    return money(solde if sens == SENS_DEBIT else -solde)


def _postes(
    lignes: list[dict],
    mapping: tuple[tuple[str, str], ...],
    *,
    sens: str = SENS_DEBIT,
) -> list[dict]:
    """Agrege des lignes d'etats par poste (racine de compte).

    Garantit qu'**aucun montant n'est perdu** : les comptes qui ne correspondent a
    aucun poste du modele sont regroupes dans un poste « Autres comptes », ce qui
    permet de reconcilier le PDF avec l'ecran au centime.

    Chaque poste (et chaque compte) porte :
    - ``solde`` : le solde comptable brut (debit - credit), conserve pour les
      controles et la reconciliation ;
    - ``montant`` : le montant **presente** selon la nature du poste
      (`sens`), qui est la seule valeur destinee a l'affichage et aux PDF ;
    - ``sens`` : `debit` (actif) ou `credit` (passif).
    """
    postes: list[dict] = []
    utilises: set[str] = set()

    def _poste(racine: str, libelle: str, comptes: list[dict]) -> dict:
        solde = money(sum((l["solde"] for l in comptes), Decimal("0")))
        return {
            "racine": racine,
            "libelle": libelle,
            "sens": sens,
            "solde": solde,
            "montant": montant_presente(solde, sens),
            "comptes": [
                {
                    "compte": l["account_number"],
                    "libelle": l["label"],
                    "solde": l["solde"],
                    "montant": montant_presente(l["solde"], sens),
                }
                for l in comptes
            ],
        }

    for racine, libelle in mapping:
        comptes = [
            l
            for l in lignes
            if l["account_number"].startswith(racine)
            and l["account_number"] not in utilises
        ]
        if not comptes:
            continue
        utilises.update(l["account_number"] for l in comptes)
        postes.append(_poste(racine, libelle, comptes))
    autres = [l for l in lignes if l["account_number"] not in utilises]
    if autres:
        postes.append(_poste("", "Autres comptes", autres))
    return postes


def _total(lignes: list[dict]) -> Decimal:
    """Somme des soldes (deja arrondis) : aucun arrondi supplementaire."""
    return money(sum((l["solde"] for l in lignes), Decimal("0")))



# ---------------------------------------------------------------------------
# 3. ESG — Etat des Soldes de Gestion (CGNC, modele normal)
# ---------------------------------------------------------------------------
def etat_soldes_gestion(
    db: Session, company_id: int, date_from: date, date_to: date
) -> dict:
    """ESG : marge brute, valeur ajoutee, EBE et resultats (exploitation, courant, net).

    Formules appliquees (CGNC, modele normal) ::

        Marge brute             = Ventes de marchandises (711) - Achats de marchandises (611)
        Valeur ajoutee          = Marge brute + (712 + 713 + 714 + 716 + 718)
                                  - (612 + 613 + 614)
        EBE                     = Valeur ajoutee - (616 + 617)
        Resultat d'exploitation = EBE - (618 + 619) + 719
        Resultat courant        = Resultat d'exploitation + (73x) - (63x)
        Resultat net            = Resultat courant + (75x) - (65x) - (67x)

    Le resultat net est **reconcilie avec le CPC** (`coherent_avec_cpc`) : les deux
    etats doivent afficher le meme resultat.
    """
    lignes = [
        l
        for l in movements(db, company_id, date_from, date_to)
        if l["account_class"] in (6, 7)
    ]
    familles: dict[str, Decimal] = {}
    for ligne in lignes:
        famille = ligne["account_number"][:3]
        # Classe 6 : charge positive. Classe 7 : produit positif (solde crediteur).
        montant = ligne["solde"] if ligne["account_class"] == 6 else -ligne["solde"]
        familles[famille] = familles.get(famille, Decimal("0")) + montant
    familles = {cle: money(valeur) for cle, valeur in familles.items()}

    def groupe(*racines: str) -> Decimal:
        """Somme des familles commencant par l'une des racines (2 ou 3 chiffres)."""
        return money(
            sum(
                (
                    valeur
                    for famille, valeur in familles.items()
                    if famille.startswith(racines)
                ),
                Decimal("0"),
            )
        )

    marge_brute = money(groupe("711") - groupe("611"))
    valeur_ajoutee = money(
        marge_brute
        + groupe("712")
        + groupe("713")
        + groupe("714")
        + groupe("716")
        + groupe("718")
        - groupe("612")
        - groupe("613")
        - groupe("614")
    )
    ebe = money(valeur_ajoutee - groupe("616") - groupe("617"))
    resultat_exploitation = money(ebe - groupe("618") - groupe("619") + groupe("719"))
    resultat_courant = money(resultat_exploitation + groupe("73") - groupe("63"))
    resultat_net = money(resultat_courant + groupe("75") - groupe("65") - groupe("67"))
    cpc = income_statement(db, company_id, date_from, date_to)

    return {
        "company_id": company_id,
        "date_from": date_from,
        "date_to": date_to,
        "familles": familles,
        "marge_brute": marge_brute,
        "valeur_ajoutee": valeur_ajoutee,
        "ebe": ebe,
        "resultat_exploitation": resultat_exploitation,
        "resultat_courant": resultat_courant,
        "resultat_net": resultat_net,
        "resultat_cpc": cpc["resultat"],
        "coherent_avec_cpc": resultat_net == cpc["resultat"],
        "soldes": [
            ("Marge brute sur marchandises", marge_brute),
            ("Valeur ajoutee", valeur_ajoutee),
            ("Excedent brut d'exploitation (EBE)", ebe),
            ("Resultat d'exploitation", resultat_exploitation),
            ("Resultat courant", resultat_courant),
            ("Resultat net de l'exercice", resultat_net),
        ],
    }



# ---------------------------------------------------------------------------
# 2. CPC detaille — resultat avant impot, impot, resultat net, comparatif N-1
# ---------------------------------------------------------------------------
def cpc_detaille(
    db: Session, company_id: int, date_from: date, date_to: date
) -> dict:
    """CPC detaille (ANO-DEMO-005) : meme moteur que l'ecran et le PDF.

    Reutilise `reporting.income_statement` (aucune regle dupliquee) et ajoute :
    - le resultat avant impot (resultat net + impot sur les resultats, 67x) ;
    - l'impot sur les resultats constate (famille 670/671) ;
    - le comparatif N-1 (memes bornes decalees d'un an), lorsque l'exercice
      precedent porte des mouvements ; sinon `comparatif_n_1` vaut None avec
      une mention explicite (aucune valeur inventee).
    """
    cpc = income_statement(db, company_id, date_from, date_to)
    lignes = movements(db, company_id, date_from, date_to)
    impot = money(
        sum(
            (l["solde"] for l in lignes if l["account_number"].startswith("67")),
            Decimal("0"),
        )
    )
    resultat_avant_impot = money(cpc["resultat"] + impot)

    precedent_debut = date(date_from.year - 1, date_from.month, date_from.day)
    try:
        precedent_fin = date(date_to.year - 1, date_to.month, date_to.day)
    except ValueError:  # 29 fevrier -> 28 fevrier de l'annee precedente
        precedent_fin = date(date_to.year - 1, date_to.month, 28)
    lignes_n_1 = movements(db, company_id, precedent_debut, precedent_fin)
    comparatif = None
    if any(l["account_class"] in (6, 7) for l in lignes_n_1):
        cpc_n_1 = income_statement(db, company_id, precedent_debut, precedent_fin)
        impot_n_1 = money(
            sum(
                (
                    l["solde"]
                    for l in lignes_n_1
                    if l["account_number"].startswith("67")
                ),
                Decimal("0"),
            )
        )
        comparatif = {
            "exercice": date_from.year - 1,
            "date_from": precedent_debut,
            "date_to": precedent_fin,
            "total_produits": cpc_n_1["total_produits"],
            "total_charges": cpc_n_1["total_charges"],
            "resultat_avant_impot": money(cpc_n_1["resultat"] + impot_n_1),
            "impot_sur_resultats": impot_n_1,
            "resultat_net": cpc_n_1["resultat"],
        }

    return {
        **cpc,
        "impot_sur_resultats": impot,
        "resultat_avant_impot": resultat_avant_impot,
        "resultat_net": cpc["resultat"],
        "comparatif_n_1": comparatif,
        "mention_comparatif": (
            None
            if comparatif is not None
            else "Exercice precedent sans mouvements de gestion (classes 6 et 7)."
        ),
    }


# ---------------------------------------------------------------------------
# CAF — capacite d'autofinancement et autofinancement (CGNC, methode additive)
# ---------------------------------------------------------------------------
# Racines retenues et exclues (CGNC, R05) : sont exclues les dotations et
# reprises relatives aux actifs et passifs circulants, y compris la
# tresorerie (sinon double comptage avec la variation du BFG dans le tableau
# de financement), ainsi que les transferts de charges (7197/7397/7597 : ni
# dotations ni reprises). Les reprises sur subventions d'investissement
# (7577/7578) sont retranchees. La racine 6396, symetrique de 7396, est
# exclue par prudence (absente du plan actuel).
DOTATIONS_CAF_INCLUSES = ("619", "639", "659")
DOTATIONS_CAF_EXCLUES = ("6196", "6394", "6396", "65957", "65963")
REPRISES_CAF_INCLUSES = ("719", "739", "759", "757")
REPRISES_CAF_EXCLUES = (
    "7196",
    "7197",
    "7394",
    "7396",
    "7397",
    "75957",
    "75963",
    "7597",
)


def capacite_autofinancement(
    db: Session,
    company_id: int,
    date_from: date,
    date_to: date,
    esg: dict | None = None,
) -> dict:
    """CAF et autofinancement (ANO-DEMO-006, R05), sans formule simplifiee.

    Methode additive du CGNC, resultat net repris de l'ESG (meme source) ::

        CAF = resultat net
              + dotations (619, 639, 659) hors circulant et tresorerie
              - reprises (719, 739, 759, 757) hors circulant, transferts et
                tresorerie (subventions d'investissement incluses)
              + valeurs nettes d'amortissement des immos cedees (651)
              - produits des cessions d'immobilisations (751)

        Autofinancement = CAF - distributions de l'exercice constatees au
        credit du compte 4465 « Associes - dividendes a payer ».

    Chaque retraitement est restitue (libelle, montant signe) et les montants
    exclus sont restitues en memoire : aucun montant n'est ignore ni devine.
    Sans distribution constatee, l'autofinancement egale la CAF (mention
    explicite).
    """
    esg = esg if esg is not None else etat_soldes_gestion(
        db, company_id, date_from, date_to
    )
    lignes = movements(db, company_id, date_from, date_to)

    def agrege(racines_inclues: tuple[str, ...], racines_exclues: tuple[str, ...],
               classe: int) -> tuple[Decimal, Decimal]:
        retenu = Decimal("0")
        exclu = Decimal("0")
        for ligne in lignes:
            if ligne["account_class"] != classe:
                continue
            if not ligne["account_number"].startswith(racines_inclues):
                continue
            montant = (
                ligne["solde"] if classe == 6 else -ligne["solde"]
            )
            if ligne["account_number"].startswith(racines_exclues):
                exclu += montant
            else:
                retenu += montant
        return money(retenu), money(exclu)

    dotations, dotations_exclues = agrege(
        DOTATIONS_CAF_INCLUSES, DOTATIONS_CAF_EXCLUES, 6
    )
    reprises, reprises_exclues = agrege(
        REPRISES_CAF_INCLUSES, REPRISES_CAF_EXCLUES, 7
    )
    vna_cedees, _ = agrege(("651",), (), 6)
    produits_cession, _ = agrege(("751",), (), 7)
    resultat_net: Decimal = esg["resultat_net"]
    caf = money(resultat_net + dotations - reprises + vna_cedees - produits_cession)

    lignes_4465 = movements(db, company_id, date_from, date_to, prefix="4465")
    distributions = money(sum((l["credit"] for l in lignes_4465), Decimal("0")))
    autofinancement = money(caf - distributions)

    return {
        "company_id": company_id,
        "date_from": date_from,
        "date_to": date_to,
        "resultat_net": resultat_net,
        "dotations": dotations,
        "reprises": reprises,
        "dotations_exclues": dotations_exclues,
        "reprises_exclues": reprises_exclues,
        "vna_cedees": vna_cedees,
        "produits_cession": produits_cession,
        "caf": caf,
        "distributions": distributions,
        "autofinancement": autofinancement,
        "retraitements": [
            ("Resultat net de l'exercice", resultat_net),
            ("+ Dotations (619, 639, 659 hors circulant)", dotations),
            ("- Reprises (719, 739, 759, 757 hors circulant et transferts)", money(-reprises)),
            ("+ VNA des immobilisations cedees (651)", vna_cedees),
            ("- Produits des cessions d'immobilisations (751)", money(-produits_cession)),
        ],
        "memoire_exclusions": [
            ("Memoire - dotations circulant exclues de la CAF", dotations_exclues),
            ("Memoire - reprises et transferts exclus de la CAF", reprises_exclues),
        ],
        "mention_distributions": (
            "Distributions constatees au credit du compte 4465."
            if distributions != 0
            else "Aucune distribution constatee au 4465 sur la periode."
        ),
    }


# ---------------------------------------------------------------------------
# 1. Bilan — presentation CGNC en brut / amortissements / net
# ---------------------------------------------------------------------------
# Postes reglementaires du passif (modele normal CGNC) : (racines, libelle).
POSTES_CAPITAUX_PROPRES = (
    (("1111", "1112", "1117"), "Capital social ou personnel"),
    (("1119",), "Moins : actionnaires, capital souscrit non appele"),
    (("112",), "Primes d'emission, de fusion et d'apport"),
    (("113",), "Ecarts de reevaluation"),
    (("114",), "Reserve legale"),
    (("115",), "Autres reserves"),
    (("116",), "Report a nouveau"),
    (("118",), "Resultats nets en instance d'affectation"),
)
# Les soldes contraires des tiers sont ventiles par nature, sans compensation
# entre comptes individuels. Les comptes collectifs non auxiliairises ne
# permettent pas de prouver la non-compensation entre tiers.
POSTES_PASSIF_CIRCULANT = (
    (("441", "341"), "Fournisseurs et comptes rattaches"),
    (("442", "342"), "Clients crediteurs et avances recues"),
    (("443", "343"), "Personnel"),
    (("444",), "Organismes sociaux"),
    (("445", "345"), "Etat"),
    (("446", "346"), "Comptes d'associes"),
    (("448", "348"), "Autres creanciers"),
    (("449", "349"), "Comptes de regularisation - passif"),
    (("45",), "Autres provisions pour risques et charges"),
    (("47",), "Ecarts de conversion - passif circulant"),
)


def _somme(lignes: list[dict], racines: str | tuple[str, ...], sens: str) -> Decimal:
    """Somme **presentee** des lignes dont le compte commence par `racines`."""
    total = Decimal("0")
    for ligne in lignes:
        if ligne["account_number"].startswith(racines):
            total += montant_presente(ligne["solde"], sens)
    return money(total)


def _classer_bilan(lignes: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """Classement par nature; bascule de sens seulement pour tiers et banques."""
    actif, deductions, passif = [], [], []
    for ligne in lignes:
        classe = ligne["account_class"]
        if classe not in (1, 2, 3, 4, 5):
            continue
        numero, solde = ligne["account_number"], ligne["solde"]
        if _est_deduction(numero):
            deductions.append(ligne)
        elif numero.startswith(("34", "44")):
            (actif if solde > 0 or (solde == 0 and numero.startswith("34")) else passif).append(ligne)
        elif numero.startswith(("514", "554")):
            (actif if solde > 0 or (solde == 0 and numero.startswith("514")) else passif).append(ligne)
        elif classe in (1, 4) or numero.startswith("55"):
            passif.append(ligne)
        else:
            actif.append(ligne)
    return actif, deductions, passif


def _amortissements_de(deductions: list[dict], racine: str) -> Decimal:
    return _somme(deductions, ("28" + racine[1:2], "29" + racine[1:2]), SENS_CREDIT)


def _structure_actif(actif: list[dict], deductions: list[dict]) -> tuple[list[dict], dict]:
    """Rubriques fixes, rapprochement exhaustif des comptes et provisions."""
    lignes: list[dict] = []
    utilises, deductions_utilisees = set(), set()
    def ajouter(niveau, identifiant, libelle, brut=None, amort=None):
        lignes.append({"niveau": niveau, "id": identifiant, "libelle": libelle,
                       "brut": brut, "amortissements": amort,
                       "net": None if brut is None else money(brut - (amort or Decimal(0)))})
    def poste(identifiant, libelle, racines, amort_racines=()):
        b = _somme(actif, racines, SENS_DEBIT)
        a = _somme(deductions, amort_racines, SENS_CREDIT)
        utilises.update(l["account_number"] for l in actif if l["account_number"].startswith(racines))
        deductions_utilisees.update(l["account_number"] for l in deductions if l["account_number"].startswith(amort_racines))
        ajouter(1, identifiant, libelle, b, a)
        return b, a
    def masse(identifiant, titre, total, postes):
        ajouter(0, identifiant, titre)
        valeurs = [poste(*p) for p in postes]
        b = money(sum((v[0] for v in valeurs), Decimal(0)))
        a = money(sum((v[1] for v in valeurs), Decimal(0)))
        ajouter(2, identifiant + "_total", total, b, a)
        return b, a
    immo = masse("immo", "ACTIF IMMOBILISE", "TOTAL ACTIF IMMOBILISE (I)", (
        ("non_valeurs", "Immobilisations en non-valeurs", ("21",), ("281",)),
        ("incorporelles", "Immobilisations incorporelles", ("22",), ("282", "292")),
        ("corporelles", "Immobilisations corporelles", ("23",), ("283", "293")),
        ("financieres", "Immobilisations financieres", ("24", "25"), ("294", "295")),
        ("conversion_immo", "Ecarts de conversion - actif immobilise", ("27",), ()),
    ))
    circ = masse("circ", "ACTIF CIRCULANT (hors tresorerie)", "TOTAL ACTIF CIRCULANT (II)", (
        ("stocks", "Stocks", ("31",), ("391",)),
        ("fournisseurs_deb", "Fournisseurs debiteurs, avances et acomptes", ("341", "441"), ("3941",)),
        ("clients", "Clients et comptes rattaches", ("342", "442"), ("3942",)),
        ("personnel", "Personnel", ("343", "443"), ("3943",)),
        ("etat", "Etat", ("345", "445"), ()),
        ("associes", "Comptes d'associes", ("346", "446"), ("3946",)),
        ("autres_deb", "Autres debiteurs", ("348", "448", "444"), ("3948",)),
        ("regularisation", "Comptes de regularisation - actif", ("349", "449"), ()),
        ("tvp", "Titres et valeurs de placement", ("35",), ("395",)),
        ("conversion_circ", "Ecarts de conversion - actif circulant", ("37",), ()),
    ))
    treso = masse("treso", "TRESORERIE-ACTIF", "TOTAL TRESORERIE-ACTIF (III)", (
        ("valeurs", "Cheques et valeurs a encaisser", ("511",), ()),
        ("banques", "Banques, T.G. et C.C.P.", ("514", "554"), ()),
        ("caisses", "Caisses, regies d'avances et accreditifs", ("516",), ()),
        ("provisions_treso", "Provisions de tresorerie - a ventiler (59)", (), ("59",)),
    ))
    total_brut = _somme(actif, "", SENS_DEBIT)
    total_amort = _somme(deductions, "", SENS_CREDIT)
    non_ventiles = sorted({l["account_number"] for l in actif if l["solde"] and l["account_number"] not in utilises} |
                          {l["account_number"] for l in deductions if l["solde"] and l["account_number"] not in deductions_utilisees})
    reste_b = money(total_brut - sum((v[0] for v in (immo, circ, treso)), Decimal(0)))
    reste_a = money(total_amort - sum((v[1] for v in (immo, circ, treso)), Decimal(0)))
    # Ligne de rapprochement fixe, hors modele officiel; empeche de cacher un compte.
    ajouter(1, "non_ventiles_actif", "Comptes non ventiles - a justifier (hors modele)", reste_b, reste_a)
    ajouter(2, "actif_total", "TOTAL GENERAL ACTIF (I + II + III)", total_brut, total_amort)
    return lignes, {"total_actif_brut": total_brut, "total_amortissements": total_amort,
                    "total_actif_net": money(total_brut - total_amort), "non_ventiles_actif": non_ventiles}


def _structure_passif(passif: list[dict], resultat: Decimal, *, report_119: Decimal | None = None) -> tuple[list[dict], dict]:
    lignes = []
    utilises = set()
    def ajouter(niveau, identifiant, libelle, montant=None):
        lignes.append({"niveau": niveau, "id": identifiant, "libelle": libelle, "montant": montant})
    def poste(identifiant, libelle, racines):
        montant = _somme(passif, racines, SENS_CREDIT)
        utilises.update(l["account_number"] for l in passif if l["account_number"].startswith(racines))
        ajouter(1, identifiant, libelle, montant)
        return montant
    ajouter(0, "financement", "FINANCEMENT PERMANENT")
    for racines, libelle in POSTES_CAPITAUX_PROPRES:
        poste("cp_" + racines[0], libelle, racines)
    solde_119 = _somme(passif, "119", SENS_CREDIT)
    comptes_119 = [l["account_number"] for l in passif if l["account_number"].startswith("119") and l["solde"]]
    utilises.update(l["account_number"] for l in passif if l["account_number"].startswith("119"))
    report = report_119 if report_119 is not None else money(0)
    ajouter(1, "report_119", "Resultat anterieur reporte au 119 (avant affectation)", report)
    ajouter(1, "solde_119", "Solde 119 non justifie - a rapprocher", money(solde_119 - report))
    ajouter(1, "resultat", "RESULTAT NET DE L'EXERCICE (CPC)", resultat)
    total_cp = money(_somme(passif, "11", SENS_CREDIT) + resultat)
    autres_cp = [l for l in passif if l["account_number"].startswith("11") and l["account_number"] not in utilises]
    ajouter(1, "cp_non_ventile", "Autres comptes 11 non ventiles - a justifier", _somme(autres_cp, "", SENS_CREDIT))
    ajouter(2, "cp_total", "TOTAL CAPITAUX PROPRES", total_cp)
    financement = [poste("fin_" + r[0], label, r) for r, label in (
        (("131",), "Subventions d'investissement"), (("135",), "Provisions reglementees"),
        (("141",), "Emprunts obligataires"), (("148",), "Autres dettes de financement"),
        (("151",), "Provisions pour risques"), (("155",), "Provisions pour charges"),
        (("16",), "Comptes de liaison - a justifier selon le dossier"), (("17",), "Ecarts de conversion - passif"),
    )]
    total_fin = money(total_cp + sum(financement, Decimal(0)))
    ajouter(2, "fin_total", "TOTAL FINANCEMENT PERMANENT (I)", total_fin)
    ajouter(0, "passif_circ", "PASSIF CIRCULANT (hors tresorerie)")
    total_circ = money(sum((poste("circ_" + r[0], label, r) for r, label in POSTES_PASSIF_CIRCULANT), Decimal(0)))
    ajouter(2, "passif_circ_total", "TOTAL PASSIF CIRCULANT (II)", total_circ)
    ajouter(0, "passif_treso", "TRESORERIE-PASSIF")
    total_treso = money(sum((poste("treso_" + r[0], label, r) for r, label in (
        (("552",), "Credits d'escompte"), (("553",), "Credits de tresorerie"), (("514", "554"), "Banques (soldes crediteurs)"),
    )), Decimal(0)))
    ajouter(2, "passif_treso_total", "TOTAL TRESORERIE-PASSIF (III)", total_treso)
    autres = [l for l in passif if l["account_number"] not in utilises and not l["account_number"].startswith("11")]
    reste = _somme(autres, "", SENS_CREDIT)
    ajouter(1, "non_ventiles_passif", "Comptes non ventiles - a justifier (hors modele)", reste)
    total_general = money(total_fin + total_circ + total_treso + reste)
    ajouter(2, "passif_total", "TOTAL GENERAL PASSIF", total_general)
    return lignes, {"total_capitaux_propres": total_cp, "total_financement_permanent": total_fin,
                    "total_passif_circulant": total_circ, "total_tresorerie_passif": total_treso,
                    "total_passif": money(total_general - resultat), "total_general_passif": total_general,
                    "non_ventiles_passif": sorted(l["account_number"] for l in autres + autres_cp if l["solde"]),
                    "solde_119_a_justifier": money(solde_119 - report),
                    "comptes_119_a_justifier": comptes_119 if report_119 is None else []}


def _report_119_justifie(db: Session, company_id: int, date_from: date, date_to: date, passif: list[dict]) -> Decimal | None:
    """Seul un AN valide permet d'identifier le report; ne devine pas sa nature."""
    from app.models import ENTRY_STATUS_VALIDATED
    from app.services.closing import a_nouveaux_existent
    if not any(l["account_number"].startswith("119") and l["solde"] for l in passif):
        return money(0)
    ouverture = a_nouveaux_existent(db, company_id, date_from.year)
    if ouverture is None or ouverture.status != ENTRY_STATUS_VALIDATED or not date_from <= ouverture.entry_date <= date_to:
        return None
    init = {}
    for l in ouverture.lines:
        if l.account_number.startswith("119"):
            init[l.account_number] = init.get(l.account_number, Decimal(0)) + money(l.credit - l.debit)
    soldes = {l["account_number"]: -l["solde"] for l in passif if l["account_number"].startswith("119") and l["solde"]}
    # Solde repris non augmente et de meme signe. Tout autre cas reste a justifier.
    if any(n not in init or not (min(Decimal(0), init[n]) <= v <= max(Decimal(0), init[n])) for n,v in soldes.items()):
        return None
    return money(sum(soldes.values(), Decimal(0)))


def _structure_bilan(
    actif: list[dict], deductions: list[dict], passif: list[dict], resultat: Decimal,
    *, report_119: Decimal | None = None,
) -> dict:
    """Structure reglementaire complete (actif + passif) d'un exercice."""
    lignes_actif, totaux_actif = _structure_actif(actif, deductions)
    lignes_passif, totaux_passif = _structure_passif(passif, resultat, report_119=report_119)
    return {
        "actif": lignes_actif,
        "passif": lignes_passif,
        **totaux_actif,
        **totaux_passif,
    }


def bilan_normal(
    db: Session,
    company_id: int,
    date_from: date,
    date_to: date,
    *,
    comparatif: bool = True,
) -> dict:
    """Bilan CGNC presente en **brut / amortissements et provisions / net**.

    Le classement des comptes suit leur **nature** (`_classer_bilan`) : actif,
    amortissements et provisions en deduction, passif. Les montants affiches sont
    les montants **presentes** (`montant`) et non les soldes bruts signes : un
    capital social de 150 000 DH s'affiche +150 000, un report deficitaire
    s'affiche negatif en diminution des capitaux propres (CGNC, non compensation).

    Deux presentations sont produites a partir de la **meme** source de donnees
    (`reporting.movements`) :

    * ``actif`` / ``deductions`` / ``passif`` : etat interne detaille (postes et
      comptes), utilise pour la reconciliation au centime ;
    * ``actif_reglementaire`` / ``passif_reglementaire`` : tableau du **modele
      normal CGNC** (rubriques, brut / amortissements / net, exercice N et N-1).

    Le comparatif N-1 n'est calcule que si l'exercice precedent porte des
    mouvements : aucune donnee n'est inventee (`comparatif["disponible"]`).
    """
    lignes = movements(db, company_id, date_from, date_to)
    ecran = balance_sheet(db, company_id, date_from, date_to)
    cpc = income_statement(db, company_id, date_from, date_to)

    actif_brut, deductions, passif = _classer_bilan(lignes)

    postes_actif = _postes(
        actif_brut,
        POSTES_ACTIF_IMMOBILISE + POSTES_STOCKS_ET_CREANCES + POSTES_TRESORERIE_ACTIF,
        sens=SENS_DEBIT,
    )
    postes_deductions = _postes(deductions, POSTES_DEDUCTIONS_ACTIF, sens=SENS_CREDIT)
    postes_passif = _postes(passif, POSTES_PASSIF, sens=SENS_CREDIT)

    total_actif_brut = _somme(actif_brut, "", SENS_DEBIT)
    total_deductions = _somme(deductions, "", SENS_CREDIT)
    total_passif = _somme(passif, "", SENS_CREDIT)
    resultat = cpc["resultat"]
    actif_net = money(total_actif_brut - total_deductions)

    structure = _structure_bilan(actif_brut, deductions, passif, resultat,
        report_119=_report_119_justifie(db, company_id, date_from, date_to, passif))
    comparatif = _comparatif_bilan(db, company_id, date_from, date_to) if comparatif else {
        "disponible": False, "exercice": None, "structure": None, "mention": "Comparatif non demande."}
    if comparatif["disponible"] and comparatif["structure"] is not None:
        precedente = comparatif["structure"]
        for cote, champ, champ_precedent in (("actif", "net", "net_precedent"), ("passif", "montant", "montant_precedent")):
            index = {ligne["id"]: ligne[champ] for ligne in precedente[cote]}
            for courant in structure[cote]:
                courant[champ_precedent] = index.get(courant["id"])
    else:
        for courant in structure["actif"]:
            courant["net_precedent"] = None
        for courant in structure["passif"]:
            courant["montant_precedent"] = None

    # Le CPC est le solde des classes 6/7. Le rapprochement des 119 avec les
    # a-nouveaux constitue un controle de provenance, non une preuve de doublon.
    resultat_en_119 = _somme(passif, "119", SENS_CREDIT)
    # Un montant egal ne prouve pas un double comptage. Les soldes 119 non
    # justifies par les AN doivent rester signales, jamais elimines du bilan.
    double_comptage = bool(structure["comptes_119_a_justifier"])

    return {
        "company_id": company_id,
        "date_from": date_from,
        "date_to": date_to,
        "actif": postes_actif,
        "deductions": postes_deductions,
        "passif": postes_passif,
        "total_actif_brut": total_actif_brut,
        "total_deductions": total_deductions,
        "actif_net": actif_net,
        "total_passif": total_passif,
        "resultat_exercice": resultat,
        "total_passif_avec_resultat": money(total_passif + resultat),
        "equilibre": actif_net == money(total_passif + resultat),
        # Presentation reglementaire (modele normal CGNC) :
        "actif_reglementaire": structure["actif"],
        "passif_reglementaire": structure["passif"],
        "total_actif_net_reglementaire": structure["total_actif_net"],
        "total_general_passif": structure["total_general_passif"],
        "total_capitaux_propres": structure["total_capitaux_propres"],
        "comparatif": {
            "disponible": comparatif["disponible"],
            "exercice": comparatif["exercice"],
            "mention": comparatif["mention"],
        },
        "controles": {
            "amortissements_au_passif": sorted(
                ligne["account_number"]
                for ligne in passif
                if _est_deduction(ligne["account_number"])
            ),
            "resultat_comptabilise_en_119": resultat_en_119,
            "double_comptage_resultat": double_comptage,
            "actif_net_egal_passif": actif_net
            == money(total_passif + resultat)
            == structure["total_actif_net"] == structure["total_general_passif"],
            "non_ventiles_actif": structure["non_ventiles_actif"],
            "non_ventiles_passif": structure["non_ventiles_passif"],
            "solde_119_a_justifier": structure["solde_119_a_justifier"],
            "comptes_119_a_justifier": structure["comptes_119_a_justifier"],
        },
        # Reconciliation avec l'ecran (criteres de recette du CDC) :
        "ecran_total_actif": ecran["total_actif"],
        "ecran_total_passif_avec_resultat": ecran["total_passif_avec_resultat"],
        "ecart_ecran_actif": money(actif_net - ecran["total_actif"]),
        "coherent_avec_ecran": money(actif_net - ecran["total_actif"])
        == money(-total_deductions),
    }


def _periode_precedente(date_from: date, date_to: date) -> tuple[date, date] | None:
    """Meme periode sur l'exercice precedent (None si le calendrier l'interdit)."""
    try:
        return (
            date_from.replace(year=date_from.year - 1),
            date_to.replace(year=date_to.year - 1),
        )
    except ValueError:  # 29 fevrier d'une annee bissextile
        return None


def _comparatif_bilan(
    db: Session, company_id: int, date_from: date, date_to: date
) -> dict:
    """Structure reglementaire N-1, **uniquement** si elle existe reellement."""
    periode = _periode_precedente(date_from, date_to)
    if periode is None:
        return {
            "disponible": False,
            "exercice": None,
            "structure": None,
            "mention": "Comparatif N-1 non calculable sur cette periode (calendrier).",
        }
    lignes = movements(db, company_id, *periode)
    if not lignes:
        return {
            "disponible": False,
            "exercice": periode[0].year,
            "structure": None,
            "mention": (
                f"Exercice {periode[0].year} : aucun mouvement comptable — "
                "comparatif N-1 non disponible (aucune donnee inventee)."
            ),
        }
    actif, deductions, passif = _classer_bilan(lignes)
    resultat = income_statement(db, company_id, *periode)["resultat"]
    return {
        "disponible": True,
        "exercice": periode[0].year,
        "structure": _structure_bilan(actif, deductions, passif, resultat,
            report_119=_report_119_justifie(db, company_id, *periode, passif)),
        "mention": (
            f"Comparatif exercice {periode[0].year} repris des mouvements "
            "comptables de la periode correspondante."
        ),
    }



# ---------------------------------------------------------------------------
# 4. ETIC — Etat des Informations Complementaires (notes annexes)
# ---------------------------------------------------------------------------
NOTES_INDISPONIBLES: tuple[tuple[str, str], ...] = (
    # Conserves pour compatibilite : le contenu effectif est desormais produit
    # par `informations_complementaires_etic` (statuts dynamiques, ANO-DEMO-009).
    (
        "Remunerations des dirigeants et jetons de presence",
        "a saisir (donnee non disponible en comptabilite generale)",
    ),
    (
        "Engagements hors bilan (cautions, nantissements, litiges)",
        "a saisir (donnee non disponible en comptabilite generale)",
    ),
)


def informations_complementaires_etic(
    db: Session, company_id: int, date_from: date, date_to: date
) -> dict:
    """Statut des informations complementaires (ANO-DEMO-009), sans mention obsolete.

    Les modules Paie (P1.4) et Stocks (P1.3) existent : leurs donnees sont
    exploitees quand elles sont disponibles. Chaque rubrique porte un statut
    explicite : disponible, non applicable, a renseigner, indisponible. Aucune
    information manquante n'est remplacee par une valeur inventee.
    """
    # Imports locaux : `payroll` et `stocks` consomment `reporting`.
    from app.services.payroll import list_employes
    from app.services.stocks import inventaire_valorise, list_items

    exercice = date_to.year
    lignes = movements(db, company_id, date_from, date_to)
    charges_personnel = money(
        sum(
            (l["solde"] for l in lignes if l["account_number"].startswith("617")),
            Decimal("0"),
        )
    )
    stocks_comptables = money(
        sum(
            (
                l["solde"]
                for l in lignes
                if l["account_number"][:2] in ("31", "32", "33")
            ),
            Decimal("0"),
        )
    )

    disponibles: list[tuple[str, str]] = []
    indisponibles: list[tuple[str, str]] = []

    salaries = list_employes(db, company_id)
    if salaries:
        disponibles.append(
            (
                "Effectif et charges de personnel detailles",
                f"Disponible : {len(salaries)} salarie(s) au module Paie (P1.4) ; "
                f"charges 617 de {charges_personnel} DH sur l'exercice {exercice} "
                "(voir livre de paie et DTS 9421).",
            )
        )
    elif charges_personnel != 0:
        indisponibles.append(
            (
                "Effectif et charges de personnel detailles",
                "A renseigner : charges 617 comptabilisees hors module Paie (P1.4) ; "
                "effectif moyen et repartition par categorie a saisir.",
            )
        )
    else:
        indisponibles.append(
            (
                "Effectif et charges de personnel detailles",
                "Non applicable : aucun salarie ni charge 617 sur l'exercice ; "
                "module Paie (P1.4) disponible si besoin.",
            )
        )

    articles = list_items(db, company_id)
    if articles:
        inventaire = inventaire_valorise(db, company_id, au=date_to)
        disponibles.append(
            (
                "Stocks : methode de valorisation et inventaire physique",
                f"Disponible : {len(articles)} article(s) au module Stocks (P1.3) ; "
                f"inventaire valorise de {inventaire['total_valeur_theorique']} DH au "
                f"{date_to.strftime('%d/%m/%Y')} (stocks comptables {stocks_comptables} DH).",
            )
        )
    elif stocks_comptables != 0:
        indisponibles.append(
            (
                "Stocks : methode de valorisation et inventaire physique",
                "A renseigner : stocks comptabilises hors module Stocks (P1.3) ; "
                "methodes CMUP/FIFO et ecarts d'inventaire a saisir.",
            )
        )
    else:
        indisponibles.append(
            (
                "Stocks : methode de valorisation et inventaire physique",
                "Non applicable : aucun article ni stock comptable sur l'exercice ; "
                "module Stocks (P1.3) disponible si besoin.",
            )
        )

    indisponibles.extend(
        [
            (
                "Remunerations des dirigeants et jetons de presence",
                "A renseigner (donnee extra-comptable, non disponible en "
                "comptabilite generale).",
            ),
            (
                "Engagements hors bilan (cautions, nantissements, litiges)",
                "A renseigner (donnee extra-comptable, non disponible en "
                "comptabilite generale).",
            ),
        ]
    )
    return {"disponibles": disponibles, "indisponibles": indisponibles}


# ---------------------------------------------------------------------------
# 5. Tableau de financement CGNC — emplois / ressources (ANO-DEMO-010)
# ---------------------------------------------------------------------------
def _masses_financement(soldes: dict[str, Decimal], resultat_net: Decimal) -> dict:
    """Masses du bilan finance (CGNC) a partir de soldes signes cumules.

    - Financement permanent : capitaux propres et assimiles (11, 13 — y
      compris reports 1191/1199 et instances 1181/1189, ressources stables),
      dettes de financement
      (14), provisions durables (15), liaisons (16), ecarts de conversion
      passif (17), + resultat net courant (6/7, jamais en 1191 la meme annee :
      aucun double comptage) ;
    - Actif immobilise net : ensemble des soldes signes de classe 2
      (les 28/29 crediteurs diminuent le brut par construction) ;
    - Actif circulant hors tresorerie : soldes signes de classe 3 ;
    - Passif circulant hors tresorerie : soldes signes de classe 4 inverses ;
    - Tresorerie nette : soldes signes des comptes 51, 55 et 59.
    """
    financement_permanent = money(
        -sum(
            (
                valeur
                for compte, valeur in soldes.items()
                if compte[:2] in ("11", "13", "14", "15", "16", "17")
            ),
            Decimal("0"),
        )
        + resultat_net
    )
    actif_immobilise = money(
        sum(
            (valeur for compte, valeur in soldes.items() if compte[:1] == "2"),
            Decimal("0"),
        )
    )
    actif_circulant = money(
        sum(
            (valeur for compte, valeur in soldes.items() if compte[:1] == "3"),
            Decimal("0"),
        )
    )
    passif_circulant = money(
        -sum(
            (valeur for compte, valeur in soldes.items() if compte[:1] == "4"),
            Decimal("0"),
        )
    )
    tresorerie_nette = money(
        sum(
            (
                valeur
                for compte, valeur in soldes.items()
                if compte[:2] in ("51", "55", "59")
            ),
            Decimal("0"),
        )
    )
    fonds_roulement = money(financement_permanent - actif_immobilise)
    besoin_en_fonds_de_roulement = money(actif_circulant - passif_circulant)
    return {
        "financement_permanent": financement_permanent,
        "actif_immobilise": actif_immobilise,
        "fonds_roulement": fonds_roulement,
        "actif_circulant": actif_circulant,
        "passif_circulant": passif_circulant,
        "besoin_en_fonds_de_roulement": besoin_en_fonds_de_roulement,
        "tresorerie_nette": tresorerie_nette,
        "controle_tn": money(fonds_roulement - besoin_en_fonds_de_roulement),
    }


def tableau_financement(db: Session, company_id: int, exercice: int) -> dict:
    """Tableau de financement CGNC (emplois / ressources), modele normal.

    Il ne s'agit PAS d'un tableau de flux de tresorerie (autre referentiel)
    mais de la synthese CGNC : synthese des masses (fonds de roulement
    fonctionnel, besoin de financement global, tresorerie nette), puis tableau
    des emplois et ressources (ressources stables - emplois stables =
    variation du FR ; masses III et IV en variations nettes). Etabli depuis
    les soldes cumules N / N-1 (meme source que le bilan) et l'autofinancement
    (module ESG). Les cessions et acquisitions reprennent le module
    Immobilisations (P1.2). Controle : variation TN = variation FRF -
    variation BFG.
    """
    from app.services.closing import resultat_de_l_exercice, soldes_a_la_date

    debut, fin = date(exercice, 1, 1), date(exercice, 12, 31)
    precedent = date(exercice - 1, 12, 31)
    soldes_n = soldes_a_la_date(db, company_id, fin)
    soldes_n_1 = soldes_a_la_date(db, company_id, precedent)
    resultat_n = resultat_de_l_exercice(db, company_id, exercice)
    masses_n = _masses_financement(soldes_n, resultat_n)
    masses_n_1 = _masses_financement(
        soldes_n_1, resultat_de_l_exercice(db, company_id, exercice - 1)
    )

    def variation(rubrique: str) -> Decimal:
        return money(masses_n[rubrique] - masses_n_1[rubrique])

    delta_fr = variation("fonds_roulement")
    delta_bfr = variation("besoin_en_fonds_de_roulement")
    delta_tn = variation("tresorerie_nette")

    caf = capacite_autofinancement(db, company_id, debut, fin)
    mouv_brutes = mouvements_immobilisations_brutes(db, company_id, exercice)
    prix_cessions = mouv_brutes["cessions"]["total_prix"]
    acquisitions = mouv_brutes["total_acquisitions"]

    def variation_flux(
        racines_inclues: tuple[str, ...], racines_exclues: tuple[str, ...] = ()
    ) -> Decimal:
        """Variation nette d'une masse stable (signe + = ressource).

        Perimetre CGNC (R05) : seuls les flux reels ; les virements purement
        comptables sont neutralises — affectations et instances (114 a 119),
        resultat (transite par la CAF), provisions durables et reglementees
        (15, non-cash compense en CAF), ecarts de conversion (17, annules),
        subventions virees au CPC (1319, non-cash compense en CAF).
        """

        def masse(soldes: dict[str, Decimal]) -> Decimal:
            return money(
                -sum(
                    (
                        valeur
                        for compte, valeur in soldes.items()
                        if compte.startswith(racines_inclues)
                        and not compte.startswith(racines_exclues)
                    ),
                    Decimal("0"),
                )
            )

        return money(masse(soldes_n) - masse(soldes_n_1))

    var_capitaux = variation_flux(
        ("111", "113", "131"), ("114", "115", "116", "118", "119", "1319")
    )
    var_dettes_financement = variation_flux(("14",))
    var_liaisons = variation_flux(("16",))

    # Rubriques officielles (CGNC, R05) : l'autofinancement (module ESG) porte
    # la ressource (net des distributions, par definition de l'AF) ; les variations
    # sont ventilees par signe (augmentation/ressource, diminution/emploi).
    lignes_ressources = [
        ("Autofinancement (AF, module ESG)", caf["autofinancement"]),
        ("Cessions d'immobilisations (prix de cession)", prix_cessions),
    ]
    lignes_emplois = [
        ("Acquisitions d'immobilisations", acquisitions),
    ]

    def ventiler(montant: Decimal, libelle_ressource: str, libelle_emploi: str) -> None:
        if montant > 0:
            lignes_ressources.append((libelle_ressource, montant))
        elif montant < 0:
            lignes_emplois.append((libelle_emploi, money(-montant)))

    ventiler(
        var_capitaux,
        "Augmentation des capitaux propres et assimiles (11, 13)",
        "Diminution des capitaux propres et assimiles (11, 13)",
    )
    ventiler(
        var_dettes_financement,
        "Augmentation des dettes de financement (14)",
        "Remboursement des dettes de financement (14)",
    )
    ventiler(
        var_liaisons,
        "Augmentation des comptes de liaison (16)",
        "Diminution des comptes de liaison (16)",
    )
    ressources = money(sum((m for _, m in lignes_ressources), Decimal("0")))
    emplois = money(sum((m for _, m in lignes_emplois), Decimal("0")))
    variation_fr_flux = money(ressources - emplois)
    return {
        "company_id": company_id,
        "exercice": exercice,
        "date_from": debut,
        "date_to": fin,
        "masses_n": masses_n,
        "masses_n_1": masses_n_1,
        "delta_fonds_roulement": delta_fr,
        "delta_bfr": delta_bfr,
        "delta_tresorerie": delta_tn,
        "caf": caf["caf"],
        "lignes_ressources": lignes_ressources,
        "total_ressources": ressources,
        "lignes_emplois": lignes_emplois,
        "total_emplois": emplois,
        "variation_fr_flux": variation_fr_flux,
        "ecart_fr_masses_flux": money(delta_fr - variation_fr_flux),
        "ecart_tn": money(delta_tn - (delta_fr - delta_bfr)),
        "coherent": money(delta_tn - (delta_fr - delta_bfr)) == Decimal("0.00"),
        "mention": (
            "Variations N / N-1 issues des soldes cumules (bilan) ; "
            "exercice de creation : l'ouverture N-1 est nulle."
            if not soldes_n_1
            else "Variations N / N-1 issues des soldes cumules (bilan)."
        ),
    }


def mouvements_immobilisations_brutes(
    db: Session, company_id: int, exercice: int
) -> dict:
    """Mouvements des valeurs brutes (ANO-DEMO-007) : ouverture, +/-, cloture.

    - ouverture : soldes des comptes 2xxx (hors 28/29) au 31/12/N-1, regle
      anti double comptage des a-nouveaux (`closing.soldes_a_la_date`) ;
    - augmentations : fiches acquises pendant l'exercice (module P1.2) ;
    - diminutions : sorties de l'exercice (cessions, mises au rebut) ;
    - cloture calculee, controlee contre le solde comptable (ecart explicite).
    """
    from app.services.assets import (
        list_assets,
        soldes_immobilisations_comptables,
        tableau_cessions,
    )
    from app.services.closing import soldes_a_la_date

    soldes_ouverts = soldes_a_la_date(db, company_id, date(exercice - 1, 12, 31))
    ouverture = money(
        sum(
            (
                valeur
                for compte, valeur in soldes_ouverts.items()
                if compte[:1] == "2"
                and not compte.startswith("28")
                and not compte.startswith("29")
            ),
            Decimal("0"),
        )
    )
    acquisitions = [
        asset
        for asset in list_assets(db, company_id, exercice=exercice)
        if asset.acquisition_date.year == exercice
    ]
    total_acquisitions = money(
        sum((asset.valeur_origine for asset in acquisitions), Decimal("0"))
    )
    cessions = tableau_cessions(db, company_id, exercice)
    diminutions = cessions["total_valeur_origine"]
    cloture = money(ouverture + total_acquisitions - diminutions)
    brut_comptable = soldes_immobilisations_comptables(
        db, company_id, exercice
    )["brut"]
    return {
        "ouverture": ouverture,
        "acquisitions": acquisitions,
        "total_acquisitions": total_acquisitions,
        "cessions": cessions,
        "diminutions": diminutions,
        "cloture": cloture,
        "brut_comptable": brut_comptable,
        "ecart": money(cloture - brut_comptable),
    }


def mouvements_amortissements(
    db: Session, company_id: int, exercice: int
) -> dict:
    """Mouvements des amortissements (ANO-DEMO-008), jamais additionnes aux dots.

    Les amortissements cumules (28x, stock au bilan) et les dotations de
    l'exercice (619x, flux du CPC) sont deux indicateurs distincts : la note
    presente l'ouverture, les dotations constatees, les amortissements des
    biens sortis et le cumul de cloture, controle contre la comptabilite.
    """
    from app.services.assets import tableau_cessions
    from app.services.closing import soldes_a_la_date
    from app.services.reporting import year_bounds

    soldes_ouverts = soldes_a_la_date(db, company_id, date(exercice - 1, 12, 31))
    ouverture = money(
        -sum(
            (
                valeur
                for compte, valeur in soldes_ouverts.items()
                if compte.startswith("28")
            ),
            Decimal("0"),
        )
    )
    debut, fin = year_bounds(exercice)
    lignes = movements(db, company_id, debut, fin)
    dotations = money(
        sum(
            (l["solde"] for l in lignes if l["account_number"].startswith("619")),
            Decimal("0"),
        )
    )
    cessions = tableau_cessions(db, company_id, exercice)
    amortissements_sortis = money(
        sum((l["amortissements"] for l in cessions["lignes"]), Decimal("0"))
    )
    cloture = money(ouverture + dotations - amortissements_sortis)
    cumul_comptable = money(
        -sum(
            (l["solde"] for l in lignes if l["account_number"].startswith("28")),
            Decimal("0"),
        )
    )
    return {
        "ouverture": ouverture,
        "dotations": dotations,
        "cessions": cessions,
        "amortissements_sortis": amortissements_sortis,
        "cloture": cloture,
        "cumul_comptable": cumul_comptable,
        "ecart": money(cloture - cumul_comptable),
    }


def note_immobilisations(db: Session, company_id: int, exercice: int) -> dict:
    """Note ETIC « immobilisations » : mouvements de valeurs brutes (P1.2 + GL).

    Corrige les doublons et inversions de signes (ANO-DEMO-007) : chaque fiche
    n'apparait qu'une fois, en augmentation ; les sorties figurent en
    diminution ; l'ouverture et la cloture sont datees et reconciliees.
    """
    mouv = mouvements_immobilisations_brutes(db, company_id, exercice)
    lignes: list[tuple[str, str, Decimal]] = [
        ("", f"Valeur brute d'ouverture au 01/01/{exercice}", mouv["ouverture"]),
    ]
    for asset in mouv["acquisitions"]:
        mise_en_service = (
            asset.service_date.strftime("%d/%m/%Y") if asset.service_date else "non renseignee"
        )
        lignes.append(
            (
                asset.code,
                f"Acquisition du {asset.acquisition_date.strftime('%d/%m/%Y')} - "
                f"{asset.label} (compte {asset.account_number}, "
                f"mise en service {mise_en_service})",
                money(asset.valeur_origine),
            )
        )
    for ligne in mouv["cessions"]["lignes"]:
        lignes.append(
            (
                ligne["code"],
                f"Sortie du {ligne['date_sortie'].strftime('%d/%m/%Y')} "
                f"({ligne['type']}) - VNC {ligne['vnc']} - prix {ligne['prix']} - "
                f"resultat {ligne['resultat']}",
                money(-ligne["valeur_origine"]),
            )
        )
    lignes.append(
        ("", f"Valeur brute de cloture au 31/12/{exercice}", mouv["cloture"])
    )
    lignes.append(
        ("", "Controle : solde comptable des comptes 2xxx (hors 28/29)", mouv["brut_comptable"])
    )
    lignes.append(("", "Ecart fiches / comptabilite", mouv["ecart"]))
    return {
        "numero": 2,
        "titre": "Immobilisations : mouvements de l'exercice (modules P1.2)",
        "colonnes": ("Code", "Mouvement", "Montant"),
        "lignes": lignes,
        "total": mouv["cloture"],
        "commentaire": (
            "Mouvements issus des fiches d'immobilisation (P1.2), controles "
            "contre le grand livre ; les dotations et amortissements figurent "
            "dans la note 4."
        ),
    }



def notes_etic(
    db: Session, company_id: int, date_from: date, date_to: date
) -> dict:
    """ETIC : notes annexes calculables a partir de la comptabilite.

    Retourne une liste de notes structurees (numero, titre, colonnes, lignes,
    total) et la liste des informations **non disponibles**, explicitement
    signalees avec le module a l'origine de la donnee (regle de transparence).
    """
    lignes = movements(db, company_id, date_from, date_to)

    def detail(*racines: str) -> list[tuple[str, str, Decimal]]:
        # Comparaison sur le **prefixe** et non sur les 2 premiers caracteres :
        # les notes ETIC utilisent aussi des racines a 3 caracteres (« 617 »
        # charges de personnel, « 619 » dotations) qui ne pouvaient jamais
        # correspondre a `account_number[:2]` (defaut de recette J9 : note 9 vide
        # alors que le CPC portait 6171/61711/6174/...).
        return [
            (l["account_number"], l["label"], l["solde"])
            for l in lignes
            if l["account_number"].startswith(racines)
        ]

    def total(*racines: str) -> Decimal:
        return money(
            sum(
                (l["solde"] for l in lignes if l["account_number"].startswith(racines)),
                Decimal("0"),
            )
        )

    def note(
        numero: int,
        titre: str,
        racines: tuple[str, ...],
        commentaire: str | None = None,
    ) -> dict:
        lignes_note = detail(*racines)
        return {
            "numero": numero,
            "titre": titre,
            "colonnes": ("Compte", "Libelle", "Montant (solde debiteur - crediteur)"),
            "lignes": lignes_note,
            "total": money(sum((l[2] for l in lignes_note), Decimal("0"))),
            "commentaire": commentaire,
        }

    capitaux = money(
        sum(
            (-l["solde"] for l in lignes if l["account_number"][:2] == "11"),
            Decimal("0"),
        )
    )
    resultat_instance_affectation = money(
        sum(
            (
                -l["solde"]
                for l in lignes
                if l["account_number"] in ("1181", "1189")
            ),
            Decimal("0"),
        )
    )
    note_amortissements = note(
        4,
        "Amortissements des immobilisations et dotations de l'exercice",
        ("28", "29", "619"),
        "Deux natures distinctes sont presentees ici : les amortissements "
        "cumules (28x/29x) sont un stock au bilan, les dotations (619x) un "
        "flux de l'exercice au CPC. Le total porte sur le stock ; le flux a "
        "son propre sous-total (ANO-DEMO-008).",
    )
    # Ne jamais additionner un stock (28x/29x, solde crediteur) et un flux
    # (619x, solde debiteur) dans un meme total : le total affiche est celui des
    # amortissements cumules, les dotations de l'exercice ont leur sous-total.
    note_amortissements["sous_totaux"] = [
        (
            "Amortissements cumules (28x/29x) — stock au bilan",
            total("28", "29"),
        ),
        (
            "Dotations de l'exercice (619x) — flux du CPC",
            total("619"),
        ),
    ]
    note_amortissements["total"] = total("28", "29")
    note_amortissements["total_libelle"] = "Total amortissements cumules (stock bilan)"
    mouv_amort = mouvements_amortissements(db, company_id, date_to.year)
    note_amortissements["mouvements"] = {
        "titre": "Mouvements des amortissements (rubriques reglementaires)",
        "colonnes": ("Rubrique", "Montant"),
        "lignes": [
            (
                f"Amortissements cumules d'ouverture au 01/01/{date_to.year} (28x)",
                mouv_amort["ouverture"],
            ),
            (
                "Dotations de l'exercice constatees (619x)",
                mouv_amort["dotations"],
            ),
            (
                "Amortissements des biens sortis (cessions, mises au rebut)",
                money(-mouv_amort["amortissements_sortis"]),
            ),
            (
                f"Amortissements cumules de cloture au 31/12/{date_to.year} (calcules)",
                mouv_amort["cloture"],
            ),
            (
                "Controle : solde comptable des comptes 28x",
                mouv_amort["cumul_comptable"],
            ),
            ("Ecart calcul / comptabilite", mouv_amort["ecart"]),
        ],
        "total": mouv_amort["cloture"],
    }
    notes = [
        {
            "numero": 1,
            "titre": "Referentiel comptable et methodes appliquees",
            "colonnes": ("Element", "Regle appliquee"),
            "lignes": [
                ("Referentiel", "CGNC / PCGE (plan comptable general des entreprises)"),
                ("Evaluation", "cout historique (CGNC, methodes d'evaluation)"),
                ("Methodes", "permanence des methodes et specialisation des exercices"),
                ("Monnaie de tenue", "dirham (MAD)"),
            ],
            "total": None,
            "commentaire": (
                "Presentation du modele normal CGNC, a valider par l'expert-comptable."
            ),
        },
        note_immobilisations(db, company_id, date_to.year),
        note(3, "Immobilisations brutes (classes 2)", ("21", "22", "23", "24", "27")),
        note_amortissements,
        note(
            5,
            "Stocks et provisions pour depreciation",
            ("31", "32", "33", "39"),
            "Total = stocks bruts (31/32/33) diminues des provisions (39, solde "
            "crediteur) : montant net presente au bilan.",
        ),
        note(6, "Creances de l'actif circulant et provisions", ("34", "49")),
        note(7, "Tresorerie et concours bancaires courants", ("51", "55")),
        note(
            8,
            "Dettes du passif circulant (fournisseurs, sociales, fiscales)",
            ("44", "45"),
        ),
        note(9, "Charges de personnel de l'exercice", ("617",)),
        {
            "numero": 10,
            "titre": "Capitaux propres (hors resultat de l'exercice)",
            "colonnes": ("Element", "Montant"),
            "lignes": [
                (
                    "Capital, primes, reserves, report a nouveau (11x)",
                    capitaux,
                ),
                (
                    "dont resultats en instance d'affectation (1181/1189, CGNC)",
                    resultat_instance_affectation,
                ),
                (
                    "Subventions d'investissement et provisions reglementees (13x)",
                    money(
                        sum(
                            (
                                -l["solde"]
                                for l in lignes
                                if l["account_number"][:2] == "13"
                            ),
                            Decimal("0"),
                        )
                    ),
                ),
            ],
            "total": capitaux,
            "commentaire": (
                "Le resultat reporte 1191/1199, non affecte, est vire en 1181/1189 "
                "au cours de l'exercice suivant (CGNC) ; il reste distinct du "
                "resultat de l'exercice, presente au bilan et au CPC."
            ),
        },
    ]
    complementaires = informations_complementaires_etic(
        db, company_id, date_from, date_to
    )
    return {
        "notes": notes,
        "indisponibles": complementaires["indisponibles"],
        "disponibles": complementaires["disponibles"],
    }
