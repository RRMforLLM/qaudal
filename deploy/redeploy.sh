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
# Each relayed file gets a "_relay" block, so the app labels it "relayed" with the time it was fetched here.
mkdir -p "$TMP/stage/results/cache"
python3 - "$TMP/stage/results/cache" <<'PY'
import json, sys, glob, os, datetime
out = sys.argv[1]
for f in glob.glob("results/cache/cfe_[0-9]*.json") + glob.glob("results/cache/aquifers.json"):
    d = json.load(open(f))
    if isinstance(d, dict) and "_relay" not in d:
        t = datetime.datetime.fromtimestamp(os.path.getmtime(f)).astimezone().isoformat(timespec="minutes")
        d["_relay"] = {"fetched_at": t, "by": "owner's network (the server's requests are blocked)"}
    json.dump(d, open(os.path.join(out, os.path.basename(f)), "w"))
PY
tar --exclude='__pycache__' -czf "$TMP/acuifero.tgz" backend frontend data requirements.txt \
    results/benchmark.json $( [ -f results/sv1_cache.json ] && echo results/sv1_cache.json ) \
    -C "$TMP/stage" results/cache
scp -i "$KEY" -q "$TMP/acuifero.tgz" "ec2-user@$HOST:/tmp/acuifero.tgz"
# Secrets (e.g. GEMINI_API_KEY) go from the local, git-ignored .env to the server, readable only by the app user.
if [ -f .env ]; then
  scp -i "$KEY" -q .env "ec2-user@$HOST:/tmp/acuifero.env"
  ssh -i "$KEY" "ec2-user@$HOST" 'sudo install -m 600 -o acuifero -g acuifero /tmp/acuifero.env /opt/acuifero/.env && rm /tmp/acuifero.env'
fi
ssh -i "$KEY" "ec2-user@$HOST" 'set -e
  sudo tar xzf /tmp/acuifero.tgz -C /opt/acuifero && rm /tmp/acuifero.tgz
  sudo bash -c "cd /opt/acuifero && UV_CACHE_DIR=/opt/uv-cache UV_PYTHON_INSTALL_DIR=/opt/uv-python \
       /usr/local/bin/uv pip install --quiet --python /opt/acuifero/.venv/bin/python -r requirements.txt"
  sudo chown -R acuifero:acuifero /opt/acuifero
  sudo systemctl restart acuifero && sleep 2 && systemctl is-active acuifero'
rm -rf "$TMP"
echo "Deployed → https://${HOST//./-}.sslip.io"
