"""Adaptador de canales de mensajería (RF-061 correo, RF-062 SMS/mensajería).

Variables de entorno:
  SMS_PROVIDER, WHATSAPP_PROVIDER: 'ninguno' (default) | 'piloto' | 'externo'
  SMS_HORA_INICIO, SMS_HORA_FIN: ventana horaria de envío (default 08:00 - 20:00)

Sin proveedor, sin consentimiento o fuera de la ventana horaria el envío se
omite y queda registrado (RF-062). Un fallo nunca revierte el evento de
negocio que disparó el mensaje (RF-061).
"""

import logging
import os
from datetime import datetime

from sqlalchemy.orm import Session

from fastapi import HTTPException

from app.core.context import usuario_actual_id
from app.models.models import Cliente, PlantillaMensaje
from app.services.plantillas import componer_mensaje, registrar_envio

logger = logging.getLogger(__name__)


def _id_plantilla(plantilla) -> int | None:
    """Id de la plantilla sea un modelo de BD o un dict de PLANTILLAS_POR_DEFECTO."""
    if not plantilla:
        return None
    if isinstance(plantilla, dict):
        return plantilla.get("id")
    return plantilla.id


def _env_int(nombre: str, defecto: int) -> int:
    try:
        return int((os.getenv(nombre) or "").strip() or defecto)
    except ValueError:
        return defecto


def _ventana_permitida() -> tuple[bool, str]:
    inicio = _env_int("SMS_HORA_INICIO", 8)
    fin = _env_int("SMS_HORA_FIN", 20)
    # En Render el servidor corre en UTC: 08-20 UTC = 03:00-15:00 Colombia,
    # lo que marcaba "omitido" casi todo el día. Se evalúa la ventana en la
    # zona horaria de negocio (override con ZONA_HORARIA_MENSAJERIA).
    zona = os.getenv("ZONA_HORARIA_MENSAJERIA", "America/Bogota")
    ahora = datetime.now()
    try:
        from zoneinfo import ZoneInfo

        ahora = datetime.now(ZoneInfo(zona))
    except Exception:  # noqa: BLE001 - sin zona disponible, hora local del servidor
        pass
    hora = ahora.hour
    if inicio <= hora < fin:
        return True, ""
    return False, f"Fuera de la ventana de envío permitida ({inicio:02d}:00-{fin:02d}:00)"


def _resolver_proveedor(canal: str) -> str:
    variable = "SMS_PROVIDER" if canal == "sms" else "WHATSAPP_PROVIDER"
    return (os.getenv(variable) or "ninguno").lower()


def _dueno_envio(
    db: Session, cliente_id: int | None, usuario_id: int | None
) -> int | None:
    if cliente_id is not None:
        cliente = db.query(Cliente).filter(Cliente.id == cliente_id).first()
        if cliente is not None and cliente.usuario_id is not None:
            return cliente.usuario_id
    return usuario_id if usuario_id is not None else usuario_actual_id.get()


def _es_motivo_omision_plantilla(motivo: str) -> bool:
    texto = (motivo or "").lower()
    return any(
        clave in texto
        for clave in (
            "inactiva",
            "no está habilitada",
            "no está vinculada",
            "no se encontró la plantilla",
            "no acepta notificaciones",
            "cliente está inactivo",
            "no tiene número",
            "cliente_id es obligatorio",
            "no está sincronizada",
            "no se pudo vincular",
        )
    )


