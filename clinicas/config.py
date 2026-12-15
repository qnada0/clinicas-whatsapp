"""Configuração do módulo de clínicas, lida só de variáveis de ambiente.

Nenhum segredo tem valor padrão: se faltar, o processo não sobe.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


class ConfigError(RuntimeError):
    pass


def _obrigatoria(nome: str) -> str:
    valor = os.getenv(nome)
    if not valor:
        raise ConfigError(f"Variável de ambiente obrigatória ausente: {nome}")
    return valor


def _bool(nome: str, padrao: bool = False) -> bool:
    valor = os.getenv(nome)
    if valor is None:
        return padrao
    return valor.strip().lower() in {"1", "true", "sim", "yes"}


@dataclass(frozen=True)
class Settings:
    database_url: str
    whatsapp_access_token: str
    whatsapp_app_secret: str
    whatsapp_verify_token: str
    graph_api_version: str = "v23.0"
    llm_provider: str = "anthropic"
    llm_api_key: str = ""
    llm_model: str = ""
    debounce_segundos: int = 2
    # Só para desenvolvimento local: permite conectar como superusuário (ignora RLS).
    permitir_papel_privilegiado: bool = False
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=_obrigatoria("CLINICAS_DATABASE_URL"),
            whatsapp_access_token=_obrigatoria("CLINICAS_WHATSAPP_ACCESS_TOKEN"),
            whatsapp_app_secret=_obrigatoria("CLINICAS_WHATSAPP_APP_SECRET"),
            whatsapp_verify_token=_obrigatoria("CLINICAS_WHATSAPP_VERIFY_TOKEN"),
            graph_api_version=os.getenv("CLINICAS_GRAPH_API_VERSION", "v23.0"),
            llm_provider=os.getenv("CLINICAS_LLM_PROVIDER", "anthropic"),
            llm_api_key=os.getenv("CLINICAS_LLM_API_KEY", ""),
            llm_model=os.getenv("CLINICAS_LLM_MODEL", ""),
            debounce_segundos=int(os.getenv("CLINICAS_DEBOUNCE_SEGUNDOS", "2")),
            permitir_papel_privilegiado=_bool("CLINICAS_PERMITIR_PAPEL_PRIVILEGIADO"),
        )


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings.from_env()
    return _settings


def set_settings(settings: Settings) -> None:
    """Usado pelos testes e pela CLI."""
    global _settings
    _settings = settings
