"""LAC-DEMO-FINAL-06 — habilitation pédagogique explicite (attribution / révocation).

Recette différentielle ciblée : habilitation réservée à l'administration plateforme,
bornée, traçable, révocable ; révocation et expiration immédiates ; cloisonnement
strict entre formateurs ; aucun élargissement des privilèges IAM/comptables ;
invitations émises sous habilitation révoquée définitivement invalides ; isolation de
deux stagiaires ; anti-doublon, CSRF, MFA ; clôture en lecture seule avec preuves
conservées ; refus hors environnement qualifié.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import decode_token
from app.core.workspace_policy import can_access, is_platform_admin
from app.db.seed import create_user
from app.models import (
    DEMANDE_EXPIREE,
    DEMANDE_INVITATION_EMISE,
    AccountRequest,
    AuditLog,
    UserTotp,
)
from app.models.training import (
    TrainingAdminGrant,
    TrainingInvitation,
    TrainingMember,
    TrainingSpace,
    TrainingSubmission,
    TrainingTrainerDelegation,
)
from app.services import totp
from app.services import training as tr
from app.services.sessions import create_session
from app.web.deps import SESSION_COOKIE


@pytest.fixture(autouse=True)
def _environnement_qualifie(monkeypatch):
    """Le service pédagogique n'existe qu'en environnement qualifié (démo/test)."""
    monkeypatch.setattr(settings, "environment", "test")


def _personne(db: Session, nom: str):
    return create_user(db, f"{nom.lower()}@lac06.example.test", secrets.token_urlsafe(24), full_name=nom, roles=())


def _facteur(db: Session, user) -> None:
    db.add(UserTotp(user_id=user.id, secret_encrypted=totp.encrypt_secret(totp.generate_secret()),
                    enabled=True, confirmed_at=datetime.now(timezone.utc).replace(tzinfo=None), last_counter=-1))
    db.commit()


def _connecter(client, db: Session, user, *, mfa_passed: bool = True):
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE, create_session(db, user, mfa_passed=mfa_passed))
    return client


@pytest.fixture()
def monde(db: Session, ctx: dict) -> dict:
    """Deux formateurs et deux stagiaires disposant d'une identité pédagogique existante."""
    admin = ctx["user"]
    formateur = _personne(db, "Formateur06")
    autre = _personne(db, "AutreFormateur06")
    eleve_a = _personne(db, "Eleve06A")
    eleve_b = _personne(db, "Eleve06B")
    socle = tr.create_space(db, admin.id, "Socle formateurs 06", "group", trainer_id=autre.id)
    tr.enroll(db, admin.id, socle.id, formateur.id, "trainer")
    tr.enroll(db, admin.id, socle.id, eleve_a.id, "learner")
    tr.enroll(db, admin.id, socle.id, eleve_b.id, "learner")
    db.commit()
    return {"admin": admin, "formateur": formateur, "autre": autre, "eleve_a": eleve_a,
            "eleve_b": eleve_b, "socle": socle}


def test_habilitation_reservee_bornee_et_tracee(db: Session, monde: dict):
    admin, formateur, autre = monde["admin"], monde["formateur"], monde["autre"]
    # Un non-administrateur n'attribue ni ne révoque aucune habilitation.
    with pytest.raises(tr.TrainingDenied):
        tr.grant_delegation(db, formateur.id, autre.id, 10)
    with pytest.raises(tr.TrainingDenied):
        tr.revoke_delegation(db, formateur.id, 1)
    # Candidats : identités pédagogiques existantes, jamais un administrateur plateforme.
    candidats = {cid: (nom, mel) for cid, nom, mel in tr.delegation_candidates(db)}
    assert formateur.id in candidats and autre.id in candidats
    assert admin.id not in candidats
    # Cibles et bornes refusées : soi-même, identité inactive, durée hors [1, 180], type non entier.
    inactif = _personne(db, "Inactif06")
    inactif.is_active = False
    db.flush()
    for cible in (admin.id, inactif.id):
        with pytest.raises(tr.TrainingDenied):
            tr.grant_delegation(db, admin.id, cible, 10)
    for jours in (0, 181, 1000, True):
        with pytest.raises(tr.TrainingDenied):
            tr.grant_delegation(db, admin.id, formateur.id, jours)
    ligne = tr.grant_delegation(db, admin.id, formateur.id, 10)
    db.flush()
    assert ligne.granted_by == admin.id and ligne.revoked_at is None
    assert timedelta(days=9) < ligne.expires_at - ligne.granted_at <= timedelta(days=10)
    assert tr.scope(db, admin.id) == ("admin", None)
    role, delegation = tr.scope(db, formateur.id)
    assert role == "delegue" and delegation.id == ligne.id
    assert not is_platform_admin(db, formateur.id)
    # Anti-doublon : une seconde habilitation active est refusée.
    with pytest.raises(tr.TrainingDenied):
        tr.grant_delegation(db, admin.id, formateur.id, 5)
    assert len([r for r in tr.delegation_rows(db) if r[0].user_id == formateur.id]) == 1
    assert [r[3] for r in tr.delegation_rows(db) if r[0].id == ligne.id] == ["active"]
    actions = set(db.scalars(select(AuditLog.action)))
    assert "TRAINING_DELEGATION_GRANTED" in actions
    # Sans habilitation, aucun périmètre de gestion (le tiers reste un simple membre).
    with pytest.raises(tr.TrainingDenied):
        tr.scope(db, autre.id)


