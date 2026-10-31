#!/bin/sh
# Starts the test sshd in Docker, adds the alias `acadus-test-sshd` to ~/.ssh/config (once), and prints how to run the tests.
# Stop it with: docker rm -f acadus-test-sshd
set -e
here=$(cd "$(dirname "$0")" && pwd)
port=${ACADUS_EXP_SSHD_PORT:-2222}
key=$HOME/.ssh/acadus_test_sshd
mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
[ -f "$key" ] || ssh-keygen -q -t ed25519 -N '' -f "$key"
docker build -q -t acadus-test-sshd "$here" >/dev/null
docker rm -f acadus-test-sshd >/dev/null 2>&1 || true
docker run -d --name acadus-test-sshd -p "127.0.0.1:$port:22" -e ACADUS_AUTHORIZED_KEY="$(cat "$key.pub")" acadus-test-sshd >/dev/null
if ! grep -q '^Host acadus-test-sshd$' "$HOME/.ssh/config" 2>/dev/null; then
  cat >> "$HOME/.ssh/config" <<EOF

Host acadus-test-sshd
  HostName 127.0.0.1
  Port $port
  User tester
  IdentityFile $key
  IdentitiesOnly yes
  StrictHostKeyChecking no
  UserKnownHostsFile /dev/null
  LogLevel ERROR
EOF
fi
for _ in $(seq 1 30); do
  ssh -o BatchMode=yes -o ConnectTimeout=3 acadus-test-sshd true 2>/dev/null && break
  sleep 1
done
ssh -o BatchMode=yes acadus-test-sshd 'python3 --version && rsync --version | head -1 && git --version'
echo "run the tests with: ACADUS_EXP_SSH_ALIAS=acadus-test-sshd pytest -m ssh"
