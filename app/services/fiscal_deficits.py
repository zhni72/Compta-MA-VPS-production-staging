"""R06-B : registre des deficits fiscaux reportables (CGI art. 12).

**Regles appliquees** (aucune n'est devinee) :

- un deficit ne s'impute que sur les benefices des **exercices suivants** (jamais
  sur son exercice d'origine, jamais sur un exercice anterieur) ;
- le report du deficit **ordinaire** est limite aux **quatre exercices** suivants
  (`DUREE_REPORT_DEFICITAIRE`) ; passe ce delai la part ordinaire est perdue ;
- la **fraction amortissements** du deficit (amortissements regulierement
  differees) se reporte **sans limitation de duree** : elle survit a
  l'expiration du delai ordinaire ;
- l'imputation suit l'ordre de **seniorite** (deficit le plus ancien d'abord) ;
- une **origine** est identifiee par son exercice : un meme exercice ne peut pas
  produire deux origines (contrainte d'unicite en base) ;
- une **imputation** est identifiee par (origine, exercice d'imputation) : le
  meme exercice ne peut pas imputer deux fois la meme origine (idempotence) ;
- une origine **verrouillee** est figee (plus d'imputation, plus de
  modification) : c'est le verrou de depot de la liasse.

Le solde disponible est **derive** a chaque lecture
(`montant_origine - somme des imputations`), il n'est jamais stocke.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import log_action
from app.core.rates_ma import money
from app.models import (
    DECLARATION_ACCEPTEE,
    DECLARATION_LIASSE,
    DECLARATION_SOUMISE,
    Company,
    FiscalDeficit,
    FiscalDeficitUsage,
    TaxDeclaration,
)
from app.models.fiscal import DUREE_REPORT_DEFICITAIRE
from app.services.accounting import AccountingError, NotFoundError, get_fiscal_year

LONGUEUR_JUSTIFICATIF_MIN = 10
# Reference justificative minimale d'une imputation **definitive** (la piece qui
# autorise la consommation : liasse, declaration, avis de verification).
LONGUEUR_REFERENCE_MIN = 3
# Statuts d'une declaration de liasse qui interdisent toute nouvelle imputation
# sur l'exercice : la declaration est deja deposee (opposable a l'administration).
STATUTS_DECLARATION_DEPOSEE = (DECLARATION_SOUMISE, DECLARATION_ACCEPTEE)

STATUT_DISPONIBLE = "disponible"
STATUT_PARTIELLEMENT_EXPIRE = "partiellement_expire"
STATUT_AMORTISSEMENTS_SEULS = "amortissements_seuls"
STATUT_EPUISE = "epuise"
STATUT_VERROUILLE = "verrouille"
STATUT_NON_ENCORE_IMPUTABLE = "non_encore_imputable"

STATUT_LABELS: dict[str, str] = {
    STATUT_DISPONIBLE: "Disponible",
    STATUT_PARTIELLEMENT_EXPIRE: "Part ordinaire expiree",
    STATUT_AMORTISSEMENTS_SEULS: "Amortissements seuls (delai expire)",
    STATUT_EPUISE: "Epuise",
    STATUT_VERROUILLE: "Verrouille",
    STATUT_NON_ENCORE_IMPUTABLE: "Non encore imputable",
}


class DeficitError(AccountingError):
    """Operation refusee sur le registre des deficits fiscaux."""


class DeficitIntrouvable(NotFoundError):
    """Aucun deficit de ce dossier ne porte cet identifiant."""


def _montant(valeur: object, libelle: str) -> Decimal:
    """Montant positif ou nul, quantifie au centime."""
    try:
        montant = money(Decimal(str(valeur if valeur not in (None, "") else "0")))
    except Exception as exc:  # noqa: BLE001 - message metier explicite
        raise DeficitError(f"Montant invalide pour {libelle} : {valeur!r}") from exc
    if montant < 0:
        raise DeficitError(f"Le montant de {libelle} ne peut pas etre negatif.")
    return montant


def bornes_imputation(annee_origine: int) -> tuple[int, int]:
    """Premier et dernier exercice d'imputation de la part ordinaire."""
    return int(annee_origine) + 1, int(annee_origine) + DUREE_REPORT_DEFICITAIRE


def verrouiller_dossier(db: Session, company_id: int) -> bool:
    """Verrou **transactionnel** du dossier fiscal (PostgreSQL `SELECT ... FOR UPDATE`).

    Toutes les mutations du registre (creation d'origine, imputation,
    verrouillage) acquierent le **meme** verrou : la ligne `companies` du
    dossier. Il est pris *avant* la lecture des consommations et du plafond
    fiscal, et il est conserve jusqu'au `commit` / `rollback` de la transaction.
    Deux sessions concurrentes sont donc serialisees par la base : la seconde
    relit les consommations deja validees par la premiere.

    SQLite ne connait pas les verrous de ligne : aucun verrou n'y est pose. La
    protection de concurrence multi-sessions est celle de PostgreSQL, et seul un
    test PostgreSQL a deux transactions independantes la demontre (un test
    SQLite ne prouve jamais la concurrence).
    """
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return False
    db.execute(select(Company.id).where(Company.id == int(company_id)).with_for_update())
    # Relecture sous verrou : les consommations deja validees par une autre
    # transaction sont visibles et ne peuvent plus changer jusqu'au commit.
    db.expire_all()
    return True


