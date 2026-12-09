"""Import from a SmokePing Targets config or a PingScope JSON export, and export to JSON."""
import json
import re

from .settings import DEFAULTS
from .model import ValidationError, clean_target, ip_version, norm_ip

# Well-known IPv6 counterparts of IPv4 addresses (root servers, public resolvers).
KNOWN_IPV6 = {
    "198.41.0.4": "2001:503:ba3e::2:30",      # a.root-servers.net
    "170.247.170.2": "2801:1b8:10::b",        # b.root-servers.net (current)
    "199.9.14.201": "2801:1b8:10::b",         # b.root-servers.net (old IPv4, see warning)
    "192.33.4.12": "2001:500:2::c",           # c.root-servers.net
    "199.7.91.13": "2001:500:2d::d",          # d.root-servers.net
    "192.203.230.10": "2001:500:a8::e",       # e.root-servers.net
    "192.5.5.241": "2001:500:2f::f",          # f.root-servers.net
    "192.112.36.4": "2001:500:12::d0d",       # g.root-servers.net
    "198.97.190.53": "2001:500:1::53",        # h.root-servers.net
    "192.36.148.17": "2001:7fe::53",          # i.root-servers.net
    "192.58.128.30": "2001:503:c27::2:30",    # j.root-servers.net
    "193.0.14.129": "2001:7fd::1",            # k.root-servers.net
    "199.7.83.42": "2001:500:9f::42",         # l.root-servers.net
    "202.12.27.33": "2001:dc3::35",           # m.root-servers.net
    "8.8.8.8": "2001:4860:4860::8888",        # Google Public DNS
    "8.8.4.4": "2001:4860:4860::8844",
    "1.1.1.1": "2606:4700:4700::1111",        # Cloudflare
    "1.0.0.1": "2606:4700:4700::1001",
    "9.9.9.9": "2620:fe::fe",                 # Quad9
    "149.112.112.112": "2620:fe::9",
    "208.67.222.222": "2620:119:35::35",      # OpenDNS
    "208.67.220.220": "2620:119:53::53",
    "45.90.28.0": "2a07:a8c0::",              # NextDNS anycast
    "45.90.30.0": "2a07:a8c1::",
}

OUTDATED = {
    "199.9.14.201": "b.root-servers.net moved to 170.247.170.2 in November 2023; the old address may stop answering.",
}

PROBE_MAP = {"fping": ("ping", "auto"), "fping6": ("ping", "ipv6"), "dns": ("dns", "auto"),
             "tcpping": ("tcp", "auto"), "fpingcontinuous": ("ping", "auto")}
# A probe instance whose definition wasn't pasted: guess its type from the name (FPingFast, FPing6Slow, DNSQuad9 …)
PROBE_PREFIXES = ("fping6", "fping", "tcpping", "dns")
PROBE_KIND = {("ping", "auto"): "ping", ("ping", "ipv6"): "IPv6 ping", ("dns", "auto"): "DNS", ("tcp", "auto"): "TCP"}

_NODE = re.compile(r"^(\++)\s*(\S+)\s*$")
_VAR = re.compile(r"^([A-Za-z_][\w-]*)\s*=\s*(.*?)\s*$")
_SECTION = re.compile(r"^\*\*\*\s*(\w+)\s*\*\*\*\s*$")
_SUFFIX = re.compile(r"\s*\((dns lookup|dns|ping)\)\s*$", re.I)


