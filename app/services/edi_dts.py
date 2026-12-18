"""LR02 — contrôle préparatoire des traitements et salaires.

Les montants proviennent des bulletins validés ou payés, sans recalcul. Les
catégories et l'année effective des versements restent à qualifier. Les
correspondances certaines de l'annexe DTS V5.1 sont disponibles dans un document
interne à racine non DGI. EDI et enregistrement des dépôts restent suspendus.
Le PDF et la consultation EFI sont exclusivement préparatoires.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from xml.sax.saxutils import escape

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.rates_ma import money
from app.models import Company, Employee, TaxDeclaration
from app.models.payroll import PAYROLL_STATUS_VALIDATED, PAYROLL_STATUS_PAID
from app.models.declaration import (
    DECLARATION_DTS,
    DEPOT_EDI,
    DEPOT_EFI,
    DEPOT_MODES,
)
from app.services.accounting import AccountingError
from app.services.payroll import (
    _bulletins_annee,
    CLES_COTISATIONS,
)
from app.services.reporting import movements, year_bounds
from app.services.fiscal_evidence_store import evidence_summary

MODE_DTS = (DEPOT_EDI, DEPOT_EFI)
RACINES_CHARGES_PERSONNEL = ("617",)
DTS_HOLD = "LR02-DTS : sortie réglementaire suspendue — correspondances, données déclaratives et XSD non qualifiés."
MAX_XML_BYTES = 1_000_000  # limite de format des teleservices (comme la TVA RD)

# ---------------------------------------------------------------------------
# Modele EDI officiel V5.1 : categories de personnel et racine du fichier
# ---------------------------------------------------------------------------
# L'exemple officiel (`EDI_DTS_Exemples_V5.1.xml`) distingue **trois listes** :
# personnel permanent (PP), personnel occasionnel (PO) et stagiaires (STG). La
# correspondance avec les types de contrat est **une hypothese de travail** a
# confirmer par l'expert-comptable (voir CDC § 9.14, ambiguite A17).
CATEGORIE_PERMANENT = "PP"
CATEGORIE_OCCASIONNEL = "PO"
CATEGORIE_STAGIAIRE = "STG"
CONTRATS_PERMANENTS = ("cdi", "cdd")
CONTRATS_OCCASIONNELS = ("anapec", "interim")
CONTRATS_STAGIAIRES = ("stage", "apprentissage")
CATEGORIE_LABELS = {
    CATEGORIE_PERMANENT: "Personnel permanent",
    CATEGORIE_OCCASIONNEL: "Personnel occasionnel",
    CATEGORIE_STAGIAIRE: "Stagiaires",
}
RACINE_XML = "TraitementEtSalaire"
SCHEMA_XML = "traitementSalaire.xsd"
ESPACE_XSI = "http://www.w3.org/2001/XMLSchema-instance"


def categorie_personnel(employe: Employee) -> str:
    """Categorie de la DTS (PP / PO / STG) deduite du type de contrat."""
    contrat = (employe.type_contrat or "").lower()
    if contrat in CONTRATS_STAGIAIRES:
        return CATEGORIE_STAGIAIRE
    if contrat in CONTRATS_OCCASIONNELS:
        return CATEGORIE_OCCASIONNEL
    return CATEGORIE_PERMANENT if contrat in CONTRATS_PERMANENTS else "INCONNUE"


def nom_et_prenom(nom_complet: str | None) -> tuple[str, str]:
    """Separe nom et prenom (le formulaire 9421 les demande distinctement).

    Le modele interne ne porte qu'un champ `nom` : le premier mot est considere
    comme le **nom** et le reste comme le **prenom** (hypothese a confirmer, voir
    CDC § 9.14, ambiguite A18).
    """
    morceaux = str(nom_complet or "").strip().split(maxsplit=1)
    if not morceaux:
        return "", ""
    if len(morceaux) == 1:
        return morceaux[0], ""
    return morceaux[0], morceaux[1]


class DtsError(AccountingError):
    """Erreur de preparation ou de generation de la DTS « 9421 »."""


# ---------------------------------------------------------------------------
# Modele de declaration (donnees de la DTS)
# ---------------------------------------------------------------------------
def _salarie_dts(employe: Employee, bulletins: list) -> dict:
    """Cumuls historiques validés. La catégorie reste une hypothèse interne."""
    def cumul(champ):
        return money(sum((getattr(b, champ) for b in bulletins), Decimal('0')))
    nom, prenom = None, None
    brut = cumul('brut_imposable')
    net_imp = cumul('net_imposable')
    frais = cumul('frais_professionnels')
    cotisations_deductibles = money(cumul('cnss_salariale') + cumul('amo_salariale') + cumul('retraite'))
    deductions = money(frais + cotisations_deductibles)
    return {
        'matricule': employe.matricule, 'nom': nom, 'prenom': prenom,
        'nom_complet': employe.nom, 'categorie': categorie_personnel(employe),
        'categorie_qualifiee': False, 'identite_qualifiee': False, 'montant_effectivement_verse': None, 'cin': employe.cin, 'numero_cnss': employe.cnss,
        'situation_familiale': employe.situation_familiale,
        'personnes_a_charge': employe.personnes_a_charge,
        'date_entree': employe.date_entree, 'date_sortie': employe.date_sortie,
        'fonction': employe.fonction, 'adresse': employe.adresse,
        'exonere_art_57_20': bool(employe.exoneration_art_57_20),
        'brut_imposable': brut, 'net_imposable': net_imp,
        'frais_professionnels': frais, 'cotisations_deductibles_bulletins': cotisations_deductibles,
        'total_deductions_bulletins': deductions,
        'deductions_rapprochees': money(brut-net_imp) == deductions,
        'cotisations_sociales': cumul('cotisations_salariales'),
        'ir_retenu': cumul('ir'), 'net_a_payer': cumul('net'),
        'cout_employeur': cumul('cout_employeur'),
        'mois': sorted({b.periode for b in bulletins}),
        'mois_non_payes': sorted({b.periode for b in bulletins if b.run.statut != PAYROLL_STATUS_PAID}),
        'mois_paiement_hors_exercice': sorted({b.periode for b in bulletins if b.run.date_paiement is None or b.run.date_paiement.year != int(b.periode[:4])}),
    }


def construire_dts(
    db: Session, company: Company, annee: int, *, mode: str = DEPOT_EDI
) -> dict:
    """Construit la DTS d'un exercice a partir des bulletins valides.

    Retourne le **modele declaratif** (declarant, personnel permanent, salaries
    exoneres art. 57-20°, cotisations, totaux) et les **controles** : coherence
    des identifiants, reconciliation avec la comptabilite (comptes `617x`) et
    avertissement sur l'absence de XSD officiel (ecart n° 6).
    """
    if mode not in DEPOT_MODES:
        raise DtsError(
            f"Mode de dépôt « {mode} » inconnu (valeurs admises : "
            f"{', '.join(DEPOT_MODES)})."
        )
    tous_bulletins = _bulletins_annee(db, company.id, annee)
    bulletins = [b for b in tous_bulletins if b.run.company_id == company.id
                 and b.run.statut in (PAYROLL_STATUS_VALIDATED, PAYROLL_STATUS_PAID)]
    if not bulletins:
        raise DtsError(
            f"Aucun bulletin de paie pour l'exercice {annee} : la DTS « 9421 » ne "
            "peut pas être préparée (préparez et validez la paie)."
        )
    employes: dict[int, Employee] = {}
    for bulletin in bulletins:
        employe = db.get(Employee, bulletin.employee_id)
        if employe is None or employe.company_id != company.id:
            raise DtsError("Bulletin sans salarié cohérent dans le dossier.")
        employes.setdefault(employe.id, employe)
    salaries = [
        _salarie_dts(employe, [b for b in bulletins if b.employee_id == employe.id])
        for employe in sorted(employes.values(), key=lambda item: item.matricule)
    ]
    permanents = [s for s in salaries if s["categorie"] == CATEGORIE_PERMANENT]
    occasionnels = [s for s in salaries if s["categorie"] == CATEGORIE_OCCASIONNEL]
    stagiaires = [s for s in salaries if s["categorie"] == CATEGORIE_STAGIAIRE]
    exoneres = [s for s in salaries if s["exonere_art_57_20"]]
    pp_mappables = not any(s["exonere_art_57_20"] for s in permanents)
    po_mappables = not any(s["exonere_art_57_20"] for s in occasionnels)
    stg_mappables = not any(s["exonere_art_57_20"] for s in stagiaires)
    cotisations = {cle: money(sum((getattr(b, cle) for b in bulletins), Decimal('0')))
                   for cle in CLES_COTISATIONS}
    cotisations['brut'] = money(sum((b.brut_imposable for b in bulletins), Decimal('0')))
    cotisations['total_cnss'] = money(sum((cotisations[c] for c in (
        'cnss_salariale', 'amo_salariale', 'cnss_patronale', 'amo_patronale',
        'prestations_familiales', 'taxe_formation')), Decimal('0')))

    def total(lignes: list[dict], cle: str) -> Decimal:
        return money(sum((ligne[cle] for ligne in lignes), Decimal("0")))

    modele = {
        "type": DECLARATION_DTS,
        "statut_reglementaire": "HOLD", "depot_autorise": False,
        "message": DTS_HOLD,
        "source": "bulletins validés ou payés de la période de paie (pas preuve des sommes versées dans l'année)",
        "bulletins_exclus": len(tous_bulletins) - len(bulletins),
        "justificatifs": evidence_summary(db, company.id, *year_bounds(annee), "dts_"),
        "annee": annee,
        "mode": mode,
        "periode": str(annee),
        "declarant": {
            "identifiant_fiscal": company.fiscal_id,
            "nom": company.name,
            "ice": company.ice,
            "numero_cnss": company.cnss_number,
            "rc": company.rc,
            "adresse": company.address,
            "ville": company.city,
        },
        # Listes officielles de la declaration (onglets du formulaire 9421)
        "personnel_permanent": permanents,
        "personnel_occasionnel": occasionnels,
        "stagiaires": stagiaires,
        "personnel_non_classe": [s for s in salaries if s["categorie"] == "INCONNUE"],
        # Vue interne : salaries beneficiant de l'exoneration art. 57-20°
        "salaries_exoneres": exoneres,
        "cotisations": cotisations,
        "totaux": {
            "nb_salaries": len(salaries),
            "brut_imposable": total(salaries, "brut_imposable"),
            "net_imposable": total(salaries, "net_imposable"),
            "frais_professionnels": total(salaries, "frais_professionnels"),
            "total_deductions_bulletins": total(salaries, "total_deductions_bulletins"),
            "cotisations_sociales": total(salaries, "cotisations_sociales"),
            "ir_retenu": total(salaries, "ir_retenu"),
            "net_a_payer": total(salaries, "net_a_payer"),
            "cnss_total": cotisations["total_cnss"],
            "cout_employeur": total(salaries, "cout_employeur"),
        },
        # Seules les correspondances directement documentées sont proposées.
        # Les catégories sont provisoires ; None signifie non renseignable,
        # jamais un montant nul supposé.
        "nature_totaux_edi": "correspondances_hypothetiques_non_declaratives",
        "totaux_edi": {
            "totalMtRevenuBrutImposablePP": total(permanents, "brut_imposable") if pp_mappables else None,
            "totalMtRevenuNetImposablePP": total(permanents, "net_imposable") if pp_mappables else None,
            "totalMtTotalDeductionPP": total(permanents, "total_deductions_bulletins") if pp_mappables and all(s['deductions_rapprochees'] for s in permanents) else None,
            "totalMtIrPrelevePP": total(permanents, "ir_retenu") if pp_mappables else None,
            "totalMtBrutSommesPO": None, "totalIrPrelevePO": total(occasionnels, "ir_retenu") if po_mappables else None,
            "totalMtBrutTraitSalaireSTG": None, "totalMtBrutIndemnitesSTG": None,
            "totalMtRetenuesSTG": None,
            "totalMtRevenuNetImpSTG": total(stagiaires, "net_imposable") if stg_mappables else None,
            "totalSommePayeRTS": None, "totalmtAnuuelRevenuSalarial": None,
            "totalmtAbondement": None, "montantPermanent": None,
            "montantOccasionnel": None, "montantStagiaire": None,
        },
    }
    modele["controles"] = _controles_dts(db, company, annee, modele)
    return modele


def _comptabilite_personnel(db: Session, company_id: int, annee: int) -> Decimal:
    """Charges de personnel comptabilisees (racines 617x) sur l'exercice."""
    date_from, date_to = year_bounds(annee)
    total = Decimal("0")
    for ligne in movements(db, company_id, date_from, date_to):
        if ligne["account_number"][:3] in RACINES_CHARGES_PERSONNEL:
            total += ligne["solde"]
    return money(total)


