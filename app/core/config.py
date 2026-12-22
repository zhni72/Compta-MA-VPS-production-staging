"""Configuration centrale de l'application.

Le choix de la base se fait UNIQUEMENT par la variable d'environnement
`DATABASE_URL` :
  - Phase 1 (mono-utilisateur) : sqlite:///./compta_ma.db
  - Phase 2/3 (multi-utilisateurs sur serveur) :
        postgresql+psycopg://user:pass@host:5432/compta_ma

Aucun code metier ne doit dependre du SGBD choisi.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[2]

# Valeur d'exemple de `SECRET_KEY` (documentation / developpement). Elle est
# explicitement INTERDITE en production (cf. PG6E1) : un secret reel doit etre
# genere hors du depot.
PLACEHOLDER_SECRET_KEY = "__REQUIRED_SECRET_KEY__"
# Longueur minimale exigee pour `SECRET_KEY` en production (signature HS256).
MIN_SECRET_KEY_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Environnement d'execution ---
    # Pilote les controles de securite : en `production`, certaines valeurs par
    # defaut (DEBUG, SQLite, SECRET_KEY d'exemple) sont refusees au demarrage.
    environment: Literal["development", "test", "staging", "production"] = (
        "development"
    )

    app_name: str = "Compta MA"
    debug: bool = True

    # --- Base de donnees ---
    database_url: str = f"sqlite:///{(BASE_DIR / 'compta_ma.db').as_posix()}"

    # --- Migrations (Alembic) ---
    # Facultatif : si absente, Alembic reutilise `database_url` (comportement
    # historique, y compris SQLite). En production, elle peut cibler un role
    # dedie aux migrations (compta_ma_migrator) sans exposer ces identifiants a
    # l'application runtime. Elle n'est JAMAIS requise pour demarrer l'app.
    migration_database_url: str | None = None

    # --- Securite (phase 2) ---
    secret_key: str = PLACEHOLDER_SECRET_KEY
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 480

    # --- EDI (releve des deductions TVA) ---
    # Limite de lignes par fichier (balise <ord>) : le XSD du modele officiel
    # declare xs:byte (127) alors que l'annexe V4.0 declare « Entier ». La limite
    # est parametrable pour ne pas bloquer un depot legitime.
    max_rd_lines: int = 127

    # --- Parametres comptables marocains ---
    currency: str = "MAD"
    default_vat_rate: str = "20.00"
    default_customer_account: str = "3421"
    default_supplier_account: str = "4411"
    default_sales_account: str = "7111"
    default_purchase_account: str = "6111"
    vat_collected_account: str = "4455"
    vat_deductible_account: str = "3455"
    # CGNC : la TVA recuperable est ventilee selon la nature de la depense.
    vat_deductible_charge_account: str = "34552"  # sur charges (achats 6xxx)
    vat_deductible_asset_account: str = "34551"  # sur immobilisations (2xxx)
    bank_account: str = "5141"
    cash_account: str = "5161"
    require_ice_on_sales: bool = True

    # --- Immobilisations (P1.2) ---
    # Amortissement degressif (CGI art. 10) : le coefficient multiplicateur depend
    # de la duree d'utilisation. Il est PARAMETRABLE et jamais code en dur
    # (ambiguite A4 du CDC : a confirmer sur l'edition 2026 du CGI).
    coefficient_degressif_court: str = "1.5"  # duree de 3 a 4 ans
    coefficient_degressif_moyen: str = "2.0"  # duree de 5 a 6 ans
    coefficient_degressif_long: str = "2.5"  # duree superieure a 6 ans
    # Regularisation de la TVA sur immobilisations (CGI art. 106) : duree de la
    # periode de regularisation par fractions egales (ambiguite A5 du CDC : a
    # confirmer — defaut prudent 5 ans pour les meubles, 10 ans pour les immeubles).
    regularisation_tva_annees_meubles: int = 5
    regularisation_tva_annees_immeubles: int = 10
    compte_regularisation_tva: str = "6513"
    # Prorata temporis fiscal par defaut sur la premiere annuite (CGI art. 10).
    immo_prorata_temporis: bool = True
    # Comptes par defaut des cessions d'immobilisations (CGNC).
    compte_cession_a_recevoir: str = "3481"  # creances sur cessions d'immobilisations
    compte_produit_cession_corporelle: str = "7513"
    compte_produit_cession_incorporelle: str = "7512"
    compte_vna_cession_corporelle: str = "6513"
    compte_vna_cession_incorporelle: str = "6512"

    # --- Chemins ---
    data_dir: Path = BASE_DIR / "app" / "data"
    media_dir: Path = BASE_DIR / "media"
    # --- Pieces et certificats du depot au greffe (P1.5) : archives **hors base**
    # (un PDF peut atteindre 10 Mo). `None` -> `media_dir / "greffe"`.
    greffe_dir: Path | None = None
    # --- DTS « 9421 » (P1.4) : schema XSD officiel de la DGI, quand il sera
    # fourni (ecart n° 6) : il active la validation du fichier EDI.
    dts_xsd_path: Path | None = None
    # --- Liasse fiscale EDI (P2.1) : **dossier** des schemas officiels DGI
    # (`liasse_modele_normal.xsd`, `liasse_modele_comptable simplifié.xsd`...).
    # `None` -> `referentiels/liasse` du projet. Les XSD fournissent les codes
    # legaux de chaque modele ; la correspondance `codeEdi` <-> rubrique est un
    # referentiel editable (ambiguite A22 du CDC).
    liasse_xsd_dir: Path | None = None
    # Table de correspondance `codeEdi` <-> rubrique comptable (CSV). `None` ->
    # `liasse_racine / "codification_liasse.csv"`.
    liasse_codification_path: Path | None = None

    # --- E-facturation (P2.3) : specification DGI en attente de publication -----
    # Le canal DGI est PARAMETRABLE : sans `e_invoice_endpoint`, l'application
    # prepare le fichier et laisse le depot manuel (EFI). La simulation est active
    # par defaut : aucune requete reseau n'est envoyee sans configuration explicite.
    e_invoice_endpoint: str | None = None
    e_invoice_api_key: str | None = None
    e_invoice_dry_run: bool = True

    # --- Identites et acces (LAC-IAM-01) : durées et politiques ----------------
    # Choix OPÉRATIONNELS centralisés (§8 de la mission), modifiables par
    # environnement. Ce ne sont pas des durées imposées par OWASP ou NIST.
    demo_prospect_days: int = 7  # compte prospect DEMO (lecture seule partagée)
    formation_days: int = 30  # compte formation DEMO (dossiers fictifs)
    default_formation_capacity: int = Field(default=6, ge=1, le=500)  # capacité par défaut d'un espace de formation (configurable, pas de limite globale)
    invitation_hours: int = 24  # validité d'une invitation / vérification e-mail
    password_reset_minutes: int = 30  # validité d'un lien de récupération
    demo_session_minutes: int = 120  # expiration ABSOLUE des sessions DEMO
    privileged_idle_minutes: int = 15  # expiration par INACTIVITÉ (privilégiés)
    mfa_required_privileged: bool = True  # TOTP obligatoire (ADMIN/SUPERADMIN/EXPERT)
    mfa_required_all: bool = False  # Activation explicite par environnement (transition contrôlée).
    # Parcours public LIVE (demande de compte client) : préparé mais DÉSACTIVÉ
    # par défaut. DEMO dispose de son propre parcours (toujours actif en démo).
    live_signup_enabled: bool = False
    # --- Ouverture publique (LAC-RELEASE-06) : notifications et parcours ------
    # Destinataire des notifications administratives (IAM-R01) : aucune valeur
    # par défaut, JAMAIS codée en dur dans le code. Non configuré = aucune
    # notification administrative mise en file (comportement historique
    # préservé) et ouverture publique retenue.
    admin_notification_email: str | None = None
    support_email: str | None = None  # Adresse publique dédiée, distincte des notifications internes.
    # Parcours public FORMATION (comptes partageant un dossier fictif) : FERMÉ
    # par défaut (IAM-R07) tant que l'isolation des comptes de formation n'est
    # pas démontrée. Réouverture explicite par configuration uniquement.
    public_formation_enabled: bool = False
    # Liste d'autorisation des dossiers attribuables par le parcours public :
    # identifiants (`companies.id`) séparés par des virgules, vérifiés côté
    # serveur — jamais déduits d'un nom de dossier. Vide = refus sur DEMO ; compatibilite historique hors DEMO.
    public_signup_company_ids: str = ""
    # Clé Fernet (44 car., urlsafe base64) CHIFFRANT les secrets TOTP au repos.
    # DISTINCTE de SECRET_KEY, hors dépôt, requise en production/exposition.
    # Générer : python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"
    mfa_encryption_key: str | None = None
    # Validité de l'autorisation de ré-enrôlement MFA émise par un administrateur
    # (LAC-IAM-02 §S04) : usage unique, transmise hors bande, expiration courte.
    mfa_reenroll_minutes: int = 60

    # --- Messagerie transactionnelle (LAC-IAM-01 §7) ---------------------------
    # Simulation par défaut (dev/test : aucun envoi réel, outbox consultable).
    # DEMO/LIVE : identifiants DISTINCTS par environnement, fournis au déploiement.
    mail_simulation: bool = True
    mail_from: str = "noreply@lacompta.ma"
    smtp_host: str | None = None
    smtp_port: int = 587  # soumission (RFC 6409, STARTTLS) par défaut
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_use_tls: bool = True  # TLS obligatoire (RFC 8314) ; false interdit sauf boucle locale documentée
    smtp_timeout_seconds: int = 15
    smtp_max_retries: int = 3  # reprises bornées (outbox)
    mail_max_per_hour: int = 100  # limitation de volume par instance
    # URL publique APPROUVÉE (ex. https://demo.lacompta.ma) : seule source des
    # liens e-mail. Jamais l'en-tête Host. Requise en production/exposition.
    public_base_url: str | None = None

    @property
    def liasse_racine(self) -> Path:
        """Dossier des referentiels de la liasse fiscale (P2.1)."""
        return self.liasse_xsd_dir or (BASE_DIR / "referentiels" / "liasse")

    @property
    def liasse_codification(self) -> Path:
        """Fichier de correspondance `codeEdi` <-> rubrique comptable."""
        return self.liasse_codification_path or (
            self.liasse_racine / "codification_liasse.csv"
        )

    @property
    def greffe_racine(self) -> Path:
        """Racine de stockage des pieces du depot au greffe (P1.5)."""
        return self.greffe_dir or (self.media_dir / "greffe")

    @property
    def is_demo(self) -> bool:
        """Vrai sur l'environnement DEMO / FORMATION uniquement (fail-closed).

        Exige les deux marqueurs DEMO simultanes (`LACOMPTA_ENV=demo` et
        `DEMO_INSTANCE_ID=lacompta-demo`, cf. `app/db/demo_seed.py`) : en
        production (marqueurs absents), aucune mention DEMO n'est affichee.
        Pilote le bandeau d'identification permanent et les mentions de
        donnees fictives (LAC-DEMO-04, identite graphique).
        """
        return (
            os.environ.get("LACOMPTA_ENV") == "demo"
            and os.environ.get("DEMO_INSTANCE_ID") == "lacompta-demo"
        )

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def admin_notification_active(self) -> bool:
        """Vrai si un destinataire des notifications administratives est réglé.

        Signal explicite (IAM-R01) : sans destinataire configuré, aucune
        notification administrative n'est mise en file. Aucune adresse n'est
        écrite en dur dans le code : le déploiement fournit la valeur.
        """
        return bool((self.admin_notification_email or "").strip())

    @property
    def public_company_allowlist(self) -> frozenset[int] | None:
        """Dossiers autorisés au parcours public (`None` = liste non réglée).

        Lecture stricte : toute valeur invalide ferme la liste ; la comparaison se fait donc
        toujours sur `companies.id` — jamais sur un nom de dossier.
        """
        valeurs: set[int] = set()
        brut = (self.public_signup_company_ids or "").replace(";", ",")
        for element in brut.split(","):
            element = element.strip()
            if not element:
                continue
            try:
                identifiant = int(element)
            except ValueError:
                return frozenset()
            if identifiant <= 0:
                return frozenset()
            valeurs.add(identifiant)
        return frozenset(valeurs) if brut.strip() or self.is_demo else None

    @property
    def alembic_database_url(self) -> str:
        """URL utilisee par Alembic : `MIGRATION_DATABASE_URL` sinon `DATABASE_URL`."""
        return self.migration_database_url or self.database_url

    @model_validator(mode="after")
    def _valider_configuration_production(self) -> Settings:
        """Refuse une configuration dangereuse lorsque `environment == 'production'`.

        Les valeurs par defaut de developpement ne sont jamais rejetees : ce
        controle ne s'active qu'en production. Les contrôles IAM marqués DEMO
        s'appliquent aussi sur l'environnement d'exposition (`is_demo`).
        """
        if self.environment != "production":
            return self

        problemes: list[str] = []
        if self.debug:
            problemes.append("DEBUG doit etre desactive (false) en production.")
        if self.is_sqlite:
            problemes.append("DATABASE_URL ne doit pas cibler SQLite en production.")
        if self.secret_key == PLACEHOLDER_SECRET_KEY:
            problemes.append(
                "SECRET_KEY utilise encore la valeur d'exemple : generez un "
                "secret reel hors du depot."
            )
        if len(self.secret_key) < MIN_SECRET_KEY_LENGTH:
            problemes.append(
                f"SECRET_KEY doit comporter au moins {MIN_SECRET_KEY_LENGTH} "
                "caracteres."
            )
        if (self.mfa_required_all or self.mfa_required_privileged) and not self.mfa_encryption_key:
            problemes.append(
                "MFA_ENCRYPTION_KEY est requise (chiffrement des secrets TOTP, "
                "clé distincte de SECRET_KEY, hors dépôt)."
            )
        if not self.mail_simulation:
            for champ in ("smtp_host", "smtp_username", "smtp_password", "public_base_url"):
                if not getattr(self, champ):
                    problemes.append(
                        f"{champ} est requis quand MAIL_SIMULATION=false."
                    )
            if not self.smtp_use_tls:
                problemes.append(
                    "SMTP_USE_TLS=false est interdit en production (RFC 8314)."
                )
        if self.public_base_url and not self.public_base_url.startswith("https://"):
            problemes.append("PUBLIC_BASE_URL doit commencer par https:// en production.")
        if self.public_formation_enabled and not self.admin_notification_active:
            problemes.append(
                "ADMIN_NOTIFICATION_EMAIL est requise pour ouvrir le parcours "
                "public formation (aucune notification administrative sinon)."
            )
        if problemes:
            raise ValueError(
                "Configuration de production invalide : " + " ".join(problemes)
            )
        return self

    @model_validator(mode="after")
    def _valider_configuration_demo(self) -> Settings:
        """Garde-fous IAM sur DEMO exposée (clé MFA distincte, base publique).

        Actif uniquement quand les deux marqueurs DEMO sont présents : un
        oubli de clé MFA ou d'URL publique bloque le démarrage plutôt que de
        dégrader silencieusement la sécurité (fail-closed).
        """
        if not self.is_demo:
            return self
        problemes: list[str] = []
        if (self.mfa_required_all or self.mfa_required_privileged) and not self.mfa_encryption_key:
            problemes.append(
                "MFA_ENCRYPTION_KEY est requise sur DEMO (TOTP obligatoire)."
            )
        if not self.mail_simulation and not self.public_base_url:
            problemes.append(
                "PUBLIC_BASE_URL est requise sur DEMO quand MAIL_SIMULATION=false."
            )
        if self.public_base_url and not self.public_base_url.startswith("https://"):
            problemes.append("PUBLIC_BASE_URL doit commencer par https:// sur DEMO.")
        if self.public_formation_enabled:
            problemes.append("Formation publique DEMO interdite avant isolation qualifiee.")
        if not self.public_company_allowlist:
            problemes.append("PUBLIC_SIGNUP_COMPANY_IDS doit autoriser un dossier fictif.")
        adresse = (self.admin_notification_email or "").strip()
        import re
        if not re.fullmatch(r"[^@\s]{1,64}@[^@\s]{1,253}\.[^@\s]{2,}", adresse) or len(adresse) > 150:
            problemes.append("ADMIN_NOTIFICATION_EMAIL valide requise sur DEMO.")
        if problemes:
            raise ValueError("Configuration DEMO invalide : " + " ".join(problemes))
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