def _enviar_whatsapp_proactivo(
    db: Session,
    *,
    destinatario: str,
    asunto: str,
    cuerpo: str,
    plantilla,
    clave: str,
    contexto: dict,
    dedupe_clave: str | None,
    cliente_id: int | None,
    usuario_id: int | None,
    cuota_id: int | None,
    plantilla_id: int | None,
    forzar: bool,
    documento: bytes | None = None,
    nombre_archivo: str | None = None,
) -> dict:
    pid_registro = plantilla_id if plantilla_id is not None else _id_plantilla(plantilla)
    pid = plantilla_id
    uid = _dueno_envio(db, cliente_id, usuario_id)
    proveedor = _resolver_proveedor("whatsapp")
    if proveedor == "ninguno":
        registro = registrar_envio(
            db, "whatsapp", destinatario, asunto, cuerpo, "omitido",
            "Proveedor de whatsapp no configurado", pid_registro,
            dedupe_clave=dedupe_clave, usuario_id=uid, cliente_id=cliente_id,
        )
        return {"estado": "omitido", "motivo": registro.motivo}

    permitido, motivo_ventana = _ventana_permitida()
    if not permitido:
        registro = registrar_envio(
            db, "whatsapp", destinatario, asunto, cuerpo, "omitido", motivo_ventana,
            pid_registro, dedupe_clave=dedupe_clave, usuario_id=uid, cliente_id=cliente_id,
        )
        return {"estado": "omitido", "motivo": registro.motivo}

    from app.services.plantillas_meta import enviar_plantilla

    try:
        return enviar_plantilla(
            db,
            None,
            cliente_id=cliente_id,
            cuota_id=cuota_id,
            forzar=forzar,
            usuario_id=uid,
            clave=clave,
            plantilla_id=pid,
            contexto=contexto,
            dedupe_clave=dedupe_clave,
            destinatario=destinatario,
            asunto=asunto,
            simular=proveedor == "piloto",
            documento=documento,
            nombre_archivo=nombre_archivo,
        )
    except HTTPException as exc:
        motivo = str(exc.detail)
        estado = "omitido" if _es_motivo_omision_plantilla(motivo) else "fallido"
        registro = registrar_envio(
            db, "whatsapp", destinatario or "(sin destinatario)", asunto, cuerpo,
            estado, motivo[:255], pid_registro, dedupe_clave=dedupe_clave,
            usuario_id=uid, cliente_id=cliente_id,
            error_detalle=motivo[:4000] if estado == "fallido" else None,
        )
        return {"estado": estado, "motivo": registro.motivo}
    except Exception as exc:  # noqa: BLE001 - el fallo no revierte el evento
        logger.error("[CANALES] Error enviando plantilla WhatsApp a %s: %s", destinatario, exc)
        registro = registrar_envio(
            db, "whatsapp", destinatario or "(sin destinatario)", asunto, cuerpo,
            "fallido", str(exc)[:255], pid_registro, dedupe_clave=dedupe_clave,
            usuario_id=uid, cliente_id=cliente_id, error_detalle=str(exc)[:4000],
        )
        return {"estado": "fallido", "motivo": registro.motivo}


