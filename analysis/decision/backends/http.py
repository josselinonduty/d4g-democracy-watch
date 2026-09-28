from os import getenv

import httpx

from analysis.decision.base import DecisionBackend, Questions, State
from analysis.decision.registry import register


class JevHttpBackend(DecisionBackend):
    """Interroge un serveur qui parle le format de requête Jev.

    Une requête par état : ``POST url`` avec ``{"state": ..., "questions": ...}``,
    réponse ``{"answers": {clé: ...}}`` (ou directement le dict des réponses).
    Les formes de réponse propres à chaque serveur sont absorbées par
    :func:`analysis.decision.base.normalize_answer`.

    Un 422 signale une question mal formée : on le remonte avec le corps de la
    réponse, qui nomme le problème, plutôt qu'un simple code HTTP.
    """

    default_url = ""
    api_key_env = ""

    def __init__(
        self, url: str | None = None, model: str | None = None, timeout: float = 120
    ):
        self.url = url or self.default_url
        if not self.url:
            raise ValueError(f"{self.name}: URL du serveur requise (--url)")
        self.model = model
        headers = {}
        if self.api_key_env:
            key = getenv(self.api_key_env)
            if not key:
                raise ValueError(f"{self.name}: variable {self.api_key_env} absente")
            headers["Authorization"] = f"Bearer {key}"
        self.client = httpx.Client(headers=headers, timeout=timeout)

    def _ask(self, state: State, questions: Questions) -> dict:
        body: dict = {"state": state, "questions": questions}
        if self.model:
            body["model"] = self.model
        response = self.client.post(self.url, json=body)
        if response.status_code == 422:
            raise ValueError(f"{self.name}: requête refusée (422) : {response.text}")
        response.raise_for_status()
        payload = response.json()
        return payload.get("answers", payload)

    def decide_raw(self, states: list[State], questions: Questions) -> list[dict]:
        return [self._ask(state, questions) for state in states]


@register("semif")
class SemIfBackend(JevHttpBackend):
    """Serveur SemIf (Qwen3.5-4B figé, softmax sur les logits des lettres de réponse).

    Le plus précis des candidats sous 7B, mais il lui faut un GPU : on le garde
    pour l'escalade des cas incertains plutôt que pour tout le corpus. Pointe
    aussi bien vers le serveur de Laya ou d'openjev, qui parlent le même format.
    """

    default_url = "http://localhost:8080/v1/systemone"


@register("jev")
class JevApiBackend(JevHttpBackend):
    """API hébergée de TypeSafe AI : modèle fermé, les exposés sortent du poste.

    L'URL vient de ``--url`` ou de ``JEV_API_URL``, la clé de ``JEV_API_KEY``.
    """

    api_key_env = "JEV_API_KEY"

    def __init__(self, url: str | None = None, **kwargs):
        super().__init__(url=url or getenv("JEV_API_URL"), **kwargs)
