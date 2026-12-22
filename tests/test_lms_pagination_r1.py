"""Vérification ciblée : pagination calculant le total APRÈS les filtres de droits et d'admissibilité (résidu ChatGPT)."""
from app.services import training as tr
from app.db.seed import create_user, seed_roles
from app.models.workspace import PlatformAdminAssignment


def test_delegation_candidates_paginated_total_after_filters(db, ctx, monkeypatch):
    monkeypatch.setattr(__import__('app.core.config', fromlist=['settings']).settings, 'environment', 'test')
    admin = ctx['user']
    seed_roles(db)
    sup = create_user(db, 'sup-pag@example.test', 'secret', full_name='Super Admin', roles=('LECTEUR',), is_superadmin=True)
    plat = create_user(db, 'plat-pag@example.test', 'secret', full_name='Plate Admin', roles=('LECTEUR',))
    db.add(PlatformAdminAssignment(user_id=plat.id))
    elig1 = create_user(db, 'elig1-pag@example.test', 'secret', full_name='Eligible Un', roles=('LECTEUR',))
    elig2 = create_user(db, 'elig2-pag@example.test', 'secret', full_name='Eligible Deux', roles=('LECTEUR',))
    db.commit()

    page1, total1 = tr.delegation_candidates_paginated(db, page=1, par_page=50)
    ids1 = {u[0] for u in page1}
    assert total1 == 2
    assert elig1.id in ids1 and elig2.id in ids1
    assert sup.id not in ids1 and plat.id not in ids1

    page_a, total_a = tr.delegation_candidates_paginated(db, page=1, par_page=1)
    page_b, total_b = tr.delegation_candidates_paginated(db, page=2, par_page=1)
    assert total_a == 2 and total_b == 2
    assert len(page_a) == 1 and len(page_b) == 1
    assert page_a[0][0] != page_b[0][0]


def test_visible_spaces_paginated_total_after_rights(db, ctx, monkeypatch):
    monkeypatch.setattr(__import__('app.core.config', fromlist=['settings']).settings, 'environment', 'test')
    admin = ctx['user']
    a = create_user(db, 'a-pag@example.test', 'secret', full_name='Stagiaire A', roles=('LECTEUR',))
    db.commit()
    s1 = tr.create_space(db, admin.id, 'Ouvert 1', 'group')
    s2 = tr.create_space(db, admin.id, 'Ouvert 2', 'group')
    s3 = tr.create_space(db, admin.id, 'Archivé', 'group')
    tr.archive(db, admin.id, s3.id)
    for u, kind in [(a, 'learner')]:
        tr.enroll(db, admin.id, s1.id, u.id, kind)
        tr.enroll(db, admin.id, s2.id, u.id, kind)

    page, total = tr.visible_spaces_paginated(db, a.id, page=1, par_page=50)
    ids = {s.id for s in page}
    # 2 groupes ouverts + 2 dossiers individuels derives (auto-provisionnes) = 4 espaces visibles
    assert total == 4
    assert s1.id in ids and s2.id in ids and s3.id not in ids

    pa, ta = tr.visible_spaces_paginated(db, a.id, page=1, par_page=2)
    pb, tb = tr.visible_spaces_paginated(db, a.id, page=2, par_page=2)
    assert ta == 4 and tb == 4
    assert len(pa) == 2 and len(pb) == 2
    assert {p.id for p in pa} != {p.id for p in pb}
