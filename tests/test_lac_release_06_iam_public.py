"""Recette LAC-RELEASE-06 — durcissement IAM avant ouverture publique (V2).

Couvre les sept reserves IAM encore ouvertes a l'ouverture publique :

- IAM-R01 : notification administrative OPT-IN, sans aucune donnee personnelle ;
- IAM-R02 : limite anti-abus de la reinitialisation REELLEMENT respectee, avec
  une reponse strictement identique (aucun oracle) ;
- IAM-R03 : parcours prospect DEMO strictement LECTEUR, refuse et non corrige ;
- IAM-R04 : activation d'invitation a usage unique (un seul compte cree) ;
- IAM-R05 : confirmation d'activation emise une seule fois, dans la meme
  transaction que la creation du compte ;
- IAM-R06 : le lien de verification ne produit AUCUN effet au GET (pre-lectures
  des messageries et antivirus), la confirmation exige un POST porteur d'une
  preuve CSRF liee au jeton, et les contenus HTML echappent les valeurs ;
- IAM-R07 : parcours public formation FERME par defaut et liste blanche serveur
  des dossiers attribuables par le parcours public.

Aucune assertion historique n'est modifiee : ces tests sont additifs.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import hash_password
from app.db import seed as seed_module
from app.models import (
    DEMANDE_EN_ATTENTE,
    DEMANDE_KIND_FORMATION,
    DEMANDE_KIND_PROSPECT,
    DEMANDE_RECUE,
    AccountRequest,
    EmailOutbox,
    User,
)
from app.services import account_requests as parcours
from app.services import mail_content
from app.services.account_requests import AccountFlowError
from app.web import demandes as web_demandes
from app.web.deps import csrf_token_public

pytestmark = pytest.mark.usefixtures("ctx")

MOT_DE_PASSE = "phrase de passe publique 2026!"
ADMIN_NOTIF = "pilotage@example.ma"


def _emails(db: Session, kind: str) -> list[EmailOutbox]:
    """E-mails mis en file pour un type donne (file persistante, tous statuts)."""
    return list(
        db.execute(select(EmailOutbox).where(EmailOutbox.kind == kind)).scalars()
    )


def _demande(
    db: Session,
    *,
    email: str = "prospect@example.ma",
    kind: str = DEMANDE_KIND_PROSPECT,
    prenom: str = "Sara",
) -> tuple[AccountRequest, str]:
    """Demande publique deposee par le service (jeton clair non devinable)."""
    demande, jeton = parcours.deposer_demande(
        db,
        kind=kind,
        first_name=prenom,
        last_name="Lambert",
        company_name="Cabinet Test",
        email=email,
        phone=None,
        motif="decouverte",
    )
    db.commit()
    return demande, jeton


def _en_attente(db: Session, *, email: str = "prospect@example.ma") -> AccountRequest:
    """Demande dont l'e-mail est confirme (statut `en_attente`)."""
    demande, jeton = _demande(db, email=email)
    parcours.verifier_email(db, jeton)
    db.commit()
    return demande


def _invitation_emise(db: Session, ctx: dict, *, email: str = "prospect@example.ma") -> str:
    """Demande validee par l'administrateur : jeton d'invitation clair."""
    demande = _en_attente(db, email=email)
    jeton = parcours.valider_demande(
        db,
        demande,
        roles=["LECTEUR"],
        company_ids=[ctx["company"].id],
        admin_id=ctx["user"].id,
    )
    db.commit()
    return jeton


