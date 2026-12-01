"""Recette LAC-DEMO-06 — exposition publique sécurisée de DEMO (lot unique).

Cible uniquement les protections nouvelles ou modifiées du lot :
authentification (rate-limit, messages, politique), sessions (cookies,
révocation, CSRF Origin), RBAC/IDOR dossiers, documents PDF, endpoints
techniques, reset non exposé, garde-fou e-facturation DEMO, en-têtes.

Ne rejoue pas les suites LAC-DEMO-04 inchangées (626/626 SQLite, 632/632 PG).
"""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from app.core import rate_limit as rl
from app.core import security as sec
from app.core.config import settings
from app.db import seed as seed_module
from app.services import e_invoice
from app.services.invoicing import create_invoice, validate_invoice
from app.services.parties import create_third_party
from app.web.deps import SESSION_COOKIE, docs_enabled

pytestmark = pytest.mark.usefixtures("ctx")


def _connecter_web(client, email="admin@test.ma", password="MotDePasse123"):
    return client.post(
        "/connexion",
        data={"email": email, "password": password, "next": "/"},
        follow_redirects=False,
    )


def _jeton_api(client, email="admin@test.ma", password="MotDePasse123"):
    reponse = client.post(
        "/api/auth/token", data={"username": email, "password": password}
    )
    assert reponse.status_code == 200, reponse.text
    return reponse.json()["access_token"]


# --- Visiteur non authentifié -------------------------------------------------
class TestVisiteurNonAuthentifie:
    def test_web_racine_redirige_connexion(self, client):
        reponse = client.get("/", follow_redirects=False)
        assert reponse.status_code == 303
        assert "/connexion" in reponse.headers.get("location", "")

    def test_api_sans_jeton_401(self, client):
        reponse = client.get("/api/companies")
        assert reponse.status_code == 401

    def test_pdf_web_sans_session_redirige(self, client):
        reponse = client.get("/etats/bilan/pdf?year=2026", follow_redirects=False)
        assert reponse.status_code == 303

    def test_pdf_api_sans_jeton_401(self, client):
        reponse = client.get("/api/reports/bilan/pdf?year=2026")
        assert reponse.status_code in (401, 404)


# --- Authentification légitime + cookies --------------------------------------
class TestAuthentificationLegitime:
    def test_connexion_web_ok_et_cookie_sur(self, client):
        reponse = _connecter_web(client)
        assert reponse.status_code == 303, reponse.text
        cookies = reponse.headers.get_list("set-cookie")
        assert any(SESSION_COOKIE in c for c in cookies)
        session = next(c for c in cookies if SESSION_COOKIE in c)
        assert "HttpOnly" in session
        assert "SameSite" in session
        # Secure actif uniquement hors debug (False en test par défaut).
        assert ("Secure" in session) == (not settings.debug)

    def test_connexion_web_message_non_discriminant(self, client):
        reponse = _connecter_web(client, password="MauvaisMotDePasse999")
        assert reponse.status_code == 200
        assert "incorrect" in reponse.text.lower()

    def test_token_api_ok_avec_jti(self, client, ctx):
        jeton = _jeton_api(client)
        payload = sec.decode_token(jeton)
        # `sub` doit designer l'administrateur reellement authentifie : la
        # valeur est comparee a l'utilisateur cree par la fixture et non a
        # l'identifiant litteral 1 (celui-ci n'est vrai que sur une base
        # SQLite vierge, pas sur PostgreSQL dont les sequences sont avancees).
        assert payload.get("sub") == str(ctx["user"].id)
        assert payload.get("jti")

    def test_token_api_message_non_discriminant(self, client):
        reponse = client.post(
            "/api/auth/token",
            data={"username": "admin@test.ma", "password": "Mauvais999"},
        )
        assert reponse.status_code == 401
        assert reponse.json()["detail"] == "Identifiants invalides"


