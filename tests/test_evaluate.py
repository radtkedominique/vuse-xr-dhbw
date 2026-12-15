"""Tests für evaluate.py mit Fake-Captions und Fake-Judge-Cache in tmp_path."""
import json

import pytest

from vuse_xr.cap3d import judge
from vuse_xr.cap3d.eval_data import Caption, Part
from vuse_xr.cap3d.evaluate import (add_grounding, aggregate_runs, asset_stage_costs, build_rows, call_cost,
                                     price_table, summarize)

PROMPT = judge.Prompt("v1", "system", "abc")
JUDGE = "vendor/judge"


def part(pid: str, node: str) -> Part:
    return Part(part_id=pid, asset="99_test", asset_label="test", kind="mesh", node=node, names=(node,),
                path="Base", rel_size=0.1, n_meshes=None)


PARTS = {p.part_id: p for p in [part("99_test__a", "Knob"), part("99_test__b", "Lid"),
                                 part("99_test__c", "Foot"), part("99_test__d", "Plate")]}


def write_caption(root, model, variant, pid, name, tokens=None):
    d = root / model / variant
    d.mkdir(parents=True, exist_ok=True)
    cap = {"name": name, "type": "t", "function": "f", "description": "d", "confidence": 0.9}
    (d / f"{pid}.json").write_text(json.dumps({"part_id": pid, "caption": cap,
                                               "meta": {"seconds": 2.0, "tokens": tokens or {}}}))
    return Caption(model, variant, pid, cap, {})


def write_judgement(jroot, c, score, category, stale=False):
    key = judge.cache_key(judge.judge_input(PARTS[c.part_id], c.caption), PROMPT, JUDGE)
    f = judge.cache_file(jroot, JUDGE, c)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"part_id": c.part_id, "key": "alt" if stale else key, "judgement": {
        "reason": "r", "category": category, "score": score, "function_ok": True,
        "hallucination": score == 0, "gt_unusable": False}}))


@pytest.fixture
def data(tmp_path):
    caps, jroot = tmp_path / "captions", tmp_path / "judge"
    tok = {"input": 1000, "output": 100, "cost": 0.002}
    a = write_caption(caps, "m1", "base", "99_test__a", "knob", tok)       # ok, 2
    b = write_caption(caps, "m1", "base", "99_test__b", "handle", tok)     # ok, 0
    write_caption(caps, "m1", "base", "99_test__c", "  ", tok)             # empty
    d = write_caption(caps, "m1", "base", "99_test__d", "plate", tok)      # Bewertung veraltet -> unjudged
    write_judgement(jroot, a, 2, "correct")
    write_judgement(jroot, b, 0, "other_part")
    write_judgement(jroot, d, 2, "correct", stale=True)
    return caps, jroot


def test_statuses(data):
    caps, jroot = data
    rows = {r["part_id"]: r for r in build_rows(PARTS, caps, jroot, JUDGE, PROMPT, {})}
    assert [rows[p]["status"] for p in sorted(rows)] == ["ok", "ok", "empty", "unjudged"]
    assert rows["99_test__a"]["score"] == 2 and rows["99_test__c"]["category"] == "no_result"
    assert rows["99_test__a"]["correct_names"] == "Knob" and rows["99_test__a"]["cost_usd"] == 0.002


def test_missing_caption_is_failed(data):
    caps, jroot = data
    (caps / "m1" / "base" / "99_test__b.json").unlink()
    rows = {r["part_id"]: r for r in build_rows(PARTS, caps, jroot, JUDGE, PROMPT, {})}
    assert rows["99_test__b"]["status"] == "failed" and rows["99_test__b"]["score"] == 0


def test_only_captioned_limits_expected_parts(data):
    caps, jroot = data
    extra = {**PARTS, "99_test__z": part("99_test__z", "Gear")}
    assert len(build_rows(extra, caps, jroot, JUDGE, PROMPT, {})) == 5
    assert len(build_rows(extra, caps, jroot, JUDGE, PROMPT, {}, only_captioned=True)) == 4


