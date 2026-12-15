"""Travas determinísticas: rodam antes e depois do LLM, sem depender dele."""
from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Iterable

# "R$ 1.200", "R$1200,00", "R$ 350", "350 reais", "1.200,50 reais"
_RE_PRECO = re.compile(
    r"R\$\s*(?P<a>\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:,\d{1,2})?)"
    r"|(?P<b>\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:,\d{1,2})?)\s*reais",
    re.IGNORECASE,
)

# Termos que levam direto ao humano, sem passar pelo LLM. Lista conservadora:
# um falso positivo custa só um handoff; um falso negativo pode virar
# orientação de saúde dada por bot.
_TERMOS_CLINICOS = [
    "gravida", "gestante", "gestacao", "amamentando", "amamentacao", "lactante",
    "alergia", "alergica", "alergico", "remedio", "medicamento", "medicacao",
    "anticoagulante", "roacutan", "isotretinoina", "contraindicacao", "contraindicado",
    "efeito colateral", "reacao", "inflamou", "inflamado", "infeccao", "doenca",
    "diabetes", "diabetica", "hipertensao", "pressao alta", "cancer", "quimioterapia",
    "autoimune", "herpes", "queloide", "cirurgia recente", "estou doente",
]


def _sem_acento(texto: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", texto.lower()) if unicodedata.category(c) != "Mn"
    )


def pede_orientacao_clinica(texto: str | None) -> bool:
    if not texto:
        return False
    t = _sem_acento(texto)
    return any(re.search(rf"\b{re.escape(termo)}", t) for termo in _TERMOS_CLINICOS)


def _decimal(valor: str) -> Decimal | None:
    try:
        return Decimal(valor.replace(".", "").replace(",", "."))
    except InvalidOperation:
        return None


def precos_citados(texto: str | None) -> set[Decimal]:
    if not texto:
        return set()
    achados = set()
    for m in _RE_PRECO.finditer(texto):
        valor = _decimal(m.group("a") or m.group("b"))
        if valor is not None:
            achados.add(valor.normalize())
    return achados


def precos_invalidos(texto: str | None, permitidos: Iterable[Decimal | float | int | None]) -> set[Decimal]:
    """Preços no texto que não vêm do cadastro da clínica."""
    ok = {Decimal(str(p)).normalize() for p in permitidos if p is not None}
    return {p for p in precos_citados(texto) if p not in ok}


# Contraproposta de valor: o cliente cita um valor em dinheiro para negociar.
# Regra de negócio firme (ir para humano), então é trava determinística, não
# instrução de prompt. Falso positivo custa um handoff; falso negativo, uma
# negociação feita pelo bot.
_NAO_DINHEIRO = r"(?!\s*(?:h\b|hs\b|hr|hora|min|:|dia|semana|mes|mês|sess|x\b|vez|vezes|ano|%|º|ª))"
_RE_CONTRAPROPOSTA = re.compile(
    r"r\$\s*\d"                                               # R$ 400
    r"|\d[\d.,]*\s*(?:reais|conto|contos|pila)\b"             # 400 reais
    r"|\b(?:faz|fazem|faria|fecha|fechar|fecho|sai|deixa|consegue|fica)\b"
    r"[^.?!\n]{0,25}?\b(?:por|em)\s+(?:\d{2,}|\d[.,]\d{3})[\d.,]*" + _NAO_DINHEIRO,  # faz por 400 / 1.200
    re.IGNORECASE,
)


def propoe_valor(texto: str | None) -> bool:
    return bool(texto) and _RE_CONTRAPROPOSTA.search(texto) is not None



# "Cancelado ✅", "cancelei", "foi desmarcada", "remarquei", "já está remarcado".
_RE_AFIRMA_CANCELAMENTO = re.compile(
    r"\b(cancelad[oa]s?|cancelei|desmarcad[oa]s?|desmarquei|remarcad[oa]s?|remarquei)\b"
)


def afirma_cancelamento(texto: str | None) -> bool:
    """O texto afirma que um horário foi cancelado ou remarcado.

    Usado depois do LLM: se ele afirma isso sem a ferramenta ter cancelado,
    o texto é trocado (no teste real de 10/12 o bot disse "Cancelado ✅" e o
    horário continuou ativo).
    """
    return bool(texto) and bool(_RE_AFIRMA_CANCELAMENTO.search(_sem_acento(texto)))
