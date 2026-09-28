"""Qualification des mentions nommées par un classifieur à questions typées (Jev).

Troisième passe, après la regex (qui repère la tournure) et GLiNER (qui nomme
l'entité). Deux faiblesses de GLiNER motivent cette passe :

- son libellé NER fait office de classifieur de type ; le libellé générique
  « organisation » donne `externe=NULL`, et ces lignes sortent silencieusement du
  diagramme de flux, qui filtre sur `externe IS TRUE` ;
- seule une fenêtre de 120 caractères (plus la liste d'exclusions de la regex)
  sépare un vrai collaborateur d'une entité qui suit la tournure par hasard.

Un classifieur de la famille Jev ne sait pas extraire l'entité, mais il juge
bien un candidat déjà trouvé : on lui pose trois questions sur chaque mention
GLiNER (est-ce un collaborateur ? quel type d'acteur ? quelle force du lien ?)
et il répond par des probabilités. Les critères sont en français, comme le
corpus.

Cascade par confiance : le backend principal (``laya`` par défaut, CPU) répond
à tout ; les réponses incertaines partent au backend d'escalade s'il y en a un
(``--escalate semif``, Qwen3.5-4B). Ce qui reste incertain garde `externe=NULL`,
que le schéma lit comme « à vérifier ».

Écriture : les lignes sont taguées `modele='jev-<backend>[+<escalade>]:v1'` et
portent `confiance` (probabilité de collaboration). Les mentions jugées non
collaboratives sont conservées, avec `externe=NULL` et leur faible confiance :
elles marquent l'amendement comme qualifié (l'API écarte alors ses lignes
GLiNER du diagramme) et l'UI peut les masquer. L'écriture est idempotente par
amendement et remplace toute ligne `jev-*` antérieure, quel qu'ait été le
backend : un seul verdict de classifieur par amendement, sans double compte.

Les seuils par défaut sont des points de départ : les caler sur un jeu
étiqueté avec `analysis/evaluate_mentions_jev.py`.

Usage:
    uv run python -m analysis.classify_mentions_jev --dossier DLR5L17N53187
    uv run python -m analysis.classify_mentions_jev --escalate semif --persist
    uv run python -m analysis.classify_mentions_jev --backend jev --limit 50
    uv run python -m analysis.classify_mentions_jev --dossier DLR5L17N53187 --recall
"""

import argparse
import json
import time
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from analysis.decision import DecisionBackend, create_backend
from analysis.extract_entities_gliner import MODELE as GLINER_MODELE
from analysis.extract_entities_gliner import fetch_amendements, triggers, unwrap
from etl.database import get_engine, upgrade_analysis_tables
from models.amendement import Amendement
from models.amendement_mention import AmendementMention

VERSION = "v1"
#: Préfixe commun des tags `modele` de cette passe (voir :func:`modele_tag`).
MODELE_PREFIX = "jev-"
OUTPUT_DIR = Path("analysis/output")

DEFAULT_BACKEND = "laya"

# Seuils de départ, à recaler sur un jeu étiqueté.
# Au-dessous : la mention n'est pas une collaboration déclarée.
DEFAULT_COLLAB_THRESHOLD = 0.5
# Au-dessous : on ne tranche pas le type, `typeEntite` et `externe` restent NULL.
DEFAULT_TYPE_THRESHOLD = 0.6
# Probabilité de collaboration jugée trop proche du seuil : on escalade.
ESCALATE_MARGIN = 0.2

# États envoyés au backend en un lot, et fréquence des commits.
BATCH_SIZE = 32
COMMIT_EVERY = 200

