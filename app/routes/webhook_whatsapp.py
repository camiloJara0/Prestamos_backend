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
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import or_

from app.db.database import SessionLocal
from app.models.models import (
    Cliente,
    CredencialesWhatsApp,
    EnvioMensaje,
    EventoWebhookWhatsApp,
)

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


def _ahora_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _fecha_meta(evento: dict) -> datetime:
    """Convierte el timestamp de Meta (Unix segundos) a UTC naive local."""
    try:
        valor = evento.get("timestamp")
        if valor is None:
            return _ahora_utc()
        ts = int(str(valor))
        if ts > 10_000_000_000:
            ts //= 1000
        if ts <= 0:
            return _ahora_utc()
        return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)
    except Exception:  # noqa: BLE001 - timestamp inválido no rompe el webhook
        return _ahora_utc()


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
    db,
    tipo: str,
    message_id,
    estado,
    payload,
    firma_valida: bool = True,
    fecha: datetime | None = None,
) -> None:
    """Guarda en la bitácora cruda lo que envió Meta (para diagnóstico)."""
    try:
        db.add(
            EventoWebhookWhatsApp(
                fecha=fecha or _ahora_utc(),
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
                phone_number_id = (value.get("metadata") or {}).get(
                    "phone_number_id"
                )
                for estado in value.get("statuses") or []:
                    eventos += 1
                    _guardar_evento(
                        db,
                        "status",
                        estado.get("id"),
                        estado.get("status"),
                        estado,
                        fecha=_fecha_meta(estado),
                    )
                    _registrar_estado(db, estado)
                for mensaje in value.get("messages") or []:
                    eventos += 1
                    _guardar_evento(
                        db,
                        "message",
                        mensaje.get("id"),
                        "recibido",
                        mensaje,
                        fecha=_fecha_meta(mensaje),
                    )
                    _registrar_recibido(
                        db, mensaje, phone_number_id=phone_number_id
                    )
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
            nuevo,
            message_id,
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


def _clientes_por_telefono(db, telefono: str) -> list[Cliente]:
    nacional = _normalizar_telefono(telefono)
    if not nacional:
        return []
    variantes = {nacional, f"57{nacional}", f"+57{nacional}"}
    sufijo = nacional[-4:]
    candidatos = (
        db.query(Cliente)
        .filter(
            or_(
                Cliente.telefono.in_(variantes),
                Cliente.telefono.like(f"%{nacional}"),
                Cliente.telefono.like(f"%{sufijo}"),
            )
        )
        .all()
    )
    return list(
        {
            c.id: c
            for c in candidatos
            if _normalizar_telefono(c.telefono or "") == nacional
        }.values()
    )


def _cliente_por_telefono(db, telefono: str):
    """Resuelve el cliente dueño del número.

    Devuelve (cliente, motivo). Si varios clientes comparten el número el
    mensaje queda sin dueño (usuario_id NULL, visible solo para admin).
    """
    nacional = _normalizar_telefono(telefono)
    if not nacional:
        return None, "sin telefono"
    unicos = _clientes_por_telefono(db, telefono)
    if len(unicos) == 1:
        return unicos[0], None
    if len(unicos) > 1:
        return None, "ambiguo"
    return None, "desconocido"


def _resolver_dueno_entrante(
    db,
    remitente: str,
    phone_number_id,
    previo_citado: EnvioMensaje | None,
) -> tuple[Cliente | None, int | None, str]:
    """Resuelve cliente y dueño del mensaje entrante de forma segura.

    Prioridad:
      1. Mensaje citado (`context.id`) → dueño/cliente de la fila previa.
      2. `metadata.phone_number_id` → dueño de las credenciales que lo usan.
      3. Cliente único por teléfono normalizado.
      4. Hilo saliente previo para desempatar entre varios clientes.
      5. Si persiste la ambigüedad entre prestamistas: dueño NULL (solo admin).
    Nunca asigna un cliente de otro prestamista por coincidencia de teléfono.
    """
    nacional = _normalizar_telefono(remitente)
    if not nacional:
        return None, None, "sin telefono"

    if previo_citado is not None:
        cliente_ctx = (
            db.query(Cliente)
            .filter(Cliente.id == previo_citado.cliente_id)
            .first()
            if previo_citado.cliente_id
            else None
        )
        if cliente_ctx is not None or previo_citado.usuario_id is not None:
            dueno = previo_citado.usuario_id
            if dueno is None and cliente_ctx is not None:
                dueno = cliente_ctx.usuario_id
            return cliente_ctx, dueno, "contexto"

    dueno_por_numero = None
    numero_meta = str(phone_number_id or "").strip()
    if numero_meta:
        credenciales = (
            db.query(CredencialesWhatsApp)
            .filter(CredencialesWhatsApp.phone_number_id == numero_meta)
            .all()
        )
        duenos = {
            c.usuario_id for c in credenciales if c.usuario_id is not None
        }
        if len(duenos) == 1:
            dueno_por_numero = next(iter(duenos))

    todos = _clientes_por_telefono(db, remitente)

    if dueno_por_numero is not None:
        candidatos = [c for c in todos if c.usuario_id == dueno_por_numero]
        if len(candidatos) == 1:
            return candidatos[0], dueno_por_numero, "phone_number_id"
        if len(candidatos) > 1:
            return None, dueno_por_numero, "ambiguo_cliente"
        return None, dueno_por_numero, "phone_number_id"

    dueno_citado = previo_citado.usuario_id if previo_citado is not None else None
    if dueno_citado is not None:
        candidatos = [c for c in todos if c.usuario_id == dueno_citado]
        if len(candidatos) == 1:
            return candidatos[0], dueno_citado, "contexto"
        return None, dueno_citado, "contexto"

    if len(todos) == 1:
        cliente = todos[0]
        return cliente, cliente.usuario_id, "cliente_unico"

    if len(todos) > 1:
        previos = (
            db.query(EnvioMensaje)
            .filter(
                EnvioMensaje.canal == "whatsapp",
                EnvioMensaje.estado.in_(("enviado", "entregado", "leido")),
                EnvioMensaje.destinatario.like(f"%{nacional}"),
                EnvioMensaje.cliente_id.isnot(None),
            )
            .order_by(EnvioMensaje.fecha.desc(), EnvioMensaje.id.desc())
            .limit(5)
            .all()
        )
        por_id = {c.id: c for c in todos}
        for previo in previos:
            cliente = por_id.get(previo.cliente_id)
            if cliente is not None:
                dueno = previo.usuario_id
                if dueno is None:
                    dueno = cliente.usuario_id
                return cliente, dueno, "hilo_previo"
        return None, None, "ambiguo"

    return None, None, "desconocido"


def _ubicar_previo_citado(db, mensaje: dict) -> EnvioMensaje | None:
    respondido = (mensaje.get("context") or {}).get("id")
    if not respondido:
        return None
    return (
        db.query(EnvioMensaje)
        .filter(EnvioMensaje.whatsapp_message_id == str(respondido))
        .first()
    )


def _extraer_contenido(mensaje: dict) -> tuple[str, str]:
    """Extrae texto legible del mensaje entrante según su tipo Meta."""
    tipo = str(mensaje.get("type") or "text").strip().lower() or "text"
    contenido = mensaje.get(tipo)

    if tipo == "text":
        if isinstance(contenido, dict):
            return str(contenido.get("body") or ""), tipo
        return str(contenido or ""), tipo

    if tipo == "button":
        if isinstance(contenido, dict):
            texto = contenido.get("text") or contenido.get("payload") or ""
            return str(texto), tipo
        return str(contenido or ""), tipo

    if tipo == "interactive":
        if isinstance(contenido, dict):
            for clave in ("button_reply", "list_reply"):
                submensaje = contenido.get(clave)
                if isinstance(submensaje, dict):
                    titulo = submensaje.get("title") or submensaje.get("id") or ""
                    if titulo:
                        return str(titulo), tipo
            respuesta = contenido.get("nfm_reply")
            if isinstance(respuesta, dict):
                return str(respuesta.get("response_json") or "Formulario"), tipo
        return "[Mensaje interactivo]", tipo

    if tipo in ("image", "video", "audio", "document", "sticker"):
        etiquetas = {
            "image": "Imagen",
            "video": "Video",
            "audio": "Audio",
            "document": "Documento",
            "sticker": "Sticker",
        }
        caption = ""
        if isinstance(contenido, dict):
            caption = str(contenido.get("caption") or "")
            if tipo == "document":
                nombre = str(contenido.get("filename") or "")
                if nombre:
                    caption = f"{nombre} - {caption}" if caption else nombre
        etiqueta = etiquetas[tipo]
        return f"[{etiqueta}] {caption}".strip(), tipo

    if tipo == "location":
        if isinstance(contenido, dict):
            nombre = str(contenido.get("name") or "")
            direccion = str(contenido.get("address") or "")
            lat = contenido.get("latitude")
            lon = contenido.get("longitude")
            coordenadas = (
                f"{lat},{lon}" if lat is not None and lon is not None else ""
            )
            partes = [p for p in (nombre, coordenadas, direccion) if p]
            return f"[Ubicación] {' - '.join(partes)}".strip(), tipo
        return "[Ubicación]", tipo

    if tipo == "contacts":
        if isinstance(contenido, list) and contenido:
            primero = contenido[0] if isinstance(contenido[0], dict) else {}
            nombre = str((primero.get("name") or {}).get("formatted_name") or "")
            return f"[Contacto] {nombre}".strip(), tipo
        return "[Contacto]", tipo

    if tipo == "reaction":
        emoji = ""
        if isinstance(contenido, dict):
            emoji = str(contenido.get("emoji") or "")
        return f"[Reacción] {emoji}".strip(), tipo

    if tipo == "system":
        return "[Evento del sistema]", tipo

    if isinstance(contenido, dict):
        texto = (
            contenido.get("body")
            or contenido.get("text")
            or contenido.get("caption")
        )
        if texto:
            return str(texto), tipo

    if contenido is not None:
        return f"[Mensaje {tipo}] {contenido}"[:2000], tipo
    return f"[Mensaje {tipo}]", tipo


def _registrar_recibido(
    db, mensaje: dict, phone_number_id=None
) -> None:
    """Registra la respuesta entrante del cliente (estado 'recibido').

    Deduplica por `message_id`, usa el timestamp de Meta, interpreta
    texto/botones/interactivos/media y resuelve dueño sin cruzar prestamistas.
    """
    message_id = mensaje.get("id")
    if message_id:
        existente = (
            db.query(EnvioMensaje)
            .filter(EnvioMensaje.whatsapp_message_id == str(message_id))
            .first()
        )
        if existente:
            return

    tipo = str(mensaje.get("type") or "text").strip().lower() or "text"
    texto, tipo = _extraer_contenido(mensaje)
    texto = (texto or "").strip()[:4000]
    remitente = str(mensaje.get("from") or "")
    nacional = _normalizar_telefono(remitente)
    fecha = _fecha_meta(mensaje)

    previo_citado = _ubicar_previo_citado(db, mensaje)
    cliente, dueno_id, motivo_resolucion = _resolver_dueno_entrante(
        db, remitente, phone_number_id, previo_citado
    )

    responde_a_id = previo_citado.id if previo_citado is not None else None
    if responde_a_id is None and nacional and (
        cliente is not None or dueno_id is not None
    ):
        query_previo = db.query(EnvioMensaje).filter(
            EnvioMensaje.canal == "whatsapp",
            EnvioMensaje.estado.in_(("enviado", "entregado", "leido")),
            EnvioMensaje.destinatario.like(f"%{nacional}"),
        )
        if cliente is not None:
            query_previo = query_previo.filter(
                EnvioMensaje.cliente_id == cliente.id
            )
        elif dueno_id is not None:
            query_previo = query_previo.filter(
                EnvioMensaje.usuario_id == dueno_id
            )
        previo = query_previo.order_by(
            EnvioMensaje.fecha.desc(), EnvioMensaje.id.desc()
        ).first()
        if previo is not None:
            responde_a_id = previo.id

    motivos = {
        "contexto": "Mensaje entrante en respuesta a conversación previa",
        "phone_number_id": "Mensaje entrante identificado por número de WhatsApp",
        "cliente_unico": "Mensaje entrante de cliente registrado",
        "hilo_previo": "Mensaje entrante asociado al hilo previo",
        "ambiguo": "Mensaje entrante ambiguo: varios clientes comparten el teléfono",
        "ambiguo_cliente": (
            "Mensaje entrante con dueño identificado; varios clientes "
            "comparten el teléfono"
        ),
        "desconocido": "Mensaje entrante de número no registrado",
        "sin telefono": "Mensaje entrante sin teléfono",
    }
    motivo = motivos.get(
        motivo_resolucion, "Mensaje entrante vía webhook de WhatsApp"
    )

    envio = EnvioMensaje(
        canal="whatsapp",
        destinatario=remitente,
        asunto="Respuesta de cliente" if cliente else "Mensaje entrante",
        cuerpo=texto,
        estado="recibido",
        revisado=False,
        motivo=motivo,
        plantilla_id=None,
        whatsapp_message_id=str(message_id) if message_id else None,
        respuesta_proveedor=json.dumps(mensaje, ensure_ascii=False)[:2000],
        cliente_id=cliente.id if cliente else None,
        usuario_id=dueno_id,
        responde_a_id=responde_a_id,
        fecha=fecha,
    )
    db.add(envio)
    db.commit()
    logger.info(
        "[WEBHOOK] Mensaje recibido de %s (cliente %s, dueño %s, motivo %s)",
        remitente,
        cliente.id if cliente else "-",
        dueno_id if dueno_id is not None else "-",
        motivo_resolucion or "ok",
    )

    dueno_notificacion = dueno_id
    if dueno_notificacion is None and cliente is not None:
        dueno_notificacion = cliente.usuario_id
    if dueno_notificacion is not None:
        try:
            from app.services.notificacion import registrar_notificacion

            nombre_visible = cliente.nombre if cliente else remitente
            url_notificacion = (
                f"/notificaciones?tab=conversaciones&cliente={cliente.id}"
                if cliente
                else "/notificaciones?tab=conversaciones"
            )
            registrar_notificacion(
                db,
                usuario_id=dueno_notificacion,
                titulo="Nuevo mensaje de WhatsApp",
                mensaje=f"{nombre_visible}: {(texto or tipo)[:200]}",
                url=url_notificacion,
                tipo="whatsapp",
            )
        except Exception:  # noqa: BLE001 - la notificación nunca rompe el webhook
            db.rollback()
            logger.exception("[WEBHOOK] No se pudo notificar la respuesta entrante")
