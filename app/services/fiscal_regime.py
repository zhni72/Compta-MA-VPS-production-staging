"""R01-B : qualification du regime d'IS d'un exercice (CGI art. 19, 247-XXXVII-A).

**Principe** : le regime d'IS n'est jamais deduit d'un montant ou d'une activite.
Il est *qualifie* par le comptable, exercice par exercice, dans le registre
`fiscal_regime_qualifications` (migration additive, table dediee). Le regime de
droit commun reste le defaut ; tout regime derogatoire (taux specifique de 20 %,
industriel, financier, CFC/ZAI, convention d'investissement) exige un
**justificatif** ecrit.

**Historique 100 M DH (CGI art. 247-XXXVII-A)** : le taux des grandes entreprises
s'applique si le benefice net fiscal atteint 100 M DH **ou** si l'entreprise a
realise un benefice >= 100 M DH au titre de l'un des exercices precedents. Cette
condition est une **qualification** (elle ne se devine pas depuis le seul
resultat de l'exercice) : elle est stockee (`historique_100m`) et signalee
comme « a qualifier » dans les controles tant qu'elle ne l'est pas.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import log_action
from app.core.rates_ma import IS_LARGE_COMPANY_THRESHOLD, money, resolve_is_rate
from app.models import Company, FiscalRegimeQualification
from app.models.fiscal import (
    REGIME_IS_LABELS,
    REGIME_IS_STANDARD,
    REGIMES_IS_PARTICULIERS,
    REGIMES_IS_QUALIFIABLES,
)
from app.services.accounting import AccountingError, get_fiscal_year

# Un justificatif de regime derogatoire doit etre exploitable : une simple
# coche ne suffit pas (exigence de tracabilite de la recette fiscale).
LONGUEUR_JUSTIFICATIF_MIN = 10


class RegimeIsError(AccountingError):
    """Qualification de regime d'IS refusee (regle fiscale ou justification)."""


def _texte_justificatif(valeur: object) -> str:
    """Normalise un justificatif (espaces superflus supprimes, jamais tronque)."""
    return " ".join(str(valeur or "").split())


def qualification(db: Session, company_id: int, annee: int) -> FiscalRegimeQualification | None:
    """Ligne de qualification de l'exercice, si elle existe (lecture seule)."""
    return db.execute(
        select(FiscalRegimeQualification).where(
            FiscalRegimeQualification.company_id == company_id,
            FiscalRegimeQualification.annee == int(annee),
        )
    ).scalar_one_or_none()


def _a_qualifier(montant: Decimal, qualification_existante: bool) -> str:
    """Motif pour lequel l'historique 100 M DH doit encore etre qualifie."""
    if qualification_existante:
        return ""
    if montant < IS_LARGE_COMPANY_THRESHOLD:
        return ""
    return (
        f"Benefice net fiscal de {montant:,.2f} DH >= {IS_LARGE_COMPANY_THRESHOLD:,.0f} DH : "
        "le regime des grandes entreprises (CGI art. 247-XXXVII-A) s'applique, ainsi que "
        "l'historique de benefice 100 M DH des exercices precedents. Qualifiez le regime "
        "de l'exercice (ecran Regime IS) avant de deposer la liasse."
    )


def _motif_qualification_manquante(annee: int) -> str:
    """Motif **non bloquant** : aucun regime n'est qualifie pour l'exercice.

    Le regime de droit commun s'applique par defaut, mais il n'est jamais
    *deduit* : l'absence de qualification est signalee quel que soit le montant
    du benefice (y compris sous le seuil de 100 M DH).
    """
    return (
        f"Aucune qualification de regime d'IS n'est enregistree pour l'exercice {annee} : "
        "le regime de droit commun s'applique par defaut, sans deduction. Qualifiez le "
        "regime de l'exercice (ecran Regime IS) avant de deposer la liasse."
    )


def etat_regime_is(
    db: Session,
    company: Company,
    annee: int,
    *,
    bnf: object | None = None,
) -> dict:
    """Etat complet du regime d'IS de l'exercice (registre + bareme applicable).

    `bnf` (benefice net fiscal de reference) sert uniquement a (a) exposer le taux
    qui s'appliquerait avec le regime retenu et (b) signaler que l'historique
    100 M DH doit etre qualifie. Il ne modifie **jamais** le regime retenu.
    """
    ligne = qualification(db, company.id, annee)
    regime = ligne.regime if ligne is not None else REGIME_IS_STANDARD
    montant = money(Decimal(str(bnf))) if bnf is not None else Decimal("0.00")
    taux: Decimal | None = None
    bareme_disponible = True
    motif = ""
    if bnf is not None:
        try:
            taux = resolve_is_rate(
                montant,
                regime,
                annee=int(annee),
                high_profit_history=bool(ligne.historique_100m) if ligne else False,
            )
        except ValueError:
            # Exercice non parametre : le calcul d'IS signalera l'absence de
            # bareme ; l'ecran de qualification reste consultable.
            bareme_disponible = False
        motif = _a_qualifier(montant, ligne is not None)
    return {
        "annee": int(annee),
        "qualifie": ligne is not None,
        "regime": regime,
        "regime_libelle": REGIME_IS_LABELS.get(regime, regime),
        "particulier": regime in REGIMES_IS_PARTICULIERS,
        "source": "registre" if ligne is not None else "defaut",
        "historique_100m": bool(ligne.historique_100m) if ligne is not None else False,
        "bnf_reference": ligne.bnf_reference if ligne is not None else Decimal("0.00"),
        "justificatif": ligne.justificatif if ligne is not None else "",
        "qualifie_le": ligne.qualifie_le if ligne is not None else None,
        "qualifie_par_id": ligne.qualifie_par_id if ligne is not None else None,
        "taux": taux,
        "bareme_disponible": bareme_disponible,
        "seuil_large_entreprise": money(IS_LARGE_COMPANY_THRESHOLD),
        "a_qualifier": bool(motif),
        "motif_a_qualifier": motif,
        # Signal **non bloquant** : l'exercice n'a aucune qualification, quel que
        # soit le montant du benefice (le regime n'est jamais deduit).
        "qualification_manquante": ligne is None,
        "motif_qualification_manquante": (
            _motif_qualification_manquante(int(annee)) if ligne is None else ""
        ),
        "regime_derogatoire_non_qualifie": ligne is None,
    }


