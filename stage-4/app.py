import hashlib
import json
import os
import re
import tempfile
import threading
from functools import cmp_to_key
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


STATE_PATH = os.environ.get("STATE_FILE", "/data/state.json")
LOCK = threading.RLock()
VERSION_RE = re.compile(r"^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})$")
ECOSYSTEMS = {"plain", "wren", "heron", "crane"}
DEFAULT_ECOSYSTEM = object()
PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def fresh_state():
    return {"format": 1, "teams": {}, "deployments": {}, "feed_token": "", "scanner_token": "", "ops_token": "",
            "tokens_current": {}, "used_tokens": [], "releases": [], "advisories": {}, "scans": [], "changes": [],
            "exposures": [], "plans": {}, "yanks": [], "freezes": [], "acceptances": [], "highest_day": 0, "imported_day_floor": 0, "idempotency": {},
            "knowledge_history": []}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def save_state(state):
    directory = os.path.dirname(STATE_PATH) or "."
    os.makedirs(directory, exist_ok=True)
    # Keep response-object insertion order in the durable idempotency ledger.
    raw = (json.dumps(state, separators=(",", ":"), ensure_ascii=False) + "\n").encode()
    fd, temp = tempfile.mkstemp(prefix=".state-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, STATE_PATH)
        dfd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as src:
            value = json.load(src)
        if value.get("format") == 1:
            value.setdefault("knowledge_history", [])
            value.setdefault("acceptances", [])
            for entry in value["knowledge_history"]:
                entry["before"].setdefault("acceptances", [])
            restore_retry_order(value)
            return value
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    state = fresh_state()
    save_state(state)
    return state


STATE = None


class Fault(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message


def fail(status, code, message):
    raise Fault(status, code, message)


def validation(message="Request body is invalid"):
    fail(422, "validation_failed", message)


def not_found():
    fail(404, "not_found", "Resource not found")


def exact(obj, required, optional=()):
    if not isinstance(obj, dict) or set(obj) - set(required) - set(optional) or set(required) - set(obj):
        validation()


def string(value, pattern=None, nonempty=True):
    if not isinstance(value, str) or (nonempty and not value) or (pattern and not pattern.fullmatch(value)):
        validation()
    return value


def integer(value, low=None, high=None):
    if isinstance(value, bool) or not isinstance(value, int) or (low is not None and value < low) or (high is not None and value > high):
        validation()
    return value


def ecosystem(value=DEFAULT_ECOSYSTEM):
    if value is DEFAULT_ECOSYSTEM: return "plain"
    if not isinstance(value, str) or value not in ECOSYSTEMS: validation("Invalid ecosystem")
    return value


def package_key(eco, name): return eco + ":" + name


def split_package_key(key):
    if ":" in key: return tuple(key.split(":", 1))
    return "plain", key


def version_parts(value, eco="plain"):
    if not isinstance(value, str) or len(value) > 64: validation("Invalid version")
    if eco == "plain":
        match = VERSION_RE.fullmatch(value)
        if not match: validation("Invalid version")
        return tuple(int(p) for p in match.groups())
    if eco == "wren":
        m = re.fullmatch(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?", value)
        if not m: validation("Invalid version")
        pre = m.group(4)
        if pre:
            for item in pre.split("."):
                if item.isdigit() and (len(item)>9 or (len(item)>1 and item[0]=="0")): validation("Invalid version")
        return tuple(map(int,m.groups()[:3])), (pre.split(".") if pre else None)
    if eco == "heron":
        m = re.fullmatch(r"(?:(0|[1-9][0-9]{0,8})!)?([0-9]+(?:\.[0-9]+){0,4})(?:(a|b|rc)([0-9]+)|(\.post|\.dev)([0-9]+))?", value)
        if not m: validation("Invalid version")
        rel = m.group(2).split(".")
        if any(len(x)>9 or (len(x)>1 and x[0]=="0") for x in rel): validation("Invalid version")
        n = m.group(4) or m.group(6)
        if n and (len(n)>9 or (len(n)>1 and n[0]=="0")): validation("Invalid version")
        kind = m.group(5) or m.group(3)
        rank = {".dev":0,"a":1,"b":2,"rc":3,None:4,".post":5}[kind]
        return int(m.group(1) or 0), tuple(map(int,rel)), rank, int(n or 0)
    if eco == "crane":
        m = re.fullmatch(r"(?:(0|[1-9][0-9]{0,8}):)?([0-9][0-9A-Za-z.+~]*)(?:-([0-9A-Za-z.+~]+))?", value)
        if not m: validation("Invalid version")
        for part in m.groups()[1:]:
            if part and any(len(x)>9 for x in re.findall(r"[0-9]+",part)): validation("Invalid version")
        return int(m.group(1) or 0), m.group(2), m.group(3) or "0"
    validation("Invalid ecosystem")


def _crane_part_cmp(a,b):
    # dpkg order: tilde < end < letters < dot < plus; digit runs are numeric.
    i=j=0
    while i<len(a) or j<len(b):
        while (i<len(a) and not a[i].isdigit()) or (j<len(b) and not b[j].isdigit()):
            ca=a[i] if i<len(a) and not a[i].isdigit() else ""
            cb=b[j] if j<len(b) and not b[j].isdigit() else ""
            def order(c): return -1 if c=="~" else 0 if c=="" else (ord(c)+1 if c.isalpha() else 10000 if c=="." else 10001)
            oa,ob=order(ca),order(cb)
            if oa!=ob: return -1 if oa<ob else 1
            if ca: i+=1
            if cb: j+=1
        si=i
        while i<len(a) and a[i].isdigit(): i+=1
        sj=j
        while j<len(b) and b[j].isdigit(): j+=1
        na=int(a[si:i] or 0); nb=int(b[sj:j] or 0)
        if na!=nb: return -1 if na<nb else 1
    return 0


def version_cmp(a,b,eco="plain"):
    x,y=version_parts(a,eco),version_parts(b,eco)
    if eco=="plain": aa,bb=x,y
    elif eco=="wren":
        aa,bb=x[0],y[0]
        if aa!=bb: return -1 if aa<bb else 1
        pa,pb=x[1],y[1]
        if pa is None or pb is None: return 0 if pa is pb else (1 if pa is None else -1)
        for u,v in zip(pa,pb):
            if u==v: continue
            un,vn=u.isdigit(),v.isdigit()
            if un and vn: return -1 if int(u)<int(v) else 1
            if un!=vn: return 1 if un else -1
            return -1 if u<v else 1
        return (len(pa)>len(pb))-(len(pa)<len(pb))
    elif eco=="heron":
        ea,ra,ka,na=x; eb,rb,kb,nb=y
        aa=(ea,tuple(list(ra)+[0]*(5-len(ra))),ka,na); bb=(eb,tuple(list(rb)+[0]*(5-len(rb))),kb,nb)
    else:
        if x[0]!=y[0]: return -1 if x[0]<y[0] else 1
        r=_crane_part_cmp(x[1],y[1]); return r or _crane_part_cmp(x[2],y[2])
    return (aa>bb)-(aa<bb)


def version(value, eco="plain"):
    version_parts(value, eco)
    return value


def released(state, eco, pkg, ver, include_yanked=True):
    return any(r["ecosystem"]==eco and r["package"]==pkg and (include_yanked or not r["yanked"]) and version_cmp(r["version"],ver,eco)==0 for r in state["releases"])


def package(value):
    return string(value, PACKAGE_RE)


def ident(value):
    return string(value, ID_RE)


def ranges_valid(value, eco="plain"):
    if not isinstance(value, list) or not 1 <= len(value) <= 10:
        validation()
    result = []
    for item in value:
        exact(item, {"introduced", "fixed"})
        intro, fixed = item["introduced"], item["fixed"]
        if intro is not None:
            version(intro, eco)
        if fixed is not None:
            version(fixed, eco)
        if intro is not None and fixed is not None and version_cmp(intro, fixed, eco) >= 0:
            validation()
        result.append({"introduced": intro, "fixed": fixed})
    return result


def requirements_valid(value, eco, own_package):
    if not isinstance(value, list) or len(value) > 10:
        validation()
    seen = {own_package}
    result = []
    for requirement in value:
        exact(requirement, {"package", "range"})
        name = package(requirement["package"])
        if name in seen:
            validation()
        seen.add(name)
        bounds = ranges_valid([requirement["range"]], eco)[0]
        result.append({"package": name, "range": bounds})
    return result


def release_for(state, eco, pkg, ver):
    return next((r for r in state["releases"]
                 if r["ecosystem"] == eco and r["package"] == pkg
                 and version_cmp(r["version"], ver, eco) == 0), None)


def query_day(state, query):
    if "as_of" not in query:
        return None
    raw = query["as_of"][0]
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]+", raw):
        validation("Invalid as_of day")
    try:
        day = int(raw)
    except ValueError:
        validation("Invalid as_of day")
    return integer(day, state["imported_day_floor"], state["highest_day"])


def knowledge_snapshot(state):
    """Keep only the state needed to answer historical reads at a cutoff."""
    return json.loads(canonical({k: state[k] for k in
        ("highest_day", "imported_day_floor", "deployments", "advisories", "exposures", "releases", "scans", "acceptances")}))


def knowledge_view(state, known):
    """State immediately before the first accepted request after known."""
    for entry in state.get("knowledge_history", []):
        if entry["day"] > known:
            return entry["before"]
    return state


def query_known(state, query, as_of):
    if "known" not in query:
        return None
    if as_of is None:
        validation("known requires as_of")
    raw = query["known"][0]
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]+", raw):
        validation("Invalid known day")
    try:
        day = int(raw)
    except ValueError:
        validation("Invalid known day")
    return integer(day, as_of, state["highest_day"])


def packages_at(state, dep, day):
    # Scans may arrive late. Day is the primary ordering; for scans on the
    # same day, the last accepted scan wins.
    prior = [scan for scan in state["scans"]
             if scan["deployment_id"] == dep["deployment_id"]
             and scan["day"] <= day]
    if not prior:
        return {}
    return max(enumerate(prior), key=lambda item: (item[1]["day"], item[0]))[1]["packages"]


def packages_before_plan(state, deployment_id, day):
    """Possible installed states immediately before a plan on this day.

    Exports retain scan order but not the interleaving of scans and plans. A
    same-day scan may therefore be later than a saved plan. Validate against
    each state in the day's scan sequence; the current snapshot remains the
    final candidate for a plan made after all same-day scans.
    """
    prior = None
    prior_day = -1
    same_day = []
    for scan in state["scans"]:
        if scan["deployment_id"] != deployment_id:
            continue
        if scan["day"] < day and scan["day"] >= prior_day:
            prior = scan["packages"]
            prior_day = scan["day"]
        elif scan["day"] == day:
            same_day.append(scan["packages"])
    states = [prior if prior is not None else {}]
    states.extend(same_day)
    return states


def exposure_version_at(exposure, day):
    value = exposure["version"]
    for change in exposure.get("version_history", []):
        if change["day"] <= day:
            value = change["version"]
        else:
            break
    return value


def dependency_via(state, deployment):
    installed = deployment["packages"]
    graph = {key: [] for key in installed}
    incoming = {key: 0 for key in installed}
    catalog = {}
    for release in state["releases"]:
        catalog.setdefault(package_key(release["ecosystem"], release["package"]), []).append(release)
    for source_key, source_version in installed.items():
        eco, package_name = split_package_key(source_key)
        release = next((r for r in catalog.get(source_key, []) if version_cmp(r["version"], source_version, eco) == 0), None)
        if release is None:
            continue
        for requirement in release.get("requires", []):
            dest_key = package_key(eco, requirement["package"])
            if dest_key in installed:
                graph[source_key].append(dest_key)
                incoming[dest_key] += 1
    roots = sorted((key for key in installed if incoming[key] == 0),
                   key=lambda key: split_package_key(key))
    reached = {key: set() for key in installed}
    for root in roots:
        todo, visited = [root], set()
        while todo:
            current = todo.pop()
            if current in visited:
                continue
            visited.add(current)
            todo.extend(graph[current])
        for key in visited:
            reached[key].add(split_package_key(root)[1])
    return {key: sorted(names) for key, names in reached.items()}


def in_range(ver, ranges, eco="plain"):
    version(ver, eco)
    return any((r["introduced"] is None or version_cmp(ver, r["introduced"], eco) >= 0) and
               (r["fixed"] is None or version_cmp(ver, r["fixed"], eco) < 0) for r in ranges)


def error_body(code, message):
    return {"error": {"code": code, "message": message}}


def response(status, body=None):
    return status, body


def day_of(body):
    if "day" not in body:
        validation()
    return integer(body["day"], 0)


def deployment_view(state, dep, day=None):
    if day is None:
        packages, last_scan_day = dep["packages"], dep["last_scan_day"]
        criticality, windows = dep["criticality"], dep["windows"]
    else:
        packages, last_scan_day = packages_at(state, dep, day), None
        prior = [s for s in state["scans"] if s["deployment_id"] == dep["deployment_id"] and s["day"] <= day]
        if prior:
            last_scan_day = max(s["day"] for s in prior)
        criticality, windows = criticality_at(dep, day), windows_at(dep, day)
    return {"deployment_id": dep["deployment_id"], "team_id": dep["team_id"],
            "windows": windows, "packages": [{"ecosystem": split_package_key(k)[0], "package": split_package_key(k)[1], "version": v} for k, v in sorted(packages.items(), key=lambda kv: split_package_key(kv[0]))],
            "criticality": criticality, "last_scan_day": last_scan_day}


def advisory_view(advisory):
    return {"advisory_id": advisory["advisory_id"], "ecosystem": advisory["ecosystem"], "package": advisory["package"], "ranges": advisory["ranges"],
            "severity": advisory["severity"], "likelihood": advisory["likelihood"],
            "published_day": advisory["published_day"], "exploited_day": advisory["exploited_day"],
            "amended_day": advisory["amended_day"], "withdrawn_day": advisory["withdrawn_day"]}


def advisory_at(advisory, day):
    for row in reversed(advisory["revision_history"]):
        if row["day"] <= day:
            return dict(advisory, ranges=row["ranges"], severity=row["severity"])
    return advisory


def fix_by_at(state, exposure, day):
    severity = advisory_at(state["advisories"][exposure["advisory_id"]], day)["severity"]
    offset = 7 if severity >= 90 else 30 if severity >= 70 else 90 if severity >= 40 else 180
    return exposure["opened_day"] + offset


def reconcile(state, day, deployment_ids=None):
    allowed = set(deployment_ids) if deployment_ids is not None else set(state["deployments"])
    for dep_id in sorted(allowed):
        dep = state["deployments"][dep_id]
        for adv_id in sorted(state["advisories"]):
            adv = state["advisories"][adv_id]
            pkey = package_key(adv["ecosystem"], adv["package"])
            present = dep["packages"].get(pkey)
            match = adv["withdrawn_day"] is None and present is not None and in_range(present, adv["ranges"], adv["ecosystem"])
            opened = next((e for e in reversed(state["exposures"]) if e["deployment_id"] == dep_id and e["advisory_id"] == adv_id and e["closed_day"] is None), None)
            if match and opened is None:
                offset = 7 if adv["severity"] >= 90 else 30 if adv["severity"] >= 70 else 90 if adv["severity"] >= 40 else 180
                state["exposures"].append({"deployment_id": dep_id, "advisory_id": adv_id, "ecosystem": adv["ecosystem"], "package": adv["package"],
                                           "version": present, "version_history": [{"day": day, "version": present}],
                                           "opened_day": day, "fix_by": day + offset, "closed_day": None})
            elif match and opened is not None:
                if opened["version"] != present:
                    opened["version"] = present
                    history = opened.setdefault("version_history", [{"day": opened["opened_day"], "version": present}])
                    if history[-1]["day"] == day:
                        history[-1]["version"] = present
                    else:
                        history.append({"day": day, "version": present})
            elif not match and opened is not None:
                opened["closed_day"] = day


def rebuild_scan_history(state, deployment_id):
    """Reconstruct one deployment's exposure intervals after a late scan.

    Event days are replayed in chronological order. Same-day scan ties retain
    acceptance order through packages_at; advisory histories retain their
    accepted order for same-day revisions.
    """
    scan_days = {scan["day"] for scan in state["scans"]
                 if scan["deployment_id"] == deployment_id}
    if not scan_days:
        return
    advs = state["advisories"]
    event_days = set(scan_days)
    for adv in advs.values():
        event_days.add(adv["published_day"])
        event_days.update(row["day"] for row in adv["revision_history"])
        if adv["withdrawn_day"] is not None:
            event_days.add(adv["withdrawn_day"])
    event_days = sorted(day for day in event_days if day >= min(scan_days))
    rebuilt = []
    active = {}
    dep = state["deployments"][deployment_id]
    for day in event_days:
        packages = packages_at(state, dep, day)
        for adv_id, adv in sorted(advs.items()):
            if day < adv["published_day"] or (adv["withdrawn_day"] is not None and day >= adv["withdrawn_day"]):
                matches = False
            else:
                revision = advisory_at(adv, day)
                pkey = package_key(adv["ecosystem"], adv["package"])
                present = packages.get(pkey)
                matches = present is not None and in_range(present, revision["ranges"], adv["ecosystem"])
            key = (adv_id, adv["ecosystem"], adv["package"])
            row = active.get(key)
            if matches and row is None:
                present = packages[pkey]
                row = {"deployment_id": deployment_id, "advisory_id": adv_id,
                       "ecosystem": adv["ecosystem"], "package": adv["package"],
                       "version": present, "version_history": [{"day": day, "version": present}],
                       "opened_day": day, "fix_by": day, "closed_day": None}
                active[key] = row
                rebuilt.append(row)
            elif matches and row is not None:
                pkey = package_key(adv["ecosystem"], adv["package"])
                present = packages[pkey]
                if row["version"] != present:
                    row["version"] = present
                    history = row["version_history"]
                    if history[-1]["day"] == day:
                        history[-1]["version"] = present
                    else:
                        history.append({"day": day, "version": present})
            elif not matches and row is not None:
                row["closed_day"] = day
                del active[key]
    for row in rebuilt:
        adv = advs[row["advisory_id"]]
        offset = 7 if adv["severity"] >= 90 else 30 if adv["severity"] >= 70 else 90 if adv["severity"] >= 40 else 180
        row["fix_by"] = row["opened_day"] + offset
    state["exposures"] = [row for row in state["exposures"]
                            if row["deployment_id"] != deployment_id] + rebuilt


def exposure_view(state, e, day=None, cache=None):
    adv = state["advisories"][e["advisory_id"]]
    at = state["highest_day"] if day is None else day
    fix_by = fix_by_at(state, e, at)
    ver = e["version"] if day is None else exposure_version_at(e, day)
    dep = state["deployments"][e["deployment_id"]]
    if cache is None:
        cache = {}
    if e["deployment_id"] not in cache:
        if day is not None:
            dep = dict(dep, packages=packages_at(state, dep, day))
        cache[e["deployment_id"]] = dependency_via(state, dep)
    via = cache[e["deployment_id"]].get(package_key(e["ecosystem"], e["package"]), [])
    accepted_until = accepted_until_at(state, e, at)
    return {"deployment_id": e["deployment_id"], "advisory_id": e["advisory_id"], "package": e["package"],
            "ecosystem": e["ecosystem"], "version": ver, "via": via,
            "opened_day": e["opened_day"], "fix_by": fix_by,
            "exploited": adv["exploited_day"] is not None and adv["exploited_day"] <= at,
            "accepted_until": accepted_until, "overdue": accepted_until is None and at > fix_by}


def criticality_at(dep, day):
    value = dep["criticality_history"][0]["value"]
    for row in dep["criticality_history"]:
        if row["day"] <= day:
            value = row["value"]
        else:
            break
    return value


def windows_at(dep, day):
    value = dep["windows_history"][0]["value"]
    for row in dep["windows_history"]:
        if row["day"] <= day:
            value = row["value"]
        else:
            break
    return value


def weight(state, e, day):
    if accepted_until_at(state, e, day) is not None:
        return 0
    dep = state["deployments"][e["deployment_id"]]
    adv = advisory_at(state["advisories"][e["advisory_id"]], day)
    return (criticality_at(dep, day) * adv["severity"] * (10 if adv["exploited_day"] is not None and adv["exploited_day"] <= day else 1)
            * (5 if day > fix_by_at(state, e, day) else 1))


def accepted_until_at(state, exposure, day):
    ends = [a["until"] for a in state.get("acceptances", [])
            if a["deployment_id"] == exposure["deployment_id"]
            and a["advisory_id"] == exposure["advisory_id"]
            and a["from"] <= day <= a["until"]]
    return max(ends) if ends else None


def plan_slot_count(upgrades):
    groups = {(u["ecosystem"], u["package"], u["version"])
              for u in upgrades if u["ecosystem"] != "plain"}
    return len(groups) + sum(u["ecosystem"] == "plain" for u in upgrades)


def dependency_safe(installed, selected, catalog):
    final = dict(installed)
    final.update({key: release["version"] for key, release in selected.items()})
    for source, ver in final.items():
        eco, _ = split_package_key(source)
        release = selected.get(source) or next(r for r in catalog[source] if version_cmp(r["version"], ver, eco) == 0)
        for req in release["requires"]:
            target = package_key(eco, req["package"])
            if source in selected or target in selected:
                if target not in final or not in_range(final[target], [req["range"]], eco):
                    return False
    return True


class BundleSearch:
    """Finite-domain constraint solver; unchanged packages are choice zero.

    Arc consistency removes incompatible versions before a branch. Branch and
    bound minimizes the additional upgrade count, with an independent slot bound.
    Requirements between two unchanged packages need not hold (Stage 3 rule 3).
    """
    def __init__(self, installed, eco, catalog, day):
        self.eco = eco
        self.keys = sorted(key for key in installed if split_package_key(key)[0] == eco)
        self.index = {key: i for i, key in enumerate(self.keys)}
        self.choices, self.domains = [], []
        for key in self.keys:
            current = next(r for r in catalog[key] if version_cmp(r["version"], installed[key], eco) == 0)
            options = [dict(current, version=installed[key])] + [r for r in catalog[key]
                       if r["day"] <= day and not r["yanked"] and version_cmp(r["version"], installed[key], eco) > 0]
            self.choices.append(options)
            domain = 1
            for choice, release in enumerate(options[1:], 1):
                if all(package_key(eco, req["package"]) in installed for req in release["requires"]):
                    domain |= 1 << choice
            self.domains.append(domain)
        self.neighbors = [set() for _ in self.keys]
        self.supports = {}
        bounds_cache = {}
        directed = {}
        for i, options in enumerate(self.choices):
            for choice, release in enumerate(options):
                for req in release["requires"]:
                    j = self.index.get(package_key(eco, req["package"]))
                    if j is None:
                        continue
                    self.neighbors[i].add(j); self.neighbors[j].add(i)
                    bounds = req["range"]
                    cache_key = (j, bounds["introduced"], bounds["fixed"])
                    if cache_key not in bounds_cache:
                        bounds_cache[cache_key] = sum(1 << n for n, other in enumerate(self.choices[j])
                                                      if in_range(other["version"], [bounds], eco))
                    mask = bounds_cache[cache_key]
                    # The current/current pair is exempt from the constraint.
                    directed[i, choice, j] = mask | (1 if choice == 0 else 0)
        for i in range(len(self.keys)):
            for j in self.neighbors[i]:
                all_i = (1 << len(self.choices[i])) - 1
                all_j = (1 << len(self.choices[j])) - 1
                support = []
                for choice in range(len(self.choices[i])):
                    outgoing = directed.get((i, choice, j), all_j)
                    incoming = sum(1 << other for other in range(len(self.choices[j]))
                                   if directed.get((j, other, i), all_i) & (1 << choice))
                    support.append(outgoing & incoming)
                self.supports[i, j] = support

    @staticmethod
    def values(mask):
        while mask:
            bit = mask & -mask
            yield bit.bit_length() - 1
            mask ^= bit

    def close(self, target, ranges, selected, groups, remaining_slots):
        domains = self.domains[:]
        fixed = set()
        for key, release in selected.items():
            if key not in self.index:
                continue
            i = self.index[key]
            choice = next(n for n, row in enumerate(self.choices[i]) if n and row["version"] == release["version"])
            domains[i] = 1 << choice
            fixed.add(i)
        target_index = self.index[target]
        if target_index in fixed:
            return None
        domains[target_index] &= sum(1 << n for n, row in enumerate(self.choices[target_index])
                                     if n and not in_range(row["version"], ranges, self.eco))
        costs = []
        for i, options in enumerate(self.choices):
            costs.append([0 if n == 0 or i in fixed or (self.eco != "plain" and
                          (self.eco, row["package"], row["version"]) in groups) else 1
                          for n, row in enumerate(options)])
        best, best_count = None, len(self.keys) + 1

        def propagate(current):
            queue = [(i, j) for i in range(len(self.keys)) for j in self.neighbors[i]]
            while queue:
                i, j = queue.pop()
                mask = sum(1 << n for n in self.values(current[i]) if self.supports[i, j][n] & current[j])
                if not mask:
                    return False
                if mask != current[i]:
                    current[i] = mask
                    queue.extend((k, i) for k in self.neighbors[i] if k != j)
            return all(current)

        def visit(current):
            nonlocal best, best_count
            if not all(current) or not propagate(current):
                return
            lower_count = sum(not mask & 1 for i, mask in enumerate(current) if i not in fixed)
            if lower_count >= best_count:
                return
            lower_slots = sum(min(costs[i][n] for n in self.values(mask)) for i, mask in enumerate(current))
            if lower_slots > remaining_slots:
                return
            unresolved = [i for i, mask in enumerate(current) if mask & (mask - 1)]
            if not unresolved:
                best = {self.keys[i]: self.choices[i][next(self.values(mask))]
                        for i, mask in enumerate(current) if mask != 1 and i not in fixed}
                best_count = lower_count
                return
            i = min(unresolved, key=lambda x: (bool(current[x] & 1), current[x].bit_count(), -len(self.neighbors[x]), self.keys[x]))
            # Unchanged first; then oldest release, matching the single-upgrade walk.
            for choice in self.values(current[i]):
                branch = current[:]; branch[i] = 1 << choice
                visit(branch)
                if best_count == lower_count:
                    break
        visit(domains)
        return best


def make_plan(state, day, slots):
    opened = [e for e in state["exposures"] if e["closed_day"] is None and e["opened_day"] <= day
              and accepted_until_at(state, e, day) is None]
    opened.sort(key=lambda e: (-weight(state, e, day), e["deployment_id"], e["advisory_id"]))
    eligible = {dep_id for dep_id, dep in state["deployments"].items() if day % 7 in windows_at(dep, day)
                and not any(f["deployment_id"] == dep_id and f["from"] <= day <= f["until"] for f in state["freezes"])}
    opened = [e for e in opened if e["deployment_id"] in eligible]
    catalog = {}
    for release in state["releases"]:
        catalog.setdefault(package_key(release["ecosystem"], release["package"]), []).append(release)
    for key, releases in catalog.items():
        eco, _ = split_package_key(key)
        releases.sort(key=cmp_to_key(lambda a, b: version_cmp(a["version"], b["version"], eco)))
    upgrades, chosen, searches = [], {}, {}
    def add(dep_id, bundle):
        chosen.setdefault(dep_id, {}).update(bundle)
        for key in sorted(bundle):
            release = bundle[key]
            upgrades.append({"deployment_id": dep_id, "ecosystem": release["ecosystem"],
                             "package": release["package"], "version": release["version"]})
    while True:
        changed = False
        for e in opened:
            dep_id, eco, pkg = e["deployment_id"], e["ecosystem"], e["package"]
            key = package_key(eco, pkg); dep = state["deployments"][dep_id]
            selected = chosen.get(dep_id, {})
            if key in selected:
                continue
            advisory = state["advisories"][e["advisory_id"]]
            for release in catalog[key]:
                if release["day"] > day or release["yanked"] or version_cmp(release["version"], dep["packages"][key], eco) <= 0 or in_range(release["version"], advisory["ranges"], eco):
                    continue
                trial = {"deployment_id": dep_id, "ecosystem": eco, "package": pkg, "version": release["version"]}
                if plan_slot_count(upgrades + [trial]) <= slots and dependency_safe(dep["packages"], dict(selected, **{key: release}), catalog):
                    add(dep_id, {key: release}); changed = True
                    break
        if changed:
            continue
        groups = {(u["ecosystem"], u["package"], u["version"]) for u in upgrades if u["ecosystem"] != "plain"}
        remaining = slots - plan_slot_count(upgrades)
        for e in opened:
            dep_id, eco = e["deployment_id"], e["ecosystem"]
            key = package_key(eco, e["package"]); selected = chosen.get(dep_id, {})
            if key in selected:
                continue
            search_key = (dep_id, eco)
            if search_key not in searches:
                searches[search_key] = BundleSearch(state["deployments"][dep_id]["packages"], eco, catalog, day)
            bundle = searches[search_key].close(key, state["advisories"][e["advisory_id"]]["ranges"], selected, groups, remaining)
            if bundle:
                add(dep_id, bundle); changed = True
                break
        if not changed:
            return {"day": day, "slots": slots, "upgrades": upgrades}


def reset_state(body):
    exact(body, {"teams", "deployments", "feed_token", "scanner_token", "ops_token"})
    if not isinstance(body["teams"], list) or not isinstance(body["deployments"], list):
        validation()
    state = fresh_state()
    tokens = []
    for row in body["teams"]:
        exact(row, {"team_id", "token"})
        team_id, token = ident(row["team_id"]), string(row["token"])
        if team_id in state["teams"]:
            validation()
        state["teams"][team_id] = {"team_id": team_id, "token": token}
        state["tokens_current"][token] = {"kind": "team", "team_id": team_id}
        tokens.append(token)
    for row in body["deployments"]:
        exact(row, {"deployment_id", "team_id", "criticality", "windows"})
        dep_id, team_id = ident(row["deployment_id"]), ident(row["team_id"])
        crit, windows = integer(row["criticality"], 1, 5), row["windows"]
        if dep_id in state["deployments"] or team_id not in state["teams"]:
            validation()
        if not isinstance(windows, list) or not windows:
            validation()
        windows = [integer(w, 0, 6) for w in windows]
        if len(set(windows)) != len(windows):
            validation()
        state["deployments"][dep_id] = {"deployment_id": dep_id, "team_id": team_id, "criticality": crit,
            "windows": sorted(windows), "packages": {}, "last_scan_day": None,
            "criticality_history": [{"day": 0, "value": crit}], "windows_history": [{"day": 0, "value": sorted(windows)}]}
    for key, role in (("feed_token", "feed"), ("scanner_token", "scanner"), ("ops_token", "ops")):
        token = string(body[key])
        if token in tokens:
            validation()
        tokens.append(token)
        state[key] = token
        state["tokens_current"][token] = {"kind": role}
    if len(tokens) != len(set(tokens)):
        validation()
    state["used_tokens"] = tokens[:]
    return state


def validate_exported_state(state):
    """Reject snapshots that cannot have been emitted by this service."""
    if not isinstance(state, dict):
        validation()
    exact(state, set(fresh_state()) - {"knowledge_history"}, {"knowledge_history"})
    if "knowledge_history" not in state:
        state["knowledge_history"] = []
    integer(state["format"], 1, 1)
    highest = integer(state["highest_day"], 0)
    floor = integer(state["imported_day_floor"], 0, highest)

    for key in ("teams", "deployments", "tokens_current", "advisories", "plans", "idempotency"):
        if not isinstance(state[key], dict):
            validation()
    for key in ("used_tokens", "releases", "scans", "changes", "exposures"):
        if not isinstance(state[key], list):
            validation()
    for key in ("yanks", "freezes", "acceptances"):
        if not isinstance(state[key], list): validation()

    callers = {}
    team_tokens = set()
    for team_id, team in state["teams"].items():
        ident(team_id)
        exact(team, {"team_id", "token"})
        if team["team_id"] != team_id:
            validation()
        token = string(team["token"])
        if token in team_tokens:
            validation()
        team_tokens.add(token)
        callers[token] = {"kind": "team", "team_id": team_id}
    role_tokens = {}
    for role in ("feed", "scanner", "ops"):
        token = string(state[role + "_token"])
        if token in callers or token in role_tokens.values():
            validation()
        role_tokens[role] = token
        callers[token] = {"kind": role}
    if state["tokens_current"] != callers:
        validation()
    used = [string(token) for token in state["used_tokens"]]
    if len(used) != len(set(used)) or not set(callers).issubset(used):
        validation()

    releases = set(); release_rows=[]
    for release in state["releases"]:
        exact(release, {"ecosystem", "package", "version", "day", "yanked", "requires"})
        eco=ecosystem(release["ecosystem"]); package(release["package"]); version(release["version"],eco); integer(release["day"], 0, highest)
        requirements_valid(release["requires"], eco, release["package"])
        if not isinstance(release["yanked"],bool): validation()
        pair = (eco, release["package"], release["version"])
        if any(x[0]==eco and x[1]==release["package"] and version_cmp(x[2],release["version"],eco)==0 for x in release_rows): validation()
        release_rows.append(pair); releases.add(pair)

    for advisory_id, advisory in state["advisories"].items():
        ident(advisory_id)
        exact(advisory, {"advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood", "published_day", "exploited_day", "amended_day", "withdrawn_day", "revision_history"})
        if advisory["advisory_id"] != advisory_id:
            validation()
        eco=ecosystem(advisory["ecosystem"]); package(advisory["package"]); ranges_valid(advisory["ranges"],eco)
        integer(advisory["severity"], 0, 100); integer(advisory["likelihood"], 0, 1000)
        published = integer(advisory["published_day"], 0, highest)
        if advisory["exploited_day"] is not None:
            integer(advisory["exploited_day"], published, highest)
        history = advisory["revision_history"]
        if not isinstance(history, list) or not history:
            validation()
        previous_day = published
        for row in history:
            exact(row, {"day", "ranges", "severity"})
            previous_day = integer(row["day"], previous_day, highest)
            ranges_valid(row["ranges"], eco); integer(row["severity"], 0, 100)
        if history[0]["day"] != published or history[-1]["ranges"] != advisory["ranges"] or history[-1]["severity"] != advisory["severity"]:
            validation()
        if len(history) == 1:
            if advisory["amended_day"] is not None: validation()
        elif advisory["amended_day"] != history[-1]["day"]:
            validation()
        if advisory["amended_day"] is not None:
            integer(advisory["amended_day"], published, highest)
        if advisory["withdrawn_day"] is not None:
            withdrawn = integer(advisory["withdrawn_day"], previous_day, highest)
            if advisory["exploited_day"] is not None and advisory["exploited_day"] > withdrawn: validation()

    for dep_id, dep in state["deployments"].items():
        ident(dep_id)
        exact(dep, {"deployment_id", "team_id", "criticality", "windows", "packages", "last_scan_day", "criticality_history", "windows_history"})
        if dep["deployment_id"] != dep_id or dep["team_id"] not in state["teams"]:
            validation()
        integer(dep["criticality"], 1, 5)
        if not isinstance(dep["windows"], list) or not dep["windows"]:
            validation()
        windows = [integer(item, 0, 6) for item in dep["windows"]]
        if windows != sorted(set(windows)):
            validation()
        if not isinstance(dep["packages"], dict):
            validation()
        for name, ver in dep["packages"].items():
            eco,pkg=split_package_key(name); ecosystem(eco); package(pkg); version(ver,eco)
            if not any(x[0]==eco and x[1]==pkg and version_cmp(x[2],ver,eco)==0 for x in release_rows):
                validation()
        for field, low, high, sorted_values in (("criticality_history", 1, 5, False), ("windows_history", 0, 6, True)):
            history = dep[field]
            if not isinstance(history, list) or not history:
                validation()
            last_day = -1
            last_value = None
            for row in history:
                exact(row, {"day", "value"})
                row_day = integer(row["day"], 0, highest)
                if row_day < last_day or (last_day == -1 and row_day != 0):
                    validation()
                last_day = row_day
                if field == "criticality_history":
                    last_value = integer(row["value"], low, high)
                else:
                    if not isinstance(row["value"], list) or not row["value"]:
                        validation()
                    values = [integer(item, 0, 6) for item in row["value"]]
                    if values != sorted(set(values)):
                        validation()
                    last_value = values
            if field == "criticality_history" and last_value != dep["criticality"]:
                validation()
            if field == "windows_history" and last_value != dep["windows"]:
                validation()
        if dep["last_scan_day"] is not None:
            integer(dep["last_scan_day"], 0, highest)

    latest_scans = {}
    reported_versions = set()
    for scan in state["scans"]:
        exact(scan, {"deployment_id", "day", "packages"})
        if scan["deployment_id"] not in state["deployments"] or not isinstance(scan["packages"], dict):
            validation()
        integer(scan["day"], 0, highest)
        for name, ver in scan["packages"].items():
            eco,pkg=split_package_key(name); ecosystem(eco); package(pkg); version(ver,eco)
            if not any(x[0]==eco and x[1]==pkg and version_cmp(x[2],ver,eco)==0 for x in release_rows):
                validation()
            reported_versions.add((scan["deployment_id"], name, ver))
        previous = latest_scans.get(scan["deployment_id"])
        if previous is None or scan["day"] >= previous["day"]:
            latest_scans[scan["deployment_id"]] = scan
    for dep_id, dep in state["deployments"].items():
        latest = latest_scans.get(dep_id)
        if latest is None:
            if dep["last_scan_day"] is not None or dep["packages"]:
                validation()
        elif dep["last_scan_day"] != latest["day"] or dep["packages"] != latest["packages"]:
            validation()

    for change in state["changes"]:
        exact(change, {"deployment_id", "day", "values"})
        if change["deployment_id"] not in state["deployments"] or not isinstance(change["values"], dict):
            validation()
        integer(change["day"], 0, highest)
        exact(change["values"], set(), {"criticality", "windows"})
        if not change["values"]:
            validation()
        if "criticality" in change["values"]:
            integer(change["values"]["criticality"], 1, 5)
        if "windows" in change["values"]:
            values = change["values"]["windows"]
            if not isinstance(values, list) or not values:
                validation()
            parsed = [integer(item, 0, 6) for item in values]
            if parsed != sorted(set(parsed)):
                validation()

    seen_yanks=set()
    for yank in state["yanks"]:
        exact(yank,{"ecosystem","package","version","day"}); eco=ecosystem(yank["ecosystem"]); package(yank["package"]); version(yank["version"],eco); integer(yank["day"],0,highest)
        rel=next((r for r in state["releases"] if r["ecosystem"]==eco and r["package"]==yank["package"] and version_cmp(r["version"],yank["version"],eco)==0),None)
        key=(eco,yank["package"],yank["version"])
        if rel is None or not rel["yanked"] or rel["version"]!=yank["version"] or key in seen_yanks: validation()
        seen_yanks.add(key)
    if { (r["ecosystem"],r["package"],r["version"]) for r in state["releases"] if r["yanked"] } != seen_yanks: validation()
    for freeze in state["freezes"]:
        exact(freeze,{"deployment_id","from","until","day"})
        if freeze["deployment_id"] not in state["deployments"]: validation()
        fd=integer(freeze["day"],0,highest); fr=integer(freeze["from"],fd); integer(freeze["until"],fr)
    for acceptance in state["acceptances"]:
        exact(acceptance, {"deployment_id", "advisory_id", "from", "until"})
        if acceptance["deployment_id"] not in state["deployments"] or acceptance["advisory_id"] not in state["advisories"]:
            validation()
        start = integer(acceptance["from"], 0, highest)
        integer(acceptance["until"], start)

    for exposure in state["exposures"]:
        exact(exposure, {"deployment_id", "advisory_id", "ecosystem", "package", "version", "version_history", "opened_day", "fix_by", "closed_day"})
        if exposure["deployment_id"] not in state["deployments"] or exposure["advisory_id"] not in state["advisories"]:
            validation()
        advisory = state["advisories"][exposure["advisory_id"]]
        eco=ecosystem(exposure["ecosystem"])
        if exposure["package"] != advisory["package"] or eco != advisory["ecosystem"]:
            validation()
        version(exposure["version"],eco)
        if (exposure["deployment_id"], package_key(eco,exposure["package"]), exposure["version"]) not in reported_versions:
            validation()
        opened = integer(exposure["opened_day"], 0, highest)
        offset = 7 if advisory["severity"] >= 90 else 30 if advisory["severity"] >= 70 else 90 if advisory["severity"] >= 40 else 180
        if integer(exposure["fix_by"], 0) != opened + offset:
            validation()
        if exposure["closed_day"] is not None:
            integer(exposure["closed_day"], opened, highest)
        else:
            latest = latest_scans.get(exposure["deployment_id"])
            if latest is None or latest["packages"].get(package_key(eco,exposure["package"])) != exposure["version"]:
                validation()
        history = exposure["version_history"]
        if not isinstance(history, list) or not history:
            validation()
        previous_day = -1
        for change in history:
            exact(change, {"day", "version"})
            history_day = integer(change["day"], opened, highest)
            version(change["version"], eco)
            if history_day <= previous_day:
                validation()
            if (exposure["deployment_id"], package_key(eco, exposure["package"]), change["version"]) not in reported_versions:
                validation()
            previous_day = history_day
        if history[0]["day"] > max(opened, floor) or history[-1]["version"] != exposure["version"]:
            validation()

    for key, plan in state["plans"].items():
        if not isinstance(key, str) or not key.isdigit():
            validation()
        day = integer(plan.get("day") if isinstance(plan, dict) else None, 0, highest)
        if key != str(day):
            validation()
        exact(plan, {"day", "slots", "upgrades"})
        slots = integer(plan["slots"], 0, 1000)
        if not isinstance(plan["upgrades"], list):
            validation()
        seen = set()
        plan_groups=[]; plain_slots=0; grouped = {}
        for upgrade in plan["upgrades"]:
            exact(upgrade, {"deployment_id", "ecosystem", "package", "version"})
            dep_id, eco, name, ver = ident(upgrade["deployment_id"]), ecosystem(upgrade["ecosystem"]), package(upgrade["package"]), upgrade["version"]
            version(ver,eco)
            pair = (dep_id, eco, name)
            matching_release=next((r for r in state["releases"] if r["ecosystem"]==eco and r["package"]==name and version_cmp(r["version"],ver,eco)==0),None)
            yanked_by_plan = any(y["ecosystem"] == eco and y["package"] == name and y["version"] == ver and y["day"] <= day for y in state["yanks"])
            if dep_id not in state["deployments"] or pair in seen or matching_release is None or matching_release["day"] > day or yanked_by_plan or matching_release["version"] != ver:
                validation()
            seen.add(pair)
            grouped.setdefault(dep_id, {})[package_key(eco, name)] = matching_release
            if eco=="plain": plain_slots+=1
            elif not any(g[0]==eco and g[1]==name and version_cmp(g[2],ver,eco)==0 for g in plan_groups): plan_groups.append((eco,name,ver))
        if plain_slots+len(plan_groups)>slots: validation()
        catalog = {}
        for release in state["releases"]:
            catalog.setdefault(package_key(release["ecosystem"], release["package"]), []).append(release)
        for dep_id, selected in grouped.items():
            valid_at_a_plan_point = False
            for installed in packages_before_plan(state, dep_id, day):
                newer = all(
                    key in installed and
                    version_cmp(release["version"], installed[key], split_package_key(key)[0]) > 0
                    for key, release in selected.items()
                )
                if newer and dependency_safe(installed, selected, catalog):
                    valid_at_a_plan_point = True
                    break
            if not valid_at_a_plan_point:
                validation()

    allowed_paths = ("/tokens", "/releases", "/advisories", "/plans", "/yanks", "/freezes", "/acceptances")
    for digest, entry in state["idempotency"].items():
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            validation()
        exact(entry, {"request", "status", "body"})
        exact(entry["request"], {"path", "body"})
        path, request_body = entry["request"]["path"], entry["request"]["body"]
        if not isinstance(path, str) or not isinstance(request_body, dict):
            validation()
        path_match = None
        if path not in allowed_paths:
            for pattern in (r"/advisories/([^/]+)/(exploited|amendments|withdrawal)", r"/deployments/([^/]+)/(scans|changes)"):
                path_match = re.fullmatch(pattern, path)
                if path_match:
                    break
            if not path_match:
                validation()
            ident(path_match.group(1))
        body_schema(path, request_body, state)
        integer(entry["status"], 200, 599)
        if not isinstance(entry["body"], dict):
            validation()
    if not isinstance(state["knowledge_history"], list):
        validation()
    prior_history_day = -1
    for entry in state["knowledge_history"]:
        exact(entry, {"day", "before"})
        history_day = integer(entry["day"], 0, highest)
        before = entry["before"]
        if history_day <= prior_history_day or not isinstance(before, dict):
            validation()
        exact(before, {"highest_day", "imported_day_floor", "deployments", "advisories", "exposures", "releases", "scans", "acceptances"})
        before_highest = integer(before["highest_day"], 0, highest)
        integer(before["imported_day_floor"], 0, before_highest)
        if history_day <= before_highest or not all(isinstance(before[k], dict) for k in ("deployments", "advisories")) or not all(isinstance(before[k], list) for k in ("exposures", "releases", "scans", "acceptances")):
            validation()
        prior_history_day = history_day


def normalize_stage1(old):
    s=json.loads(canonical(old))
    s["yanks"]=[]; s["freezes"]=[]
    for r in s["releases"]: r["ecosystem"]="plain"; r["yanked"]=False
    for a in s["advisories"].values(): a["ecosystem"]="plain"
    for d in s["deployments"].values(): d["packages"]={package_key("plain",k):v for k,v in d["packages"].items()}
    for scan in s["scans"]: scan["packages"]={package_key("plain",k):v for k,v in scan["packages"].items()}
    for e in s["exposures"]: e["ecosystem"]="plain"
    for p in s["plans"].values():
        for u in p["upgrades"]: u["ecosystem"]="plain"
    return s


def normalize_import(source):
    # Legacy snapshots cannot establish Stage 3 historical provenance before import.
    state = json.loads(canonical(source))
    if "imported_day_floor" in state:
        stage3_snapshot = "acceptances" not in state and "knowledge_history" not in state
        state.setdefault("acceptances", [])
        state.setdefault("knowledge_history", [])
        for entry in state["knowledge_history"]:
            entry["before"].setdefault("acceptances", [])
        if stage3_snapshot:
            state["imported_day_floor"] = state["highest_day"]
        restore_retry_order(state)
        return normalize_advisories(state)
    stage2_keys = set(fresh_state()) - {"imported_day_floor", "acceptances", "knowledge_history"}
    stage1_keys = stage2_keys - {"yanks", "freezes"}
    if set(state) == stage1_keys:
        state = normalize_stage1(state)
    elif set(state) != stage2_keys:
        validation()
    state["imported_day_floor"] = state["highest_day"]
    state["knowledge_history"] = []
    for release in state["releases"]:
        # Validate the original format before adding the new field.
        exact(release, {"ecosystem", "package", "version", "day", "yanked"})
        release["requires"] = []
    for exposure in state["exposures"]:
        exact(exposure, {"deployment_id", "advisory_id", "ecosystem", "package", "version", "opened_day", "fix_by", "closed_day"})
        exposure["version_history"] = [{"day": exposure["opened_day"], "version": exposure["version"]}]
    return normalize_advisories(state)


def reorder_fields(value, fields):
    if not isinstance(value, dict):
        return value
    return {key: value[key] for key in fields if key in value} | {
        key: item for key, item in value.items() if key not in fields
    }


def restore_retry_order(state):
    """Restore response object order lost when exported or persisted JSON is canonicalized."""
    for entry in state["idempotency"].values():
        request = entry.get("request", {})
        path = request.get("path") if isinstance(request, dict) else None
        body = entry.get("body")
        if not isinstance(body, dict):
            continue
        if "error" in body:
            body["error"] = reorder_fields(body["error"], ("code", "message"))
            continue
        if path == "/tokens" and isinstance(body.get("token"), dict):
            token = body["token"]
            order = ("team_id", "day") if "team_id" in token else ("role", "day")
            body["token"] = reorder_fields(token, order)
        elif path == "/releases" and isinstance(body.get("release"), dict):
            release = body["release"]
            release = reorder_fields(release, ("ecosystem", "package", "version", "day", "requires"))
            for index, requirement in enumerate(release.get("requires", [])):
                if isinstance(requirement, dict):
                    requirement["range"] = reorder_fields(requirement.get("range"), ("introduced", "fixed"))
                    release["requires"][index] = reorder_fields(requirement, ("package", "range"))
            body["release"] = release
        elif path == "/advisories" or re.fullmatch(r"/advisories/[^/]+/exploited", str(path)):
            advisory = body.get("advisory")
            if isinstance(advisory, dict):
                for index, bounds in enumerate(advisory.get("ranges", [])):
                    if isinstance(bounds, dict):
                        advisory["ranges"][index] = reorder_fields(bounds, ("introduced", "fixed"))
                body["advisory"] = reorder_fields(advisory, ("advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood", "published_day", "exploited_day"))
        elif path == "/plans" and isinstance(body.get("plan"), dict):
            plan = body["plan"]
            for index, upgrade in enumerate(plan.get("upgrades", [])):
                plan["upgrades"][index] = reorder_fields(upgrade, ("deployment_id", "ecosystem", "package", "version"))
            body["plan"] = reorder_fields(plan, ("day", "slots", "upgrades"))
        elif path == "/yanks" and isinstance(body.get("yank"), dict):
            body["yank"] = reorder_fields(body["yank"], ("ecosystem", "package", "version", "day"))
        elif path == "/freezes" and isinstance(body.get("freeze"), dict):
            body["freeze"] = reorder_fields(body["freeze"], ("deployment_id", "from", "until", "day"))
        elif path == "/acceptances" and isinstance(body.get("acceptance"), dict):
            body["acceptance"] = reorder_fields(body["acceptance"], ("deployment_id", "advisory_id", "from", "until"))
        elif re.fullmatch(r"/advisories/[^/]+/(amendments|withdrawal)", str(path)) and isinstance(body.get("advisory"), dict):
            advisory = body["advisory"]
            for index, bounds in enumerate(advisory.get("ranges", [])):
                if isinstance(bounds, dict):
                    advisory["ranges"][index] = reorder_fields(bounds, ("introduced", "fixed"))
            body["advisory"] = reorder_fields(advisory, ("advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood", "published_day", "exploited_day", "amended_day", "withdrawn_day"))
        elif re.fullmatch(r"/deployments/[^/]+/(scans|changes)", str(path)) and isinstance(body.get("deployment"), dict):
            deployment = body["deployment"]
            for index, package_row in enumerate(deployment.get("packages", [])):
                deployment["packages"][index] = reorder_fields(package_row, ("ecosystem", "package", "version"))
            body["deployment"] = reorder_fields(deployment, ("deployment_id", "team_id", "windows", "packages", "criticality", "last_scan_day"))


def normalize_advisories(state):
    legacy_fields = {"advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood", "published_day", "exploited_day"}
    advisories = state.get("advisories")
    if not isinstance(advisories, dict):
        return state
    for advisory in advisories.values():
        if isinstance(advisory, dict) and set(advisory) == legacy_fields:
            advisory.update(amended_day=None, withdrawn_day=None, revision_history=[{"day": advisory["published_day"], "ranges": advisory["ranges"], "severity": advisory["severity"]}])
    return state


def body_schema(path, body, state):
    if path == "/tokens":
        exact(body, {"token", "day"}, {"role", "feed", "scanner", "team_id"})
        named = sum(k in body for k in ("role", "feed", "scanner"))
        if named != 1:
            validation()
        if "role" in body:
            if body["role"] not in ("feed", "scanner", "team"):
                validation()
            if body["role"] == "team" and "team_id" not in body:
                validation()
            if body["role"] != "team" and "team_id" in body:
                validation()
        elif "team_id" not in body or "feed" in body and body["feed"] is not True or "scanner" in body and body["scanner"] is not True:
            validation()
        if "team_id" in body:
            ident(body["team_id"])
        string(body["token"]); day_of(body)
    elif path == "/releases":
        exact(body, {"package", "version", "day"}, {"ecosystem", "requires"})
        eco=ecosystem(body["ecosystem"] if "ecosystem" in body else DEFAULT_ECOSYSTEM)
        package(body["package"]); version(body["version"],eco); day_of(body)
        requirements_valid(body.get("requires", []), eco, body["package"])
    elif path == "/advisories":
        exact(body, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"}, {"ecosystem"})
        eco=ecosystem(body["ecosystem"] if "ecosystem" in body else DEFAULT_ECOSYSTEM); ident(body["advisory_id"]); package(body["package"]); ranges_valid(body["ranges"],eco)
        integer(body["severity"], 0, 100); integer(body["likelihood"], 0, 1000); day_of(body)
    elif path.endswith("/amendments"):
        exact(body, {"day"}, {"ranges", "severity"}); day_of(body)
        if not set(body) & {"ranges", "severity"}: validation()
        if "ranges" in body:
            advisory = state["advisories"].get(path.split("/")[2])
            if advisory is None: validation()
            ranges_valid(body["ranges"], advisory["ecosystem"])
        if "severity" in body: integer(body["severity"], 0, 100)
    elif path.endswith("/exploited"):
        exact(body, {"day"}, {"since"})
        flag_day = day_of(body)
        if "since" in body:
            integer(body["since"], 0, flag_day)
    elif path.endswith("/withdrawal"):
        exact(body, {"day"}); day_of(body)
    elif path.endswith("/scans"):
        exact(body, {"day", "packages"}); day_of(body)
        if not isinstance(body["packages"], list): validation()
        seen = set()
        for row in body["packages"]:
            exact(row, {"package", "version"}, {"ecosystem"}); eco=ecosystem(row["ecosystem"] if "ecosystem" in row else DEFAULT_ECOSYSTEM); package(row["package"]); version(row["version"],eco)
            if package_key(eco,row["package"]) in seen: validation()
            seen.add(package_key(eco,row["package"]))
    elif path.endswith("/changes"):
        exact(body, {"day"}, {"criticality", "windows"}); day_of(body)
        if len(set(body) & {"criticality", "windows"}) == 0: validation()
        if "criticality" in body: integer(body["criticality"], 1, 5)
        if "windows" in body:
            w = body["windows"]
            if not isinstance(w, list) or not w: validation()
            [integer(x, 0, 6) for x in w]
            if len(set(w)) != len(w): validation()
    elif path == "/plans":
        exact(body, {"day", "slots"}); day_of(body); integer(body["slots"], 0, 1000)
    elif path == "/yanks":
        exact(body,{"package","version","day"},{"ecosystem"}); eco=ecosystem(body["ecosystem"] if "ecosystem" in body else DEFAULT_ECOSYSTEM); package(body["package"]); version(body["version"],eco); day_of(body)
    elif path == "/freezes":
        exact(body,{"deployment_id","from","until","day"}); ident(body["deployment_id"]); d=day_of(body); fr=integer(body["from"],d); integer(body["until"],fr)
    elif path == "/acceptances":
        exact(body, {"deployment_id", "advisory_id", "until", "day"})
        ident(body["deployment_id"]); ident(body["advisory_id"])
        d = day_of(body); integer(body["until"], d)
    else:
        validation()


def route_match(path):
    patterns = [
        ("POST", re.compile(r"^/advisories/([^/]+)/amendments$"), "amendments"),
        ("POST", re.compile(r"^/advisories/([^/]+)/withdrawal$"), "withdrawal"),
        ("POST", re.compile(r"^/advisories/([^/]+)/exploited$"), "exploited"),
        ("POST", re.compile(r"^/deployments/([^/]+)/scans$"), "scans"),
        ("POST", re.compile(r"^/deployments/([^/]+)/changes$"), "changes"),
        ("GET", re.compile(r"^/deployments/([^/]+)$"), "deployment"),
        ("GET", re.compile(r"^/advisories/([^/]+)$"), "advisory"),
    ]
    for method, pat, kind in patterns:
        match = pat.fullmatch(path)
        if match:
            return method, kind, match.group(1)
    return None


def caller_from_token(state, headers):
    auth = headers.get("Authorization", "")
    if not auth.startswith("Bearer ") or auth[7:] not in state["tokens_current"]:
        fail(401, "unauthenticated", "A valid bearer token is required")
    return state["tokens_current"][auth[7:]]


def allowed(caller, roles):
    if caller["kind"] not in roles:
        fail(403, "forbidden", "Caller is not allowed to perform this operation")


def path_id_check(state, kind, path_id):
    if kind in ("deployment", "scans", "changes"):
        if path_id not in state["deployments"]: not_found()
    if kind in ("advisory", "exploited", "amendments", "withdrawal"):
        if path_id not in state["advisories"]: not_found()


def team_owns(caller, dep):
    if caller["kind"] == "team" and caller["team_id"] != dep["team_id"]:
        not_found()


def process(method, path, query, headers, raw_body):
    global STATE
    state = STATE
    if method == "GET" and path == "/health":
        return 200, {"status": "ok"}
    if method == "POST" and path == "/_test/reset":
        try:
            body = json.loads(raw_body or b"{}")
            new_state = reset_state(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            validation()
        new_state["highest_day"] = 0
        save_state(new_state)
        STATE = new_state
        return 204, None
    if method == "GET" and path == "/_test/export":
        snapshot = json.loads(canonical(state))
        digest = hashlib.sha256(canonical(snapshot).encode()).hexdigest()
        return 200, {"format": "exposure-state-v1", "state": snapshot, "sha256": digest}
    if method == "POST" and path == "/_test/import":
        try:
            body = json.loads(raw_body or b"{}")
            exact(body, {"format", "state", "sha256"})
            if body["format"] != "exposure-state-v1" or not isinstance(body["state"], dict) or body["state"].get("format") != 1:
                validation()
            source_state = body["state"]
            new_state = normalize_import(source_state)
            validate_exported_state(new_state)
            if not isinstance(body["sha256"], str) or hashlib.sha256(canonical(source_state).encode()).hexdigest() != body["sha256"]:
                validation()
        except (json.JSONDecodeError, UnicodeDecodeError, KeyError, TypeError, ValueError, OverflowError):
            validation()
        save_state(new_state)
        STATE = new_state
        return 204, None
    if method == "GET" and path == "/dashboard":
        return 200, {"_html": dashboard_page()}

    caller = caller_from_token(state, headers)
    route = route_match(path)
    if method == "POST" and path in ("/tokens", "/releases", "/advisories", "/plans", "/yanks", "/freezes", "/acceptances"):
        kind, path_id = path[1:], None
    elif method == "GET" and path in ("/exposures", "/summary"):
        kind, path_id = path[1:], None
    elif route:
        expected_method, kind, path_id = route
        if method != expected_method:
            fail(404, "not_found", "Resource not found")
    else:
        # Authorization is still checked before reporting an unknown API path.
        fail(404, "not_found", "Resource not found")

    roles = {"tokens": ("ops",), "releases": ("feed",), "advisories": ("feed",), "yanks": ("feed",), "freezes": ("team","ops"), "acceptances": ("team","ops"), "exploited": ("feed",), "amendments": ("feed",), "withdrawal": ("feed",),
             "scans": ("scanner",), "changes": ("ops",), "plans": ("ops",), "deployment": ("team", "ops"),
             "advisory": ("ops",), "exposures": ("team", "ops"), "summary": ("ops",)}
    if method == "GET" and path == "/exposures": kind = "exposures"
    if method == "GET" and path == "/summary": kind = "summary"
    if kind not in roles:
        fail(404, "not_found", "Resource not found")
    allowed(caller, roles[kind])
    if path_id is not None:
        ident(path_id)
        path_id_check(state, kind, path_id)
        if kind in ("deployment","scans","changes","freezes"): team_owns(caller, state["deployments"][path_id])

    if method == "GET":
        if kind == "deployment":
            if set(query) - {"as_of"} or any(len(values) != 1 for values in query.values()): validation()
            as_of = query_day(state, query)
            return 200, {"deployment": deployment_view(state, state["deployments"][path_id], as_of)}
        if kind == "advisory":
            return 200, {"advisory": advisory_view(state["advisories"][path_id])}
        if kind == "summary":
            if set(query) - {"as_of", "known"} or any(len(values) != 1 for values in query.values()): validation()
            as_of = query_day(state, query)
            known = query_known(state, query, as_of)
            view = knowledge_view(state, known) if known is not None else state
            day = view["highest_day"] if as_of is None else as_of
            open_rows = [e for e in view["exposures"] if e["opened_day"] <= day and (e["closed_day"] is None or e["closed_day"] > day)]
            exploited = lambda e: view["advisories"][e["advisory_id"]]["exploited_day"]
            return 200, {"day": day, "open_exposures": len(open_rows),
                         "overdue": sum(accepted_until_at(view, e, day) is None and day > fix_by_at(view, e, day) for e in open_rows),
                         "exploited_open": sum(exploited(e) is not None and exploited(e) <= day for e in open_rows),
                         "risk": sum(weight(view, e, day) for e in open_rows)}
        if kind == "exposures":
            q = query
            if set(q) - {"deployment_id", "limit", "after", "ecosystem", "as_of", "known"} or any(len(v) != 1 for v in q.values()): validation()
            eco_filter=q.get("ecosystem",[None])[0]
            if eco_filter is not None: ecosystem(eco_filter)
            dep_filter = q.get("deployment_id", [None])[0]
            if dep_filter is not None:
                ident(dep_filter)
                if dep_filter not in state["deployments"]: not_found()
                team_owns(caller, state["deployments"][dep_filter])
            limit = integer(int(q.get("limit", ["100"])[0]) if q.get("limit", ["100"])[0].isdigit() else None, 1, 500)
            after = q.get("after", [None])[0]
            if after is not None:
                parts = after.split("/")
                if len(parts) != 2 or not all(ID_RE.fullmatch(x) for x in parts): validation()
            as_of = query_day(state, q)
            known = query_known(state, q, as_of)
            view = knowledge_view(state, known) if known is not None else state
            day = view["highest_day"] if as_of is None else as_of
            rows = [e for e in view["exposures"] if e["opened_day"] <= day and (e["closed_day"] is None or e["closed_day"] > day) and (eco_filter is None or e["ecosystem"]==eco_filter) and (dep_filter is None or e["deployment_id"] == dep_filter)
                    and (caller["kind"] == "ops" or view["deployments"][e["deployment_id"]]["team_id"] == caller["team_id"])]
            rows.sort(key=lambda e: (e["deployment_id"], e["advisory_id"]))
            if after is not None: rows = [e for e in rows if (e["deployment_id"], e["advisory_id"]) > tuple(parts)]
            page = rows[:limit]
            cache = {}
            return 200, {"exposures": [exposure_view(view, e, as_of, cache) for e in page], "has_more": len(rows) > len(page)}

    # All remaining operations are idempotent POSTs.
    if method != "POST": fail(404, "not_found", "Resource not found")
    try:
        body = json.loads(raw_body or b"")
    except (json.JSONDecodeError, UnicodeDecodeError):
        validation()
    if not isinstance(body, dict): validation()
    body_schema(path, body, state)
    key = headers.get("Idempotency-Key")
    if path not in ("/_test/reset", "/_test/import"):
        key = string(key, None) if key is not None else None
        if key is None or not 1 <= len(key) <= 200: validation("A valid Idempotency-Key is required")
    caller_id = caller["kind"] + (":" + caller["team_id"] if caller["kind"] == "team" else "")
    idem_key = hashlib.sha256((caller_id + "\0" + key).encode()).hexdigest()
    fingerprint = {"path": path, "body": body}
    old = state["idempotency"].get(idem_key)
    if old:
        if old["request"] != fingerprint:
            fail(409, "idempotency_key_reuse", "Idempotency key was already used for another request")
        return old["status"], old["body"]
    d = body["day"]
    too_old_scan = (kind == "scans" and
                    d < max(state["imported_day_floor"], state["highest_day"] - 14))
    if d < state["highest_day"] and (kind != "scans" or too_old_scan):
        result = (409, error_body("stale_time", "Request day is earlier than the highest accepted day"))
        state["idempotency"][idem_key] = {"request": fingerprint, "status": result[0], "body": result[1]}
        save_state(state)
        return result

    knowledge_before = knowledge_snapshot(state) if d > state["highest_day"] else None
    try:
        result = mutate(state, kind, path_id, body, caller)
    except Fault as exc:
        result = (exc.status, error_body(exc.code, exc.message))
    if result[0] in (200, 201):
        if knowledge_before is not None:
            state["knowledge_history"].append({"day": d, "before": knowledge_before})
        state["highest_day"] = max(state["highest_day"], d)
    state["idempotency"][idem_key] = {"request": fingerprint, "status": result[0], "body": result[1]}
    save_state(state)
    return result


def mutate(state, kind, path_id, body, caller):
    day = body["day"]
    if kind == "tokens":
        token = body["token"]
        if token in state["used_tokens"]: fail(409, "token_taken", "Token has already been used")
        if "role" in body:
            role = body["role"]
            if role == "team":
                team_id = body["team_id"]
                if team_id not in state["teams"]: not_found()
                state["teams"][team_id]["token"] = token
                caller_data = {"kind": "team", "team_id": team_id}
            else:
                state[role + "_token"] = token
                caller_data = {"kind": role}
        elif "feed" in body:
            state["feed_token"] = token; caller_data = {"kind": "feed"}
        elif "scanner" in body:
            state["scanner_token"] = token; caller_data = {"kind": "scanner"}
        else:
            team_id = body["team_id"]
            if team_id not in state["teams"]: not_found()
            state["teams"][team_id]["token"] = token; caller_data = {"kind": "team", "team_id": team_id}
        old_tokens = [t for t, c in state["tokens_current"].items() if c == caller_data]
        for old in old_tokens: del state["tokens_current"][old]
        state["tokens_current"][token] = caller_data
        state["used_tokens"].append(token)
        return 200, {"token": {"team_id": caller_data["team_id"], "day": day} if caller_data["kind"] == "team" else {"role": caller_data["kind"], "day": day}}
    if kind == "releases":
        pkg, ver, eco = body["package"], body["version"], ecosystem(body["ecosystem"] if "ecosystem" in body else DEFAULT_ECOSYSTEM)
        if released(state,eco,pkg,ver): fail(409, "already_released", "Release already exists")
        requires = requirements_valid(body.get("requires", []), eco, pkg)
        state["releases"].append({"ecosystem":eco,"package": pkg, "version": ver, "day": day,"yanked":False, "requires": requires})
        state["releases"].sort(key=lambda r: (r["ecosystem"],r["package"],r["day"]))
        return 201, {"release": {"ecosystem":eco,"package": pkg, "version": ver, "day": day, "requires": requires}}
    if kind == "advisories":
        adv_id = body["advisory_id"]
        if adv_id in state["advisories"]: fail(409, "already_exists", "Advisory already exists")
        adv = {"advisory_id": adv_id, "ecosystem":ecosystem(body["ecosystem"] if "ecosystem" in body else DEFAULT_ECOSYSTEM), "package": body["package"], "ranges": body["ranges"], "severity": body["severity"],
               "likelihood": body["likelihood"], "published_day": day, "exploited_day": None,
               "amended_day": None, "withdrawn_day": None,
               "revision_history": [{"day": day, "ranges": body["ranges"], "severity": body["severity"]}]}
        state["advisories"][adv_id] = adv
        reconcile(state, day)
        return 201, {"advisory": advisory_view(adv)}
    if kind in ("amendments", "withdrawal", "exploited"):
        adv = state["advisories"][path_id]
        if adv["withdrawn_day"] is not None: fail(409, "withdrawn", "Advisory has been withdrawn")
        if kind == "amendments":
            for field in ("ranges", "severity"):
                if field in body: adv[field] = body[field]
            adv["amended_day"] = day
            adv["revision_history"].append({"day": day, "ranges": adv["ranges"], "severity": adv["severity"]})
            for exposure in state["exposures"]:
                if exposure["advisory_id"] == path_id:
                    exposure["fix_by"] = fix_by_at(state, exposure, day)
            reconcile(state, day)
            return 200, {"advisory": advisory_view(adv)}
        if kind == "withdrawal":
            adv["withdrawn_day"] = day
            reconcile(state, day)
            return 200, {"advisory": advisory_view(adv)}
        if adv["exploited_day"] is not None: fail(409, "already_exploited", "Advisory is already flagged as exploited")
        since = body.get("since", day)
        if since < adv["published_day"]:
            fail(409, "before_publication", "Exploit day is earlier than advisory publication")
        adv["exploited_day"] = since
        return 200, {"advisory": advisory_view(adv)}
    if kind == "scans":
        dep = state["deployments"][path_id]
        packages = {}
        for row in body["packages"]:
            eco=ecosystem(row["ecosystem"] if "ecosystem" in row else DEFAULT_ECOSYSTEM); pkey=package_key(eco,row["package"])
            if not released(state,eco,row["package"],row["version"]):
                fail(409, "unknown_release", "Package version has not been released")
            packages[pkey] = row["version"]
        late = day < state["highest_day"]
        state["scans"].append({"deployment_id": path_id, "day": day, "packages": packages})
        # The accepted scan can itself advance highest_day. Include it when
        # rebuilding the current snapshot, before the caller persists that new
        # maximum at the end of the request.
        dep["packages"] = packages_at(state, dep, max(state["highest_day"], day))
        dep["last_scan_day"] = max(scan["day"] for scan in state["scans"]
                                       if scan["deployment_id"] == path_id)
        if late:
            rebuild_scan_history(state, path_id)
        else:
            reconcile(state, day, [path_id])
        return 200, {"deployment": deployment_view(state, dep)}
    if kind == "changes":
        dep = state["deployments"][path_id]
        if "criticality" in body:
            dep["criticality"] = body["criticality"]
            dep["criticality_history"].append({"day": day, "value": body["criticality"]})
        if "windows" in body:
            dep["windows"] = sorted(body["windows"])
            dep["windows_history"].append({"day": day, "value": sorted(body["windows"])})
        state["changes"].append({"deployment_id": path_id, "day": day, "values": {k: body[k] for k in ("criticality", "windows") if k in body}})
        return 200, {"deployment": deployment_view(state, dep)}
    if kind == "plans":
        if str(day) in state["plans"]: fail(409, "already_planned", "A plan already exists for this day")
        plan = make_plan(state, day, body["slots"])
        state["plans"][str(day)] = plan
        return 201, {"plan": plan}
    if kind == "yanks":
        eco=ecosystem(body["ecosystem"] if "ecosystem" in body else DEFAULT_ECOSYSTEM); pkg=body["package"]
        rel=next((r for r in state["releases"] if r["ecosystem"]==eco and r["package"]==pkg and version_cmp(r["version"],body["version"],eco)==0),None)
        if rel is None: fail(409,"unknown_release","Package version has not been released")
        if rel["yanked"]: fail(409,"already_yanked","Release is already yanked")
        rel["yanked"]=True
        state["yanks"].append({"ecosystem":eco,"package":pkg,"version":rel["version"],"day":day})
        return 200,{"yank":{"ecosystem":eco,"package":pkg,"version":rel["version"],"day":day}}
    if kind == "freezes":
        dep_id=body["deployment_id"]
        if dep_id not in state["deployments"]: not_found()
        team_owns(caller,state["deployments"][dep_id])
        row={"deployment_id":dep_id,"from":body["from"],"until":body["until"],"day":day}
        state["freezes"].append(row)
        return 201,{"freeze":row}
    if kind == "acceptances":
        dep_id, adv_id = body["deployment_id"], body["advisory_id"]
        dep = state["deployments"].get(dep_id)
        if dep is None: not_found()
        team_owns(caller, dep)
        if not any(e["deployment_id"] == dep_id and e["advisory_id"] == adv_id
                   and e["closed_day"] is None for e in state["exposures"]):
            fail(409, "not_exposed", "Deployment has no open exposure to this advisory")
        row = {"deployment_id": dep_id, "advisory_id": adv_id,
               "from": day, "until": body["until"]}
        state["acceptances"].append(row)
        return 201, {"acceptance": row}
    validation()


def dashboard_page():
    return r'''<!doctype html><html><head><meta charset="utf-8"><title>Exposure operations</title></head><body>
<label>Ops token <input data-testid="dashboard-token" id="token" type="text" autocomplete="off"></label>
<button data-testid="dashboard-open" id="open">Open fleet</button><button data-testid="dashboard-refresh" id="refresh">Refresh</button>
<div data-testid="dashboard-error" id="error" hidden></div><section id="fleet" hidden>
<div>Day <span data-testid="summary-day"></span></div><div>Open <span data-testid="summary-open-exposures"></span></div><div>Overdue <span data-testid="summary-overdue"></span></div><div>Exploited <span data-testid="summary-exploited-open"></span></div><div>Risk <span data-testid="summary-risk"></span></div>
<select data-testid="exposures-ecosystem" id="ecosystem"><option value="">All ecosystems</option><option value="plain">plain</option><option value="wren">wren</option><option value="heron">heron</option><option value="crane">crane</option></select><div data-testid="exposures" id="exposures"></div></section>
<script>
const $=s=>document.querySelector(s), token=$('[data-testid="dashboard-token"]');let shown=false;
async function load(){const h={Authorization:'Bearer '+token.value};try{const [sr,er]=await Promise.all([fetch('/summary',{headers:h}),fetch('/exposures?limit=50'+($('#ecosystem').value?'&ecosystem='+encodeURIComponent($('#ecosystem').value):''),{headers:h})]);if(!sr.ok||!er.ok)throw Error('The supplied token is not the ops token.');const s=await sr.json(),e=await er.json();for(const [k,v] of Object.entries({'summary-day':s.day,'summary-open-exposures':s.open_exposures,'summary-overdue':s.overdue,'summary-exploited-open':s.exploited_open,'summary-risk':s.risk}))$('[data-testid="'+k+'"]').textContent=String(v);const box=$('[data-testid="exposures"]');box.replaceChildren();for(const x of e.exposures){const row=document.createElement('div'),id='exposure-'+x.deployment_id+'/'+x.advisory_id;row.dataset.testid=id;const p=document.createElement('span');p.dataset.testid=id+'-package';p.textContent=x.ecosystem+' '+x.package;const v=document.createElement('span');v.dataset.testid=id+'-version';v.textContent=x.version;const d=document.createElement('span');d.dataset.testid=id+'-due';d.textContent=String(x.fix_by);const st=document.createElement('span');st.dataset.testid=id+'-state';st.textContent=x.exploited?'exploited':x.overdue?'overdue':'open';row.append(p,v,d,st);box.append(row)}$('#error').hidden=true;$('#fleet').hidden=false;shown=true}catch(e){$('#fleet').hidden=true;$('#error').textContent=e.message;$('#error').hidden=false;shown=false}}
$('#open').addEventListener('click',load);$('#refresh').addEventListener('click',()=>{if(shown)load()});$('#ecosystem').addEventListener('change',()=>{if(shown)load()});</script></body></html>'''


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *_args):
        pass
    def do_GET(self): self.dispatch()
    def do_POST(self): self.dispatch()
    def dispatch(self):
        global STATE
        parsed = urlsplit(self.path)
        try:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                validation()
            if length < 0 or length > 64_000_000: validation()
            raw = self.rfile.read(length) if length else b""
            query = parse_qs(parsed.query, keep_blank_values=True)
            with LOCK:
                status, body = process(self.command, parsed.path, query, self.headers, raw)
        except Fault as exc:
            status, body = exc.status, error_body(exc.code, exc.message)
        except Exception:
            status, body = 500, error_body("internal_error", "Internal server error")
        is_html = isinstance(body,dict) and "_html" in body
        payload = b"" if body is None else (body["_html"].encode() if is_html else json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode())
        self.send_response(status)
        if body is not None:
            self.send_header("Content-Type", "text/html; charset=utf-8" if is_html else "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.close_connection = True
        self.send_header("Connection", "close")
        self.end_headers()
        if payload: self.wfile.write(payload)


STATE = normalize_import(load_state())


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
