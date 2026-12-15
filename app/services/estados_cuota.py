"""Estados de cuota: fuente única de verdad para predicados y listas.

La extensión de estados (prorrogada, trasladada, reestructurada,
refinanciada) se interpreta SIEMPRE a través de este módulo para que
todos los consumidores (pagos, mora, dashboard, reportes, scoring,
recordatorios) coincidan:

- ESTADOS_SALDADOS: la cuota no genera deuda ni mora exigible.
  `trasladada` = capital movido por política de pago parcial.
  `refinanciada` = deuda absorbida por una refinanciación consolidada
  (T4.2): vive en el nuevo préstamo; NO es pagable ni genera mora.
- ESTADOS_PENDIENTES: la cuota sigue exigible (incluye `prorrogada`,
  que puede volver a vencer tras su nueva fecha).
- ESTADOS_PAGABLES: estados en los que se acepta un pago.
"""
from sqlalchemy import Column

# Compatibilidad: alias histórico.
ESTADOS_PAGADOS = ESTADOS_SALDADOS = ("pagado", "trasladada", "refinanciada")
ESTADOS_PENDIENTES = (
    "pendiente", "vencido", "parcial", "prorrogada", "reestructurada",
)
ESTADOS_PAGABLES = ESTADOS_PENDIENTES


def es_saldada(estado: str | None) -> bool:
    return estado in ESTADOS_SALDADOS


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
    """Filtro SQL de cuotas saldadas (pagadas, trasladadas o refinanciadas)."""
    return columna_estado().in_(ESTADOS_SALDADOS)
