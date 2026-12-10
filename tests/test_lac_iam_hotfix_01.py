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

**Historique LAC-IAM-02 §S02** : les codes de secours ne sont plus générés ni
affichés à l'enrôlement — ils sont **strictement optionnels** et créés à la
demande (mot de passe + TOTP) depuis la page Sécurité. Le contrat de rendu de ce
hotfix est donc exercé sur l'écran d'**émission à la demande**
(`/mfa/codes/renouveler`), qui réutilise `mfa_codes.html` : la garantie testée
(10 codes distincts réellement rendus, jamais substitués par les codes de rôle,
empreintes seules en base) reste identique.

LAC-IAM-UX-FINAL-02 : émission et utilisation retirées. Les tests de cette
fonctionnalité abandonnée sont remplacés par les refus Web/API et le
ré-enrôlement administré dans test_lac_iam_ux_final_02.py.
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
    client, db: Session, user: User, *, generer_codes: bool = False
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
    assert not generer_codes
    return secret, [], ""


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
        assert page.status_code == 404




    def test_role_admin_conserve_dans_la_navigation(self, client, db: Session, ctx: dict):
        _enroler(client, db, ctx["user"], generer_codes=False)
        html = client.get("/").text
        # La navigation (base.html) doit continuer d'afficher l'utilisateur et
        # son rôle : aucune régression du contexte RBAC.
        assert ctx["user"].full_name in html
        assert "Administrateur" in html or "Expert-comptable" in html
        assert "Déconnexion" in html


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