# ---------------------------------------------------------------------------
# IAM-R01 : notification administrative opt-in, sans donnee personnelle
# ---------------------------------------------------------------------------
class TestNotificationAdministrative:
    def test_r01_aucune_notification_par_defaut(self, client, db: Session, monkeypatch):
        """Sans destinataire configure, aucune notification n'est mise en file."""
        monkeypatch.setattr(settings, "admin_notification_email", None, raising=False)
        demande, jeton = _demande(db, email="defaut@example.ma")
        reponse = client.post(
            "/verifier-email",
            data={"token": jeton, "csrf_token": csrf_token_public(jeton)},
        )
        assert reponse.status_code == 200
        db.refresh(demande)
        assert demande.status == DEMANDE_EN_ATTENTE
        assert _emails(db, "admin_notification") == []

    def test_r01_notification_opt_in_sans_pii(self, client, db: Session, monkeypatch):
        """Avec destinataire, la notification part : reference, statut, lien, rien d'autre."""
        monkeypatch.setattr(settings, "admin_notification_email", ADMIN_NOTIF, raising=False)
        demande, jeton = _demande(db, email="pii@example.ma", prenom="Sara")
        reponse = client.post(
            "/verifier-email",
            data={"token": jeton, "csrf_token": csrf_token_public(jeton)},
        )
        assert reponse.status_code == 200
        notifications = _emails(db, "admin_notification")
        assert len(notifications) == 1
        notif = notifications[0]
        assert notif.to_email == ADMIN_NOTIF
        contenu = (notif.body_text or "") + (notif.body_html or "")
        assert f"demande #{demande.id}" in contenu
        # Aucune donnee personnelle du demandeur, aucun jeton dans le message.
        assert "pii@example.ma" not in contenu
        assert "Sara" not in contenu
        assert "Lambert" not in contenu
        assert jeton not in contenu
        # Le lien pointe vers l'administration authentifiee.
        assert "/admin/demandes" in contenu

    def test_r01_notification_non_dupliquee(self, client, db: Session, monkeypatch):
        """Le rejeu du lien ne produit ni second e-mail ni seconde notification."""
        monkeypatch.setattr(settings, "admin_notification_email", ADMIN_NOTIF, raising=False)
        demande, jeton = _demande(db, email="rejeu-notif@example.ma")
        preuve = csrf_token_public(jeton)
        for _ in range(2):
            assert client.post(
                "/verifier-email", data={"token": jeton, "csrf_token": preuve}
            ).status_code == 200
        assert len(_emails(db, "admin_notification")) == 1
        confirmations = _emails(db, "demande_confirmee")
        assert len(confirmations) == 1
        assert confirmations[0].dedupe_key == f"conf-demande-{demande.id}"


# ---------------------------------------------------------------------------
# IAM-R02 : anti-abus de la reinitialisation reellement applique
# ---------------------------------------------------------------------------
class TestAntiAbusReinitialisation:
    def test_r02_limite_respectee_reponse_uniforme(self, client, db: Session, monkeypatch):
        """Au-dela de la limite : aucun jeton, aucun e-mail, meme reponse."""
        monkeypatch.setattr(web_demandes, "REQUEST_IP_LIMIT", 1, raising=False)
        donnees = {"email": "admin@test.ma", "site_web": ""}
        premier = client.post("/mot-de-passe-oublie", data=donnees)
        second = client.post("/mot-de-passe-oublie", data=donnees)
        assert premier.status_code == 200
        assert second.status_code == 200
        assert premier.text == second.text  # aucun oracle de limite
        assert len(_emails(db, "reset")) == 1


# ---------------------------------------------------------------------------
# IAM-R03 : parcours prospect DEMO strictement LECTEUR (refus, jamais correction)
# ---------------------------------------------------------------------------
class TestProspectLectureSeule:
    def test_r03_role_non_lecteur_refuse(self, db: Session, ctx: dict):
        """Un formulaire manipule est REFUSE : aucune habilitation superieure."""
        demande = _en_attente(db, email="prospect-roles@example.ma")
        for role in ("COMPTABLE", "ADMIN", "EXPERT_COMPTABLE"):
            with pytest.raises(AccountFlowError):
                parcours.valider_demande(
                    db,
                    demande,
                    roles=[role],
                    company_ids=[ctx["company"].id],
                    admin_id=ctx["user"].id,
                )
        # Melange LECTEUR + role superieur : refuse aussi (aucun filtrage muet).
        with pytest.raises(AccountFlowError):
            parcours.valider_demande(
                db,
                demande,
                roles=["LECTEUR", "COMPTABLE"],
                company_ids=[ctx["company"].id],
                admin_id=ctx["user"].id,
            )
        # La demande reste en attente : aucun jeton d'invitation n'a fuite.
        db.refresh(demande)
        assert demande.status == DEMANDE_EN_ATTENTE
        assert demande.invitation_token_hash is None

    def test_r03_activation_rejoue_lecteur_meme_si_altere(self, db: Session, ctx: dict):
        """Une habilitation alteree en base est ramenee a LECTEUR a l'activation."""
        jeton = _invitation_emise(db, ctx, email="prospect-altere@example.ma")
        demande = db.execute(
            select(AccountRequest).where(AccountRequest.email == "prospect-altere@example.ma")
        ).scalar_one()
        demande.assigned_roles = json.dumps(["COMPTABLE", "ADMIN"])
        db.commit()
        demande, user = parcours.accepter_invitation(
            db, jeton, password_hash=hash_password(MOT_DE_PASSE)
        )
        db.commit()
        assert {role.code for role in user.roles} == {"LECTEUR"}


