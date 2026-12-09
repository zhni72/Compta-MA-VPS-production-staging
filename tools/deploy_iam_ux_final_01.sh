#!/usr/bin/env bash
# LAC-IAM-UX-FINAL-01: run from the exact, published release file with stdin closed.
set -Eeuo pipefail
umask 077

sha=${1:?RELEASE_SHA_REQUIRED}
[[ $sha =~ ^[0-9a-f]{40}$ ]] || { echo 'HOLD: SHA_INVALID'; exit 1; }
short=${sha:0:7}
parent=209ee58f83e34e77e5d3ef74bf4f0cc423546537
oldimage=compta_ma-app:demo-209ee58
image=compta_ma-app:demo-$short
branch=release/lac-core-01
base=/srv/lacompta/demo
wrapper=/usr/local/sbin/lacompta-demo-compose
release=/srv/lacompta/releases/demo-$short
override=$base/docker-compose.release-$short.yml
app=lacompta-demo-app-1
db=lacompta-demo-db-1
live=compta-ma-app-1
backup=/srv/lacompta/backups/demo/LAC-IAM-UX-FINAL-01-$(date -u +%Y%m%d-%H%M%S)
[[ $(id -u) == 0 ]] || { echo 'HOLD: ROOT_REQUIRED'; exit 1; }
mkdir -m 700 "$backup"
exec > >(tee -a "$backup/rapport.txt") 2>&1
exec 9>/run/lock/lacompta-iam-rbac-deploy.lock
flock -n 9 || { echo 'HOLD: DEPLOY_LOCK_BUSY'; exit 1; }
changed=0
phase=PRECONDITIONS
candidate=$backup/wrapper.candidate

fail() { echo "ERROR=$1"; exit 1; }
healthy() {
    local name=$1 i status
    for ((i=0;i<60;i++)); do
        status=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$name" 2>/dev/null || true)
        [[ $status == healthy ]] && return 0
        sleep 2
    done
    return 1
}
http_health() {
    curl --fail --silent --show-error --max-time 10 --resolve demo.lacompta.ma:443:127.0.0.1 https://demo.lacompta.ma/health | python3 -c 'import sys,json; x=json.load(sys.stdin); assert x["status"]=="ok" and x["database"]=="postgresql"'
}
finish() {
    local rc=$?
    trap - EXIT
    set +e
    rm -f "$backup/config.before.json" "$backup/config.candidate.json" "$backup/runtime.before.json"
    if (( rc != 0 )); then
        echo "FAILED_PHASE=$phase"
        if (( changed == 1 )); then
            echo 'ROLLBACK=START'
            if cp -p "$backup/wrapper.before" "$wrapper.rollback.$$" && mv -f "$wrapper.rollback.$$" "$wrapper" && "$wrapper" up -d --no-deps --no-build --force-recreate app </dev/null && healthy "$app" && [[ $(docker inspect -f '{{.Config.Image}}' "$app") == "$oldimage" ]] && http_health; then
                echo 'ROLLBACK=PASS_OLD_RELEASE_RESTORED'
            else
                echo 'ROLLBACK=HOLD_MANUAL_REQUIRED'
            fi
        else
            echo 'ACTIVE_RELEASE=UNCHANGED_BY_SCRIPT'
        fi
        echo 'LAC_IAM_UX_FINAL_DEMO=HOLD'
    fi
    echo "REPORT=$backup/rapport.txt"
    exit "$rc"
}
trap finish EXIT