def parse_smokeping(text):
    """Parse a SmokePing config. Returns (tree, warnings): tree = {site, groups:[{name, groups, targets}]}."""
    lines = text.replace("\r\n", "\n").split("\n")
    has_sections = any(_SECTION.match(l.strip()) for l in lines)
    section = None if has_sections else "targets"
    root = {"level": 0, "id": "", "vars": {}, "children": [], "line": 0}
    stack = [root]
    cur = root
    warnings = []
    # *** Probes ***: "+ FPing" defines a probe, "++ FPingGateway" a probe based on it with its own settings
    probe_defs, pcur, pbase = {}, None, None
    for no, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("@include"):
            warnings.append(f"Line {no}: '{line[:80]}' can't be read here; paste the contents of that file in its place.")
            continue
        m = _SECTION.match(line)
        if m:
            section = m.group(1).lower()
            continue
        if section == "probes":
            m = _NODE.match(line)
            if m:
                name, level = m.group(2), len(m.group(1))
                if level == 1:
                    pbase = probe_defs[name.lower()] = {"name": name, "base": name.lower(), "module": name,
                                                        "vars": {}, "line": no}
                    pcur = pbase
                else:
                    pcur = probe_defs[name.lower()] = {"name": name, "base": pbase["base"] if pbase else name.lower(),
                                                       "module": pbase["name"] if pbase else name,
                                                       "vars": dict(pbase["vars"]) if pbase else {}, "line": no}
                continue
            m = _VAR.match(line)
            if m and pcur is not None:
                pcur["vars"][m.group(1).lower()] = m.group(2).strip()
            continue
        if section != "targets":
            continue
        m = _NODE.match(line)
        if m:
            level = len(m.group(1))
            while stack and stack[-1]["level"] >= level:
                stack.pop()
            parent = stack[-1] if stack else root
            if level > parent["level"] + 1:
                warnings.append(f"Line {no}: '{m.group(2)}' skips a level; placed under '{parent['id'] or 'top'}'.")
            node = {"level": level, "id": m.group(2), "vars": {}, "children": [], "line": no}
            parent["children"].append(node)
            stack.append(node)
            cur = node
            continue
        m = _VAR.match(line)
        if m:
            cur["vars"][m.group(1).lower()] = m.group(2).strip()
        else:
            warnings.append(f"Line {no}: not understood: {line[:60]}")

    site = {"title": root["vars"].get("title", ""), "remark": root["vars"].get("remark", "")}
    inherit_keys = ("probe", "lookup", "pings", "port")

    def node_name(n):
        name = n["vars"].get("title") or n["vars"].get("menu") or n["id"]
        return _SUFFIX.sub("", " ".join(name.split()))

    steps = {}  # probe step (seconds) that differs from PingScope's interval -> probe names
    unknown = {}  # probe that isn't defined or supported -> how its targets were imported (one warning per probe)
    dig_like = []  # DNS targets that get dig's retries, like SmokePing's DNS probe

    def probe_settings(t, pdef, v):
        """Settings from a SmokePing probe definition: pings, packetsize, timeout, hostinterval, offset."""
        pv = pdef["vars"] if pdef else {}
        num = lambda x: float(str(x).strip().rstrip("s"))
        try:
            if pv.get("packetsize") and t["probe"] == "ping" and int(pv["packetsize"]) != DEFAULTS["ping_size"]:
                t["packet_size"] = int(pv["packetsize"])
            if pv.get("timeout") and round(num(pv["timeout"]) * 1000) != DEFAULTS["timeout_ms"]:
                t["timeout_ms"] = round(num(pv["timeout"]) * 1000)
            if pv.get("hostinterval") and round(num(pv["hostinterval"]) * 1000) != DEFAULTS["probe_spacing_ms"]:
                t["spacing_ms"] = round(num(pv["hostinterval"]) * 1000)
        except ValueError:
            warnings.append(f"Line {pdef['line']}: probe '{pdef['name']}' has a setting that isn't a number; ignored.")
        for k, lo, hi in (("packet_size", 12, 1452), ("timeout_ms", 100, 10000), ("spacing_ms", 100, 10000)):
            if k in t and not lo <= t[k] <= hi:
                warnings.append(f"Line {pdef['line']}: probe '{pdef['name']}': {k.replace('_', ' ')} {t.pop(k)} is outside "
                                f"{lo}–{hi}; the default is used.")
        offset = str(pv.get("offset", "")).strip().lower()
        if offset == "random":
            t["start_offset"] = "random"
        if pdef and pv.get("step") and pv["step"].strip() != str(DEFAULTS["interval"]):
            step = pv["step"].strip()
            steps.setdefault(step, set()).add(pdef["name"])
            if step.isdigit() and int(step) % DEFAULTS["interval"] == 0 and 1 < int(step) // DEFAULTS["interval"] <= 60:
                t["measure_every"] = int(step) // DEFAULTS["interval"]
        if not v.get("pings") and pv.get("pings"):
            v["pings"] = pv["pings"]

    def to_target(n, inh):
        v = {**inh, **n["vars"]}
        probe_raw = (v.get("probe") or "FPing").strip()
        key = probe_raw.lower()
        pdef = probe_defs.get(key)
        probe, families = PROBE_MAP.get(key) or (PROBE_MAP.get(pdef["base"]) if pdef else None) or (None, "auto")
        if probe is None:
            guess = None if pdef else next((PROBE_MAP[p] for p in PROBE_PREFIXES if key.startswith(p)), None)
            u = unknown.setdefault(probe_raw, {"line": n["line"], "targets": 0, "pdef": pdef, "guess": guess})
            u["targets"] += 1
            probe, families = guess or ("ping", "auto")
        host = (v.get("server") if probe == "dns" and v.get("server") else v.get("host", "")).strip()
        t = {"name": node_name(n), "probe": probe, "host": host, "families": families}
        if probe == "dns":
            t["dns_query"] = v.get("lookup", "")
            t["dns_type"] = (v.get("recordtype") or "A").upper()
        if probe in ("dns", "tcp") and v.get("port"):
            t["port"] = v["port"]
        probe_settings(t, pdef, v)
        if probe == "dns":
            # SmokePing's DNS probe runs "dig @server name" with dig's defaults: 3 attempts of 5 seconds each, and the
            # time of the answered attempt. The same here, so the graphs look like they did in SmokePing.
            t["dns_tries"] = 3
            if not (pdef and pdef["vars"].get("timeout")):
                t["timeout_ms"] = 5000
            dig_like.append(t["name"])
        default_count = {"ping": DEFAULTS["ping_count"], "dns": DEFAULTS["dns_count"], "tcp": DEFAULTS["tcp_count"]}[probe]
        if v.get("pings") and str(v["pings"]).strip() != str(default_count):
            t["count"] = v["pings"]
        return t

    def walk(n, inh, path):
        inh = {**inh, **{k: n["vars"][k] for k in inherit_keys if k in n["vars"]}}
        group = {"name": node_name(n), "groups": [], "targets": []}
        for c in n["children"]:
            if "host" in c["vars"]:
                group["targets"].append(to_target(c, inh))
            if c["children"]:
                if "host" in c["vars"]:
                    # A target with sub-nodes: keep the sub-nodes in the same group.
                    sub = walk(c, inh, path + [node_name(c)])
                    group["targets"].extend(sub["targets"])
                    group["groups"].extend(sub["groups"])
                else:
                    group["groups"].append(walk(c, inh, path + [node_name(c)]))
            elif "host" not in c["vars"]:
                warnings.append(f"Line {c['line']}: '{node_name(c)}' has no host and no children; skipped.")
        return group

    top = walk(root, {"probe": root["vars"].get("probe", "FPing")}, [])
    for name, u in unknown.items():
        many = f"its {u['targets']} targets are" if u["targets"] > 1 else "its target is"
        if u["pdef"]:
            module = u["pdef"]["module"]
            warnings.append(f"Line {u['line']}: probe '{name}'{f' ({module})' if module != name else ''} is not supported "
                            f"(PingScope measures ping, DNS and TCP); {many} imported as ping.")
        elif u["guess"]:
            warnings.append(f"Line {u['line']}: probe '{name}' isn't defined in this config, so its settings are unknown; "
                            f"{many} imported as {PROBE_KIND[u['guess']]} with the default settings.")
        else:
            warnings.append(f"Line {u['line']}: probe '{name}' isn't defined in this config and isn't a known type; "
                            f"{many} imported as ping.")
    if dig_like:
        warnings.append(f"{len(dig_like)} DNS target{'s get' if len(dig_like) > 1 else ' gets'} 3 attempts per query with "
                        "a 5000 ms timeout, like SmokePing's DNS probe (dig's defaults), so lost queries are retried as "
                        "in SmokePing. Change it under Edit target → Probe settings.")
    if any(not u["pdef"] for u in unknown.values()):
        warnings.append("To keep the settings of these probes (pings, packet size, timeout, step and offset), paste the "
                        "*** Probes *** section as well. SmokePing often keeps it in a separate file, such as "
                        "/etc/smokeping/config.d/Probes.")
    for step, names in sorted(steps.items(), key=lambda x: int(x[0]) if x[0].isdigit() else 0):
        n = int(step) // DEFAULTS["interval"] if step.isdigit() else 0
        what = f"Probe{'s' if len(names) > 1 else ''} {', '.join(sorted(names))} use{'' if len(names) > 1 else 's'} step = {step}"
        if step.isdigit() and int(step) % DEFAULTS["interval"] == 0 and 1 < n <= 60:
            warnings.append(f"{what}: their targets are measured every {n} rounds ({int(step) // 60} min at the default "
                            f"{DEFAULTS['interval']}s interval; Edit target → Probe settings → Measure every).")
        else:
            warnings.append(f"{what}; PingScope measures in rounds of the measurement interval "
                            f"(Settings → Measurement interval, default {DEFAULTS['interval']}s), so this step isn't used.")
    groups = top["groups"]
    if top["targets"]:
        groups.insert(0, {"name": "Ungrouped", "groups": [], "targets": top["targets"]})
    return {"site": site, "groups": groups}, warnings


