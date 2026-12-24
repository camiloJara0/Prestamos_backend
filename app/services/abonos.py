"""Abonos extraordinarios / pagos anticipados (Etapa 3, T3.3).

Política del dominio 'abonos' (clave `politica_abonos`, congela en el
snapshot del préstamo):

    {"permitir": false, "minimo": 0, "maximo": 0, "efecto": "reducir_plazo"}

Efecto `reducir_plazo` (único implementado): el abono paga por COMPLETO
las cuotas pendientes DESDE LA ÚLTIMA hacia atrás (plazo se acorta sin
tocar las cuotas intermedias). Cada cuota absorbe su desglose real
(mora/interés/capital) según la prioridad del dominio 'pagos'. Un abono
NO dispara la política de pago parcial (es amortización, no un pago de
cuota regular). Pivote `pagos_aplicaciones` con una fila por cuota y
ledger `saldo_despues` en el Pago resultante.
"""
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.models import Pago, PagoAplicacion, Prestamo, PrestamoCuota, TipoPago
from app.core.context import aplicar_filtro_usuario, usuario_actual_id
from app.utils.dinero import a_decimal, a_float


def _cuota_resumen(db: Session, cuota: PrestamoCuota) -> dict:
    from app.services.pago import resumen_deuda_cuota

    return resumen_deuda_cuota(db, cuota)


def _planificar_abono(db: Session, prestamo: Prestamo, valor) -> dict:
    from app.services import politicas as politicas_svc
    from app.services.politica_pago import asignar_desglose
    from app.services.estados_cuota import ESTADOS_PENDIENTES
    from app.services.pago import (
        _abonos_cuota,
        calcular_exceso,
        reparto_fifo,
    )

    politica_abonos = politicas_svc.resolver_prestamo(db, prestamo, "abonos")
    if not politica_abonos.get("permitir"):
        raise HTTPException(
            status_code=400,
            detail="Los abonos extraordinarios no están habilitados para este préstamo.",
        )

    monto = round(float(valor or 0.0), 2)
    if monto <= 0:
        raise HTTPException(status_code=400, detail="El valor del abono debe ser mayor a 0")
    minimo = politica_abonos.get("minimo") or 0.0
    maximo = politica_abonos.get("maximo") or 0.0
    if minimo and monto < minimo:
        raise HTTPException(status_code=400, detail=f"El abono mínimo permitido es ${minimo:,.2f}")
    if maximo and monto > maximo:
        raise HTTPException(status_code=400, detail=f"El abono máximo permitido es ${maximo:,.2f}")

    politica_pagos = politicas_svc.resolver_prestamo(db, prestamo, "pagos")

    pendientes = (
        db.query(PrestamoCuota)
        .filter(
            PrestamoCuota.prestamo_id == prestamo.id,
            PrestamoCuota.estado.in_(ESTADOS_PENDIENTES),
        )
        .order_by(PrestamoCuota.numero_cuota.desc())
        .all()
    )
    if not pendientes:
        raise HTTPException(status_code=400, detail="El préstamo no tiene cuotas pendientes")

    resumenes = {c.id: _cuota_resumen(db, c) for c in pendientes}
    totales = [resumenes[c.id]["total_a_pagar"] for c in pendientes]
    montos_desc = reparto_fifo(totales, monto)
    montos = list(reversed(montos_desc))
    cuotas_asc = list(reversed(pendientes))
    sobrante = calcular_exceso(monto, round(sum(totales), 2))
    if sobrante > 0.01:
        raise HTTPException(
            status_code=400,
            detail=(
                "El abono excede la deuda total del préstamo "
                f"(${sum(totales):,.2f}). Sobrante: ${sobrante:,.2f}."
            ),
        )

    aplicaciones = []
    estados: dict[int, str] = {}
    desglose_total = {"capital_pagado": 0.0, "interes_pagado": 0.0, "mora_pagada": 0.0}
    for c, valor_aplicado in zip(cuotas_asc, montos):
        if valor_aplicado <= 0.01:
            continue
        desglose = asignar_desglose(resumenes[c.id], valor_aplicado, politica_pagos)
        aplicaciones.append((c, valor_aplicado, desglose))
        for k in desglose_total:
            desglose_total[k] = round(desglose_total[k] + desglose[k], 2)
        abonos_c = _abonos_cuota(db, c.id)
        nuevo_total = round((abonos_c["total"] or 0.0) + valor_aplicado, 2)
        estados[c.id] = (
            "pagado" if nuevo_total >= (c.valor_cuota or 0.0) - 0.01 else "parcial"
        )
    return {
        "monto": monto,
        "resumenes": resumenes,
        "aplicaciones": aplicaciones,
        "estados": estados,
        "desglose_total": desglose_total,
        "total_deuda": round(sum(totales), 2),
    }


