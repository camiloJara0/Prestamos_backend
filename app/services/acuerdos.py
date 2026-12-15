"""Acuerdos/promesas de pago (Etapa 4, T4.3).

Compromiso del cliente con fecha y monto sobre un préstamo. El estado se
mantiene manualmente (pendiente → cumplido/vencido); el check automático
del cron queda diferido a Etapa 6 (automatización). Se registra en la
auditoría; no afecta saldos ni estados del préstamo.
"""
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.models import AcuerdoPago, Prestamo
from app.core.context import aplicar_filtro_usuario

ESTADOS_ACUERDO = ("pendiente", "cumplido", "vencido")


def crear_acuerdo(db: Session, prestamo_id: int, datos, usuario_id: int):
    prestamo = (
        aplicar_filtro_usuario(db.query(Prestamo), Prestamo)
        .filter(Prestamo.id == prestamo_id)
        .first()
    )
    if not prestamo:
        raise HTTPException(status_code=404, detail="Préstamo no encontrado")
    acuerdo = AcuerdoPago(
        prestamo_id=prestamo.id,
        usuario_id=prestamo.usuario_id,
        fecha_compromiso=datos.fecha_compromiso,
        monto=round(datos.monto or 0.0, 2),
        estado="pendiente",
        observaciones=datos.observaciones,
    )
    db.add(acuerdo)
    db.commit()
    db.refresh(acuerdo)

    from app.services.auditoria import registrar_auditoria

    registrar_auditoria(
        db,
        usuario_id=usuario_id,
        tabla_afectada="acuerdos_pago",
        tipo_operacion="CREATE",
        registro_id=acuerdo.id,
        valores_nuevos={
            "prestamo_id": prestamo.id,
            "fecha_compromiso": str(acuerdo.fecha_compromiso),
            "monto": acuerdo.monto,
        },
        descripcion=f"Acuerdo de pago ${acuerdo.monto:,.2f} (préstamo #{prestamo.id})",
    )
    return acuerdo


def listar_acuerdos(db: Session, prestamo_id: int) -> list[AcuerdoPago]:
    return (
        aplicar_filtro_usuario(
            db.query(AcuerdoPago).filter(AcuerdoPago.prestamo_id == prestamo_id),
            AcuerdoPago,
        )
        .order_by(AcuerdoPago.created_at.desc())
        .all()
    )


def procesar_acuerdos_vencidos(db: Session, hoy=None) -> dict:
    """Check automático de acuerdos (T6.3, cron diario).

    Para cada acuerdo PENDIENTE cuya fecha de compromiso ya pasó:
    - cumplido si los pagos del préstamo desde la creación del acuerdo
      suman >= monto;
    - vencido en caso contrario.
    Trazable y reversible manualmente (PATCH de estado). No toca saldos.
    """
    from datetime import date as _date

    hoy = hoy or _date.today()
    from app.models.models import Pago

    pendientes = (
        db.query(AcuerdoPago)
        .filter(AcuerdoPago.estado == "pendiente", AcuerdoPago.fecha_compromiso < hoy)
        .all()
    )
    cumplidos, vencidos = [], []
    for acuerdo in pendientes:
        pagado_desde = (
            db.query(Pago)
            .filter(
                Pago.prestamo_id == acuerdo.prestamo_id,
                Pago.estado_pago != "devuelto",
                Pago.created_at >= acuerdo.created_at,
            )
            .with_entities(Pago.valor_pagado)
            .all()
        )
        total = sum((valor[0] or 0.0) for valor in pagado_desde)
        if total >= (acuerdo.monto or 0.0) - 0.01:
            acuerdo.estado = "cumplido"
            cumplidos.append(acuerdo.id)
        else:
            acuerdo.estado = "vencido"
            vencidos.append(acuerdo.id)

    if cumplidos or vencidos:
        db.commit()
        from app.services.auditoria import registrar_auditoria

        for aid in cumplidos:
            registrar_auditoria(
                db,
                tabla_afectada="acuerdos_pago",
                tipo_operacion="UPDATE",
                registro_id=aid,
                valores_nuevos={"estado": "cumplido"},
                descripcion=f"Acuerdo #{aid} cumplido (check automático)",
            )
        for aid in vencidos:
            registrar_auditoria(
                db,
                tabla_afectada="acuerdos_pago",
                tipo_operacion="UPDATE",
                registro_id=aid,
                valores_nuevos={"estado": "vencido"},
                descripcion=f"Acuerdo #{aid} vencido (check automático)",
            )
    return {"cumplidos": len(cumplidos), "vencidos": len(vencidos)}


def cambiar_estado_acuerdo(db: Session, prestamo_id: int, acuerdo_id: int, estado: str):
    if estado not in ESTADOS_ACUERDO:
        raise HTTPException(status_code=422, detail=f"Estado inválido. Opciones: {', '.join(ESTADOS_ACUERDO)}")
    acuerdo = (
        aplicar_filtro_usuario(
            db.query(AcuerdoPago).filter(
                AcuerdoPago.id == acuerdo_id,
                AcuerdoPago.prestamo_id == prestamo_id,
            ),
            AcuerdoPago,
        )
        .first()
    )
    if not acuerdo:
        raise HTTPException(status_code=404, detail="Acuerdo no encontrado")
    acuerdo.estado = estado
    db.commit()
    db.refresh(acuerdo)

    from app.services.auditoria import registrar_auditoria

    registrar_auditoria(
        db,
        tabla_afectada="acuerdos_pago",
        tipo_operacion="UPDATE",
        registro_id=acuerdo.id,
        valores_nuevos={"estado": estado},
        descripcion=f"Acuerdo #{acuerdo.id} → {estado}",
    )
    return acuerdo
