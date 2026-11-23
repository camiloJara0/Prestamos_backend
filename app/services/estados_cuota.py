"""Estados de cuota: fuente única de verdad para predicados y listas.

La extensión de estados (prorrogada, trasladada, reestructurada,
refinanciada) se interpreta SIEMPRE a través de este módulo para que
todos los consumidores (pagos, mora, dashboard, reportes, scoring,
recordatorios) coincidan:

- ESTADOS_PAGADOS: la cuota está saldada (no genera deuda ni mora).
  `trasladada` = capital trasladado a otra cuota por política de pago.
- ESTADOS_PENDIENTES: la cuota sigue exigible (incluye `prorrogada`,
  que puede volver a vencer tras su nueva fecha).
- ESTADOS_PAGABLES: estados en los que se acepta un pago.
"""
from sqlalchemy import Column

ESTADOS_PAGADOS = ("pagado", "trasladada")
ESTADOS_PENDIENTES = (
    "pendiente", "vencido", "parcial", "prorrogada",
    "reestructurada", "refinanciada",
)
ESTADOS_PAGABLES = ESTADOS_PENDIENTES


def es_saldada(estado: str | None) -> bool:
    return estado in ESTADOS_PAGADOS


def es_pendiente(estado: str | None) -> bool:
    return estado in ESTADOS_PENDIENTES


def es_pagable(estado: str | None) -> bool:
    return estado in ESTADOS_PAGABLES


def columna_estado() -> Column:
    """Columna `estado` de prestamo_cuotas (para usar en filtros SQL)."""
    from app.models.models import PrestamoCuota

    return PrestamoCuota.estado


def filtro_pendientes():
    """Filtro SQL de cuotas exigibles (pendientes)."""
    return columna_estado().in_(ESTADOS_PENDIENTES)


def filtro_saladas():
    """Filtro SQL de cuotas saldadas (pagadas o trasladadas)."""
    return columna_estado().in_(ESTADOS_PAGADOS)