def simular_abono(db: Session, abono, usuario_id: int | None = None) -> dict:
    prestamo = (
        aplicar_filtro_usuario(db.query(Prestamo), Prestamo)
        .filter(Prestamo.id == abono.prestamo_id)
        .first()
    )
    if not prestamo:
        raise HTTPException(status_code=404, detail="Préstamo no encontrado")
    if prestamo.estado != "activo":
        raise HTTPException(
            status_code=400,
            detail=f"No se puede abonar un préstamo en estado '{prestamo.estado}'",
        )
    plan = _planificar_abono(db, prestamo, abono.valor)
    from app.services.estados_cuota import ESTADOS_SALDADOS
    from app.services.pago import resumen_deuda_cuota

    aplicadas = {c.id: (valor, desglose) for c, valor, desglose in plan["aplicaciones"]}
    cuotas = (
        db.query(PrestamoCuota)
        .filter(PrestamoCuota.prestamo_id == prestamo.id)
        .order_by(PrestamoCuota.numero_cuota.asc())
        .all()
    )
    salida = []
    for c in cuotas:
        if c.estado in ESTADOS_SALDADOS:
            resumen = {
                "capital_pendiente": 0.0,
                "interes_pendiente": 0.0,
                "mora_pendiente": 0.0,
                "total_a_pagar": 0.0,
            }
        else:
            resumen = plan["resumenes"].get(c.id) or resumen_deuda_cuota(db, c)
        antes = round(float(resumen["total_a_pagar"]), 2)
        if c.id in aplicadas:
            valor_aplicado, desglose = aplicadas[c.id]
            despues = max(round(antes - valor_aplicado, 2), 0.0)
            estado_resultante = plan["estados"].get(c.id, c.estado)
            cap_restante = max(
                round(resumen["capital_pendiente"] - desglose["capital_pagado"], 2), 0.0
            )
            int_restante = max(
                round(resumen["interes_pendiente"] - desglose["interes_pagado"], 2), 0.0
            )
            mora_restante = max(
                round(resumen["mora_pendiente"] - desglose["mora_pagada"], 2), 0.0
            )
            aplicado = round(float(valor_aplicado), 2)
            pagos = {
                "capital_pagado": desglose["capital_pagado"],
                "interes_pagado": desglose["interes_pagado"],
                "mora_pagada": desglose["mora_pagada"],
            }
        else:
            valor_aplicado = 0.0
            despues = antes
            estado_resultante = c.estado
            cap_restante = resumen["capital_pendiente"]
            int_restante = resumen["interes_pendiente"]
            mora_restante = resumen["mora_pendiente"]
            aplicado = 0.0
            pagos = {"capital_pagado": 0.0, "interes_pagado": 0.0, "mora_pagada": 0.0}
        salida.append(
            {
                "cuota_id": c.id,
                "numero_cuota": c.numero_cuota,
                "fecha_vencimiento": c.fecha_vencimiento,
                "valor_cuota": c.valor_cuota,
                "estado": c.estado,
                "valor_pendiente_antes": antes,
                "valor_aplicado": aplicado,
                "valor_pendiente_despues": despues,
                "capital_pagado": pagos["capital_pagado"],
                "interes_pagado": pagos["interes_pagado"],
                "mora_pagada": pagos["mora_pagada"],
                "capital_restante": round(cap_restante, 2),
                "interes_restante": round(int_restante, 2),
                "mora_restante": round(mora_restante, 2),
                "estado_resultante": estado_resultante,
            }
        )
    desglose_total = plan["desglose_total"]
    saldo_antes = float(prestamo.saldo_pendiente or 0.0)
    nuevo_saldo = max(
        0.0,
        round(
            saldo_antes
            - (desglose_total["capital_pagado"] + desglose_total["interes_pagado"]),
            2,
        ),
    )
    return {
        "prestamo_id": prestamo.id,
        "valor": plan["monto"],
        "saldo_pendiente_antes": saldo_antes,
        "nuevo_saldo_pendiente": nuevo_saldo,
        "total_capital": desglose_total["capital_pagado"],
        "total_interes": desglose_total["interes_pagado"],
        "total_mora": desglose_total["mora_pagada"],
        "cuotas_amortizadas": len(plan["aplicaciones"]),
        "cuotas": salida,
    }