def _controles_dts(
    db: Session, company: Company, annee: int, modele: dict
) -> list[dict]:
    """Controles avant depot : identifiants et reconciliation avec la comptabilite."""
    controles: list[dict] = []

    def ajouter(code: str, niveau: str, message: str) -> None:
        controles.append({"code": code, "niveau": niveau, "message": message})

    ajouter('dts.lr02_hold', 'bloquant', DTS_HOLD)
    if modele['bulletins_exclus']:
        ajouter('dts.bulletins_exclus', 'avertissement', f"{modele['bulletins_exclus']} bulletin(s) non validé(s) exclus.")
    for salarie in modele['personnel_permanent'] + modele['personnel_occasionnel'] + modele['stagiaires']:
        if not salarie['deductions_rapprochees']:
            ajouter('dts.deductions_non_rapprochees', 'bloquant', f"{salarie['matricule']} : détail des déductions à justifier.")
        if salarie['mois_non_payes'] or salarie['mois_paiement_hors_exercice']:
            ajouter('dts.versement_a_qualifier', 'avertissement', f"{salarie['matricule']} : date de versement à rapprocher de l'année de déclaration.")
    if not (company.fiscal_id or "").strip():
        ajouter(
            "dts.if_manquant",
            "bloquant",
            "Identifiant fiscal (IF) du déclarant manquant : la DTS ne peut pas "
            "être déposée.",
        )
    if not (company.ice or "").strip():
        ajouter(
            "dts.ice_manquant",
            "avertissement",
            "ICE de l'employeur non renseigné (fiche Société).",
        )
    if not (company.cnss_number or "").strip():
        ajouter(
            "dts.cnss_societe_manquant",
            "avertissement",
            "N° CNSS de l'employeur non renseigné (fiche Société).",
        )
    for salarie in modele["personnel_permanent"] + modele["personnel_occasionnel"] + modele["stagiaires"] + modele["personnel_non_classe"]:
        if not (salarie["numero_cnss"] or "").strip():
            ajouter(
                "dts.cnss_salarie_manquant",
                "bloquant",
                f"{salarie['matricule']} {salarie['nom_complet']} : n° CNSS manquant — "
                "la déclaration est refusée (contrôle bloquant n° 6 du CDC § 3.4).",
            )
        if not (salarie["cin"] or "").strip():
            ajouter(
                "dts.cin_manquante",
                "avertissement",
                f"{salarie['matricule']} {salarie['nom_complet']} : CIN non renseignée.",
            )
    comptable = _comptabilite_personnel(db, company.id, annee)
    cout = money(modele["totaux"]["cout_employeur"])
    if comptable != cout:
        ajouter(
            "dts.reconciliation_comptable",
            "avertissement",
            f"Charges de personnel comptabilisées (617x) : {comptable} DH contre "
            f"coût employeur des bulletins {cout} DH — écart "
            f"{money(comptable - cout)} DH à justifier (paie non validée, "
            "écritures manuelles, charges d'un autre exercice).",
        )
    else:
        ajouter(
            "dts.reconciliation_comptable",
            "information",
            f"Réconciliation : Σ bulletins (coût employeur {cout} DH) = comptes "
            "617x de l'exercice.",
        )
    if modele['mode'] == DEPOT_EDI:
        ajouter('dts.schema_absent', 'avertissement', 'XSD et correspondances réglementaires non qualifiés. Aucun fichier EDI déposable ne peut être produit.')
    for salarie in modele["personnel_permanent"] + modele["personnel_occasionnel"] + modele["stagiaires"] + modele["personnel_non_classe"]:
        if not salarie["prenom"]:
            ajouter(
                "dts.prenom_incomplet",
                "avertissement",
                f"{salarie['matricule']} : identité déclarative non qualifiée ; nom et prénom séparés à justifier.",
            )
    ajouter(
        "dts.recap",
        "information",
        f"DTS {annee} : {modele['totaux']['nb_salaries']} salarié(s), brut "
        f"{modele['totaux']['brut_imposable']} DH, IR retenu "
        f"{modele['totaux']['ir_retenu']} DH, CNSS/AMO "
        f"{modele['totaux']['cnss_total']} DH.",
    )
    return controles


