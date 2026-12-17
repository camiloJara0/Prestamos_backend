"""Webhook de WhatsApp Business API (Meta) — Fase 2.

GET  /webhook/whatsapp → verificación de Meta (hub.challenge) usando la
     variable de entorno WHATSAPP_WEBHOOK_VERIFY_TOKEN.
POST /webhook/whatsapp → eventos de Meta:
     - statuses[]: sent / delivered / read / failed → actualiza la fila de
       EnvioMensaje por `whatsapp_message_id` (avance de estado monotónico).
     - messages[]: respuestas entrantes del cliente → fila con estado
       'recibido' (trazabilidad de la conversación).

Trazabilidad completa por mensaje: fecha de envío, estado, plantilla,
destinatario, respuesta del proveedor y respuesta recibida del cliente.
Si WHATSAPP_APP_SECRET está definido se valida la firma X-Hub-Signature-256.
Hacia Meta nunca se lanza un error en el POST (siempre 200 con ok/false).
"""

import hashlib
import hmac
import json
import logging
import os

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import or_

from app.db.database import SessionLocal
from app.models.models import Cliente, EnvioMensaje, EventoWebhookWhatsApp

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhook", tags=["Webhook WhatsApp"])

# Estados de Meta → estados de EnvioMensaje (sin CHECK en la columna).
MAPA_ESTADOS = {
    "sent": "enviado",
    "delivered": "entregado",
    "read": "leido",
    "failed": "fallido",
}
# Avance monotónico de estados (evita retroceder leido→entregado).
ORDEN_ESTADOS = {"enviado": 1, "entregado": 2, "leido": 3}


@router.get("/whatsapp")
def verificar(request: Request):
    """Handshake de verificación de Meta (WhatsApp → Configuration → Webhook)."""
    params = request.query_params
    modo = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")
    esperado = (os.getenv("WHATSAPP_WEBHOOK_VERIFY_TOKEN") or "").strip()

    if (
        modo == "subscribe"
        and token
        and esperado
        and hmac.compare_digest(token.strip(), esperado)
    ):
        return Response(content=challenge or "", media_type="text/plain")
    raise HTTPException(status_code=403, detail="Verificación de webhook inválida")


