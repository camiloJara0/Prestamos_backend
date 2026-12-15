import json
import uuid
from datetime import date, datetime, timezone, timedelta
from sqlalchemy.orm import Session
from fastapi import HTTPException

from app.models.models import (
    Pago, PrestamoCuota, Prestamo, MovimientoCapital, TipoPago, Capital, Cliente,
    HistorialPoliticaPago, PagoAplicacion,
)
from app.schemas.pago import PagoCreate, PagoDevolucionCreate, PagoOut
from app.core.context import aplicar_filtro_usuario, usuario_actual_id
from app.services.estados_cuota import ESTADOS_PAGADOS, es_saldada
from app.utils.pagination import paginate


def _generar_referencia_recibo() -> str:
    fecha_str = datetime.now(timezone.utc).strftime("%Y%m%d")
    unique_suffix = uuid.uuid4().hex[:6].upper()
    return f"REC-{fecha_str}-{unique_suffix}"


def _validar_pago(db: Session, pago: PagoCreate):
    # Bloqueo pesimista: evita que dos pagos simultáneos sobre la misma
    # cuota/préstamo lean el mismo total_abonado (doble estado 'pagado').
    cuota = db.query(PrestamoCuota).filter(PrestamoCuota.id == pago.cuota_id).with_for_update().first()
    if not cuota:
        raise HTTPException(status_code=404, detail="Cuota no encontrada")
    if es_saldada(cuota.estado):
        raise HTTPException(status_code=400, detail="La cuota ya ha sido completamente pagada")

    prestamo = (
        aplicar_filtro_usuario(db.query(Prestamo), Prestamo)
        .with_for_update()
        .filter(Prestamo.id == pago.prestamo_id)
        .first()
    )
    if not prestamo:
        raise HTTPException(status_code=404, detail="Préstamo no encontrado")
    if cuota.prestamo_id != prestamo.id:
        raise HTTPException(status_code=400, detail="La cuota no pertenece al préstamo indicado")

    if pago.cliente_id != prestamo.cliente_id:
        raise HTTPException(status_code=400, detail="El cliente del pago no coincide con el préstamo")

    if not db.query(TipoPago).filter(TipoPago.id == pago.tipo_pago_id).first():
        raise HTTPException(status_code=404, detail="Tipo de pago no encontrado")

    if pago.valor_pagado < 0 or pago.capital_pagado < 0 or pago.interes_pagado < 0 or pago.mora_pagada < 0:
        raise HTTPException(status_code=400, detail="Los montos del pago no pueden ser negativos")

    desglose = round(pago.capital_pagado + pago.interes_pagado + pago.mora_pagada, 2)
    if abs(desglose - round(pago.valor_pagado, 2)) > 0.01:
        raise HTTPException(
            status_code=400,
            detail="El desglose (capital + interés + mora) no coincide con el valor pagado"
        )

    return cuota, prestamo


def _abonos_cuota(db: Session, cuota_id: int) -> dict:
    """Suma de pagos no devueltos aplicados a una cuota (capital/interés/mora).

    Fuente: pivote `pagos_aplicaciones` (Etapa 3) — cubre pagos multi-cuota
    (FIFO/abonos) cuyo desglose por cuota NO coincide con el Pago global.
    Fallback al Pago directo si la aplicación aún no existe (retrofill).
    """
    apps = (
        db.query(PagoAplicacion)
        .join(Pago, Pago.id == PagoAplicacion.pago_id)
        .filter(PagoAplicacion.cuota_id == cuota_id, Pago.estado_pago != "devuelto")
        .all()
    )
    if apps:
        return {
            "capital": round(sum(a.capital or 0.0 for a in apps), 2),
            "interes": round(sum(a.interes or 0.0 for a in apps), 2),
            "mora": round(sum(a.mora or 0.0 for a in apps), 2),
            "total": round(sum(a.valor or 0.0 for a in apps), 2),
            "cantidad": len({a.pago_id for a in apps}),
        }
    pagos = (
        db.query(Pago)
        .filter(Pago.cuota_id == cuota_id, Pago.estado_pago != "devuelto")
        .all()
    )
    return {
        "capital": round(sum(p.capital_pagado or 0.0 for p in pagos), 2),
        "interes": round(sum(p.interes_pagado or 0.0 for p in pagos), 2),
        "mora": round(sum(p.mora_pagada or 0.0 for p in pagos), 2),
        "total": round(sum(p.valor_pagado or 0.0 for p in pagos), 2),
        "cantidad": len(pagos),
    }