# --- Limitation des tentatives -------------------------------------------------
class TestLimitationTentatives:
    def test_compte_bloque_apres_5_echecs_web(self, client):
        for _ in range(5):
            reponse = _connecter_web(client, email="victime@test.ma", password="xxx")
            assert reponse.status_code == 200
        reponse = _connecter_web(client, email="victime@test.ma", password="xxx")
        assert reponse.status_code == 429
        assert reponse.headers.get("retry-after")

    def test_compte_bloque_apres_5_echecs_api(self, client):
        for _ in range(5):
            reponse = client.post(
                "/api/auth/token",
                data={"username": "cible@test.ma", "password": "xxx"},
            )
            assert reponse.status_code == 401
        reponse = client.post(
            "/api/auth/token",
            data={"username": "cible@test.ma", "password": "xxx"},
        )
        assert reponse.status_code == 429
        assert reponse.headers.get("retry-after")

    def test_succes_rearme_le_compteur(self, client):
        for _ in range(4):
            _connecter_web(client, password="MauvaisMotDePasse999")
        assert _connecter_web(client).status_code == 303
        # Après succès, 4 nouveaux échecs ne bloquent pas (compteur réarmé).
        for _ in range(4):
            assert _connecter_web(client, password="MauvaisMotDePasse999").status_code == 200
        assert _connecter_web(client).status_code == 303

    def test_ip_bloquee_apres_20_tentatives(self, client):
        for i in range(20):
            reponse = client.post(
                "/api/auth/token",
                data={"username": f"balayage{i}@test.ma", "password": "xxx"},
            )
            assert reponse.status_code == 401
        reponse = client.post(
            "/api/auth/token",
            data={"username": "balayage-final@test.ma", "password": "xxx"},
        )
        assert reponse.status_code == 429

    def test_get_client_ip_ignore_xff_direct(self):
        class Req:
            client = type("C", (), {"host": "203.0.113.7"})()
            headers = {"x-forwarded-for": "1.2.3.4"}

        assert rl.get_client_ip(Req()) == "203.0.113.7"

    def test_get_client_ip_trust_loopback(self):
        class Req:
            client = type("C", (), {"host": "127.0.0.1"})()
            headers = {"x-forwarded-for": "198.51.100.9, 127.0.0.1"}

        assert rl.get_client_ip(Req()) == "198.51.100.9"


