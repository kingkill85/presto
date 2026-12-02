# Home Assistant: weather, sun, presence, rooms and batteries.
# ha_config.py lists the entities, HA_TOKEN in secrets.py turns it on.
# Without HA on the network (no WiFi, another network) the PC's poller sends
# the states ({"type": "ha"} via herdr, herdr-plugin/ha.py); they count while
# the own client has none.

import network
import time

try:
    from secrets import HA_TOKEN
    import ha_config as HAC
    from haclient import HAClient
except ImportError:
    HA_TOKEN = None
    HAC = None

client = None  # HAClient once WiFi is up
RELAY_STALE_MS = 3 * 60 * 1000
_relay = {}  # entity_id -> {"state", "attributes"} from the PC
_relay_rx = 0
_relay_version = 0
_wlan = network.WLAN(network.STA_IF)

CONDITION_DE = {
    "sunny": "SONNIG", "clear-night": "KLAR", "partlycloudy": "TEILS BEWOELKT", "cloudy": "BEWOELKT",
    "rainy": "REGEN", "pouring": "STARKREGEN", "snowy": "SCHNEE", "snowy-rainy": "SCHNEEREGEN",
    "fog": "NEBEL", "hail": "HAGEL", "lightning": "GEWITTER", "lightning-rainy": "GEWITTER",
    "windy": "WINDIG", "windy-variant": "WINDIG", "exceptional": "UNWETTER",
}
RAIN = ("rainy", "pouring", "lightning-rainy", "snowy-rainy", "hail")
SNOW = ("snowy", "snowy-rainy")
THUNDER = ("lightning", "lightning-rainy")


def _entities():
    ids = [HAC.WEATHER, HAC.SUN, HAC.PERSON]
    for _, temp, light in HAC.ROOMS:
        ids += [e for e in (temp, light) if e]
    return ids + [e for _, e in HAC.BATTERIES]


def poll(now):
    """One small non-blocking step of the Home Assistant client per frame."""
    global client
    if not HA_TOKEN:
        return
    if client is None:
        if not _wlan.isconnected():
            return
        try:
            client = HAClient(HAC.HOST, HAC.PORT, HA_TOKEN, _entities(), gap_ms=800)
        except Exception:
            return
    client.poll(now)


def receive(msg, now):
    """States relayed by the PC (herdr.py hands them over)."""
    global _relay, _relay_rx, _relay_version
    states = msg["states"]
    if states != _relay:
        _relay = states
        _relay_version += 1
    _relay_rx = now


def _states():
    if client and client.states:
        return client.states
    if _relay and time.ticks_diff(time.ticks_ms(), _relay_rx) < RELAY_STALE_MS:
        return _relay
    return None


def ready():
    """Is there any data yet?"""
    return bool(_states())


def version():
    """Counts up whenever a state changes."""
    if client and client.states:
        return client.version
    return -2 - _relay_version if _states() else -1


def state(eid):
    states = _states()
    return states.get(eid) if states and eid else None


def weather_state():
    return state(HAC.WEATHER) if HA_TOKEN else None


def sun_state():
    return state(HAC.SUN) if HA_TOKEN else None


def person_state():
    return state(HAC.PERSON) if HA_TOKEN else None


def weather():
    """(condition, night) or (None, False) without data."""
    w, sun = weather_state(), sun_state()
    return (w["state"] if w else None), bool(sun and sun["state"] == "below_horizon")


def temperature():
    w = weather_state()
    return w["attributes"].get("temperature") if w else None


def outfit():
    """(wear, rain, breath) for the current weather: wear is "hat", "shades"
    or both joined with "+"."""
    if not weather_state():
        return "", False, False
    cond, night = weather()
    t = temperature()
    wear = []
    if (t is not None and t < 3) or cond in SNOW:
        wear.append("hat")
    if t is not None and t > 26 and not night:
        wear.append("shades")
    return "+".join(wear), cond in RAIN, t is not None and t < 5


def low_batteries():
    """["LABEL 12%", ...] for every battery below HAC.LOW_BATTERY."""
    low = []
    if not HA_TOKEN:
        return low
    for label, eid in HAC.BATTERIES:
        st = state(eid)
        try:
            level = float(st["state"]) if st else 100
        except (TypeError, ValueError):
            continue
        if level < HAC.LOW_BATTERY:
            low.append("%s %d%%" % (label, level))
    return low
