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
    ("24", "Immobilisations financieres"),
)
POSTES_STOCKS_ET_CREANCES: tuple[tuple[str, str], ...] = (
    ("31", "Stocks de marchandises"),
    ("32", "Stocks de matieres et fournitures"),
    ("33", "Stocks de produits"),
    ("345", "Etat - TVA recuperable (creance sur l'Etat)"),
    ("34", "Creances de l'actif circulant"),
    ("35", "Titres et valeurs de placement"),
)
POSTES_TRESORERIE_ACTIF: tuple[tuple[str, str], ...] = (
    ("51", "Tresorerie (banques, caisses, placements a court terme)"),
)
# Postes venant en DEDUCTION de l'actif (presentation CGNC).
POSTES_DEDUCTIONS_ACTIF: tuple[tuple[str, str], ...] = (
    ("28", "Amortissements des immobilisations"),
    ("29", "Provisions pour depreciation des immobilisations"),
    ("39", "Provisions pour depreciation des stocks"),
    ("49", "Provisions pour depreciation des creances"),
    ("59", "Provisions pour depreciation de la tresorerie"),
)
POSTES_PASSIF: tuple[tuple[str, str], ...] = (
    ("11", "Capital, primes, reserves et report a nouveau"),
    ("13", "Subventions d'investissement et provisions reglementees"),
    ("14", "Dettes de financement"),
    ("15", "Provisions durables pour risques et charges"),
    ("16", "Comptes de liaison"),
    ("44", "Dettes du passif circulant (fournisseurs, sociales, fiscales)"),
    ("45", "Autres dettes du passif circulant"),
    ("51", "Tresorerie - soldes crediteurs (decouverts bancaires)"),
    ("55", "Tresorerie (credits de tresorerie et decouverts)"),
)


RACINES_DEDUCTIONS_ACTIF = ("28", "29", "39", "49", "59")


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


def _postes(lignes: list[dict], mapping: tuple[tuple[str, str], ...]) -> list[dict]:
    """Agrege des lignes d'etats par poste (racine de compte).

    Garantit qu'**aucun montant n'est perdu** : les comptes qui ne correspondent a
    aucun poste du modele sont regroupes dans un poste « Autres comptes », ce qui
    permet de reconcilier le PDF avec l'ecran au centime.
    """
    postes: list[dict] = []
    utilises: set[str] = set()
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
        postes.append(
            {
                "racine": racine,
                "libelle": libelle,
                "solde": money(sum((l["solde"] for l in comptes), Decimal("0"))),
                "comptes": [
                    {
                        "compte": l["account_number"],
                        "libelle": l["label"],
                        "solde": l["solde"],
                    }
                    for l in comptes
                ],
            }
        )
    autres = [l for l in lignes if l["account_number"] not in utilises]
    if autres:
        postes.append(
            {
                "racine": "",
                "libelle": "Autres comptes",
                "solde": money(sum((l["solde"] for l in autres), Decimal("0"))),
                "comptes": [
                    {
                        "compte": l["account_number"],
                        "libelle": l["label"],
                        "solde": l["solde"],
                    }
                    for l in autres
                ],
            }
        )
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
def bilan_normal(
    db: Session, company_id: int, date_from: date, date_to: date
) -> dict:
    """Bilan CGNC presente en **brut / amortissements et provisions / net**.

    Le classement des comptes reprend **exactement la regle de `reporting.balance_sheet`**
    (classes 2/3/5 au debit -> actif ; classes 1/4 au credit -> passif), afin que le
    PDF se reconcilie **au centime** avec l'ecran. La presentation CGNC ajoute la
    colonne des amortissements et provisions, deduite de l'actif :

        actif net = total actif (ecran) - amortissements et provisions

    ce qui reste equilibre avec `total passif (hors amortissements) + resultat`.
    """
    lignes = movements(db, company_id, date_from, date_to)
    ecran = balance_sheet(db, company_id, date_from, date_to)
    cpc = income_statement(db, company_id, date_from, date_to)

    actif_brut: list[dict] = []
    deductions: list[dict] = []
    passif: list[dict] = []
    for ligne in lignes:
        if ligne["account_class"] not in (1, 2, 3, 4, 5):
            continue
        solde = ligne["solde"]
        if ligne["account_class"] in (2, 3, 5):
            cote_actif = solde >= 0
        else:
            cote_actif = solde > 0
        if cote_actif:
            (deductions if _est_deduction(ligne["account_number"]) else actif_brut).append(ligne)
        elif _est_deduction(ligne["account_number"]):
            deductions.append(ligne)
        else:
            passif.append(ligne)

    postes_actif = _postes(
        actif_brut,
        POSTES_ACTIF_IMMOBILISE + POSTES_STOCKS_ET_CREANCES + POSTES_TRESORERIE_ACTIF,
    )
    postes_deductions = _postes(deductions, POSTES_DEDUCTIONS_ACTIF)
    postes_passif = _postes(passif, POSTES_PASSIF)

    total_actif_brut = _total(actif_brut)
    total_deductions = money(abs(_total(deductions)))
    total_passif = money(abs(_total(passif)))
    resultat = cpc["resultat"]
    actif_net = money(total_actif_brut - total_deductions)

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
        # Reconciliation avec l'ecran (criteres de recette du CDC) :
        "ecran_total_actif": ecran["total_actif"],
        "ecran_total_passif_avec_resultat": ecran["total_passif_avec_resultat"],
        "ecart_ecran_actif": money(actif_net - ecran["total_actif"]),
        "coherent_avec_ecran": money(actif_net - ecran["total_actif"])
        == money(-total_deductions),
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
        "Les dotations de l'exercice (619x) figurent au CPC ; les amortissements "
        "cumules (28x) sont deduits de l'actif. Le tableau des mouvements "
        "ci-apres distingue les deux indicateurs (ANO-DEMO-008).",
    )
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
        note(5, "Stocks et provisions pour depreciation", ("31", "32", "33", "39")),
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