def parse_any(text):
    s = text.lstrip()
    if s.startswith("{"):
        try:
            data = json.loads(s)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON: {e}")
        if not isinstance(data, dict) or "groups" not in data:
            raise ValueError("JSON is not a PingScope export")
        return ({"site": data.get("site") or {}, "groups": data["groups"], "settings": data.get("settings"),
                 "history": data.get("history") if isinstance(data.get("history"), dict) else None}, [], "json")
    tree, warnings = parse_smokeping(text)
    if not tree["groups"]:
        raise ValueError("No targets found. Paste the Targets section of a SmokePing config.")
    return tree, warnings, "smokeping"


def prepare(tree, probes, add_known_ipv6=True, warnings=None):
    """Validate all targets, add known IPv6 addresses. Returns stats."""
    warnings = warnings if warnings is not None else []
    stats = {"groups": 0, "targets": 0, "by_probe": {}, "known_ipv6": 0, "hostnames": 0, "invalid": 0,
             "ipv4_only": 0, "duplicates": 0}
    seen = {}

    def walk(g, path):
        stats["groups"] += 1
        clean = []
        for raw in g.get("targets", []):
            try:
                t = clean_target(raw, probes)
                if raw.get("ref") is not None:
                    t["ref"] = raw["ref"]  # id on the exporting server, maps measurement history (history.py)
            except ValidationError as e:
                stats["invalid"] += 1
                warnings.append(f"{' › '.join(path)} › {raw.get('name') or raw.get('host')}: {e}")
                continue
            if t["host"] in OUTDATED:
                warnings.append(f"{t['name']} ({t['host']}): {OUTDATED[t['host']]}")
            if add_known_ipv6 and not t["host_v6"] and t["host"] in KNOWN_IPV6 and t["families"] == "auto":
                t["host_v6"] = KNOWN_IPV6[t["host"]]
                stats["known_ipv6"] += 1
            if t["host"] and not ip_version(t["host"]):
                stats["hostnames"] += 1
            elif not t["host_v6"] and t["families"] != "ipv6":
                stats["ipv4_only"] += 1
            sig = (t["probe"], t["host"], t["host_v6"], t["dns_query"])
            if sig in seen:
                stats["duplicates"] += 1
                warnings.append(f"{' › '.join(path)} › {t['name']}: same {t['probe']} target as '{seen[sig]}'.")
            else:
                seen[sig] = " › ".join(path + [t["name"]])
            stats["targets"] += 1
            stats["by_probe"][t["probe"]] = stats["by_probe"].get(t["probe"], 0) + 1
            clean.append(t)
        g["targets"] = clean
        for sub in g.get("groups", []):
            walk(sub, path + [sub.get("name", "?")])

    for g in tree["groups"]:
        walk(g, [g.get("name", "?")])
    warnings[:] = list(dict.fromkeys(warnings))
    return stats