def resumen_deuda_cuota(db: Session, cuota: PrestamoCuota) -> dict:
    """Deuda vigente de una cuota al día de hoy (en tiempo real, sin persistir).

    Devuelve lo que el formulario de pago debe mostrar: capital pendiente,
    interés corriente pendiente, mora acumulada según la configuración del
    usuario y el total a pagar.
    """
    from app.services.mora import mora_vigente_cuota, parametros_mora
    from app.services.politica_pago import resolver_politica_prestamo

    abonos = _abonos_cuota(db, cuota.id)
    vigente = mora_vigente_cuota(db, cuota)
    mora_acumulada = round(vigente["valor"], 2)

    if es_saldada(cuota.estado):
        # Cuota saldada (pagada o con capital trasladado por política de pago):
        # no queda nada exigible en ESTA cuota aunque su capital histórico
        # figure en la columna (el residuo vive en otra cuota).
        capital_pendiente = 0.0
        interes_pendiente = 0.0
        mora_pendiente = 0.0
        total_a_pagar = 0.0
    else:
        capital_pendiente = max(0.0, round((cuota.capital or 0.0) - abonos["capital"], 2))
        interes_pendiente = max(0.0, round((cuota.interes or 0.0) - abonos["interes"], 2))
        mora_pendiente = max(0.0, round(mora_acumulada - abonos["mora"], 2))
        total_a_pagar = round(capital_pendiente + interes_pendiente + mora_pendiente, 2)

    return {
        "cuota_id": cuota.id,
        "prestamo_id": cuota.prestamo_id,
        "numero_cuota": cuota.numero_cuota,
        "estado": cuota.estado,
        "fecha_vencimiento": cuota.fecha_vencimiento,
        "valor_cuota": cuota.valor_cuota,
        "capital": cuota.capital,
        "interes": cuota.interes,
        "capital_pendiente": capital_pendiente,
        "interes_pendiente": interes_pendiente,
        "mora_acumulada": mora_acumulada,
        "mora_pendiente": mora_pendiente,
        "mora_diaria": vigente["valor_diario"],
        "dias_atraso": vigente["dias_atraso"],
        "dias_mora": vigente["dias_mora"],
        "dias_gracia": vigente["dias_gracia"],
        "en_gracia": vigente["en_gracia"],
        "total_a_pagar": total_a_pagar,
        "abonado": abonos,
        "parametros_mora": parametros_mora(db),
        "politica": resolver_politica_prestamo(db, cuota.prestamo) if cuota.prestamo is not None else None,
        "calculado_en": date.today().isoformat(),
    }


def resumen_deuda_prestamo(db: Session, prestamo) -> dict:
    """Deuda vigente agregada de un préstamo (todas sus cuotas sin pagar)."""
    from app.services.mora import mora_vigente_prestamo

    cuotas = (
        db.query(PrestamoCuota)
        .filter(
            PrestamoCuota.prestamo_id == prestamo.id,
            PrestamoCuota.estado.notin_(ESTADOS_PAGADOS),
        )
        .all()
    )

    mora = mora_vigente_prestamo(db, cuotas)
    hoy = date.today()
    vencidas = [c for c in cuotas if c.fecha_vencimiento and c.fecha_vencimiento < hoy]
    abonado_total = 0.0
    mora_pagada = 0.0
    for c in cuotas:
        a = _abonos_cuota(db, c.id)
        abonado_total += a["total"]
        mora_pagada += a["mora"]

    return {
        "prestamo_id": prestamo.id,
        "mora_vigente": mora["total"],
        "mora_pagada": round(mora_pagada, 2),
        "mora_pendiente": round(max(0.0, mora["total"] - mora_pagada), 2),
        "abonado": round(abonado_total, 2),
        "cuotas_con_mora": mora["cuotas_con_mora"],
        "cuotas_vencidas": len(vencidas),
        "parametros_mora": mora["parametros"],
        "hoy": mora["hoy"],
    }