def controles_bloquants(controles: list[dict]) -> list[dict]:
    """Controles bloquants de la DTS (interdisent la generation du fichier)."""
    return [controle for controle in controles if controle["niveau"] == "bloquant"]


# ---------------------------------------------------------------------------
# Fichier XML EDI (mode « EDI »)
# ---------------------------------------------------------------------------
def xml_filename(company: Company, annee: int) -> str:
    """Nom du fichier DTS : `DTS_<IF>_<exercice>.xml` (deterministe)."""
    identifiant = (company.fiscal_id or "IF").strip() or "IF"
    return f"DTS_{identifiant}_{annee}.xml"


def _balise(nom: str, valeur: object, *, niveau: int = 1, montant: bool = False) -> str:
    """Balise XML indentee ; les montants sont ecrits a 2 decimales (point)."""
    if valeur is None or valeur == "":
        return ""
    if montant:
        texte = f"{Decimal(str(valeur)):.2f}"
    elif isinstance(valeur, date):
        texte = valeur.isoformat()
    else:
        texte = str(valeur)
    return f"{'  ' * niveau}<{nom}>{escape(texte)}</{nom}>"


def build_dts_control_xml(modele: dict) -> str:
    """Fragment de contrôle NON DÉPOSABLE, racine volontairement non DGI.

    Les champs non disponibles ne sont pas remplacés par zéro. Le personnel
    exonéré et les catégories incertaines restent à qualifier. Ce document
    n'est pas exposé par les routes de téléchargement.
    """
    lignes = ['<?xml version="1.0" encoding="UTF-8"?>', '<ControleDTSNonDeposable statut="HOLD">']
    for cle, valeur in modele['totaux_edi'].items():
        if valeur is not None:
            lignes.append(_balise(cle, valeur, montant=True))
    for categorie, cle in (('PP', 'personnel_permanent'), ('PO', 'personnel_occasionnel'), ('STG', 'stagiaires'), ('INCONNUE', 'personnel_non_classe')):
        for salarie in modele[cle]:
            lignes.append(f'  <ControleSalarie categorieProvisoire="{categorie}">')
            if salarie['exonere_art_57_20']:
                lignes.append('    <motif>Exonération à qualifier</motif>')
            else:
                for tag, key in [('nomCompletNonQualifie','nom_complet'),('numCNI','cin')]:
                    lignes.append(_balise(tag, salarie[key], niveau=2))
                if categorie in ('PP','STG'):
                    lignes.append(_balise('numCNSS', salarie['numero_cnss'], niveau=2))
                    lignes.append(_balise('mtRevenuNetImposable', salarie['net_imposable'], niveau=2, montant=True))
                if categorie == 'PP':
                    lignes.append(_balise('numMatricule', salarie['matricule'], niveau=2))
                    for tag, key in [('mtRevenuBrutImposable','brut_imposable'),('mtFraisProfess','frais_professionnels'),('mtTotalDeduction','total_deductions_bulletins')]:
                        if tag != 'mtTotalDeduction' or salarie['deductions_rapprochees']:
                            lignes.append(_balise(tag, salarie[key], niveau=2, montant=True))
                if categorie in ('PP','PO'):
                    lignes.append(_balise('irPreleve', salarie['ir_retenu'], niveau=2, montant=True))
            lignes.append('  </ControleSalarie>')
    lignes.append('</ControleDTSNonDeposable>')
    xml = '\n'.join(l for l in lignes if l) + '\n'
    controle_taille(xml)
    return xml


