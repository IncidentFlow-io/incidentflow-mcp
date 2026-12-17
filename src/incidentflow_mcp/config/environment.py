from typing import Annotated, Literal

from pydantic import AliasChoices, BaseModel, BeforeValidator, Field

# Supported aliases for runtime settings and build provenance.
_ENVIRONMENT_ALIASES: dict[str, "RuntimeEnvironment"] = {
    "dev": "dev",
    "development": "dev",
    "local": "dev",
    "test": "dev",
    "stage": "staging",
    "stg": "staging",
    "staging": "staging",
    "prod": "production",
    "production": "production",
}


RuntimeEnvironment = Literal["dev", "staging", "production"]


def normalize_environment(raw: str) -> RuntimeEnvironment:
    key = raw.strip().lower() if isinstance(raw, str) else ""
    value = _ENVIRONMENT_ALIASES.get(key)
    if value not in ("dev", "staging", "production"):
        raise ValueError("runtime environment must be dev, staging or production")
    return value


CanonicalEnvironment = Annotated[RuntimeEnvironment, BeforeValidator(normalize_environment)]


class EnvironmentSettings(BaseModel):
    environment: CanonicalEnvironment = "dev"
    incidentflow_env: CanonicalEnvironment | None = Field(
        default=None,
        validation_alias=AliasChoices("INCIDENTFLOW_ENV"),
        description="Runtime lane. Takes precedence over ENVIRONMENT.",
    )

    def runtime_environment(self) -> RuntimeEnvironment:
        return self.incidentflow_env or self.environment

    def resolved_environment(self) -> RuntimeEnvironment:
        return self.runtime_environment()
