"""Refinanciación consolidada (Etapa 4, T4.2): N orígenes → un nuevo préstamo.

Reglas (control de riesgos):
- Solo préstamos ACTIVOS del mismo dueño y del MISMO cliente.
- Base consolidable por origen: capital pendiente + interés pendiente
  (opcional) + mora pendiente (opcional). El desglose por origen queda
  registrado en `prestamos_refinanciaciones`.
- Los orígenes pasan a estado `refinanciado`; sus cuotas pendientes a
  `refinanciada` (absorbidas: NO pagables, sin mora — estados_cuota).
- El nuevo préstamo congela el snapshot de políticas al desembolsarse.
- No mueve caja (no hay desembolso nuevo de capital propio del prestamista).
- Reversible por trazabilidad: la operación se audita con montos por origen.
"""
from datetime import date

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.models import (
    Pago, PagoAplicacion, Prestamo, PrestamoCuota, PrestamosRefinanciacion,
)
from app.core.context import aplicar_filtro_usuario
from app.services.estados_cuota import ESTADOS_PENDIENTES
from app.services.pago import _abonos_cuota
from app.utils.dinero import a_decimal, a_float, redondear

MAX_ORIGENES = 10


def _pendientes_prestamo(db: Session, prestamo_id: int):
    return (
        db.query(PrestamoCuota)
        .filter(
            PrestamoCuota.prestamo_id == prestamo_id,
            PrestamoCuota.estado.in_(ESTADOS_PENDIENTES),
        )
        .all()
    )


def montos_consolidables(db: Session, prestamo: Prestamo, incluir_interes: bool, incluir_mora: bool) -> dict:
    """Montos consolidables de un préstamo activo (diagnóstico y uso real)."""
    from app.services.pago import resumen_deuda_prestamo

    cuotas = _pendientes_prestamo(db, prestamo.id)
    capital = a_decimal(0)
    interes = a_decimal(0)
    for c in cuotas:
        abonos = _abonos_cuota(db, c.id)
        capital += a_decimal(c.capital or 0.0) - a_decimal(abonos["capital"])
        interes += a_decimal(c.interes or 0.0) - a_decimal(abonos["interes"])
    capital = redondear(capital) if capital > a_decimal(0) else a_decimal(0)
    interes = redondear(interes) if interes > a_decimal(0) else a_decimal(0)
    mora = a_decimal(0)
    if incluir_mora:
        resumen = resumen_deuda_prestamo(db, prestamo)
        mora = redondear(resumen.get("mora_pendiente") or 0.0)
    base_capital = capital + (interes if incluir_interes else a_decimal(0))
    return {
        "capital": a_float(base_capital),
        "interes_vencido": a_float(interes) if incluir_interes else 0.0,
        "mora": a_float(mora),
        "total": a_float(base_capital + mora),
    }


