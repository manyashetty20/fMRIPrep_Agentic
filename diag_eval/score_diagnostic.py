#!/usr/bin/env python3
"""
score_diagnostic.py - score the Diagnostic Agent on labelled real error logs.

Usage (run from the repository root, venv active):
    python diag_eval/score_diagnostic.py predict [--llm-only]
    # open diag_eval/predictions.csv, fix any wrong *_label in the *_review columns
    python diag_eval/score_diagnostic.py score [--no-review]   # --no-review ignores all manual overrides
    python diag_eval/score_diagnostic.py kappa labelsA.csv labelsB.csv

Inputs : diag_eval/label_own.csv, diag_eval/label_neurostars.csv
         (column true_label filled in; rows labelled 'skip' or empty are ignored)
Outputs: diag_eval/predictions.csv, diag_eval/results.json

It calls the real DiagnosticAgent. Metrics events are silenced so nothing is
written to output/metrics.
"""
import csv, json, math, re, sys, time,os
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

D = Path("diag_eval")
SOURCES = [D / "label_own.csv", D / "label_neurostars.csv"]
PRED = D / "predictions.csv"

LABELS = {"missing_tr", "invalid_json", "missing_readout", "syn_pe_absent", "fieldmap_other", "oom",
          "freesurfer_license", "surface_recon", "registration", "cli_invalid_flag", "docker_env",
          "bids_other", "other"}

# keyword -> label, checked in order (specific before generic)
MAP = [
    (r"naming conflict", "naming_conflict"),          # rule label with no ground-truth class: always counted wrong
    (r"clipp|over-stripped|under-stripped|retained", "qa_other"),
    (r"out.of.memory|oom|exit code 137|killed", "oom"),
    (r"phaseencoding|syn sdc|fieldmap-less", "syn_pe_absent"),
    (r"repetition ?time|\bTR\b", "missing_tr"),
    (r"readout", "missing_readout"),
    (r"json", "invalid_json"),
    (r"license", "freesurfer_license"),
    (r"tty|docker|daemon|permission|mount", "docker_env"),
    (r"unrecognized|unrecognised|invalid (flag|argument|option|choice)|command.line (flag|argument)|"
     r"hallucinat|--session-id|participant.label", "cli_invalid_flag"),
    (r"fieldmap|field map|distortion|susceptib|sdc", "fieldmap_other"),
    (r"recon-all|surface|freesurfer", "surface_recon"),
    (r"mni|normali[sz]ation|registration|coregistration", "registration"),
    (r"bids|validator|metadata|sidecar", "bids_other"),
]


def root_cause(report):
    """Root-cause sentence. Handles markdown ('**ROOT CAUSE:**' with the sentence on the next line)."""
    lines = (report or "").splitlines()
    for i, line in enumerate(lines):
        s = line.strip().lstrip("#").lstrip("*").strip()
        if s.upper().startswith("ROOT CAUSE"):
            rest = (s.split(":", 1)[1] if ":" in s else "").replace("*", "").strip()
            j = i + 1
            while not rest and j < len(lines):
                nxt = lines[j].replace("*", "").strip()
                if nxt.upper().startswith("EVIDENCE"):
                    break
                rest, j = nxt, j + 1
            return rest
    return (report or "").strip().splitlines()[0] if report else ""


def map_label(text):
    t = (text or "")
    for pat, lab in MAP:
        if re.search(pat, t, re.I):
            return lab
    return "other"


def is_abstain(report):
    return "no recognised pattern" in (report or "")


def clopper_pearson(k, n, alpha=0.05):
    """Exact two-sided CI, pure Python (bisection on the binomial CDF)."""
    if n == 0:
        return (float("nan"), float("nan"))
    def cdf(x, p):  # P(X <= x)
        return sum(math.comb(n, i) * p**i * (1 - p)**(n - i) for i in range(0, x + 1))
    def solve(f):  # f must be increasing in p; returns root in [0, 1]
        lo, hi = 0.0, 1.0
        for _ in range(80):
            mid = (lo + hi) / 2
            if f(mid) < 0:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2
    lower = 0.0 if k == 0 else solve(lambda p: (1 - cdf(k - 1, p)) - alpha / 2)   # P(X>=k | p) = alpha/2
    upper = 1.0 if k == n else solve(lambda p: alpha / 2 - cdf(k, p))             # P(X<=k | p) = alpha/2
    return (lower, upper)