def controle_taille(xml: str) -> int:
    """Verifie la taille du fichier (limite de format des teleservices DGI)."""
    taille = len(xml.encode("utf-8"))
    if taille > MAX_XML_BYTES:
        raise DtsError(
            f"Fichier DTS de {taille} octets : au-delà de la limite de "
            f"{MAX_XML_BYTES} octets acceptée par le téléservice. Fractionnez la "
            "déclaration ou contactez la DGI."
        )
    return taille


def valider_xsd(xml: str) -> dict:
    """Valide le fichier contre le **XSD officiel** s'il est disponible.

    `settings.dts_xsd_path` : chemin du schéma fourni par la DGI. Tant que le
    schéma n'est pas renseigné, la fonction retourne `valide=None` avec un
    **avertissement explicite** (écart n° 6) : l'application ne déclare jamais
    conforme un fichier qu'elle n'a pas pu valider.
    """
    chemin = getattr(settings, "dts_xsd_path", None)
    if not chemin or not str(chemin).strip():
        return {
            "valide": None,
            "message": (
                "Schéma XSD de la DTS non disponible (écart n° 6) : validation "
                "impossible. Renseignez `DTS_XSD_PATH` dès réception du schéma "
                "officiel de la DGI."
            ),
        }
    try:  # pragma: no cover - depend de la fourniture du schema par la DGI
        from lxml import etree

        parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
        schema = etree.XMLSchema(etree.parse(str(chemin), parser))
        document = etree.fromstring(xml.encode("utf-8"), parser)
        if schema.validate(document):
            return {"valide": None, "syntaxe_schema_configure": True, "message": "Validation syntaxique contre le schéma configuré uniquement ; origine et conformité fiscale non qualifiées."}
        details = " ; ".join(
            f"ligne {erreur.line} : {erreur.message}"
            for erreur in list(schema.error_log)[:5]
        )
        return {"valide": False, "message": f"Écarts au schéma XSD : {details}"}
    except Exception as exc:  # pragma: no cover - schema illisible
        raise DtsError(f"Validation XSD impossible ({chemin}) : {exc}") from exc