# Questions posées sur chaque mention. Les options de `type_entite` reprennent le
# vocabulaire `typeEntite` du modèle SQLAlchemy.
QUESTIONS: dict[str, dict] = {
    "est_collaborateur": {
        "type": "noul",
        "instructions": "Dans `citation`, l'amendement déclare-t-il avoir été rédigé "
        "avec, ou inspiré par, `entite` ?",
    },
    "type_entite": {
        "type": "choice",
        "instructions": "Quel type d'acteur est `entite` ?",
        "criteria": {
            "entreprise": "Société commerciale, marque, groupe industriel",
            "federation_professionnelle": "Fédération ou union d'entreprises d'un "
            "secteur (ex. AFNUM, Afep)",
            "syndicat": "Syndicat de salariés ou d'exploitants",
            "association": "Association loi 1901, collectif d'usagers ou de patients",
            "ong": "ONG environnementale ou humanitaire",
            "think_tank": "Centre de réflexion, fondation d'idées",
            "organe_public": "Administration, autorité indépendante, collectivité, "
            "établissement public",
            "autre": "Média, laboratoire de recherche, ou aucun des types ci-dessus",
        },
    },
    "force_lien": {
        "type": "score",
        "instructions": "Quelle est la nature du lien entre l'amendement et `entite` ?",
        "criteria": [
            "Simple citation ou référence à une position publique",
            "Inspiré d'une proposition de l'entité",
            "Rédigé ou travaillé directement avec l'entité",
        ],
    },
}

# Passe de rappel (optionnelle) : au niveau du paragraphe, pour les amendements
# où aucune famille de tournures n'a matché. Rien à nommer ici : les candidats
# vont en JSONL pour relecture, pas en base.
RECALL_QUESTIONS: dict[str, dict] = {
    "declare_collaboration": {
        "type": "noul",
        "instructions": "Ce `paragraphe` déclare-t-il que l'amendement a été rédigé "
        "avec, ou inspiré par, une organisation extérieure au Parlement et au "
        "Gouvernement ?",
    },
}
RECALL_MIN_LEN = 40


def modele_tag(backend: str, escalate: str | None) -> str:
    """Tag `modele` des lignes produites, ex. ``jev-laya+semif:v1``."""
    name = backend + (f"+{escalate}" if escalate else "")
    return f"{MODELE_PREFIX}{name}:{VERSION}"


def externe_of(type_entite: str | None) -> bool | None:
    """`externe` déduit du type : NULL quand le type ne tranche pas.

    `autre` regroupe médias et laboratoires, ni lobbies ni institutions : les
    compter comme externes gonflerait le diagramme, les compter comme publics
    les en ferait sortir sans trace. NULL dit « à vérifier ».
    """
    if type_entite in (None, "autre"):
        return None
    return type_entite != "organe_public"


def qualify(
    answers: dict,
    collab_threshold: float = DEFAULT_COLLAB_THRESHOLD,
    type_threshold: float = DEFAULT_TYPE_THRESHOLD,
) -> dict:
    """Colonnes de `amendement_mentions` tirées des réponses normalisées."""
    p_collab = answers["est_collaborateur"]["noul"]
    t = answers["type_entite"]
    type_entite = t["choice"] if t["confidence"] >= type_threshold else None
    collaborateur = p_collab >= collab_threshold
    return {
        "collaborateur": collaborateur,
        "typeEntite": type_entite,
        # Une mention écartée n'entre pas au diagramme, quel que soit son type.
        "externe": externe_of(type_entite) if collaborateur else None,
        "confiance": round(p_collab, 4),
        "forceLien": answers["force_lien"]["choice"],
    }


def is_uncertain(answers: dict, collab_threshold: float, type_threshold: float) -> bool:
    """Réponse à confier au backend d'escalade."""
    p_collab = answers["est_collaborateur"]["noul"]
    if abs(p_collab - collab_threshold) < ESCALATE_MARGIN:
        return True
    # Le type n'importe que pour une mention retenue.
    return (
        p_collab >= collab_threshold
        and answers["type_entite"]["confidence"] < type_threshold
    )


def state_of(mention: dict) -> dict[str, str]:
    """État soumis au classifieur : les champs cités par les questions."""
    return {
        "citation": mention["citation"],
        "entite": mention["entite"],
        "formulation": mention["formulation"] or "",
    }


