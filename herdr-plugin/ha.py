"""Home Assistant states for a Presto that can't reach HA itself (no WiFi,
or a network without the HA server): the poller fetches them over HTTPS and
sends {"type": "ha", "states": {entity: {"state", "attributes"}}}, over USB
or UDP. The device uses them while its own HA client has no data.

Config: ha.json in the plugin config dir (keep it out of git, it holds the
token): {"url": "https://ha.example.org", "token": "...", "entities": [...]}
with the entities of the device's ha_config.py.
"""

import json
import os
import urllib.request

# the attributes the Presto shows, everything else stays home
KEEP = ("temperature", "humidity", "wind_speed", "current_temperature", "hvac_action", "elevation")


def config():
    folder = os.environ.get("HERDR_PLUGIN_CONFIG_DIR") or os.path.dirname(os.path.abspath(__file__))
    try:
        with open(os.path.join(folder, "ha.json")) as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return None
    return cfg if cfg.get("url") and cfg.get("token") and cfg.get("entities") else None


def collect(source, cfg):
    """The message with the configured entities' states (one request)."""
    req = urllib.request.Request(cfg["url"].rstrip("/") + "/api/states",
                                 # Cloudflare in front of HA blocks Python-urllib's own agent (error 1010)
                                 headers={"Authorization": "Bearer " + cfg["token"], "User-Agent": "presto-poller/1.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        everything = json.load(r)
    wanted = set(cfg["entities"])
    states = {}
    for st in everything:
        if st.get("entity_id") in wanted:
            attrs = st.get("attributes", {})
            states[st["entity_id"]] = {"state": st.get("state"),
                                       "attributes": {k: attrs[k] for k in KEEP if k in attrs}}
    return {"type": "ha", "src": source, "states": states}


if __name__ == "__main__":
    cfg = config()
    if not cfg:
        raise SystemExit("no ha.json")
    msg = collect("test", cfg)
    print(len(json.dumps(msg, separators=(",", ":"))), "bytes,", len(msg["states"]), "of", len(cfg["entities"]), "entities")
    print(sorted({k for s in msg["states"].values() for k in s["attributes"]}))