def build_dts_xml(modele: dict, *, forcer: bool = False) -> str:
    """Sortie réglementaire suspendue, y compris avec l'ancien argument forcer."""
    raise DtsError(DTS_HOLD)


def etat_de_saisie_efi(modele: dict) -> list[dict]:
    """Consultation des données préparatoires EFI, jamais un état prêt au dépôt."""
    lignes: list[dict] = []
    for onglet, salaries in (
        ("personnel permanent", modele["personnel_permanent"]),
        ("personnel occasionnel", modele["personnel_occasionnel"]),
        ("stagiaires", modele["stagiaires"]),
        ("non classé", modele["personnel_non_classe"]),
    ):
        for salarie in salaries:
            lignes.append(
                {
                    "statut_reglementaire": "HOLD", "depot_autorise": False,
                    "message": DTS_HOLD,
                    "onglet": onglet,
                    "categorie": salarie["categorie"],
                    "categorie_qualifiee": False,
                    "identite_qualifiee": False,
                    "montant_effectivement_verse": None,
                    "matricule": salarie["matricule"],
                    "nom_complet": salarie["nom_complet"],
                    "nom": salarie["nom"],
                    "prenom": salarie["prenom"],
                    "cin": salarie["cin"],
                    "numero_cnss": salarie["numero_cnss"],
                    "situation_familiale": salarie["situation_familiale"],
                    "personnes_a_charge": salarie["personnes_a_charge"],
                    "date_entree": salarie["date_entree"],
                    "fonction": salarie["fonction"],
                    "exonere_art_57_20": salarie["exonere_art_57_20"],
                    "brut_imposable": salarie["brut_imposable"],
                    "cotisations_sociales": salarie["cotisations_sociales"],
                    "ir_retenu": salarie["ir_retenu"],
                    "net_imposable": salarie["net_imposable"],
                    "frais_professionnels": salarie["frais_professionnels"],
                    "total_deductions_bulletins": salarie["total_deductions_bulletins"],
                    "net_a_payer": salarie["net_a_payer"],
                }
            )
    return lignes