def cascade(
    primary: DecisionBackend,
    secondary: DecisionBackend | None,
    states: list[dict],
    questions: dict,
    collab_threshold: float,
    type_threshold: float,
) -> tuple[list[dict], list[str]]:
    """Réponses du backend principal, les incertaines refaites par l'escalade.

    Renvoie aussi, pour chaque état, le nom du backend dont la réponse a été
    retenue (tracé dans le JSONL).
    """
    answers = primary.decide(states, questions)
    sources = [primary.name] * len(states)
    if secondary is None:
        return answers, sources
    redo = [
        i
        for i, a in enumerate(answers)
        if is_uncertain(a, collab_threshold, type_threshold)
    ]
    if redo:
        second = secondary.decide([states[i] for i in redo], questions)
        for i, a in zip(redo, second):
            answers[i] = a
            sources[i] = secondary.name
    return answers, sources


def fetch_gliner_mentions(limit: int | None, dossier: str | None) -> list[dict]:
    """Mentions nommées par GLiNER, pour `limit` amendements au plus.

    La limite porte sur les amendements, pas sur les mentions : l'écriture est
    idempotente par amendement, et en couper un en deux effacerait la moitié
    de ses lignes au passage suivant.
    """
    uids = (
        select(AmendementMention.amendementUid)
        .join(Amendement, Amendement.uid == AmendementMention.amendementUid)
        .where(
            AmendementMention.modele == GLINER_MODELE,
            AmendementMention.entite.is_not(None),
        )
        .group_by(AmendementMention.amendementUid)
        .order_by(AmendementMention.amendementUid)
    )
    if dossier:
        uids = uids.where(Amendement.dossierRefUid == dossier)
    if limit:
        uids = uids.limit(limit)

    query = (
        select(
            AmendementMention.amendementUid.label("uid"),
            AmendementMention.citation,
            AmendementMention.formulation,
            AmendementMention.entite,
            AmendementMention.typeEntite,
            AmendementMention.externe,
        )
        .where(
            AmendementMention.modele == GLINER_MODELE,
            AmendementMention.entite.is_not(None),
            AmendementMention.amendementUid.in_(uids.scalar_subquery()),
        )
        .order_by(AmendementMention.amendementUid, AmendementMention.id)
    )
    with get_engine().connect() as conn:
        return [dict(row) for row in conn.execute(query).mappings()]


def persist(session: Session, uid: str, mentions: list[dict], modele: str):
    """Réécrit les lignes jev d'un amendement, sans toucher aux autres passes."""
    session.execute(
        delete(AmendementMention).where(
            AmendementMention.amendementUid == uid,
            AmendementMention.modele.startswith(MODELE_PREFIX),
        )
    )
    for m in mentions:
        session.add(
            AmendementMention(
                amendementUid=uid,
                citation=m["citation"],
                formulation=m["formulation"],
                entite=m["entite"],
                typeEntite=m["typeEntite"],
                externe=m["externe"],
                confiance=m["confiance"],
                modele=modele,
            )
        )


def classify(
    mentions: list[dict],
    primary: DecisionBackend,
    secondary: DecisionBackend | None,
    collab_threshold: float,
    type_threshold: float,
):
    """Qualifie les mentions par lots, en place. Yield (fait, total)."""
    total = len(mentions)
    for i in range(0, total, BATCH_SIZE):
        chunk = mentions[i : i + BATCH_SIZE]
        answers, sources = cascade(
            primary,
            secondary,
            [state_of(m) for m in chunk],
            QUESTIONS,
            collab_threshold,
            type_threshold,
        )
        for m, a, source in zip(chunk, answers, sources):
            m["gliner"] = {"typeEntite": m["typeEntite"], "externe": m["externe"]}
            m.update(qualify(a, collab_threshold, type_threshold))
            m["answers"] = a
            m["backend"] = source
        yield min(i + BATCH_SIZE, total), total


