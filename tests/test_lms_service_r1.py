"""Vérification ciblée du service LMS LAC-ACADEMY-CORE-01-R1 (catalogue, versions, modules, ressources, inscriptions)."""
from datetime import datetime, timedelta, timezone
from sqlalchemy import select, func
from app.services import lms
from app.services import training as tr
from app.db.seed import create_user
from app.models import User
from app.models.training import (
    TrainingProgram, TrainingProgramVersion, TrainingModule, TrainingResource,
    TrainingSessionProgram, TrainingSpace, TrainingMember,
)


def _mk_user(db, email, name, roles=("LECTEUR",)):
    return create_user(db, email, "secret", full_name=name, roles=roles)


def test_lms_program_lifecycle(db, ctx, monkeypatch):
    monkeypatch.setattr(__import__('app.core.config', fromlist=['settings']).settings, 'environment', 'test')
    admin = ctx['user']
    # créer un programme
    p = lms.create_program(db, admin.id, 'Compta générale', 'Tenue courante', 'Maîtriser le grand livre')
    assert p.name == 'Compta générale'
    assert p.organization_id == 0
    # lister (pagination)
    rows, total = lms.list_programs(db)
    assert total >= 1 and len(rows) >= 1
    v = lms.create_draft(db, admin.id, p.id, version_number=1)
    m = lms.add_module(db, admin.id, v.id, 'Module 1')
    assert m.position == 1
    m2 = lms.add_module(db, admin.id, v.id, 'Module 2')
    assert m2.position == 2
    r = lms.add_resource(db, admin.id, m.id, 'Cours 1', 'document', 'contenu')
    assert r.kind == 'document'
    lms.publish_draft(db, admin.id, v.id)
    assert v.version_number == 1 and v.is_current
    import pytest
    with pytest.raises(lms.LmsDenied):
        lms.add_module(db, admin.id, v.id, 'Modification interdite')
    with pytest.raises(lms.LmsDenied):
        lms.add_resource(db, admin.id, m.id, 'Modification interdite', 'document')
    with pytest.raises(lms.LmsDenied):
        lms.create_draft(db, admin.id, p.id, version_number=1)
    # résumé
    prog, versions, sessions = lms.program_summary(db, p.id)
    assert len(versions) == 1


def test_lms_session_and_enrollment(db, ctx, monkeypatch):
    monkeypatch.setattr(__import__('app.core.config', fromlist=['settings']).settings, 'environment', 'test')
    admin = ctx['user']
    p = lms.create_program(db, admin.id, 'Prog X', '', '')
    v = lms.create_draft(db, admin.id, p.id)
    lms.add_module(db, admin.id, v.id, 'Cours')
    lms.publish_draft(db, admin.id, v.id)
    start = datetime.now(timezone.utc).replace(tzinfo=None)
    s, prog, version = lms.create_session_from_program(
        db, admin.id, p.id, 'Session CORE-01',
        start, start + timedelta(days=30),
        years=(2025, 2026), draft=False,
    )
    assert s.kind == 'group' and s.max_learners == 6
    assert prog.id == p.id and version.id == v.id
    # inscrire un stagiaire
    stagiaire = _mk_user(db, 'stagiaire@lms.example.test', 'Stagiaire LMS')
    db.commit()
    m = lms.enroll_participant(db, admin.id, s.id, stagiaire.id, program_id=p.id)
    assert m.kind == 'learner'
    # anti-doublon
    try:
        lms.enroll_participant(db, admin.id, s.id, stagiaire.id, program_id=p.id)
        assert False, 'devrait lever'
    except lms.LmsDenied:
        pass
    # inscription liée au programme
    enc = db.get(TrainingSessionProgram, s.id)
    assert enc is not None and enc.version_id == v.id
    v2 = lms.create_draft(db, admin.id, p.id)
    lms.add_module(db, admin.id, v2.id, "Suite")
    lms.publish_draft(db, admin.id, v2.id)
    assert lms.session_version(db, s).id == v.id and v2.is_current
    # lister les programmes avec pagination
    rows2, total2 = lms.list_programs(db, page=1, par_page=10)
    assert total2 >= 1
