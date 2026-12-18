"""LR02: diagnostic fiscal, sans modification des ecritures ni choix de regime.
Les fractions sont des hypotheses arithmetiques, jamais un droit a deduction
exerce ni une declaration. Le regime qualifie, les justificatifs et le registre
fiscal ne sont pas encore disponibles. Aucun montant definitif n'est retourne.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from app.core.rates_ma import money
from app.models import Company, Invoice, Payment
from app.models.invoice import (
    INVOICE_STATUS_VALIDATED, INVOICE_STATUS_PARTIALLY_PAID, INVOICE_STATUS_PAID,
)
from app.services.accounting import AccountingError
from app.services.edi_tva import collect_rd_lines, EdiTvaError, BASE_PERIODE_PAIEMENT
from app.services.vat import vat_return
from app.services.fiscal_evidence_store import evidence_summary

TVA_HOLD = "LR02-TVA : sortie réglementaire suspendue — régime d'exigibilité, droits à déduction et rapprochement non qualifiés."
VALID = (INVOICE_STATUS_VALIDATED, INVOICE_STATUS_PARTIALLY_PAID, INVOICE_STATUS_PAID)
ZERO = Decimal('0')


def interdire_export_tva() -> None:
    raise EdiTvaError(TVA_HOLD)


def rapprochement_preparatoire(db: Session, company: Company, debut: date, fin: date) -> dict:
    if debut > fin:
        raise AccountingError('Période TVA invalide.')
    gl = vat_return(db, company.id, debut, fin)
    issues = []
    def signal(code, reference=None):
        issues.append({'code': code, 'reference': reference})

    # Paiements de la periode, y compris factures d'exercices anterieurs.
    current = list(db.scalars(select(Payment).where(Payment.company_id == company.id,
        Payment.payment_date >= debut, Payment.payment_date <= fin)))
    ids = {p.invoice_id for p in current if p.invoice_id is not None}
    invoices = list(db.scalars(select(Invoice).options(selectinload(Invoice.lines)).where(
        Invoice.company_id == company.id,
        or_(Invoice.invoice_date.between(debut, fin), Invoice.id.in_(ids)),
    ).order_by(Invoice.id)))
    byid = {i.id: i for i in invoices}
    for p in current:
        if p.invoice_id is None or p.invoice_id not in byid:
            signal('paiement_non_rattache_au_dossier', p.id)
        elif byid[p.invoice_id].status not in VALID:
            signal('paiement_sur_facture_non_valide', p.id)
    payments = defaultdict(list)
    if invoices:
        for p in db.scalars(select(Payment).where(Payment.company_id == company.id,
            Payment.invoice_id.in_(byid), Payment.payment_date <= fin)
            .order_by(Payment.payment_date, Payment.id)):
            payments[p.invoice_id].append(p)
    facturation = {'vente': ZERO, 'achat': ZERO}
    fraction = {'vente': ZERO, 'achat': ZERO}
    events = []
    for inv in invoices:
        if inv.status not in VALID:
            continue
        if inv.invoice_type not in facturation:
            signal('type_facture_inconnu', inv.id)
            continue
        sign = -1 if inv.is_credit_note else 1
        if debut <= inv.invoice_date <= fin:
            facturation[inv.invoice_type] += sign * inv.total_vat
        if inv.is_credit_note:
            signal('avoir_a_qualifier', inv.id)
            continue
        group = defaultdict(lambda: [ZERO, ZERO])
        for line in inv.lines:
            group[line.vat_rate][0] += line.line_ht
            group[line.vat_rate][1] += line.line_vat
        # Refuser une allocation en cas de document non coherent. Ne pas
        # remplacer les montants historiques par une estimation au taux courant.
        if (not group or inv.total_ttc <= 0 or any(ht < 0 or tv < 0 for ht,tv in group.values())
                or money(sum((x[0] for x in group.values()), ZERO)) != inv.total_ht
                or money(sum((x[1] for x in group.values()), ZERO)) != inv.total_vat
                or money(inv.total_ht + inv.total_vat) != inv.total_ttc):
            signal('facture_non_allocable', inv.id)
            continue
        cumul = ZERO
        for p in payments[inv.id]:
            if p.partner_id != inv.partner_id or p.amount <= 0:
                signal('reglement_incoherent', p.id)
                continue
            if p.payment_date < inv.invoice_date:
                signal('avance_avant_facture_a_qualifier', p.id)
            if p.method != 'virement':
                signal('mode_et_date_effective_a_qualifier', p.id)
            if cumul + p.amount > inv.total_ttc:
                signal('reglement_excedentaire', p.id)
            avant = min(cumul, inv.total_ttc) / inv.total_ttc
            cumul += p.amount
            apres = min(cumul, inv.total_ttc) / inv.total_ttc
            if p.payment_date < debut:
                continue
            allocation = []
            for rate, (ht, tv) in sorted(group.items()):
                ht_p = money(ht * apres) - money(ht * avant)
                tv_p = money(tv * apres) - money(tv * avant)
                allocation.append({'taux': rate, 'ht': ht_p, 'tva': tv_p})
                fraction[inv.invoice_type] += tv_p
            allocated = sum((l['ht'] + l['tva'] for l in allocation), ZERO)
            residual = money(p.amount - allocated)
            if residual:
                signal('ecart_arrondi_ou_excedent_ttc', p.id)
            events.append({'facture_id': inv.id, 'paiement_id': p.id, 'date': p.payment_date,
                'type': inv.invoice_type, 'mode': p.method, 'montant_paiement': p.amount,
                'ventilation': allocation, 'ecart_ttc': residual})
    if money(gl["tva_deductible"] - facturation["achat"]) or money(gl["tva_collectee"] - facturation["vente"]):
        signal("mouvements_gl_hors_facturation_a_rapprocher")
    # Le RD existant est conserve comme source de comparaison et non substitue
    # a la declaration : il agrege encore certains cas multi-taux/multi-paiements.
    rd_total = None
    rd_anomalies = []
    try:
        rd = collect_rd_lines(db, company, debut, fin, base_periode=BASE_PERIODE_PAIEMENT)
        rd_total = rd['totaux']['tva']
        rd_anomalies = rd['anomalies']
    except EdiTvaError as exc:
        signal('rd_non_calculable')
        rd_anomalies = [{'motif': str(exc), 'bloquant': True}]
    return {
        'statut_reglementaire': 'HOLD', 'depot_autorise': False,
        'message': TVA_HOLD, 'periodicite': company.vat_regime,
        'justificatifs': evidence_summary(db, company.id, debut, fin, 'tva_'),
        'regime_exigibilite_qualifie': None, 'montant_a_declarer': None,
        'date_from': debut, 'date_to': fin,
        'tva_gl_4455': gl['tva_collectee'], 'tva_gl_3455': gl['tva_deductible'],
        'ventes_facturation': money(facturation['vente']),
        'achats_facturation': money(facturation['achat']),
        'ventes_fraction_encaissee': money(fraction['vente']),
        'achats_fraction_payee': money(fraction['achat']),
        'rd_paiement_hypothese_100pct': rd_total,
        'ecart_achats_gl_fraction_payee': money(gl['tva_deductible'] - fraction['achat']),
        'ecart_achats_rd_fraction_payee': None if rd_total is None else money(rd_total - fraction['achat']),
        'evenements': events, 'anomalies': issues, 'anomalies_rd': rd_anomalies,
        'limites': [
            'Hypothèse arithmétique à 100 %, sans qualification du droit à déduction.',
            'Facturation distincte du débit fiscal ; régime et historique à justifier.',
            'Avoirs, avances, opérations manuelles, immobilisations, exclusions, retenues, prorata et crédits antérieurs non qualifiés.',
            'Date effective des règlements et droits déjà exercés à justifier ; aucune déclaration ni report calculés.',
        ],
    }
