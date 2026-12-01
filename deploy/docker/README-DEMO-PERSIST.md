# Persistance Docker DEMO (procédure manuelle VPS, LAC-DEMO-06)

> Aucune exécution VPS dans ce lot. Procédure destinée au propriétaire du VPS.

## 1. Préconditions (relevé)

```sh
cd /srv/lacompta/demo
docker compose config | grep -E 'image:|ports:|LACOMPTA_ENV|DEMO_|ENVIRONMENT|DEBUG'
cat /srv/lacompta/shared/compta-ma-demo.env | sed 's/=.*/=***/' | head -30
docker ps --format '{{.Names}} {{.Image}} {{.Ports}}' | grep demo
```

Référence connue : projet `lacompta-demo`, port `127.0.0.1:8001`,
image `compta_ma-app:demo-2e6c39c`, compose principal
`/srv/lacompta/demo/docker-compose.yml`, override actif
`/srv/lacompta/demo/docker-compose.release-2e6c39c.yml`, env
`/srv/lacompta/shared/compta-ma-demo.env`.

## 2. Installation (une seule fois)

1. Copier `deploy/docker/docker-compose.demo-persist.yml` du dépôt vers
   `/srv/lacompta/demo/docker-compose.demo-persist.yml` (droits 0644).
2. Vérifier l'absence de secrets dans ce fichier (`grep -i password|secret`
   ne doit rien retourner).
3. Valider la composition sans démarrer :
   ```sh
   cd /srv/lacompta/demo
   docker compose -f docker-compose.yml -f docker-compose.release-2e6c39c.yml \
     -f docker-compose.demo-persist.yml config | grep -E 'LACOMPTA_ENV|DEMO_SEED_ENABLED|8001|ENVIRONMENT|DEBUG'
   ```
   Attendu : `LACOMPTA_ENV=demo`, `DEMO_INSTANCE_ID=lacompta-demo`,
   `DEMO_SEED_ENABLED=false`, `ENVIRONMENT=production`, `DEBUG=false`,
   `127.0.0.1:8001:8000`.

## 3. Redémarrage / déploiement durable

Toujours inclure le persist en dernier :
```sh
cd /srv/lacompta/demo
docker compose -f docker-compose.yml -f docker-compose.release-<SHA>.yml \
  -f docker-compose.demo-persist.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.release-<SHA>.yml \
  -f docker-compose.demo-persist.yml ps
docker exec lacompta-demo-app-1 printenv | grep -E 'LACOMPTA_ENV|DEMO_|ENVIRONMENT|DEBUG' | sort
curl -s http://127.0.0.1:8001/health
```

Le fichier `demo-persist` n'est jamais écrasé par les releases : les marqueurs
survivent aux futurs déploiements.

## 4. Rollback non destructif

Aucune donnée n'est détruite par ce fichier (variables + port uniquement).
Retour : `up -d` sans le `-f demo-persist.yml` (après sauvegarde), ou
restaurer le `.bak` de la commande précédente. Volumes `postgres_data` et
`media` intacts (`docker compose down` ne les supprime pas).

## 5. Interdits

- Ne jamais publier `8001` sur `0.0.0.0` ni exposer PostgreSQL.
- Ne jamais passer `DEMO_SEED_ENABLED=true` au runtime.
- Ne jamais augmenter les privilèges des rôles PostgreSQL.
- Ne jamais committer `/srv/lacompta/shared/compta-ma-demo.env`.