def test_revocation_et_expiration_ferment_le_perimetre(db: Session, monde: dict, monkeypatch):
    admin, formateur, autre = monde["admin"], monde["formateur"], monde["autre"]
    ligne = tr.grant_delegation(db, admin.id, formateur.id, 10)
    db.flush()
    espace = tr.create_space(db, formateur.id, "Formation du délégué", "group")
    assert espace.responsible_trainer_id == formateur.id
    assert tr.can_manage(db, formateur.id, espace)
    m = db.get(TrainingMember, (espace.id, formateur.id))
    assert m is not None and m.kind == "trainer" and not m.revoked
    # Un formateur administrateur-adjoint ne gère pas la formation d'un autre délégué.
    tr.grant_delegation(db, admin.id, autre.id, 10)
    db.flush()
    # Ni le formateur responsable d'une formation créée par l'administration.
    with pytest.raises(tr.TrainingDenied):
        tr.update_content(db, formateur.id, monde["socle"].id, "Tentative", "Tentative")
    gestion = (
        lambda acteur: tr.update_content(db, acteur, espace.id, "x", "y"),
        lambda acteur: tr.enroll(db, acteur, espace.id, email=monde["eleve_a"].email),
        lambda acteur: tr.close(db, acteur, espace.id),
        lambda acteur: tr.revoke(db, acteur, espace.id, formateur.id),
        lambda acteur: tr.issue_invitation(db, acteur, "intrus06@lac06.example.test", "I", "X", "learner", espace.id),
    )
    for appel in gestion + (lambda acteur: tr.add_task(db, acteur, espace.id, "Intrusion", "Non"),):
        with pytest.raises(tr.TrainingDenied):
            appel(autre.id)
    assert not tr.can_manage(db, autre.id, espace)
    # Révocation : plus aucune gestion, même sur sa propre formation.
    tr.revoke_delegation(db, admin.id, ligne.id)
    db.flush()
    assert tr.active_delegation(db, formateur.id) is None
    assert not tr.can_manage(db, formateur.id, espace)
    with pytest.raises(tr.TrainingDenied):
        tr.create_space(db, formateur.id, "Après révocation", "group")
    for appel in gestion:
        with pytest.raises(tr.TrainingDenied):
            appel(formateur.id)
    # Double révocation refusée (idempotence tracée, pas silencieuse).
    with pytest.raises(tr.TrainingDenied):
        tr.revoke_delegation(db, admin.id, ligne.id)
    actions = set(db.scalars(select(AuditLog.action)))
    assert "TRAINING_DELEGATION_REVOKED" in actions
    # Expiration : mêmes effets que la révocation, sans intervention administrative.
    nouvelle = tr.grant_delegation(db, admin.id, formateur.id, 1)
    db.flush()
    assert tr.active_delegation(db, formateur.id).id == nouvelle.id
    base = tr.now()
    monkeypatch.setattr(tr, "now", lambda: base + timedelta(days=2))
    db.flush()
    assert tr.active_delegation(db, formateur.id) is None
    with pytest.raises(tr.TrainingDenied):
        tr.create_space(db, formateur.id, "Après expiration", "group")
    etats = {r[0].id: r[3] for r in tr.delegation_rows(db)}
    assert etats[ligne.id] == "révoquée" and etats[nouvelle.id] == "expirée"


def test_delegue_sans_choix_d_identite_ni_privilege(db: Session, ctx: dict, monde: dict):
    admin, formateur, autre, eleve_a, eleve_b = (monde["admin"], monde["formateur"], monde["autre"],
                                                 monde["eleve_a"], monde["eleve_b"])
    tr.grant_delegation(db, admin.id, formateur.id, 10)
    db.flush()
    espace = tr.create_space(db, formateur.id, "Groupe délégué", "group")
    db.flush()
    # Le délégué n'affecte que des stagiaires, par adresse exacte, jamais par identifiant numérique.
    with pytest.raises(tr.TrainingDenied):
        tr.enroll(db, formateur.id, espace.id, eleve_a.id, "learner")
    with pytest.raises(tr.TrainingDenied):
        tr.enroll(db, formateur.id, espace.id, kind="trainer", email=autre.email)
    with pytest.raises(tr.TrainingDenied):
        tr.enroll(db, formateur.id, espace.id, email=admin.email)
    with pytest.raises(tr.TrainingDenied):
        tr.enroll(db, formateur.id, espace.id, email="inconnu06@lac06.example.test")
    with pytest.raises(tr.TrainingDenied):
        tr.enroll(db, formateur.id, espace.id, kind="learner")
    # Adresse exacte (casse et espaces normalisés) : identité pédagogique résolue sans annuaire.
    tr.enroll(db, formateur.id, espace.id, email=" Eleve06A@LAC06.example.test ")
    db.flush()
    m = db.get(TrainingMember, (espace.id, eleve_a.id))
    assert m is not None and m.kind == "learner" and not m.revoked
    # Dossier collectif commun : consultation seule. La saisie vit dans le dossier individuel
    # généré automatiquement dès l'affectation effective (même moteur pour admin et délégué).
    assert set(tr.effective_roles(db, eleve_a.id, espace.company_id)) == {"LECTEUR"}
    dossier = db.scalar(select(TrainingSpace).where(TrainingSpace.parent_group_id == espace.id,
                                                    TrainingSpace.owner_id == eleve_a.id))
    assert dossier is not None and dossier.kind == "individual" and dossier.owner_id == eleve_a.id
    assert set(tr.effective_roles(db, eleve_a.id, dossier.company_id)) == {"COMPTABLE"}
    with pytest.raises(tr.TrainingDenied):
        tr.enroll(db, formateur.id, espace.id, email=eleve_a.email)  # anti-doublon
    # Aucune prise de contrôle : ni formateur imposé, ni propriétaire imposé, ni modèle.
    with pytest.raises(tr.TrainingDenied):
        tr.create_space(db, formateur.id, "Avec formateur", "group", trainer_id=autre.id)
    with pytest.raises(tr.TrainingDenied):
        tr.create_space(db, formateur.id, "Avec propriétaire", "group", owner_id=eleve_a.id)
    with pytest.raises(tr.TrainingDenied):
        tr.create_space(db, formateur.id, "Individuel sans élève", "individual")
    with pytest.raises(tr.TrainingDenied):
        tr.create_space(db, formateur.id, "Collectif avec e-mail", "group", owner_email=eleve_b.email)
    individuel = tr.create_space(db, formateur.id, "Individuel délégué", "individual",
                                 owner_email="Eleve06B@LAC06.example.test")
    assert individuel.owner_id == eleve_b.id and individuel.responsible_trainer_id == formateur.id
    with pytest.raises(tr.TrainingDenied):
        tr.enroll(db, formateur.id, individuel.id, email=eleve_a.email)
    # Aucune opération réservée à l'administration plateforme.
    for appel in (
        lambda: tr.archive(db, formateur.id, espace.id),
        lambda: tr.grant_delegation(db, formateur.id, autre.id, 5),
        lambda: tr.revoke_delegation(db, formateur.id, 1),
        lambda: tr.issue_invitation(db, formateur.id, "recrue06@lac06.example.test", "R", "U", "trainer", espace.id),
    ):
        with pytest.raises(tr.TrainingDenied):
            appel()
    # Le délégué n'obtient aucun rôle dans les dossiers comptables réels.
    assert tr.effective_roles(db, formateur.id, ctx["company"].id) == frozenset()
    assert not is_platform_admin(db, formateur.id)
    assert db.scalar(select(TrainingSpace.id).where(TrainingSpace.responsible_trainer_id == formateur.id)) is not None