def declaration_deposee(db: Session, company_id: int, annee: int) -> TaxDeclaration | None:
    """Declaration de liasse **deposee** (soumise ou acceptee) de l'exercice, si elle existe."""
    return db.execute(
        select(TaxDeclaration).where(
            TaxDeclaration.company_id == int(company_id),
            TaxDeclaration.type == DECLARATION_LIASSE,
            TaxDeclaration.periode == str(int(annee)),
            TaxDeclaration.statut.in_(STATUTS_DECLARATION_DEPOSEE),
        )
    ).scalars().first()



def _charger_origines(
    db: Session, company_id: int
) -> list[tuple[FiscalDeficit, Decimal, list[dict]]]:
    """Origines du dossier et leurs imputations (deux requetes, pas de N+1)."""
    origines = list(
        db.execute(
            select(FiscalDeficit)
            .where(FiscalDeficit.company_id == company_id)
            .order_by(FiscalDeficit.annee_origine, FiscalDeficit.id)
        )
        .scalars()
        .all()
    )
    usages = list(
        db.execute(
            select(FiscalDeficitUsage)
            .where(FiscalDeficitUsage.company_id == company_id)
            .order_by(FiscalDeficitUsage.annee_imputation, FiscalDeficitUsage.id)
        )
        .scalars()
        .all()
    )
    par_origine: dict[int, list[dict]] = {}
    for usage in usages:
        par_origine.setdefault(usage.deficit_id, []).append(
            {
                "id": usage.id,
                "annee_imputation": usage.annee_imputation,
                "montant": usage.montant,
                "reference": usage.reference,
                "impute_le": usage.impute_le,
            }
        )
    resultat = []
    for origine in origines:
        imputations = par_origine.get(origine.id, [])
        consomme = money(sum((u["montant"] for u in imputations), Decimal("0.00")))
        resultat.append((origine, consomme, imputations))
    return resultat


def etat_registre(
    db: Session,
    company_id: int,
    annee: int,
    *,
    resultat_avant_report: object | None = None,
) -> dict:
    """Etat complet du registre des deficits pour l'exercice `annee`.

    `resultat_avant_report` (benefice fiscal avant imputation) borne le montant
    reellement imputable : un deficit ne cree jamais de perte reportable
    negative.
    """
    annee = int(annee)
    origines = []
    for origine, consomme, imputations in _charger_origines(db, company_id):
        etat = etat_origine(
            origine.montant_origine,
            origine.fraction_amortissements,
            consomme,
            annee_origine=origine.annee_origine,
            annee=annee,
            verrouille=bool(origine.verrouille),
            imputations=imputations,
        )
        etat.update(
            {
                "id": origine.id,
                "justificatif": origine.justificatif,
                "verrouille_le": origine.verrouille_le,
                "imputations": imputations,
                "deja_impute_cet_exercice": any(
                    u["annee_imputation"] == annee for u in imputations
                ),
            }
        )
        origines.append(etat)

    total_origine = money(sum((o["montant_origine"] for o in origines), Decimal("0.00")))
    total_consomme = money(sum((o["consomme"] for o in origines), Decimal("0.00")))
    total_consomme_exercice = money(sum((o["consomme_exercice"] for o in origines), Decimal("0.00")))
    # Consommations par exercice (reconstituees depuis les imputations enregistrees).
    par_exercice: dict[int, Decimal] = {}
    for origine in origines:
        for consommation in origine["consommations"]:
            annee_consommation = consommation["annee_imputation"]
            par_exercice[annee_consommation] = money(
                par_exercice.get(annee_consommation, Decimal("0.00"))
                + consommation["ordinaire"]
                + consommation["amortissements"]
            )
    anomalies = [anomalie for origine in origines for anomalie in origine["anomalies"]]
    disponible_ordinaire = money(
        sum((o["ordinaire_disponible"] for o in origines), Decimal("0.00"))
    )
    disponible_amortissements = money(
        sum((o["amortissements_disponibles"] for o in origines), Decimal("0.00"))
    )
    disponible_total = money(disponible_ordinaire + disponible_amortissements)
    expirees = [
        {"annee_origine": o["annee_origine"], "perte_ordinaire": o["perte_ordinaire"]}
        for o in origines
        if o["delai_expire"] and o["perte_ordinaire"] > 0
    ]
    imputable = disponible_total
    if resultat_avant_report is not None:
        benefice = max(_resultat_signe(resultat_avant_report), Decimal("0.00"))
        # Le plafond porte sur le **total** consomme par l'exercice (consommations
        # deja enregistrees comprises), jamais sur la seule nouvelle demande.
        imputable = max(min(disponible_total, benefice - total_consomme_exercice), Decimal("0.00"))
    return {
        "annee": annee,
        "origines": origines,
        "origine_de_l_exercice": next(
            (o for o in origines if o["annee_origine"] == annee), None
        ),
        "total_origine": total_origine,
        "total_consomme": total_consomme,
        "total_consomme_exercice": total_consomme_exercice,
        "consommations_par_exercice": {
            annee_consommation: montant
            for annee_consommation, montant in sorted(par_exercice.items())
        },
        "anomalies": anomalies,
        "disponible_ordinaire": disponible_ordinaire,
        "disponible_amortissements": disponible_amortissements,
        "disponible_total": disponible_total,
        "disponible_restant": disponible_total,
        "disponible_imputable": imputable,
        "resultat_avant_report": (
            None if resultat_avant_report is None else _resultat_signe(resultat_avant_report)
        ),
        "expirees": expirees,
        "verrouillees": [o["annee_origine"] for o in origines if o["verrouille"]],
        "nb_origines": len(origines),
        "messages": [
            (
                f"Deficit {item['annee_origine']} : la part ordinaire de "
                f"{item['perte_ordinaire']:,.2f} DH n'est plus reportable "
                f"(delai de {DUREE_REPORT_DEFICITAIRE} exercices depasse)."
            )
            for item in expirees
        ],
    }


