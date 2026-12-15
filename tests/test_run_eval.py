"""Tests für run_eval.py: nur der Plan, keine Prozesse."""
from vuse_xr.cap3d.run_eval import plan


def test_plan_order_and_args():
    steps = plan("configs/cap3d_uuid.yaml", "01_x", ["M3"], ["baseline", "hier"], render=False)
    titles = [t for t, _, _ in steps]
    assert titles == ["Captions M3 / baseline", "Captions M3 / hier", "Judge", "Grounding", "Auswertung"]
    cap = steps[0][1]
    assert cap[1:3] == ["-m", "vuse_xr.cap3d.caption"]
    assert ["--model-id", "M3"] == cap[cap.index("--model-id"):cap.index("--model-id") + 2]
    assert cap[cap.index("--only") + 1] == "01_x"
    judge = steps[2][1]
    assert judge[judge.index("--variants") + 1:judge.index("--variants") + 3] == ["baseline", "hier"]
    assert [fatal for _, _, fatal in steps] == [False, False, False, True, True]


def test_plan_render_and_judge_override():
    steps = plan("c.yaml", None, ["M2", "M3"], ["baseline"], render=True, judge_model="x/y")
    assert [t for t, _, _ in steps][:3] == ["Rendern part", "Rendern highlight", "Rendern asset"]
    assert sum(t.startswith("Captions") for t, _, _ in steps) == 2
    assert "--only" not in steps[0][1]
    assert steps[-1][1][-2:] == ["--judge-model", "x/y"]


def test_plan_passes_run_only_to_captions():
    steps = plan("configs/cap3d_uuid.yaml", None, ["M2"], ["baseline"], render=False, run=2)
    assert steps[0][0] == "Captions M2 / baseline / Lauf 2"
    cap = steps[0][1]
    assert cap[cap.index("--run") + 1] == "2"
    assert all("--run" not in cmd for _, cmd, _ in steps[1:])   # Judge/Grounding/Auswertung: alle Läufe
    assert "--run" not in plan("c.yaml", None, ["M2"], ["baseline"], render=False)[0][1]