def test_invitation_sous_habilitation_revoquee_reste_invalide(db: Session, monde: dict, monkeypatch):
    admin, formateur = monde["admin"], monde["formateur"]
    ligne = tr.grant_delegation(db, admin.id, formateur.id, 10)
    db.flush()
    espace = tr.create_space(db, formateur.id, "Groupe invitant", "group")
    db.flush()
    invite = tr.issue_invitation(db, formateur.id, "nouveau06@lac06.example.test", "Nouveau", "Stagiaire",
                                 "learner", espace.id)
    db.flush()
    invitation = db.get(TrainingInvitation, invite.id, populate_existing=True)
    assert invitation is not None and invitation.issued_by_delegation_id == ligne.id
    assert invite.status == DEMANDE_INVITATION_EMISE and invite.invitation_token_hash is not None
    # Révocation de l'habilitation : le jeton encore en attente est invalidé immédiatement.
    tr.revoke_delegation(db, admin.id, ligne.id)
    db.flush()
    invite = db.get(AccountRequest, invite.id, populate_existing=True)
    assert invite.status == DEMANDE_EXPIREE and invite.invitation_token_hash is None
    with pytest.raises(tr.TrainingDenied):
        tr.accept_invitation(db, invite, invitation, "hash-factice")
    # Expiration : même refus à l'acceptation, même avec un jeton non révoqué.
    ligne2 = tr.grant_delegation(db, admin.id, formateur.id, 5)
    db.flush()
    espace2 = tr.create_space(db, formateur.id, "Groupe expirant", "group")
    db.flush()
    tardif = tr.issue_invitation(db, formateur.id, "tardif06@lac06.example.test", "Tardif", "Stagiaire",
                                 "learner", espace2.id)
    db.flush()
    invitation2 = db.get(TrainingInvitation, tardif.id, populate_existing=True)
    base = tr.now()
    monkeypatch.setattr(tr, "now", lambda: base + timedelta(days=6))
    db.flush()
    assert tr.active_delegation(db, formateur.id) is None
    with pytest.raises(tr.TrainingDenied):
        tr.accept_invitation(db, db.get(AccountRequest, tardif.id, populate_existing=True), invitation2, "hash-factice")
    assert db.scalar(select(AccountRequest.created_user_id).where(AccountRequest.id == tardif.id)) is None