def disponible_reportable(db: Session, company_id: int, annee: int) -> Decimal:
    """Montant de deficit fiscal encore imputable sur l'exercice `annee`."""
    return etat_registre(db, company_id, annee)["disponible_imputable"]

def _resultat_signe(valeur: object) -> Decimal:
    """Resultat avant report : peut etre **negatif** (exercice deficitaire).

    Un resultat negatif n'est pas une erreur : il signifie simplement que
    l'exercice ne peut imputer aucun report (plafond nul).
    """
    try:
        return money(Decimal(str(valeur if valeur not in (None, "") else "0")))
    except Exception as exc:  # noqa: BLE001 - message metier explicite
        raise DeficitError(f"Montant invalide pour le resultat avant report : {valeur!r}") from exc


def _texte_justificatif(valeur: object) -> str:
    return " ".join(str(valeur or "").split())


def _refuser_origine(etat: dict, annee: int) -> None:
    """Refus explicite quand une origine n'est pas imputable sur `annee`."""
    if etat["statut"] == STATUT_NON_ENCORE_IMPUTABLE:
        raise DeficitError(
            f"Le deficit {etat['annee_origine']} ne peut pas s'imputer sur l'exercice {annee} : "
            "le report porte sur les exercices suivants uniquement (CGI art. 12)."
        )
    if etat["statut"] == STATUT_VERROUILLE:
        raise DeficitError(
            f"Le deficit {etat['annee_origine']} est verrouille : aucune imputation "
            "supplementaire n'est possible."
        )
    if etat["statut"] == STATUT_PARTIELLEMENT_EXPIRE:
        # L'expiration de la part ordinaire n'interdit pas l'imputation de la
        # fraction amortissements encore admissible (report sans limite de duree).
        if etat["amortissements_disponibles"] <= 0:
            raise DeficitError(
                f"Le deficit {etat['annee_origine']} n'est plus imputable : la part ordinaire "
                f"est expiree (dernier exercice {etat['dernier_exercice_imputation']}) et la "
                "fraction amortissements est elle aussi consommee."
            )
        return
    if etat["disponible"] <= 0:
        raise DeficitError(
            f"Le deficit {etat['annee_origine']} est epuise : aucun montant n'est disponible."
        )