# ---------------------------------------------------------------------------
# IAM-R04 / IAM-R05 : activation a usage unique, confirmation unique
# ---------------------------------------------------------------------------
class TestActivationUnique:
    def test_r04_r05_activation_une_seule_fois(self, client, db: Session, ctx: dict):
        """Double soumission : un seul compte cree, une seule confirmation emise."""
        jeton = _invitation_emise(db, ctx, email="activation@example.ma")
        donnees = {
            "token": jeton,
            "password": MOT_DE_PASSE,
            "password_confirm": MOT_DE_PASSE,
            "site_web": "",
        }
        premier = client.post("/invitation", data=donnees, follow_redirects=False)
        assert premier.status_code == 303, premier.text
        second = client.post("/invitation", data=donnees, follow_redirects=False)
        assert second.status_code == 400, second.text
        comptes = list(
            db.execute(select(User).where(User.email == "activation@example.ma")).scalars()
        )
        assert len(comptes) == 1
        confirmations = _emails(db, "activation")
        assert len(confirmations) == 1
        assert confirmations[0].to_email == "activation@example.ma"


# ---------------------------------------------------------------------------
# IAM-R06 : verification sans effet au GET, preuve CSRF liee, HTML echappe
# ---------------------------------------------------------------------------
class TestVerificationEmail:
    def test_r06_get_sans_effet(self, client, db: Session):
        """Le lien visite par un antispam ne consomme ni le jeton ni d'e-mail."""
        demande, jeton = _demande(db, email="lecture-seule@example.ma")
        reponse = client.get(f"/verifier-email?token={jeton}")
        assert reponse.status_code == 200
        assert 'name="token"' in reponse.text
        assert csrf_token_public(jeton) in reponse.text
        # Deuxieme visite (pre-lecture puis clic reel) : toujours aucun effet.
        assert client.get(f"/verifier-email?token={jeton}").status_code == 200
        db.refresh(demande)
        assert demande.status == DEMANDE_RECUE
        assert _emails(db, "demande_confirmee") == []
        assert _emails(db, "verification") == []

    def test_r06_post_sans_preuve_refuse(self, client, db: Session):
        """Sans preuve, ou avec la preuve d'un AUTRE lien : aucun effet."""
        demande, jeton = _demande(db, email="sans-preuve@example.ma")
        assert client.post("/verifier-email", data={"token": jeton}).status_code == 400
        assert client.post(
            "/verifier-email",
            data={"token": jeton, "csrf_token": csrf_token_public("autre-jeton")},
        ).status_code == 400
        db.refresh(demande)
        assert demande.status == DEMANDE_RECUE

    def test_r06_rejeu_sans_second_email(self, client, db: Session):
        """Le POST confirme une fois ; le rejeu reste sans nouvel e-mail."""
        demande, jeton = _demande(db, email="post-verif@example.ma")
        preuve = csrf_token_public(jeton)
        assert client.post(
            "/verifier-email", data={"token": jeton, "csrf_token": preuve}
        ).status_code == 200
        assert client.post(
            "/verifier-email", data={"token": jeton, "csrf_token": preuve}
        ).status_code == 200
        db.refresh(demande)
        assert demande.status == DEMANDE_EN_ATTENTE
        assert len(_emails(db, "demande_confirmee")) == 1
        # Le lien reste consultable (affichage « déjà vérifié »), sans effet.
        assert client.get(f"/verifier-email?token={jeton}").status_code == 200
        assert len(_emails(db, "demande_confirmee")) == 1

    def test_r06_html_echappe_valeurs(self):
        """Toute valeur dynamique est echappee en HTML, brute en texte."""
        objet, texte, html = mail_content.changement_sensible(
            "<b>Ada</b>", "<script>alert(1)</script>"
        )
        assert objet
        assert "<script>" not in html
        assert "&lt;script&gt;" in html
        assert "<b>Ada</b>" not in html
        assert "&lt;b&gt;Ada&lt;/b&gt;" in html
        # Le variant texte reste lisible (aucune interpretation possible).
        assert "<script>alert(1)</script>" in texte


