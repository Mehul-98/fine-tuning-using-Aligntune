"""Day 4 synthetic IT-ticket generator: train / eval / pool splits with disjoint templates."""
import hashlib, json, os, random, re, sys

SEED = 20261119
N_TRAIN, N_EVAL, N_POOL = 600, 150, 300
OUT = "data"

SYSTEM_LONG = (
    "You are an IT support triage assistant. Read the ticket and reply with ONLY a JSON object "
    "with keys category, priority, summary. category is one of: network, identity_access, storage, "
    "compute, database, monitoring, security, other. priority is one of P1 (outage), P2 (major "
    "degradation), P3 (minor or workaround exists), P4 (low urgency or request). "
    "summary is at most 40 words."
)

# (text, short summary, kind). kind: i = incident, r = request. Slots: svc env region region2 team n n2
T = {
 "network": [
  ("DNS lookups for {svc} are timing out from the {env} VPC", "DNS lookups for {svc} timing out", "i"),
  ("VPN keeps disconnecting every {n} minutes for the {team} team", "VPN disconnecting every {n} minutes for {team} team", "i"),
  ("{svc} load balancer is returning intermittent 502s", "Intermittent 502s from {svc} load balancer", "i"),
  ("can't reach {svc} from the office network, ping works but port 443 hangs", "{svc} unreachable on port 443 from office network", "i"),
  ("Packet loss of about {n}% between our {region} and {region2} sites", "Packet loss of {n}% between {region} and {region2}", "i"),
  ("TLS handshake to {svc} fails with connection reset after the firewall change", "TLS handshake to {svc} failing after firewall change", "i"),
  ("High latency to {svc}: p95 went from 80ms to {n}00ms", "High latency to {svc}", "i"),
  ("Security group for {svc} blocks the health-check subnet, targets show unhealthy", "{svc} targets unhealthy, health-check traffic blocked", "i"),
  ("NAT gateway in {region} is dropping connections under load", "NAT gateway dropping connections in {region}", "i"),
  ("Wi-Fi on floor {n} is flapping and video calls drop", "Wi-Fi flapping on floor {n}", "i"),
  ("Route to the {svc} private endpoint disappeared after the peering was recreated", "Missing route to {svc} private endpoint", "i"),
  ("Proxy is rewriting host headers and {svc} requests get 404 from the CDN", "CDN returning 404 for {svc} due to proxy header rewrite", "i"),
 ],
 "identity_access": [
  ("{team} engineer cannot assume the {env} deploy role", "Cannot assume {env} deploy role for {team}", "i"),
  ("SSO login loops back to the sign-in page for {n} users", "SSO login loop affecting {n} users", "i"),
  ("Need read access to the {svc} dashboard for a new joiner", "Access request: {svc} dashboard read access", "r"),
  ("MFA codes are rejected for several people since this morning", "MFA codes rejected for multiple users", "i"),
  ("Service account for {svc} has expired credentials, jobs fail with 401", "Expired service account credentials for {svc}", "i"),
  ("Please add me to the {team} group, I moved teams last week", "Group membership request for {team}", "r"),
  ("Locked out of the admin console after password reset", "Admin console lockout after password reset", "i"),
  ("IAM policy change removed write permission on the {svc} bucket for CI", "CI lost write permission on {svc} bucket", "i"),
  ("SCIM sync is not provisioning new hires into {svc}", "SCIM provisioning to {svc} failing", "i"),
  ("Kubeconfig token for the {env} cluster keeps expiring after a few minutes", "Short-lived kubeconfig tokens on {env} cluster", "i"),
  ("Contractor account needs to be disabled today, offboarding in progress", "Disable contractor account (offboarding)", "r"),
  ("Getting 'AccessDenied' when {team} tries to read the shared {svc} secrets", "AccessDenied on {svc} secrets for {team}", "i"),
 ],
 "storage": [
  ("Disk on {svc}-{n} is 97% full", "Disk on {svc}-{n} at 97%", "i"),
  ("Uploads to the {svc} object bucket fail with 'SlowDown' errors", "Object bucket uploads throttled for {svc}", "i"),
  ("Backup volume for {env} did not mount after reboot", "Backup volume not mounting after reboot", "i"),
  ("PVC for {svc} stuck in Pending, no volume provisioned", "PVC for {svc} stuck Pending", "i"),
  ("NFS share /data/{svc} went read-only", "NFS share for {svc} read-only", "i"),
  ("Nightly snapshot of the {svc} volume failed {n} nights in a row", "Snapshot failing for {svc} volume", "i"),
  ("Running out of inodes on the log volume of {svc}-{n}", "Inode exhaustion on {svc}-{n} log volume", "i"),
  ("Restoring the {svc} archive from cold storage is taking more than {n} hours", "Slow archive restore for {svc}", "i"),
  ("EBS volume attached to {svc}-{n} shows I/O wait of 90%", "High I/O wait on {svc}-{n} volume", "i"),
  ("Lifecycle rule deleted objects we still need in the {svc} bucket", "Lifecycle rule deleted needed objects in {svc} bucket", "i"),
  ("File server quota for the {team} team is full, can't save documents", "{team} file server quota full", "i"),
  ("Ceph reports {n} PGs degraded after the node swap", "Ceph PGs degraded after node swap", "i"),
 ],
 "compute": [
  ("Pods for {svc} stuck in Pending in {env}", "{svc} pods Pending", "i"),
  ("Node {n} has been NotReady since last night", "Node {n} NotReady", "i"),
  ("Autoscaler is not adding capacity for {svc} even though CPU is pegged", "Autoscaler not scaling {svc}", "i"),
  ("{svc} containers keep getting OOMKilled after the last release", "{svc} OOMKilled after release", "i"),
  ("CrashLoopBackOff on {svc}, logs show exit code 1 right after start", "{svc} in CrashLoopBackOff", "i"),
  ("Spot instances for the {svc} batch fleet were all reclaimed, jobs are queued", "Spot reclaim stalled {svc} batch jobs", "i"),
  ("CPU steal is very high on the {svc} VMs in {region}", "High CPU steal on {svc} VMs", "i"),
  ("Cron job for {svc} didn't run last night", "{svc} cron job missed", "i"),
  ("Can't launch new instances, we get InsufficientInstanceCapacity in {region}", "InsufficientInstanceCapacity in {region}", "i"),
  ("Image pull errors (ImagePullBackOff) for {svc} since the registry migration", "ImagePullBackOff for {svc}", "i"),
  ("Deployment of {svc} rolled out but half the replicas never become Ready", "{svc} replicas not becoming Ready", "i"),
  ("Build agents are saturated, CI queue has {n} waiting jobs", "CI build agents saturated", "i"),
 ],
 "database": [
  ("{svc} database replica lag above {n} seconds", "{svc} replica lag above {n}s", "i"),
  ("Connection pool exhausted on {svc}, we see 'too many connections'", "Connection pool exhausted on {svc}", "i"),
  ("Slow query on the {svc} orders table, p99 is {n}s", "Slow query on {svc} orders table", "i"),
  ("Deadlocks in the {svc} database since the schema migration", "Deadlocks after {svc} schema migration", "i"),
  ("Failover on the {svc} primary didn't promote the standby", "{svc} failover did not promote standby", "i"),
  ("Need a read-only DB user for analytics on {svc}", "Request: read-only DB user for {svc}", "r"),
  ("Redis cache for {svc} is evicting keys aggressively, hit rate dropped to {n}%", "Redis eviction and low hit rate for {svc}", "i"),
  ("Point-in-time restore of {svc} to yesterday 14:00 please", "PITR restore request for {svc}", "r"),
  ("Vacuum on the {svc} Postgres has been running {n} hours and blocks writes", "Long-running vacuum blocking {svc} writes", "i"),
  ("MySQL for {svc} keeps growing {n} GB per day because binlogs are not purged", "Binlogs not purged on {svc} MySQL", "i"),
  ("Migration to the new {svc} schema failed halfway, tables in inconsistent state", "Failed schema migration for {svc}", "i"),
  ("Mongo cluster for {svc} shows election storms every few minutes", "Mongo election storms for {svc}", "i"),
 ],
 "monitoring": [
  ("No metrics from {svc} since the {env} deploy", "Metrics missing from {svc}", "i"),
  ("Pager noise: {n} duplicate alerts for {svc} overnight", "Duplicate alerts for {svc}", "i"),
  ("Dashboard for {team} shows stale data", "Stale dashboard for {team}", "i"),
  ("Alert for {svc} error rate never fires even though errors are visible in logs", "{svc} error-rate alert not firing", "i"),
  ("Log pipeline is {n} hours behind, Kibana searches return nothing recent", "Log pipeline delayed {n}h", "i"),
  ("Grafana panels time out when loading the {svc} board", "Grafana timeouts on {svc} board", "i"),
  ("Need an SLO alert for the {svc} login flow", "Request: SLO alert for {svc} login", "r"),
  ("Prometheus scrape of {svc} fails with context deadline exceeded", "Prometheus scrape failing for {svc}", "i"),
  ("Tracing spans are missing for {svc}, sampling seems to be 0", "Missing traces for {svc}", "i"),
  ("On-call rotation in the pager tool is wrong, alerts go to someone on leave", "Pager rotation misconfigured", "i"),
  ("Synthetic check for {svc} flaps between red and green every few minutes", "Flapping synthetic check for {svc}", "i"),
  ("Alertmanager silences expired early and woke people up", "Alertmanager silences expiring early", "i"),
 ],
 "security": [
  ("Suspicious logins to the {svc} admin panel from an unfamiliar country", "Suspicious admin logins on {svc}", "i"),
  ("Dependabot flags a critical CVE in the {svc} base image", "Critical CVE in {svc} base image", "i"),
  ("An API key for {svc} was committed to a public repo", "Leaked {svc} API key in public repo", "i"),
  ("Phishing email reported by {n} people in the {team} team", "Phishing campaign reported by {team}", "i"),
  ("WAF is blocking legitimate {svc} traffic after the ruleset update", "WAF false positives on {svc}", "i"),
  ("Security scan found an S3 bucket for {svc} with public read", "Public S3 bucket for {svc}", "i"),
  ("Certificate for {svc} expires in {n} days and the renewal job is failing", "Certificate expiring for {svc}, renewal failing", "i"),
  ("Need a pen-test window for the {svc} release next month", "Request: pen-test window for {svc}", "r"),
  ("Malware alert from the endpoint agent on the laptop of a {team} engineer", "Endpoint malware alert on {team} laptop", "i"),
  ("Audit log shows {n} failed sudo attempts on {svc}-{n2} at 03:00", "Repeated failed sudo on {svc} host", "i"),
  ("Secrets scanning found hard-coded database passwords in the {svc} repo", "Hard-coded DB passwords in {svc} repo", "i"),
  ("Please rotate all tokens issued before my laptop was lost", "Token rotation after lost laptop", "r"),
 ],
 "other": [
  ("Where can I find the runbook for {svc}? the wiki link is dead", "Runbook link broken for {svc}", "r"),
  ("Request for a second monitor and a standing desk", "Hardware request: monitor and desk", "r"),
  ("Feedback: the new ticket form is confusing, too many required fields", "Feedback on ticket form", "r"),
  ("Can we get a license for the {svc} diagramming tool for the {team} team?", "License request for {svc} tool", "r"),
  ("Meeting room booking system shows rooms free that are actually taken", "Meeting room booking inaccuracy", "i"),
  ("Please schedule a knowledge-sharing session on {svc} architecture", "Request: {svc} architecture session", "r"),
  ("Thanks for fixing the issue last week, closing this one", "Thank-you and closing note", "r"),
  ("Printer on floor {n} is out of toner", "Printer out of toner on floor {n}", "i"),
 ],
}
# Whole templates held out for eval (index within each category list).
EVAL_IDX = {c: ({3, 7} if c == "other" else {2, 6, 10}) for c in T}
CAT_W = {"network": 17, "identity_access": 15, "storage": 12, "compute": 16,
         "database": 12, "monitoring": 11, "security": 11, "other": 6}