def enregistrer_deficit(
    db: Session,
    company: Company,
    annee_origine: int,
    montant: object,
    *,
    fraction_amortissements: object = 0,
    justificatif: object = "",
    user_id: int | None = None,
    ip_address: str | None = None,
    commit: bool = True,
) -> dict:
    """Enregistre le deficit fiscal constate au titre de `annee_origine`.

    Une seule origine par exercice (anti double saisie) ; le justificatif est
    obligatoire (le deficit n'est pas un solde libre) ; l'exercice doit exister
    dans le dossier.
    """
    raise DeficitError('LAC-FISCAL-QUARANTINE : opérations fiscales définitives suspendues ; consultation et simulation uniquement.')
    annee_origine = int(annee_origine)
    # Verrou transactionnel du dossier avant la lecture d'unicite : deux saisies
    # concurrentes du meme exercice ne peuvent pas creer deux origines.
    verrouiller_dossier(db, company.id)
    get_fiscal_year(db, company.id, annee_origine)
    montant = _montant(montant, "le deficit")
    if montant <= 0:
        raise DeficitError("Un deficit fiscal a un montant strictement positif.")
    fraction = _montant(fraction_amortissements, "la fraction amortissements")
    if fraction > montant:
        raise DeficitError(
            "La fraction amortissements ne peut pas depasser le montant du deficit "
            f"({fraction:,.2f} > {montant:,.2f} DH)."
        )
    texte = _texte_justificatif(justificatif)
    if len(texte) < LONGUEUR_JUSTIFICATIF_MIN:
        raise DeficitError(
            "Le constat d'un deficit fiscal exige un justificatif d'au moins "
            f"{LONGUEUR_JUSTIFICATIF_MIN} caracteres (liasse deposee, controle fiscal, "
            "tableau de report)."
        )
    existant = db.execute(
        select(FiscalDeficit).where(
            FiscalDeficit.company_id == company.id,
            FiscalDeficit.annee_origine == annee_origine,
        )
    ).scalar_one_or_none()
    if existant is not None:
        raise DeficitError(
            f"Un deficit fiscal {annee_origine} est deja enregistre pour ce dossier "
            f"({existant.montant_origine:,.2f} DH) : aucune double saisie n'est admise."
        )
    deficit = FiscalDeficit(
        company_id=company.id,
        annee_origine=annee_origine,
        montant_origine=montant,
        fraction_amortissements=fraction,
        justificatif=texte,
        cree_par_id=user_id,
    )
    db.add(deficit)
    db.flush()
    log_action(
        db,
        "fiscal.deficit.enregistre",
        "fiscal_deficit",
        deficit.id,
        user_id,
        company.id,
        {
            "annee_origine": annee_origine,
            "montant_origine": str(montant),
            "fraction_amortissements": str(fraction),
        },
        ip_address,
    )
    if commit:
        db.commit()
        db.refresh(deficit)
    etat = etat_origine(
        deficit.montant_origine,
        deficit.fraction_amortissements,
        0,
        annee_origine=deficit.annee_origine,
        annee=deficit.annee_origine + 1,
    )
    etat["id"] = deficit.id
    return etat


