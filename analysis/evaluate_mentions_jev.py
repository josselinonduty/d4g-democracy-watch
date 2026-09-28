"""Évaluation de la passe Jev sur un jeu de mentions étiquetées à la main.

Avant de faire confiance à `classify_mentions_jev`, on compare sur un même jeu
étiqueté GLiNER seul et GLiNER + un ou plusieurs backends de décision. Le
chiffre qui compte le plus est le nombre de lignes GLiNER à `externe=NULL` que
chaque option tranche *correctement* : ce sont elles que le diagramme perd
aujourd'hui.

Deux étapes :

1. ``export`` écrit un gabarit JSONL à partir des mentions GLiNER d'un dossier
   (celui qui a servi à caler GLiNER, par défaut), avec trois champs à remplir :
   ``est_collaborateur`` (true/false), ``type_entite`` (une des options de
   `QUESTIONS["type_entite"]`) et ``force_lien`` (0, 1 ou 2).
2. ``score`` relit le fichier étiqueté, interroge chaque backend et affiche les
   métriques, ainsi qu'un balayage des seuils pour les choisir sur données
   plutôt que de garder les défauts.

Usage:
    uv run python -m analysis.evaluate_mentions_jev export --limit 200
    uv run python -m analysis.evaluate_mentions_jev score labels.jsonl \\
        --backend laya --backend semif
"""

import argparse
import json
from pathlib import Path

from dotenv import load_dotenv

from analysis.classify_mentions_jev import (
    DEFAULT_COLLAB_THRESHOLD,
    DEFAULT_TYPE_THRESHOLD,
    QUESTIONS,
    externe_of,
    fetch_gliner_mentions,
    qualify,
    state_of,
)
from analysis.decision import create_backend

DEFAULT_DOSSIER = "DLR5L17N53187"
DEFAULT_EXPORT = Path("analysis/output/labels_jev.jsonl")

# Vocabulaire GLiNER -> options de la question `type_entite`, pour comparer les
# types sur la même échelle. `lobby` n'a pas d'équivalent : il compte faux.
GLINER_TO_OPTION = {"collectif_citoyen": "association", "inconnu": "autre"}

THRESHOLDS = [0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9]


def export(dossier: str, limit: int | None, path: Path):
    """Gabarit d'étiquetage : une ligne par mention GLiNER, labels à NULL."""
    load_dotenv()
    mentions = fetch_gliner_mentions(limit, dossier)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as out:
        for m in mentions:
            row = {
                **m,
                "est_collaborateur": None,
                "type_entite": None,
                "force_lien": None,
            }
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"{len(mentions)} mentions à étiqueter -> {path}")
    print(f"Options de type_entite : {', '.join(QUESTIONS['type_entite']['criteria'])}")


def load_labels(path: Path) -> list[dict]:
    """Lignes étiquetées ; celles qui n'ont pas encore de label sont ignorées."""
    rows = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            if row.get("est_collaborateur") is None:
                continue
            if row["est_collaborateur"] and row.get("type_entite") is None:
                continue
            rows.append(row)
    return rows


def truth_in_diagram(row: dict) -> bool:
    """Vérité terrain : la mention devrait-elle figurer au diagramme ?"""
    return bool(row["est_collaborateur"]) and externe_of(row["type_entite"]) is True


def _f1(pred: list[bool], truth: list[bool]) -> tuple[float, float, float]:
    tp = sum(p and t for p, t in zip(pred, truth))
    fp = sum(p and not t for p, t in zip(pred, truth))
    fn = sum(t and not p for p, t in zip(pred, truth))
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return precision, recall, f1


def _resolved_nulls(rows: list[dict], verdicts: list[dict]) -> tuple[int, int]:
    """(tranchées correctement, total) parmi les lignes GLiNER à externe=NULL.

    Correct = même verdict « au diagramme ou non » que la vérité, *et* un
    verdict effectivement rendu (écarter la mention, ou lui donner un `externe`
    non NULL) : laisser NULL ne compte pas comme une résolution.
    """
    total = correct = 0
    for row, v in zip(rows, verdicts):
        if row["externe"] is not None:
            continue
        total += 1
        decided = not v["collaborateur"] or v["externe"] is not None
        if decided and (v["externe"] is True) == truth_in_diagram(row):
            correct += 1
    return correct, total