def outline(tree):
    def walk(g):
        return {"name": g.get("name"), "targets": len(g.get("targets", [])),
                "groups": [walk(s) for s in g.get("groups", [])]}
    return [walk(g) for g in tree["groups"]]


def apply(store, tree, mode="merge", refs=None):
    """Write a prepared tree into the store. mode: merge (add to existing) or replace (wipe first).
    refs: filled with {target ref in the file: target id here}, also for duplicates that were skipped."""
    refs = refs if refs is not None else {}
    if mode == "replace":
        store.clear_config()
    added = {"groups": 0, "targets": 0, "skipped": 0}
    existing_groups = store.groups()
    existing_targets = store.targets()

    def find_group(name, parent_id):
        for g in existing_groups:
            if g["parent_id"] == parent_id and g["name"].lower() == name.lower():
                return g["id"]
        return None

    def walk(g, parent_id):
        name = str(g.get("name") or "Unnamed").strip()
        gid = find_group(name, parent_id) if mode == "merge" else None
        if gid is None:
            gid = store.create_group(name, parent_id, g.get("sort_mode") if g.get("sort_mode") in ("manual", "name") else "manual",
                                     bool(g.get("hidden")), bool(g.get("show_addresses")))
            if g.get("measure_every"):
                try:
                    store.set_measure_every(gid, g["measure_every"])
                except ValueError:
                    pass
            if g.get("alert_chat_ids"):
                try:
                    store.set_group_chats(gid, g["alert_chat_ids"])
                except ValueError:
                    pass
            if g.get("alert_mode") in ("off", "on"):
                try:
                    store.set_alerts(gid, g["alert_mode"], g.get("alert_loss"), g.get("alert_down", True),
                                     g.get("alert_email", True), g.get("alert_telegram", True),
                                     g.get("alert_rounds"), g.get("alert_pushover", True), g.get("alert_webhook", True),
                                     g.get("alert_ntfy", True))
                except ValueError:
                    pass
            existing_groups.append({"id": gid, "parent_id": parent_id, "name": name})
            added["groups"] += 1
        for t in g.get("targets", []):
            dup = next((x for x in existing_targets if x["group_id"] == gid and x["probe"] == t["probe"]
                        and x["host"] == t["host"] and x["host_v6"] == t["host_v6"] and x["name"] == t["name"]), None)
            if dup:
                added["skipped"] += 1
                if t.get("ref") is not None:
                    refs[t["ref"]] = dup["id"]
                continue
            tid = store.create_target(gid, t)
            if t.get("ref") is not None:
                refs[t["ref"]] = tid
            existing_targets.append({**t, "id": tid, "group_id": gid})
            added["targets"] += 1
        for sub in g.get("groups", []):
            walk(sub, gid)

    for g in tree["groups"]:
        walk(g, None)
    return added


