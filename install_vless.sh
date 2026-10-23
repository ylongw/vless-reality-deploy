#!/usr/bin/env bash

# Runs as root on a fresh Ubuntu VPS, with one identity and subscription
# per named device and persistent per-device byte counters.

set -euo pipefail

FORCE=false
if [ "${1:-}" = "--force" ]; then
    FORCE=true
    shift
fi

if [ "$#" -lt 5 ] || [ "$#" -gt 6 ]; then
    echo "Usage: $0 [--force] SERVER_ADDRESS SUB_PORT NODE_NAME REALITY_SNI SSH_PORT [USER_NAMES]" >&2
    exit 1
fi

SERVER_ADDRESS=$1
SUB_PORT=$2
NODE_NAME=$3
REALITY_SNI=$4
SSH_PORT=$5
USER_NAMES=${6:-owner}
TRAFFIC_SOURCE=${VLESS_TRAFFIC_SOURCE:-$(dirname "$0")/traffic_stats.py}

XRAY_BIN=/usr/local/bin/xray
XRAY_CONFIG=/usr/local/etc/xray/config.json
TOKEN_FILE=/var/lib/xray/subscription_token
SUB_DIR=/var/www/vless-sub
SUB_FILE=$SUB_DIR/clash.yaml
NGINX_SITE=/etc/nginx/sites-available/vless-sub
LOCAL_RESULT=/root/vless_subscription.txt

if [ "$(id -u)" -ne 0 ]; then
    echo "[ERROR] This installer must run as root." >&2
    exit 1
fi
if ! command -v apt-get >/dev/null 2>&1; then
    echo "[ERROR] This installer currently supports Ubuntu/Debian with apt-get." >&2
    exit 1
fi
if [[ "$SERVER_ADDRESS" =~ [[:space:]] ]] || [ -z "$SERVER_ADDRESS" ]; then
    echo "[ERROR] Invalid server address." >&2
    exit 1
fi
if [[ ! "$SUB_PORT" =~ ^[0-9]+$ ]] || [ "$SUB_PORT" -lt 1 ] || [ "$SUB_PORT" -gt 65535 ]; then
    echo "[ERROR] Invalid subscription port: $SUB_PORT" >&2
    exit 1
fi
if [[ ! "$SSH_PORT" =~ ^[0-9]+$ ]] || [ "$SSH_PORT" -lt 1 ] || [ "$SSH_PORT" -gt 65535 ]; then
    echo "[ERROR] Invalid SSH port: $SSH_PORT" >&2
    exit 1
fi
if [[ ! "$REALITY_SNI" =~ ^[A-Za-z0-9.-]+$ ]]; then
    echo "[ERROR] Invalid Reality SNI." >&2
    exit 1
fi
if [[ ! "$USER_NAMES" =~ ^[a-z0-9][a-z0-9_-]*(,[a-z0-9][a-z0-9_-]*)*$ ]]; then
    echo "[ERROR] Invalid device names." >&2
    exit 1
fi
IFS=',' read -r -a DEVICE_NAMES <<<"$USER_NAMES"
declare -A SEEN_NAMES=()
for device in "${DEVICE_NAMES[@]}"; do
    if [ "${#device}" -gt 64 ] || [ -n "${SEEN_NAMES[$device]:-}" ]; then
        echo "[ERROR] Device names must be unique and at most 64 characters." >&2
        exit 1
    fi
    SEEN_NAMES[$device]=1
done
if [ ! -f "$TRAFFIC_SOURCE" ]; then
    echo "[ERROR] Traffic helper is missing; run this installer through deploy.sh." >&2
    exit 1
fi

if [ -f "$XRAY_CONFIG" ] && [ "$FORCE" != true ]; then
    echo "[ERROR] Existing Xray config found: $XRAY_CONFIG" >&2
    echo "[ERROR] Re-run with --force only for an intentional destructive reinstall." >&2
    exit 1
fi

if [ -f "$XRAY_CONFIG" ]; then
    BACKUP_SUFFIX=$(date -u +%Y%m%dT%H%M%SZ)
    cp -p "$XRAY_CONFIG" "$XRAY_CONFIG.backup-$BACKUP_SUFFIX"
    if [ -f "$LOCAL_RESULT" ]; then
        cp -p "$LOCAL_RESULT" "$LOCAL_RESULT.backup-$BACKUP_SUFFIX"
    fi
    echo "[WARN] Previous Xray configuration backed up with suffix $BACKUP_SUFFIX."
fi

export DEBIAN_FRONTEND=noninteractive
echo "[1/7] Installing system dependencies..."
apt-get update
apt-get install -y ca-certificates curl nginx openssl python3 ufw

echo "[2/7] Enabling TCP BBR..."
cat > /etc/sysctl.d/99-vless-reality.conf <<'EOF'
net.core.default_qdisc=fq
net.ipv4.tcp_congestion_control=bbr
EOF
modprobe tcp_bbr >/dev/null 2>&1 || true
sysctl --system >/dev/null