# ---------------------------------------------------------------------------
# Registre des declarations (`tax_declarations`)
# ---------------------------------------------------------------------------
def declaration_par_periode(
    db: Session, company_id: int, type_declaration: str, periode: str
) -> TaxDeclaration | None:
    """Declaration d'un type et d'une periode (None si absente)."""
    return db.execute(
        select(TaxDeclaration).where(
            TaxDeclaration.company_id == company_id,
            TaxDeclaration.type == type_declaration,
            TaxDeclaration.periode == periode,
        )
    ).scalar_one_or_none()


def enregistrer_declaration(
    db: Session,
    company: Company,
    modele: dict,
    *,
    xml: str | None = None,
    user_id: int | None = None,
) -> TaxDeclaration:
    """Écriture déclarative suspendue, y compris pour un brouillon."""
    raise DtsError(DTS_HOLD)


def soumettre_declaration(
    db: Session,
    declaration: TaxDeclaration,
    *,
    jour: date | None = None,
    accuse_le: date | None = None,
    motif_rejet: str | None = None,
    user_id: int | None = None,
) -> TaxDeclaration:
    """Mutation du statut de dépôt suspendue jusqu'à qualification."""
    raise DtsError(DTS_HOLD)


def list_declarations(
    db: Session, company_id: int, *, type_declaration: str | None = None
) -> list[TaxDeclaration]:
    """Registre des declarations d'un dossier (filtre par type si fourni)."""
    requete = select(TaxDeclaration).where(TaxDeclaration.company_id == company_id)
    if type_declaration:
        requete = requete.where(TaxDeclaration.type == type_declaration)
    return list(
        db.execute(requete.order_by(TaxDeclaration.periode.desc())).scalars().all()
    )