def export(store, include_settings=True, refs=False):
    """Groups, targets and settings as JSON. refs: add each target's id as `ref`, for the history export."""
    groups = store.groups()
    targets = store.targets()
    keep = ("name", "probe", "host", "host_v6", "families", "dns_query", "dns_type", "port", "count",
            "mtr", "enabled", "note", "alert_skip", "alert_chat_ids", "alert_rounds", "hide_address",
            "spacing_ms", "timeout_ms", "packet_size", "start_offset", "measure_every", "dns_tries", "dns_client",
            "dns_proto", "dns_endpoint", "label")

    def walk(parent_id):
        out = []
        for g in [g for g in groups if g["parent_id"] == parent_id]:
            out.append({
                "name": g["name"], "sort_mode": g.get("sort_mode", "manual"), "hidden": bool(g.get("hidden")),
                "show_addresses": bool(g.get("show_addresses")), "measure_every": g.get("measure_every"),
                "alert_mode": g.get("alert_mode", "inherit"), "alert_loss": g.get("alert_loss"),
                "alert_down": bool(g.get("alert_down", True)), "alert_email": bool(g.get("alert_email", True)),
                "alert_telegram": bool(g.get("alert_telegram", True)), "alert_rounds": g.get("alert_rounds"),
                "alert_pushover": bool(g.get("alert_pushover", True)), "alert_webhook": bool(g.get("alert_webhook", True)),
                "alert_ntfy": bool(g.get("alert_ntfy", True)),
                "alert_chat_ids": g.get("alert_chat_ids", ""),
                "targets": [{**{k: t[k] for k in keep}, **({"ref": t["id"]} if refs else {})}
                            for t in targets if t["group_id"] == g["id"]],
                "groups": walk(g["id"]),
            })
        return out

    s = store.settings()
    data = {"format": "pingscope", "version": 1,
            "site": {"title": s["site_title"], "remark": s["site_remark"]}, "groups": walk(None)}
    if include_settings:
        from .settings import SECRETS
        data["settings"] = {k: v for k, v in s.items() if k not in SECRETS}  # never export API tokens
    return data


def ipv6_candidates(t):
    """Hostnames worth an AAAA lookup for a target that has no IPv6 yet."""
    names = []
    if t["host"] and not ip_version(t["host"]):
        names.append(t["host"])
    for word in re.split(r"[\s,()]+", t["name"]):
        w = word.strip().lower().rstrip(".")
        if "." in w and not ip_version(w) and re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", w) and w not in names:
            names.append(w)
    return names


def norm_v6(s):
    return norm_ip(s) if ip_version(s) == 6 else None