echo "[3/7] Installing Xray Core..."
XRAY_INSTALLER=$(mktemp /tmp/xray-install.XXXXXX)
XRAY_CONFIG_NEW=$(mktemp --suffix=.json /tmp/xray-config.XXXXXX)
cleanup() {
    rm -f "$XRAY_INSTALLER" "$XRAY_CONFIG_NEW"
}
trap cleanup EXIT
curl -fsSL https://github.com/XTLS/Xray-install/raw/main/install-release.sh -o "$XRAY_INSTALLER"
bash "$XRAY_INSTALLER" install
systemctl stop xray >/dev/null 2>&1 || true

echo "[4/7] Generating per-device Reality identities..."
KEY_OUTPUT=$($XRAY_BIN x25519)
PRIVATE_KEY=$(awk '/PrivateKey/ {print $NF; exit}' <<<"$KEY_OUTPUT")
PUBLIC_KEY=$(awk '/Public|Password/ {print $NF; exit}' <<<"$KEY_OUTPUT")
SHORT_ID=$(openssl rand -hex 4)
unset KEY_OUTPUT

if [ -z "$PRIVATE_KEY" ] || [ -z "$PUBLIC_KEY" ] || [[ "$PUBLIC_KEY" == *:* ]]; then
    echo "[ERROR] Failed to generate a valid Reality key pair." >&2
    exit 1
fi

export PRIVATE_KEY PUBLIC_KEY SHORT_ID REALITY_SNI XRAY_CONFIG_NEW USER_NAMES
python3 <<'PY'
import json
import os
import uuid

config = {
    "log": {"loglevel": "warning"},
    "inbounds": [
        {
            "tag": "vless-in",
            "listen": "0.0.0.0",
            "port": 443,
            "protocol": "vless",
            "settings": {
                "clients": [
                    {
                        "id": str(uuid.uuid4()),
                        "flow": "xtls-rprx-vision",
                        "email": f"{name}@vps",
                        "level": 0,
                    }
                    for name in os.environ["USER_NAMES"].split(",")
                ],
                "decryption": "none",
            },
            "streamSettings": {
                "network": "tcp",
                "security": "reality",
                "realitySettings": {
                    "show": False,
                    "dest": f'{os.environ["REALITY_SNI"]}:443',
                    "xver": 0,
                    "serverNames": [os.environ["REALITY_SNI"]],
                    "privateKey": os.environ["PRIVATE_KEY"],
                    "shortIds": [os.environ["SHORT_ID"]],
                },
            },
        },
        {
            "tag": "api-in",
            "listen": "127.0.0.1",
            "port": 10085,
            "protocol": "dokodemo-door",
            "settings": {"address": "127.0.0.1"},
        },
    ],
    "outbounds": [{"tag": "direct", "protocol": "freedom"}],
    "stats": {},
    "policy": {"levels": {"0": {"statsUserUplink": True, "statsUserDownlink": True}}},
    "api": {"tag": "api", "services": ["StatsService"]},
    "routing": {"rules": [{"type": "field", "inboundTag": ["api-in"], "outboundTag": "api"}]},
}

with open(os.environ["XRAY_CONFIG_NEW"], "w", encoding="utf-8") as target:
    json.dump(config, target, indent=2)
PY

$XRAY_BIN run -test -config "$XRAY_CONFIG_NEW"
if ! id -u xray >/dev/null 2>&1; then
    useradd --system --no-create-home --shell /usr/sbin/nologin xray
fi
install -d -o root -g xray -m 750 /usr/local/etc/xray
install -o root -g xray -m 640 "$XRAY_CONFIG_NEW" "$XRAY_CONFIG"
install -d -m 755 /etc/systemd/system/xray.service.d
cat > /etc/systemd/system/xray.service.d/override.conf <<'EOF'
[Service]
User=xray
Group=xray
ExecStop=-+/usr/local/bin/vless-traffic collect
EOF

echo "[5/7] Creating tokenized per-device Clash/Mihomo subscriptions..."
install -d -o root -g root -m 700 /var/lib/xray
install -d -o root -g root -m 755 "$SUB_DIR"
export SERVER_ADDRESS SUB_PORT NODE_NAME SUB_DIR XRAY_CONFIG TOKEN_FILE NGINX_SITE LOCAL_RESULT
python3 <<'PY'
import json
import os
import secrets
from pathlib import Path


def quote(value):
    return json.dumps(str(value), ensure_ascii=False)


with open(os.environ["XRAY_CONFIG"], encoding="utf-8") as source:
    clients = json.load(source)["inbounds"][0]["settings"]["clients"]


