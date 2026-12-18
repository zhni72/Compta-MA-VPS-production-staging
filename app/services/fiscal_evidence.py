"""LR02. Justificatifs explicites, non données fiscales présumées.

Ce module ne délivre ni droit fiscal ni autorisation de dépôt. Les références
sont des identifiants internes de pièces; le contenu doit être contrôlé par un
professionnel avant une qualification réglementaire indépendante.
"""
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import re

KINDS = {
    "tva_regime", "tva_prorata", "tva_exigibilite", "tva_droit",
    "tva_exercice_droit", "tva_credit", "tva_regularisation",
    "dts_identite", "dts_categorie", "dts_versement", "dts_exoneration",
}

class EvidenceError(ValueError):
    pass

def require(condition, message):
    if not condition:
        raise EvidenceError(message)

def amount(value):
    # JSON decimal strings only, no float or fabricated zero.
    require(isinstance(value, str) and re.fullmatch(r"-?\d{1,14}(?:\.\d{1,2})?", value),
            "Montant décimal explicite requis")
    try:
        return Decimal(value)
    except InvalidOperation as exc:
        raise EvidenceError("Montant invalide") from exc

def nonnegative(value):
    result = amount(value)
    require(result >= 0, "Montant négatif non autorisé")
    return result

def identifier(value):
    require(type(value) is int and value > 0, "Identifiant positif requis")
    return value

def day(value):
    require(isinstance(value, str), "Date ISO requise")
    try:
        result = date.fromisoformat(value)
    except ValueError as exc:
        raise EvidenceError("Date invalide") from exc
    require(result.isoformat() == value, "Date ISO requise")
    return result

def nonempty(value):
    require(isinstance(value, str) and bool(value.strip()) and len(value) <= 250,
            "Référence explicite requise")
    return value

@dataclass(frozen=True)
class Evidence:
    company_id: int
    kind: str
    subject_id: int
    valid_from: date
    valid_to: date
    reference: str
    sha256: str
    recorded_by: int
    legal_reference: str
    payload: dict

    def validate(self):
        identifier(self.company_id); identifier(self.subject_id); identifier(self.recorded_by)
        require(isinstance(self.kind, str) and self.kind in KINDS, "Type inconnu")
        require(type(self.valid_from) is date and type(self.valid_to) is date
                and self.valid_from <= self.valid_to, "Période invalide")
        nonempty(self.reference); nonempty(self.legal_reference)
        require(isinstance(self.sha256, str) and re.fullmatch(r"[a-f0-9]{64}", self.sha256),
                "Empreinte de pièce obligatoire")
        p = self.payload
        require(type(p) is dict, "Données structurées requises")
        fields = {
            "tva_regime": {"exigibilite", "periodicite"},
            "tva_prorata": {"pourcentage"},
            "tva_exigibilite": {"facture_id", "fait", "date_effective", "montant_tva"},
            "tva_droit": {"ligne_facture_id", "paiement_id", "date_effective", "montant_tva", "nature"},
            "tva_exercice_droit": {"droit_id", "declaration_id", "montant_tva"},
            "tva_credit": {"declaration_id", "montant_tva"},
            "tva_regularisation": {"motif", "montant_tva"},
            "dts_identite": {"nom", "prenom", "type_identite", "numero_identite"},
            "dts_categorie": {"categorie"},
            "dts_versement": {"bulletin_id", "date_effective", "montant_net_verse"},
            "dts_exoneration": {"applicable", "fondement"},
        }[self.kind]
        require(set(p) == fields, "Champs incomplets ou inattendus")
        if self.kind in {"tva_regime", "tva_prorata"}:
            require(self.subject_id == self.company_id, "Sujet société incohérent")
        if self.kind == "tva_regime":
            require(p["exigibilite"] in ("encaissement", "debit"), "Exigibilité inconnue")
            require(p["periodicite"] in ("mensuel", "trimestriel"), "Périodicité inconnue")
        if self.kind == "tva_prorata":
            require(0 <= amount(p["pourcentage"]) <= 100, "Prorata hors limites")
        if self.kind in {"tva_exigibilite", "tva_droit", "dts_versement"}:
            require(self.valid_from <= day(p["date_effective"]) <= self.valid_to, "Date effective hors période")
        if self.kind == "tva_exigibilite":
            identifier(p["facture_id"])
            require(p["fait"] in ("encaissement", "debit", "avance", "compensation", "autre_documente"), "Fait générateur inconnu")
        if self.kind == "tva_droit":
            identifier(p["ligne_facture_id"]); identifier(p["paiement_id"])
            require(p["nature"] in ("charges", "immobilisations", "exclusion", "prorata"), "Nature du droit inconnue")
            if p["nature"] == "exclusion":
                require(amount(p["montant_tva"]) == 0, "Exclusion non nulle")
        if self.kind == "tva_exercice_droit":
            identifier(p["droit_id"]); identifier(p["declaration_id"])
            require(nonnegative(p["montant_tva"]) > 0, "Exercice nul")
        if self.kind == "tva_credit":
            identifier(p["declaration_id"])
        if "montant_tva" in p:
            (amount if self.kind == "tva_regularisation" else nonnegative)(p["montant_tva"])
        if self.kind == "tva_regularisation":
            nonempty(p["motif"])
        if self.kind == "dts_identite":
            nonempty(p["nom"]); nonempty(p["prenom"]); nonempty(p["numero_identite"])
            require(p["type_identite"] in ("CNI", "CE"), "Type identité inconnu")
        if self.kind == "dts_categorie":
            require(p["categorie"] in ("PP", "PO", "STG"), "Catégorie inconnue")
        if self.kind == "dts_versement":
            identifier(p["bulletin_id"])
            require(nonnegative(p["montant_net_verse"]) > 0, "Versement nul")
        if self.kind == "dts_exoneration":
            require(type(p["applicable"]) is bool, "Exonération non renseignée")
            nonempty(p["fondement"])
        return self