def calcular_exceso(valor_pagado: float, total_a_pagar: float) -> float:
    """Exceso de un pago sobre la deuda exigible de la cuota (0 si no excede).

    Función pura (testeable): tolerancia de 1 centavo.
    """
    from app.utils.dinero import a_float, exceso

    return a_float(exceso(valor_pagado, total_a_pagar))


def reparto_fifo(totales: list[float], valor: float) -> list[float]:
    """Reparto secuencial FIFO puro (T3.2): la cuota más antigua primero.

    Cada cuota recibe hasta su total exigible; el resto pasa a la siguiente.
    Función pura (testeable). La lista devuelta tiene la misma longitud que
    `totales` y su suma es ≤ valor.
    """
    from app.utils.dinero import a_decimal, a_float

    resto = a_decimal(valor)
    salida = []
    for t in totales:
        if resto <= a_decimal(0):
            salida.append(0.0)
            continue
        monto = a_decimal(t)
        tomar = monto if monto < resto else resto
        salida.append(a_float(tomar))
        resto = resto - tomar
    return salida


def _registrar_pago_fifo(
    db: Session,
    cuota_principal: PrestamoCuota,
    prestamo: Prestamo,
    pago: PagoCreate,
    politica: dict,
    usuario_id: int,
    ip_address: str | None = None,
):
    """Pago que derrama sobre varias cuotas (T3.2, politica.multi_cuota=fifo).

    El exceso de la cuota principal se aplica a las cuotas pendientes
    siguientes en orden (FIFO), con desglose propio por cuota según la
    prioridad configurada. Rechaza (400) si excede la deuda TOTAL del
    préstamo. Pivote `pagos_aplicaciones` con una fila por cuota.
    """
    from app.services.estados_cuota import ESTADOS_PENDIENTES
    from app.services.politica_pago import asignar_desglose
    from app.utils.dinero import a_decimal, a_float

    pendientes = (
        db.query(PrestamoCuota)
        .filter(
            PrestamoCuota.prestamo_id == prestamo.id,
            PrestamoCuota.estado.in_(ESTADOS_PENDIENTES),
        )
        .order_by(PrestamoCuota.numero_cuota.asc())
        .all()
    )
    pendientes = [cuota_principal] + [c for c in pendientes if c.id != cuota_principal.id]

    resumenes = {c.id: resumen_deuda_cuota(db, c) for c in pendientes}
    totales = [resumenes[c.id]["total_a_pagar"] for c in pendientes]
    montos = reparto_fifo(totales, pago.valor_pagado)

    # Sobrante sobre la deuda TOTAL del préstamo: rechazar (Etapa 1).
    sobrante = calcular_exceso(pago.valor_pagado, round(sum(totales), 2))
    if sobrante > 0.01:
        raise HTTPException(
            status_code=400,
            detail=(
                "El pago excede la deuda total del préstamo "
                f"(${sum(totales):,.2f}). Sobrante: ${sobrante:,.2f}."
            ),
        )

    aplicaciones = []
    desglose_total = {"capital_pagado": 0.0, "interes_pagado": 0.0, "mora_pagada": 0.0}
    for c, valor_aplicado in zip(pendientes, montos):
        if valor_aplicado <= 0.01:
            continue
        desglose = asignar_desglose(resumenes[c.id], valor_aplicado, politica)
        aplicaciones.append((c, valor_aplicado, desglose))
        for k in desglose_total:
            desglose_total[k] = round(desglose_total[k] + desglose[k], 2)
        abonos_c = _abonos_cuota(db, c.id)
        nuevo_total = round((abonos_c["total"] or 0.0) + valor_aplicado, 2)
        c.estado = "pagado" if nuevo_total >= (c.valor_cuota or 0.0) - 0.01 else "parcial"

    fecha_pago_val = pago.fecha_pago or datetime.now(timezone.utc)
    referencia_recibo = _generar_referencia_recibo()
    dueño = prestamo.usuario_id if prestamo.usuario_id is not None else usuario_actual_id.get()

    db_pago = Pago(
        prestamo_id=pago.prestamo_id,
        cliente_id=pago.cliente_id,
        cuota_id=pago.cuota_id,
        tipo_pago_id=pago.tipo_pago_id,
        fecha_pago=fecha_pago_val,
        valor_pagado=pago.valor_pagado,
        capital_pagado=desglose_total["capital_pagado"],
        interes_pagado=desglose_total["interes_pagado"],
        mora_pagada=desglose_total["mora_pagada"],
        observaciones=pago.observaciones,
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

    capital_obj = db.query(Capital).filter(Capital.usuario_id == dueño).first()
    if capital_obj:
        capital_obj.monto_total += desglose_total["capital_pagado"]

    db.add(MovimientoCapital(
        prestamo_id=pago.prestamo_id,
        tipo_movimiento="pago_recibido",
        descripcion=(
            f"Pago multi-cuota (Recibo: {referencia_recibo}) - "
            f"Préstamo #{prestamo.id} ({len(aplicaciones)} cuota(s))"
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
            "cuota_id": db_pago.cuota_id,
            "referencia_recibo": db_pago.referencia_recibo,
            "monto_pagado": db_pago.valor_pagado,
            "capital_pagado": db_pago.capital_pagado,
            "interes_pagado": db_pago.interes_pagado,
            "mora_pagada": db_pago.mora_pagada,
            "cuotas_afectadas": [
                {"cuota_id": c.id, "numero": c.numero_cuota, "valor": v}
                for c, v, _ in aplicaciones
            ],
            "fecha_pago": str(db_pago.fecha_pago),
        },
        descripcion=(
            f"Pago multi-cuota desde cuota #{cuota_principal.numero_cuota} "
            f"({len(aplicaciones)} cuotas, Recibo: {referencia_recibo})"
        ),
        ip_address=ip_address,
    )
    return db_pago


def registrar_pago(db: Session, pago: PagoCreate, usuario_id: int, ip_address: str | None = None):
    cuota, prestamo = _validar_pago(db, pago)

    from app.services import politica_pago as pp

    # Política efectiva del préstamo (snapshot al desembolso → configuración).
    politica = pp.resolver_politica_prestamo(db, prestamo)

    # Deuda previa a ESTE pago (db_pago aún no está en la sesión). Se calcula
    # una sola vez: alimenta el tope de pago, la detección de solo-interés y
    # el recálculo por prioridad.
    resumen = resumen_deuda_cuota(db, cuota)

    # Opt-in: el servidor recalcula el desglose según la prioridad configurada
    # (los flujos con desglose propio —importación, pasarela, conciliación—
    # no envían la bandera y conservan su reparto).
    if getattr(pago, "aplicar_prioridad", False):
        sugerido = pp.asignar_desglose(resumen, pago.valor_pagado, politica)
        pago.capital_pagado = sugerido["capital_pagado"]
        pago.interes_pagado = sugerido["interes_pagado"]
        pago.mora_pagada = sugerido["mora_pagada"]

    # Tope de pago (Etapa 1): un pago no puede exceder la deuda exigible.
    # El frontend ya lo evita con topePago(); el backend lo garantiza.
    exceso = calcular_exceso(pago.valor_pagado, resumen["total_a_pagar"])
    if exceso > 0.01:
        # T3.2: con multi_cuota=fifo el exceso derrama a las cuotas siguientes.
        if politica.get("multi_cuota", "manual") == "fifo":
            return _registrar_pago_fifo(
                db, cuota, prestamo, pago, politica, usuario_id, ip_address
            )
        if politica.get("sobrante", "rechazar") == "rechazar":
            raise HTTPException(
                status_code=400,
                detail=(
                    "El pago excede la deuda pendiente de la cuota "
                    f"(${resumen['total_a_pagar']:,.2f}). Sobrante: ${exceso:,.2f}."
                ),
            )

    fecha_pago_val = pago.fecha_pago or datetime.now(timezone.utc)
    referencia_recibo = _generar_referencia_recibo()

    # El pago pertenece al dueño del préstamo (aislamiento multiusuario).
    dueño = prestamo.usuario_id if prestamo.usuario_id is not None else usuario_actual_id.get()

    db_pago = Pago(
        prestamo_id=pago.prestamo_id,
        cliente_id=pago.cliente_id,
        cuota_id=pago.cuota_id,
        tipo_pago_id=pago.tipo_pago_id,
        fecha_pago=fecha_pago_val,
        valor_pagado=pago.valor_pagado,
        capital_pagado=pago.capital_pagado,
        interes_pagado=pago.interes_pagado,
        mora_pagada=pago.mora_pagada,
        observaciones=pago.observaciones,
        referencia_recibo=referencia_recibo,
        estado_pago="confirmado",
        usuario_id=dueño
    )

    # Estado de cuota: SOLO pagos no devueltos ANTERIORES. El pago actual se
    # suma aparte: si se agrega a la sesión antes de esta consulta, el
    # autoflush lo incluiría en `pagos_anteriores` y duplicaría el conteo
    # (cuota marcada 'pagado' con abonos insuficientes).
    pagos_anteriores = (
        db.query(Pago)
        .filter(Pago.cuota_id == cuota.id, Pago.estado_pago != "devuelto")
        .all()
    )
    total_abonado = sum(p.valor_pagado for p in pagos_anteriores) + pago.valor_pagado

    if total_abonado >= cuota.valor_cuota - 0.01:
        cuota.estado = "pagado"
    else:
        cuota.estado = "parcial"

    # Detección de pago solo-interés contra la deuda previa ya calculada y
    # aplicación del comportamiento configurado (6 opciones).
    detalle_politica = None
    if pp.es_pago_solo_interes(pago, resumen):
        detalle_politica = pp.aplicar_politica(
            db, prestamo, cuota, pago, politica, resumen.get("abonado") or {}
        )

    saldo_antes = prestamo.saldo_pendiente
    db.add(db_pago)
    db.flush()  # obtiene db_pago.id sin salir de la transacción

    # Pivote (T3.2): todo pago deja su desglose por cuota en pagos_aplicaciones.
    db.add(PagoAplicacion(
        pago_id=db_pago.id,
        cuota_id=cuota.id,
        valor=pago.valor_pagado,
        capital=pago.capital_pagado,
        interes=pago.interes_pagado,
        mora=pago.mora_pagada,
    ))

    # Actualizar saldo del préstamo (capital + interés; protección para no bajar de 0).
    # Cálculo en Decimal (T1.3): elimina el ruido de centavos de IEEE754.
    from app.utils.dinero import a_decimal, a_float

    nuevo_saldo_d = a_decimal(prestamo.saldo_pendiente) - (
        a_decimal(pago.capital_pagado) + a_decimal(pago.interes_pagado)
    )
    if nuevo_saldo_d < a_decimal(0):
        nuevo_saldo_d = a_decimal(0)
    prestamo.saldo_pendiente = a_float(nuevo_saldo_d)
    # Ledger: cada pago deja rastro del saldo resultante (trazabilidad de saldos).
    db_pago.saldo_despues = prestamo.saldo_pendiente
    if prestamo.saldo_pendiente <= 0:
        prestamo.estado = "pagado"

    # Actualizar capital del dueño del préstamo (nunca una fila ajena).
    capital_obj = (
        db.query(Capital)
        .filter(Capital.usuario_id == dueño)
        .first()
    )
    if capital_obj:
        capital_obj.monto_total += pago.capital_pagado

    movimiento = MovimientoCapital(
        prestamo_id=pago.prestamo_id,
        tipo_movimiento="pago_recibido",
        descripcion=f"Pago cuota #{cuota.numero_cuota} (Recibo: {referencia_recibo}) - Préstamo #{prestamo.id}",
        valor=pago.capital_pagado,
        fecha=fecha_pago_val,
        usuario_id=dueño
    )
    db.add(movimiento)

    # Auditoría de la política aplicada (fecha, usuario, regla, saldos,
    # cuotas afectadas/generadas y snapshot para reversión).
    if detalle_politica is not None:
        db.add(HistorialPoliticaPago(
            pago_id=db_pago.id,
            prestamo_id=prestamo.id,
            cuota_id=cuota.id,
            usuario_id=usuario_id,
            comportamiento=politica.get("comportamiento"),
            politica=json.dumps(politica, ensure_ascii=False),
            prioridad=politica.get("prioridad"),
            saldo_antes=round(saldo_antes, 2),
            saldo_despues=round(prestamo.saldo_pendiente, 2),
            cuotas_afectadas=json.dumps(detalle_politica.get("cuotas_afectadas"), ensure_ascii=False),
            cuotas_generadas=json.dumps(detalle_politica.get("cuotas_generadas"), ensure_ascii=False),
            detalle=json.dumps(detalle_politica, ensure_ascii=False),
            fecha=datetime.now(timezone.utc),
        ))

    db.commit()
    db.refresh(db_pago)

    from app.services.auditoria import registrar_auditoria
    valores_auditoria = {
        "cuota_id": db_pago.cuota_id,
        "referencia_recibo": db_pago.referencia_recibo,
        "monto_pagado": db_pago.valor_pagado,
        "capital_pagado": db_pago.capital_pagado,
        "interes_pagado": db_pago.interes_pagado,
        "mora_pagada": db_pago.mora_pagada,
        "fecha_pago": str(db_pago.fecha_pago)
    }
    if detalle_politica is not None:
        valores_auditoria["politica_pago"] = {
            "comportamiento": politica.get("comportamiento"),
            "prioridad": politica.get("prioridad"),
            "saldo_antes": round(saldo_antes, 2),
            "saldo_despues": round(prestamo.saldo_pendiente, 2),
            "cuotas_afectadas": detalle_politica.get("cuotas_afectadas"),
            "cuotas_generadas": detalle_politica.get("cuotas_generadas"),
        }
    registrar_auditoria(
        db,
        usuario_id=usuario_id,
        tabla_afectada="pagos",
        tipo_operacion="CREATE",
        registro_id=db_pago.id,
        valores_nuevos=valores_auditoria,
        descripcion=f"Pago registrado para cuota #{cuota.numero_cuota} con Recibo: {referencia_recibo}",
        ip_address=ip_address,
    )

    try:
        from app.services.eventos_mensajeria import notificar_pago_confirmado
        cliente = db.query(Cliente).filter(Cliente.id == db_pago.cliente_id).first()
        notificar_pago_confirmado(db, db_pago, cuota, cliente)
    except Exception:  # noqa: BLE001 - la mensajería no revierte el pago
        pass

    return db_pago


def devolver_pago(db: Session, pago_id: int, datos_devolucion: PagoDevolucionCreate, usuario_id: int, ip_address: str | None = None):
    # IDOR: solo se puede devolver un pago propio (admin ve todos).
    db_pago = aplicar_filtro_usuario(db.query(Pago), Pago).filter(Pago.id == pago_id).first()
    if not db_pago:
        raise HTTPException(status_code=404, detail="Pago no encontrado")

    if db_pago.estado_pago == "devuelto":
        raise HTTPException(status_code=400, detail="Este pago ya fue devuelto previamente")

    # 0. Revertir la política de pago de intereses (si el pago transformó el
    # cronograma: traslado, reamortización, cuota generada o prórroga).
    historial_politica = (
        db.query(HistorialPoliticaPago)
        .filter(HistorialPoliticaPago.pago_id == db_pago.id)
        .first()
    )
    if historial_politica is not None:
        from app.services.politica_pago import revertir_politica

        revertir_politica(db, historial_politica)
        db.delete(historial_politica)

    # Manejo seguro de conversión de date a datetime para evitar AttributeError con tzinfo
    fecha_pago_raw = db_pago.fecha_pago
    if isinstance(fecha_pago_raw, date) and not isinstance(fecha_pago_raw, datetime):
        fecha_pago_aware = datetime.combine(fecha_pago_raw, datetime.min.time())
    else:
        fecha_pago_aware = fecha_pago_raw

    # Asegurar timezone UTC / Aware para la comparación
    if fecha_pago_aware.tzinfo is None:
        fecha_pago_aware = fecha_pago_aware.replace(tzinfo=timezone.utc)

    # Restricción de 30 días
    ahora = datetime.now(timezone.utc)
    if (ahora - fecha_pago_aware) > timedelta(days=30):
        raise HTTPException(
            status_code=400, 
            detail="No se puede devolver un pago realizado hace más de 30 días"
        )

    # 1. Reversión en Préstamo
    prestamo = aplicar_filtro_usuario(db.query(Prestamo), Prestamo).filter(Prestamo.id == db_pago.prestamo_id).first()
    if prestamo:
        # Control para evitar inflar el saldo más allá del monto total original
        monto_a_reversar = db_pago.capital_pagado + db_pago.interes_pagado
        nuevo_saldo = round(prestamo.saldo_pendiente + monto_a_reversar, 2)
        prestamo.saldo_pendiente = min(nuevo_saldo, round(prestamo.monto_total, 2))

        if prestamo.estado == "pagado" and prestamo.saldo_pendiente > 0:
            prestamo.estado = "activo"

    # 2. Reversión en Cuota
    cuota = db.query(PrestamoCuota).filter(PrestamoCuota.id == db_pago.cuota_id).first()
    if cuota:
        pagos_restantes = (
            db.query(Pago)
            .filter(
                Pago.cuota_id == cuota.id, 
                Pago.id != db_pago.id, 
                Pago.estado_pago != "devuelto"
            )
            .all()
        )
        total_abonado_restante = sum(p.valor_pagado for p in pagos_restantes)

        if total_abonado_restante <= 0:
            # Una cuota revertida sin abonos vuelve a su estado real de vencimiento
            cuota.estado = "vencido" if cuota.fecha_vencimiento < date.today() else "pendiente"
        else:
            cuota.estado = "parcial"

    # 3. Ajuste de Capital del dueño del préstamo (misma convención que el
    # registro: solo la porción de capital).
    dueño = prestamo.usuario_id if prestamo is not None else usuario_actual_id.get()
    capital_obj = (
        db.query(Capital)
        .filter(Capital.usuario_id == dueño)
        .first()
    )
    if capital_obj:
        capital_obj.monto_total = round(capital_obj.monto_total - db_pago.capital_pagado, 2)

    movimiento = MovimientoCapital(
        prestamo_id=db_pago.prestamo_id,
        tipo_movimiento="devolucion_pago",
        descripcion=f"Devolución de pago Recibo: {db_pago.referencia_recibo} - Motivo: {datos_devolucion.motivo_devolucion}",
        valor=-db_pago.capital_pagado,
        fecha=ahora,
        usuario_id=dueño
    )
    db.add(movimiento)

    # 4. Actualizar Estado del Pago
    db_pago.estado_pago = "devuelto"
    db_pago.fecha_devolucion = ahora
    db_pago.motivo_devolucion = datos_devolucion.motivo_devolucion

    db.commit()
    db.refresh(db_pago)

    # 5. Auditoría
    from app.services.auditoria import registrar_auditoria
    registrar_auditoria(
        db,
        usuario_id=usuario_id,
        tabla_afectada="pagos",
        tipo_operacion="UPDATE",
        registro_id=db_pago.id,
        valores_nuevos={
            "estado_pago": "devuelto",
            "fecha_devolucion": str(db_pago.fecha_devolucion),
            "motivo_devolucion": db_pago.motivo_devolucion
        },
        descripcion=f"Devolución de pago Recibo {db_pago.referencia_recibo}. Motivo: {datos_devolucion.motivo_devolucion}",
        ip_address=ip_address,
    )

    return db_pago


def get_pagos(
    db: Session,
    page: int = 1,
    limit: int = 10,
    cliente_id: int | None = None,
    tipo_pago_id: int | None = None,
    fecha_desde: date | None = None,
    fecha_hasta: date | None = None,
):
    """Historial global de pagos con filtros por cliente, fecha y tipo (RF-041)."""
    from sqlalchemy import func

    query = aplicar_filtro_usuario(db.query(Pago), Pago)
    if cliente_id is not None:
        query = query.filter(Pago.cliente_id == cliente_id)
    if tipo_pago_id is not None:
        query = query.filter(Pago.tipo_pago_id == tipo_pago_id)
    if fecha_desde is not None:
        query = query.filter(func.date(Pago.fecha_pago) >= fecha_desde)
    if fecha_hasta is not None:
        query = query.filter(func.date(Pago.fecha_pago) <= fecha_hasta)
    query = query.order_by(Pago.fecha_pago.desc(), Pago.id.desc())

    resultado = paginate(query, page=page, limit=limit)

    pagos = resultado["items"]
    if pagos:
        cliente_ids = {p.cliente_id for p in pagos}
        tipo_ids = {p.tipo_pago_id for p in pagos}
        nombres_cliente = dict(
            db.query(Cliente.id, Cliente.nombre).filter(Cliente.id.in_(cliente_ids)).all()
        )
        nombres_tipo = dict(
            db.query(TipoPago.id, TipoPago.nombre).filter(TipoPago.id.in_(tipo_ids)).all()
        )
        resultado["items"] = [
            {
                **PagoOut.model_validate(p).model_dump(),
                "cliente_nombre": nombres_cliente.get(p.cliente_id),
                "tipo_pago_nombre": nombres_tipo.get(p.tipo_pago_id),
            }
            for p in pagos
        ]

    return resultado