@router.post("/whatsapp")
async def recibir_eventos(request: Request):
    """Recibe los eventos de Meta y actualiza la trazabilidad de envíos."""
    payload_raw = await request.body()

    firma_valida = True
    secreto = (os.getenv("WHATSAPP_APP_SECRET") or "").strip()
    if secreto:
        firma = request.headers.get("X-Hub-Signature-256", "")
        esperada = "sha256=" + hmac.new(
            secreto.encode(), payload_raw, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(firma, esperada):
            logger.warning(
                "[WEBHOOK] Firma X-Hub-Signature-256 inválida; evento rechazado"
            )
            firma_valida = False

    try:
        payload = json.loads(payload_raw or b"{}")
    except Exception:  # noqa: BLE001 - nunca lanzar hacia Meta
        _procesar(
            {"_raw": payload_raw.decode("utf-8", errors="replace")[:4000]},
            firma_valida=firma_valida,
        )
        return {"ok": firma_valida}

    _procesar(payload, firma_valida=firma_valida)
    return {"ok": firma_valida}


def _guardar_evento(
    db, tipo: str, message_id, estado, payload, firma_valida: bool = True
) -> None:
    """Guarda en la bitácora cruda lo que envió Meta (para diagnóstico)."""
    try:
        db.add(
            EventoWebhookWhatsApp(
                tipo=tipo,
                message_id=str(message_id) if message_id else None,
                estado=str(estado) if estado else None,
                firma_valida=firma_valida,
                payload=json.dumps(payload, ensure_ascii=False)[:8000],
            )
        )
        db.commit()
    except Exception:  # noqa: BLE001 - la bitácora nunca rompe el webhook
        db.rollback()
        logger.exception("[WEBHOOK] No se pudo guardar la bitácora del evento")


def _procesar(payload: dict, db=None, firma_valida: bool = True) -> None:
    """Procesa el payload; si no se inyecta `db` abre una sesión propia."""
    propia = db is None
    if propia:
        db = SessionLocal()
    try:
        if not firma_valida:
            _guardar_evento(db, "rechazado", None, None, payload, firma_valida=False)
            return
        eventos = 0
        for entry in payload.get("entry") or []:
            for change in entry.get("changes") or []:
                value = change.get("value") or {}
                for estado in value.get("statuses") or []:
                    eventos += 1
                    _guardar_evento(
                        db, "status", estado.get("id"), estado.get("status"), estado
                    )
                    _registrar_estado(db, estado)
                for mensaje in value.get("messages") or []:
                    eventos += 1
                    _guardar_evento(
                        db, "message", mensaje.get("id"), "recibido", mensaje
                    )
                    _registrar_recibido(db, mensaje)
        if eventos == 0:
            _guardar_evento(db, "otro", None, None, payload)
    except Exception:  # noqa: BLE001 - el webhook nunca rompe el servicio
        logger.exception("[WEBHOOK] Error procesando evento de WhatsApp")
    finally:
        if propia:
            db.close()


def _registrar_estado(db, evento: dict) -> None:
    """Actualiza la fila EnvioMensaje según el estado reportado por Meta."""
    message_id = evento.get("id")
    nuevo = MAPA_ESTADOS.get(str(evento.get("status") or ""))
    if not message_id or not nuevo:
        return

    fila = (
        db.query(EnvioMensaje)
        .filter(EnvioMensaje.whatsapp_message_id == message_id)
        .first()
    )
    if not fila:
        logger.warning(
            "[WEBHOOK] Estado %s para %s sin EnvioMensaje asociado",
            nuevo, message_id,
        )
        return

    if nuevo == "fallido":
        errores = evento.get("errors") or []
        fila.estado = "fallido"
        fila.error_detalle = json.dumps(errores, ensure_ascii=False)[:4000]
    else:
        actual = ORDEN_ESTADOS.get(fila.estado, 0)
        destino = ORDEN_ESTADOS.get(nuevo, 99)
        if destino > actual:
            fila.estado = nuevo

    fila.respuesta_proveedor = json.dumps(evento, ensure_ascii=False)[:2000]
    db.commit()
    logger.info(
        "[WEBHOOK] Envío %s → estado %s (msg %s)", fila.id, fila.estado, message_id
    )


def _normalizar_telefono(telefono: str) -> str:
    """Últimos 10 dígitos (número nacional colombiano) para comparar."""
    digitos = "".join(c for c in (telefono or "") if c.isdigit())
    return digitos[-10:] if len(digitos) > 10 else digitos


def _cliente_por_telefono(db, telefono: str):
    """Resuelve el cliente dueño del número.

    Devuelve (cliente, motivo). Si varios clientes comparten el número el
    mensaje queda sin dueño (usuario_id NULL, visible solo para admin).
    """
    nacional = _normalizar_telefono(telefono)
    if not nacional:
        return None, "sin telefono"
    variantes = {nacional, f"57{nacional}", f"+57{nacional}"}
    candidatos = (
        db.query(Cliente)
        .filter(
            or_(
                Cliente.telefono.in_(variantes),
                Cliente.telefono.like(f"%{nacional}"),
            )
        )
        .all()
    )
    unicos = {c.id: c for c in candidatos}
    if len(unicos) == 1:
        return next(iter(unicos.values())), None
    if len(unicos) > 1:
        return None, "ambiguo"
    return None, "desconocido"


def _registrar_recibido(db, mensaje: dict) -> None:
    """Registra la respuesta entrante del cliente (estado 'recibido').

    Vincula el mensaje al cliente/prestamista cuando el teléfono es
    inequívoco, marca el mensaje respondido (`responde_a_id`) y notifica al
    prestamista para que la vea en la app.
    """
    message_id = mensaje.get("id")
    if message_id:
        existente = (
            db.query(EnvioMensaje)
            .filter(EnvioMensaje.whatsapp_message_id == message_id)
            .first()
        )
        if existente:
            return

    tipo = str(mensaje.get("type") or "text")
    contenido = mensaje.get(tipo)
    texto = ""
    if isinstance(contenido, dict):
        texto = str(contenido.get("body") or "")

    remitente = str(mensaje.get("from") or "")
    cliente, motivo_resolucion = _cliente_por_telefono(db, remitente)
    nacional = _normalizar_telefono(remitente)

    # Hilo: mensaje citado explícitamente o el último saliente al número.
    responde_a_id = None
    respondido = (mensaje.get("context") or {}).get("id")
    if respondido:
        previo = (
            db.query(EnvioMensaje)
            .filter(EnvioMensaje.whatsapp_message_id == respondido)
            .first()
        )
        if previo:
            responde_a_id = previo.id
    if responde_a_id is None and nacional:
        query_previo = db.query(EnvioMensaje).filter(
            EnvioMensaje.canal == "whatsapp",
            EnvioMensaje.estado.in_(("enviado", "entregado", "leido")),
            EnvioMensaje.destinatario.like(f"%{nacional}"),
        )
        if cliente is not None:
            query_previo = query_previo.filter(
                EnvioMensaje.cliente_id == cliente.id
            )
        previo = query_previo.order_by(EnvioMensaje.fecha.desc()).first()
        if previo:
            responde_a_id = previo.id

    motivos = {
        "ambiguo": "Mensaje entrante ambiguo: varios clientes comparten el teléfono",
        "desconocido": "Mensaje entrante de número no registrado",
        "sin telefono": "Mensaje entrante sin teléfono",
    }
    motivo = motivos.get(
        motivo_resolucion, "Mensaje entrante vía webhook de WhatsApp"
    )

    db.add(
        EnvioMensaje(
            canal="whatsapp",
            destinatario=remitente,
            asunto="Respuesta de cliente" if cliente else "Mensaje entrante",
            cuerpo=texto,
            estado="recibido",
            motivo=motivo,
            plantilla_id=None,
            whatsapp_message_id=message_id,
            respuesta_proveedor=json.dumps(mensaje, ensure_ascii=False)[:2000],
            cliente_id=cliente.id if cliente else None,
            usuario_id=cliente.usuario_id if cliente else None,
            responde_a_id=responde_a_id,
        )
    )
    db.commit()
    logger.info(
        "[WEBHOOK] Mensaje recibido de %s (cliente %s, motivo %s)",
        remitente,
        cliente.id if cliente else "-",
        motivo_resolucion or "ok",
    )

    if cliente and cliente.usuario_id:
        try:
            from app.services.notificacion import registrar_notificacion

            registrar_notificacion(
                db,
                usuario_id=cliente.usuario_id,
                titulo="Nuevo mensaje de WhatsApp",
                mensaje=f"{cliente.nombre}: {(texto or tipo)[:200]}",
                url="/notificaciones",
                tipo="whatsapp",
            )
        except Exception:  # noqa: BLE001 - la notificación nunca rompe el webhook
            db.rollback()
            logger.exception("[WEBHOOK] No se pudo notificar la respuesta entrante")
