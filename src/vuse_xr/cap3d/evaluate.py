"""Auswertung: Captions + Judge-Bewertungen pro Modell × Variante zusammenführen, ohne API-Aufrufe.

    uv run python -m vuse_xr.cap3d.evaluate --config configs/cap3d_uuid.yaml --only 01_laboratory_centrifuge
    uv run python -m vuse_xr.cap3d.evaluate --config configs/cap3d_uuid.yaml --models qwen2.5vl_7b --variants baseline hier

Input:
    Teile + richtige Namen aus eval_data.py, Captions aus <paths.output>/captions/<modell>/<variante>/
    Judge-Cache aus judge.py (<paths.output>/<judge.out_dir>/<judge>/…), Judge und Preise aus configs/models.yaml

Regeln (Evaluationskonzept 2.3, 4.1):
    Erwartet sind pro Modell × Variante alle ausgewählten Teile (--only). Fehlt die Caption-Datei (fehlgeschlagen
    oder übersprungen) -> status failed, Score 0. Leerer Name -> status empty, Score 0, no_result.
    Caption ohne gültige Bewertung (fehlt oder key passt nicht mehr) -> status unjudged, zählt nicht in den Score.
    Name-Score in % = Mittelwert(0/1/2) / 2; strikt = Anteil Score 2.
        Mikro (name_score_pct, strict_pct): Mittel über alle Teile.
        Makro (*_macro_pct): erst Mittel innerhalb jeder Zwillingsgruppe (Asset × Name ohne Nummern, wie die
        Grounding-Query), dann über die Gruppen. So zählen z. B. 20 gleiche Lüftungslamellen nur einmal.
    Kosten: meta.tokens.cost (OpenRouter), sonst Tokens × price aus models.yaml; Asset-Stufe (topdown) zählt mit.
    Grounding: aus <paths.output>/eval/grounding.csv (grounding.py), falls vorhanden; sonst leer.
        Mikro (grounding_at1_pct, hit3_pct, mrr): Mittel über alle Teile.
        Makro (*_macro*): erst Mittel innerhalb jeder verschiedenen Query (Asset × Query-Text), dann über die
        Queries. So zählt z. B. „rear cooling vent“ mit 20 Zwillingen nur einmal statt 20-mal.

Wiederholungen (caption.py --run N):
    Jeder Lauf wird für sich ausgewertet (runs.csv). summary.csv mittelt jede Kennzahl über die Läufe einer
    Kombination (n_runs) und gibt für die Hauptkennzahlen die Streuung an: *_sd (Standardabweichung der Läufe,
    ab 2 Läufen), *_min, *_max. Kosten und Zeit sind ebenfalls Mittel pro Lauf.

Output:
    <paths.output>/eval/long.csv     eine Zeile pro Teil × Modell × Variante × Lauf
    <paths.output>/eval/runs.csv     eine Zeile pro Modell × Variante × Lauf
    <paths.output>/eval/summary.csv  eine Zeile pro Modell × Variante, Mittel über die Läufe (Tabelle auch im Log)
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import statistics
from collections import Counter, defaultdict
from pathlib import Path

from ..log import add_log_args, setup_logging
from .caption import RUN_PREFIX, parse_run, safe_name
from .eval_data import Caption, Part, captions_dir, excluded_models, iter_captions, load_parts, twin_key
from .judge import SCORES, Prompt, cache_file, cache_key, judge_input, load_prompt, read_cache
from .render import ROOT, load_cfg

log = logging.getLogger("vuse_xr.cap3d.evaluate")  # fester Name: bei python -m wäre __name__ == "__main__"

LONG_COLUMNS = [
    "part_id", "asset", "kind", "rel_size", "model", "model_id", "model_version", "variant", "run", "status",
    "name", "correct_names", "score", "category", "function_ok", "hallucination", "gt_unusable", "reason",
    "confidence", "grounding_rank", "grounding_hit1", "cost_usd", "seconds", "tokens_in", "tokens_out",
    "tokens_thinking",
]
METRIC_COLUMNS = [
    "n", "ok", "failed", "empty", "unjudged", "name_score_pct", "strict_pct",
    "mean_score", "name_n_groups", "name_score_macro_pct", "strict_macro_pct", "function_ok_pct",
    "hallucination_pct", *[f"cat_{c}" for c in SCORES],
    "grounding_n", "grounding_at1_pct", "hit3_pct", "mrr", "random_at1_pct",
    "grounding_n_queries", "grounding_at1_macro_pct", "hit3_macro_pct", "mrr_macro",
    "cost_usd", "usd_per_1000", "seconds_mean", "tokens_in_mean", "tokens_out_mean", "tokens_thinking_mean",
]
RUN_COLUMNS = ["model", "model_id", "variant", "run", *METRIC_COLUMNS]
SPREAD_METRICS = ["name_score_pct", "name_score_macro_pct", "strict_pct", "grounding_at1_pct",
                  "grounding_at1_macro_pct"]   # Streuung über die Läufe (sd, min, max)
SUMMARY_COLUMNS = ["model", "model_id", "variant", "n_runs", *METRIC_COLUMNS,
                   *[f"{m}_{s}" for m in SPREAD_METRICS for s in ("sd", "min", "max")]]


def price_table(models: dict) -> dict[str, dict]:
    """Caption-Ordnername (safe_name(model)) -> Eintrag aus models.yaml inkl. ID."""
    return {safe_name(m["model"]): {**m, "id": mid} for mid, m in (models or {}).items()}


def call_cost(tokens: dict | None, price: list | None) -> float | None:
    """$ eines Aufrufs: gemeldete Kosten, sonst Tokens × Preis (Thinking wird wie Output abgerechnet)."""
    t = tokens or {}
    if t.get("cost") is not None:
        return float(t["cost"])
    if not price or t.get("input") is None:
        return None
    out = (t.get("output") or 0)
    if t.get("model_version", "").startswith("gemini"):  # Gemini zählt Thinking getrennt von candidatesTokenCount
        out += t.get("thinking") or 0
    return (t["input"] * price[0] + out * price[1]) / 1e6


def build_rows(parts: dict[str, Part], caps_root: Path, judge_root: Path, judge_model: str, prompt: Prompt,
               prices: dict[str, dict], models: list[str] | None = None, variants: list[str] | None = None,
               only_captioned: bool = False, exclude: set[str] = frozenset()) -> list[dict]:
    """Eine Zeile pro erwartetem Teil × (Modell, Variante, Lauf) mit mindestens einer Caption.

    only_captioned: erwartet nur Teile, die in irgendeiner Kombination eine Caption haben (Pilot mit --limit).
    """
    by_combo: dict[tuple[str, str, int], dict[str, Caption]] = defaultdict(dict)
    for c in iter_captions(caps_root, models, variants, exclude):
        if c.part_id in parts:
            by_combo[(c.model, c.variant, c.run)][c.part_id] = c
    if only_captioned:
        seen = {p for caps in by_combo.values() for p in caps}
        parts = {k: v for k, v in parts.items() if k in seen}

    rows = []
    for (model, variant, run), caps in sorted(by_combo.items()):
        info = prices.get(model, {})
        for part_id, part in sorted(parts.items()):
            row = {"part_id": part_id, "asset": part.asset, "kind": part.kind, "rel_size": part.rel_size,
                   "model": model, "model_id": info.get("id"), "variant": variant, "run": run,
                   "correct_names": " | ".join(part.names), "_twin": twin_key(part.node)}
            c = caps.get(part_id)
            if c is None:
                rows.append({**row, "status": "failed", "score": 0, "category": "no_result"})
                continue
            tokens = c.meta.get("tokens") or {}
            row.update(name=c.caption.get("name"), confidence=c.caption.get("confidence"),
                       model_version=tokens.get("model_version"), seconds=c.meta.get("seconds"),
                       tokens_in=tokens.get("input"), tokens_out=tokens.get("output"),
                       tokens_thinking=tokens.get("thinking"), cost_usd=call_cost(tokens, info.get("price")))
            if not str(c.caption.get("name") or "").strip():
                rows.append({**row, "status": "empty", "score": 0, "category": "no_result"})
                continue
            key = cache_key(judge_input(part, c.caption), prompt, judge_model)
            hit = read_cache(cache_file(judge_root, judge_model, c), key)
            if hit is None:
                rows.append({**row, "status": "unjudged"})
                continue
            j = hit["judgement"]
            rows.append({**row, "status": "ok", **{k: j[k] for k in (
                "score", "category", "function_ok", "hallucination", "gt_unusable", "reason")}})
    return rows


def load_grounding(path: Path) -> dict[tuple[str, str, int, str], dict]:
    """grounding.csv -> {(model, variant, run, part_id): Zeile}; fehlt die Datei -> leer. Ohne Spalte run: Lauf 1."""
    if not path.exists():
        return {}
    with open(path, newline="", encoding="utf-8") as f:
        return {(r["model"], r["variant"], int(r.get("run") or 1), r["part_id"]): r for r in csv.DictReader(f)}


def add_grounding(rows: list[dict], grounding: dict[tuple[str, str, int, str], dict]) -> None:
    """grounding_rank/hit1 in die Zeilen schreiben; Teile ohne Grounding-Zeile (z. B. gt_unusable) bleiben leer."""
    for r in rows:
        g = grounding.get((r["model"], r["variant"], r.get("run", 1), r["part_id"]))
        if g is not None:
            r.update(grounding_rank=int(g["rank"]) if g["rank"] else None, grounding_hit1=int(g["hit1"]),
                     _hit3=int(g["hit3"]), _rr=float(g["rr"]), _random=float(g["random_hit1"]),
                     _query=g["query"])


def asset_stage_costs(caps_root: Path, prices: dict[str, dict]) -> dict[tuple[str, str, int], float]:
    """Kosten der Asset-Captions (Pipeline 3e, Stufe 1) pro (Modell, Variante, Lauf)."""
    out: dict[tuple[str, str, int], float] = defaultdict(float)
    files = [(f, f.parent.parent, 1) for f in caps_root.glob("*/*/_assets/*.json")]
    files += [(f, f.parent.parent.parent, r) for f in caps_root.glob(f"*/*/{RUN_PREFIX}*/_assets/*.json")
              if (r := parse_run(f.parent.parent.name)) is not None]
    for f, variant_dir, run in files:
        model, variant = variant_dir.parent.name, variant_dir.name
        try:
            tokens = json.loads(f.read_text()).get("meta", {}).get("tokens")
        except json.JSONDecodeError:
            continue
        out[(model, variant, run)] += call_cost(tokens, prices.get(model, {}).get("price")) or 0
    return out


def _mean(xs: list) -> float | None:
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 4) if xs else None


def _pct(n: int, d: int) -> float | None:
    return round(100 * n / d, 1) if d else None


def grounding_macro(gr: list[dict]) -> dict:
    """Makro-Mittel: erst pro verschiedener Query (Asset × Text) mitteln, dann über die Queries."""
    by_query: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in gr:
        by_query[(r.get("asset"), r.get("_query") or r["part_id"])].append(r)  # ohne Query: Teil = eigene Query
    if not by_query:
        return {"grounding_n_queries": 0, "grounding_at1_macro_pct": None, "hit3_macro_pct": None,
                "mrr_macro": None}

    def macro(key: str) -> float:
        return sum(sum(r[key] for r in rs) / len(rs) for rs in by_query.values()) / len(by_query)
    return {"grounding_n_queries": len(by_query),
            "grounding_at1_macro_pct": round(100 * macro("grounding_hit1"), 1),
            "hit3_macro_pct": round(100 * macro("_hit3"), 1),
            "mrr_macro": round(macro("_rr"), 3)}


def name_macro(scored: list[dict]) -> dict:
    """Makro-Mittel des Name-Scores: erst pro Zwillingsgruppe (Asset × Name ohne Nummern), dann über die Gruppen."""
    by_group: dict[tuple[str, str], list[int]] = defaultdict(list)
    for r in scored:
        by_group[(r.get("asset"), r.get("_twin") or r["part_id"])].append(r["score"])  # ohne Gruppe: Teil allein
    if not by_group:
        return {"name_n_groups": 0, "name_score_macro_pct": None, "strict_macro_pct": None}
    n = len(by_group)
    return {"name_n_groups": n,
            "name_score_macro_pct": round(100 * sum(sum(s) / (2 * len(s)) for s in by_group.values()) / n, 1),
            "strict_macro_pct": round(100 * sum(s.count(2) / len(s) for s in by_group.values()) / n, 1)}


def summarize(rows: list[dict], extra_cost: dict[tuple[str, str, int], float] | None = None) -> list[dict]:
    """Eine Zeile pro (Modell, Variante, Lauf)."""
    groups: dict[tuple[str, str, int], list[dict]] = defaultdict(list)
    for r in rows:
        groups[(r["model"], r["variant"], r.get("run", 1))].append(r)
    out = []
    for (model, variant, run), rs in sorted(groups.items()):
        status = Counter(r["status"] for r in rs)
        scored = [r for r in rs if r["status"] != "unjudged"]       # failed/empty zählen als 0
        judged = [r for r in rs if r["status"] == "ok"]
        cats = Counter(r["category"] for r in scored)
        called = [r for r in rs if r["status"] in ("ok", "empty", "unjudged")]
        cost = sum(r.get("cost_usd") or 0 for r in rs) + (extra_cost or {}).get((model, variant, run), 0)
        mean = _mean([r["score"] for r in scored])
        gr = [r for r in rs if r.get("grounding_hit1") is not None]
        out.append({
            "model": model, "model_id": rs[0].get("model_id"), "variant": variant, "run": run, "n": len(rs),
            "ok": status["ok"], "failed": status["failed"], "empty": status["empty"], "unjudged": status["unjudged"],
            "name_score_pct": round(50 * mean, 1) if mean is not None else None,
            "strict_pct": _pct(sum(r["score"] == 2 for r in scored), len(scored)),
            "mean_score": mean,
            **name_macro(scored),
            "function_ok_pct": _pct(sum(bool(r["function_ok"]) for r in judged), len(judged)),
            "hallucination_pct": _pct(sum(bool(r["hallucination"]) for r in judged), len(judged)),
            **{f"cat_{c}": cats[c] for c in SCORES},
            "grounding_n": len(gr),
            "grounding_at1_pct": _pct(sum(r["grounding_hit1"] for r in gr), len(gr)),
            "hit3_pct": _pct(sum(r["_hit3"] for r in gr), len(gr)),
            "mrr": round(sum(r["_rr"] for r in gr) / len(gr), 3) if gr else None,
            "random_at1_pct": round(100 * sum(r["_random"] for r in gr) / len(gr), 1) if gr else None,
            **grounding_macro(gr),
            "cost_usd": round(cost, 6),
            "usd_per_1000": round(1000 * cost / len(called), 4) if called else None,
            "seconds_mean": _mean([r.get("seconds") for r in called]),
            "tokens_in_mean": _mean([r.get("tokens_in") for r in called]),
            "tokens_out_mean": _mean([r.get("tokens_out") for r in called]),
            "tokens_thinking_mean": _mean([r.get("tokens_thinking") for r in called]),
        })
    return out


def _round(col: str, x: float) -> float | int:
    if col.endswith("_pct"):
        x = round(x, 1)
    else:
        x = round(x, 6 if col == "cost_usd" else 4)
    return int(x) if float(x).is_integer() and not col.endswith(("_pct", "_usd")) else x


def aggregate_runs(per_run: list[dict]) -> list[dict]:
    """Mittel jeder Kennzahl über die Läufe einer Kombination, plus Streuung der SPREAD_METRICS."""
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for s in per_run:
        groups[(s["model"], s["variant"])].append(s)
    out = []
    for (model, variant), ss in sorted(groups.items()):
        row = {"model": model, "model_id": ss[0].get("model_id"), "variant": variant, "n_runs": len(ss)}
        for col in METRIC_COLUMNS:
            xs = [s[col] for s in ss if s.get(col) is not None]
            row[col] = _round(col, sum(xs) / len(xs)) if xs else None
        for col in SPREAD_METRICS:
            xs = [s[col] for s in ss if s.get(col) is not None]
            row[f"{col}_sd"] = round(statistics.stdev(xs), 1) if len(xs) >= 2 else None
            row[f"{col}_min"] = min(xs) if xs else None
            row[f"{col}_max"] = max(xs) if xs else None
        out.append(row)
    return out


def write_csv(path: Path, rows: list[dict], columns: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def table(summary: list[dict]) -> str:
    """Kurze Übersicht fürs Terminal."""
    def fmt(v, spec):
        return "-" if v is None else format(v, spec)
    head = f"{'Modell':<36} {'Variante':<9} {'n':>4} {'Läufe':>5} {'Name%':>6} {'±sd':>4} {'NameM%':>6} " \
           f"{'strikt%':>7} {'fail':>4} {'offen':>5} " \
           f"{'Halluz%':>7} {'G@1%':>5} {'G@1M%':>5} {'Zuf%':>5} {'$/1000':>7} {'s/Teil':>6} {'Think':>6}"
    lines = [head, "-" * len(head)]
    for s in summary:
        lines.append(
            f"{s['model'][:36]:<36} {s['variant'][:9]:<9} {fmt(s['n'], '4.0f')} {s.get('n_runs', 1):>5} "
            f"{fmt(s['name_score_pct'], '6.1f')} {fmt(s.get('name_score_pct_sd'), '4.1f')} "
            f"{fmt(s['name_score_macro_pct'], '6.1f')} "
            f"{fmt(s['strict_pct'], '7.1f')} {fmt(s['failed'] + s['empty'], '4.0f')} {fmt(s['unjudged'], '5.0f')} "
            f"{fmt(s['hallucination_pct'], '7.1f')} {fmt(s['grounding_at1_pct'], '5.1f')} "
            f"{fmt(s['grounding_at1_macro_pct'], '5.1f')} "
            f"{fmt(s['random_at1_pct'], '5.1f')} {fmt(s['usd_per_1000'], '7.3f')} "
            f"{fmt(s['seconds_mean'], '6.1f')} {fmt(s['tokens_thinking_mean'], '6.0f')}")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(ROOT / "configs" / "cap3d_uuid.yaml"))
    ap.add_argument("--models-config", default=str(ROOT / "configs" / "models.yaml"))
    ap.add_argument("--judge-model", help="überschreibt judge.model (welcher Judge-Cache gelesen wird)")
    ap.add_argument("--only", help="nur part_ids, die diesen Text enthalten (bestimmt die erwarteten Teile!)")
    ap.add_argument("--models", nargs="+", help="nur diese Caption-Modelle (Ordnernamen)")
    ap.add_argument("--variants", nargs="+", help="nur diese Varianten")
    ap.add_argument("--only-captioned", action="store_true",
                    help="nur Teile erwarten, die in irgendeiner Kombination eine Caption haben (Pilot, --limit)")
    add_log_args(ap)
    args = ap.parse_args()
    setup_logging(args.verbose, args.quiet)

    cfg = load_cfg(Path(args.config))
    mcfg = load_cfg(Path(args.models_config))
    jc = mcfg["judge"]
    judge_model = args.judge_model or jc.get("model")
    if not judge_model:
        raise SystemExit("Kein Judge-Modell: judge.model in configs/models.yaml setzen oder --judge-model angeben.")
    prompt = load_prompt(jc.get("prompt", "v1"))
    prices = price_table(mcfg.get("models"))

    parts = {k: v for k, v in load_parts(cfg).items() if not args.only or args.only in k}
    caps_root = captions_dir(cfg)
    out_dir = ROOT / cfg["paths"]["output"] / "eval"
    judge_root = ROOT / cfg["paths"]["output"] / jc.get("out_dir", "eval/judge")

    exclude = set() if args.models else set(excluded_models(mcfg.get("models")))
    if exclude:
        log.info("ausgeschlossen laut models.yaml (excluded): %s", ", ".join(sorted(exclude)))
    rows = build_rows(parts, caps_root, judge_root, judge_model, prompt, prices, args.models, args.variants,
                      args.only_captioned, exclude)
    found = {(r["model"], r["variant"]) for r in rows}
    empty_dirs = sorted(f"{d.parent.name}/{d.name}" for d in caps_root.glob("*/*/")
                        if d.is_dir() and (d.parent.name, d.name) not in found
                        and (not args.models or d.parent.name in args.models) and d.parent.name not in exclude
                        and (not args.variants or d.name in args.variants))
    if empty_dirs:
        log.warning("ohne Captions, nicht in der Auswertung: %s", ", ".join(empty_dirs))
    if not rows:
        log.warning("keine Captions unter %s", caps_root.relative_to(ROOT))
        return
    grounding = load_grounding(out_dir / "grounding.csv")
    if grounding:
        add_grounding(rows, grounding)
    else:
        log.info("keine eval/grounding.csv – Grounding-Spalten bleiben leer (erst grounding.py laufen lassen)")
    per_run = summarize(rows, asset_stage_costs(caps_root, prices))
    summary = aggregate_runs(per_run)
    write_csv(out_dir / "long.csv", rows, LONG_COLUMNS)
    write_csv(out_dir / "runs.csv", per_run, RUN_COLUMNS)
    write_csv(out_dir / "summary.csv", summary, SUMMARY_COLUMNS)

    unpriced = sorted({r["model"] for r in rows if r["model"] not in prices})
    if unpriced:
        log.warning("nicht in models.yaml (Kosten nur aus meta.tokens.cost): %s", ", ".join(unpriced))
    unjudged = sum(s["unjudged"] for s in per_run)
    if unjudged:
        log.warning("%d Captions ohne gültige Bewertung von %s – erst judge.py laufen lassen", unjudged, judge_model)
    log.info("Judge %s, Prompt %s, %d Teile erwartet -> %s, %s\n%s", judge_model, prompt.version,
             len({r["part_id"] for r in rows}),
             (out_dir / "long.csv").relative_to(ROOT), (out_dir / "summary.csv").relative_to(ROOT), table(summary))


if __name__ == "__main__":
    main()
