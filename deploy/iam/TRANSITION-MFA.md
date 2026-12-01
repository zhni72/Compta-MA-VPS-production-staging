# Transition IAM — MFA, P-03 ciblé, P-04 effective (LAC-IAM-01)

> Procédure manuelle du propriétaire (VPS DEMO). Aucune exécution dans ce lot.
> Prérequisf : sauvegarde P-02 effectuée et restauration testée sur isolée.

## T-00. Rappel d'ordre (déploiement consolidé unique)

1. `MFA_ENCRYPTION_KEY` + SMTP + `PUBLIC_BASE_URL` dans
   `/srv/lacompta/shared/compta-ma-demo.env` (jamais en Git).
2. Migrations : `alembic upgrade head` via le service `migrate`
   (rôle migrateur, jamais d'élévation du rôle applicatif).
3. Redémarrage avec les 3 `-f` (persist en dernier), `printenv` + `/health`.
4. P-03 ciblé (§T-01), P-04 effective (§T-02), transition MFA (§T-03).
5. Patch Nginx PUBLIC LIVE (§7 du rapport), recette 2 réseaux.

## T-01. Rattachement paie P-03 — ciblé, SANS wildcard (remplace le LIKE)

Comptes autorisés EXACTS (issus de `app/db/demo_seed.py`, `DEMO_USERS`) :

- `demo.admin1@lacompta.ma`
- `demo.admin2@lacompta.ma`
- `demo.comptable1@lacompta.ma`
- `demo.comptable2@lacompta.ma`
- `demo.lecture@lacompta.ma`

Dossier : `SOCIETE DEMO PAIE SARL (fictive)`.

Méthode recommandée (interface, non destructive, auditée) : se connecter en
ADMIN → `/parametres/utilisateurs` → pour chacun des 5 comptes, ajouter le
dossier paie (fonction d'affectation). Méthode DBA (après P-02 uniquement) :

```sql
-- Lister les identifiants (lecture seule)
SELECT id, email FROM users WHERE email IN (
  'demo.admin1@lacompta.ma', 'demo.admin2@lacompta.ma',
  'demo.comptable1@lacompta.ma', 'demo.comptable2@lacompta.ma',
  'demo.lecture@lacompta.ma') ORDER BY id;
SELECT id, name FROM companies WHERE name = 'SOCIETE DEMO PAIE SARL (fictive)';
-- Rattacher (une ligne par compte ; AUCUN LIKE, AUCUN joker) :
-- INSERT INTO user_companies (user_id, company_id) VALUES (<id>, <paie>)
--   ON CONFLICT DO NOTHING;
```

Vérification : chaque compte liste 2 dossiers (`/api/companies`), aucun autre
compte modifié (`SELECT COUNT(*) FROM user_companies` avant/après : +5 au plus,
zéro suppression).

## T-02. Rotation P-04 — effective en base (hashes + sessions + secrets)

Exigences : modifier EFFECTIVEMENT les `password_hash` des 5 comptes, invalider
leurs sessions, mettre à jour SÉPARÉMENT les secrets (gestionnaire du
propriétaire, jamais dans Git/logs/rapports).

Outil fourni : `tools/rotation_demo_passwords.py` (exécuté sur le VPS depuis
le dépôt déployé ; mots de passe lus depuis l'environnement, jamais affichés) :

```sh
cd /srv/lacompta/demo
export DEMO_DATABASE_URL='postgresql+psycopg://<role_admin_dba>@db:5432/<base_demo>'
export DEMO_ADMIN1_PASSWORD='<secret-1-≥15>'   # et ainsi de suite (5 au total)
export DEMO_ADMIN2_PASSWORD='<secret-2-≥15>'
export DEMO_COMPTABLE1_PASSWORD='<secret-3-≥15>'
export DEMO_COMPTABLE2_PASSWORD='<secret-4-≥15>'
export DEMO_LECTURE_PASSWORD='<secret-5-≥15>'
docker compose -f docker-compose.yml -f docker-compose.release-<SHA>.yml \
  -f docker-compose.demo-persist.yml run --rm --no-deps \
  -e DEMO_DATABASE_URL -e DEMO_ADMIN1_PASSWORD -e DEMO_ADMIN2_PASSWORD \
  -e DEMO_COMPTABLE1_PASSWORD -e DEMO_COMPTABLE2_PASSWORD \
  -e DEMO_LECTURE_PASSWORD app python tools/rotation_demo_passwords.py   # simulation
# ... vérifier la simulation (5 comptes listés, 0 écriture) ...
# ... puis relancer avec --apply
```

L'outil : refuse les secrets < 15 ou manquants, contrôle la politique NIST,
met à jour `password_hash` + `password_changed_at`, révoque TOUTES les
sessions des 5 comptes, journalise (sans secret). Vérification : connexion
impossible avec les anciens secrets (message générique), possible avec les
nouveaux ; `SELECT COUNT(*) FROM user_sessions WHERE revoked_at IS NULL`
retombe à ~0 pour ces comptes.

## T-03. Transition MFA des administrateurs existants (anti-verrouillage)

1. Après T-02, chaque ADMIN se connecte (mot de passe seul, comme avant) :
   l'application le redirige vers `/mfa/enroler` (bandeau explicite).
2. Enrôlement self-service : QR + confirmation du premier code → 10 codes de
   secours affichés UNE fois (à conserver dans le gestionnaire).
3. À partir de l'enrôlement, toute connexion exige le TOTP (web + API) ;
   les sessions existantes sans MFA sont refusées avec un message clair.
4. Vérification par le propriétaire (lecture seule) :
   `SELECT u.email, (t.enabled IS TRUE) AS mfa FROM users u LEFT JOIN user_totp t
   ON t.user_id = u.id WHERE u.email LIKE 'demo.%@lacompta.ma';`
   → les 2 ADMIN (et idéalement tous) à `mfa = true` avant PUBLIC LIVE.
5. Perte d'accès : réinitialisation par un second ADMIN
   (`/parametres/utilisateurs` → Reset MFA + ré-auth, ou
   `POST /api/auth/users/{id}/mfa/reset`) — jamais par e-mail, toujours auditée.
6. Sessions pré-déploiement : invalidées une fois au déploiement (JWT sans
   ligne adossée refusés) — chaque utilisateur se reconnecte une fois.

## T-04. Retours arrière

- MFA : désactivation self-service (`/mfa/enroler` → formulaire + mot de
  passe) ou reset ADMIN ; aucun impact comptable.
- Migration : `alembic downgrade -1` (supprime les 7 tables IAM et les 5
  colonnes `users`, données métier intactes — prouvé en test sur copie
  isolée + downgrade réel sur base dev).
- Nginx/applicatif : voir §10 du rapport (baks + releases précédentes).
