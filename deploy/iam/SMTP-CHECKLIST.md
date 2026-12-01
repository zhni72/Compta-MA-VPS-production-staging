# Checklist SMTP LACOMPTA (LAC-IAM-01 §7) — intégration sans modifier le serveur

> Propriétaire : infrastructure mutualisée ZHNI EVENTS / LACOMPTA / MRHBAZHNI
> opérationnelle (confirmation propriétaire). Ce lot prépare l'intégration ;
> aucune valeur inventée ici — relevés au déploiement.

## 1. Relevés (VPS, avant activation)

- [ ] Hôte SMTP DEMO + port (587 soumission STARTTLS par défaut, ou 465 TLS
      implicite) ; identifiants DEMO dédiés (distincts de LIVE).
- [ ] Hôte SMTP LIVE + port ; identifiants LIVE dédiés.
- [ ] Identité d'envoi `noreply@lacompta.ma` autorisée à émettre (enveloppe) ;
      SPF/DKIM/DMARC du domaine vérifiés côté DNS (lecture seule ici).
- [ ] Chaîne TLS valide (chaîne complète, hostname vérifié par le client —
      `ssl.create_default_context()`, aucun `CERT_NONE`).
- [ ] `PUBLIC_BASE_URL` par environnement (`https://demo.lacompta.ma`, …).

## 2. Configuration (fichiers d'environnement, hors Git)

```sh
# /srv/lacompta/shared/compta-ma-demo.env (DEMO) — exemple de clés :
MAIL_SIMULATION=false
MAIL_FROM=noreply@lacompta.ma
SMTP_HOST=<relevé>
SMTP_PORT=587
SMTP_USERNAME=<compte DEMO dédié>
SMTP_PASSWORD=<secret DEMO>
SMTP_USE_TLS=true
PUBLIC_BASE_URL=https://demo.lacompta.ma
# LIVE : fichier distinct, secrets distincts, LIVE_SIGNUP_ENABLED=false.
```

## 3. Validation (ordre)

1. `python -m app.services.mailer --flush` à vide → `{sent: 0, ...}`.
2. Demande d'accès test (adresse propriétaire) → e-mail de vérification reçu
   < 2 min, lien `https://demo.lacompta.ma/verifier-email?token=…` fonctionnel.
3. Invitation + réinitialisation : reçues, liens à usage unique, expirations
   (24 h / 30 min) respectées.
4. Panne simulée (mauvais mot de passe SMTP en staging) : file `pending`,
   reprises bornées, `failed` après 3 essais, AUCUNE perte silencieuse,
   AUCUN secret dans les logs (`last_error` tronquée à 300 car.).
5. Volume : `MAIL_MAX_PER_HOUR=100` — au-delà, différé au prochain passage.
6. Cron : `* * * * * ... python -m app.services.mailer --flush --limit 50`
   (utilisateur applicatif, logs sans secrets).

## 4. Interdits persistants (isolation DEMO)

Seules les 8 notifications du cycle de vie transitent par ce service.
Aucun e-mail métier fictif (factures, déclarations, liasse, paie, paiements)
ne doit jamais être câblé sur le mailer — le garde-fou e-facturation
(`simulation=True` forcée sur DEMO) reste actif et testé.

## 5. Références

RFC 5321 (SMTP), RFC 6409 (soumission), RFC 8314 (TLS), documentation
Python `smtplib`/`ssl`, OWASP ASVS 5.0 §2.5/§6 (communications, secrets).
