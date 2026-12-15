"""Capitalización del interés vencido no pagado (Etapa 4, T4.3 / NR5).

Política del dominio 'capitalizacion' (clave `politica_capitalizacion`,
congelada en el snapshot del préstamo):

    {"habilitada": false, "destino": "siguiente_cuota_capital" | "siguiente_cuota_interes"}

Ejecución DIARIA (desde `procesar_moras`, tarea 00:00): para cada cuota
vencida con interés pendiente, el interés impago se traslada a la siguiente
cuota pendiente (al capital o al interés según `destino`) y se anota en
`historial_politicas_pago` (comportamiento `capitalizar_interes`) — esa
anotación es el dedupe: cada cuota se capitaliza UNA sola vez.

NOTA FINANCIERA (riesgo documentado): capitalizar interés cambia la base
del crédito. La habilitación por defecto es FALSE y la modalidad debe ser
financiera y jurídicamente admisible para el prestamista (riesgo de usura
compuesta según la entidad); es decisión explícita de configuración.
"""
from datetime import date, datetime, timezone
import json

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.models import HistorialPoliticaPago, PrestamoCuota
from app.services.estados_cuota import ESTADOS_PENDIENTES
from app.services.pago import _abonos_cuota
from app.utils.dinero import a_decimal, a_float


def _interes_pendiente_cuota(db: Session, cuota: PrestamoCuota) -> float:
    abonos = _abonos_cuota(db, cuota.id)
    return a_float(max(a_decimal(0), a_decimal(cuota.interes or 0.0) - a_decimal(abonos["interes"])))


def _ya_capitalizada(db: Session, cuota_id: int) -> bool:
    return (
        db.query(HistorialPoliticaPago)
        .filter(
            HistorialPoliticaPago.cuota_id == cuota_id,
            HistorialPoliticaPago.comportamiento == "capitalizar_interes",
        )
        .first()
    ) is not None


def procesar_capitalizacion(db: Session, hoy: date | None = None) -> int:
    """Traslada el interés vencido no pagado según la política del préstamo.

    Devuelve la cantidad de cuotas capitalizadas (para métricas del cron).
    """
    hoy = hoy or date.today()
    from app.services import politicas as politicas_svc

    procesadas = 0
    # Cuota VENCIDA = pendiente con fecha vencida (el estado 'vencido' lo
    # marca el flujo de pagos, no hay cron que lo actualice: la fecha manda).
    from app.services.estados_cuota import ESTADOS_PENDIENTES as _PENDIENTES

    cuotas_vencidas = (
        db.query(PrestamoCuota)
        .filter(
            PrestamoCuota.estado.in_(_PENDIENTES),
            PrestamoCuota.fecha_vencimiento < hoy,
        )
        .all()
    )

    for cuota in cuotas_vencidas:
        prestamo = cuota.prestamo
        if prestamo is None or prestamo.estado != "activo":
            continue
        politica = politicas_svc.resolver_prestamo(db, prestamo, "capitalizacion")
        if not politica.get("habilitada"):
            continue
        if _ya_capitalizada(db, cuota.id):
            continue

        monto = _interes_pendiente_cuota(db, cuota)
        if monto <= 0.01:
            continue

        destino = politica.get("destino", "siguiente_cuota_capital")
        siguiente = (
            db.query(PrestamoCuota)
            .filter(
                PrestamoCuota.prestamo_id == prestamo.id,
                PrestamoCuota.numero_cuota > cuota.numero_cuota,
                PrestamoCuota.estado.in_(ESTADOS_PENDIENTES),
            )
            .order_by(PrestamoCuota.numero_cuota.asc())
            .first()
        )
        if siguiente is None:
            continue  # sin cuota destino: el interés vencido queda pendiente

        campos = ("capital", "interes", "valor_cuota")
        antes = {c: getattr(siguiente, c) for c in campos}
        if destino == "siguiente_cuota_capital":
            siguiente.capital = a_float(a_decimal(siguiente.capital or 0.0) + a_decimal(monto))
        else:
            siguiente.interes = a_float(a_decimal(siguiente.interes or 0.0) + a_decimal(monto))
        siguiente.valor_cuota = a_float(a_decimal(siguiente.valor_cuota or 0.0) + a_decimal(monto))

        # La cuota origen pierde el interés trasladado (queda 0 pendiente).
        cuota.interes = a_float(a_decimal(cuota.interes or 0.0) - a_decimal(monto))

        politica_pagos = politicas_svc.resolver_prestamo(db, prestamo, "pagos")
        db.add(HistorialPoliticaPago(
            pago_id=None,
            prestamo_id=prestamo.id,
            cuota_id=cuota.id,
            usuario_id=prestamo.usuario_id,
            comportamiento="capitalizar_interes",
            politica="politica_capitalizacion",
            prioridad=None,
            saldo_antes=round(prestamo.saldo_pendiente or 0.0, 2),
            saldo_despues=round(prestamo.saldo_pendiente or 0.0, 2),  # no cambia el saldo total
            cuotas_afectadas="[]",
            cuotas_generadas="[]",
            detalle=json.dumps({
                "monto": monto,
                "destino": destino,
                "cuota_origen": cuota.id,
                "cuota_destino": siguiente.id,
                "destino_antes": antes,
            }, ensure_ascii=False),
            fecha=datetime.now(timezone.utc),
        ))
        procesadas += 1

    if procesadas:
        db.commit()
    return procesadas