def test_cloture_lecture_seule_preuves_conservees(client, db: Session, monde: dict):
    admin, formateur, eleve_a, eleve_b = (monde["admin"], monde["formateur"], monde["eleve_a"], monde["eleve_b"])
    tr.grant_delegation(db, admin.id, formateur.id, 10)
    db.flush()
    espace = tr.create_space(db, formateur.id, "Groupe clôturé 06", "group")
    db.flush()
    tr.enroll(db, formateur.id, espace.id, email=eleve_a.email)
    tache = tr.add_task(db, formateur.id, espace.id, "Devoir à corriger", "Consigne", "text")
    tr.submit(db, eleve_a.id, espace.id, tache.id, "Copie non corrigée")
    db.commit()
    sid, tid, eleve_id, email_b = espace.id, tache.id, eleve_a.id, eleve_b.email
    assert tr.pending_reviews(db, sid) == 1
    _connecter(client, db, formateur)
    # Interface ouverte : clôture proposée avec reconnaissance explicite des remises non corrigées.
    ouvert = client.get(f"/formation/{sid}")
    assert ouvert.status_code == 200, ouvert.text
    assert "Publier le devoir" in ouvert.text and "Clôturer la formation" in ouvert.text
    assert "1 remise(s) en attente de correction" in ouvert.text
    # Clôture sans reconnaissance : refusée, aucune clôture silencieuse.
    r = client.post(f"/formation/{sid}/cloturer", data={}, follow_redirects=False)
    assert r.status_code == 403
    assert db.get(TrainingSpace, sid, populate_existing=True).closed_at is None
    # Clôture explicite par le formateur responsable.
    r = client.post(f"/formation/{sid}/cloturer", data={"acknowledge_pending": "true"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    espace = db.get(TrainingSpace, sid, populate_existing=True)
    assert espace.closed_at is not None and espace.closed_by == formateur.id and espace.closed_pending == 1
    # Interface clôturée : lecture seule, aucun formulaire de mutation.
    ferme = client.get(f"/formation/{sid}")
    assert ferme.status_code == 200, ferme.text
    assert "Formation clôturée" in ferme.text and "consultation seule" in ferme.text
    for interdit in ("Publier le devoir", "Évaluer", "Clôturer la formation", 'name="score"'):
        assert interdit not in ferme.text, interdit
    index = client.get("/formation")
    assert index.status_code == 200 and "Clôturée (lecture seule)" in index.text
    # Toute mutation est refusée après clôture, y compris par le formateur responsable.
    for appel in (
        lambda: tr.add_task(db, formateur.id, sid, "Après clôture", "Non"),
        lambda: tr.review(db, formateur.id, sid, tid, eleve_id, 15, "Tardif"),
        lambda: tr.enroll(db, formateur.id, sid, email=email_b),
        lambda: tr.revoke(db, formateur.id, sid, eleve_id),
        lambda: tr.update_content(db, formateur.id, sid, "x", "y"),
        lambda: tr.close(db, formateur.id, sid),
        lambda: tr.issue_invitation(db, formateur.id, "autre06@lac06.example.test", "A", "B", "learner", sid),
        lambda: tr.submit(db, eleve_id, sid, tid, "Seconde remise"),
    ):
        with pytest.raises(tr.TrainingDenied):
            appel()
    # Preuves et résultats conservés : la clôture ne supprime ni ne réécrit rien.
    _, _, taches, remises = tr.task_view(db, eleve_id, sid)
    assert [t.title for t in taches] == ["Devoir à corriger"]
    assert [s.answer for s in remises] == ["Copie non corrigée"]
    assert tr.task_view(db, formateur.id, sid)[2][0].title == "Devoir à corriger"
    assert tr.activity_summary(db, formateur.id, sid)["pending"] == 1
    remise = db.get(TrainingSubmission, (tid, eleve_id), populate_existing=True)
    assert remise.answer == "Copie non corrigée" and remise.score is None and remise.reviewed_at is None
    actions = set(db.scalars(select(AuditLog.action)))
    assert "TRAINING_SPACE_CLOSED" in actions


def test_interface_delegue_cloisonnee_et_protegee(client, db: Session, monde: dict):
    admin, formateur, autre = monde["admin"], monde["formateur"], monde["autre"]
    eleve_a, eleve_b = monde["eleve_a"], monde["eleve_b"]
    socle_id, autre_id = monde["socle"].id, autre.id
    eleve_a_id, eleve_b_id = eleve_a.id, eleve_b.id
    email_a, email_b = eleve_a.email, eleve_b.email
    tr.grant_delegation(db, admin.id, formateur.id, 10)
    db.commit()
    _connecter(client, db, formateur)
    # Le délégué ne reçoit ni l'administration des habilitations ni le répertoire global.
    page = client.get("/formation")
    assert page.status_code == 200, page.text
    assert "Nouvelle session" in page.text
    assert "Créer ma formation" in client.get("/formation?vue=creer").text
    for reserve in ("Habilitations pédagogiques", "Répertoire des formations", "Créer un espace pédagogique"):
        assert reserve not in page.text, reserve
    # Création dans son propre périmètre : il devient formateur responsable.
    r = client.post("/formation/espaces", data={"name": "Ma formation 06", "kind": "group"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    mien = db.scalar(select(TrainingSpace).where(TrainingSpace.name == "Ma formation 06"))
    assert mien is not None and mien.responsible_trainer_id == formateur.id
    mid = mien.id
    # Falsification d'identifiants : propriétaire, formateur, modèle ou e-mail imposés → refus.
    for donnees in (
        {"name": "X", "kind": "group", "owner_id": str(eleve_a_id)},
        {"name": "X", "kind": "group", "trainer_id": str(autre_id)},
        {"name": "X", "kind": "group", "owner_id": "1 OR 1=1"},
        {"name": "X", "kind": "group", "model": "modele"},
        {"name": "X", "kind": "group", "email": "quelquun@lac06.example.test"},
    ):
        r = client.post("/formation/espaces", data=donnees, follow_redirects=False)
        assert r.status_code == 403, (donnees, r.status_code)
    assert db.scalar(select(TrainingSpace.id).where(TrainingSpace.name == "X")) is None
    # Dossier individuel : uniquement par adresse exacte d'une identité pédagogique.
    r = client.post("/formation/espaces", data={"name": "Individuel 06", "kind": "individual", "email": email_b},
                    follow_redirects=False)
    assert r.status_code == 303, r.text
    individuel = db.scalar(select(TrainingSpace).where(TrainingSpace.name == "Individuel 06"))
    assert individuel is not None and individuel.owner_id == eleve_b_id and individuel.responsible_trainer_id == formateur.id
    # Habilitation et archivage restent réservés à l'administration plateforme.
    assert client.post("/formation/habilitations", data={"user_id": str(autre_id), "days": "10"},
                       follow_redirects=False).status_code == 403
    assert client.post("/formation/habilitations/1/revoquer", follow_redirects=False).status_code == 403
    assert client.post(f"/formation/{mid}/archiver", follow_redirects=False).status_code == 403
    # Cloisonnement : la formation socle (créée par l'administration) reste hors périmètre.
    assert client.post(f"/formation/{socle_id}/contenu", data={"description": "x", "objectives": "y"},
                       follow_redirects=False).status_code == 403
    assert client.post(f"/formation/{socle_id}/cloturer", data={}, follow_redirects=False).status_code == 403
    # CSRF : sans preuve ou avec une preuve fausse, aucune mutation.
    assert client.request("POST", f"/formation/{mid}/contenu",
                          data={"description": "pirate", "objectives": "pirate"}).status_code == 403
    assert client.request("POST", f"/formation/{mid}/contenu",
                          data={"description": "pirate", "objectives": "pirate", "csrf_token": "invalide"}).status_code == 403
    assert db.get(TrainingSpace, mid, populate_existing=True).description == ""
    # Gestion légitime de sa propre formation.
    assert client.post(f"/formation/{mid}/contenu", data={"description": "Mes consignes", "objectives": "Objectif"},
                       follow_redirects=False).status_code == 303
    assert db.get(TrainingSpace, mid, populate_existing=True).description == "Mes consignes"
    assert client.post(f"/formation/{mid}/devoirs", data={"title": "Devoir 06", "instructions": "Consigne"},
                       follow_redirects=False).status_code == 303
    # Affectation par e-mail uniquement, anti-doublon, révocation unique.
    assert client.post(f"/formation/{mid}/membres", data={"kind": "learner", "target_id": str(eleve_a_id)},
                       follow_redirects=False).status_code == 403
    assert client.post(f"/formation/{mid}/membres", data={"kind": "trainer", "email": email_a},
                       follow_redirects=False).status_code == 403
    assert client.post(f"/formation/{mid}/membres", data={"kind": "learner", "email": email_a},
                       follow_redirects=False).status_code == 303
    assert client.post(f"/formation/{mid}/membres", data={"kind": "learner", "email": email_a},
                       follow_redirects=False).status_code == 403
    assert client.post(f"/formation/{mid}/membres/{eleve_a_id}/revoquer", follow_redirects=False).status_code == 303
    assert db.get(TrainingMember, (mid, eleve_a_id), populate_existing=True).revoked
    assert client.post(f"/formation/{mid}/membres/{eleve_a_id}/revoquer", follow_redirects=False).status_code == 403
    actions = set(db.scalars(select(AuditLog.action)))
    assert {"TRAINING_SPACE_CREATED", "TRAINING_MEMBER_ADDED", "TRAINING_MEMBER_REVOKED",
            "TRAINING_TASK_CREATED", "TRAINING_SPACE_CONTENT_UPDATED"} <= actions


def test_deux_stagiaires_isoles_dans_formation_deleguee(client, db: Session, monde: dict):
    admin, formateur = monde["admin"], monde["formateur"]
    eleve_a, eleve_b = monde["eleve_a"], monde["eleve_b"]
    a_id, b_id, email_a, email_b = eleve_a.id, eleve_b.id, eleve_a.email, eleve_b.email
    tr.grant_delegation(db, admin.id, formateur.id, 10)
    db.flush()
    espace = tr.create_space(db, formateur.id, "Groupe isolé 06", "group")
    db.flush()
    tr.enroll(db, formateur.id, espace.id, email=email_a)
    tr.enroll(db, formateur.id, espace.id, email=email_b)
    tache = tr.add_task(db, formateur.id, espace.id, "Devoir isolé", "Consigne")
    tr.submit(db, a_id, espace.id, tache.id, "Secret de A")
    tr.submit(db, b_id, espace.id, tache.id, "Secret de B")
    db.commit()
    sid, tid = espace.id, tache.id
    # Stagiaire A : sa seule copie, aucun droit de correction ni de publication.
    _connecter(client, db, eleve_a)
    page = client.get(f"/formation/{sid}")
    assert page.status_code == 200, page.text
    assert "Secret de A" in page.text and "Secret de B" not in page.text
    for interdit in ('name="score"', "Publier le devoir", "Secret de B", "Eleve06B"):
        assert interdit not in page.text, interdit
    assert client.post(f"/formation/{sid}/devoirs/{tid}/remises/{b_id}/evaluation",
                       data={"score": "20", "feedback": "Falsifié"}, follow_redirects=False).status_code == 403
    assert client.post(f"/formation/{sid}/devoirs", data={"title": "Abus", "instructions": "Non"},
                       follow_redirects=False).status_code == 403
    assert client.post(f"/formation/{sid}/devoirs/{tid}/remise", data={"answer": "Seconde remise"},
                       follow_redirects=False).status_code == 403  # anti-doublon de remise
    assert db.get(TrainingSubmission, (tid, b_id), populate_existing=True).score is None
    # Le formateur délégué voit les deux copies, corrige, et la seconde correction est refusée.
    _connecter(client, db, formateur)
    page = client.get(f"/formation/{sid}")
    assert page.status_code == 200 and "Secret de A" in page.text and "Secret de B" in page.text
    r = client.post(f"/formation/{sid}/devoirs/{tid}/remises/{a_id}/evaluation",
                    data={"score": "16", "feedback": "Correct"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    remise = db.get(TrainingSubmission, (tid, a_id), populate_existing=True)
    assert remise.score == 16 and remise.reviewed_by == formateur.id and remise.reviewed_at is not None
    assert client.post(f"/formation/{sid}/devoirs/{tid}/remises/{a_id}/evaluation",
                       data={"score": "20", "feedback": "Encore"}, follow_redirects=False).status_code == 403
    assert db.get(TrainingSubmission, (tid, a_id), populate_existing=True).score == 16
    actions = set(db.scalars(select(AuditLog.action)))
    assert {"TRAINING_TASK_SUBMITTED", "TRAINING_TASK_REVIEWED"} <= actions


def _confirmer_admin(db: Session, client, admin):
    """Administrateur plateforme avec second facteur, session adossée et confirmation renforcée."""
    _facteur(db, admin)
    client.cookies.clear()
    jeton = create_session(db, admin, mfa_passed=True)
    client.cookies.set(SESSION_COOKIE, jeton)
    db.add(TrainingAdminGrant(jti=decode_token(jeton)["jti"], expires_at=tr.now() + timedelta(minutes=5)))
    db.commit()


def test_administration_plateforme_habilitations_et_cloture(client, db: Session, monde: dict):
    admin, autre, socle = monde["admin"], monde["autre"], monde["socle"]
    autre_id, socle_id = autre.id, socle.id
    # Sans second facteur enrôlé, l'administration pédagogique reste fermée.
    _connecter(client, db, admin)
    assert client.get("/formation").status_code == 200
    assert client.post("/formation/habilitations", data={"user_id": str(autre_id), "days": "10"},
                       follow_redirects=False).status_code == 403
    assert client.post(f"/formation/{socle_id}/cloturer", data={}, follow_redirects=False).status_code == 403
    assert db.scalar(select(TrainingTrainerDelegation.id).where(TrainingTrainerDelegation.user_id == autre_id)) is None
    # Avec second facteur et confirmation : attribution puis révocation par l'administration.
    _confirmer_admin(db, client, admin)
    page = client.get("/formation?vue=habilitations")
    assert page.status_code == 200 and "Habilitations pédagogiques" in page.text
    r = client.post("/formation/habilitations", data={"user_id": str(autre_id), "days": "10"},
                    follow_redirects=False)
    assert r.status_code == 303, r.text
    ligne = db.scalar(select(TrainingTrainerDelegation).where(TrainingTrainerDelegation.user_id == autre_id))
    assert ligne is not None and ligne.granted_by == admin.id and ligne.revoked_at is None
    assert tr.active_delegation(db, autre_id).id == ligne.id
    assert "AutreFormateur06" in client.get("/formation?vue=habilitations").text
    r = client.post(f"/formation/habilitations/{ligne.id}/revoquer", follow_redirects=False)
    assert r.status_code == 303, r.text
    assert db.get(TrainingTrainerDelegation, ligne.id, populate_existing=True).revoked_at is not None
    assert tr.active_delegation(db, autre_id) is None
    # L'administration conserve la gestion et la clôture des formations existantes.
    assert tr.can_manage(db, admin.id, db.get(TrainingSpace, socle_id, populate_existing=True))
    r = client.post(f"/formation/{socle_id}/cloturer", data={}, follow_redirects=False)
    assert r.status_code == 303, r.text
    ferme = db.get(TrainingSpace, socle_id, populate_existing=True)
    assert ferme.closed_at is not None and ferme.closed_by == admin.id
    actions = set(db.scalars(select(AuditLog.action)))
    assert {"TRAINING_DELEGATION_GRANTED", "TRAINING_DELEGATION_REVOKED", "TRAINING_SPACE_CLOSED"} <= actions


def test_hors_environnement_qualifie_aucun_service(client, db: Session, monde: dict, monkeypatch):
    admin, formateur, socle = monde["admin"], monde["formateur"], monde["socle"]
    admin_id, formateur_id, socle_id = admin.id, formateur.id, socle.id
    ligne = tr.grant_delegation(db, admin_id, formateur_id, 10)
    espace = tr.create_space(db, formateur_id, "Groupe qualifié 06", "group")
    db.commit()
    sid = espace.id
    # Hors démo/test, le service pédagogique est intégralement indisponible, habilitation comprise.
    monkeypatch.setattr(tr.settings, "environment", "production")
    assert not tr.enabled()
    assert tr.active_delegation(db, formateur_id) is None
    assert tr.can_manage(db, admin_id, db.get(TrainingSpace, socle_id, populate_existing=True)) is False
    assert tr.managed_spaces(db, formateur_id) == []
    with pytest.raises(tr.TrainingDenied):
        tr.scope(db, admin_id)
    for appel in (
        lambda: tr.create_space(db, formateur_id, "Interdit", "group"),
        lambda: tr.update_content(db, formateur_id, sid, "x", "y"),
        lambda: tr.close(db, admin_id, sid),
        lambda: tr.enroll(db, admin_id, sid, monde["eleve_a"].id, "learner"),
        lambda: tr.grant_delegation(db, admin_id, monde["autre"].id, 10),
    ):
        with pytest.raises(tr.TrainingDenied):
            appel()
    etats = {r[0].id: r[3] for r in tr.delegation_rows(db)}
    assert etats[ligne.id] == "inactive (environnement non qualifié)"
    # L'interface refuse l'accès sans révéler ni exploiter l'habilitation.
    _connecter(client, db, formateur)
    assert client.get("/formation").status_code == 403
    assert client.get(f"/formation/{sid}").status_code == 403


def test_aucun_elargissement_hors_perimetre_pedagogique(db: Session, ctx: dict, monde: dict):
    admin, formateur = monde["admin"], monde["formateur"]
    comptable = create_user(db, "comptable06@lac06.example.test", secrets.token_urlsafe(24),
                            full_name="Comptable06", roles=("COMPTABLE",), company=ctx["company"])
    db.flush()
    avant = tr.effective_roles(db, comptable.id, ctx["company"].id)
    assert avant == frozenset({"COMPTABLE"})
    # Ni l'habilitation ni la gestion pédagogique ne s'ouvrent à un rôle comptable.
    assert not is_platform_admin(db, comptable.id)
    assert comptable.id not in {cid for cid, _, _ in tr.delegation_candidates(db)}
    with pytest.raises(tr.TrainingDenied):
        tr.scope(db, comptable.id)
    with pytest.raises(tr.TrainingDenied):
        tr.grant_delegation(db, comptable.id, formateur.id, 10)
    assert not tr.can_manage(db, comptable.id, monde["socle"])
    tr.grant_delegation(db, admin.id, formateur.id, 10)
    db.flush()
    espace = tr.create_space(db, formateur.id, "Groupe rôles 06", "group")
    db.flush()
    # Le délégué n'obtient qu'un rôle de lecture dans le dossier fictif de sa formation.
    assert set(tr.effective_roles(db, formateur.id, espace.company_id)) == {"LECTEUR"}
    assert tr.effective_roles(db, formateur.id, ctx["company"].id) == frozenset()
    assert tr.effective_roles(db, comptable.id, ctx["company"].id) == avant
    # L'administration plateforme conserve ses rôles réels et son périmètre complet.
    assert {"ADMIN", "EXPERT_COMPTABLE"} <= set(tr.effective_roles(db, admin.id, ctx["company"].id))
    assert tr.scope(db, admin.id) == ("admin", None)
    assert is_platform_admin(db, admin.id)







    assert tr.scope(db, admin.id) == ("admin", None)
    assert is_platform_admin(db, admin.id)


# --- Complément impératif FINAL-06 : moteur unique de provisionnement automatique ---------------


def _dossier(db: Session, group_id: int, learner_id: int):
    return db.scalar(select(TrainingSpace).where(TrainingSpace.parent_group_id == group_id,
                                                  TrainingSpace.owner_id == learner_id))


def _dossiers(db: Session, group_id: int) -> list[TrainingSpace]:
    return list(db.scalars(select(TrainingSpace).where(TrainingSpace.parent_group_id == group_id)
                            .order_by(TrainingSpace.id)))


def test_moteur_unique_provisionnement_admin_et_delegue(db: Session, ctx: dict, monde: dict):
    """Un seul moteur : affectation admin ou délégué → dossier comptable individuel automatique."""
    import json
    admin, formateur, eleve_a, eleve_b = (monde["admin"], monde["formateur"],
                                          monde["eleve_a"], monde["eleve_b"])
    tr.grant_delegation(db, admin.id, formateur.id, 10)
    db.flush()
    # Voie administration plateforme : affectation directe par identifiant.
    groupe_admin = tr.create_space(db, admin.id, "Groupe provision admin 06", "group", trainer_id=formateur.id)
    tr.enroll(db, admin.id, groupe_admin.id, eleve_a.id, "learner")
    db.flush()
    dossier_a = _dossier(db, groupe_admin.id, eleve_a.id)
    assert dossier_a is not None and dossier_a.kind == "individual"
    assert dossier_a.owner_id == eleve_a.id and dossier_a.parent_group_id == groupe_admin.id
    assert dossier_a.created_by == admin.id
    assert dossier_a.company_id != groupe_admin.company_id and dossier_a.ends_at == groupe_admin.ends_at
    assert (dossier_a.description, dossier_a.objectives) == (groupe_admin.description, groupe_admin.objectives)
    # Isolation comptable : collectif en lecture seule, saisie dans le seul dossier individuel.
    assert set(tr.effective_roles(db, eleve_a.id, groupe_admin.company_id)) == {"LECTEUR"}
    assert set(tr.effective_roles(db, eleve_a.id, dossier_a.company_id)) == {"COMPTABLE"}
    assert not can_access(db, eleve_a.id, groupe_admin.company_id, "COMPTABLE", "ADMIN", "EXPERT_COMPTABLE")
    # Le formateur responsable est rattaché en lecture seule au dossier dérivé.
    assert set(tr.effective_roles(db, formateur.id, dossier_a.company_id)) == {"LECTEUR"}
    # Voie formateur habilité : affectation par adresse exacte, même moteur unique.
    groupe_delegue = tr.create_space(db, formateur.id, "Groupe provision délégué 06", "group")
    tr.enroll(db, formateur.id, groupe_delegue.id, email=eleve_b.email)
    db.flush()
    dossier_b = _dossier(db, groupe_delegue.id, eleve_b.id)
    assert dossier_b is not None and dossier_b.kind == "individual" and dossier_b.owner_id == eleve_b.id
    assert dossier_b.created_by == formateur.id and dossier_b.company_id != groupe_delegue.company_id
    assert dossier_b.company_id != dossier_a.company_id
    assert set(tr.effective_roles(db, eleve_b.id, groupe_delegue.company_id)) == {"LECTEUR"}
    assert set(tr.effective_roles(db, eleve_b.id, dossier_b.company_id)) == {"COMPTABLE"}
    assert set(tr.effective_roles(db, formateur.id, dossier_b.company_id)) == {"LECTEUR"}
    # Isolation croisée : aucun droit d'un stagiaire sur le dossier ou le collectif de l'autre.
    assert not tr.effective_roles(db, eleve_a.id, dossier_b.company_id)
    assert not tr.effective_roles(db, eleve_b.id, dossier_a.company_id)
    assert not tr.effective_roles(db, eleve_a.id, groupe_delegue.company_id)
    assert not tr.effective_roles(db, eleve_b.id, groupe_admin.company_id)
    # Absence de doublon : même moteur idempotent, contrainte unique (groupe, stagiaire).
    assert tr.distribute_case(db, formateur.id, groupe_admin.id, eleve_a.id, "Doublon").id == dossier_a.id
    assert tr.distribute_case(db, formateur.id, groupe_delegue.id, eleve_b.id, "Doublon").id == dossier_b.id
    with pytest.raises(tr.TrainingDenied):
        tr.enroll(db, admin.id, groupe_admin.id, eleve_a.id, "learner")
    assert len([d for d in _dossiers(db, groupe_admin.id) if d.owner_id == eleve_a.id]) == 1
    assert len(_dossiers(db, groupe_admin.id)) == 1 and len(_dossiers(db, groupe_delegue.id)) == 1
    # Traçabilité du moteur unique, quel que soit le gestionnaire (admin ou délégué).
    traces = list(db.scalars(select(AuditLog).where(AuditLog.action == "TRAINING_CASE_DISTRIBUTED")
                             .order_by(AuditLog.id)))
    origines = [(t.user_id, json.loads(t.payload_json)) for t in traces]
    assert any(uid == admin.id and p["origin"] == "affectation" and p["learner_id"] == eleve_a.id
               for uid, p in origines)
    assert any(uid == formateur.id and p["origin"] == "affectation" and p["learner_id"] == eleve_b.id
               for uid, p in origines)
    # Le délégué n'a reçu aucun rôle dans les dossiers réels ni dans le dossier du groupe socle.
    assert tr.effective_roles(db, formateur.id, ctx["company"].id) == frozenset()

def test_invitation_acceptee_provisionne_le_dossier_individuel(db: Session, monde: dict, monkeypatch):
    """Invitation stagiaire : aucun dossier avant acceptation, provisionnement à l'acceptation valide."""
    import json
    import re
    from app.core.security import hash_password
    from app.models import EmailOutbox
    from app.services import account_requests as iam
    admin, formateur = monde["admin"], monde["formateur"]
    monkeypatch.setattr(settings, "mail_simulation", True)
    monkeypatch.setattr(settings, "public_base_url", None)
    tr.grant_delegation(db, admin.id, formateur.id, 10)
    db.flush()
    groupe = tr.create_space(db, admin.id, "Groupe invitations 06", "group", trainer_id=formateur.id)
    db.flush()

    def accepter(demande):
        sortie = db.scalar(select(EmailOutbox).where(EmailOutbox.dedupe_key == f"invit-demande-{demande.id}"))
        jeton = re.search(r"/invitation\?token=([A-Za-z0-9_-]+)", sortie.body_text).group(1)
        _, recrue = iam.accepter_invitation(db, jeton, password_hash=hash_password(secrets.token_urlsafe(32)))
        db.flush()
        return jeton, recrue

    # Invitation émise par le formateur habilité dans son périmètre : rien n'existe avant acceptation.
    demande = tr.issue_invitation(db, formateur.id, "invite06@lac06.example.test", "Invité", "Stagiaire",
                                  "learner", groupe.id)
    db.flush()
    assert _dossiers(db, groupe.id) == []
    jeton, recrue = accepter(demande)
    dossier = _dossier(db, groupe.id, recrue.id)
    assert dossier is not None and dossier.kind == "individual" and dossier.owner_id == recrue.id
    assert dossier.company_id != groupe.company_id
    assert set(tr.effective_roles(db, recrue.id, groupe.company_id)) == {"LECTEUR"}
    assert set(tr.effective_roles(db, recrue.id, dossier.company_id)) == {"COMPTABLE"}
    assert not can_access(db, recrue.id, groupe.company_id, "COMPTABLE", "ADMIN", "EXPERT_COMPTABLE")
    assert set(tr.effective_roles(db, formateur.id, dossier.company_id)) == {"LECTEUR"}
    assert len(_dossiers(db, groupe.id)) == 1
    assert db.get(AccountRequest, demande.id, populate_existing=True).created_user_id == recrue.id
    # Rejeu / double clic : invitation à usage unique, aucun second dossier, aucun doublon.
    with pytest.raises(iam.AccountFlowError):
        iam.accepter_invitation(db, jeton, password_hash=hash_password(secrets.token_urlsafe(32)))
    assert len(_dossiers(db, groupe.id)) == 1
    # Invitation individuelle (administration) : l'espace individuel EST le dossier, sans dossier dérivé.
    demande_indiv = tr.issue_invitation(db, admin.id, "indiv06@lac06.example.test", "Indiv", "Stagiaire",
                                        "individual", space_name="Dossier individuel invité 06")
    db.flush()
    _, recrue_indiv = accepter(demande_indiv)
    espace_indiv = db.scalar(select(TrainingSpace).where(TrainingSpace.owner_id == recrue_indiv.id))
    assert espace_indiv is not None and espace_indiv.kind == "individual" and espace_indiv.parent_group_id is None
    assert set(tr.effective_roles(db, recrue_indiv.id, espace_indiv.company_id)) == {"COMPTABLE"}
    assert db.scalar(select(func.count(TrainingSpace.id)).where(
        TrainingSpace.parent_group_id == espace_indiv.id)) == 0
    traces = [(t.user_id, json.loads(t.payload_json)) for t in db.scalars(select(AuditLog).where(
        AuditLog.action == "TRAINING_CASE_DISTRIBUTED").order_by(AuditLog.id))]
    recrue_traces = [p for uid, p in traces if p["learner_id"] == recrue.id]
    assert len(recrue_traces) == 1 and recrue_traces[0]["origin"] == "affectation"
    assert recrue_traces[0]["parent_group_id"] == groupe.id
def test_provisionnement_atomique_aucun_etat_partiel(db: Session, monde: dict, monkeypatch):
    """Une panne en cours de provisionnement ne laisse ni membre, ni dossier, ni société, ni audit."""
    from app.models import Company
    admin, formateur, eleve_b = monde["admin"], monde["formateur"], monde["eleve_b"]
    groupe = tr.create_space(db, admin.id, "Groupe atomicité 06", "group", trainer_id=formateur.id)
    db.flush()
    gid, societe_collective = groupe.id, groupe.company_id
    db.commit()
    societes_avant = set(db.scalars(select(Company.id)))
    espaces_avant = set(db.scalars(select(TrainingSpace.id)))
    audits_avant = db.scalar(select(func.count(AuditLog.id)))
    reel = tr._grant_company_roles

    def en_echec(db_, user_id, company_id, codes):
        if user_id == eleve_b.id and company_id != societe_collective:
            raise RuntimeError("panne simulée du provisionnement")
        return reel(db_, user_id, company_id, codes)

    monkeypatch.setattr(tr, "_grant_company_roles", en_echec)
    with pytest.raises(RuntimeError):
        tr.enroll(db, admin.id, gid, eleve_b.id, "learner")
    db.rollback()
    # Aucun état partiel après échec : tout appartient à la même transaction que l'affectation.
    assert db.get(TrainingSpace, gid, populate_existing=True) is not None
    assert db.get(TrainingMember, (gid, eleve_b.id), populate_existing=True) is None
    assert _dossier(db, gid, eleve_b.id) is None
    assert set(db.scalars(select(Company.id))) == societes_avant
    assert set(db.scalars(select(TrainingSpace.id))) == espaces_avant
    assert db.scalar(select(func.count(AuditLog.id))) == audits_avant
    assert not tr.effective_roles(db, eleve_b.id, societe_collective)
    assert db.scalar(select(func.count(TrainingSpace.id)).where(
        TrainingSpace.parent_group_id == gid)) == 0
    # Reprise après rétablissement : une seule affectation, un seul dossier, aucun résidu.
    monkeypatch.setattr(tr, "_grant_company_roles", reel)
    tr.enroll(db, admin.id, gid, eleve_b.id, "learner")
    db.commit()
    dossier = _dossier(db, gid, eleve_b.id)
    assert dossier is not None and dossier.kind == "individual"
    assert len(_dossiers(db, gid)) == 1
    assert set(db.scalars(select(Company.id))) == societes_avant | {dossier.company_id}
    assert set(tr.effective_roles(db, eleve_b.id, dossier.company_id)) == {"COMPTABLE"}
    assert db.scalar(select(func.count(AuditLog.id)).where(
        AuditLog.action == "TRAINING_CASE_DISTRIBUTED")) >= 1


def test_saisie_collective_interdite_et_historiques_conserves(client, db: Session, monde: dict):
    """Aucune saisie stagiaire dans le dossier collectif ; historiques et sociétés intacts."""
    from datetime import date
    from app.models import Company, Entry, FiscalYear, Journal
    from app.services.accounting import create_entry
    from app.web.deps import COMPANY_COOKIE, csrf_token_for_jti
    admin, formateur, eleve_a, eleve_b = (monde["admin"], monde["formateur"],
                                          monde["eleve_a"], monde["eleve_b"])
    tr.grant_delegation(db, admin.id, formateur.id, 10)
    db.flush()
    groupe = tr.create_space(db, formateur.id, "Groupe saisie 06", "group")
    tr.enroll(db, formateur.id, groupe.id, email=eleve_a.email)
    db.flush()
    dossier_a = _dossier(db, groupe.id, eleve_a.id)
    assert dossier_a is not None
    collectif = groupe.company_id
    # Historique collectif préexistant (données fictives) : il doit rester strictement intact.
    annee = db.scalar(select(FiscalYear).where(FiscalYear.company_id == collectif, FiscalYear.year == 2026))
    journal = db.scalar(select(Journal).where(Journal.company_id == collectif, Journal.code == "BQ"))
    historique = create_entry(db, company_id=collectif, fiscal_year=annee, journal=journal,
                              entry_date=date(2026, 12, 20), label="Historique collectif conservé",
                              lines=[{"account_number": "5141", "debit": 1000},
                                     {"account_number": "1111", "credit": 1000}],
                              created_by=eleve_a.id, validate=True)
    db.commit()
    hid, hlabel = historique.id, historique.label
    societes_avant = {c.id: (c.name, c.is_active) for c in db.scalars(select(Company))}
    espaces_avant = {s.id: (s.company_id, s.kind, s.owner_id) for s in db.scalars(select(TrainingSpace))}
    # Nouvelle affectation : le moteur unique crée un dossier neuf sans cloner ni déplacer l'historique.
    tr.enroll(db, formateur.id, groupe.id, email=eleve_b.email)
    db.commit()
    ancien = db.get(Entry, hid, populate_existing=True)
    assert ancien is not None and ancien.company_id == collectif and ancien.label == hlabel
    assert ancien.created_by == eleve_a.id and ancien.status == "validated"
    assert {c.id: (c.name, c.is_active) for c in db.scalars(select(Company)) if c.id in societes_avant} == societes_avant
    assert {s.id: (s.company_id, s.kind, s.owner_id) for s in db.scalars(select(TrainingSpace))
            if s.id in espaces_avant} == espaces_avant
    dossier_b = _dossier(db, groupe.id, eleve_b.id)
    assert dossier_b is not None and dossier_b.company_id not in (collectif, dossier_a.company_id)
    assert db.scalar(select(func.count(Entry.id)).where(Entry.company_id == dossier_b.company_id)) == 0
    # Isolation des preuves : le dossier collectif n'est jamais éligible, seul le dossier propre l'est.
    tache = tr.add_task(db, formateur.id, groupe.id, "Preuve privée 06", "Saisir dans le dossier individuel",
                        "entry", 2026)
    db.commit()
    case, eligibles = tr.eligible_entries(db, groupe, tache, eleve_a.id)
    assert case.company_id == dossier_a.company_id and eligibles == []
    # Saisie web : refusée (403) dans le dossier collectif, acceptée dans le dossier individuel.
    jeton = create_session(db, eleve_a, mfa_passed=True)
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE, jeton)
    entetes = {"X-CSRF-Token": csrf_token_for_jti(decode_token(jeton)["jti"])}
    donnees = {"journal_code": "BQ", "entry_date": "2026-12-20", "label": "Tentative collective",
               "account_number": ["5141", "1111"], "debit": ["1000", "0"], "credit": ["0", "1000"]}
    client.cookies.set(COMPANY_COOKIE, str(collectif))
    r = client.post("/ecritures/nouvelle", data=donnees, headers=entetes, follow_redirects=False)
    assert r.status_code == 403, r.text
    assert db.scalar(select(func.count(Entry.id)).where(
        Entry.company_id == collectif, Entry.label == "Tentative collective")) == 0
    client.cookies.set(COMPANY_COOKIE, str(dossier_a.company_id))
    assert client.get("/ecritures/nouvelle").status_code == 200
    r = client.post("/ecritures/nouvelle", data=donnees, headers=entetes, follow_redirects=False)
    assert r.status_code == 303, r.text
    assert db.scalar(select(func.count(Entry.id)).where(
        Entry.company_id == dossier_a.company_id, Entry.label == "Tentative collective")) == 1
    # L'écriture privée reste hors du collectif et l'historique collectif n'a pas bougé.
    assert db.scalar(select(func.count(Entry.id)).where(Entry.company_id == collectif)) == 1
    apres = db.get(Entry, hid, populate_existing=True)
    assert apres.company_id == collectif and apres.label == hlabel

def test_r1_collectif_historique_et_rattrapage(db: Session, monde: dict):
    """Représenter les affectations antérieures à FINAL-06 sans changer leurs données."""
    from app.models import Role
    from app.models.workspace import CompanyRoleAssignment
    admin, trainer, learner = monde["admin"], monde["formateur"], monde["eleve_a"]
    group = tr.create_space(db, admin.id, "Historique R1", "group", trainer_id=trainer.id)
    # Ancien modèle : membre collectif COMPTABLE, sans dossier dérivé.
    db.add(TrainingMember(space_id=group.id, user_id=learner.id, kind="learner"))
    tr._grant_company_roles(db, learner.id, group.company_id, ["COMPTABLE"])
    db.flush()
    role = db.scalar(select(Role).where(Role.code == "COMPTABLE"))
    assert db.get(CompanyRoleAssignment, (group.company_id, learner.id, role.id))
    assert tr.effective_roles(db, learner.id, group.company_id) == {"LECTEUR"}
    assert not can_access(db, learner.id, group.company_id, "COMPTABLE")
    assert tr.task_view(db, learner.id, group.id)[0].id == group.id
    case = tr.distribute_case(db, trainer.id, group.id, learner.id, "Rattrapage historique")
    assert tr.effective_roles(db, learner.id, case.company_id) == {"COMPTABLE"}
    assert db.get(CompanyRoleAssignment, (group.company_id, learner.id, role.id))
    assert tr.distribute_case(db, trainer.id, group.id, learner.id, "Rejeu").id == case.id


def test_r1_formateurs_multiples_et_premiere_habilitation(db: Session, monde: dict):
    admin, trainer, other, learner = (monde[k] for k in ("admin", "formateur", "autre", "eleve_b"))
    fresh = _personne(db, "NouveauFormateurR1")
    assert fresh.id in {uid for uid, _, _ in tr.delegation_candidates(db)}
    assert not tr.visible_spaces(db, fresh.id)
    tr.grant_delegation(db, admin.id, fresh.id, 10)
    assert tr.create_space(db, fresh.id, "Premiere formation R1", "group").responsible_trainer_id == fresh.id
    group = tr.create_space(db, admin.id, "Deux formateurs R1", "group", trainer_id=trainer.id)
    tr.enroll(db, admin.id, group.id, other.id, "trainer")
    tr.enroll(db, admin.id, group.id, learner.id, "learner")
    case = _dossier(db, group.id, learner.id)
    assert tr.effective_roles(db, trainer.id, case.company_id) == {"LECTEUR"}
    assert tr.effective_roles(db, other.id, case.company_id) == {"LECTEUR"}
    assert tr.effective_roles(db, learner.id, case.company_id) == {"COMPTABLE"}
    assert not tr.effective_roles(db, fresh.id, case.company_id)


def test_r1_cloture_parent_preserve_cloture_enfant_et_retour_admin(client, db: Session, monde: dict):
    admin, trainer, learner = (monde[k] for k in ("admin", "formateur", "eleve_a"))
    group = tr.create_space(db, admin.id, "Cloture successive R1", "group", trainer_id=trainer.id)
    tr.enroll(db, admin.id, group.id, learner.id, "learner")
    case = _dossier(db, group.id, learner.id)
    tr.close(db, admin.id, case.id)
    closed_at, closed_by = case.closed_at, case.closed_by
    gid, cid = group.id, case.id
    db.commit()
    _confirmer_admin(db, client, admin)
    r = client.post(f"/formation/{gid}/cloturer", data={}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/formation")
    assert not r.headers["location"].startswith(f"/formation/{gid}")
    assert db.get(TrainingSpace, gid, populate_existing=True).closed_at is not None
    case = db.get(TrainingSpace, cid, populate_existing=True)
    assert (case.closed_at, case.closed_by) == (closed_at, closed_by)
