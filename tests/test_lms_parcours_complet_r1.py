"""Parcours pédagogique complet LAC-ACADEMY-CORE-01-R1 (section 8) :
Programme → Session → Inscription → Provisionnement → Cours → TD comptable →
Remise avec preuves → Correction → Résultats → Clôture.
"""
from datetime import date, timedelta
from sqlalchemy import select
import secrets

from app.core.config import settings
from app.db.seed import create_user
from app.models import Entry, FiscalYear, Journal
from app.models.training import (
    TrainingProgram, TrainingProgramVersion, TrainingModule, TrainingResource,
    TrainingSpace, TrainingMember, TrainingTask, TrainingSubmission,
)
from app.services import lms as lms_service
from app.services import training as tr
from app.services.accounting import create_entry


def _mk(db, email, name, roles=("LECTEUR",)):
    return create_user(db, email, secrets.token_urlsafe(24), full_name=name, roles=roles)


def test_parcours_pedagogique_complet(db, ctx, monkeypatch):
    monkeypatch.setattr(settings, 'environment', 'test')
    admin = ctx['user']

    # 1) Programme versionné réutilisable
    programme = lms_service.create_program(
        db, admin.id, 'Compta générale', 'Tenue courante', 'Maîtriser le grand livre')
    version = lms_service.create_draft(db, admin.id, programme.id)
    module = lms_service.add_module(db, admin.id, version.id, 'TD comptable', position=1)
    lms_service.add_resource(db, admin.id, module.id, 'Consigne TD 1', 'document', 'Saisir 5141/1111')
    lms_service.publish_draft(db, admin.id, version.id)

    # 2) Session A à partir du programme (max 6 par défaut)
    start = tr.now()
    sA, progA, verA = lms_service.create_session_from_program(
        db, admin.id, programme.id, 'Session A compta', start,
        start + timedelta(days=30), years=(2025, 2026), max_learners=6, draft=False)
    assert sA.max_learners == 6

    # 3) Session B à partir du MÊME programme (réutilisation, indépendantes)
    sB, progB, verB = lms_service.create_session_from_program(
        db, admin.id, programme.id, 'Session B compta', start,
        start + timedelta(days=30), years=(2025, 2026), max_learners=6, draft=False)
    assert sB.id != sA.id and verB.id == verA.id  # même version courante

    # 4) Inscriptions + provisionnement automatique
    s1 = _mk(db, 'eleve1@parcours.example.test', 'Élève 1')
    s2 = _mk(db, 'eleve2@parcours.example.test', 'Élève 2')
    formateur = _mk(db, 'formateur@parcours.example.test', 'Formateur', roles=('LECTEUR',))
    db.commit()

    tr.grant_delegation(db, admin.id, formateur.id, 30)
    tr.enroll(db, admin.id, sA.id, formateur.id, 'trainer')
    lms_service.enroll_participant(db, admin.id, sA.id, s1.id, programme.id)
    lms_service.enroll_participant(db, admin.id, sA.id, s2.id, programme.id)
    m1 = db.get(TrainingMember, (sA.id, s1.id))
    m2 = db.get(TrainingMember, (sA.id, s2.id))
    assert m1.kind == 'learner' and m2.kind == 'learner'
    # Anti-doublon
    try:
        lms_service.enroll_participant(db, admin.id, sA.id, s1.id, programme.id)
        assert False
    except lms_service.LmsDenied:
        pass

    # 5) Inscription liée au programme
    from app.models.training import TrainingSessionProgram
    assert db.get(TrainingSessionProgram, sA.id).version_id == version.id

    # 6) Dossiers individuels provisionnés automatiquement
    case1 = db.scalar(select(TrainingSpace).where(TrainingSpace.parent_group_id == sA.id, TrainingSpace.owner_id == s1.id))
    case2 = db.scalar(select(TrainingSpace).where(TrainingSpace.parent_group_id == sA.id, TrainingSpace.owner_id == s2.id))
    assert case1 is not None and case2 is not None and case1.company_id != case2.company_id

    # 7) Cours / TD comptable avec preuve
    fy = db.scalar(select(FiscalYear).where(FiscalYear.company_id == case1.company_id, FiscalYear.year == 2026))
    journal = db.scalar(select(Journal).where(Journal.company_id == case1.company_id, Journal.code == 'BQ'))
    entry1 = create_entry(db, company_id=case1.company_id, fiscal_year=fy, journal=journal,
        entry_date=date(2026, 12, 20), label='Apport preuve',
        lines=[{'account_number': '5141', 'debit': 1000, 'credit': 0},
               {'account_number': '1111', 'debit': 0, 'credit': 1000}],
        created_by=s1.id, validate=True)
    db.commit()

    # 8) Devoir et remise avec preuves
    task = tr.add_task(db, formateur.id, sA.id, 'TD 1', 'Saisie 5141/1111', 'entry', 2026)
    assert tr.eligible_entries(db, sA, task, s1.id)[1] == [entry1]
    sub = tr.submit(db, s1.id, sA.id, task.id, 'Remise TD 1', [entry1.id])
    assert sub.score is None

    # 9) Correction et résultats
    tr.review(db, formateur.id, sA.id, task.id, s1.id, 16, 'Bon travail')
    sub = db.get(TrainingSubmission, (task.id, s1.id))
    assert sub.score == 16 and sub.reviewed_by == formateur.id

    # 10) Clôture (avec acknowledgement car pas de remise en attente)
    nb = tr.close(db, admin.id, sA.id, acknowledge_pending=False)
    assert nb == 0
    assert db.get(TrainingSpace, sA.id).closed_at is not None

    # 11) Session B toujours ouverte et indépendante
    assert db.get(TrainingSpace, sB.id).closed_at is None

    # 12) Historique préservé : écritures, devoirs, notes, preuves conservés
    assert db.get(Entry, entry1.id).status == 'validated'
    assert db.get(TrainingSubmission, (task.id, s1.id)).score == 16
