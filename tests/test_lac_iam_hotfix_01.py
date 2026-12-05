"""Hotfix LAC-IAM-HOTFIX-01 — restitution des codes de récupération MFA.

Défaut constaté en recette réelle (LAC-DEMO-08) : l'écran `mfa_codes.html`
affichait « Notez ces 1 codes » suivi du code de rôle `ADMIN` au lieu des dix
codes de secours générés.

Cause racine : `app/web/templates/base.html` ligne 24 posait, **au niveau racine
du gabarit** (hors de tout `{% block %}`), un `{% set codes = user.role_codes %}`
qui écrase dans le contexte Jinja la variable `codes` fournie par `render()`.
Les blocs enfants (`{% block content %}`) résolvent alors `codes` vers la liste
des codes de rôle.

Les tests ci-dessous vérifient le rendu **HTML réel** (et non le contexte
Python), l'absence de substitution par les rôles, la présence d'un mécanisme de
renouvellement sécurisé et les contrôles de sécurité associés.
Ne rejoue pas les audits historiques non impactés.

**Mise à jour LAC-IAM-02 §S02** : les codes de secours ne sont plus générés ni
affichés à l'enrôlement — ils sont **strictement optionnels** et créés à la
demande (mot de passe + TOTP) depuis la page Sécurité. Le contrat de rendu de ce
hotfix est donc exercé sur l'écran d'**émission à la demande**
(`/mfa/codes/renouveler`), qui réutilise `mfa_codes.html` : la garantie testée
(10 codes distincts réellement rendus, jamais substitués par les codes de rôle,
empreintes seules en base) reste identique.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db import seed as seed_module
from app.models import AuditLog, RecoveryCode, User, UserTotp
from app.services import totp as totp_service

pytestmark = pytest.mark.usefixtures("ctx")

UTC = timezone.utc
MOT_DE_PASSE = "MotDePasse123"
TEMPLATES = Path("app/web/templates")

# Cellules de l'écran `mfa_codes.html` (un code de secours par ligne).
_CELLULE_CODE = re.compile(r'<td class="code">([^<]+)</td>')


def _naif(moment: datetime) -> datetime:
    return moment.replace(tzinfo=None)


def _connecter(client, email: str = "admin@test.ma", password: str = MOT_DE_PASSE):
    reponse = client.post(
        "/connexion", data={"email": email, "password": password, "next": "/"},
        follow_redirects=False,
    )
    assert reponse.status_code == 303, reponse.text
    return reponse


def _code_courant(secret: bytes) -> str:
    return totp_service.code_at(secret, totp_service.current_counter())


def _codes_affiches(html: str) -> list[str]:
    """Codes réellement rendus dans le HTML (jamais le contexte Python)."""
    return [c.strip() for c in _CELLULE_CODE.findall(html)]


def _empreintes(db: Session, user_id: int, *, usage: bool = False) -> set[str]:
    requete = select(RecoveryCode).where(RecoveryCode.user_id == user_id)
    if usage:
        requete = requete.where(RecoveryCode.used_at.is_(None))
    return {ligne.code_hash for ligne in db.execute(requete).scalars()}


def _enroler(
    client, db: Session, user: User, *, generer_codes: bool = True
) -> tuple[bytes, list[str], str]:
    """Parcourt l'enrôlement web réel puis, au besoin, l'émission opt-in.

    LAC-IAM-02 §S02 : `POST /mfa/enroler/confirmer` n'affiche plus aucun code
    (comportement volontairement modifié) et **tourne la session** (S01). Les
    codes de secours sont donc demandés explicitement à
    `/mfa/codes/renouveler`, qui exige mot de passe + TOTP non rejoué.

    Retourne `(secret, codes, HTML)` ; `codes` est vide si `generer_codes=False`.
    """
    _connecter(client)
    assert client.get("/mfa/enroler").status_code == 200
    enrolement = db.get(UserTotp, user.id)
    assert enrolement is not None and not enrolement.enabled
    secret = totp_service.decrypt_secret(enrolement.secret_encrypted)
    reponse = client.post(
        "/mfa/enroler/confirmer", data={"code": _code_courant(secret)},
        follow_redirects=False,
    )
    # S01 : redirection vers l'accueil (plus de retour 200 sur la page d'état),
    # la session de transition étant remplacée par une session validée MFA.
    assert reponse.status_code == 303, reponse.text
    db.expire_all()
    # S02 : aucun code de secours créé automatiquement à l'enrôlement.
    assert _empreintes(db, user.id) == set()
    if not generer_codes:
        return secret, [], ""
    _autoriser_nouveau_pas(db, user)
    emission = _renouveler(
        client, {"password": MOT_DE_PASSE, "code": _code_courant(secret)}
    )
    assert emission.status_code == 200, emission.text
    return secret, _codes_affiches(emission.text), emission.text


def _autoriser_nouveau_pas(db: Session, user: User) -> None:
    """Simule un pas de temps écoulé (l'enrôlement a consommé le pas courant).

    `last_counter` est un compteur anti-rejeu : sans cela, le renouvellement
    immédiat dans la même fenêtre de 30 s serait refusé comme rejeu — un
    comportement voulu (RFC 6238 §5.2), neutralisé ici pour rendre le test
    déterministe.
    """
    enrolement = db.get(UserTotp, user.id)
    enrolement.last_counter = totp_service.current_counter() - 2
    db.commit()
    db.expire_all()


def _renouveler(client, data: dict, **kwargs):
    return client.post("/mfa/codes/renouveler", data=data,
                       follow_redirects=False, **kwargs)



# ---------------------------------------------------------------------------
# 1-6. Rendu des codes de secours (défaut LAC-DEMO-08)
# ---------------------------------------------------------------------------
class TestRenduCodesSecours:
    def test_enrolement_n_affiche_et_ne_cree_aucun_code(self, client, db: Session,
                                                        ctx: dict):
        """LAC-IAM-02 §S02 : l'enrôlement ne produit plus de codes de secours."""
        _, codes, _ = _enroler(client, db, ctx["user"], generer_codes=False)
        assert codes == []
        assert _empreintes(db, ctx["user"].id) == set()
        page = client.get("/mfa/codes")
        assert page.status_code == 200
        assert _codes_affiches(page.text) == []
        assert "Générer les codes" in page.text

    def test_generation_sur_demande_affiche_dix_codes_distincts(self, client, db: Session,
                                                               ctx: dict):
        _, codes, html = _enroler(client, db, ctx["user"])
        assert len(codes) == 10, html[-2000:]
        assert len(set(codes)) == 10
        assert "Notez ces 10 codes" in html

    def test_codes_affiches_correspondent_aux_empreintes(self, client, db: Session,
                                                         ctx: dict):
        _, codes, _ = _enroler(client, db, ctx["user"])
        attendues = {totp_service.hash_recovery_code(c) for c in codes}
        assert attendues == _empreintes(db, ctx["user"].id)

    def test_aucune_substitution_par_les_codes_de_roles(self, client, db: Session,
                                                        ctx: dict):
        _, codes, _ = _enroler(client, db, ctx["user"])
        roles = ctx["user"].role_codes
        assert roles  # ADMIN + EXPERT_COMPTABLE
        for code in codes:
            assert code not in roles
        assert "ADMIN" not in codes
        assert not (set(codes) & roles)

    def test_role_admin_conserve_dans_la_navigation(self, client, db: Session, ctx: dict):
        _, _, html = _enroler(client, db, ctx["user"])
        # La navigation (base.html) doit continuer d'afficher l'utilisateur et
        # son rôle : aucune régression du contexte RBAC.
        assert ctx["user"].full_name in html
        assert "Administrateur" in html or "Expert-comptable" in html
        assert "Déconnexion" in html

    def test_affichage_unique_pas_de_restitution(self, client, db: Session, ctx: dict):
        _, codes, _ = _enroler(client, db, ctx["user"])
        statut = client.get("/mfa/codes")
        assert statut.status_code == 200
        for code in codes:
            assert code not in statut.text
        assert "10" in statut.text  # compteur de codes restants
        # Nouvelle confirmation : refusée (second facteur déjà actif), aucun code
        # réaffiché et la session reste valide (pas de retour à l'enrôlement).
        reponse = client.post("/mfa/enroler/confirmer", data={"code": "000000"},
                              follow_redirects=False)
        assert reponse.status_code == 303
        for code in codes:
            assert code not in reponse.text
        # Seules les empreintes sont stockées, jamais les codes en clair.
        assert all(len(e) == 64 for e in _empreintes(db, ctx["user"].id))
        assert not (set(codes) & _empreintes(db, ctx["user"].id))

    def test_base_ne_masque_plus_le_contexte(self, ctx: dict):
        """Le gabarit de base ne doit plus écraser une variable de contexte."""
        from app.web.deps import templates

        gabarit = templates.env.from_string(
            "{% extends 'base.html' %}{% block content %}"
            "{% for c in codes %}[{{ c }}]{% endfor %}{% endblock %}"
        )
        html = gabarit.render(user=ctx["user"], company=None,
                              codes=["ALPHA-PREUVE", "BETA-PREUVE"])
        assert "[ALPHA-PREUVE][BETA-PREUVE]" in html

    def test_templates_sans_collision_de_nom(self):
        """Aucun `{% set codes %}` racine ne doit subsister dans base.html."""
        source = (TEMPLATES / "base.html").read_text(encoding="utf-8")
        assert not re.search(r"\{%\s*set\s+codes\s*=", source)


# ---------------------------------------------------------------------------
# 7-14. Renouvellement sécurisé des codes de secours
# ---------------------------------------------------------------------------
class TestRenouvellementCodesSecours:
    def test_renouvellement_affiche_dix_nouveaux_codes(self, client, db: Session, ctx: dict):
        secret, anciens, _ = _enroler(client, db, ctx["user"])
        _autoriser_nouveau_pas(db, ctx["user"])
        reponse = _renouveler(client, {"password": MOT_DE_PASSE,
                                       "code": _code_courant(secret)})
        assert reponse.status_code == 200, reponse.text
        nouveaux = _codes_affiches(reponse.text)
        assert len(nouveaux) == 10
        assert len(set(nouveaux)) == 10
        assert not (set(nouveaux) & set(anciens))
        # Seules des empreintes SHA-256 (64 hex) sont stockées.
        assert {totp_service.hash_recovery_code(c) for c in nouveaux} == \
            _empreintes(db, ctx["user"].id)
        assert "no-store" in reponse.headers.get("cache-control", "")

    def test_anciens_codes_invalides_apres_renouvellement(self, client, db: Session,
                                                          ctx: dict):
        secret, anciens, _ = _enroler(client, db, ctx["user"])
        _autoriser_nouveau_pas(db, ctx["user"])
        reponse = _renouveler(client, {"password": MOT_DE_PASSE,
                                       "code": _code_courant(secret)})
        assert reponse.status_code == 200
        restantes = _empreintes(db, ctx["user"].id)
        assert len(restantes) == 10
        for ancien in anciens:
            assert totp_service.hash_recovery_code(ancien) not in restantes
        toutes = db.execute(
            select(RecoveryCode).where(RecoveryCode.user_id == ctx["user"].id)
        ).scalars().all()
        assert len(toutes) == 10  # aucune trace résiduelle utilisable

    def test_nouveaux_codes_usage_unique(self, client, db: Session, ctx: dict):
        secret, _, _ = _enroler(client, db, ctx["user"])
        _autoriser_nouveau_pas(db, ctx["user"])
        reponse = _renouveler(client, {"password": MOT_DE_PASSE,
                                       "code": _code_courant(secret)})
        assert reponse.status_code == 200, reponse.text[-1500:]
        nouveaux = _codes_affiches(reponse.text)
        assert len(nouveaux) == 10, reponse.text[-1500:]
        cible = nouveaux[0]

        def _tentative(c):
            client.cookies.clear()
            client.post("/connexion", data={"email": "admin@test.ma",
                                            "password": MOT_DE_PASSE, "next": "/"},
                        follow_redirects=False)
            return client.post("/mfa/recuperation", data={"code": c, "next": "/"},
                               follow_redirects=False)

        assert _tentative(cible).status_code == 303  # accepté une fois
        second = _tentative(cible)                    # rejoué : refusé
        assert second.status_code == 200
        assert "invalide" in second.text.lower()

    def test_renouvellement_trace_en_audit_sans_secret(self, client, db: Session,
                                                       ctx: dict):
        def _rotations() -> list[AuditLog]:
            return list(db.execute(
                select(AuditLog)
                .where(AuditLog.action == "MFA_RECOVERY_CODES_ROTATED")
                .order_by(AuditLog.id)
            ).scalars())

        secret, _, _ = _enroler(client, db, ctx["user"])
        # L'émission opt-in du helper a déjà produit une rotation : on mesure le
        # delta pour rester insensible au nombre d'émissions précédentes.
        avant = len(_rotations())
        _autoriser_nouveau_pas(db, ctx["user"])
        reponse = _renouveler(client, {"password": MOT_DE_PASSE,
                                       "code": _code_courant(secret)})
        nouveaux = _codes_affiches(reponse.text)
        db.expire_all()
        evenements = _rotations()
        assert len(evenements) == avant + 1
        trace = f"{evenements[-1].payload_json}{evenements[-1].action}"
        for code in nouveaux:
            assert code not in trace
            assert totp_service.hash_recovery_code(code) not in trace


    def test_refus_sans_session(self, client):
        reponse = client.request(
            "POST", "/mfa/codes/renouveler",
            data={"password": MOT_DE_PASSE, "code": "123456"},
            follow_redirects=False,
        )
        assert reponse.status_code == 303
        assert "/connexion" in reponse.headers["location"]

    def test_refus_sans_csrf(self, client, db: Session, ctx: dict):
        secret, anciens, _ = _enroler(client, db, ctx["user"])
        _autoriser_nouveau_pas(db, ctx["user"])
        # Requête brute : le jeton anti-CSRF n'est pas injecté comme le fait le
        # client de test pour les appels de haut niveau.
        reponse = client.request(
            "POST", "/mfa/codes/renouveler",
            data={"password": MOT_DE_PASSE, "code": _code_courant(secret)},
            follow_redirects=False,
        )
        assert reponse.status_code == 403
        assert {totp_service.hash_recovery_code(c) for c in anciens} == \
            _empreintes(db, ctx["user"].id)

    def test_refus_mot_de_passe_invalide(self, client, db: Session, ctx: dict):
        secret, anciens, _ = _enroler(client, db, ctx["user"])
        _autoriser_nouveau_pas(db, ctx["user"])
        reponse = _renouveler(client, {"password": "MauvaisMotDePasse1",
                                       "code": _code_courant(secret)})
        assert reponse.status_code == 303
        assert {totp_service.hash_recovery_code(c) for c in anciens} == \
            _empreintes(db, ctx["user"].id)

    def test_refus_code_totp_invalide(self, client, db: Session, ctx: dict):
        _, anciens, _ = _enroler(client, db, ctx["user"])
        _autoriser_nouveau_pas(db, ctx["user"])
        reponse = _renouveler(client, {"password": MOT_DE_PASSE, "code": "000000"})
        assert reponse.status_code == 303
        assert {totp_service.hash_recovery_code(c) for c in anciens} == \
            _empreintes(db, ctx["user"].id)

    def test_refus_si_non_enrole(self, client, db: Session, ctx: dict):
        _connecter(client)
        reponse = _renouveler(client, {"password": MOT_DE_PASSE, "code": "123456"})
        assert reponse.status_code == 303
        assert "/mfa/enroler" in reponse.headers["location"]
        assert _empreintes(db, ctx["user"].id) == set()

    def test_page_codes_ne_divulgue_aucun_code(self, client, db: Session, ctx: dict):
        _, codes, _ = _enroler(client, db, ctx["user"])
        page = client.get("/mfa/codes")
        assert page.status_code == 200
        assert "no-store" in page.headers.get("cache-control", "")
        for code in codes:
            assert code not in page.text
        assert "Renouveler les codes" in page.text
        assert "csrf_token" in page.text

    def test_secret_totp_preserve_par_le_renouvellement(self, client, db: Session,
                                                        ctx: dict):
        secret, _, _ = _enroler(client, db, ctx["user"])
        empreinte_secret = db.get(UserTotp, ctx["user"].id).secret_encrypted
        _autoriser_nouveau_pas(db, ctx["user"])
        _renouveler(client, {"password": MOT_DE_PASSE, "code": _code_courant(secret)})
        db.expire_all()
        enrolement = db.get(UserTotp, ctx["user"].id)
        assert enrolement.secret_encrypted == empreinte_secret
        assert enrolement.enabled is True
        assert totp_service.decrypt_secret(enrolement.secret_encrypted) == secret

    def test_aucun_code_dans_les_journaux(self, client, db: Session, ctx: dict,
                                          caplog):
        caplog.set_level(logging.DEBUG)
        secret, anciens, _ = _enroler(client, db, ctx["user"])
        _autoriser_nouveau_pas(db, ctx["user"])
        reponse = _renouveler(client, {"password": MOT_DE_PASSE,
                                       "code": _code_courant(secret)})
        nouveaux = _codes_affiches(reponse.text)
        statut = client.get("/mfa/codes").text  # page d'état : aucun code
        for code in (*anciens, *nouveaux, secret.hex(), _code_courant(secret)):
            assert code not in caplog.text
            assert code not in statut




# ---------------------------------------------------------------------------
# 15-18. Non-régression IAM / RBAC / MFA historique
# ---------------------------------------------------------------------------
class TestNonRegressionIam:
    def test_mfa_obligatoire_conservee_pour_privilegies(self, client, db: Session,
                                                        ctx: dict, monkeypatch):
        from app.core.config import settings as reglages

        monkeypatch.setattr(reglages, "mfa_required_privileged", True, raising=False)
        _connecter(client)
        reponse = client.get("/", follow_redirects=False)
        assert reponse.status_code == 303
        assert "/mfa/enroler" in reponse.headers["location"]

    def test_role_affiche_pour_un_compte_ordinaire(self, client, db: Session, ctx: dict):
        seed_module.create_user(
            db, "comptable@test.ma", MOT_DE_PASSE, full_name="Comptable Test",
            roles=("COMPTABLE",), company=ctx["company"],
        )
        db.commit()
        _connecter(client, email="comptable@test.ma")
        page = client.get("/")
        assert page.status_code == 200
        # base.html continue d'afficher le nom et le libellé de rôle (renommage
        # `codes` -> `codes_roles` sans effet de bord).
        assert "Comptable Test" in page.text
        assert "Comptable" in page.text

    def test_rbac_lecteur_toujours_refuse_en_ecriture(self, client, db: Session,
                                                      ctx: dict):
        seed_module.create_user(
            db, "lecteur@test.ma", MOT_DE_PASSE, full_name="Lecteur Test",
            roles=("LECTEUR",), company=ctx["company"],
        )
        db.commit()
        _connecter(client, email="lecteur@test.ma")
        reponse = client.post("/tiers/nouveau",
                              data={"kind": "client", "name": "Client Interdit"},
                              follow_redirects=False)
        assert reponse.status_code == 403

    def test_recuperation_code_secours_toujours_fonctionnelle(self, client, db: Session,
                                                              ctx: dict):
        _, codes, _ = _enroler(client, db, ctx["user"])
        client.cookies.clear()
        _connecter(client)
        reponse = client.post("/mfa/recuperation",
                              data={"code": codes[0], "next": "/"},
                              follow_redirects=False)
        assert reponse.status_code == 303
        assert reponse.headers["location"].startswith("/")
        assert "compta_session" in reponse.cookies
