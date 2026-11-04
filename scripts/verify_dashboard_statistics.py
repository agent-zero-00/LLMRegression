"""Independent reference calculations from genuine validated provider captures."""

import sys
sys.path.insert(0,str(__import__('pathlib').Path(__file__).resolve().parents[1]))
import json
import math
from collections import defaultdict
from pathlib import Path
from llmregression.dashboard import DashboardState, load_run

state = DashboardState().snapshot()
groups = defaultdict(lambda: {"ollama_a": [], "ollama_b": []})
for run in state["runs"]:
    if type(run.get("max_output_tokens")) is not int:
        continue
    key = json.dumps([run["alignment"], run["max_output_tokens"],run.get("comparison_kind","prompt_change"),
                      run.get("generation_contract_sha256")], separators=(",", ":"))
    groups[key][run["provider"]].append(run)
matched = []
for group in groups.values():
    count = min(len(group["ollama_a"]), len(group["ollama_b"]))
    for provider in ("ollama_a", "ollama_b"):
        matched.extend(sorted(group[provider], key=lambda r: r["captured_at_utc"], reverse=True)[:count])
assert sum(r["case_count"] for r in matched if r["provider"] == "ollama_a") == sum(r["case_count"] for r in matched if r["provider"] == "ollama_b")
eligible = [g for g in groups.values() if g["ollama_a"] and g["ollama_b"]]
best = max(eligible, key=lambda g: g["ollama_a"][0]["case_count"])
a, b = (load_run(best[p][0]["id"]) for p in ("ollama_a", "ollama_b"))
other = {c["id"]: c for c in b["cases"]}
g_only = sum(c["candidate"]["passed"] and not other[c["id"]]["candidate"]["passed"] for c in a["cases"])
o_only = sum(not c["candidate"]["passed"] and other[c["id"]]["candidate"]["passed"] for c in a["cases"])
n = g_only + o_only
probability = min(1.0, 2 * sum(math.comb(n, k) for k in range(min(g_only, o_only) + 1)) / 2 ** n)
intervals = []
z = 1.959963984540054
for item in (a,b):
    count = item["summary"]["case_count"]
    p = item["summary"]["candidate_passed"] / count
    scale = 1 + z*z/count
    midpoint = (p + z*z/(2*count)) / scale
    margin = z * math.sqrt(p*(1-p)/count + z*z/(4*count*count)) / scale
    intervals.append([max(0, midpoint-margin), min(1, midpoint+margin)])
bundle = {"state": state, "a": a, "b": b, "reference": {"ids": sorted(r["id"] for r in matched), "p": probability, "intervals": intervals, "g_only":g_only,"o_only":o_only}}
Path("work/ollama_statistics_evidence.json").write_text(json.dumps(bundle), encoding="utf-8")
print(f"REAL_EVIDENCE_EXPORT runs={len(state['runs'])} matched_runs={len(matched)} paired_questions={len(a['cases'])}")