# --- Sessions : révocation, CSRF, en-têtes ------------------------------------
class TestSessions:
    def test_deconnexion_revoque_le_jeton(self, client):
        assert _connecter_web(client).status_code == 303
        jeton = client.cookies.get(SESSION_COOKIE)
        assert jeton
        assert client.get("/").status_code == 200
        reponse = client.post("/deconnexion", follow_redirects=False)
        assert reponse.status_code == 303
        # Rejeu du jeton révoqué : refus (redirection connexion).
        client.cookies.clear()
        reponse = client.get("/", headers={"Cookie": f"{SESSION_COOKIE}={jeton}"},
                               follow_redirects=False)
        assert reponse.status_code == 303
        assert "/connexion" in reponse.headers.get("location", "")

    def test_jeton_api_revoque_refuse(self, client, db):
        from app.services.sessions import revoke_session

        jeton = _jeton_api(client)
        jti = sec.decode_token(jeton)["jti"]
        assert revoke_session(db, jti, "test") is True
        reponse = client.get("/api/companies",
                             headers={"Authorization": f"Bearer {jeton}"})
        assert reponse.status_code == 401

    def test_csrf_origine_etrangere_refusee(self, client):
        _connecter_web(client)
        reponse = client.post(
            "/tiers/nouveau",
            data={"code": "X", "name": "Y", "kind": "client"},
            headers={"Origin": "https://evil.example"},
            follow_redirects=False,
        )
        assert reponse.status_code == 403
        assert "Origine" in reponse.text

    def test_csrf_origine_legitime_acceptee(self, client):
        _connecter_web(client)
        # Origin égal à l'hôte de test : le garde CSRF laisse passer (le
        # traitement métier peut ensuite répondre 303/200/400, mais pas 403 CSRF).
        reponse = client.post(
            "/tiers/nouveau",
            data={"code": "CLT-OK-01", "name": "Client OK", "kind": "client"},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert "Origine de la requête refusée" not in reponse.text

    def test_entetes_securite_presents(self, client):
        reponse = client.get("/connexion")
        assert reponse.headers.get("x-content-type-options") == "nosniff"
        assert reponse.headers.get("x-frame-options") == "DENY"
        assert "default-src 'self'" in reponse.headers.get("content-security-policy", "")


# --- RBAC / isolation dossiers --------------------------------------------------
class TestAutorisations:
    def _lecteur(self, db: Session, ctx: dict):
        user = seed_module.create_user(
            db, "lecteur@test.ma", "LectureFort12!", full_name="Lecteur",
            roles=("LECTEUR",), company=ctx["company"],
        )
        db.commit()
        return user

    def test_lecteur_ecriture_web_refusee(self, client, db: Session, ctx: dict):
        self._lecteur(db, ctx)
        assert _connecter_web(client, email="lecteur@test.ma",
                              password="LectureFort12!").status_code == 303
        reponse = client.post(
            "/tiers/nouveau",
            data={"code": "CLT-NO", "name": "Non", "kind": "client"},
            follow_redirects=False,
        )
        assert reponse.status_code == 403

    def test_lecteur_ecriture_api_refusee(self, client, db: Session, ctx: dict):
        self._lecteur(db, ctx)
        jeton = _jeton_api(client, email="lecteur@test.ma", password="LectureFort12!")
        reponse = client.post(
            "/api/parties",
            json={"code": "CLT-NO", "name": "Non", "kind": "client"},
            headers={"Authorization": f"Bearer {jeton}"},
        )
        assert reponse.status_code == 403

    def test_isolation_dossiers_api(self, client, db: Session, ctx: dict):
        autre = seed_module.create_company(db, "Autre Dossier SARL", year=2026)
        limite = seed_module.create_user(
            db, "limite@test.ma", "LimiteFort12!", full_name="Limité",
            roles=("COMPTABLE",), company=ctx["company"],
        )
        db.commit()
        jeton = _jeton_api(client, email="limite@test.ma", password="LimiteFort12!")
        # Dossier affecté : OK.
        reponse = client.get("/api/companies",
                             headers={"Authorization": f"Bearer {jeton}",
                                      "X-Company-Id": str(ctx["company"].id)})
        assert reponse.status_code == 200
        # Dossier non affecté : 403 (IDOR refusé), direct et via header.
        reponse = client.get(f"/api/companies/{autre.id}",
                             headers={"Authorization": f"Bearer {jeton}"})
        assert reponse.status_code == 403
        reponse = client.get("/api/invoices",
                             headers={"Authorization": f"Bearer {jeton}",
                                      "X-Company-Id": str(autre.id)})
        assert reponse.status_code == 403
        # Superadmin : accès libre (non régression).
        admin = _jeton_api(client)
        reponse = client.get("/api/invoices",
                             headers={"Authorization": f"Bearer {admin}",
                                      "X-Company-Id": str(autre.id)})
        assert reponse.status_code == 200


# --- Endpoints techniques -------------------------------------------------------
class TestEndpointsTechniques:
    def test_docs_accessibles_en_test(self, client):
        assert docs_enabled() is True
        assert client.get("/docs").status_code == 200

    def test_docs_404_en_production(self, client, monkeypatch):
        monkeypatch.setattr(settings, "environment", "production", raising=False)
        try:
            assert docs_enabled() is False
            assert client.get("/docs").status_code == 404
            assert client.get("/openapi.json").status_code == 404
        finally:
            monkeypatch.setattr(settings, "environment", "test", raising=False)

    def test_docs_404_en_demo(self, client, monkeypatch):
        monkeypatch.setenv("LACOMPTA_ENV", "demo")
        monkeypatch.setenv("DEMO_INSTANCE_ID", "lacompta-demo")
        assert settings.is_demo is True
        assert docs_enabled() is False
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404

    def test_api_info_reduite_en_exposition(self, client, monkeypatch):
        assert "documentation_api" in client.get("/api").json()
        monkeypatch.setattr(settings, "environment", "production", raising=False)
        try:
            corps = client.get("/api").json()
            assert "documentation_api" not in corps
            assert "base_de_donnees" not in corps
        finally:
            monkeypatch.setattr(settings, "environment", "test", raising=False)

    def test_health_minimal_public(self, client):
        reponse = client.get("/health")
        assert reponse.status_code == 200
        assert reponse.json()["status"] == "ok"

    def test_reset_non_expose_en_http(self):
        from app.main import app

        chemins = sorted({r.path for r in app.routes if hasattr(r, "path")})
        assert not [p for p in chemins if "reset" in p.lower()], chemins
        assert not [p for p in chemins if "metrics" in p.lower()], chemins


# --- DEMO : e-facturation jamais réelle ------------------------------------------
class TestGardeFouDemo:
    def _facture(self, db: Session, ctx: dict):
        tiers = create_third_party(
            db, company=ctx["company"], kind="client", code="CLT-EI-01",
            name="Client EI SARL", ice="001987654000099", fiscal_id="2099999",
            rc="99999", address="1 rue EI", city="Rabat",
        )
        facture = create_invoice(
            db, company=ctx["company"], invoice_type="vente", partner=tiers,
            invoice_date=date(2026, 2, 10),
            lines=[{"designation": "Prestation", "quantity": 1,
                    "unit_price": Decimal("1000"), "vat_rate": Decimal("20"),
                    "account_number": "7121"}],
        )
        return validate_invoice(db, facture, user_id=ctx["user"].id)

    def test_demo_force_simulation_memes_avec_endpoint(self, db: Session, ctx: dict,
                                                      monkeypatch):
        facture = self._facture(db, ctx)
        objet = e_invoice.generer_document(db, ctx["company"], facture,
                                           user_id=ctx["user"].id)
        monkeypatch.setenv("LACOMPTA_ENV", "demo")
        monkeypatch.setenv("DEMO_INSTANCE_ID", "lacompta-demo")
        assert settings.is_demo is True
        # Endpoint fermé + dry_run=False explicite : sans garde-fou, lèverait
        # EInvoiceError (connexion refusée). Avec garde-fou : simulation.
        envoye = e_invoice.envoyer(db, objet, endpoint="http://127.0.0.1:9/x",
                                   dry_run=False, user_id=ctx["user"].id)
        assert "simulation=True" in (envoye.accuse or "")


# --- Politique mot de passe NIST (LAC-IAM-01, remplace le contrat 8/12) --------
class TestPolitiqueMotDePasse:
    def test_api_phrase_passe_15_ok(self, client, auth_headers):
        reponse = client.post(
            "/api/auth/users",
            json={"email": "n1@test.ma", "password": "phrase correcte batterie agrafe",
                  "full_name": "N1", "roles": ["LECTEUR"]},
            headers=auth_headers,
        )
        assert reponse.status_code == 201, reponse.text

    def test_api_mot_court_rejete_422(self, client, auth_headers):
        reponse = client.post(
            "/api/auth/users",
            json={"email": "n2@test.ma", "password": "Huit1234",
                  "full_name": "N2", "roles": ["LECTEUR"]},
            headers=auth_headers,
        )
        assert reponse.status_code == 422

    def test_api_mot_contenant_identifiant_rejete_400(self, client, auth_headers):
        reponse = client.post(
            "/api/auth/users",
            json={"email": "utilisateur.demande@test.ma",
                  "password": "utilisateur.demande-phrase-longue",
                  "full_name": "N3", "roles": ["LECTEUR"]},
            headers=auth_headers,
        )
        assert reponse.status_code == 400

    def test_api_defaut_historique_rejete(self, client, auth_headers):
        reponse = client.post(
            "/api/auth/users",
            json={"email": "n4@test.ma", "password": "Admin@2026",
                  "full_name": "N4", "roles": ["LECTEUR"]},
            headers=auth_headers,
        )
        assert reponse.status_code in (400, 422)

    def test_hash_existant_court_reste_verifiable(self, client):
        # Compatibilité : les comptes créés avant le lot (13 caractères) se
        # connectent toujours ; la politique ne frappe que les nouveaux secrets.
        reponse = client.post(
            "/connexion",
            data={"email": "admin@test.ma", "password": "MotDePasse123",
                  "next": "/"},
            follow_redirects=False,
        )
        assert reponse.status_code == 303, reponse.text
