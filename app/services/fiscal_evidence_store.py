"""Consultation cloisonnée du registre LR02 (aucun endpoint d'écriture).

Les pièces ne deviennent pas réglementairement qualifiées par leur présence.
Écriture, revue contradictoire, vérification des pièces et rattachements source
restent réservés à un futur workflow authentifié et fiscalement validé.
"""
from sqlalchemy import select
from app.models.fiscal_evidence import FiscalEvidence
from app.services.fiscal_evidence import EvidenceError, segments

def evidence_summary(db, company_id, start, end, prefix):
    if prefix not in ("tva_", "dts_"):
        raise ValueError("Périmètre fiscal inconnu")
    rows = db.scalars(select(FiscalEvidence).where(
        FiscalEvidence.company_id == company_id,
        FiscalEvidence.kind.startswith(prefix, autoescape=True),
        FiscalEvidence.valid_from <= end,
        FiscalEvidence.valid_to >= start,
    ).order_by(FiscalEvidence.id)).all()
    records, invalid = [], 0
    for row in rows:
        try:
            records.append(row.as_evidence())
        except EvidenceError:
            invalid += 1
    counts = {}
    for record in records:
        counts[record.kind] = counts.get(record.kind, 0) + 1
    result = {"statut": "HOLD", "pieces_valides_structure": len(records),
              "pieces_invalides_structure": invalid, "par_type": counts,
              "qualification_reglementaire": False}
    if prefix == "tva_":
        for kind, label in (("tva_regime", "regime_documente"),
                            ("tva_prorata", "prorata_documente")):
            result[label] = segments(company_id, kind, company_id, start, end, records)
    return result
