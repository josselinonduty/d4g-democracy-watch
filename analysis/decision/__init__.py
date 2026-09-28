"""Classifieurs à questions typées (Jev et ses reproductions ouvertes).

Choisir un backend par son nom et poser des questions sans se soucier de la
façon dont il tourne::

    from analysis.decision import create_backend

    backend = create_backend("laya")                 # en local, mmBERT (CPU ok)
    answers = backend.decide([{"citation": ..., "entite": ...}], QUESTIONS)
    answers[0]["type_entite"]["choice"], answers[0]["type_entite"]["confidence"]

Backends intégrés :

- ``laya`` : Laya multilingue (mmBERT, 322M) chargé en mémoire.
- ``semif`` : serveur SemIf (Qwen3.5-4B figé, logits des lettres de réponse).
- ``jev`` : API hébergée de TypeSafe AI (clé ``JEV_API_KEY``).

``semif`` et ``jev`` partagent le client HTTP : le serveur de Laya et celui
d'openjev parlent le format de requête Jev, donc ``semif --url ...`` couvre aussi
un serveur Laya distant.

On ajoute un backend en déposant dans ``backends/`` un module qui sous-classe
:class:`DecisionBackend` et le décore avec ``@register("nom")``.
"""

from analysis.decision.base import DecisionBackend, normalize_answer
from analysis.decision.registry import available_backends, create_backend, register

__all__ = [
    "DecisionBackend",
    "available_backends",
    "create_backend",
    "normalize_answer",
    "register",
]
