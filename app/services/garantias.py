"""Garantías (Etapa 5, T5.1 / NR10).

Asociación cliente↔préstamo↔garantía con valoración, descripción,
codeudor (link a cliente) y documentos (lista JSON). Ciclo de vida:
ACTIVA → LIBERADA (devolución al terminar el crédito) | EJECUTADA
(hacer efectiva). No afecta saldos; es gestión documental y de riesgo.
Todo cambio de estado queda en la auditoría.
"""
import json
from datetime import date

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.models import Cliente, Garantia, Prestamo
from app.core.context import aplicar_filtro_usuario

TIPOS_GARANTIA = ("sin_garantia", "prenda", "vehiculo", "hipoteca", "codeudor", "fiador", "otra")
ESTADOS_GARANTIA = ("activa", "liberada", "ejecutada")


def _prestamo_propio(db: Session, prestamo_id: int) -> Prestamo:
    prestamo = (
        aplicar_filtro_usuario(db.query(Prestamo), Prestamo)
        .filter(Prestamo.id == prestamo_id)
        .first()
    )
    if not prestamo:
        raise HTTPException(status_code=404, detail="Préstamo no encontrado")
    return prestamo


def crear_garantia(db: Session, datos, usuario_id: int) -> Garantia:
    if datos.tipo not in TIPOS_GARANTIA:
        raise HTTPException(status_code=422, detail=f"Tipo de garantía inválido. Opciones: {', '.join(TIPOS_GARANTIA)}")
    prestamo = _prestamo_propio(db, datos.prestamo_id)
    if datos.codeudor_cliente_id is not None:
        codeudor = (
            aplicar_filtro_usuario(db.query(Cliente), Cliente)
            .filter(Cliente.id == datos.codeudor_cliente_id)
            .first()
        )
        if not codeudor:
            raise HTTPException(status_code=404, detail="El codeudor/fiador no existe en tu portafolio")

    garantia = Garantia(
        prestamo_id=prestamo.id,
        usuario_id=prestamo.usuario_id,
        tipo=datos.tipo,
        valor=round(datos.valor or 0.0, 2),
        estado="activa",
        descripcion=datos.descripcion,
        codeudor_cliente_id=datos.codeudor_cliente_id,
        documentos=json.dumps(datos.documentos or [], ensure_ascii=False),
        fecha_registro=datos.fecha_registro or date.today(),
    )
    db.add(garantia)
    db.commit()
    db.refresh(garantia)

    from app.services.auditoria import registrar_auditoria

    registrar_auditoria(
        db,
        usuario_id=usuario_id,
        tabla_afectada="garantias",
        tipo_operacion="CREATE",
        registro_id=garantia.id,
        valores_nuevos={
            "prestamo_id": prestamo.id,
            "tipo": garantia.tipo,
            "valor": garantia.valor,
            "codeudor_cliente_id": garantia.codeudor_cliente_id,
        },
        descripcion=f"Garantía '{garantia.tipo}' (${garantia.valor:,.2f}) en préstamo #{prestamo.id}",
    )
    return garantia


def listar_por_prestamo(db: Session, prestamo_id: int) -> list[Garantia]:
    return (
        aplicar_filtro_usuario(
            db.query(Garantia).filter(Garantia.prestamo_id == prestamo_id), Garantia
        )
        .order_by(Garantia.created_at.desc())
        .all()
    )


def listar_por_cliente(db: Session, cliente_id: int) -> list[Garantia]:
    prestamo_ids = [
        fila[0]
        for fila in aplicar_filtro_usuario(db.query(Prestamo.id), Prestamo)
        .filter(Prestamo.cliente_id == cliente_id)
        .all()
    ]
    if not prestamo_ids:
        return []
    return (
        aplicar_filtro_usuario(db.query(Garantia), Garantia)
        .filter(Garantia.prestamo_id.in_(prestamo_ids))
        .order_by(Garantia.created_at.desc())
        .all()
    )


def actualizar_garantia(db: Session, garantia_id: int, datos, usuario_id: int) -> Garantia:
    garantia = _obtener(db, garantia_id)
    if garantia.estado != "activa":
        raise HTTPException(status_code=400, detail="Solo se editan garantías activas")
    for campo in ("tipo", "valor", "descripcion"):
        nuevo = getattr(datos, campo, None)
        if nuevo is not None:
            setattr(garantia, campo, round(nuevo, 2) if campo == "valor" else nuevo)
    if datos.tipo is not None and datos.tipo not in TIPOS_GARANTIA:
        raise HTTPException(status_code=422, detail=f"Tipo inválido. Opciones: {', '.join(TIPOS_GARANTIA)}")
    if datos.codeudor_cliente_id is not None:
        garantia.codeudor_cliente_id = datos.codeudor_cliente_id
    if datos.documentos is not None:
        garantia.documentos = json.dumps(datos.documentos, ensure_ascii=False)
    db.commit()
    db.refresh(garantia)

    from app.services.auditoria import registrar_auditoria

    registrar_auditoria(
        db,
        usuario_id=usuario_id,
        tabla_afectada="garantias",
        tipo_operacion="UPDATE",
        registro_id=garantia.id,
        descripcion=f"Garantía #{garantia.id} actualizada",
    )
    return garantia


def cambiar_estado_garantia(db: Session, garantia_id: int, estado: str, usuario_id: int) -> Garantia:
    if estado not in ("liberada", "ejecutada"):
        raise HTTPException(status_code=422, detail="Estado debe ser 'liberada' o 'ejecutada'")
    garantia = _obtener(db, garantia_id)
    if garantia.estado != "activa":
        raise HTTPException(
            status_code=400, detail=f"La garantía ya está en estado '{garantia.estado}'"
        )
    garantia.estado = estado
    if estado == "liberada":
        garantia.fecha_liberacion = date.today()
    db.commit()
    db.refresh(garantia)

    from app.services.auditoria import registrar_auditoria

    registrar_auditoria(
        db,
        usuario_id=usuario_id,
        tabla_afectada="garantias",
        tipo_operacion="UPDATE",
        registro_id=garantia.id,
        valores_anteriores={"estado": "activa"},
        valores_nuevos={"estado": estado},
        descripcion=f"Garantía #{garantia.id} → {estado}",
    )
    return garantia


def eliminar_garantia(db: Session, garantia_id: int, usuario_id: int) -> None:
    garantia = _obtener(db, garantia_id)
    if garantia.estado == "activa":
        raise HTTPException(
            status_code=400,
            detail="Una garantía activa no se elimina: libérala o ejecútala primero",
        )
    db.delete(garantia)
    db.commit()

    from app.services.auditoria import registrar_auditoria

    registrar_auditoria(
        db,
        usuario_id=usuario_id,
        tabla_afectada="garantias",
        tipo_operacion="DELETE",
        registro_id=garantia_id,
        descripcion=f"Garantía #{garantia_id} eliminada (estado no activo)",
    )


def _obtener(db: Session, garantia_id: int) -> Garantia:
    garantia = (
        aplicar_filtro_usuario(db.query(Garantia), Garantia)
        .filter(Garantia.id == garantia_id)
        .first()
    )
    if not garantia:
        raise HTTPException(status_code=404, detail="Garantía no encontrada")
    return garantia