def etat_origine(
    montant_origine: object,
    fraction_amortissements: object = 0,
    consomme: object = 0,
    *,
    annee_origine: int,
    annee: int,
    verrouille: bool = False,
    imputations: list[dict] | None = None,
) -> dict:
    """Etat **derive** d'une origine de deficit pour l'exercice `annee`.

    Les consommations sont reconstituees **chronologiquement** depuis les
    imputations reellement enregistrees (`fiscal_deficit_utilisations`) :

    - avant expiration du delai ordinaire, une imputation consomme la **part
      ordinaire** puis, au-dela, la **fraction amortissements** ;
    - apres expiration, elle ne consomme plus que la fraction amortissements
      encore admissible ;
    - la nature d'une consommation passee est **definitive** : elle ne change
      jamais lors du passage a un exercice ulterieur, et une consommation d'un
      exercice futur ne modifie jamais l'etat d'un exercice anterieur ;
    - une imputation hors delai, anterieure a l'origine ou superieure aux
      disponibilites est **signalee** (`anomalies`), jamais masquee par un
      plafonnement silencieux.

    `imputations` est la liste des consommations enregistrees
    (`annee_imputation`, `montant`, ...). Sans elle, `consomme` est rattache a
    l'exercice consulte (compatibilite des appels historiques).
    """
    total = money(Decimal(str(montant_origine)))
    fraction = min(_montant(fraction_amortissements, "la fraction amortissements"), total)
    ordinaire = money(total - fraction)
    premier, dernier = bornes_imputation(annee_origine)
    annee = int(annee)
    delai_expire = annee > dernier
    a_venir = annee < premier

    lignes = imputations
    if lignes is None:
        consomme_scalaire = _montant(consomme, "les imputations")
        lignes = (
            [{"annee_imputation": annee, "montant": consomme_scalaire}]
            if consomme_scalaire > 0
            else []
        )

    ordinaire_restant = ordinaire
    amortissements_restants = fraction
    consomme_ordinaire = Decimal("0.00")
    consomme_amortissements = Decimal("0.00")
    consommations: list[dict] = []
    anomalies: list[dict] = []
    consommations_futures = Decimal("0.00")
    for ligne in sorted(
        lignes, key=lambda u: (int(u.get("annee_imputation") or 0), u.get("id") or 0)
    ):
        annee_imputation = int(ligne.get("annee_imputation") or 0)
        montant = _montant(ligne.get("montant"), "une imputation du registre")
        if annee_imputation > annee:
            # Une consommation future ne modifie pas l'etat d'un exercice anterieur.
            consommations_futures = money(consommations_futures + montant)
            continue
        reste = montant
        part_ordinaire = Decimal("0.00")
        part_amortissements = Decimal("0.00")
        if annee_imputation < premier:
            # Imputation invalide : aucun solde admissible ne doit etre consomme.
            pass
        elif annee_imputation <= dernier:
            # Avant expiration : la part ordinaire d'abord, puis la fraction
            # amortissements (la part perissable d'abord).
            part_ordinaire = min(reste, max(ordinaire_restant, Decimal("0.00")))
            reste = money(reste - part_ordinaire)
            part_amortissements = min(reste, max(amortissements_restants, Decimal("0.00")))
            reste = money(reste - part_amortissements)
        else:
            # Apres expiration : seule la fraction amortissements reste admissible.
            part_amortissements = min(reste, max(amortissements_restants, Decimal("0.00")))
            reste = money(reste - part_amortissements)
        ordinaire_restant = money(ordinaire_restant - part_ordinaire)
        amortissements_restants = money(amortissements_restants - part_amortissements)
        consomme_ordinaire = money(consomme_ordinaire + part_ordinaire)
        consomme_amortissements = money(consomme_amortissements + part_amortissements)
        if annee_imputation < premier:
            anomalies.append(
                {
                    "code": "imputation_anterieure_a_l_origine",
                    "annee_origine": int(annee_origine),
                    "annee_imputation": annee_imputation,
                    "montant": montant,
                    "message": (
                        f"Imputation {annee_imputation} anterieure a l'exercice d'origine "
                        f"{annee_origine} : consommation incoherente avec le CGI art. 12."
                    ),
                }
            )
        elif annee_imputation > dernier and part_amortissements == 0:
            anomalies.append(
                {
                    "code": "imputation_hors_delai",
                    "annee_origine": int(annee_origine),
                    "annee_imputation": annee_imputation,
                    "montant": montant,
                    "message": (
                        f"Imputation {annee_imputation} du deficit {annee_origine} : delai "
                        "ordinaire expire et aucune fraction amortissements disponible."
                    ),
                }
            )
        if reste > 0:
            anomalies.append(
                {
                    "code": "imputation_superieure_au_disponible",
                    "annee_origine": int(annee_origine),
                    "annee_imputation": annee_imputation,
                    "montant": money(reste),
                    "message": (
                        f"Imputation {annee_imputation} du deficit {annee_origine} : "
                        f"{money(reste):,.2f} DH excedent les disponibilites de l'origine."
                    ),
                }
            )
        consommations.append(
            {
                "id": ligne.get("id"),
                "annee_imputation": annee_imputation,
                "montant": montant,
                "ordinaire": money(part_ordinaire),
                "amortissements": money(part_amortissements),
                "hors_disponibilite": money(reste),
                "reference": str(ligne.get("reference") or ""),
                "impute_le": ligne.get("impute_le"),
            }
        )

    # Soldes historiques / consommations de l'exercice / disponible restant sont
    # trois informations distinctes, jamais confondues.
    deja = money(consomme_ordinaire + consomme_amortissements)
    consomme_exercice = money(
        sum(
            (
                c["ordinaire"] + c["amortissements"]
                for c in consommations
                if c["annee_imputation"] == annee
            ),
            Decimal("0.00"),
        )
    )
    consomme_anterieur = money(deja - consomme_exercice)

    if verrouille:
        statut = STATUT_VERROUILLE
        ordinaire_disponible = Decimal("0.00")
        amortissements_disponibles = Decimal("0.00")
    elif a_venir:
        statut = STATUT_NON_ENCORE_IMPUTABLE
        ordinaire_disponible = Decimal("0.00")
        amortissements_disponibles = Decimal("0.00")
    elif delai_expire and ordinaire_restant > 0 and amortissements_restants > 0:
        # La part ordinaire est perdue, mais la fraction amortissements reste
        # imputable : ce n'est jamais un refus d'imputation en bloc.
        statut = STATUT_PARTIELLEMENT_EXPIRE
        ordinaire_disponible = Decimal("0.00")
        amortissements_disponibles = max(amortissements_restants, Decimal("0.00"))
    elif delai_expire:
        statut = STATUT_AMORTISSEMENTS_SEULS if amortissements_restants > 0 else STATUT_EPUISE
        ordinaire_disponible = Decimal("0.00")
        amortissements_disponibles = max(amortissements_restants, Decimal("0.00"))
    elif ordinaire_restant <= 0 and amortissements_restants <= 0:
        statut = STATUT_EPUISE
        ordinaire_disponible = Decimal("0.00")
        amortissements_disponibles = Decimal("0.00")
    else:
        statut = STATUT_DISPONIBLE
        ordinaire_disponible = max(ordinaire_restant, Decimal("0.00"))
        amortissements_disponibles = max(amortissements_restants, Decimal("0.00"))

    disponible = money(ordinaire_disponible + amortissements_disponibles)
    return {
        "annee_origine": int(annee_origine),
        "annee": int(annee),
        "montant_origine": total,
        "fraction_amortissements": fraction,
        "part_ordinaire": ordinaire,
        "consomme": deja,
        "consomme_historique": deja,
        "consomme_anterieur": consomme_anterieur,
        "consomme_exercice": consomme_exercice,
        "consomme_ordinaire": money(consomme_ordinaire),
        "consomme_amortissements": money(consomme_amortissements),
        "consommations_futures": consommations_futures,
        "consommations": consommations,
        "anomalies": anomalies,
        "ordinaire_restant": ordinaire_restant,
        "amortissements_restants": amortissements_restants,
        "ordinaire_disponible": ordinaire_disponible,
        "amortissements_disponibles": amortissements_disponibles,
        "disponible": disponible,
        "perte_ordinaire": ordinaire_restant if delai_expire else Decimal("0.00"),
        "premier_exercice_imputation": premier,
        "dernier_exercice_imputation": dernier,
        "delai_expire": delai_expire,
        "verrouille": bool(verrouille),
        "statut": statut,
        "statut_libelle": STATUT_LABELS[statut],
        "imputable": disponible > 0,
    }

