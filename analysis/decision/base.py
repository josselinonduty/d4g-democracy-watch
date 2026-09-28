"""Contrat commun des classifieurs à questions typées (famille Jev).

Un classifieur de ce type ne trouve rien dans le texte : on lui passe un *état*
(quelques champs texte) et des questions typées, et il répond à chacune par des
probabilités. Trois formes de question, reprises du format de requête Jev :

- ``noul`` : oui/non, réponse ``{"noul": p_oui}``.
- ``choice`` : une option parmi ``criteria`` (dict option -> description).
- ``score`` : une position sur une échelle ordonnée ``criteria`` (liste).

Chaque backend parle son propre dialecte ; :func:`normalize_answer` ramène leurs
réponses à une forme unique pour que l'appelant n'ait pas à les distinguer :

- ``noul`` -> ``{"noul": float}``
- ``choice`` -> ``{"choice": str, "confidence": float, "probs": {option: p}}``
- ``score`` -> ``{"choice": str, "index": int, "confidence": float,
  "probs": [p, ...], "score": float}`` où ``score`` est l'espérance de la
  position, ramenée dans [0, 1].
"""

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence

State = dict[str, str]
Questions = dict[str, dict]
Answers = dict[str, dict]

QUESTION_TYPES = {"noul", "choice", "score"}


class DecisionBackend(ABC):
    """Une stratégie pour répondre à des questions typées sur un état.

    Les backends concrets s'enregistrent sous un nom avec ``@register("...")``
    (voir :mod:`analysis.decision.registry`) et s'instancient via
    :func:`analysis.decision.create_backend`.
    """

    #: Clé de registre, posée par le décorateur ``@register``.
    name: str = ""

    @abstractmethod
    def decide_raw(self, states: list[State], questions: Questions) -> list[dict]:
        """Réponses brutes du modèle, une par état, dans son propre format."""

    def decide(self, states: list[State], questions: Questions) -> list[Answers]:
        """Répond aux mêmes questions pour chaque état, réponses normalisées.

        Les implémentations sont censées regrouper les états en interne : passer
        autant d'états d'un coup que la mémoire le permet.
        """
        validate_questions(questions)
        raw = self.decide_raw(states, questions)
        if len(raw) != len(states):
            raise RuntimeError(
                f"{self.name}: {len(raw)} réponses pour {len(states)} états"
            )
        return [
            {
                key: normalize_answer(question, answers.get(key))
                for key, question in questions.items()
            }
            for answers in raw
        ]


def validate_questions(questions: Questions) -> None:
    """Refuse une question mal formée avant tout appel au modèle."""
    for key, q in questions.items():
        qtype = q.get("type")
        if qtype not in QUESTION_TYPES:
            raise ValueError(f"question {key!r} : type inconnu {qtype!r}")
        if not q.get("instructions"):
            raise ValueError(f"question {key!r} : instructions manquantes")
        if qtype == "choice" and not isinstance(q.get("criteria"), Mapping):
            raise ValueError(f"question {key!r} : `criteria` doit être un dict")
        if qtype == "score" and not isinstance(q.get("criteria"), Sequence):
            raise ValueError(f"question {key!r} : `criteria` doit être une liste")
        if qtype != "noul" and len(q["criteria"]) < 2:
            raise ValueError(f"question {key!r} : au moins deux critères")


def options_of(question: dict) -> list[str]:
    """Options d'une question ``choice`` ou ``score``, dans l'ordre déclaré."""
    return list(question.get("criteria") or [])


def _probs_as_list(raw: dict, options: list[str]) -> list[float] | None:
    """Distribution sur les options, quelle que soit sa forme d'origine."""
    probs = raw.get("probs", raw.get("probabilities"))
    if probs is None:
        return None
    if isinstance(probs, Mapping):
        values = [float(probs.get(o, 0.0)) for o in options]
    else:
        values = [float(p) for p in probs]
    if len(values) != len(options):
        raise ValueError(f"{len(values)} probabilités pour {len(options)} options")
    total = sum(values)
    return [v / total for v in values] if total > 0 else values


def _as_index(value, options: list[str]) -> int:
    """Position d'une option donnée par son libellé ou par son rang."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return options.index(value)


def normalize_answer(question: dict, raw) -> dict:
    """Ramène la réponse d'un backend à la forme décrite en tête de module."""
    if raw is None:
        raise ValueError(f"réponse manquante pour « {question['instructions']} »")
    qtype = question["type"]

    if qtype == "noul":
        if isinstance(raw, (int, float)):
            return {"noul": float(raw)}
        for key in ("noul", "yes", "p_yes", "probability"):
            if key in raw:
                return {"noul": float(raw[key])}
        raise ValueError(f"réponse oui/non illisible : {raw!r}")

    options = options_of(question)
    probs = _probs_as_list(raw, options)
    if probs is not None:
        index = max(range(len(options)), key=probs.__getitem__)
        confidence = probs[index]
    else:
        index = _as_index(raw.get("choice", raw.get("index")), options)
        confidence = float(raw.get("confidence", 1.0))

    if qtype == "choice":
        return {
            "choice": options[index],
            "confidence": confidence,
            "probs": dict(zip(options, probs)) if probs is not None else None,
        }

    # score : on garde l'argmax (lisible) et l'espérance (utile pour trier).
    if probs is not None:
        expected = sum(i * p for i, p in enumerate(probs)) / (len(options) - 1)
    else:
        expected = index / (len(options) - 1)
    return {
        "choice": options[index],
        "index": index,
        "confidence": confidence,
        "probs": probs,
        "score": expected,
    }