[[ -f $wrapper && ! -L $wrapper ]] || fail WRAPPER_UNEXPECTED
[[ -d $release/.git && ! -e $override ]] || fail TARGET_ARTIFACT_UNEXPECTED
[[ $(runuser -u adminlacompta -- git -C "$release" rev-parse HEAD) == "$sha" ]] || fail RELEASE_SHA
[[ $(runuser -u adminlacompta -- git -C "$release" rev-parse HEAD^ ) == "$parent" ]] || fail RELEASE_PARENT
[[ -z $(runuser -u adminlacompta -- git -C "$release" status --porcelain) ]] || fail RELEASE_TREE_NOT_CLEAN
if docker image inspect "$image" >/dev/null 2>&1; then fail TARGET_IMAGE_ALREADY_EXISTS; fi
[[ $(docker inspect -f '{{.Id}}' "$("$wrapper" ps -q app)") == $(docker inspect -f '{{.Id}}' "$app") ]] || fail APP_SCOPE
[[ $(docker inspect -f '{{.Id}}' "$("$wrapper" ps -q db)") == $(docker inspect -f '{{.Id}}' "$db") ]] || fail DB_SCOPE
[[ $(docker inspect -f '{{.Config.Image}}' "$app") == "$oldimage" ]] || fail ACTIVE_IMAGE
[[ $(docker inspect -f '{{.State.Health.Status}}' "$app") == healthy ]] || fail OLD_APP_HEALTH
[[ $(docker inspect -f '{{.State.Running}}' "$db") == true ]] || fail DB_NOT_RUNNING
[[ $(docker inspect -f '{{.State.Running}}' "$live") == true ]] || fail LIVE_NOT_RUNNING
live_before=$(docker inspect -f '{{.Id}} {{.State.StartedAt}}' "$live")
db_before=$(docker inspect -f '{{.Id}} {{.State.StartedAt}}' "$db")
media_before=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/app/media"}}{{.Type}}:{{.Name}}:{{.Source}}{{end}}{{end}}' "$app")
[[ $media_before == volume:lacompta-demo_media:* ]] || fail MEDIA_SCOPE
cp -p "$wrapper" "$backup/wrapper.before"
"$wrapper" config --format json > "$backup/config.before.json"
# Do not print resolved configuration: it may contain secrets.
docker inspect "$app" > "$backup/runtime.before.json"
python3 - "$backup/config.before.json" "$oldimage" "$backup/runtime.before.json" <<'PY'
import json,sys
c=json.load(open(sys.argv[1])); s=c['services']; a=s['app']; e=a['environment']
assert c['name']=='lacompta-demo'
assert a['image']==sys.argv[2] and s['migrate']['image']==sys.argv[2]
assert e['LACOMPTA_ENV']=='demo' and e['DEMO_INSTANCE_ID']=='lacompta-demo'
assert str(e['DEMO_SEED_ENABLED']).lower()=='false'
assert str(e['PUBLIC_FORMATION_ENABLED']).lower()=='false'
assert str(e['LIVE_SIGNUP_ENABLED']).lower()=='false'
assert str(e['PUBLIC_SIGNUP_COMPANY_IDS'])=='1'
assert e['ADMIN_NOTIFICATION_EMAIL']=='admin@lacompta.ma'
assert str(e['MFA_REQUIRED_ALL']).lower()=='true'
runtime=dict(x.split('=',1) for x in json.load(open(sys.argv[3]))[0]['Config']['Env'])
assert all(runtime.get(k)==str(v) for k,v in e.items() if v is not None), 'ACTIVE_RUNTIME_CONFIG_DIVERGENCE'
print('ACTIVE_COMPOSE_SCOPE=PASS')
PY

auto_files=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$app")
[[ $auto_files == "$base/"* && $auto_files == *"$base/docker-compose.release-209ee58.yml" ]] || fail ACTIVE_COMPOSE_FILES

