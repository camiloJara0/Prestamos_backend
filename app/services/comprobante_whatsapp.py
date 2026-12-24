"""Envío del comprobante de pago por WhatsApp con PDF adjunto.

Usa la plantilla interna `comprobante_pago` vinculada a una plantilla de Meta
con encabezado DOCUMENT: sube el PDF como media y envía `type=template` con el
encabezado document. Si la plantilla no está disponible y la ventana de
conversación está abierta, cae al envío directo del documento.
"""

import logging
import os
from datetime import date, datetime

from sqlalchemy.orm import Session

from app.core.context import usuario_actual_id
from app.models.models import Cliente, Pago, PlantillaMensaje, Prestamo, PrestamoCuota
from app.services import plantillas as plantillas_service

logger = logging.getLogger(__name__)


def _fecha_legible(valor) -> str:
    if valor is None:
        return ""
    if isinstance(valor, (date, datetime)):
        return valor.strftime("%d/%m/%Y")
    partes = str(valor).split("T")[0].split(" ")[0].split("-")
    if len(partes) == 3:
        return f"{partes[2]}/{partes[1]}/{partes[0]}"
    return str(valor)


def _monto(valor) -> str:
    try:
        return f"${float(valor or 0):,.0f}".replace(",", ".")
    except (TypeError, ValueError):
        return "$0"


def contexto_comprobante(
    db: Session,
    pago: Pago | None,
    cuota: PrestamoCuota | None,
    cliente: Cliente | None,
    prestamo: Prestamo | None = None,
) -> dict:
    from app.services.configuracion import obtener_nombre_empresa, obtener_telefono_empresa

    if prestamo is None and pago is not None:
        prestamo = db.query(Prestamo).filter(Prestamo.id == pago.prestamo_id).first()
    if cuota is None and pago is not None and pago.cuota_id:
        cuota = (
            db.query(PrestamoCuota).filter(PrestamoCuota.id == pago.cuota_id).first()
        )
    empresa = obtener_nombre_empresa(db)
    telefono_empresa = obtener_telefono_empresa(db)
    valor = (
        pago.valor_pagado
        if pago is not None
        else (cuota.valor_cuota if cuota is not None else 0)
    )
    monto = _monto(valor)
    fecha = _fecha_legible(
        pago.fecha_pago
        if pago is not None and pago.fecha_pago
        else (cuota.fecha_pago if cuota is not None and cuota.fecha_pago else date.today())
    )
    referencia = (
        pago.referencia_recibo
        if pago is not None
        else (cuota.referencia_pago if cuota is not None else "")
    )
    metodo = ""
    if pago is not None and getattr(pago, "tipo_pago", None) is not None:
        metodo = pago.tipo_pago.nombre or ""
    nombre_cliente = (cliente.nombre or "").strip() if cliente is not None else ""
    primer_nombre = nombre_cliente.split()[0] if nombre_cliente else "cliente"

    return {
        "nombre": primer_nombre,
        "cliente_nombre": nombre_cliente,
        "cliente_documento": cliente.cedula if cliente is not None else "",
        "cliente_telefono": cliente.telefono if cliente is not None else "",
        "cliente_direccion": cliente.direccion if cliente is not None else "",
        "prestamo_id": prestamo.id if prestamo is not None else (
            pago.prestamo_id if pago is not None else ""
        ),
        "prestamo_monto": _monto(prestamo.capital_prestado) if prestamo is not None else "",
        "prestamo_saldo": _monto(prestamo.saldo_pendiente) if prestamo is not None else "",
        "prestamo_cuotas": prestamo.numero_cuotas if prestamo is not None else "",
        "prestamo_fecha_inicio": (
            _fecha_legible(prestamo.fecha_prestamo) if prestamo is not None else ""
        ),
        "cuota_numero": cuota.numero_cuota if cuota is not None else "",
        "cuota_valor": _monto(cuota.valor_cuota) if cuota is not None else "",
        "cuota_fecha_vencimiento": (
            _fecha_legible(cuota.fecha_vencimiento) if cuota is not None else ""
        ),
        "referencia": referencia,
        "recibo_referencia": referencia,
        "monto": monto,
        "monto_pagado": monto,
        "fecha": fecha,
        "fecha_pago": fecha,
        "metodo_pago": metodo,
        "empresa_nombre": empresa,
        "empresa_telefono": telefono_empresa,
    }


def _plantilla_comprobante(db: Session, usuario_id: int | None) -> PlantillaMensaje | None:
    query = db.query(PlantillaMensaje).filter(
        PlantillaMensaje.clave == "comprobante_pago",
        PlantillaMensaje.canal == "whatsapp",
    )
    if usuario_id is not None:
        fila = query.filter(PlantillaMensaje.usuario_id == usuario_id).first()
        if fila is not None:
            return fila
        return query.filter(PlantillaMensaje.usuario_id.is_(None)).first()
    return query.first()


def _texto_plantilla(
    db: Session,
    plantilla: PlantillaMensaje | None,
    contexto: dict,
) -> tuple[str, str]:
    contexto = plantillas_service._contexto_extendido(db, contexto)
    if plantilla is not None:
        asunto = plantillas_service.renderizar(plantilla.asunto or "", contexto)
        cuerpo = plantillas_service.renderizar(plantilla.cuerpo, contexto)
        return asunto, cuerpo
    defecto = plantillas_service._defecto("comprobante_pago", "whatsapp")
    asunto = plantillas_service.renderizar(defecto.get("asunto") or "", contexto)
    cuerpo = plantillas_service.renderizar(defecto.get("cuerpo") or "", contexto)
    return asunto, cuerpo



