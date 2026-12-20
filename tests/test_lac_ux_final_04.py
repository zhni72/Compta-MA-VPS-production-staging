"""LAC-DEMO-FINAL-04 — harmonisation premium de l'UX (gestion des comptes et formation).

Contrôles structurants uniquement (aucune dépendance à un CDN, aucun second
design system) : hiérarchie des écrans, plis ``ws-fold``, filtres combinés
texte + état, priorité « à remettre » côté stagiaire, retour direct.
"""

from __future__ import annotations

import secrets
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import decode_token
from app.db.seed import create_user
from app.services import training as tr
from app.services.sessions import create_session
from app.web.deps import SESSION_COOKIE, csrf_token_for_jti

RACINE = Path(__file__).resolve().parents[1]


def _personne(db: Session, nom: str):
    return create_user(
        db, nom.lower() + "@ux04.example.test", secrets.token_urlsafe(24),
        full_name=nom, roles=(),
    )


@pytest.fixture()
def espace_formation(db: Session, ctx: dict, monkeypatch):
    """Espace de formation : un formateur, un stagiaire, deux devoirs."""
    monkeypatch.setattr(settings, "environment", "test")
    admin = ctx["user"]
    formateur = _personne(db, "Formateur04")
    stagiaire = _personne(db, "Stagiaire04")
    groupe = tr.create_space(db, admin.id, "Groupe premium 04", "group", trainer_id=formateur.id)
    tr.enroll(db, admin.id, groupe.id, stagiaire.id, "learner")
    remis = tr.add_task(db, formateur.id, groupe.id, "Devoir déjà remis", "Consigne A", "text")
    a_remettre = tr.add_task(db, formateur.id, groupe.id, "Devoir prioritaire", "Consigne B", "text")
    remise = tr.submit(db, stagiaire.id, groupe.id, remis.id, "Réponse du stagiaire")
    tr.review(db, formateur.id, groupe.id, remis.id, stagiaire.id, 17, "Travail solide")
    # Second stagiaire : remise déposée mais pas encore corrigée (file d'évaluation).
    candidat = _personne(db, "Stagiaire04Bis")
    tr.enroll(db, admin.id, groupe.id, candidat.id, "learner")
    tr.submit(db, candidat.id, groupe.id, a_remettre.id, "Copie en attente de correction")
    db.commit()
    return {
        "admin": admin, "formateur": formateur, "stagiaire": stagiaire,
        "candidat": candidat, "groupe": groupe, "remis": remis,
        "a_remettre": a_remettre, "remise": remise,
    }


def _client_pour(client, db: Session, user):
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE, create_session(db, user, mfa_passed=True))
    return client


def _facteur(db: Session, user) -> None:
    """Enrôle un second facteur pour l'administrateur (aucun code n'est utilisé ici)."""
    from datetime import datetime, timezone

    from app.models import UserTotp
    from app.services import totp

    db.add(UserTotp(
        user_id=user.id, secret_encrypted=totp.encrypt_secret(totp.generate_secret()),
        enabled=True, confirmed_at=datetime.now(timezone.utc).replace(tzinfo=None),
        last_counter=-1,
    ))
    db.commit()


def test_stagiaire_priorise_a_remettre(client, db: Session, espace_formation):
    espace = espace_formation
    _client_pour(client, db, espace["stagiaire"])
    page = client.get(f"/formation/{espace['groupe'].id}")
    assert page.status_code == 200, page.text
    texte = page.text
    # Priorité : le devoir à remettre est présenté avant le repli des remises.
    assert "À remettre (1)" in texte
    assert "Devoirs remis (1)" in texte
    assert texte.index("Devoir prioritaire") < texte.index("Devoirs remis (1)")
    assert f'id="task-{espace["a_remettre"].id}"' in texte
    assert f'id="task-{espace["remis"].id}"' in texte
    assert 'id="devoirs-remis"' in texte
    assert "Remettre le devoir" in texte



def test_stagiaire_sans_devoir(client, db: Session, espace_formation):
    espace = espace_formation
    autre = _personne(db, "Nouveau04")
    tr.enroll(db, espace["admin"].id, espace["groupe"].id, autre.id, "learner")
    db.commit()
    _client_pour(client, db, autre)
    page = client.get(f"/formation/{espace['groupe'].id}")
    assert page.status_code == 200, page.text
    assert "À remettre" in page.text
    assert "Devoirs remis" not in page.text


def test_formateur_devoir_en_plis_et_navigation(client, db: Session, espace_formation):
    espace = espace_formation
    _client_pour(client, db, espace["formateur"])
    page = client.get(f"/formation/{espace['groupe'].id}")
    assert page.status_code == 200, page.text
    texte = page.text
    assert '<details class="ws-fold" id="nouveau-devoir">' in texte
    assert "<summary>Nouveau devoir</summary>" in texte
    assert 'href="#nouveau-devoir"' in texte
    assert 'href="#evaluations"' in texte and 'href="#devoirs"' in texte
    assert 'data-filter="tp-result"' in texte
    assert 'class="card ws-review tp-result"' in texte
    assert "17/20" in texte


def test_admin_comptes_harmonise(client, db: Session, ctx: dict):
    _facteur(db, ctx["user"])
    create_user(db, "collegue04@ux04.example.test", secrets.token_urlsafe(24),
                full_name="Collegue04", roles=("COMPTABLE",))
    db.commit()
    _client_pour(client, db, ctx["user"])
    page = client.get("/parametres/utilisateurs")
    assert page.status_code == 200, page.text
    texte = page.text
    assert 'class="grid cols-4 ws-kpi-grid"' in texte
    assert "ws-confirm-card" in texte
    assert 'action="/parametres/confirmation"' in texte
    assert 'data-filter="iam-user"' in texte
    assert 'data-filter-state="iam-user"' in texte
    assert 'data-filter-state="' in texte and "iam-user" in texte
    assert 'class="ws-fold"' in texte
    assert 'class="ws-fiche"' in texte
    assert "Confirmation de session" in texte


def test_politique_lisible_sur_les_ecrans(client, db: Session, ctx: dict):
    """La matrice de confirmation est exposée sans jargon technique."""
    _facteur(db, ctx["user"])
    _client_pour(client, db, ctx["user"])
    texte = client.get("/parametres/utilisateurs").text
    assert "mot de passe" in texte.lower()
    assert "code TOTP" in texte or "TOTP" in texte
    assert "5 minutes" in texte or "5 min" in texte


def test_actifs_sans_dependance_externe():
    css = (RACINE / "app/web/static/css/workspace04.css").read_text(encoding="utf-8")
    js = (RACINE / "app/web/static/js/workspace04.js").read_text(encoding="utf-8")
    for selecteur in (".ws-fold", ".ws-filter-row", ".ws-confirm-card",
                      ".ws-confirm-active", ".ws-fiche"):
        assert selecteur in css, selecteur
    assert "data-filter-state" in js
    assert "details" in js
    assert "http://" not in css and "https://" not in css
    assert "http://" not in js and "https://" not in js
