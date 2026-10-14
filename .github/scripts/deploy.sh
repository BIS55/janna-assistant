#!/usr/bin/env bash
set -euo pipefail

# Validate presence without printing values. Host/user become SSH config fields.
for variable in VPS_HOST VPS_USER VPS_SSH_KEY VPS_KNOWN_HOSTS; do
  if [[ -z ${!variable:-} ]]; then
    printf 'Missing deployment setting: %s\n' "$variable" >&2
    exit 1
  fi
done
if [[ ! $VPS_HOST =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]] ||
   [[ ! $VPS_USER =~ ^[a-zA-Z_][a-zA-Z0-9_-]*$ ]]; then
  printf 'Invalid deployment host or user format\n' >&2
  exit 1
fi

umask 077
ssh_directory=$(mktemp -d /tmp/janna-deploy.XXXXXXXX)
trap 'rm -rf -- "$ssh_directory"' EXIT
printf '%s\n' "$VPS_SSH_KEY" > "$ssh_directory/key"
printf '%s\n' "$VPS_KNOWN_HOSTS" > "$ssh_directory/known_hosts"
cat > "$ssh_directory/config" <<EOF
Host production
  HostName $VPS_HOST
  User $VPS_USER
  IdentityFile $ssh_directory/key
  UserKnownHostsFile $ssh_directory/known_hosts
  StrictHostKeyChecking yes
  BatchMode yes
  IdentitiesOnly yes
  PreferredAuthentications publickey
  ConnectTimeout 20
  ServerAliveInterval 15
  ServerAliveCountMax 3
EOF
# Avoid passing secrets to child processes after creating private SSH files.
unset VPS_SSH_KEY VPS_KNOWN_HOSTS VPS_HOST VPS_USER

ssh -F "$ssh_directory/config" production \
  'set -eu; test -d /opt/janna-assistant; test -f /opt/janna-assistant/.env'

rsync --archive --compress \
  --exclude='.env' --exclude='.env.*' \
  --exclude='data' --exclude='.git' \
  --exclude='.venv/' --exclude='__pycache__/' --exclude='*.pyc' \
  -e "ssh -F $ssh_directory/config" \
  ./ production:/opt/janna-assistant/

ssh -F "$ssh_directory/config" production \
  'set -eu; cd /opt/janna-assistant; docker compose up -d --build --remove-orphans; docker compose ps'
