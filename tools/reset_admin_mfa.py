"""LAC-IAM-02: controlled DEMO administrator MFA recovery.

Technical production mode is supported only with valid DEMO markers.
The configured application PostgreSQL connection is mandatory.
Simulation is the default. Confirmation requires an operator identity.
The recovery authorization must never be logged or shared in reports.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.core.audit import log_action  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.models import RecoveryCode, User, UserTotp  # noqa: E402
from app.services.mfa_recovery import (  # noqa: E402
    MfaRecoveryError,
    issue_authorization,
    valider_motif,
)

#: Périmètre strict : comptes de démonstration EXACTS (aucun joker).
CIDES_AUTORISEES = (
    "demo.admin1@lacompta.ma",
    "demo.admin2@lacompta.ma",
)

#: Refus explicite : l'outil n'écrit jamais sur une instance ouverte au public.
DEMO_DATABASE_HOST = "db"
DEMO_DATABASE_NAME = "compta_ma"
DEMO_DATABASE_USER = "compta_ma_app"


def _arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parseur = argparse.ArgumentParser(
        description=(
            "Réinitialise la MFA d'un compte DEMO et affiche une autorisation "
            "de ré-enrôlement à usage unique (LAC-IAM-02)."
        ),
    )
    parseur.add_argument("--email", required=True, help="E-mail EXACT du compte cible.")
    parseur.add_argument(
        "--motif", required=True,
        help="Motif de la réinitialisation (10 caractères minimum, journalisé).",
    )
    parseur.add_argument(
        "--confirm", action="store_true",
        help="Applique réellement l'opération (sinon simulation, aucune écriture).",
    )
    parseur.add_argument(
        "--database-url", default=None,
        help=(
            "URL SQLAlchemy. Par défaut : DEMO_DATABASE_URL, sinon "
            "DATABASE_URL de la configuration."
        ),
    )
    parseur.add_argument("--operateur", default="")
    return parseur.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _arguments(argv)
    email = (args.email or "").strip().lower()

    # 1) Périmètre : e-mail exact, sans joker ni normalisation hasardeuse.
    if email not in CIDES_AUTORISEES:
        print(
            "REFUS : compte hors périmètre de cet outil "
            f"({', '.join(CIDES_AUTORISEES)}).\n"
            "        Utilisez la page /parametres/utilisateurs "
            "(ADMIN/SUPERADMIN, ré-authentification mot de passe + TOTP)."
        )
        return 2

    # DEMO identity is independent of technical production mode.
    if (
        not settings.is_demo
        or os.environ.get("DEMO_SEED_ENABLED") != "false"
        or settings.public_base_url != "https://demo.lacompta.ma"
    ):
        print("REFUS : marqueurs DEMO absents ou incoherents.")
        return 2

    if args.database_url is not None:
        print("REFUS : surcharge DATABASE_URL interdite.")
        return 2

    # 3) Motif obligatoire (traçabilité) : validation par le service.
    try:
        motif = valider_motif(args.motif)
    except MfaRecoveryError as exc:
        print(f"REFUS : {exc}")
        return 2

    url = settings.database_url
    try:
        parsed = make_url(url)
    except Exception:
        print("REFUS : configuration PostgreSQL invalide.")
        return 2

    if (
        parsed.get_backend_name() != "postgresql"
        or parsed.host != DEMO_DATABASE_HOST
        or parsed.database != DEMO_DATABASE_NAME
        or parsed.username != DEMO_DATABASE_USER
        or parsed.port not in (None, 5432)
    ):
        print("REFUS : connexion PostgreSQL DEMO non conforme.")
        return 2

    if args.confirm and not args.operateur.strip():
        print("REFUS : operateur obligatoire.")
        return 2

    moteur = create_engine(url, pool_pre_ping=True, future=True)
    with Session(moteur) as db:
        cible = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
        if cible is None:
            print(f"REFUS : compte introuvable : {email} (aucune écriture).")
            return 2
        if not cible.is_active or not (
            "ADMIN" in cible.role_codes or cible.is_superadmin
        ):
            print("REFUS : compte administratif non actif ou non autorise.")
            return 2
        enrolement = db.get(UserTotp, cible.id)
        codes_actifs = db.execute(
            select(RecoveryCode).where(
                RecoveryCode.user_id == cible.id,
                RecoveryCode.used_at.is_(None),
            )
        ).scalars().all()
        actif = "oui" if enrolement is not None and enrolement.enabled else "non"
        print(f"Compte ciblé : {cible.email} (id={cible.id})")
        print(f"  second facteur actif : {actif}")
        print(f"  codes de secours actifs : {len(codes_actifs)}")
        print(f"  motif journalisé : {motif}")
        if not args.confirm:
            print(
                "Simulation : aucune écriture. Relancer avec --confirm pour "
                "réinitialiser et obtenir le code d'autorisation."
            )
            return 0

        acteur = "cli:" + args.operateur.strip()[:110]
        autorisation = issue_authorization(
            db, cible, issued_by=acteur, source="cli", motif=motif,
            commit=False
        )
        log_action(
            db, action="MFA_RESET_BY_ADMIN", entity="User", entity_id=cible.id,
            user_id=None,
            payload={
                "motif": motif,
                "source": "cli",
                "acteur": acteur,
                "sessions_revoquees": autorisation.sessions_revoquees,
                "codes_revoques": autorisation.codes_revoques,
                "autorisation_expire_le": autorisation.expires_at.isoformat(
                    timespec="seconds"
                ),
            },
        )
        db.commit()

    print("Réinitialisation effectuée :")
    print(f"  sessions révoquées : {autorisation.sessions_revoquees}")
    print(f"  codes de secours révoqués : {autorisation.codes_revoques}")
    print(
        "  autorisation valable jusqu'au "
        f"{autorisation.expires_at.strftime('%d/%m/%Y %H:%M')} UTC"
    )
    print()
    print("CODE D'AUTORISATION (affiché une seule fois — transmission hors bande) :")
    print(f"  {autorisation.code}")
    print()
    print(
        "Transmettez-le à l'utilisateur par téléphone ou en main propre. "
        "Il ne sera plus jamais affiché, n'est pas envoyé par e-mail et ne "
        "fonctionne qu'une seule fois."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