def recall(
    backend: DecisionBackend, limit: int | None, dossier: str | None, threshold: float
) -> list[dict]:
    """Paragraphes sans tournure connue qui déclarent pourtant une collaboration."""
    candidates = []
    for uid, expose in fetch_amendements(limit, dossier):
        text = unwrap(expose)
        if triggers(text):
            continue  # déjà couvert par les familles de tournures
        paragraphs = [
            p.strip() for p in text.split("\n") if len(p.strip()) >= RECALL_MIN_LEN
        ]
        if not paragraphs:
            continue
        answers = backend.decide(
            [{"paragraphe": p} for p in paragraphs], RECALL_QUESTIONS
        )
        for p, a in zip(paragraphs, answers):
            score = a["declare_collaboration"]["noul"]
            if score >= threshold:
                candidates.append(
                    {"uid": uid, "paragraphe": p, "score": round(score, 4)}
                )
    return candidates


def run(
    limit: int | None = None,
    dossier: str | None = None,
    persist_db: bool = False,
    backend: str = DEFAULT_BACKEND,
    escalate: str | None = None,
    model: str | None = None,
    url: str | None = None,
    escalate_model: str | None = None,
    escalate_url: str | None = None,
    collab_threshold: float = DEFAULT_COLLAB_THRESHOLD,
    type_threshold: float = DEFAULT_TYPE_THRESHOLD,
    with_recall: bool = False,
):
    load_dotenv()
    modele = modele_tag(backend, escalate)
    mentions = fetch_gliner_mentions(limit, dossier)
    nb_uids = len({m["uid"] for m in mentions})
    dest = "base + JSONL" if persist_db else "JSONL"
    scope = f"dossier {dossier}" if dossier else "corpus"
    print(
        f"Qualification de {len(mentions)} mentions GLiNER "
        f"({nb_uids} amendements, {scope}, sortie: {dest}, modele={modele})..."
    )

    started = time.monotonic()
    primary = create_backend(backend, model=model, url=url)
    secondary = (
        create_backend(escalate, model=escalate_model, url=escalate_url)
        if escalate
        else None
    )
    print(f"\tbackends chargés ({time.monotonic() - started:.1f}s)")

    started = time.monotonic()
    for done, total in classify(
        mentions, primary, secondary, collab_threshold, type_threshold
    ):
        print(f"\tqualifié {done}/{total}")
    elapsed = time.monotonic() - started
    rate = len(mentions) / elapsed if elapsed else 0
    print(f"\t{elapsed:.1f}s ({rate:.1f} mentions/s)")

    by_uid: dict[str, list[dict]] = {}
    for m in mentions:
        by_uid.setdefault(m["uid"], []).append(m)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = OUTPUT_DIR / "mentions_jev.jsonl"
    session = None
    if persist_db:
        upgrade_analysis_tables()
        session = Session(get_engine())

    try:
        with out_path.open("w", encoding="utf-8") as out:
            for i, (uid, uid_mentions) in enumerate(by_uid.items(), start=1):
                record = {
                    "uid": uid,
                    "modele": modele,
                    "mentions": [
                        {
                            k: m[k]
                            for k in (
                                "citation",
                                "formulation",
                                "entite",
                                "typeEntite",
                                "externe",
                                "confiance",
                                "forceLien",
                                "gliner",
                                "backend",
                                "answers",
                            )
                        }
                        for m in uid_mentions
                    ],
                }
                out.write(json.dumps(record, ensure_ascii=False) + "\n")
                if session is not None:
                    persist(session, uid, uid_mentions, modele)
                    if i % COMMIT_EVERY == 0:
                        session.commit()
        if session is not None:
            session.commit()
    finally:
        if session is not None:
            session.close()

    report(mentions, secondary)
    print(f"\nRésultats détaillés : {out_path}")

    if with_recall:
        candidates = recall(primary, limit, dossier, collab_threshold)
        recall_path = OUTPUT_DIR / "mentions_jev_recall.jsonl"
        with recall_path.open("w", encoding="utf-8") as out:
            for c in candidates:
                out.write(json.dumps(c, ensure_ascii=False) + "\n")
        print(
            f"Rappel : {len(candidates)} paragraphes sans tournure connue "
            f"à relire -> {recall_path}"
        )


