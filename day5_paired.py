"""Side-by-side priority/category accuracy by ticket type plus per-ticket flips (n=150 is small: look at the flips, not just the means)."""
import json, math, sys

a_name = sys.argv[1] if len(sys.argv) > 1 else "sft-day4"
b_name = sys.argv[2] if len(sys.argv) > 2 else "dpo-day5"
load = lambda n: {p["id"]: p for p in map(json.loads, open(f"results/{n}_predictions.jsonl"))}
A, B = load(a_name), load(b_name)
kinds = {"clean": lambda p: not any(p["flags"].values()), "no impact line": lambda p: p["flags"]["no_impact_line"],
         "conflicting cue": lambda p: p["flags"]["conflicting_priority_cue"]}


def acc(rows, key):
    return sum(p[key] for p in rows) / len(rows)


print(f"{'priority accuracy by ticket type':34s}{a_name:>26s}{b_name:>26s}   n")
for k, f in kinds.items():
    ids = [i for i in A if f(A[i])]
    print(f"  {k:32s}{acc([A[i] for i in ids], 'priority_ok'):26.3f}{acc([B[i] for i in ids], 'priority_ok'):26.3f}  {len(ids)}")
print(f"  {'all':32s}{acc(A.values(), 'priority_ok'):26.3f}{acc(B.values(), 'priority_ok'):26.3f}  {len(A)}")
print(f"  {'category accuracy (all)':32s}{acc(A.values(), 'category_ok'):26.3f}{acc(B.values(), 'category_ok'):26.3f}  {len(A)}")
for key in ("priority_ok", "category_ok"):
    fixed = sum((not A[i][key]) and B[i][key] for i in A)
    broke = sum(A[i][key] and not B[i][key] for i in A)
    n, k = fixed + broke, min(fixed, broke)
    p = min(1.0, 2 * sum(math.comb(n, j) for j in range(k + 1)) / 2 ** n) if n else 1.0
    print(f"{key:12s} tickets fixed by {b_name}: {fixed:3d}   broken: {broke:3d}   exact sign-test p = {p:.2f}")
