"""Recette résiduelle FQ01 : état opérationnel, droits réels, assistance."""
from app.services import training as tr
from app.models.training import TrainingMember
from app.models.workspace import Organization, OrganizationMembership
from test_workspace02_training import setup
from test_lac_iam_rbac_manual_01 import sample, login


def test_parent_archive_et_droits(db, setup):
    admin, learner, other, trainer, _ = setup
    group = tr.create_space(db, admin.id, "Groupe FQ", "group")
    tr.enroll(db, admin.id, group.id, learner.id, "learner")
    tr.enroll(db, admin.id, group.id, trainer.id, "trainer")
    db.flush()
    child = tr.distribute_case(db, trainer.id, group.id, learner.id, "Cas FQ")
    db.flush()
    member = db.get(TrainingMember, (child.id, learner.id))
    assert tr.etats(db, child, member)["droit_effectif"]
    tr.archive(db, admin.id, group.id)
    assert tr.etats(db, group)["operationnel"] == "archive"
    assert tr.etats(db, child, member)["operationnel"] == "parent_indisponible"
    assert not tr.etats(db, child, member)["droit_effectif"]
    members = [member, db.get(TrainingMember, (child.id, trainer.id))]
    assert tr.droits_effectifs(db, child, members)["actifs"] == 0
    assert tr.droits_effectifs(db, child, members)["suspendus"] == 2
    assert not tr.effective_roles(db, learner.id, child.company_id)
    assert not tr.effective_roles(db, trainer.id, child.company_id)


def test_membre_sans_habilitation_effective(db, setup):
    admin, learner, other, trainer, _ = setup
    group = tr.create_space(db, admin.id, "Groupe FQ", "group")
    tr.enroll(db, admin.id, group.id, learner.id, "learner")
    db.flush()
    member = db.get(TrainingMember, (group.id, learner.id))
    membership = db.get(OrganizationMembership, (group.organization_id, learner.id))
    membership.is_active = False
    db.flush()
    assert tr.etats(db, group)["operationnel"] == "ouvert"
    assert not tr.etats(db, group, member)["droit_effectif"]
    assert tr.droits_effectifs(db, group, [member])["actifs"] == 0
    db.get(Organization, group.organization_id).is_active = False
    db.flush()
    assert tr.etats(db, group)["operationnel"] == "indisponible"


def test_assistance_publique_et_authentifiee(sample):
    client, a, b, users, password = sample
    assert 'id="personal-menu"' not in client.get('/assistance').text
    login(client, users['LECTEUR'], password)
    page = client.get('/assistance')
    assert page.status_code == 200
    assert 'id="personal-menu"' in page.text
    assert users['LECTEUR'].full_name in page.text
    assert 'no-store' in page.headers['cache-control']
    client.cookies.clear()
    client.cookies.set('compta_session', 'jeton-invalide')
    page = client.get('/assistance')
    assert page.status_code == 200
    assert 'id="personal-menu"' not in page.text