def _consommations_de_l_exercice(origines: list[dict], annee: int) -> list[dict]:
    """Imputations deja enregistrees pour `annee` (reprise idempotente)."""
    return [
        {
            "deficit_id": etat["id"],
            "annee_origine": etat["annee_origine"],
            "montant": money(consommation["ordinaire"] + consommation["amortissements"]),
            "statut": "deja_impute",
        }
        for etat in origines
        for consommation in etat["consommations"]
        if consommation["annee_imputation"] == annee
    ]


def _plan_fifo(origines: list[dict], montant: Decimal) -> tuple[list[dict], list[dict]]:
    """Repartit `montant` sur les origines, de la plus ancienne a la plus recente."""
    allocations: list[dict] = []
    deja: list[dict] = []
    restant = montant
    for etat in origines:
        if etat["deja_impute_cet_exercice"]:
            deja.append(
                {
                    "deficit_id": etat["id"],
                    "annee_origine": etat["annee_origine"],
                    "montant": next(
                        (
                            u["montant"]
                            for u in etat["imputations"]
                            if u["annee_imputation"] == etat["annee"]
                        ),
                        Decimal("0.00"),
                    ),
                    "statut": "deja_impute",
                }
            )
            continue
        if restant <= 0 or not etat["imputable"]:
            continue
        part = min(etat["disponible"], restant)
        allocations.append(
            {
                "deficit_id": etat["id"],
                "annee_origine": etat["annee_origine"],
                "montant": money(part),
                "disponible_avant": etat["disponible"],
                "disponible_apres": money(etat["disponible"] - part),
                "statut": "impute",
            }
        )
        restant = money(restant - part)
    return allocations, deja