def refinanciar_consolidada(db: Session, datos, usuario_id: int, ip_address: str | None = None) -> Prestamo:
    """Consolida N préstamos activos del mismo cliente en un préstamo nuevo."""
    from app.services.prestamo import (
        _construir_snapshot, _politica_legacy, _d,
        fecha_vencimiento_cuota, generar_referencia_unica_cuota, _redondeo_financiero,
    )

    ids = list(dict.fromkeys(datos.prestamos_ids or []))
    if not ids:
        raise HTTPException(status_code=400, detail="Indica al menos un préstamo a consolidar")
    if len(ids) > MAX_ORIGENES:
        raise HTTPException(status_code=400, detail=f"Máximo {MAX_ORIGENES} préstamos por refinanciación")

    origenes = (
        aplicar_filtro_usuario(db.query(Prestamo), Prestamo)
        .filter(Prestamo.id.in_(ids))
        .all()
    )
    if len(origenes) != len(ids):
        raise HTTPException(status_code=404, detail="Alguno de los préstamos indicados no existe o no es tuyo")

    for p in origenes:
        if p.estado != "activo":
            raise HTTPException(
                status_code=400,
                detail=f"El préstamo #{p.id} está en estado '{p.estado}'; solo se consolidan préstamos activos",
            )
    clientes = {p.cliente_id for p in origenes}
    if len(clientes) != 1:
        raise HTTPException(status_code=400, detail="Todos los préstamos deben ser del mismo cliente")
    dueño = origenes[0].usuario_id
    cliente_id = origenes[0].cliente_id
    tipo_prestamo = origenes[0].tipo_prestamo

    incluir_interes = bool(getattr(datos, "incluir_interes_vencido", False))
    incluir_mora = bool(getattr(datos, "incluir_mora", False))

    desglose_por_origen = []
    capital_total = a_decimal(0)
    interes_total_incl = a_decimal(0)
    mora_total = a_decimal(0)
    for p in sorted(origenes, key=lambda x: x.id):
        m = montos_consolidables(db, p, incluir_interes, incluir_mora)
        if m["total"] <= 0.01:
            raise HTTPException(
                status_code=400,
                detail=f"El préstamo #{p.id} no tiene saldo consolidable",
            )
        desglose_por_origen.append((p, m))
        capital_total += a_decimal(m["capital"])
        interes_total_incl += a_decimal(m["interes_vencido"])
        mora_total += a_decimal(m["mora"])

    capital_base = a_float(capital_total)
    # La mora incluida se trata como parte del capital consolidado (cargo real).
    fecha_refi = datos.fecha or date.today()

    interes_nuevo = _d(a_decimal(capital_base) * a_decimal(datos.porcentaje_interes) / 100 * datos.numero_cuotas)
    monto_total = _d(a_decimal(capital_base) + a_decimal(interes_nuevo) + mora_total)
    valor_cuota_regular = _d(a_decimal(monto_total) / datos.numero_cuotas)

    snapshot_politica = _construir_snapshot(db, dueño)
    nuevo = Prestamo(
        cliente_id=cliente_id,
        tipo_prestamo_id=origenes[0].tipo_prestamo_id,
        fecha_prestamo=fecha_refi,
        capital_prestado=capital_base,
        porcentaje_interes=datos.porcentaje_interes,
        interes_total=interes_nuevo,
        monto_total=monto_total,
        numero_cuotas=datos.numero_cuotas,
        valor_cuota=_redondeo_financiero(db, valor_cuota_regular),
        saldo_pendiente=monto_total,
        estado="activo",
        observaciones=datos.observaciones or f"Refinanciación consolidada de {len(ids)} préstamo(s)",
        usuario_id=dueño,
        politica_json=snapshot_politica,
        politica_pago=_politica_legacy(snapshot_politica),
    )
    db.add(nuevo)
    db.flush()

    capital_regular = _d(a_decimal(capital_base) / datos.numero_cuotas)
    interes_regular = _d(a_decimal(interes_nuevo) / datos.numero_cuotas)
    for i in range(1, datos.numero_cuotas + 1):
        if i == datos.numero_cuotas:
            v_cap = _d(a_decimal(capital_base) - a_decimal(capital_regular) * (datos.numero_cuotas - 1))
            v_int = _d(a_decimal(interes_nuevo) - a_decimal(interes_regular) * (datos.numero_cuotas - 1))
        else:
            v_cap = capital_regular
            v_int = interes_regular
        db.add(PrestamoCuota(
            prestamo_id=nuevo.id,
            numero_cuota=i,
            fecha_vencimiento=fecha_vencimiento_cuota(
                fecha_refi, i,
                tipo_prestamo.intervalo_pago if tipo_prestamo else None,
                tipo_prestamo.intervalo_dias if tipo_prestamo else None,
                tipo_prestamo.dias_cobro if tipo_prestamo else None,
            ),
            valor_cuota=_d(a_decimal(v_cap) + a_decimal(v_int)),
            monto_interes=v_int,
            capital=v_cap,
            interes=v_int,
            mora=0.0,
            referencia_pago=generar_referencia_unica_cuota(nuevo.id, i),
            estado="pendiente",
        ))

    # Orígenes: estado refinanciado, cuotas pendientes → refinanciada,
    # moras generadas → canceladas (la deuda vive en el nuevo préstamo).
    registros = []
    for p, m in desglose_por_origen:
        db.query(PrestamoCuota).filter(
            PrestamoCuota.prestamo_id == p.id,
            PrestamoCuota.estado.in_(ESTADOS_PENDIENTES),
        ).update({"estado": "refinanciada"}, synchronize_session=False)

        from app.models.models import Mora

        db.query(Mora).filter(
            Mora.prestamo_id == p.id,
            Mora.estado == "generada",
        ).update({"estado": "cancelada"}, synchronize_session=False)

        p.estado = "refinanciado"

        registro = PrestamosRefinanciacion(
            usuario_id=usuario_id,
            prestamo_nuevo_id=nuevo.id,
            prestamo_origen_id=p.id,
            fecha=fecha_refi,
            capital=m["capital"],
            interes_vencido=m["interes_vencido"],
            mora=m["mora"],
            motivo=datos.motivo,
        )
        db.add(registro)
        registros.append(registro)

    db.commit()
    db.refresh(nuevo)

    from app.services.auditoria import registrar_auditoria

    registrar_auditoria(
        db,
        usuario_id=usuario_id,
        tabla_afectada="prestamos_refinanciaciones",
        tipo_operacion="CREATE",
        registro_id=registros[0].id if registros else None,
        valores_nuevos={
            "prestamo_nuevo_id": nuevo.id,
            "origenes": [
                {
                    "prestamo_id": p.id,
                    "capital": m["capital"],
                    "interes_vencido": m["interes_vencido"],
                    "mora": m["mora"],
                } for p, m in desglose_por_origen
            ],
            "capital_base": capital_base,
            "interes_nuevo": interes_nuevo,
            "mora_incluida": a_float(mora_total),
            "monto_total": monto_total,
        },
        descripcion=(
            f"Refinanciación consolidada: {len(ids)} préstamo(s) → nuevo préstamo #{nuevo.id}"
        ),
        ip_address=ip_address,
    )
    return nuevo
