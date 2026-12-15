"""Ganze Evaluations-Kette in einem Befehl: (Rendern) -> Captions pro Modell × Variante -> Judge -> Grounding -> Auswertung.

    uv run python -m vuse_xr.cap3d.run_eval --only 01_laboratory_centrifuge --model-id M3
    uv run python -m vuse_xr.cap3d.run_eval --only 01_laboratory_centrifuge --model-id M3 --variants baseline
    uv run python -m vuse_xr.cap3d.run_eval --only 01_laboratory_centrifuge --model-id M2 M3 --render
    uv run python -m vuse_xr.cap3d.run_eval --only 01_laboratory_centrifuge --model-id M3 --dry-run   # nur Befehle zeigen
    uv run python -m vuse_xr.cap3d.run_eval --only 01_laboratory_centrifuge --model-id M2 M5 --run 2  # Wiederholung

Ruft die einzelnen Module als eigene Prozesse auf (gleiche Umgebung, gleiche Config):
    render.py (nur mit --render; part, highlight, asset) · caption.py · judge.py · grounding.py · evaluate.py
Fertige Teile überspringt jeder Schritt selbst; Abbrechen mit Ctrl+C und neu starten setzt dort fort.
Schlägt ein Caption-Lauf fehl (einzelne Teile, Tageslimit), läuft die Kette weiter: fehlende Teile zählen in der
Auswertung als 0. Ohne --variants laufen alle Varianten aus caption.variants der Config.
"""
from __future__ import annotations

import argparse
import logging
import subprocess
import sys
import time
from pathlib import Path

from ..log import add_log_args, setup_logging
from .render import ROOT, load_cfg

log = logging.getLogger("vuse_xr.cap3d.run_eval")  # fester Name: bei python -m wäre __name__ == "__main__"

RENDER_MODES = ("part", "highlight", "asset")


def module(name: str, *args: str) -> list[str]:
    return [sys.executable, "-m", f"vuse_xr.cap3d.{name}", *args]


def plan(config: str, only: str | None, model_ids: list[str], variants: list[str], render: bool,
         judge_model: str | None = None, quiet_steps: bool = False, run: int = 1) -> list[tuple[str, list[str], bool]]:
    """Liste (Beschreibung, Befehl, bei Fehler abbrechen?)."""
    base = ["--config", config] + (["--only", only] if only else [])
    extra = ["-q"] if quiet_steps else []
    judge = ["--judge-model", judge_model] if judge_model else []
    steps = []
    if render:
        steps += [(f"Rendern {m}", module("render", *base, "--mode", m, *extra), True) for m in RENDER_MODES]
    for mid in model_ids:
        for v in variants:
            run_args = ["--run", str(run)] if run != 1 else []
            steps.append((f"Captions {mid} / {v}" + (f" / Lauf {run}" if run != 1 else ""),
                          module("caption", *base, "--model-id", mid, "--variant", v, *run_args, *extra), False))
    vsel = ["--variants", *variants]
    steps += [
        ("Judge", module("judge", *base, *vsel, *judge, *extra), False),
        ("Grounding", module("grounding", *base, *vsel, *judge, *extra), True),
        ("Auswertung", module("evaluate", *base, *vsel, *judge), True),
    ]
    return steps


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="configs/cap3d_uuid.yaml")
    ap.add_argument("--only", help="nur part_ids, die diesen Text enthalten (z. B. Assetname)")
    ap.add_argument("--model-id", nargs="+", required=True, help="Modelle aus configs/models.yaml, z. B. M3 oder M2 M3")
    ap.add_argument("--variants", nargs="+", help="Varianten (Standard: alle aus caption.variants)")
    ap.add_argument("--judge-model", help="überschreibt judge.model")
    ap.add_argument("--run", type=int, default=1,
                    help="Wiederholung (caption.py --run); Judge und Auswertung laufen über alle Läufe")
    ap.add_argument("--render", action="store_true", help="vorher rendern (part, highlight, asset)")
    ap.add_argument("--dry-run", action="store_true", help="nur die Befehle anzeigen")
    add_log_args(ap)
    args = ap.parse_args()
    setup_logging(args.verbose, args.quiet)

    variants = args.variants or list((load_cfg(ROOT / args.config)["caption"].get("variants") or {}))
    steps = plan(args.config, args.only, args.model_id, variants, args.render, args.judge_model, args.quiet, args.run)
    for i, (title, cmd, _) in enumerate(steps, 1):
        log.info("Plan %d/%d: %s", i, len(steps), title)
        log.debug("  %s", " ".join(cmd[1:]))
    if args.dry_run:
        for _, cmd, _ in steps:
            print("uv run python " + " ".join(cmd[1:]))
        return

    t0, problems = time.time(), []
    for i, (title, cmd, fatal) in enumerate(steps, 1):
        log.info("=== %d/%d %s ===", i, len(steps), title)
        rc = subprocess.run(cmd, cwd=ROOT).returncode
        if rc != 0:
            problems.append(title)
            if fatal:
                log.error("%s fehlgeschlagen (Exit %d) – Abbruch", title, rc)
                sys.exit(rc)
            log.warning("%s mit Fehlern beendet (Exit %d) – weiter, fehlende Teile zählen als 0", title, rc)
    log.info("fertig in %.0f min%s", (time.time() - t0) / 60,
             f" – mit Fehlern: {', '.join(problems)}" if problems else "")


if __name__ == "__main__":
    main()