def report(mentions: list[dict], secondary: DecisionBackend | None):
    """Récap console, centré sur ce que le diagramme gagne ou perd."""
    kept = [m for m in mentions if m["collaborateur"]]
    print(
        f"\n{len(kept)}/{len(mentions)} mentions retenues comme collaborations "
        f"({len(mentions) - len(kept)} écartées, conservées avec externe=NULL)."
    )
    if secondary is not None:
        escalated = sum(1 for m in mentions if m["backend"] == secondary.name)
        print(f"  escaladées vers {secondary.name} : {escalated}")

    externe = sum(1 for m in kept if m["externe"] is True)
    public = sum(1 for m in kept if m["externe"] is False)
    undetermined = sum(1 for m in kept if m["externe"] is None)
    print(
        f"  externes : {externe} · publics (écartés) : {public} "
        f"· type non déterminé (externe=NULL, à vérifier) : {undetermined}"
    )

    # Ce que le diagramme perdait : les lignes GLiNER à externe=NULL.
    was_null = [m for m in mentions if m["gliner"]["externe"] is None]
    resolved = sum(
        1 for m in was_null if m["collaborateur"] and m["externe"] is not None
    )
    rejected = sum(1 for m in was_null if not m["collaborateur"])
    print(
        f"  GLiNER externe=NULL : {len(was_null)} -> tranchées {resolved}, "
        f"écartées {rejected}, toujours à vérifier "
        f"{len(was_null) - resolved - rejected}"
    )

    types: dict[str, int] = {}
    for m in kept:
        key = m["typeEntite"] or "(non tranché)"
        types[key] = types.get(key, 0) + 1
    print("Types d'entités retenues (fréquence) :")
    for type_entite, count in sorted(types.items(), key=lambda kv: -kv[1]):
        print(f"  {count:4d}  {type_entite}")


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limiter le nombre d'amendements (défaut : tout le corpus)",
    )
    parser.add_argument(
        "--dossier", default=None, help="Restreindre à un dossier, ex. DLR5L17N53187"
    )
    parser.add_argument(
        "--persist",
        action="store_true",
        help="Écrit aussi les mentions dans amendement_mentions (modele='jev-…:v1')",
    )
    parser.add_argument(
        "--backend",
        default=DEFAULT_BACKEND,
        help=f"Backend principal : laya, semif, jev (défaut : {DEFAULT_BACKEND})",
    )
    parser.add_argument("--model", default=None, help="Modèle du backend principal")
    parser.add_argument("--url", default=None, help="URL du backend principal (HTTP)")
    parser.add_argument(
        "--escalate",
        default=None,
        help="Backend d'escalade des réponses incertaines, ex. semif",
    )
    parser.add_argument("--escalate-model", default=None)
    parser.add_argument("--escalate-url", default=None)
    parser.add_argument(
        "--collab-threshold",
        type=float,
        default=DEFAULT_COLLAB_THRESHOLD,
        help=f"Seuil de collaboration (défaut : {DEFAULT_COLLAB_THRESHOLD})",
    )
    parser.add_argument(
        "--type-threshold",
        type=float,
        default=DEFAULT_TYPE_THRESHOLD,
        help=f"Seuil de confiance du type (défaut : {DEFAULT_TYPE_THRESHOLD})",
    )
    parser.add_argument(
        "--recall",
        action="store_true",
        help="Passe de rappel au paragraphe sur les amendements sans tournure (JSONL)",
    )
    args = parser.parse_args()
    run(
        limit=args.limit,
        dossier=args.dossier,
        persist_db=args.persist,
        backend=args.backend,
        escalate=args.escalate,
        model=args.model,
        url=args.url,
        escalate_model=args.escalate_model,
        escalate_url=args.escalate_url,
        collab_threshold=args.collab_threshold,
        type_threshold=args.type_threshold,
        with_recall=args.recall,
    )


if __name__ == "__main__":
    main()
