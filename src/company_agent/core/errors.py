class CompanyError(Exception):
    """Diagnóstico local que puede mostrarse al operador."""


class PlanError(CompanyError):
    pass


class InconsistentData(CompanyError):
    pass


class BudgetExhausted(CompanyError):
    pass


class ProviderError(Exception):
    """El mensaje del proveedor puede contener secretos. Nunca se persiste."""


class TemporaryProviderError(ProviderError):
    """Fallo recuperable sin consumo confirmado."""


class ToolError(Exception):
    pass