def enviar_comprobante_pago(
    db: Session,
    pago: Pago,
    cuota: PrestamoCuota,
    cliente: Cliente,
    *,
    usuario_id: int | None = None,
    dedupe_clave: str | None = None,
    forzar: bool = False,
) -> dict:
    from app.services.comprobante import generar_pdf_comprobante

    prestamo = db.query(Prestamo).filter(Prestamo.id == pago.prestamo_id).first()
    uid = (
        (prestamo.usuario_id if prestamo is not None else None)
        or (cliente.usuario_id if cliente is not None else None)
        or usuario_id
        or usuario_actual_id.get()
    )
    plantilla = _plantilla_comprobante(db, uid)
    contexto = contexto_comprobante(db, pago, cuota, cliente, prestamo)
    _, cuerpo = _texto_plantilla(db, plantilla, contexto)
    asunto = f"Comprobante de pago {pago.referencia_recibo}"

    if plantilla is not None and not plantilla.activa:
        motivo = f"La plantilla '{plantilla.clave}' está inactiva"
        plantillas_service.registrar_envio(
            db,
            "whatsapp",
            cliente.telefono or "(sin destinatario)",
            asunto,
            cuerpo,
            "omitido",
            motivo,
            plantilla.id,
            dedupe_clave=dedupe_clave,
            usuario_id=uid,
            cliente_id=cliente.id,
        )
        return {"estado": "omitido", "motivo": motivo, "cuerpo": cuerpo}

    if dedupe_clave and not forzar:
        from app.services.eventos_mensajeria import _dedupe

        if _dedupe(db, dedupe_clave):
            return {
                "estado": "omitido",
                "motivo": "Evento ya notificado hoy",
                "cuerpo": cuerpo,
            }

    nombre_archivo = f"Comprobante_{pago.referencia_recibo}.pdf"
    try:
        pdf_bytes = generar_pdf_comprobante(db, cuota, pago).getvalue()
    except Exception:  # noqa: BLE001
        logger.exception("[COMPROBANTE] No se pudo generar el PDF del pago %s", pago.id)
        pdf_bytes = None

    if pdf_bytes is None:
        motivo = "No se pudo generar el comprobante PDF del pago."
        plantillas_service.registrar_envio(
            db,
            "whatsapp",
            cliente.telefono or "(sin destinatario)",
            asunto,
            cuerpo,
            "fallido",
            motivo,
            plantilla.id if plantilla is not None else None,
            dedupe_clave=dedupe_clave,
            usuario_id=uid,
            cliente_id=cliente.id,
            error_detalle=motivo,
        )
        return {"estado": "fallido", "motivo": motivo, "cuerpo": cuerpo}

    from app.services.plantillas_meta import enviar_plantilla

    proveedor = (os.getenv("WHATSAPP_PROVIDER") or "ninguno").lower()
    detalle_error: str | None = None
    try:
        resultado = enviar_plantilla(
            db,
            None,
            cliente_id=cliente.id,
            cuota_id=cuota.id if cuota is not None else None,
            pago_id=pago.id,
            forzar=forzar or dedupe_clave is None,
            usuario_id=uid,
            clave="comprobante_pago",
            plantilla_id=plantilla.id if plantilla is not None else None,
            contexto=contexto,
            dedupe_clave=dedupe_clave,
            destinatario=cliente.telefono,
            asunto=asunto,
            simular=proveedor == "piloto",
            documento=pdf_bytes,
            nombre_archivo=nombre_archivo,
        )
        if resultado.get("estado") in ("enviado", "omitido", "fallido"):
            return {**resultado, "cuerpo": cuerpo}
        detalle_error = resultado.get("motivo") or "No se pudo enviar el comprobante por WhatsApp."
    except Exception as exc:  # noqa: BLE001 - fallback solo dentro de ventana abierta
        detalle_error = getattr(exc, "detail", None) or str(exc)
        logger.info(
            "[COMPROBANTE] Pago %s sin envío por plantilla Meta: %s",
            pago.id,
            detalle_error,
        )

    from app.services.plantillas_meta import estado_ventana_24h

    try:
        ventana_abierta = bool(
            estado_ventana_24h(db, uid, cliente.telefono or "").get("abierta")
        )
    except Exception:  # noqa: BLE001
        ventana_abierta = False

    if ventana_abierta:
        from app.services.canales import enviar_whatsapp_directo

        resultado = enviar_whatsapp_directo(
            db,
            destinatario=cliente.telefono,
            cuerpo=cuerpo,
            documento=pdf_bytes,
            nombre_archivo=nombre_archivo,
            asunto=asunto,
            plantilla_id=plantilla.id if plantilla is not None else None,
            dedupe_clave=dedupe_clave,
            usuario_id=uid,
            cliente_id=cliente.id,
        )
        return {**resultado, "cuerpo": cuerpo}

    motivo = detalle_error or "No se pudo enviar el comprobante por la plantilla de WhatsApp."
    if "24 h" in motivo.lower() or "ventana" in motivo.lower():
        motivo = "No se pudo enviar el comprobante por la plantilla de WhatsApp."
    motivo = motivo[:255]
    plantillas_service.registrar_envio(
        db,
        "whatsapp",
        cliente.telefono or "(sin destinatario)",
        asunto,
        cuerpo,
        "fallido",
        motivo,
        plantilla.id if plantilla is not None else None,
        dedupe_clave=dedupe_clave,
        usuario_id=uid,
        cliente_id=cliente.id,
        error_detalle=motivo,
    )
    return {"estado": "fallido", "motivo": motivo, "cuerpo": cuerpo}
