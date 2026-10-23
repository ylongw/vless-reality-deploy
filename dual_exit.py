"""Build two fixed exits while retaining existing device identities and URLs."""

import base64
import copy
import json
import re
import uuid
from urllib.parse import quote, urlencode


EU_TAG = "europe-via-hosteons"
BLOCK_TAG = "dual-exit-block"


def dumps(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def eu_email(name):
    return f"{name}+eu@vps"


def build_primary(original, users, relay):
    """Route by authenticated identity, never by target geography or availability."""
    config = copy.deepcopy(original)
    inbound = next(i for i in config["inbounds"] if i.get("tag") == "vless-in")
    if inbound["protocol"] != "vless" or inbound["streamSettings"]["security"] != "reality":
        raise ValueError("Expected the existing VLESS Reality vless-in inbound")
    clients = {c["email"]: c for c in inbound["settings"]["clients"]}
    updated_users = copy.deepcopy(users)
    for user in updated_users:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", user["name"]):
            raise ValueError("Invalid device name")
        if clients.get(user["email"], {}).get("id") != user["uuid"]:
            raise ValueError("Stored device identity does not match live Xray")
        if not re.fullmatch(r"[a-f0-9]{32}", user["token"]):
            raise ValueError("Unexpected subscription token format")
        email = eu_email(user["name"])
        existing = clients.get(email)
        user["eu_uuid"] = user.get("eu_uuid") or (existing or {}).get("id") or str(uuid.uuid4())
        user["eu_email"] = email
        if existing and existing["id"] != user["eu_uuid"]:
            raise ValueError("European identity mismatch")
        clients[email] = {"id": user["eu_uuid"], "email": email,
                          "flow": "xtls-rprx-vision", "level": 0}
    inbound["settings"]["clients"] = list(clients.values())
    known = {u[k] for u in updated_users for k in ("email", "eu_email")}
    if set(clients) != known:
        raise ValueError("Unmanaged identities found; refusing to change their routing")
    direct = next(o for o in config["outbounds"] if o.get("tag") == "direct")
    if any(o.get("tag") not in {"direct", EU_TAG, BLOCK_TAG} for o in config["outbounds"]):
        raise ValueError("Unmanaged outbound found; refusing to overwrite it")
    if direct["protocol"] != "freedom":
        raise ValueError("Expected the existing direct freedom outbound")
    config["outbounds"] = [
        {"tag": BLOCK_TAG, "protocol": "blackhole"}, direct,
        vless_outbound(EU_TAG, relay["address"], relay["port"], relay["uuid"],
                       relay["public_key"], relay["sni"], relay["short_id"]),
    ]
    # Keep only the known API rule. Unexpected custom rules require inspection.
    old_rules = config.get("routing", {}).get("rules", [])
    managed = {"dual-eu", "dual-us", "dual-deny"}
    api_rules = []
    for rule in old_rules:
        if rule.get("ruleTag") in managed:
            continue
        if rule.get("inboundTag") == ["api-in"] and rule.get("outboundTag") == "api":
            api_rules.append(rule)
        else:
            raise ValueError("Unmanaged routing rule found; refusing to overwrite it")
    config["routing"] = {"domainStrategy": "AsIs", "rules": api_rules + [
        {"type": "field", "ruleTag": "dual-eu", "inboundTag": ["vless-in"],
         "user": [u["eu_email"] for u in updated_users], "outboundTag": EU_TAG},
        {"type": "field", "ruleTag": "dual-us", "inboundTag": ["vless-in"],
         "user": [u["email"] for u in updated_users], "outboundTag": "direct"},
        {"type": "field", "ruleTag": "dual-deny", "network": "tcp,udp",
         "outboundTag": BLOCK_TAG},
    ]}
    return config, updated_users


def vless_outbound(tag, address, port, identity, public_key, sni, short_id):
    return {"tag": tag, "protocol": "vless", "settings": {"vnext": [{
        "address": address, "port": int(port), "users": [{"id": identity,
        "encryption": "none", "flow": "xtls-rprx-vision"}]}]},
        "streamSettings": {"network": "tcp", "security": "reality", "realitySettings": {
            "fingerprint": "chrome", "serverName": sni,
            "publicKey": public_key, "shortId": short_id}}, "mux": {"enabled": False}}


def build_europe(relay):
    return {
        "log": {"loglevel": "warning"},
        "inbounds": [{"tag": "bwg-relay", "listen": "0.0.0.0", "port": relay["port"],
            "protocol": "vless", "settings": {"decryption": "none", "clients": [{
                "id": relay["uuid"], "email": "bwg-relay", "flow": "xtls-rprx-vision"}]},
            "streamSettings": {"network": "tcp", "security": "reality", "realitySettings": {
                "show": False, "dest": relay["sni"] + ":443", "serverNames": [relay["sni"]],
                "privateKey": relay["private_key"], "shortIds": [relay["short_id"]]}}}],
        "outbounds": [{"tag": "eu-direct", "protocol": "freedom", "settings": {"domainStrategy": "UseIPv4"}},
                      {"tag": "block", "protocol": "blackhole"}],
        "routing": {"domainStrategy": "AsIs", "rules": [
            {"type": "field", "ip": ["geoip:private"], "outboundTag": "block"}]},
    }


def node_names(user):
    return [f"US Direct - {user['name']}", f"EU Frankfurt via US - {user['name']}"]


def subscription_nodes(user, entry):
    return [{"name": label, "type": "vless", "server": entry["address"],
             "port": entry["port"], "uuid": identity, "network": "tcp", "tls": True,
             "udp": True, "flow": "xtls-rprx-vision", "servername": entry["sni"],
             "reality-opts": {"public-key": entry["public_key"], "short-id": entry["short_id"]},
             "client-fingerprint": "chrome"}
            for label, identity in zip(node_names(user), [user["uuid"], user["eu_uuid"]])]


def shadowrocket_subscription(user, entry):
    host = f"[{entry['address']}]" if ":" in entry["address"] else entry["address"]
    params = urlencode({"encryption": "none", "security": "reality", "type": "tcp",
                        "flow": "xtls-rprx-vision", "sni": entry["sni"], "fp": "chrome",
                        "pbk": entry["public_key"], "sid": entry["short_id"]})
    links = [f"vless://{identity}@{host}:{entry['port']}?{params}#{quote(label, safe='')}"
             for label, identity in zip(node_names(user), [user["uuid"], user["eu_uuid"]])]
    return base64.b64encode(("\n".join(links) + "\n").encode()).decode() + "\n"


def clash_subscription(user, entry):
    # JSON is valid YAML; no YAML dependency is needed for generation or validation.
    names = node_names(user)
    return dumps({"mixed-port": 7890, "allow-lan": False, "mode": "rule", "log-level": "info",
        "ipv6": False, "dns": {"enable": True, "ipv6": False, "enhanced-mode": "fake-ip",
            "fake-ip-range": "198.18.0.1/16", "default-nameserver": ["223.5.5.5", "119.29.29.29"],
            "nameserver": ["https://1.1.1.1/dns-query#Proxy"],
            "direct-nameserver": ["https://223.5.5.5/dns-query"], "direct-nameserver-follow-policy": False},
        "proxies": subscription_nodes(user, entry),
        "proxy-groups": [{"name": "Proxy", "type": "select", "proxies": names}],
        "rules": ["GEOIP,CN,DIRECT", "MATCH,Proxy"]})


def nginx_site(users, port):
    locations = []
    for user in users:
        token, name = user["token"], user["name"]
        for suffix, filename, mime in [
            ("", f"sub-{name}.$dual_sub_ext", "$dual_sub_type"),
            ("/shadowrocket", f"sub-{name}.txt", "'text/plain; charset=utf-8'"),
            ("/clash", f"sub-{name}.yaml", "'text/yaml; charset=utf-8'"),
        ]:
            locations.append(f'''    location = /{token}{suffix} {{
        alias /var/www/vless-sub/{filename};
        default_type {mime};
        add_header Cache-Control "no-store" always;
        add_header profile-update-interval "24";
    }}''')
    return '''map "$arg_format:$http_user_agent" $dual_sub_ext {
    default yaml;
    ~*^shadowrocket: txt;
    ~*^clash: yaml;
    ~*^[^:]*:.*Shadowrocket txt;
}
map $dual_sub_ext $dual_sub_type {
    default 'text/yaml; charset=utf-8';
    txt 'text/plain; charset=utf-8';
}
''' + f'''server {{
    listen {int(port)};
    listen [::]:{int(port)};
    server_name _;
{chr(10).join(locations)}
    location / {{ return 404; }}
}}
'''
