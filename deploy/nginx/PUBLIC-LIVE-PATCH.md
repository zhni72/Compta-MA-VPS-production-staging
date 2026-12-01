# Patch Nginx PUBLIC LIVE — demo.lacompta.ma (procédure manuelle VPS)

> Aucune exécution VPS dans le lot LAC-DEMO-06. Cette procédure est destinée
> au propriétaire du VPS, après commit/déploiement de la version applicative.

## 0. Périmètre et interdits

- Vhost concerné uniquement : `/etc/nginx/conf.d/demo.lacompta.ma.conf`.
- PROD `app.lacompta.ma` : ne pas toucher (ni vhost, ni certificats, ni reload
  avec `-T` en échec).
- DNS : aucun changement.
- Preuve exigée : `nginx -t` OK + `curl` ciblés (voir §5) + logs.

## 1. Préconditions (relevé, sans modification)

```sh
nginx -v 2>&1
nginx -T 2>&1 | sed -n '1,80p'
cat /etc/nginx/conf.d/demo.lacompta.ma.conf
grep -R "allow\|deny\|limit_req\|ssl_certificate\|acme-challenge" -n /etc/nginx/conf.d/ | grep -i demo
systemctl status certbot.timer 2>&1 | head -20
ss -ltn | grep -E '80|443|8001'
```

Relever et conserver :
1. Version Nginx (exigée >= 1.18 pour toutes les directives de l'exemple).
2. Bloc ACME actuel (`/.well-known/acme-challenge/`, webroot ou proxy).
3. Chemins `ssl_certificate` / `ssl_certificate_key` actuels.
4. Lignes `allow <IP> ; deny all ;` actuelles (à supprimer au §3).
5. `client_max_body_size` actuel (sinon 12m, pièces greffe ~10 Mo).

Si Nginx < 1.18 : STOP, mettre à jour Nginx d'abord (directives `limit_req`
modernes requises) — ne pas adapter l'exemple à l'aveugle.

## 2. Sauvegarde et rollback immédiat

```sh
cp /etc/nginx/conf.d/demo.lacompta.ma.conf /root/demo.lacompta.ma.conf.bak-$(date +%Y%m%d-%H%M%S)
nginx -t
```

Rollback : restaurer le `.bak`, `nginx -t`, `systemctl reload nginx`.

## 3. Patch (modifications minimales)

Dans `/etc/nginx/conf.d/demo.lacompta.ma.conf` uniquement :

1. **Supprimer** toutes les lignes `allow <IP publique> ;` et `deny all ;`
   du vhost demo (HTTP et HTTPS). Ne pas toucher aux éventuels `allow 127.0.0.1`
   internes documentés.
2. **Ajouter** en tête (hors `server`, une seule fois — vérifier l'absence
   de doublons via `nginx -T`) :
   `limit_req_zone ... demo_login`, `demo_general`, `limit_conn_zone demo_conn`,
   `limit_req_status 429`, `limit_conn_status 429`.
3. **Vérifier** le bloc HTTP : ACME repris à l'identique + `return 301 https://...`.
4. **Vérifier** le bloc HTTPS : certificats repris, `ssl_protocols TLSv1.2 TLSv1.3`,
   `HSTS`, `client_max_body_size 12m`, `limit_conn demo_conn 20`,
   `proxy_set_header` sûrs (`$proxy_add_x_forwarded_for`, jamais
   `$http_x_forwarded_for` seul).
5. **Ajouter** les `location` : `= /connexion`, `= /api/auth/token`,
   `/mfa/verifier`, `= /api/auth/mfa/verify`, `= /api/auth/mfa/recover`
   (zone login), `~ /docs|redoc|openapi` (404), `/static/`, `/health`, `/`
   (zone générale). Adapter l'`upstream` si le port applicatif diffère
   (référence : `127.0.0.1:8001`).
6. **Ne pas ajouter** les en-têtes CSP/X-Frame déjà posés par l'application
   (doublons) ; HSTS uniquement ici.

Fichier d'appui : `deploy/nginx/demo.lacompta.ma.public-live.conf.example`
(exemple, pas une copie à appliquer aveuglément).

## 4. Validation

```sh
nginx -t
systemctl reload nginx
nginx -T 2>&1 | grep -A5 -B5 "demo.lacompta.ma" | head -60
```

## 5. Recette minimale Nginx (depuis l'extérieur, 2 réseaux distincts — voir rapport §11)

```sh
BASE=https://demo.lacompta.ma
curl -s -o /dev/null -w '%{http_code}\n' $BASE/connexion        # 200
curl -s -o /dev/null -w '%{http_code}\n' $BASE/docs            # 404
curl -s -o /dev/null -w '%{http_code}\n' $BASE/openapi.json    # 404
curl -s $BASE/health                                           # {"status":"ok",...}
curl -sI $BASE/connexion | grep -i "strict-transport\|content-security-policy"
for i in $(seq 1 25); do curl -s -o /dev/null -w '%{http_code} ' -X POST $BASE/connexion --data 'email=a@b.c&password=x'; done; echo  # 429 attendu en fin de rafale
tail -50 /var/log/nginx/demo.lacompta.ma.access.log
```

Critères : page de connexion 200 sans restriction IP, docs 404, HSTS+CSP
présents, 429 en fin de rafale login, accès/refus journalisés, renouvellement
ACME simulé OK (`certbot renew --dry-run` pour ce seul certificat si géré
par certbot).

## 6. Références

- Documentation officielle Nginx : `ngx_http_limit_req_module`,
  `ngx_http_limit_conn_module`, `ngx_http_proxy_module`,
  `ngx_http_ssl_module`, `ngx_http_headers_module`.
- OWASP Cheat Sheet Series : Rate Limiting, Secure Headers, Reverse Proxy.