def pdf_bordereau_dts(modele: dict) -> bytes:
    """Fiche recapitulative de la DTS « 9421 » (bordereau du fichier depose).

    Reprend le declarant, le detail par salarie, les cotisations et les totaux,
    et **rappelle l'avertissement sur le XSD** : le document accompagne le
    fichier depose et sert de piece justificative interne.
    """
    from app.services.pdf import (  # noqa: PLC0415 - import local (anti-cycle)
        Colonne,
        Document,
        Tableau,
        rendre_pdf,
    )

    declarant = modele["declarant"]
    totaux = modele["totaux"]
    lignes = []
    for onglet, salaries in (
        ("permanent (PP)", modele["personnel_permanent"]),
        ("occasionnel (PO)", modele["personnel_occasionnel"]),
        ("stagiaires (STG)", modele["stagiaires"]),
        ("non classé", modele["personnel_non_classe"]),
    ):
        for salarie in salaries:
            lignes.append(
                [
                    onglet,
                    salarie["matricule"],
                    salarie["nom_complet"][:28],
                    str(salarie["numero_cnss"] or "-"),
                    f"{salarie['brut_imposable']:.2f}",
                    f"{salarie['ir_retenu']:.2f}",
                    f"{salarie['net_a_payer']:.2f}",
                ]
            )
    tableaux = [
        Tableau(
            titre="Declarant",
            colonnes=(
                Colonne("Element", largeur=90),
                Colonne("Valeur", largeur=70, alignement="right"),
            ),
            lignes=[
                ["Societe", declarant["nom"]],
                ["Identifiant fiscal (IF)", str(declarant["identifiant_fiscal"] or "-")],
                ["ICE", str(declarant["ice"] or "-")],
                ["N° CNSS employeur", str(declarant["numero_cnss"] or "-")],
                ["Registre de commerce", str(declarant["rc"] or "-")],
                ["Adresse", f"{declarant['adresse'] or '-'} {declarant['ville'] or ''}"],
                ["Exercice des bulletins", str(modele["annee"])],
                ["Statut réglementaire", "HOLD - non déposable"],
                ["Net imposable des bulletins", f"{totaux['net_imposable']:.2f} DH"],
                ["Frais professionnels", f"{totaux['frais_professionnels']:.2f} DH"],
            ],
        ),
        Tableau(
            titre="Salariés — contrôle préparatoire",
            colonnes=(
                Colonne("Cat. provisoire", largeur=22),
                Colonne("Matricule", largeur=22),
                Colonne("Nom", largeur=48),
                Colonne("N° CNSS", largeur=28),
                Colonne("Brut", largeur=24, alignement="right"),
                Colonne("IR", largeur=22, alignement="right"),
                Colonne("Net à payer", largeur=24, alignement="right"),
            ),
            lignes=lignes or [["-", "-", "aucun salarie", "-", "0,00", "0,00", "0,00"]],
            total=[
                "Total",
                "",
                f"{totaux['nb_salaries']} salarie(s)",
                "",
                f"{totaux['brut_imposable']:.2f}",
                f"{totaux['ir_retenu']:.2f}",
                f"{totaux['net_a_payer']:.2f}",
            ],
        ),
        Tableau(
            titre="Cotisations sociales et impots retenus",
            colonnes=(
                Colonne("Nature", largeur=95),
                Colonne("Montant", largeur=65, alignement="right"),
            ),
            lignes=[
                ["CNSS part salariale", f"{modele['cotisations']['cnss_salariale']:.2f} DH"],
                ["AMO part salariale", f"{modele['cotisations']['amo_salariale']:.2f} DH"],
                ["CNSS part patronale", f"{modele['cotisations']['cnss_patronale']:.2f} DH"],
                ["AMO part patronale", f"{modele['cotisations']['amo_patronale']:.2f} DH"],
                [
                    "Prestations familiales",
                    f"{modele['cotisations']['prestations_familiales']:.2f} DH",
                ],
                [
                    "Taxe de formation professionnelle",
                    f"{modele['cotisations']['taxe_formation']:.2f} DH",
                ],
                ["Total CNSS / AMO des bulletins", f"{totaux['cnss_total']:.2f} DH"],
                ["IR des bulletins (versement non prouve)", f"{totaux['ir_retenu']:.2f} DH"],
                ["Cout employeur total", f"{totaux['cout_employeur']:.2f} DH"],
            ],
        ),
    ]
    avertissement = next(
        (
            controle["message"]
            for controle in modele.get("controles", [])
            if controle["code"] == "dts.schema_absent"
        ),
        None,
    )
    document = Document(
        titre=f"CONTROLE INTERNE DES TRAITEMENTS ET SALAIRES - {modele['annee']}",
        sous_titre=(
            "Controle interne des bulletins - NON DEPOSABLE (LR02)"
        ),
        entete=[
            f"{declarant['nom']} - IF {declarant['identifiant_fiscal'] or '-'} "
            f"- ICE {declarant['ice'] or '-'}",
            f"Exercice {modele['annee']} - état préparatoire uniquement",
        ],
        tableaux=tableaux,
        pied=(
            "Contrôle interne des bulletins validés ou payés — non déposable."
        ),
        filigrane="PROVISOIRE",
    )
    return rendre_pdf(document)


def xml_filename_preview(declarant: dict, annee: int) -> str:
    """Nom de fichier attendu (apercu) a partir du declarant du modele."""
    identifiant = (declarant.get("identifiant_fiscal") or "IF").strip() or "IF"
    return f"DTS_{identifiant}_{annee}.xml"