def enviar_por_canal(
    db: Session,
    canal: str,
    destinatario: str,
    clave: str,
    contexto: dict,
    dedupe_clave: str | None = None,
    cliente_id: int | None = None,
    usuario_id: int | None = None,
    cuota_id: int | None = None,
    plantilla_id: int | None = None,
    forzar: bool = False,
    documento: bytes | None = None,
    nombre_archivo: str | None = None,
) -> dict:
    """Compone el mensaje desde la plantilla y lo envía por el canal indicado.

    Siempre registra el resultado en envios_mensaje (con trazabilidad
    del cliente). Nunca lanza excepción.
    """
    def _plantilla_id_por_clave() -> int | None:
        fila = db.query(PlantillaMensaje).filter(
            PlantillaMensaje.clave == clave, PlantillaMensaje.canal == canal
        ).first()
        return fila.id if fila else None

    try:
        asunto, cuerpo, plantilla = componer_mensaje(db, clave, canal, contexto)
    except HTTPException as exc:
        # RF-079/CA-R4-5: plantilla desactivada → omitido registrado, sin error
        motivo = str(exc.detail)
        estado = "omitido" if "inactiva" in motivo else "fallido"
        registrar_envio(db, canal, destinatario, None, "", estado, motivo,
                        _plantilla_id_por_clave(), dedupe_clave=dedupe_clave,
                        cliente_id=cliente_id)
        return {"estado": estado, "motivo": motivo}
    except Exception as exc:  # noqa: BLE001 - plantilla rota no debe tumbar el evento
        logger.error("[CANALES] Error componiendo %s/%s: %s", canal, clave, exc)
        registrar_envio(db, canal, destinatario, None, "", "fallido", str(exc),
                        _plantilla_id_por_clave(), dedupe_clave=dedupe_clave,
                        cliente_id=cliente_id, error_detalle=str(exc)[:4000])
        return {"estado": "fallido", "motivo": str(exc)}

    if not destinatario:
        registro = registrar_envio(
            db, canal, destinatario or "(sin destinatario)", asunto, cuerpo,
            "omitido", "Sin destinatario registrado", _id_plantilla(plantilla),
            dedupe_clave=dedupe_clave, cliente_id=cliente_id,
        )
        return {"estado": "omitido", "motivo": registro.motivo}

    if canal == "whatsapp":
        return _enviar_whatsapp_proactivo(
            db,
            destinatario=destinatario,
            asunto=asunto,
            cuerpo=cuerpo,
            plantilla=plantilla,
            clave=clave,
            contexto=contexto,
            dedupe_clave=dedupe_clave,
            cliente_id=cliente_id,
            usuario_id=usuario_id,
            cuota_id=cuota_id,
            plantilla_id=plantilla_id,
            forzar=forzar,
            documento=documento,
            nombre_archivo=nombre_archivo,
        )

    if canal == "email":
        from app.services.email import enviar_correo

        ok = enviar_correo(destinatario, asunto, cuerpo)
        estado = "enviado" if ok else "fallido"
        motivo = None if ok else "Servidor de correo no disponible o error de envío"
        registro = registrar_envio(
            db, canal, destinatario, asunto, cuerpo, estado, motivo,
            _id_plantilla(plantilla),
            dedupe_clave=dedupe_clave, cliente_id=cliente_id,
        )
        return {"estado": estado, "motivo": motivo}

    proveedor = _resolver_proveedor(canal)
    if proveedor == "ninguno":
        registro = registrar_envio(
            db, canal, destinatario, asunto, cuerpo, "omitido",
            f"Proveedor de {canal} no configurado", _id_plantilla(plantilla),
            dedupe_clave=dedupe_clave, cliente_id=cliente_id,
        )
        return {"estado": "omitido", "motivo": registro.motivo}

    permitido, motivo_ventana = _ventana_permitida()
    if not permitido:
        registro = registrar_envio(
            db, canal, destinatario, asunto, cuerpo, "omitido", motivo_ventana,
            _id_plantilla(plantilla),
            dedupe_clave=dedupe_clave, cliente_id=cliente_id,
        )
        return {"estado": "omitido", "motivo": registro.motivo}

    if proveedor == "piloto":
        logger.info("[CANALES] (%s piloto) a %s: %s", canal, destinatario, cuerpo[:120])
        registro = registrar_envio(
            db, canal, destinatario, asunto, cuerpo, "enviado",
            "Envío simulado por proveedor piloto", _id_plantilla(plantilla),
            dedupe_clave=dedupe_clave, cliente_id=cliente_id,
        )
        return {"estado": "enviado", "motivo": registro.motivo}

    try:
        _enviar_externo(canal, destinatario, asunto, cuerpo)
        registro = registrar_envio(
            db, canal, destinatario, asunto, cuerpo, "enviado", None,
            _id_plantilla(plantilla),
            dedupe_clave=dedupe_clave, cliente_id=cliente_id,
        )
        return {"estado": "enviado", "motivo": None}
    except Exception as exc:  # noqa: BLE001 - el fallo no revierte el evento
        logger.error("[CANALES] Error enviando %s a %s: %s", canal, destinatario, exc)
        registro = registrar_envio(
            db, canal, destinatario, asunto, cuerpo, "fallido", str(exc)[:255],
            _id_plantilla(plantilla),
            dedupe_clave=dedupe_clave, cliente_id=cliente_id,
            error_detalle=str(exc)[:4000],
        )
        return {"estado": "fallido", "motivo": registro.motivo}


def _enviar_externo(canal: str, destinatario: str, asunto: str, cuerpo: str) -> None:
    """Punto de conexión del proveedor externo contratado.

    WhatsApp usa la WhatsApp Cloud API (Meta) con WHATSAPP_ACCESS_TOKEN y
    WHATSAPP_PHONE_NUMBER_ID. SMS queda pendiente de contrato (Integración
    planeada en el módulo de mensajería masiva).
    """
    if canal == "whatsapp":
        _enviar_whatsapp_cloud(destinatario, cuerpo, documento=None, nombre_archivo=None)
        return
    raise NotImplementedError(
        f"Proveedor externo de {canal} sin integrar. Configure un adaptador piloto."
    )


