#!/usr/bin/env bash
# Push the current code (and source caches fetched from a non-blocked network) to the EC2 demo and restart it.
#   ./deploy/redeploy.sh
# Requires ~/.ssh/acuifero-key.pem (created at deploy time).
set -euo pipefail
HOST="${ACUIFERO_HOST:-54.204.133.101}"
KEY="${ACUIFERO_KEY:-$HOME/.ssh/acuifero-key.pem}"
cd "$(dirname "$0")/.."

TMP=$(mktemp -d)
# CFE and CONAGUA block AWS data-centre addresses, so ship the last values fetched from here.
# They are reported as "cached" for 24 h and "stale" (with the fetch time) after that.
SEED=$(cd results/cache 2>/dev/null && ls cfe_[0-9]*.json aquifers.json 2>/dev/null | sed 's#^#results/cache/#' || true)
tar --exclude='__pycache__' -czf "$TMP/acuifero.tgz" backend frontend data requirements.txt \
    results/benchmark.json $( [ -f results/sv1_cache.json ] && echo results/sv1_cache.json ) $SEED
scp -i "$KEY" -q "$TMP/acuifero.tgz" "ec2-user@$HOST:/tmp/acuifero.tgz"
ssh -i "$KEY" "ec2-user@$HOST" 'set -e
  sudo tar xzf /tmp/acuifero.tgz -C /opt/acuifero && rm /tmp/acuifero.tgz
  sudo bash -c "cd /opt/acuifero && UV_CACHE_DIR=/opt/uv-cache UV_PYTHON_INSTALL_DIR=/opt/uv-python \
       /usr/local/bin/uv pip install --quiet --python /opt/acuifero/.venv/bin/python -r requirements.txt"
  sudo chown -R acuifero:acuifero /opt/acuifero
  sudo systemctl restart acuifero && sleep 2 && systemctl is-active acuifero'
rm -rf "$TMP"
echo "Deployed → https://${HOST//./-}.sslip.io"