# ---------------------------------------------------------------------------
# IAM-R07 : parcours public formation ferme par defaut, liste blanche serveur
# ---------------------------------------------------------------------------
FORMULAIRE_FORMATION = {
    "kind": DEMANDE_KIND_FORMATION,
    "first_name": "Ada",
    "last_name": "Lovelace",
    "company_name": "Cabinet Formation",
    "email": "formation@example.ma",
    "phone": "",
    "motif_cle": "formation",
    "motif_detail": "",
    "consentement": "on",
    "site_web": "",
}


class TestParcoursPublicsFermes:
    def test_r07_formation_fermee_par_defaut(self, client, db: Session, monkeypatch):
        """Parcours formation ferme : 404 avant toute ecriture, option absente."""
        monkeypatch.setattr(settings, "public_formation_enabled", False, raising=False)
        reponse = client.post("/demande-acces", data=FORMULAIRE_FORMATION)
        assert reponse.status_code == 404
        assert db.execute(
            select(AccountRequest).where(AccountRequest.email == "formation@example.ma")
        ).scalar_one_or_none() is None
        page = client.get(f"/demande-acces?kind={DEMANDE_KIND_FORMATION}")
        assert page.status_code == 200
        assert DEMANDE_KIND_FORMATION not in page.text  # option non proposee

    def test_r07_formation_ouverte_si_activee(self, client, db: Session, monkeypatch):
        """L'ouverture est un choix de configuration, pas un oubli de code."""
        monkeypatch.setattr(settings, "public_formation_enabled", True, raising=False)
        reponse = client.post("/demande-acces", data=FORMULAIRE_FORMATION)
        assert reponse.status_code == 200
        demande = db.execute(
            select(AccountRequest).where(AccountRequest.email == "formation@example.ma")
        ).scalar_one()
        assert demande.kind == DEMANDE_KIND_FORMATION

    def test_r07_dossier_hors_liste_refuse(self, db: Session, ctx: dict, monkeypatch):
        """Un dossier non autorise est refuse cote serveur (aucun repli)."""
        autre = seed_module.create_company(
            db,
            "Autre Test SARL",
            year=2026,
            ice="009876543000099",
            fiscal_id="7654321",
            rc="54321",
            address="1 rue des Autres",
            city="Rabat",
        )
        db.commit()
        demande = _en_attente(db, email="hors-liste@example.ma")
        monkeypatch.setattr(
            settings, "public_signup_company_ids", str(autre.id), raising=False
        )
        with pytest.raises(AccountFlowError):
            parcours.valider_demande(
                db,
                demande,
                roles=["LECTEUR"],
                company_ids=[ctx["company"].id],
                admin_id=ctx["user"].id,
            )
        db.refresh(demande)
        assert demande.status == DEMANDE_EN_ATTENTE
        # Meme demande, dossier autorise : l'invitation est emise.
        monkeypatch.setattr(
            settings,
            "public_signup_company_ids",
            f"{autre.id},{ctx['company'].id}",
            raising=False,
        )
        jeton = parcours.valider_demande(
            db,
            demande,
            roles=["LECTEUR"],
            company_ids=[ctx["company"].id],
            admin_id=ctx["user"].id,
        )
        db.commit()
        assert jeton
        db.refresh(demande)
        assert demande.invitation_token_hash == parcours.token_hash(jeton)
