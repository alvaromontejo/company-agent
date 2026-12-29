from ..core.errors import CompanyError
from .mock import MockProvider
from .openai_compat import OpenAICompatibleProvider


class Router:
    def __init__(self, providers=None, tiers=None):
        # Modelo -> (adaptador, límite estimado en microunidades por llamada).
        if providers is None:
            mock = MockProvider()
            providers = {"mock-v1": (mock, 100), "mock-pro": (mock, 180)}
        self.providers = providers
        self.tiers = (
            tiers
            if tiers is not None
            else {"basic": "mock-v1", "mid": "mock-v1", "high": "mock-pro"}
        )
        if any(
            not isinstance(estimate, int) or estimate < 0 for _, estimate in self.providers.values()
        ):
            raise ValueError("Estimación de consumo inválida")

    @classmethod
    def from_config(cls, config):
        if config.provider == "mock":
            return cls()
        adapter = OpenAICompatibleProvider(config)
        tiers = {"basic": config.model_basic, "mid": config.model_mid, "high": config.model_high}
        return cls(
            {name: (adapter, price.estimate_micro) for name, price in adapter.prices.items()}, tiers
        )

    def resolve(self, tier, model):
        if model == "auto":
            if tier not in self.tiers:
                raise CompanyError(f"No hay ruta para el tier {tier}")
            model = self.tiers[tier]
        provider, estimate = self.route(model)
        return model, provider, estimate

    def route(self, model):
        if model not in self.providers:
            raise CompanyError(f"No hay proveedor configurado para {model}")
        return self.providers[model]