SEC_ALWAYS_P2 = {0, 1, 2, 5, 8, 10}  # security incident templates are at least P2

SVC = ["billing", "search", "auth", "ingest", "checkout", "payments-api", "notifications", "inventory"]
TEAM = ["platform", "data", "mobile", "payments", "growth", "support"]
REGION = ["us-east-1", "eu-west-1", "ap-south-1", "us-west-2"]
IMPACT = {
 "P1": ["Customers are affected and {svc} is effectively down.", "Full outage, revenue impact, please page someone.",
        "Production is down for all users.", "This is blocking every customer right now.", "Sev1: no workaround, customer-facing."],
 "P2": ["A good chunk of users see errors, but it is not a full outage.", "Degraded for some customers; we have a partial workaround.",
        "Noticeable impact on production traffic.", "Several teams are blocked, no customer outage yet.", "Impact is growing but the service is still up."],
 "P3": ["Annoying but we have a workaround.", "Only the {team} team is affected, no customer impact.",
        "Not blocking anything yet.", "Moderate impact, can wait for business hours.", "Affects a single user."],
 "P4": ["Low priority, whenever you get a chance.", "Nice to have, no rush.", "Not urgent at all.",
        "Cosmetic, no impact on users.", "For the backlog."],
}
OPEN = ["", "", "Hi team,", "Hello,", "Hey folks -", "FYI:", "Urgent!!", "Quick one:", "[{env}]"]
CLOSE = ["", "", "Thanks!", "Please advise.", "cc @{handle}", "-- {name}", "Regards, {name}"]
DETAIL = ["Seen first at {hh}:{mm} UTC.", "Request id: {rid}.", "Region: {region}.", "Started right after the {change}.",
          "Ticket created via email.", "Ran {tool} but the output looks fine."]
