"""Tests für grounding.py mit einem Fake-Embedding (Bag of Words), ohne fastembed-Download."""
import json

import numpy as np
import pytest

from vuse_xr.cap3d import grounding
from vuse_xr.cap3d.eval_data import Caption, Part

VOCAB = ["knob", "foot", "rubber", "lid", "plate", "base", "handle", "temperature", "speed"]


def fake_embed(texts):
    m = np.array([[t.lower().count(w) for w in VOCAB] + [0.01] for t in texts], dtype=float)
    return m / np.linalg.norm(m, axis=1, keepdims=True)


def part(pid, node, asset="99_test"):
    return Part(part_id=pid, asset=asset, asset_label="test", kind="mesh", node=node, names=(node,), path="",
                rel_size=0.1, n_meshes=None)


def cap(pid, name, typ="t", fn="f", model="m", variant="v"):
    return Caption(model, variant, pid, {"name": name, "type": typ, "function": fn}, {})


PARTS = {p.part_id: p for p in [
    part("a", "Lid"), part("b", "Rubber_Foot_1"), part("c", "Rubber_Foot_2"), part("d", "Base_Plate"),
    part("e", "Temperature_Knob"), part("x", "Lid", asset="98_other")]}


def test_texts():
    assert grounding.candidate_text({"name": "lid", "type": "cover.", "function": ""}) == "lid. cover."
    assert grounding.query_text(PARTS["e"]) == "temperature knob"
    assert grounding.query_text(part("p", "Lid_Hinge_Pin_-0.145")) == "lid hinge pin"
    assert grounding.query_text(part("p", "Sample_Tube_5")) == "sample tube"


def test_rank_twins_and_missing():
    caps = {"a": cap("a", "lid"), "b": cap("b", "base"),              # b falsch benannt
            "c": cap("c", "rubber foot"), "d": cap("d", "base plate")}  # e ohne Caption
    rows = {r["part_id"]: r for r in grounding.rank_combo(PARTS, caps, fake_embed)}
    assert rows["a"]["rank"] == 1 and rows["a"]["n_candidates"] == 4
    assert rows["b"]["rank"] == 1 and rows["b"]["top1"] == "rubber foot"  # Zwilling c zählt als Treffer
    assert rows["b"]["random_hit1"] == 0.5                                # b und c unter 4 Kandidaten
    assert rows["e"]["rank"] is None and rows["e"]["hit1"] == 0 and rows["e"]["rr"] == 0.0
    assert rows["x"]["n_candidates"] == 0 and rows["x"]["rank"] is None   # anderes Asset, eigene Kandidaten


def test_rank_wrong_name_falls_back():
    caps = {"a": cap("a", "handle"), "d": cap("d", "lid")}  # Lid heißt "handle", Base_Plate heißt "lid"
    rows = {r["part_id"]: r for r in grounding.rank_combo(PARTS, caps, fake_embed)}
    assert rows["a"]["rank"] == 2 and rows["a"]["hit3"] == 1 and rows["a"]["rr"] == 0.5


def test_skip_queries_keeps_candidates():
    caps = {"a": cap("a", "lid"), "d": cap("d", "base plate")}
    rows = grounding.rank_combo(PARTS, caps, fake_embed, skip_queries={"d"})
    assert "d" not in {r["part_id"] for r in rows}
    assert next(r for r in rows if r["part_id"] == "a")["n_candidates"] == 2


def test_summarize():
    rows = [{"model": "m", "variant": "v", "hit1": h, "hit3": 1, "rr": rr, "random_hit1": 0.25}
            for h, rr in [(1, 1.0), (0, 0.5)]]
    s = grounding.summarize(rows)[0]
    assert (s["grounding_at1_pct"], s["hit3_pct"], s["mrr"], s["random_at1_pct"]) == (50.0, 100.0, 0.75, 25.0)


def test_gt_unusable_majority(tmp_path):
    for i, flag in enumerate([True, True, False]):
        f = tmp_path / f"m{i}" / "v" / "p.json"
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps({"part_id": "p", "judgement": {"gt_unusable": flag}}))
    f = tmp_path / "m0" / "v" / "q.json"
    f.write_text(json.dumps({"part_id": "q", "judgement": {"gt_unusable": False}}))
    assert grounding.gt_unusable_parts(tmp_path) == {"p"}


def test_evaluate_merges_grounding(tmp_path):
    from vuse_xr.cap3d.evaluate import add_grounding, load_grounding, summarize, write_csv
    write_csv(tmp_path / "g.csv", [
        {"part_id": "a", "model": "m", "variant": "v", "rank": 1, "hit1": 1, "hit3": 1, "rr": 1.0, "random_hit1": 0.5},
        {"part_id": "b", "model": "m", "variant": "v", "rank": "", "hit1": 0, "hit3": 0, "rr": 0.0, "random_hit1": 0},
    ], grounding.COLUMNS)
    rows = [{"part_id": p, "model": "m", "variant": "v", "status": "ok", "score": 2, "category": "correct",
             "function_ok": True, "hallucination": False} for p in ("a", "b", "c")]
    add_grounding(rows, load_grounding(tmp_path / "g.csv"))
    assert [r.get("grounding_rank") for r in rows] == [1, None, None]
    s = summarize(rows)[0]
    assert (s["grounding_n"], s["grounding_at1_pct"], s["mrr"], s["random_at1_pct"]) == (2, 50.0, 0.5, 25.0)
