from analysis.decision.base import DecisionBackend

_BACKENDS: dict[str, type[DecisionBackend]] = {}


def register(name: str):
    """Décorateur de classe qui enregistre un :class:`DecisionBackend` sous `name`."""

    def decorator(cls: type[DecisionBackend]) -> type[DecisionBackend]:
        cls.name = name
        _BACKENDS[name] = cls
        return cls

    return decorator


def available_backends() -> list[str]:
    _load_builtin_backends()
    return sorted(_BACKENDS)


def create_backend(name: str, **kwargs) -> DecisionBackend:
    """Instancie le backend enregistré sous `name`.

    Les arguments nommés supplémentaires (``model=...``, ``url=...``) sont passés
    tels quels au constructeur du backend ; les valeurs ``None`` sont ignorées
    pour laisser jouer les défauts du backend.
    """
    _load_builtin_backends()
    try:
        cls = _BACKENDS[name]
    except KeyError:
        raise ValueError(
            f"Backend de décision inconnu {name!r}. "
            f"Disponibles : {', '.join(available_backends())}"
        )
    return cls(**{k: v for k, v in kwargs.items() if v is not None})


def _load_builtin_backends() -> None:
    """Importe les backends intégrés pour que leurs ``@register`` s'exécutent.

    Fait paresseusement (et non à l'import du paquet) : importer le registre ne
    doit jamais charger de dépendance lourde comme torch.
    """
    import analysis.decision.backends  # noqa: F401