def imputer_deficits(
    db: Session,
    company: Company,
    annee: int,
    montant: object | None = None,
    *,
    allocations: list[dict] | None = None,
    resultat_avant_report: object | None = None,
    reference: str = "",
    user_id: int | None = None,
    simulation: bool = False,
    ip_address: str | None = None,
    commit: bool = True,
) -> dict:
    """Impute des deficits reportables sur le benefice de l'exercice `annee`.

    Sans `allocations`, la repartition suit la **seniorite** (deficit le plus
    ancien d'abord). Le montant impute ne peut depasser ni le disponible du
    registre ni le benefice avant report. `simulation=True` calcule la
    repartition **sans rien ecrire** (ni ligne, ni trace d'audit) ; un exercice
    verrouille refuse toute imputation reelle.
    """
    raise DeficitError('LAC-FISCAL-QUARANTINE : opérations fiscales définitives suspendues ; consultation et simulation uniquement.')
    annee = int(annee)
    if allocations is not None:
        total_demande = money(
            sum((_montant(a.get("montant"), "l'allocation") for a in allocations), Decimal("0"))
        )
        if montant is None:
            montant = total_demande
        elif _montant(montant, "l'imputation") != total_demande:
            raise DeficitError(
                "Les allocations ne totalisent pas le montant a imputer "
                f"({total_demande:,.2f} DH au lieu de {_montant(montant, 'x'):,.2f} DH)."
            )
    montant = _montant(montant, "l'imputation")
    if montant <= 0:
        raise DeficitError("Le montant a imputer doit etre strictement positif.")

    # --- Plafond fiscal : etabli cote serveur, jamais fourni par le client ----
    benefice: Decimal | None = None
    avertissements: list[str] = []
    if not simulation:
        if resultat_avant_report is None:
            # Plafond reconstitue par le **calcul fiscal du dossier** (resultat
            # avant impot) : le montant du navigateur n'autorise jamais une
            # consommation de deficit.
            from app.services.fiscal_liasse import resultat_avant_impot

            base = resultat_avant_impot(db, company.id, annee)
            derive = max(money(base["resultat_avant_impot"]), Decimal("0"))
            benefice = derive if derive > 0 else None
            if benefice is None:
                avertissements.append(
                    "Aucun resultat fiscal positif etabli pour l'exercice : le plafond "
                    "d'imputation n'est pas verifiable (a valider avant depot de la liasse)."
                )
        else:
            benefice = max(_montant(resultat_avant_report, "le resultat avant report"), Decimal("0"))
        if reference and len(_texte_justificatif(reference)) < LONGUEUR_REFERENCE_MIN:
            raise DeficitError(
                "La reference justificative d'une imputation definitive est trop courte : "
                "indiquez la piece qui autorise la consommation (liasse, declaration "
                "deposee, avis de verification)."
            )

    # Verrou transactionnel du dossier AVANT toute lecture ou mutation : deux
    # sessions concurrentes ne peuvent pas consommer le meme disponible.
    verrouiller_dossier(db, company.id)
    exercice = get_fiscal_year(db, company.id, annee)
    if exercice.status == "locked" and not simulation:
        raise DeficitError(
            f"Exercice {annee} verrouille : l'imputation des deficits fiscaux n'est plus "
            "modifiable (la liasse est deposee)."
        )
    if not simulation:
        decl = declaration_deposee(db, company.id, annee)
        if decl is not None:
            raise DeficitError(
                f"La declaration de liasse {annee} est deja deposee ({decl.statut}) : "
                "l'imputation definitive n'est plus modifiable, une procedure de "
                "rectification est requise."
            )
    if benefice is not None and montant > benefice:
        raise DeficitError(
            f"Le montant impute ({montant:,.2f} DH) depasse le benefice fiscal avant "
            f"report ({benefice:,.2f} DH) : un deficit ne cree jamais de perte."
        )

    registre = etat_registre(db, company.id, annee, resultat_avant_report=benefice)
    etats = {etat["id"]: etat for etat in registre["origines"]}
    deja_exercice = registre["total_consomme_exercice"]
    if benefice is not None and montant > money(benefice - deja_exercice):
        raise DeficitError(
            f"Le benefice fiscal avant report ({benefice:,.2f} DH) est deja consomme a "
            f"hauteur de {deja_exercice:,.2f} DH pour l'exercice {annee} : "
            f"{montant:,.2f} DH supplementaires depassent le plafond "
            f"({money(benefice - deja_exercice):,.2f} DH restants)."
        )
    plan: list[dict] = []
    deja_imputes: list[dict] = []
    if allocations is None:
        # Idempotence : si le montant demande est deja integralement consomme pour
        # l'exercice, la requete ne consomme rien de plus.
        cible = money(montant - deja_exercice)
        if cible <= 0:
            deja_imputes = _consommations_de_l_exercice(registre["origines"], annee)
        else:
            plan, _ = _plan_fifo(registre["origines"], cible)
            deja_imputes = _consommations_de_l_exercice(registre["origines"], annee)
    else:
        identifiants = [
            int(item.get("deficit_id"))
            for item in allocations
            if item.get("deficit_id") is not None
        ]
        if len(identifiants) != len(set(identifiants)):
            doublon = next(i for i in identifiants if identifiants.count(i) > 1)
            etat_doublon = etats.get(doublon)
            libelle = etat_doublon["annee_origine"] if etat_doublon else doublon
            raise DeficitError(
                f"Le deficit {libelle} apparait deux fois dans les allocations : "
                "chaque origine ne s'impute qu'une fois par exercice."
            )
        vus: set[int] = set()
        for item in allocations:
            identifiant = item.get("deficit_id")
            etat = etats.get(int(identifiant)) if identifiant is not None else None
            if etat is None:
                raise DeficitIntrouvable(
                    f"Aucun deficit fiscal {identifiant!r} dans le dossier {company.id} : "
                    "l'imputation ne franchit jamais le perimetre du dossier."
                )
            if int(identifiant) in vus:
                raise DeficitError(
                    f"Le deficit {etat['annee_origine']} apparait deux fois dans les "
                    "allocations : chaque origine ne s'impute qu'une fois par exercice."
                )
            vus.add(int(identifiant))
            part = _montant(item.get("montant"), "l'allocation")
            if part <= 0:
                raise DeficitError("Une allocation de deficit doit etre strictement positive.")
            consommation_exercice = next(
                (c for c in etat["consommations"] if c["annee_imputation"] == annee), None
            )
            if etat["deja_impute_cet_exercice"]:
                # Idempotence stricte : une reprise a l'identique n'ajoute rien,
                # une demande divergente est refusee (aucune double consommation).
                deja_montant = (
                    money(consommation_exercice["ordinaire"] + consommation_exercice["amortissements"])
                    if consommation_exercice is not None
                    else Decimal("0.00")
                )
                if deja_montant != part:
                    raise DeficitError(
                        f"Le deficit {etat['annee_origine']} est deja impute sur {annee} "
                        f"pour {deja_montant:,.2f} DH : une demande de {part:,.2f} DH ne peut "
                        "pas etre rejouee (idempotence stricte de l'imputation)."
                    )
                deja_imputes.append(
                    {
                        "deficit_id": etat["id"],
                        "annee_origine": etat["annee_origine"],
                        "montant": deja_montant,
                        "statut": "deja_impute",
                    }
                )
                continue
            _refuser_origine(etat, annee)
            if part > etat["disponible"]:
                raise DeficitError(
                    f"Le deficit {etat['annee_origine']} ne dispose que de "
                    f"{etat['disponible']:,.2f} DH : {part:,.2f} DH ne peuvent pas etre imputes."
                )
            plan.append(
                {
                    "deficit_id": etat["id"],
                    "annee_origine": etat["annee_origine"],
                    "montant": part,
                    "disponible_avant": etat["disponible"],
                    "disponible_apres": money(etat["disponible"] - part),
                    "statut": "impute",
                }
            )

    total_impute = money(sum((a["montant"] for a in plan), Decimal("0")))
    total_deja = money(sum((a["montant"] for a in deja_imputes), Decimal("0")))
    resultat: dict = {
        "annee": annee,
        "montant_demande": montant,
        "simulation": bool(simulation),
        "allocations": plan + deja_imputes,
        "total_impute": total_impute,
        "total_deja_impute": total_deja,
        "solde_non_impute": money(
            max(montant - total_impute - total_deja, Decimal("0"))
        ),
        "plafond_benefice": benefice,
        "plafond_verifie_serveur": benefice is not None,
        "avertissements": avertissements,
        "registre": registre,
    }
    if not plan:
        suffisant = total_deja >= montant
        resultat["statut"] = "deja_impute" if suffisant else "aucun_deficit"
        resultat["message"] = (
            "Imputation deja enregistree pour cet exercice (aucune ecriture ajoutee)."
            if suffisant
            else "Aucun deficit reportable disponible pour cet exercice."
        )
        return resultat
    if simulation:
        resultat["statut"] = "simule"
        resultat["message"] = (
            f"Simulation : {total_impute:,.2f} DH imputables sur {annee}. "
            "Aucune ecriture n'a ete enregistree."
        )
        return resultat

    for allocation in plan:
        db.add(
            FiscalDeficitUsage(
                deficit_id=allocation["deficit_id"],
                company_id=company.id,
                annee_imputation=annee,
                montant=allocation["montant"],
                reference=reference,
                impute_par_id=user_id,
            )
        )
    db.flush()
    log_action(
        db,
        "fiscal.deficit.impute",
        "fiscal_deficit",
        None,
        user_id,
        company.id,
        {
            "annee": annee,
            "total_impute": str(total_impute),
            "allocations": [
                {"annee_origine": a["annee_origine"], "montant": str(a["montant"])} for a in plan
            ],
        },
        ip_address,
    )
    if commit:
        db.commit()
    resultat["registre"] = etat_registre(db, company.id, annee)
    resultat["statut"] = "impute"
    resultat["message"] = f"{total_impute:,.2f} DH de deficits imputes sur {annee}."
    return resultat


