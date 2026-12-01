"""Rotation P-04 des mots de passe DEMO (LAC-IAM-01, T-02).

Lit les 5 secrets depuis l'environnement (`DEMO_*_PASSWORD`), contrôle la
politique NIST (15 minimum), met à jour les `password_hash` +
`password_changed_at` des 5 comptes formation EXACTS (aucun joker) et révoque
toutes leurs sessions. Simulation par défaut (`--apply` pour écrire).

AUCUN secret n'est affiché, journalisé ou persisté par cet outil.

Usage (VPS, après sauvegarde P-02) :
    DEMO_DATABASE_URL='postgresql+psycopg://<dba>@db:5432/<base>' \\
    DEMO_ADMIN1_PASSWORD='...' ... \\
    python tools/rotation_demo_passwords.py [--apply]
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.core.password_policy import validate_new_password  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.models import User  # noqa: E402
from app.services.sessions import revoke_all_user_sessions  # noqa: E402

CIBLES = (
    ("demo.admin1@lacompta.ma", "DEMO_ADMIN1_PASSWORD"),
    ("demo.admin2@lacompta.ma", "DEMO_ADMIN2_PASSWORD"),
    ("demo.comptable1@lacompta.ma", "DEMO_COMPTABLE1_PASSWORD"),
    ("demo.comptable2@lacompta.ma", "DEMO_COMPTABLE2_PASSWORD"),
    ("demo.lecture@lacompta.ma", "DEMO_LECTURE_PASSWORD"),
)


def main() -> int:
    appliquer = "--apply" in sys.argv
    url = (os.environ.get("DEMO_DATABASE_URL") or "").strip()
    if not url:
        print("REFUS : DEMO_DATABASE_URL absent.")
        return 2
    secrets: dict[str, str] = {}
    for email, variable in CIBLES:
        valeur = (os.environ.get(variable) or "").strip()
        if not valeur:
            print(f"REFUS : {variable} absent (secret de {email} requis).")
            return 2
        rejets = validate_new_password(valeur, email=email)
        if rejets:
            print(f"REFUS : {variable} invalide : {' '.join(rejets)}")
            return 2
        secrets[email] = valeur
    moteur = create_engine(url, pool_pre_ping=True, future=True)
    with Session(moteur) as db:
        comptes = {}
        for email, _ in CIBLES:
            user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
            if user is None:
                print(f"REFUS : compte introuvable : {email} (aucune écriture).")
                return 2
            comptes[email] = user
        print(f"Comptes ciblés : {len(comptes)} (exactement les 5 formation).")
        if not appliquer:
            print("Simulation : aucune écriture. Relancer avec --apply pour écrire.")
            return 0
        maintenant = datetime.now(timezone.utc).replace(tzinfo=None)
        for email, user in comptes.items():
            user.password_hash = hash_password(secrets[email])
            user.password_changed_at = maintenant
            revoquees = revoke_all_user_sessions(db, user.id, "password_rotation_p04")
            print(f"  {email} : hash renouvelé, {revoquees} session(s) révoquée(s).")
        db.commit()
    print("Rotation P-04 terminée. Mettez à jour SÉPARÉMENT le gestionnaire de secrets.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