def test_summary(data):
    caps, jroot = data
    s = summarize(build_rows(PARTS, caps, jroot, JUDGE, PROMPT, {}), {("m1", "base", 1): 0.001})[0]
    # bewertet: a=2, b=0, c(empty)=0; d unjudged zählt nicht
    assert (s["n"], s["ok"], s["empty"], s["unjudged"], s["failed"]) == (4, 2, 1, 1, 0)
    assert s["mean_score"] == pytest.approx(2 / 3, abs=1e-3)
    assert s["name_score_pct"] == pytest.approx(33.3, abs=0.1) and s["strict_pct"] == pytest.approx(33.3, abs=0.1)
    assert s["hallucination_pct"] == 50.0 and s["cat_correct"] == 1 and s["cat_no_result"] == 1
    assert s["cost_usd"] == pytest.approx(4 * 0.002 + 0.001)
    assert s["usd_per_1000"] == pytest.approx(1000 * 0.009 / 4)


def test_call_cost():
    assert call_cost({"cost": 0.01, "input": 5}, [1, 1]) == 0.01
    assert call_cost({"input": 1_000_000, "output": 500_000}, [0.2, 2.0]) == pytest.approx(1.2)
    assert call_cost({"input": 1000, "output": 0, "thinking": 1000, "model_version": "gemini-3.6-flash"},
                     [0, 10]) == pytest.approx(0.01)
    assert call_cost({"input": 1000}, None) is None


def test_price_table_maps_folder_names():
    t = price_table({"M2": {"model": "qwen/qwen3-vl", "price": [1, 2]}, "M1": {"model": "qwen2.5vl:7b"}})
    assert t["qwen_qwen3-vl"]["id"] == "M2" and t["qwen2.5vl_7b"]["id"] == "M1"


def test_grounding_macro_counts_twin_group_once():
    """20 Zwillinge mit derselben Query, alle getroffen, plus 2 andere Queries verfehlt:
    Mikro 20/22, Makro (1 + 0 + 0) / 3 – die Zwillingsgruppe zählt nur einmal."""
    rows, grounding = [], {}
    queries = [("vent", 1)] * 20 + [("lid", 0), ("knob", 0)]
    for i, (q, hit) in enumerate(queries):
        pid = f"99_test__{i}"
        rows.append({"part_id": pid, "asset": "99_test", "model": "m1", "variant": "base", "status": "ok",
                     "score": 2, "category": "correct", "function_ok": True, "hallucination": False})
        grounding[("m1", "base", 1, pid)] = {"rank": "1" if hit else "5", "hit1": str(hit), "hit3": str(hit),
                                             "rr": "1.0" if hit else "0.2", "random_hit1": "0.1", "query": q}
    add_grounding(rows, grounding)
    s = summarize(rows)[0]
    assert s["grounding_n"] == 22 and s["grounding_n_queries"] == 3
    assert s["grounding_at1_pct"] == pytest.approx(90.9, abs=0.1)
    assert s["grounding_at1_macro_pct"] == pytest.approx(33.3, abs=0.1)
    assert s["hit3_macro_pct"] == pytest.approx(33.3, abs=0.1)
    assert s["mrr_macro"] == pytest.approx((1.0 + 0.2 + 0.2) / 3, abs=1e-3)


def test_grounding_macro_empty_without_grounding(data):
    caps, jroot = data
    s = summarize(build_rows(PARTS, caps, jroot, JUDGE, PROMPT, {}))[0]
    assert s["grounding_n_queries"] == 0 and s["grounding_at1_macro_pct"] is None