def fmt(k, n):
    if n == 0:
        return "n/a"
    lo, hi = clopper_pearson(k, n)
    return f"{k}/{n} = {100*k/n:.0f}% (95% CI {100*lo:.0f}-{100*hi:.0f}%)"


def load_rows():
    rows = []
    for f in SOURCES:
        if not f.exists():
            continue
        for r in csv.DictReader(open(f, newline="", encoding="utf-8")):
            lab = (r.get("true_label") or "").strip()
            if lab and lab != "skip":
                if lab not in LABELS:
                    sys.exit(f"Unknown label '{lab}' in {f.name} row {r['id']}; allowed: {sorted(LABELS)}")
                rows.append(r)
    return rows


def make_agent(mode):
    import config_loader as cl
    cfg = None
    err = None
    for fn in ("load_config", "get_config", "load"):
        if hasattr(cl, fn):
            try:
                cfg = getattr(cl, fn)(); break
            except Exception as e:
                err = e
    if cfg is None and hasattr(cl, "Config"):
        try:
            cfg = cl.Config()
        except Exception as e:
            err = e
    if cfg is None:
        sys.exit(f"Could not build a Config ({err}). Names in config_loader: "
                 f"{[n for n in dir(cl) if not n.startswith('_')]}")
    try:
        setattr(cfg, "diagnosis_mode", mode)
    except Exception:
        try:
            cfg._cfg["agents.diagnosis_mode"] = mode
        except Exception as e:
            sys.exit(f"Could not set diagnosis_mode ({e}).")
    if (cfg.diagnosis_mode or "").strip() != mode:
        sys.exit(f"diagnosis_mode is '{cfg.diagnosis_mode}', expected '{mode}'. Paste 'grep -n diagnosis_mode config_loader.py'.")
    import agents.diagnostic_agent as da
    da.emit = lambda *a, **k: None            # do not write metrics events
    return da.DiagnosticAgent(cfg)


def run_llm(agent, log):
    for attempt in (1, 2):
        try:
            return agent.diagnose_crash(log)
        except Exception as e:
            err = str(e)[:200]
            time.sleep(5)
    return f"ROOT CAUSE: LLM_ERROR {err}"


def predict(with_llm_only):
    rows = load_rows()
    if not rows:
        sys.exit("No labelled rows found. Fill true_label in diag_eval/label_*.csv first.")
    a_rules = make_agent("regex_only")
    a_fb = make_agent("regex_llm_fallback")
    a_llm = make_agent("llm_only") if with_llm_only else None
    out = []
    for i, r in enumerate(rows, 1):
        log = r["log_text"]
        rules = a_rules.diagnose_crash(log)
        ab = is_abstain(rules)
        fb = run_llm(a_fb, log) if ab else rules
        rec = dict(id=r["id"], source=r["source"], true_label=r["true_label"].strip(),
                   rules_abstain=int(ab), rules_root_cause=root_cause(rules), rules_label="" if ab else map_label(root_cause(rules)),
                   rules_review="", fallback_root_cause=root_cause(fb), fallback_label=map_label(root_cause(fb)),
                   fallback_review="", llm_only_root_cause="", llm_only_label="", llm_only_review="")
        if a_llm is not None:
            lo = run_llm(a_llm, log)
            rec["llm_only_root_cause"] = root_cause(lo)
            rec["llm_only_label"] = map_label(root_cause(lo))
        out.append(rec)
        print(f"[{i}/{len(rows)}] {r['id']}: true={rec['true_label']} rules={'ABSTAIN' if ab else rec['rules_label']} "
              f"fallback={rec['fallback_label']}", flush=True)
        if ab or a_llm is not None:
            time.sleep(1)
    if PRED.exists():
        PRED.rename(D / f"predictions_prev_{int(time.time())}.csv")   # never overwrite reviewed work
    with open(PRED, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, list(out[0].keys())); w.writeheader(); w.writerows(out)
    print(f"\nWrote {PRED}. Read the *_root_cause columns and, where the automatic *_label is wrong,"
          " type the correct label into the matching *_review column. Then run: score")


NO_REVIEW = False


def pick(r, kind):
    if NO_REVIEW:
        return r.get(f"{kind}_label") or ""
    rev = (r.get(f"{kind}_review") or "").strip()
    return rev if rev else (r.get(f"{kind}_label") or "")