# ---------------------------------------------------------------------------
# WhatsApp Cloud API (Meta) — envío real con cuenta Business
# ---------------------------------------------------------------------------
_API_BASE = "https://graph.facebook.com/v21.0"


def _credenciales_whatsapp(credenciales: dict | None = None) -> tuple[str, str]:
    """Token y Phone Number ID: credenciales del prestamista (Opción 2) o
    las corporativas del entorno (Opción 1)."""
    if credenciales:
        token = credenciales.get("access_token")
        phone_id = credenciales.get("phone_number_id")
        if token and phone_id:
            return token, str(phone_id)
    token = os.getenv("WHATSAPP_ACCESS_TOKEN")
    phone_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID")
    if not token or not phone_id:
        raise RuntimeError(
            "WhatsApp Cloud API no configurada: defina WHATSAPP_ACCESS_TOKEN y "
            "WHATSAPP_PHONE_NUMBER_ID (o credenciales propias del prestamista)."
        )
    return token, phone_id


def _numero_whatsapp(destinatario: str) -> str:
    digitos = "".join(c for c in (destinatario or "") if c.isdigit())
    if not digitos:
        raise ValueError("El destinatario no tiene número de teléfono válido")
    return digitos


def _enviar_whatsapp_cloud(
    destinatario: str,
    cuerpo: str,
    documento: bytes | None = None,
    nombre_archivo: str | None = None,
    credenciales: dict | None = None,
) -> dict:
    """Envía texto y opcionalmente un documento (PDF) por WhatsApp Cloud API.

    Devuelve el id de mensaje de WhatsApp. Lanza excepción en fallo
    (el llamador registra el estado 'fallido').
    """
    import httpx

    token, phone_id = _credenciales_whatsapp(credenciales)
    destino = _numero_whatsapp(destinatario)
    headers = {"Authorization": f"Bearer {token}"}

    with httpx.Client(timeout=30) as cliente:
        if documento:
            respuesta = cliente.post(
                f"{_API_BASE}/{phone_id}/media",
                headers=headers,
                files={"file": (nombre_archivo or "documento.pdf", documento, "application/pdf")},
                data={"messaging_product": "whatsapp", "type": "document"},
            )
            respuesta.raise_for_status()
            media_id = respuesta.json()["id"]

            payload = {
                "messaging_product": "whatsapp",
                "to": destino,
                "type": "document",
                "document": {"id": media_id, "filename": nombre_archivo or "documento.pdf"},
            }
        else:
            payload = {
                "messaging_product": "whatsapp",
                "to": destino,
                "type": "text",
                "text": {"body": cuerpo or ""},
            }

        respuesta = cliente.post(
            f"{_API_BASE}/{phone_id}/messages",
            headers={**headers, "Content-Type": "application/json"},
            json=payload,
        )
        respuesta.raise_for_status()
        datos = respuesta.json()
        mensajes = datos.get("messages") or [{}]
        return {"whatsapp_message_id": mensajes[0].get("id")}