def regime_pour_calcul(db: Session, company_id: int, annee: int) -> dict:
    """Regime retenu pour le calcul d'IS (jamais devine, jamais extrapole)."""
    ligne = qualification(db, company_id, annee)
    if ligne is None:
        return {
            "regime": REGIME_IS_STANDARD,
            "historique_100m": False,
            "qualifie": False,
            "source": "defaut",
            "qualification_manquante": True,
            "motif_qualification_manquante": _motif_qualification_manquante(int(annee)),
        }
    return {
        "regime": ligne.regime,
        "historique_100m": bool(ligne.historique_100m),
        "qualifie": True,
        "source": "registre",
        "qualification_manquante": False,
        "motif_qualification_manquante": "",
    }


def qualifier_regime_is(
    db: Session,
    company: Company,
    annee: int,
    *,
    regime: str = REGIME_IS_STANDARD,
    bnf_reference: object | None = None,
    historique_100m: bool = False,
    justificatif: object = "",
    user_id: int | None = None,
    ip_address: str | None = None,
    commit: bool = True,
) -> dict:
    """Enregistre (ou met a jour) la qualification du regime d'IS de l'exercice.

    Refus explicites : regime inconnu, justificatif absent pour un regime
    derogatoire ou pour l'historique 100 M DH, exercice inexistant, exercice
    **verrouille** (la qualification d'un exercice clos et verrouille ne se
    modifie plus). L'ecriture est tracee dans le journal d'audit de la societe.
    """
    raise RegimeIsError('LAC-FISCAL-QUARANTINE : opérations fiscales définitives suspendues ; consultation et simulation uniquement.')
    annee = int(annee)
    if regime not in REGIMES_IS_QUALIFIABLES:
        raise RegimeIsError(
            f"Regime d'IS inconnu : {regime!r}. Valeurs admises : "
            + ", ".join(REGIMES_IS_QUALIFIABLES)
        )
    exercice = get_fiscal_year(db, company.id, annee)
    # C05 : le verrou de l'exercice est verifie **avant** la creation comme avant
    # la modification — un exercice clos n'acquiert pas de qualification nouvelle.
    if exercice.status == "locked":
        raise RegimeIsError(
            f"Exercice {annee} verrouille : sa qualification de regime d'IS n'est plus "
            "modifiable (ni creation, ni requalification apres depot de la liasse)."
        )
    texte = _texte_justificatif(justificatif)
    if regime in REGIMES_IS_PARTICULIERS and len(texte) < LONGUEUR_JUSTIFICATIF_MIN:
        raise RegimeIsError(
            f"Le regime « {REGIME_IS_LABELS.get(regime, regime)} » est derogatoire : "
            f"un justificatif d'au moins {LONGUEUR_JUSTIFICATIF_MIN} caracteres est exige "
            "(reference de la convention, de l'agrement ou de la loi de finances)."
        )
    if historique_100m and len(texte) < LONGUEUR_JUSTIFICATIF_MIN:
        raise RegimeIsError(
            "L'historique de benefice 100 M DH (CGI art. 247-XXXVII-A) est une "
            "qualification : indiquez le justificatif (exercice et montant du benefice "
            "anterieur retenu)."
        )
    montant = money(Decimal(str(bnf_reference))) if bnf_reference not in (None, "") else Decimal(
        "0.00"
    )
    if montant < 0:
        raise RegimeIsError("Le benefice net fiscal de reference ne peut pas etre negatif.")

    ligne = qualification(db, company.id, annee)
    if ligne is not None:
        if exercice.status == "locked":
            raise RegimeIsError(
                f"Exercice {annee} verrouille : sa qualification de regime d'IS n'est plus "
                "modifiable. Conservez la qualification existante."
            )
        avant = {
            "regime": ligne.regime,
            "historique_100m": bool(ligne.historique_100m),
            "bnf_reference": str(ligne.bnf_reference),
        }
    else:
        avant = None
        ligne = FiscalRegimeQualification(company_id=company.id, annee=annee)
        db.add(ligne)

    ligne.regime = regime
    ligne.bnf_reference = montant
    ligne.historique_100m = bool(historique_100m)
    ligne.justificatif = texte
    ligne.qualifie_par_id = user_id
    ligne.qualifie_le = datetime.now()
    db.flush()  # identifiant disponible pour la trace d'audit
    log_action(
        db,
        "fiscal.regime_is.qualifie",
        "fiscal_regime_qualification",
        ligne.id,
        user_id,
        company.id,
        {
            "annee": annee,
            "avant": avant,
            "apres": {
                "regime": regime,
                "historique_100m": bool(historique_100m),
                "bnf_reference": str(montant),
            },
        },
        ip_address,
    )
    if commit:
        db.commit()
        db.refresh(ligne)
    return etat_regime_is(db, company, annee, bnf=montant)
