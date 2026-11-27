"""Day 5: build DPO preference pairs from the 300-ticket POOL split only.

chosen   = gold answer (JSON, same key order as the SFT data)
rejected = the sft-day4 model's raw output where it was wrong, otherwise a controlled corruption of gold.
The eval split is opened read-only for the leakage check (ticket text + template ids; gold labels are never read).
"""
import collections, hashlib, json, os, random, re, sys

sys.path.insert(0, ".")
from make_tickets_v2 import SYSTEM_LONG, shingles  # noqa: E402

SEED = 20261120
POOL = "data/tickets_pool.jsonl"
EVAL = "data/tickets_eval.jsonl"
PRED = "pool_runs/pool-sft-day4_predictions.jsonl"
OUT = "data/dpo_pairs.jsonl"
META = "data/dpo_pairs_meta.jsonl"
MANIFEST = "data/dpo_manifest.json"
LEVELS = ["P1", "P2", "P3", "P4"]
CONFUSABLE = {"network": "compute", "identity_access": "security", "storage": "database", "compute": "network",
              "database": "storage", "monitoring": "compute", "security": "identity_access", "other": "monitoring"}
INVENTED = ["printers", "hardware", "dns", "access", "logging", "cloud", "billing"]


def read(path):
    return [json.loads(line) for line in open(path)]


def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def dump(obj):
    return json.dumps(obj, ensure_ascii=False)


def corrupt(gold, flags, rng):
    g = dict(gold)
    if flags["no_impact_line"] and rng.random() < 0.8:
        g["priority"] = "P3" if gold["priority"] == "P2" else "P2"
        return g, "env_rule_inverted"
    x = rng.random()
    if flags["no_impact_line"] or x < 0.65:
        k = LEVELS.index(gold["priority"])
        opts = [j for j in (k - 1, k + 1) if 0 <= j <= 3]
        g["priority"] = LEVELS[rng.choice(opts)]
        return g, "priority_shift"
    if x < 0.90:
        g["category"] = CONFUSABLE[gold["category"]]
        return g, "category_confusable"
    g["category"] = rng.choice(INVENTED)
    return g, "category_invented"


def main():
    rng = random.Random(SEED)
    pool = {r["id"]: r for r in read(POOL)}
    preds = read(PRED)
    assert {p["id"] for p in preds} == set(pool), "predictions must cover exactly the pool split"
    pairs, metas = [], []
    for p in preds:
        r = pool[p["id"]]
        flags = r["flags"]
        failed = p["failure_kinds"] or not (p["json_strict"] and p["schema_valid"] and p["category_ok"] and p["priority_ok"])
        if failed:
            rejected, source = p["raw"], "model_failure"
        else:
            rej, source = corrupt(r["gold"], flags, rng)
            rejected = dump(rej)
        chosen = dump(r["gold"])
        assert chosen != rejected
        pairs.append({"prompt": [{"role": "system", "content": SYSTEM_LONG}, {"role": "user", "content": r["ticket"]}],
                      "chosen": [{"role": "assistant", "content": chosen}],
                      "rejected": [{"role": "assistant", "content": rejected}]})
        contrast = []
        try:
            rj = json.loads(rejected)
            contrast = [k for k in ("category", "priority", "summary") if rj.get(k) != r["gold"][k]]
        except Exception:
            contrast = ["invalid_json"]
        kind = [k for k in ("no_impact_line", "conflicting_priority_cue") if flags[k]] or ["clean"]
        metas.append({"id": r["id"], "template_id": r["template_id"], "source": source, "kind": kind[0],
                      "contrast": contrast, "gold_priority": r["gold"]["priority"],
                      "rejected_priority": json.loads(rejected).get("priority") if "invalid_json" not in contrast else None})
    order = list(range(len(pairs)))
    rng.shuffle(order)
    pairs = [pairs[i] for i in order]
    metas = [metas[i] for i in order]
    with open(OUT, "w") as f:
        f.writelines(dump(x) + "\n" for x in pairs)
    with open(META, "w") as f:
        f.writelines(dump(x) + "\n" for x in metas)

    print(f"pairs written: {len(pairs)}  -> {OUT}")
    by_src = collections.Counter(m["source"] for m in metas)
    print("source:", dict(by_src))
    print("rejected built by (model_failure counted by ticket kind):")
    for (src, kind), c in sorted(collections.Counter((m["source"], m["kind"]) for m in metas).items()):
        print(f"  {src:14s} {kind:26s} {c}")
    cor = collections.Counter(m["source"] for m in metas if m["source"] != "model_failure")
    print("corruption types:", dict(cor))
    prio = sum("priority" in m["contrast"] for m in metas)
    cat = sum("category" in m["contrast"] for m in metas)
    print(f"pairs whose contrast includes priority: {prio} ({prio / len(metas):.0%}); category: {cat} ({cat / len(metas):.0%})")
    fails = [m for m in metas if m["source"] == "model_failure"]
    over = sum(LEVELS.index(m["rejected_priority"]) < LEVELS.index(m["gold_priority"]) for m in fails)
    print(f"model failures: {len(fails)}; over-prioritised (model more urgent than gold): {over}; under-prioritised: {len(fails) - over}")
    print("pairs per gold priority:", dict(sorted(collections.Counter(m["gold_priority"] for m in metas).items())))

    ev = read(EVAL)
    pool_t = {r["template_id"] for r in pool.values()}
    eval_t = {r["template_id"] for r in ev}
    norm = lambda s: re.sub(r"\W+", " ", s.lower()).strip()
    eval_norm = {norm(r["ticket"]) for r in ev}
    eval_sh = [shingles(r["ticket"]) for r in ev]
    used = {pr["prompt"][1]["content"] for pr in pairs}
    worst = 0.0
    for t in used:
        a = shingles(t)
        for b in eval_sh:
            worst = max(worst, len(a & b) / len(a | b))
    checks = {
        "pairs_prompts_all_from_pool": used == {r["ticket"] for r in pool.values()},
        "pair_ids_all_pool": all(m["id"].startswith("pool-") for m in metas),
        "template_overlap_with_eval": sorted(pool_t & eval_t),
        "exact_duplicate_vs_eval": sum(norm(t) in eval_norm for t in used),
        "max_4gram_jaccard_vs_eval": round(worst, 3),
    }
    ok = (checks["pairs_prompts_all_from_pool"] and checks["pair_ids_all_pool"] and not checks["template_overlap_with_eval"]
          and checks["exact_duplicate_vs_eval"] == 0 and worst < 0.6)
    print("leakage check vs eval:", json.dumps(checks))
    print("LEAKAGE_OK" if ok else "LEAKAGE_FAIL")
    m = json.load(open("data/manifest.json"))
    json.dump({"pairs": len(pairs), "sha256_pairs": sha(OUT), "sha256_pool": sha(POOL), "sha256_eval": sha(EVAL),
               "source": dict(by_src), "corruption_types": dict(cor), "leakage": checks, "day4_manifest_keys": list(m)},
              open(MANIFEST, "w"), indent=2)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