def segments(company_id, kind, subject_id, start, end, records):
    """Couverture continue, sans chevauchement. Aucune valeur rétroactive."""
    require(start <= end, "Période invalide")
    relevant = sorted((r.validate() for r in records if r.company_id == company_id
                      and r.kind == kind and r.subject_id == subject_id
                      and r.valid_from <= end and r.valid_to >= start), key=lambda r:r.valid_from)
    cursor = start
    output = []
    for index, r in enumerate(relevant):
        left, right = max(start, r.valid_from), min(end, r.valid_to)
        if left != cursor:
            return None  # trou ou ambiguïté
        output.append((left, right, dict(r.payload)))
        if right == end:
            return output if index == len(relevant) - 1 else None
        cursor = right + timedelta(days=1)
    return None

def remaining_right(company_id, right_id, right, exercises):
    """Contrôle arithmétique d'un droit documenté, pas une validation fiscale."""
    right.validate()
    require(right.company_id == company_id and right.kind == "tva_droit", "Droit étranger ou invalide")
    identifier(right_id)
    used = Decimal(0)
    declarations = set()
    for r in exercises:
        r.validate()
        require(r.company_id == company_id and r.kind == "tva_exercice_droit"
                and r.payload["droit_id"] == right_id, "Exercice étranger ou incohérent")
        require(r.valid_from >= right.valid_from, "Exercice antérieur au droit")
        declaration = r.payload["declaration_id"]
        require(declaration not in declarations, "Double exercice dans une déclaration")
        declarations.add(declaration)
        used += amount(r.payload["montant_tva"])
    result = amount(right.payload["montant_tva"]) - used
    require(result >= 0, "Droit exercé au-delà du montant documenté")
    return result

def payment_control(company_id, bulletin_id, expected_net, records, year):
    """Sépare versements par date réelle et reste; aucun paiement présumé."""
    records = list(records)
    expected = nonnegative(expected_net)
    annual = total = Decimal(0)
    seen = set()
    for r in records:
        r.validate()
        require(r.company_id == company_id and r.kind == "dts_versement"
                and r.payload["bulletin_id"] == bulletin_id, "Versement étranger ou incohérent")
        key = (r.reference, r.sha256)
        require(key not in seen, "Justificatif de versement dupliqué")
        seen.add(key)
        value = amount(r.payload["montant_net_verse"])
        total += value
        if day(r.payload["date_effective"]).year == year:
            annual += value
    require(total <= expected, "Versements supérieurs au net du bulletin")
    return {"versements_documentes_annee": annual if records else None,
            "reste_arithmetique": expected-total if records else None,
            "depot_autorise": False}