def verrouiller_deficit(
    db: Session,
    company: Company,
    deficit_id: int,
    *,
    motif: object = "",
    user_id: int | None = None,
    ip_address: str | None = None,
    commit: bool = True,
) -> dict:
    """Verrouille une origine de deficit : elle ne bougera plus."""
    raise DeficitError('LAC-FISCAL-QUARANTINE : opérations fiscales définitives suspendues ; consultation et simulation uniquement.')
    verrouiller_dossier(db, company.id)
    deficit = db.execute(
        select(FiscalDeficit).where(
            FiscalDeficit.company_id == company.id, FiscalDeficit.id == int(deficit_id)
        )
    ).scalar_one_or_none()
    if deficit is None:
        raise DeficitIntrouvable(f"Aucun deficit fiscal {deficit_id} dans le dossier {company.id}.")
    if deficit.verrouille:
        return {
            "id": deficit.id,
            "annee_origine": deficit.annee_origine,
            "statut": "deja_verrouille",
            "message": f"Le deficit {deficit.annee_origine} est deja verrouille.",
        }
    deficit.verrouille = True
    deficit.verrouille_le = datetime.now()
    deficit.verrouille_par_id = user_id
    log_action(
        db,
        "fiscal.deficit.verrouille",
        "fiscal_deficit",
        deficit.id,
        user_id,
        company.id,
        {"annee_origine": deficit.annee_origine, "motif": _texte_justificatif(motif)},
        ip_address,
    )
    if commit:
        db.commit()
    return {
        "id": deficit.id,
        "annee_origine": deficit.annee_origine,
        "statut": "verrouille",
        "message": (
            f"Deficit {deficit.annee_origine} verrouille : il ne peut plus etre impute "
            "ni modifie."
        ),
    }