def subscription(client):
    name = client["email"].removesuffix("@vps")
    node_name = os.environ["NODE_NAME"]
    if len(clients) > 1:
        node_name += f" · {name}"
    return f'''# Per-device VLESS Reality subscription
mixed-port: 7890
allow-lan: false
mode: rule
log-level: info
ipv6: false

dns:
  enable: true
  ipv6: false
  enhanced-mode: fake-ip
  fake-ip-range: 198.18.0.1/16
  default-nameserver:
    - 223.5.5.5
    - 119.29.29.29
  nameserver:
    - https://223.5.5.5/dns-query
    - https://1.1.1.1/dns-query

proxies:
  - name: {quote(node_name)}
    type: vless
    server: {quote(os.environ["SERVER_ADDRESS"])}
    port: 443
    uuid: {quote(client["id"])}
    network: tcp
    tls: true
    udp: true
    flow: xtls-rprx-vision
    servername: {quote(os.environ["REALITY_SNI"])}
    reality-opts:
      public-key: {quote(os.environ["PUBLIC_KEY"])}
      short-id: {quote(os.environ["SHORT_ID"])}
    client-fingerprint: chrome

proxy-groups:
  - name: Proxy
    type: select
    proxies:
      - {quote(node_name)}
      - DIRECT

rules:
  - GEOIP,CN,DIRECT,no-resolve
  - MATCH,Proxy
'''


def private_file(path, content):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as target:
        target.write(content)
    os.chmod(path, 0o600)


address = os.environ["SERVER_ADDRESS"]
url_host = f"[{address}]" if ":" in address else address
port = os.environ["SUB_PORT"]
locations = []
users = []
for client in clients:
    name = client["email"].removesuffix("@vps")
    token = secrets.token_hex(16)
    filename = str(Path(os.environ["SUB_DIR"]) / f"clash-{name}.yaml")
    Path(filename).write_text(subscription(client), encoding="utf-8")
    os.chmod(filename, 0o644)
    url = f"http://{url_host}:{port}/{token}"
    users.append({"name": name, "email": client["email"], "uuid": client["id"],
                  "token": token, "subscription_url": url})
    locations.append(f'''    location = /{token} {{
        alias {filename};
        default_type 'text/yaml; charset=utf-8';
        add_header Content-Disposition 'attachment; filename="clash-{name}.yaml"';
        add_header Cache-Control 'no-store' always;
    }}''')

private_file("/var/lib/xray/users.json", json.dumps(users, indent=2) + "\n")
private_file(os.environ["TOKEN_FILE"], users[0]["token"] + "\n")
private_file(os.environ["LOCAL_RESULT"], "".join(f'{u["name"]}: {u["subscription_url"]}\n' for u in users))
nginx = f'''server {{
    listen {port};
    listen [::]:{port};
    server_name _;

{chr(10).join(locations)}

    location / {{
        return 404;
    }}
}}
'''
private_file(os.environ["NGINX_SITE"], nginx)
PY

rm -f \
    /etc/nginx/sites-enabled/default \
    /etc/nginx/sites-enabled/clash-sub \
    /etc/nginx/sites-enabled/single-sub
ln -sfn "$NGINX_SITE" /etc/nginx/sites-enabled/vless-sub
nginx -t

echo "[6/7] Enabling services and firewall..."
install -o root -g root -m 755 "$TRAFFIC_SOURCE" /usr/local/bin/vless-traffic
cat > /etc/systemd/system/vless-traffic.service <<'EOF'
[Unit]
Description=Persist Xray per-device traffic counters
After=xray.service

[Service]
Type=oneshot
UMask=0077
ExecStart=/usr/local/bin/vless-traffic collect
EOF
cat > /etc/systemd/system/vless-traffic.timer <<'EOF'
[Unit]
Description=Sample Xray device traffic every minute

[Timer]
OnBootSec=30s
OnUnitActiveSec=60s
AccuracySec=1s
Unit=vless-traffic.service

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable xray nginx >/dev/null
systemctl restart xray
systemctl restart nginx
systemctl enable --now vless-traffic.timer >/dev/null
systemctl start vless-traffic.service

ufw allow "$SSH_PORT/tcp" >/dev/null
ufw allow 443/tcp >/dev/null
ufw allow "$SUB_PORT/tcp" >/dev/null
ufw --force enable >/dev/null

if [ "$(systemctl is-active xray)" != "active" ]; then
    echo "[ERROR] Xray failed to start. Run: journalctl -u xray -n 50" >&2
    exit 1
fi
if [ "$(systemctl is-active nginx)" != "active" ]; then
    echo "[ERROR] Nginx failed to start. Run: journalctl -u nginx -n 50" >&2
    exit 1
fi

echo "[7/7] Verifying each local subscription endpoint..."
python3 <<'PY'
import json
import os
import urllib.request

users = json.load(open("/var/lib/xray/users.json", encoding="utf-8"))
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
for user in users:
    url = f'http://127.0.0.1:{os.environ["SUB_PORT"]}/{user["token"]}'
    with opener.open(url, timeout=10) as response:
        assert response.status == 200
        assert user["uuid"] in response.read().decode()
    print(f'[OK] Subscription verified for {user["name"]}.')
PY

echo "[OK] Xray Reality is active on TCP 443."
echo "[OK] ${#DEVICE_NAMES[@]} device identities and subscriptions were created."
echo "[OK] Traffic counters are persisted every minute and before normal Xray stops."
echo "[OK] Full URLs are stored root-only at $LOCAL_RESULT."
