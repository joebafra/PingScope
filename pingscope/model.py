"""Target validation and address helpers."""
import ipaddress
import re

# A Telegram chat: a number (users, groups: -123…, supergroups and channels: -100…) or @name of a public channel,
# optionally with ":<topic id>" for a topic in a group with topics ("-1001234567890:5")
CHAT_ID_RE = r"(?:-?\d{3,20}|@[A-Za-z]\w{4,31})(?::\d{1,10})?"

FAMILY_MODES = {
    "auto": "IPv4 + IPv6",
    "ipv4": "IPv4 only",
    "ipv6": "IPv6 only",
}
DNS_TYPES = ["A", "AAAA", "NS", "SOA", "MX", "TXT", "CNAME", "PTR"]
START_OFFSETS = ("", "start", "random")  # '' = the global "When targets are measured" setting

_HOST_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?\.)*[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?\.?$", re.I)


def ip_version(s):
    try:
        return ipaddress.ip_address(str(s).strip().strip("[]")).version
    except ValueError:
        return None


def norm_ip(s):
    return str(ipaddress.ip_address(str(s).strip().strip("[]").split("%")[0]))


def is_hostname(s):
    s = str(s or "").strip()
    return bool(s) and ip_version(s) is None and bool(_HOST_RE.match(s))


def norm_host(s):
    s = str(s or "").strip().strip("[]")
    if not s:
        return ""
    if ip_version(s):
        return norm_ip(s)
    return s.lower().rstrip(".")


class ValidationError(ValueError):
    def __init__(self, errors):
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))
        self.errors = errors


def clean_target(data, probes):
    """Normalize a target dict from the admin form or an import. Raises ValidationError."""
    err = {}
    t = {}
    t["name"] = str(data.get("name") or "").strip()[:200]
    t["probe"] = str(data.get("probe") or "ping").strip().lower()
    t["host"] = norm_host(data.get("host"))
    t["host_v6"] = norm_host(data.get("host_v6"))
    t["families"] = str(data.get("families") or "auto").strip().lower()
    t["dns_query"] = str(data.get("dns_query") or "").strip().rstrip(".")[:253] if data.get("dns_query") else ""
    t["dns_type"] = str(data.get("dns_type") or "A").strip().upper()
    t["note"] = str(data.get("note") or "").strip()[:1000]
    # label: shown in alerts and, for logged-in users, on the dashboard (e.g. the customer); never to visitors
    t["label"] = " ".join(str(data.get("label") or "").split())[:80]
    t["mtr"] = bool(data.get("mtr", True))
    t["enabled"] = bool(data.get("enabled", True))
    t["alert_skip"] = bool(data.get("alert_skip", False))
    t["hide_address"] = bool(data.get("hide_address", False))
    ids = [x for x in re.split(r"[\s,;]+", str(data.get("alert_chat_ids") or "").strip()) if x]
    bad = [x for x in ids if not re.fullmatch(CHAT_ID_RE, x)]
    if bad:
        err["alert_chat_ids"] = f"Not a Telegram chat ID: {', '.join(bad[:3])} (use numbers like 123456789 or -100123…, or -100123…:5 for a topic)"
    t["alert_chat_ids"] = ", ".join(dict.fromkeys(ids))[:500]
    ar = str(data.get("alert_rounds") if data.get("alert_rounds") is not None else "").strip()
    t["alert_rounds"] = None
    if ar:
        if not ar.isdigit() or not 1 <= int(ar) <= 60:
            err["alert_rounds"] = "must be a whole number from 1 to 60, or empty"
        else:
            t["alert_rounds"] = int(ar)
    # optional numbers; None = use the global setting
    limits = {"port": (1, 65535), "count": (1, 100), "spacing_ms": (100, 10000), "timeout_ms": (100, 10000),
              "packet_size": (12, 1452), "measure_every": (1, 60), "dns_tries": (1, 3)}
    for k, (lo, hi) in limits.items():
        v = data.get(k)
        if v in (None, ""):
            t[k] = None
            continue
        try:
            t[k] = int(v)
        except (TypeError, ValueError):
            err[k] = "must be a whole number"
            t[k] = None
            continue
        if not lo <= t[k] <= hi:
            err[k] = f"must be between {lo} and {hi}"
    # DNS over UDP (default), TCP, DoT (TLS), DoH (HTTPS) or DoQ (QUIC); dns_endpoint: server name or DoH URL
    t["dns_proto"] = str(data.get("dns_proto") or "").strip().lower()
    if t["dns_proto"] not in ("", "udp", "tcp", "dot", "doh", "doq"):
        err["dns_proto"] = "must be udp, tcp, dot, doh or doq"
    t["dns_endpoint"] = str(data.get("dns_endpoint") or "").strip()[:300]
    if t["dns_endpoint"] and t["dns_proto"] == "doh" and not re.fullmatch(r"https://[^\s/?#]+(/[^\s#]*)?", t["dns_endpoint"]):
        err["dns_endpoint"] = "a DoH URL like https://cloudflare-dns.com/dns-query"
    elif t["dns_endpoint"] and t["dns_proto"] in ("dot", "doq") and not (is_hostname(t["dns_endpoint"]) or ip_version(t["dns_endpoint"])):
        err["dns_endpoint"] = "the server's name on its certificate, like dns.quad9.net"
    if t["dns_proto"] not in ("dot", "doh", "doq"):
        t["dns_endpoint"] = ""
    t["dns_client"] = str(data.get("dns_client") or "").strip().lower()
    if t["dns_client"] not in ("", "builtin", "dig"):
        err["dns_client"] = "must be empty (the setting), builtin or dig"
    t["start_offset"] = str(data.get("start_offset") or "").strip().lower()
    if t["start_offset"] not in START_OFFSETS:
        err["start_offset"] = "must be empty (the setting), start or random"

    if t["probe"] not in probes:
        err["probe"] = f"unknown probe; choose one of {', '.join(probes)}"
    if t["families"] not in FAMILY_MODES:
        err["families"] = "must be auto, ipv4 or ipv6"
    if t["dns_type"] not in DNS_TYPES:
        err["dns_type"] = f"must be one of {', '.join(DNS_TYPES)}"

    if not t["host"] and not t["host_v6"]:
        err["host"] = "enter a hostname, IPv4 or IPv6 address"
    elif t["host"] and not ip_version(t["host"]) and not is_hostname(t["host"]):
        err["host"] = "not a valid hostname or IP address"
    if t["host_v6"] and ip_version(t["host_v6"]) != 6:
        err["host_v6"] = "must be an IPv6 address"
    if t["host"] and ip_version(t["host"]) == 6:
        if t["host_v6"] and t["host_v6"] != t["host"]:
            err["host_v6"] = "the host is already an IPv6 address"
        t["host_v6"], t["host"] = t["host"], ""

    if t["probe"] == "tcp" and t["port"] is None:
        t["port"] = 443
    if not t["name"]:
        t["name"] = t["host"] or t["host_v6"]
    if err:
        raise ValidationError(err)
    return t


def planned_families(t):
    """Families this target can produce without DNS lookups (literals only); hostnames decide at runtime."""
    fams = []
    want = {"auto": (4, 6), "ipv4": (4,), "ipv6": (6,)}[t["families"]]
    for f in want:
        if f == 6 and t.get("host_v6"):
            fams.append(6)
        elif t.get("host") and ip_version(t["host"]) == f:
            fams.append(f)
        elif t.get("host") and is_hostname(t["host"]):
            fams.append(f)
    return fams