def test_name_macro_counts_twin_group_once():
    """20 Lamellen (Score 0) + 2 andere Teile (Score 2): Mikro 2/22 richtig, Makro (0 + 1 + 1) / 3 –
    die Zwillingsgruppe zählt nur einmal. Fehlgeschlagene Teile zählen als 0, unbewertete gar nicht."""
    rows = [{"part_id": f"99_test__v{i}", "asset": "99_test", "_twin": "vent", "model": "m1", "variant": "base",
             "status": "ok", "score": 0, "category": "wrong", "function_ok": False, "hallucination": False}
            for i in range(20)]
    rows += [{"part_id": f"99_test__{t}", "asset": "99_test", "_twin": t, "model": "m1", "variant": "base",
              "status": "ok", "score": 2, "category": "correct", "function_ok": True, "hallucination": False}
             for t in ("lid", "knob")]
    rows.append({"part_id": "99_test__x", "asset": "99_test", "_twin": "pin", "model": "m1", "variant": "base",
                 "status": "unjudged"})
    s = summarize(rows)[0]
    assert s["name_score_pct"] == pytest.approx(9.1, abs=0.1)
    assert s["name_n_groups"] == 3
    assert s["name_score_macro_pct"] == pytest.approx(66.7, abs=0.1)
    assert s["strict_macro_pct"] == pytest.approx(66.7, abs=0.1)


def test_name_macro_groups_from_build_rows(data):
    caps, jroot = data
    rows = build_rows(PARTS, caps, jroot, JUDGE, PROMPT, {})
    assert all(r["_twin"] for r in rows)
    s = summarize(rows)[0]
    assert s["name_n_groups"] >= 1 and s["name_score_macro_pct"] is not None


def test_runs_are_evaluated_separately_and_averaged(data):
    """Lauf 2 mit anderer Antwort: eigene Judge-Datei in run2/, runs.csv pro Lauf, summary = Mittel + Streuung."""
    caps, jroot = data
    tok = {"input": 1000, "output": 100, "cost": 0.004}
    c2 = write_caption(caps, "m1", "base/run2", "99_test__a", "lever", tok)   # Lauf 2: falsch statt richtig
    c2 = Caption("m1", "base", "99_test__a", c2.caption, {}, run=2)
    write_judgement(jroot, c2, 0, "wrong")
    assert judge.cache_file(jroot, JUDGE, c2).parent.name == "run2"

    rows = build_rows(PARTS, caps, jroot, JUDGE, PROMPT, {})
    run2 = [r for r in rows if r["run"] == 2]
    assert len(rows) == 8 and len(run2) == 4                     # alle Teile pro Lauf erwartet
    assert {r["status"] for r in run2 if r["part_id"] != "99_test__a"} == {"failed"}

    per_run = summarize(rows)
    assert [(s["run"], s["name_score_pct"]) for s in per_run] == [(1, 33.3), (2, 0.0)]
    s = aggregate_runs(per_run)[0]
    assert s["n_runs"] == 2 and s["n"] == 4
    assert s["name_score_pct"] == pytest.approx(16.7, abs=0.1)
    assert s["name_score_pct_min"] == 0.0 and s["name_score_pct_max"] == 33.3
    assert s["name_score_pct_sd"] == pytest.approx(23.5, abs=0.1)
    assert s["cost_usd"] == pytest.approx((4 * 0.002 + 0.004) / 2)  # Mittel der Laufkosten


def test_aggregate_single_run_has_no_sd(data):
    caps, jroot = data
    s = aggregate_runs(summarize(build_rows(PARTS, caps, jroot, JUDGE, PROMPT, {})))[0]
    assert s["n_runs"] == 1 and s["name_score_pct_sd"] is None
    assert s["name_score_pct_min"] == s["name_score_pct_max"] == s["name_score_pct"]


def test_grounding_and_asset_costs_per_run(tmp_path):
    rows = [{"part_id": "p", "asset": "a", "model": "m", "variant": "v", "run": r, "status": "ok", "score": 2}
            for r in (1, 2)]
    g = {"rank": "1", "hit1": "1", "hit3": "1", "rr": "1.0", "random_hit1": "0.5", "query": "q"}
    add_grounding(rows, {("m", "v", 2, "p"): g})
    assert rows[0].get("grounding_hit1") is None and rows[1]["grounding_hit1"] == 1

    for sub, cost in (("", 0.01), ("run2/", 0.03)):
        f = tmp_path / "m" / "v" / f"{sub}_assets" / "a.json"
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps({"meta": {"tokens": {"cost": cost}}}))
    assert asset_stage_costs(tmp_path, {}) == {("m", "v", 1): 0.01, ("m", "v", 2): 0.03}