CHANGE = ["last deploy", "config rollout", "maintenance window", "version upgrade", "access review"]
TOOL = ["kubectl describe", "the diagnostics script", "a restart", "the usual runbook", "curl"]
NAMES = ["sam", "priya", "lee", "ana", "omar", "kim"]
LEVELS = ["P1", "P2", "P3", "P4"]


def typo(s, rng):
    words = s.split(" ")
    cand = [i for i, w in enumerate(words) if len(w) > 5 and w.isalpha()]
    if not cand:
        return s
    i = rng.choice(cand)
    w = words[i]
    j = rng.randrange(1, len(w) - 2)
    words[i] = w[:j] + w[j + 1] + w[j] + w[j + 2:]
    return " ".join(words)


def make_ticket(rng, cat, tidx, pool_templates):
    text, short, kind = T[cat][tidx]
    slots = dict(svc=rng.choice(SVC), team=rng.choice(TEAM), region=rng.choice(REGION), n=rng.randint(2, 60), n2=rng.randint(1, 9),
                 env=rng.choice(["prod", "prod", "prod", "staging", "dev"]))
    slots["region2"] = rng.choice([r for r in REGION if r != slots["region"]])
    if kind == "r":
        sev = rng.choices(LEVELS[2:], [45, 55])[0]
    else:
        sev = rng.choices(LEVELS, [12, 38, 40, 10])[0]
    if cat == "security" and tidx in SEC_ALWAYS_P2 and sev in ("P3", "P4"):
        sev = rng.choice(["P1", "P2"])
    if sev in ("P1", "P2") and rng.random() < 0.9:
        slots["env"] = "prod"
    elif sev in ("P3", "P4") and rng.random() < 0.7:
        slots["env"] = rng.choice(["staging", "dev"])
    flags = {"ambiguous_category": False, "conflicting_priority_cue": False, "no_impact_line": False}
    impact_level = sev
    r = rng.random()
    if r < 0.15:
        flags["no_impact_line"] = True
        sev = "P2" if slots["env"] == "prod" else "P3"   # rule when no impact line is given
        impact = None
    else:
        if r < 0.21:
            flags["conflicting_priority_cue"] = True
            k = LEVELS.index(sev) + rng.choice([-1, 1])
            impact_level = LEVELS[min(3, max(0, k))]
        impact = rng.choice(IMPACT[impact_level]).format(**slots)
    body = text.format(**slots)
    parts = [body[0].upper() + body[1:] + ("" if body.endswith(("?", ".")) else ".")]
    if rng.random() < 0.12:
        flags["ambiguous_category"] = True
        ocat, oidx = rng.choice([(c, i) for (c, i) in pool_templates if c != cat])
        o = T[ocat][oidx][0].format(**{**slots, "svc": rng.choice(SVC)})
        parts.append(rng.choice(["Also noticed: ", "Might be related: ", "Side note: "]) + o[0].lower() + o[1:] + ".")
    for d in rng.sample(DETAIL, rng.choice([0, 0, 1, 2])):
        parts.append(d.format(hh=rng.randint(0, 23), mm=rng.randint(0, 59), rid="req-%05d" % rng.randint(0, 99999),
                              region=slots["region"], change=rng.choice(CHANGE), tool=rng.choice(TOOL)))
    if impact:
        parts.insert(rng.randint(1, len(parts)), impact)
    msg = " ".join(parts)
    o = rng.choice(OPEN).format(env=slots["env"])
    c = rng.choice(CLOSE).format(handle=rng.choice(NAMES) + "-oncall", name=rng.choice(NAMES))
    msg = " ".join(x for x in (o, msg, c) if x)
    if rng.random() < 0.12:
        msg = msg.lower()
    if rng.random() < 0.10:
        msg = typo(msg, rng)
    summ = short.format(**slots)
    summ = summ[0].upper() + summ[1:] + " in " + slots["env"] + (". Customer impact." if sev == "P1" else ".")
    return msg, {"category": cat, "priority": sev, "summary": summ}, flags


