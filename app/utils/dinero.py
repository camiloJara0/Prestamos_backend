"""Aritmética monetaria con precisión decimal (T1.3 - Etapa 1).

El sistema histórico opera con `Float` (IEEE754) en BD y `round()` de
Python (redondeo bancario: .005 → par). Este módulo centraliza el cálculo
en `Decimal` para eliminar errores acumulados y expone conversiones en los
límites (BD/JSON reciben floats, la lógica interna opera en Decimal).

Modo de redondeo configurable vía `modo`:
- "medio_arriba": redondeo comercial (0.005 → 0.01), el habitual en caja.
- "bancario": redondeo del SDK de Python (0.005 → al par más cercano).

Uso recomendado: los servicios reciben floats, convierten con `a_decimal`,
operan, y devuelven floats con `a_float` solo al persistir/serializar.
"""
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP, ROUND_HALF_EVEN, getcontext

getcontext().prec = 28

CENTAVO = Decimal("0.01")

_MODOS = {
    "medio_arriba": ROUND_HALF_UP,
    "bancario": ROUND_HALF_EVEN,
}


def a_decimal(valor) -> Decimal:
    """Convierte a Decimal de forma segura (floats vía str para evitar ruido)."""
    if valor is None:
        return Decimal("0")
    if isinstance(valor, Decimal):
        return valor
    if isinstance(valor, float):
        return Decimal(str(valor))
    if isinstance(valor, int):
        return Decimal(valor)
    texto = str(valor).strip().replace(",", "").replace("$", "")
    return Decimal(texto) if texto else Decimal("0")


def redondear(valor, modo: str = "medio_arriba") -> Decimal:
    """Redondea a centavos con el modo indicado."""
    return a_decimal(valor).quantize(CENTAVO, rounding=_MODOS.get(modo, ROUND_HALF_UP))


def redondear_a_unidad(valor, unidad: int = 1, modo: str = "medio_arriba") -> Decimal:
    """Redondea al múltiplo de `unidad` (T3.5): 100 → centenas, etc.

    Es el redondeo financiero configurable aplicado al crear préstamos
    (valor de cuota); la distribución de pagos siempre es a centavos.
    Con unidad=1 el redondeo conserva los centavos (sin cambio efectivo).
    """
    u = a_decimal(unidad if unidad and unidad > 0 else 1)
    redondeo = _MODOS.get(modo, ROUND_HALF_UP)
    if u <= Decimal("1"):
        return redondear(valor, modo)
    cociente = a_decimal(valor) / u
    return cociente.quantize(Decimal("1"), rounding=redondeo) * u


def a_float(valor) -> float:
    """Decimal → float para persistencia/serialización (2 decimales)."""
    return float(redondear(valor))


def suma(valores) -> Decimal:
    """Suma exacta de una secuencia de montos (tolera None)."""
    total = Decimal("0")
    for v in valores:
        if v is not None:
            total += a_decimal(v)
    return total


def cuantizar(valor) -> Decimal:
    """Trunca a centavos SIN redondear (conserva el valor ya redondeado)."""
    return a_decimal(valor).quantize(CENTAVO, rounding=ROUND_DOWN)


def es_cero(valor) -> bool:
    """¿El monto es ~cero (tolerancia de centavo)?"""
    return abs(a_decimal(valor)) < Decimal("0.011")


def exceso(valor_pagado, total) -> Decimal:
    """Cuánto excede un pago sobre el total exigible (>= 0)."""
    ex = a_decimal(valor_pagado) - a_decimal(total)
    return ex if ex > Decimal("0") else Decimal("0")