def score():
    rows = list(csv.DictReader(open(PRED, newline="", encoding="utf-8")))
    ov = [(r["id"], k, r.get(f"{k}_label"), r.get(f"{k}_review"), r["true_label"])
          for r in rows for k in ("rules", "fallback", "llm_only") if (r.get(f"{k}_review") or "").strip()]
    print(f"Review overrides in use: {len(ov)}  (use them ONLY to fix how the agent's sentence was mapped;"
          " never to enter the true label)")
    for rid, k, auto, rev, true in ov:
        flag = "  <-- equals the TRUE label but differs from the agent's own sentence: check!" if rev == true != auto else ""
        print(f"  {rid} {k}: auto={auto} -> review={rev} (true={true}){flag}")
    res = {}
    for grp in ("own_seen", "neurostars_heldout", "all"):
        g = [r for r in rows if grp == "all" or r["source"] == grp]
        n = len(g)
        if n == 0:
            continue
        fired = [r for r in g if r["rules_abstain"] == "0"]
        rules_correct = sum(1 for r in fired if pick(r, "rules") == r["true_label"])
        fb_correct = sum(1 for r in g if pick(r, "fallback") == r["true_label"])
        ab = [r for r in g if r["rules_abstain"] == "1"]
        ab_fb_correct = sum(1 for r in ab if pick(r, "fallback") == r["true_label"])
        d = dict(n=n, rules_fired=len(fired), rules_correct_when_fired=rules_correct,
                 rules_overall_correct=rules_correct, abstained=len(ab),
                 fallback_overall_correct=fb_correct, fallback_correct_on_abstained=ab_fb_correct)
        if any(r.get("llm_only_label") for r in g):
            lo = sum(1 for r in g if pick(r, "llm_only") == r["true_label"])
            d["llm_only_correct"] = lo
        res[grp] = d
        print(f"\n=== {grp} (N={n}) ===")
        print(f"Rules: coverage         {fmt(len(fired), n)}")
        print(f"Rules: precision (fired) {fmt(rules_correct, len(fired))}")
        print(f"Rules: overall accuracy  {fmt(rules_correct, n)}   (abstentions count as wrong)")
        print(f"Rules+LLM fallback: overall accuracy {fmt(fb_correct, n)}")
        print(f"LLM fallback on the {len(ab)} abstained logs: {fmt(ab_fb_correct, len(ab))}")
        if "llm_only_correct" in d:
            print(f"LLM only (all logs): {fmt(d['llm_only_correct'], n)}")
    # confusion list of errors for the paper's error analysis
    errs = [r for r in rows if pick(r, "fallback") != r["true_label"]]
    print(f"\n{len(errs)} errors for rules+fallback (id, true -> predicted):")
    for r in errs:
        print(f"  {r['id']}: {r['true_label']} -> {pick(r, 'fallback')}  [{r['fallback_root_cause'][:70]}]")
    json.dump(res, open(D / "results.json", "w"), indent=2)
    print(f"\nSaved {D/'results.json'}")


def kappa(fa, fb):
    a = {r["id"]: r["true_label"].strip() for r in csv.DictReader(open(fa, newline="", encoding="utf-8"))}
    b = {r["id"]: r["true_label"].strip() for r in csv.DictReader(open(fb, newline="", encoding="utf-8"))}
    ids = [i for i in a if i in b and a[i] and b[i] and a[i] != "skip" and b[i] != "skip"]
    n = len(ids)
    if n == 0:
        sys.exit("No overlapping labelled ids.")
    po = sum(a[i] == b[i] for i in ids) / n
    cats = set(a[i] for i in ids) | set(b[i] for i in ids)
    pe = sum((sum(a[i] == c for i in ids) / n) * (sum(b[i] == c for i in ids) / n) for c in cats)
    k = (po - pe) / (1 - pe) if pe < 1 else 1.0
    print(f"n={n}, observed agreement={po:.2f}, Cohen's kappa={k:.2f}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "predict":
        predict("--llm-only" in sys.argv)
    elif cmd == "score":
        NO_REVIEW = "--no-review" in sys.argv
        score()
    elif cmd == "kappa" and len(sys.argv) == 4:
        kappa(sys.argv[2], sys.argv[3])
    else:
        print(__doc__)