def build(rng, n, side, seen):
    pool = [(c, i) for c in T for i in range(len(T[c])) if (i in EVAL_IDX[c]) == (side == "eval")]
    cats = list(CAT_W)
    rows = []
    while len(rows) < n:
        cat = rng.choices(cats, [CAT_W[c] for c in cats])[0]
        cand = [i for (c, i) in pool if c == cat]
        tidx = rng.choice(cand)
        msg, gold, flags = make_ticket(rng, cat, tidx, pool)
        key = re.sub(r"\W+", " ", msg.lower()).strip()
        if key in seen:
            continue
        seen.add(key)
        rows.append({"id": f"{side}-{len(rows):04d}", "template_id": f"{cat}:{tidx}", "ticket": msg, "gold": gold, "flags": flags})
    return rows


def shingles(s, k=4):
    w = re.sub(r"\W+", " ", s.lower()).split()
    return {" ".join(w[i:i + k]) for i in range(max(1, len(w) - k + 1))}


def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def main():
    os.makedirs(OUT, exist_ok=True)
    rng = random.Random(SEED)
    seen = set()
    train = build(rng, N_TRAIN, "train", seen)
    pool = build(rng, N_POOL, "train", seen)
    for r in pool:
        r["id"] = r["id"].replace("train-", "pool-")
    ev = build(rng, N_EVAL, "eval", seen)

    with open(f"{OUT}/tickets_train.jsonl", "w") as f:
        for r in train:
            f.write(json.dumps({"messages": [{"role": "system", "content": SYSTEM_LONG},
                                             {"role": "user", "content": r["ticket"]},
                                             {"role": "assistant", "content": json.dumps(r["gold"])}]}) + "\n")
    for name, rows in (("eval", ev), ("pool", pool)):
        with open(f"{OUT}/tickets_{name}.jsonl", "w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
    with open(f"{OUT}/train_meta.jsonl", "w") as f:
        for r in train:
            f.write(json.dumps({k: r[k] for k in ("id", "template_id", "ticket", "gold", "flags")}) + "\n")

    # leakage checks
    tr_t = {r["template_id"] for r in train + pool}
    ev_t = {r["template_id"] for r in ev}
    assert not tr_t & ev_t, "template overlap between train and eval"
    sh_train = [shingles(r["ticket"]) for r in train + pool]
    worst = 0.0
    for r in ev:
        a = shingles(r["ticket"])
        worst = max(worst, max(len(a & b) / len(a | b) for b in sh_train))
    assert worst < 0.6, "near-duplicate leakage"
    dist = lambda rows, k: {v: sum(1 for r in rows if r["gold"][k] == v) for v in sorted({r["gold"][k] for r in rows})}
    man = {
        "seed": SEED, "generator_sha256": sha(__file__),
        "counts": {"train": len(train), "eval": len(ev), "pool": len(pool)},
        "templates": {"train_side": len(tr_t), "eval_side": len(ev_t), "overlap": 0},
        "max_4gram_jaccard_eval_vs_train": round(worst, 3),
        "category_dist": {"train": dist(train, "category"), "eval": dist(ev, "category")},
        "priority_dist": {"train": dist(train, "priority"), "eval": dist(ev, "priority")},
        "ambiguous_category_pct": {"train": round(100 * sum(r["flags"]["ambiguous_category"] for r in train) / len(train), 1),
                                   "eval": round(100 * sum(r["flags"]["ambiguous_category"] for r in ev) / len(ev), 1)},
        "files": {n: sha(f"{OUT}/{n}") for n in ("tickets_train.jsonl", "tickets_eval.jsonl", "tickets_pool.jsonl")},
    }
    json.dump(man, open(f"{OUT}/manifest.json", "w"), indent=2)
    print(json.dumps(man, indent=2))
    print("LEAKAGE_OK: 0 shared templates, 0 exact duplicates, max 4-gram Jaccard %.3f" % worst)


if __name__ == "__main__":
    main()
