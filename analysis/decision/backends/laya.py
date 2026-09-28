from analysis.decision.base import DecisionBackend, Questions, State
from analysis.decision.registry import register


@register("laya")
class LayaBackend(DecisionBackend):
    """Laya multilingue (mmBERT, 322M) en mémoire : un [MASK] par option.

    Chaque option est notée à son propre token masqué puis normalisée sur les
    options de la question : l'espace de réponse est donné à la requête, donc de
    nouveaux jeux de libellés ne demandent pas de réentraînement. Tourne sur CPU.

    Hors de la boîte, sa précision sur les questions à choix est faible : prévoir
    un affinage sur quelques centaines de mentions étiquetées, puis passer le
    checkpoint affiné via ``model=``.
    """

    def __init__(self, model: str = "convaiinnovations/laya-multilingual"):
        # Import tardif : chargement lourd (torch), et dépendance optionnelle.
        try:
            import laya
        except ImportError as exc:
            raise ImportError(
                "Le backend `laya` demande le paquet `laya` : uv pip install laya"
            ) from exc
        self.model = model
        self.agent = laya.load(model)

    def decide_raw(self, states: list[State], questions: Questions) -> list[dict]:
        return [self.agent.predict(state, questions) for state in states]
