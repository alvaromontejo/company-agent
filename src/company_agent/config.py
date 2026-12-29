import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .core.errors import CompanyError


def is_local(url):
    try:
        parsed = urlsplit(url)
        local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        valid = (
            parsed.hostname
            and parsed.username is None
            and not parsed.query
            and not parsed.fragment
            and parsed.port != 0
            and not any(c.isspace() for c in url)
            and (parsed.scheme == "https" or (local and parsed.scheme == "http"))
        )
    except ValueError:
        valid = False
    if not valid:
        raise CompanyError(
            "COMPANY_API_BASE_URL debe usar HTTPS o HTTP local, sin credenciales ni parámetros"
        )
    return local


@dataclass(frozen=True)
class Config:
    global_micro: int = 1_000_000
    daily_micro: int = 100_000
    lease_seconds: int = 120
    backoff_seconds: int = 0
    max_tasks: int = 50
    max_depth: int = 5
    provider: str = "mock"
    api_base_url: str = field(default="https://api.openai.com/v1", repr=False)
    api_key: str = field(default="", repr=False)
    model_basic: str = "gpt-5-mini"
    model_mid: str = "gpt-5.4-mini"
    model_high: str = "gpt-5.4"
    pricing_json: str = field(default="{}", repr=False)
    http_timeout: float | None = None
    json_mode: bool = True
    allow_mock_ceo: bool = False

    def __post_init__(self):
        if min(self.global_micro, self.daily_micro, self.backoff_seconds) < 0:
            raise ValueError("Presupuesto y espera deben ser no negativos")
        if min(self.lease_seconds, self.max_tasks, self.max_depth) < 1:
            raise ValueError("Lease y límites del plan deben ser positivos")
        if self.provider not in ("mock", "openai"):
            raise CompanyError("COMPANY_PROVIDER debe ser mock u openai")
        if self.http_timeout is None:
            timeout = (
                min(60, self.lease_seconds - 5)
                if self.lease_seconds > 5
                else self.lease_seconds / 2
            )
            object.__setattr__(self, "http_timeout", timeout)
        if not 0 < self.http_timeout < self.lease_seconds:
            raise CompanyError("COMPANY_HTTP_TIMEOUT debe ser positivo y menor que el lease")
        if self.provider == "openai":
            if not is_local(self.api_base_url) and not self.api_key.strip():
                raise CompanyError("Falta COMPANY_API_KEY para el endpoint remoto")
            for model in (self.model_basic, self.model_mid, self.model_high):
                if not model.strip() or (self.api_key and self.api_key in model):
                    raise CompanyError("Configuración de modelos inválida")

    def require_local_provider(self):
        if self.provider == "openai" and not is_local(self.api_base_url):
            raise CompanyError(
                "Las llamadas remotas de IA están desactivadas. Usa importar-plan, siguiente y entregar."
            )

    @classmethod
    def from_env(cls, provider=None):
        selected = provider or os.getenv("COMPANY_PROVIDER", "mock")
        options = {"provider": selected}
        for name in (
            "global_micro",
            "daily_micro",
            "lease_seconds",
            "backoff_seconds",
            "max_tasks",
            "max_depth",
        ):
            key = "COMPANY_" + name.upper()
            if key in os.environ:
                options[name] = int(os.environ[key])
        if selected == "openai":
            for name in (
                "api_base_url",
                "api_key",
                "model_basic",
                "model_mid",
                "model_high",
                "pricing_json",
            ):
                key = "COMPANY_" + name.upper()
                if key in os.environ:
                    options[name] = os.environ[key].strip()
            if "COMPANY_HTTP_TIMEOUT" in os.environ:
                options["http_timeout"] = float(os.environ["COMPANY_HTTP_TIMEOUT"])
            mode = os.getenv("COMPANY_JSON_MODE", "true").lower()
            if mode not in ("true", "false", "1", "0"):
                raise CompanyError("COMPANY_JSON_MODE debe ser true o false")
            options["json_mode"] = mode in ("true", "1")
        return cls(**options)


DEFAULT_CONFIG = Config()