def enviar_whatsapp_directo(
    db: Session,
    destinatario: str,
    cuerpo: str,
    documento: bytes | None = None,
    nombre_archivo: str | None = None,
    asunto: str | None = None,
    plantilla_id: int | None = None,
    dedupe_clave: str | None = None,
    credenciales: dict | None = None,
    usuario_id: int | None = None,
    cliente_id: int | None = None,
) -> dict:
    """Envía texto libre o un documento por WhatsApp dentro de la ventana de 24 h.

    Sin plantilla, sin ventana horaria (el prestamista lo dispara manualmente).
    Valida consentimiento/estado del cliente y la ventana de conversación de
    24 h desde el último entrante; fuera de ella omite y registra el motivo.
    """
    from app.services.plantillas_meta import validar_ventana_24h
    from app.services.whatsapp import (
        _telefono_limpio,
        credenciales_de_usuario,
    )

    uid = _dueno_envio(db, cliente_id, usuario_id)
    cliente = (
        db.query(Cliente).filter(Cliente.id == cliente_id).first()
        if cliente_id is not None
        else None
    )
    if not credenciales and uid is not None:
        credenciales = credenciales_de_usuario(db, uid)
        modo = "propio" if credenciales else "corporativo"
    else:
        modo = "propio" if credenciales else "corporativo"

    telefono = _telefono_limpio(destinatario or "") if destinatario else ""
    if cliente is not None:
        if (cliente.estado or "activo") != "activo":
            motivo = "El cliente está inactivo; no se envían notificaciones."
            registrar_envio(
                db, "whatsapp", telefono or "(sin destinatario)", asunto, cuerpo,
                "omitido", motivo, plantilla_id, dedupe_clave=dedupe_clave,
                usuario_id=uid, cliente_id=cliente_id,
            )
            return {"estado": "omitido", "motivo": motivo, "modo": modo}
        if cliente.acepta_notificaciones is False:
            motivo = "El cliente no acepta notificaciones (opt-out registrado)."
            registrar_envio(
                db, "whatsapp", telefono or "(sin destinatario)", asunto, cuerpo,
                "omitido", motivo, plantilla_id, dedupe_clave=dedupe_clave,
                usuario_id=uid, cliente_id=cliente_id,
            )
            return {"estado": "omitido", "motivo": motivo, "modo": modo}
    if not telefono:
        registrar_envio(
            db, "whatsapp", "(sin destinatario)", asunto, cuerpo, "omitido",
            "Cliente sin teléfono registrado", plantilla_id,
            dedupe_clave=dedupe_clave, usuario_id=uid, cliente_id=cliente_id,
        )
        return {
            "estado": "omitido",
            "motivo": "Cliente sin teléfono registrado",
            "modo": modo,
        }

    try:
        validar_ventana_24h(db, uid, telefono)
    except HTTPException as exc:
        motivo = str(exc.detail)
        registrar_envio(
            db, "whatsapp", telefono, asunto, cuerpo, "omitido", motivo[:255],
            plantilla_id, dedupe_clave=dedupe_clave,
            usuario_id=uid, cliente_id=cliente_id,
        )
        return {"estado": "omitido", "motivo": motivo, "modo": modo}

    proveedor = _resolver_proveedor("whatsapp")
    if proveedor == "ninguno":
        registrar_envio(
            db, "whatsapp", telefono, asunto, cuerpo, "omitido",
            "Proveedor de whatsapp no configurado", plantilla_id,
            dedupe_clave=dedupe_clave, usuario_id=uid, cliente_id=cliente_id,
        )
        return {
            "estado": "omitido",
            "motivo": "Proveedor de WhatsApp no configurado",
            "modo": modo,
        }

    try:
        if proveedor == "piloto":
            logger.info(
                "[CANALES] (whatsapp piloto/%s) a %s: %s | adjunto=%s",
                modo, telefono, cuerpo[:120], bool(documento),
            )
            registrar_envio(
                db, "whatsapp", telefono, asunto, cuerpo, "enviado",
                f"Envío simulado por proveedor piloto (modo {modo})",
                plantilla_id, dedupe_clave=dedupe_clave,
                usuario_id=uid, cliente_id=cliente_id,
            )
            return {"estado": "enviado", "motivo": None, "modo": modo}

        respuesta = _enviar_whatsapp_cloud(
            telefono, cuerpo, documento, nombre_archivo, credenciales
        )
        registrar_envio(
            db, "whatsapp", telefono, asunto, cuerpo, "enviado", None,
            plantilla_id, dedupe_clave=dedupe_clave,
            usuario_id=uid, cliente_id=cliente_id,
            whatsapp_message_id=respuesta.get("whatsapp_message_id"),
            respuesta_proveedor=str(respuesta)[:2000],
        )
        return {
            "estado": "enviado",
            "motivo": None,
            "modo": modo,
            "whatsapp_message_id": respuesta.get("whatsapp_message_id"),
        }
    except Exception as exc:  # noqa: BLE001 - el fallo no revierte el evento
        logger.error("[CANALES] Error enviando whatsapp a %s: %s", telefono, exc)
        registrar_envio(
            db, "whatsapp", telefono, asunto, cuerpo, "fallido", str(exc)[:255],
            plantilla_id, dedupe_clave=dedupe_clave,
            usuario_id=uid, cliente_id=cliente_id,
            error_detalle=str(exc)[:4000],
        )
        return {"estado": "fallido", "motivo": str(exc)[:255], "modo": modo}