rm -f "$backup/runtime.before.json"
echo 'ACTIVE_RELEASE=209ee58'
phase=BUILD
docker build --label "org.opencontainers.image.revision=$sha" -t "$image" "$release"
[[ $(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image") == "$sha" ]] || fail IMAGE_REVISION
image_id=$(docker image inspect -f '{{.Id}}' "$image")
echo 'BUILD=PASS'

phase=COMPOSE_CANDIDATE
cat > "$override" <<EOF
services:
  app:
    image: $image
  migrate:
    image: $image
EOF
# Reuse all existing arguments and env-file, not a reconstructed wrapper.
python3 - "$wrapper" "$candidate" "$override" <<'PY'
import pathlib,sys,shlex
src,dst,override=sys.argv[1:]; s=pathlib.Path(src).read_text()
assert s.count('"$@"')==1, 'WRAPPER_ARGUMENT_LAYOUT_UNEXPECTED'
pathlib.Path(dst).write_text(s.replace('"$@"','-f '+shlex.quote(override)+' "$@"'))
PY
chmod --reference="$wrapper" "$candidate"
bash -n "$candidate"
"$candidate" config --format json > "$backup/config.candidate.json"
python3 - "$backup/config.before.json" "$backup/config.candidate.json" "$image" <<'PY'
import json,sys
old,new=[json.load(open(p)) for p in sys.argv[1:3]]
for name in ('app','migrate'):
    old['services'][name]['image']=sys.argv[3]
assert old==new, 'UNEXPECTED_COMPOSE_CHANGE'
print('COMPOSE_DIFF=ONLY_IMAGE_PASS')
PY
rm -f "$backup/config.before.json" "$backup/config.candidate.json"

phase=CANDIDATE_READ_ONLY
db_ips=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{if .IPAddress}}{{.IPAddress}} {{end}}{{end}}' "$db")
[[ -n $db_ips ]] || fail DB_IP_MISSING
db_name=$(docker exec "$db" sh -c 'printf "%s" "$POSTGRES_DB"')
[[ -n $db_name ]] || fail DB_NAME_MISSING
"$candidate" run --rm --no-deps -T --entrypoint python app - "$db_ips" "$db_name" <<'PY'
import os,sys
from sqlalchemy import text
from app.core.config import settings
from app.db.session import engine
assert settings.is_demo and not settings.is_sqlite
assert settings.mfa_required_all and settings.mfa_required_privileged
assert settings.mfa_encryption_key
assert not settings.public_formation_enabled and not settings.live_signup_enabled
assert settings.public_company_allowlist==frozenset({1})
assert settings.admin_notification_email=='admin@lacompta.ma'
assert not settings.mail_simulation
assert settings.public_base_url.rstrip('/')=='https://demo.lacompta.ma'
assert os.environ.get('DEMO_SEED_ENABLED','').lower()=='false'
with engine.connect() as c:
    c.execute(text('SET TRANSACTION READ ONLY'))
    assert c.execute(text('SELECT host(inet_server_addr())')).scalar_one() in sys.argv[1].split()
    assert c.execute(text('SELECT current_database()')).scalar_one()==sys.argv[2]
    assert c.execute(text('SELECT version_num FROM alembic_version')).scalar_one()=='f1a2b3c4d5e6'
    assert c.execute(text('SELECT name FROM companies WHERE id=1')).scalar_one()=='SOCIETE RECETTE MAROC SARL AU'
    c.rollback()
print('CANDIDATE_READ_ONLY=PASS')
print('MFA_REQUIRED_ALL=TRUE')
PY

phase=BACKUP
changed=1
"$wrapper" stop app </dev/null
docker exec "$db" sh -c 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$backup/demo-before.dump"
docker exec -i "$db" pg_restore --list < "$backup/demo-before.dump" > "$backup/demo-before.contents"
[[ -s $backup/demo-before.dump && -s $backup/demo-before.contents ]] || fail DUMP_EMPTY
docker run --rm --network none --user 0:0 --volumes-from "$app":ro --entrypoint tar "$oldimage" -C /app/media -cf - . > "$backup/media-before.tar"
tar -tf "$backup/media-before.tar" >/dev/null
(cd "$backup"; sha256sum demo-before.dump media-before.tar wrapper.before > SHA256SUMS; sha256sum -c SHA256SUMS)
echo 'DEMO_BACKUP=PASS'

phase=SWITCH
cp -p "$candidate" "$wrapper.next.$$"
mv -f "$wrapper.next.$$" "$wrapper"
"$wrapper" up -d --no-deps --no-build --force-recreate app </dev/null
healthy "$app" || fail CANDIDATE_HEALTH
[[ $(docker inspect -f '{{.Image}}' "$app") == "$image_id" ]] || fail ACTIVE_IMAGE_IDENTITY
[[ $(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$app") == "$auto_files,$override" ]] || fail ACTIVE_COMPOSE_SCOPE
[[ $(docker inspect -f '{{.Id}} {{.State.StartedAt}}' "$db") == "$db_before" ]] || fail DATABASE_CONTAINER_CHANGED
[[ $(docker inspect -f '{{.Id}} {{.State.StartedAt}}' "$live") == "$live_before" ]] || fail LIVE_CONTAINER_CHANGED
[[ $(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/app/media"}}{{.Type}}:{{.Name}}:{{.Source}}{{end}}{{end}}' "$app") == "$media_before" ]] || fail MEDIA_CHANGED
"$wrapper" exec -T app python -c 'from app.core.config import settings; assert settings.is_demo and settings.mfa_required_all and settings.mfa_required_privileged; print("ACTIVE_MFA_ALL=PASS")' </dev/null
http_health || fail HTTP_HEALTH
code=$(curl -sS --max-time 10 --resolve demo.lacompta.ma:443:127.0.0.1 -o /dev/null -w '%{http_code}' https://demo.lacompta.ma/connexion)
[[ $code == 200 ]] || fail HTTPS_LOGIN
changed=0
echo 'CANDIDATE_HEALTH=PASS'
echo 'IMAGE_IDENTITY=PASS'
echo 'POSTGRES_CONTAINER_PRESERVATION=PASS'
echo 'LIVE_PRESERVATION=PASS'
echo 'MEDIA_MOUNT_PRESERVATION=PASS'
echo 'HTTP_HEALTH=PASS'
echo 'HTTPS_LOGIN_LOCAL=200'
echo 'MIGRATION=NOT_EXECUTED'
echo 'SEED=NOT_EXECUTED'
echo "RELEASE_SHA=$sha"
echo 'LAC_IAM_UX_FINAL_DEMO=PASS'
echo 'PUBLIC_ACCEPTANCE=HOLD'