def print_metrics(name: str, rows: list[dict], verdicts: list[dict]):
    truth = [truth_in_diagram(r) for r in rows]
    pred = [v["externe"] is True for v in verdicts]
    precision, recall, f1 = _f1(pred, truth)

    collab = sum(
        v["collaborateur"] == bool(r["est_collaborateur"])
        for r, v in zip(rows, verdicts)
    )
    typed = [(r, v) for r, v in zip(rows, verdicts) if r["est_collaborateur"]]
    type_ok = sum(v["typeEntite"] == r["type_entite"] for r, v in typed)
    type_null = sum(v["typeEntite"] is None for _, v in typed)
    resolved, nulls = _resolved_nulls(rows, verdicts)

    print(f"\n== {name}")
    print(f"  diagramme  P={precision:.2f} R={recall:.2f} F1={f1:.2f}")
    print(f"  collaboration correcte : {collab}/{len(rows)}")
    print(f"  type correct : {type_ok}/{len(typed)} (non tranché : {type_null})")
    print(f"  GLiNER externe=NULL tranchées correctement : {resolved}/{nulls}")


def gliner_verdicts(rows: list[dict]) -> list[dict]:
    """Verdicts de GLiNER seul : toute mention nommée est une collaboration."""
    return [
        {
            "collaborateur": True,
            "typeEntite": GLINER_TO_OPTION.get(r["typeEntite"], r["typeEntite"]),
            "externe": r["externe"],
        }
        for r in rows
    ]


def sweep(rows: list[dict], answers: list[dict]):
    """Balayage des deux seuils : F1 du diagramme et NULL résolus."""
    truth = [truth_in_diagram(r) for r in rows]
    print("  seuil collab x seuil type -> F1 diagramme / NULL tranchées")
    for tc in THRESHOLDS:
        cells = []
        for tt in THRESHOLDS:
            verdicts = [qualify(a, tc, tt) for a in answers]
            _, _, f1 = _f1([v["externe"] is True for v in verdicts], truth)
            resolved, _ = _resolved_nulls(rows, verdicts)
            cells.append(f"{f1:.2f}/{resolved:<3d}")
        print(f"  {tc:.1f} | " + " ".join(cells))
    print("        " + " ".join(f"{tt:<8.1f}" for tt in THRESHOLDS))


def score(
    path: Path,
    backends: list[str],
    collab_threshold: float,
    type_threshold: float,
    with_sweep: bool,
):
    load_dotenv()
    rows = load_labels(path)
    print(f"{len(rows)} mentions étiquetées ({path}).")
    print_metrics("gliner seul", rows, gliner_verdicts(rows))

    states = [state_of(r) for r in rows]
    for name in backends:
        answers = create_backend(name).decide(states, QUESTIONS)
        verdicts = [qualify(a, collab_threshold, type_threshold) for a in answers]
        print_metrics(f"gliner + {name}", rows, verdicts)
        if with_sweep:
            sweep(rows, answers)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_export = sub.add_parser("export", help="Écrire un gabarit d'étiquetage")
    p_export.add_argument("--dossier", default=DEFAULT_DOSSIER)
    p_export.add_argument("--limit", type=int, default=None, help="Nb d'amendements")
    p_export.add_argument("--out", type=Path, default=DEFAULT_EXPORT)

    p_score = sub.add_parser("score", help="Évaluer des backends sur les labels")
    p_score.add_argument("labels", type=Path)
    p_score.add_argument(
        "--backend",
        action="append",
        default=None,
        help="Backend à évaluer (répétable ; défaut : laya)",
    )
    p_score.add_argument(
        "--collab-threshold", type=float, default=DEFAULT_COLLAB_THRESHOLD
    )
    p_score.add_argument("--type-threshold", type=float, default=DEFAULT_TYPE_THRESHOLD)
    p_score.add_argument(
        "--no-sweep", action="store_true", help="Sans balayage des seuils"
    )

    args = parser.parse_args()
    if args.command == "export":
        export(args.dossier, args.limit, args.out)
    else:
        score(
            args.labels,
            args.backend or ["laya"],
            args.collab_threshold,
            args.type_threshold,
            not args.no_sweep,
        )


if __name__ == "__main__":
    main()