def registrar_abono(db: Session, abono, usuario_id: int, ip_address: str | None = None) -> Pago:
    """Registra un abono extraordinario con efecto `reducir_plazo`."""
    prestamo = (
        aplicar_filtro_usuario(db.query(Prestamo), Prestamo)
        .with_for_update()
        .filter(Prestamo.id == abono.prestamo_id)
        .first()
    )
    if not prestamo:
        raise HTTPException(status_code=404, detail="Préstamo no encontrado")
    if prestamo.estado != "activo":
        raise HTTPException(
            status_code=400, detail=f"No se puede abonar un préstamo en estado '{prestamo.estado}'"
        )
    from app.services.pago import _generar_referencia_recibo

    plan = _planificar_abono(db, prestamo, abono.valor)
    monto = plan["monto"]
    aplicaciones = plan["aplicaciones"]
    desglose_total = plan["desglose_total"]
    for c, _valor, _desglose in aplicaciones:
        c.estado = plan["estados"].get(c.id, c.estado)

    fecha_pago_val = abono.fecha_pago or datetime.now(timezone.utc)
    referencia_recibo = _generar_referencia_recibo()
    dueño = prestamo.usuario_id if prestamo.usuario_id is not None else usuario_actual_id.get()

    tipo_pago_id = abono.tipo_pago_id
    if not tipo_pago_id:
        primer_tipo = db.query(TipoPago).first()
        tipo_pago_id = primer_tipo.id if primer_tipo else None

    cuota_principal = aplicaciones[-1][0] if aplicaciones else None
    db_pago = Pago(
        prestamo_id=prestamo.id,
        cliente_id=prestamo.cliente_id,
        cuota_id=cuota_principal.id if cuota_principal else None,
        tipo_pago_id=tipo_pago_id,
        fecha_pago=fecha_pago_val,
        valor_pagado=monto,
        capital_pagado=desglose_total["capital_pagado"],
        interes_pagado=desglose_total["interes_pagado"],
        mora_pagada=desglose_total["mora_pagada"],
        observaciones=abono.observaciones or "Abono extraordinario (reducción de plazo)",
        referencia_recibo=referencia_recibo,
        estado_pago="confirmado",
        usuario_id=dueño,
    )
    saldo_antes = prestamo.saldo_pendiente
    db.add(db_pago)
    db.flush()

    for c, valor_aplicado, desglose in aplicaciones:
        db.add(PagoAplicacion(
            pago_id=db_pago.id,
            cuota_id=c.id,
            valor=valor_aplicado,
            capital=desglose["capital_pagado"],
            interes=desglose["interes_pagado"],
            mora=desglose["mora_pagada"],
        ))

    reduccion = a_decimal(desglose_total["capital_pagado"]) + a_decimal(desglose_total["interes_pagado"])
    nuevo_saldo_d = a_decimal(prestamo.saldo_pendiente) - reduccion
    if nuevo_saldo_d < a_decimal(0):
        nuevo_saldo_d = a_decimal(0)
    prestamo.saldo_pendiente = a_float(nuevo_saldo_d)
    db_pago.saldo_despues = prestamo.saldo_pendiente
    if prestamo.saldo_pendiente <= 0:
        prestamo.estado = "pagado"

    from app.models.models import Capital, MovimientoCapital

    capital_obj = db.query(Capital).filter(Capital.usuario_id == dueño).first()
    if capital_obj:
        capital_obj.monto_total += desglose_total["capital_pagado"]

    db.add(MovimientoCapital(
        prestamo_id=prestamo.id,
        tipo_movimiento="pago_recibido",
        descripcion=(
            f"Abono extraordinario (Recibo: {referencia_recibo}) - "
            f"Préstamo #{prestamo.id} ({len(aplicaciones)} cuota(s) amortizadas)"
        ),
        valor=desglose_total["capital_pagado"],
        fecha=fecha_pago_val,
        usuario_id=dueño,
    ))
    db.commit()
    db.refresh(db_pago)

    from app.services.auditoria import registrar_auditoria

    registrar_auditoria(
        db,
        usuario_id=usuario_id,
        tabla_afectada="pagos",
        tipo_operacion="CREATE",
        registro_id=db_pago.id,
        valores_nuevos={
            "tipo": "abono_extraordinario",
            "referencia_recibo": db_pago.referencia_recibo,
            "monto": monto,
            "saldo_antes": round(saldo_antes, 2),
            "saldo_despues": round(prestamo.saldo_pendiente, 2),
            "cuotas_amortizadas": [
                {"cuota_id": c.id, "numero": c.numero_cuota, "valor": v}
                for c, v, _ in aplicaciones
            ],
            "fecha_pago": str(db_pago.fecha_pago),
        },
        descripcion=(
            f"Abono extraordinario ${monto:,.2f} en préstamo #{prestamo.id} "
            f"({len(aplicaciones)} cuota(s), Recibo: {referencia_recibo})"
        ),
        ip_address=ip_address,
    )
    return db_pago
