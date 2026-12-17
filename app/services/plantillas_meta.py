"""Gestión de plantillas oficiales de WhatsApp (Meta Cloud API).

Sincroniza el catálogo del WABA con la app, vincula las plantillas internas
({{variable}}) con plantillas aprobadas de Meta y envía mensajes
`type=template` completando los parámetros con datos reales del cliente,
préstamo, cuota o pago.

Reutiliza: credenciales por prestamista (services/whatsapp.py), motor de
plantillas y catálogo de variables (services/plantillas.py), registro de
envíos (envios_mensaje), dedupe diario (eventos_mensajeria) y la bitácora
del webhook para los estados de entrega.
"""

import json
import os
import re
from datetime import date, datetime

from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.context import (
    aplicar_filtro_usuario,
    usuario_actual_id,
    usuario_actual_rol,
)
from app.models.models import (
    Cliente,
    EnvioMensaje,
    PlantillaMensaje,
    PlantillaMeta,
    PlantillaMetaVinculo,
    Prestamo,
    PrestamoCuota,
)
from app.services import plantillas as plantillas_service
from app.services.plantillas import (
    PLANTILLAS_POR_DEFECTO,
    VARIABLES_CONOCIDAS,
    registrar_envio,
)

_API_BASE = "https://graph.facebook.com/v21.0"
_CAMPOS_META = (
    "id,name,language,status,category,components,rejected_reason,quality_score"
)
_VARIABLE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
_PLACEHOLDER = re.compile(r"\{\{\s*(\d+)\s*\}\}")


# ---------------------------------------------------------------------------
# Credenciales y cliente HTTP de Meta
# ---------------------------------------------------------------------------
def _credenciales(db: Session, usuario_id: int | None = None) -> dict:
    """Credenciales del prestamista (Modo 2) o corporativas (Modo 1)."""
    from app.services.whatsapp import credenciales_de_usuario

    uid = usuario_id if usuario_id is not None else usuario_actual_id.get()
    propias = credenciales_de_usuario(db, uid) if uid is not None else None
    if propias:
        token = propias.get("access_token")
        phone = propias.get("phone_number_id")
        waba = propias.get("business_account_id") or os.getenv(
            "WHATSAPP_BUSINESS_ACCOUNT_ID"
        )
        modo = "propio"
    else:
        token = os.getenv("WHATSAPP_ACCESS_TOKEN")
        phone = os.getenv("WHATSAPP_PHONE_NUMBER_ID")
        waba = os.getenv("WHATSAPP_BUSINESS_ACCOUNT_ID")
        modo = "corporativo"
    return {
        "access_token": (token or "").strip(),
        "phone_number_id": (phone or "").strip(),
        "waba_id": (waba or "").strip(),
        "modo": modo,
    }


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _error_meta(respuesta) -> str:
    """Mensaje de error legible con los códigos oficiales de Meta."""
    try:
        datos = respuesta.json()
    except Exception:  # noqa: BLE001
        return f"Meta HTTP {respuesta.status_code}: {respuesta.text[:300]}"
    error = datos.get("error") or {}
    partes = [
        error.get("message"),
        f"code={error.get('code')}" if error.get("code") is not None else None,
        f"subcode={error.get('error_subcode')}"
        if error.get("error_subcode") is not None
        else None,
        f"trace={error.get('fbtrace_id')}" if error.get("fbtrace_id") else None,
    ]
    detalle = " | ".join(str(p) for p in partes if p)
    return f"Meta HTTP {respuesta.status_code}: {detalle or respuesta.text[:300]}"


def _http(metodo: str, url: str, **kwargs):
    """Cliente HTTP hacia Graph API; convierte errores de Meta en 502 legibles."""
    import httpx

    try:
        with httpx.Client(timeout=30) as cliente:
            respuesta = cliente.request(metodo, url, **kwargs)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=502,
            detail=f"No se pudo contactar a la API de Meta: {exc}",
        ) from exc
    if respuesta.status_code >= 400:
        raise HTTPException(status_code=502, detail=_error_meta(respuesta))
    if not respuesta.content:
        return {}
    try:
        return respuesta.json()
    except Exception:  # noqa: BLE001
        return {}


# ---------------------------------------------------------------------------
# Componentes y parámetros
# ---------------------------------------------------------------------------
def _componentes(fila: PlantillaMeta) -> list[dict]:
    try:
        datos = json.loads(fila.components or "[]")
        return datos if isinstance(datos, list) else []
    except (TypeError, ValueError):
        return []


def _contar_parametros(components) -> int:
    body = next(
        (c for c in components or [] if str(c.get("type", "")).upper() == "BODY"),
        None,
    )
    numeros = [
        int(n) for n in _PLACEHOLDER.findall(str((body or {}).get("text") or ""))
    ]
    return max(numeros) if numeros else 0


def _parametros_body(components) -> tuple[int, str]:
    """Valida la estructura de la plantilla y devuelve (n parámetros, cuerpo)."""
    body = next(
        (c for c in components or [] if str(c.get("type", "")).upper() == "BODY"),
        None,
    )
    texto = str((body or {}).get("text") or "")
    numeros = sorted({int(n) for n in _PLACEHOLDER.findall(texto)})
    n = max(numeros) if numeros else 0
    if numeros and numeros != list(range(1, n + 1)):
        raise HTTPException(
            status_code=400,
            detail=(
                "La plantilla de Meta tiene parámetros no consecutivos; "
                "no es compatible con el envío automático."
            ),
        )
    header = next(
        (c for c in components or [] if str(c.get("type", "")).upper() == "HEADER"),
        None,
    )
    if header:
        if str(header.get("format", "")).upper() in ("IMAGE", "VIDEO", "DOCUMENT"):
            raise HTTPException(
                status_code=400,
                detail=(
                    "La plantilla usa encabezado multimedia; esta versión solo "
                    "soporta cuerpo de texto."
                ),
            )
        if _PLACEHOLDER.search(str(header.get("text") or "")):
            raise HTTPException(
                status_code=400,
                detail="La plantilla requiere parámetros de encabezado; no soportado.",
            )
    for comp in components or []:
        if str(comp.get("type", "")).upper() == "BUTTONS":
            for boton in comp.get("buttons") or []:
                if _PLACEHOLDER.search(str(boton.get("url") or "")):
                    raise HTTPException(
                        status_code=400,
                        detail="La plantilla requiere parámetros en botones; no soportado.",
                    )
    return n, texto


def _orden_de_cuerpo(cuerpo: str) -> list[str]:
    orden: list[str] = []
    for var in _VARIABLE.findall(cuerpo or ""):
        if var not in orden:
            orden.append(var)
    return orden


def _texto_posicional(cuerpo: str) -> tuple[str, list[str]]:
    """Convierte {{variable}} → {{1}}, {{2}}... (Meta solo acepta posicionales)."""
    orden = _orden_de_cuerpo(cuerpo)
    indices = {var: i + 1 for i, var in enumerate(orden)}
    texto = _VARIABLE.sub(lambda m: "{{%d}}" % indices[m.group(1)], cuerpo or "")
    return texto, orden


def _sanitizar_nombre(valor: str) -> str:
    nombre = re.sub(r"[^a-z0-9_]+", "_", (valor or "").strip().lower()).strip("_")
    return (nombre or "plantilla_whatsapp")[:512]


def _preview(texto_body: str, valores: list[str]) -> str:
    def _reemplazar(match: re.Match) -> str:
        indice = int(match.group(1)) - 1
        return valores[indice] if 0 <= indice < len(valores) else match.group(0)

    return _PLACEHOLDER.sub(_reemplazar, texto_body or "")[:4000]


# ---------------------------------------------------------------------------
# Sincronización local
# ---------------------------------------------------------------------------
def _existe_local(db: Session, datos: dict, waba_id: str) -> bool:
    meta_id = str(datos.get("id") or "").strip()
    if meta_id and (
        db.query(PlantillaMeta)
        .filter(PlantillaMeta.meta_template_id == meta_id)
        .first()
    ):
        return True
    return bool(
        db.query(PlantillaMeta)
        .filter(
            PlantillaMeta.waba_id == waba_id,
            PlantillaMeta.name == (datos.get("name") or ""),
            PlantillaMeta.language == (datos.get("language") or "es"),
        )
        .first()
    )


def _upsert(db: Session, datos: dict, waba_id: str, usuario_id=None) -> PlantillaMeta:
    meta_id = str(datos.get("id") or "").strip() or None
    fila = None
    if meta_id:
        fila = (
            db.query(PlantillaMeta)
            .filter(PlantillaMeta.meta_template_id == meta_id)
            .first()
        )
    if fila is None:
        fila = (
            db.query(PlantillaMeta)
            .filter(
                PlantillaMeta.waba_id == waba_id,
                PlantillaMeta.name == (datos.get("name") or ""),
                PlantillaMeta.language == (datos.get("language") or "es"),
            )
            .first()
        )
    if fila is None:
        fila = PlantillaMeta(
            usuario_id=usuario_id,
            waba_id=waba_id,
            name=datos.get("name") or "",
            language=datos.get("language") or "es",
        )
        db.add(fila)
    if meta_id:
        fila.meta_template_id = meta_id
    if datos.get("name"):
        fila.name = datos["name"]
    if datos.get("language"):
        fila.language = datos["language"]
    fila.category = datos.get("category") or fila.category
    fila.status = datos.get("status") or fila.status
    fila.rejected_reason = datos.get("rejected_reason") or None
    if datos.get("components") is not None:
        fila.components = json.dumps(datos["components"], ensure_ascii=False)[:20000]
        fila.parametros = _contar_parametros(datos["components"])
    quality = datos.get("quality_score")
    if quality is not None:
        fila.quality_score = (
            json.dumps(quality, ensure_ascii=False)
            if isinstance(quality, (dict, list))
            else str(quality)
        )[:1000]
    fila.ultima_sincronizacion = datetime.utcnow()
    db.commit()
    db.refresh(fila)
    return fila


def _serializar(fila: PlantillaMeta, plantilla_id=None) -> dict:
    return {
        "id": fila.id,
        "meta_template_id": fila.meta_template_id,
        "name": fila.name,
        "language": fila.language,
        "category": fila.category,
        "status": fila.status,
        "rejected_reason": fila.rejected_reason,
        "parametros": fila.parametros or 0,
        "quality_score": fila.quality_score,
        "plantilla_id": plantilla_id,
        "ultima_sincronizacion": fila.ultima_sincronizacion,
    }


def _vinculo_de(db: Session, plantilla_meta_id: int, usuario_id=None) -> int | None:
    query = db.query(PlantillaMetaVinculo).filter(
        PlantillaMetaVinculo.plantilla_meta_id == plantilla_meta_id
    )
    if usuario_id is not None:
        query = query.filter(PlantillaMetaVinculo.usuario_id == usuario_id)
    fila = query.order_by(PlantillaMetaVinculo.id.desc()).first()
    return fila.plantilla_id if fila else None


def _vincular(
    db: Session, plantilla_meta: PlantillaMeta, plantilla_id: int, usuario_id
) -> None:
    meta_id = plantilla_meta.id
    fila = (
        db.query(PlantillaMetaVinculo)
        .filter(PlantillaMetaVinculo.plantilla_id == plantilla_id)
        .first()
    )
    if fila is None:
        fila = PlantillaMetaVinculo(
            plantilla_id=plantilla_id,
            plantilla_meta_id=meta_id,
            usuario_id=usuario_id,
        )
        db.add(fila)
    else:
        fila.plantilla_meta_id = meta_id
        fila.usuario_id = usuario_id
    db.commit()


# ---------------------------------------------------------------------------
# Visibilidad y permisos
# ---------------------------------------------------------------------------
def _obtener_local(db: Session, plantilla_meta_id: int) -> PlantillaMeta:
    fila = (
        db.query(PlantillaMeta)
        .filter(PlantillaMeta.id == plantilla_meta_id)
        .first()
    )
    if not fila:
        raise HTTPException(status_code=404, detail="Plantilla de Meta no encontrada.")
    if usuario_actual_rol.get() != "admin":
        uid = usuario_actual_id.get()
        creds = _credenciales(db, uid)
        propio = fila.usuario_id is not None and fila.usuario_id == uid
        compartida = bool(creds["waba_id"]) and fila.waba_id == creds["waba_id"]
        if not (propio or compartida):
            raise HTTPException(status_code=404, detail="Plantilla de Meta no encontrada.")
    return fila


def _verificar_edicion(fila: PlantillaMeta) -> None:
    if usuario_actual_rol.get() == "admin":
        return
    uid = usuario_actual_id.get()
    if fila.usuario_id is None or fila.usuario_id != uid:
        raise HTTPException(
            status_code=403,
            detail=(
                "Solo el creador de la plantilla o un administrador puede "
                "modificarla o eliminarla."
            ),
        )


# ---------------------------------------------------------------------------
# Operaciones con Meta
# ---------------------------------------------------------------------------
def _obtener_desde_meta(
    db: Session, meta_template_id: str, usuario_id=None
) -> PlantillaMeta:
    """Consulta la plantilla en Meta (estado real) y actualiza la copia local."""
    creds = _credenciales(db, usuario_id)
    if not creds["access_token"]:
        raise HTTPException(
            status_code=400,
            detail=(
                "WhatsApp Cloud API no configurada: falta WHATSAPP_ACCESS_TOKEN "
                "o las credenciales del prestamista."
            ),
        )
    datos = _http(
        "GET",
        f"{_API_BASE}/{meta_template_id}",
        params={"fields": _CAMPOS_META},
        headers=_headers(creds["access_token"]),
    )
    waba = creds["waba_id"] or "sin_waba"
    return _upsert(db, datos, waba)


def sincronizar(db: Session) -> dict:
    """Sincroniza todas las plantillas del WABA con la base local."""
    creds = _credenciales(db)
    if not creds["access_token"]:
        raise HTTPException(
            status_code=400,
            detail=(
                "WhatsApp Cloud API no configurada: falta WHATSAPP_ACCESS_TOKEN "
                "o las credenciales del prestamista."
            ),
        )
    if not creds["waba_id"]:
        raise HTTPException(
            status_code=400,
            detail=(
                "Falta WHATSAPP_BUSINESS_ACCOUNT_ID (o business_account_id en las "
                "credenciales) para sincronizar plantillas."
            ),
        )
    url = f"{_API_BASE}/{creds['waba_id']}/message_templates"
    params = {"fields": _CAMPOS_META, "limit": 100}
    nuevas = actualizadas = 0
    paginas = 0
    while url and paginas < 10:
        datos = _http(
            "GET", url, params=params, headers=_headers(creds["access_token"])
        )
        for item in datos.get("data") or []:
            existia = _existe_local(db, item, creds["waba_id"])
            _upsert(db, item, creds["waba_id"])
            if existia:
                actualizadas += 1
            else:
                nuevas += 1
        url = (datos.get("paging") or {}).get("next")
        params = None
        paginas += 1
    return {
        "waba_id": creds["waba_id"],
        "nuevas": nuevas,
        "actualizadas": actualizadas,
    }


def listar(db: Session) -> list[dict]:
    """Plantillas del WABA del prestamista (o todas para admin)."""
    uid = usuario_actual_id.get()
    creds = _credenciales(db, uid)
    query = db.query(PlantillaMeta)
    if usuario_actual_rol.get() != "admin":
        filtros = []
        if uid is not None:
            filtros.append(PlantillaMeta.usuario_id == uid)
        if creds["waba_id"]:
            filtros.append(PlantillaMeta.waba_id == creds["waba_id"])
        if not filtros:
            return []
        query = query.filter(or_(*filtros))
    filas = query.order_by(PlantillaMeta.updated_at.desc()).all()
    return [_serializar(fila, _vinculo_de(db, fila.id, uid)) for fila in filas]


def estado(db: Session, plantilla_meta_id: int) -> dict:
    """Consulta el estado real de la plantilla en Meta y actualiza la copia."""
    fila = _obtener_local(db, plantilla_meta_id)
    if not fila.meta_template_id:
        raise HTTPException(
            status_code=400,
            detail="La plantilla no tiene ID de Meta; sincroniza el catálogo primero.",
        )
    fila = _obtener_desde_meta(db, fila.meta_template_id, usuario_actual_id.get())
    return _serializar(fila, _vinculo_de(db, fila.id, usuario_actual_id.get()))


def crear(db: Session, datos) -> dict:
    """Crea la plantilla en Meta a partir de una plantilla interna."""
    uid = usuario_actual_id.get()
    creds = _credenciales(db, uid)
    if not creds["access_token"] or not creds["waba_id"]:
        raise HTTPException(
            status_code=400,
            detail=(
                "Para crear plantillas en Meta se requieren WHATSAPP_ACCESS_TOKEN "
                "y WHATSAPP_BUSINESS_ACCOUNT_ID (o las credenciales del prestamista)."
            ),
        )
    plantilla = plantillas_service.get_plantilla(db, datos.plantilla_id)
    if plantilla.canal != "whatsapp":
        raise HTTPException(
            status_code=400,
            detail="Solo las plantillas del canal whatsapp se registran en Meta.",
        )
    name = _sanitizar_nombre(datos.name or plantilla.clave)
    language = (datos.language or "es").strip()
    category = (datos.category or "UTILITY").upper()
    existente = (
        db.query(PlantillaMeta)
        .filter(
            PlantillaMeta.waba_id == creds["waba_id"],
            PlantillaMeta.name == name,
            PlantillaMeta.language == language,
        )
        .first()
    )
    if existente:
        raise HTTPException(
            status_code=400,
            detail=(
                "Ya existe una plantilla de Meta con ese nombre e idioma. "
                "Sincroniza el catálogo y reutilízala con parámetros dinámicos."
            ),
        )
    texto, orden = _texto_posicional(plantilla.cuerpo or "")
    if not texto.strip():
        raise HTTPException(
            status_code=400, detail="La plantilla interna no tiene cuerpo."
        )
    componentes = [{"type": "BODY", "text": texto}]
    if orden:
        componentes[0]["example"] = {
            "body_text": [[VARIABLES_CONOCIDAS.get(var, "ejemplo") for var in orden]]
        }
    respuesta = _http(
        "POST",
        f"{_API_BASE}/{creds['waba_id']}/message_templates",
        headers={
            **_headers(creds["access_token"]),
            "Content-Type": "application/json",
        },
        json={
            "name": name,
            "language": language,
            "category": category,
            "components": componentes,
        },
    )
    fila = _upsert(
        db,
        {
            "id": respuesta.get("id"),
            "name": name,
            "language": language,
            "status": respuesta.get("status") or "PENDING",
            "category": respuesta.get("category") or category,
            "components": componentes,
        },
        creds["waba_id"],
        usuario_id=uid,
    )
    _vincular(db, fila, plantilla.id, uid)
    return _serializar(fila, plantilla.id)


def actualizar(db: Session, plantilla_meta_id: int, datos) -> dict:
    """Edita la plantilla en Meta (categoría y/o cuerpo) y refresca su estado."""
    fila = _obtener_local(db, plantilla_meta_id)
    _verificar_edicion(fila)
    if not fila.meta_template_id:
        raise HTTPException(
            status_code=400,
            detail="La plantilla no tiene ID de Meta; sincroniza el catálogo primero.",
        )
    cambios: dict = {}
    if datos.category:
        cambios["category"] = datos.category.upper()
    if datos.plantilla_id is not None or datos.cuerpo is not None:
        if datos.plantilla_id is not None:
            plantilla = plantillas_service.get_plantilla(db, datos.plantilla_id)
            cuerpo = plantilla.cuerpo or ""
        else:
            cuerpo = datos.cuerpo or ""
        texto, orden = _texto_posicional(cuerpo)
        if not texto.strip():
            raise HTTPException(
                status_code=400, detail="El cuerpo de la plantilla está vacío."
            )
        componente = {"type": "BODY", "text": texto}
        if orden:
            componente["example"] = {
                "body_text": [
                    [VARIABLES_CONOCIDAS.get(var, "ejemplo") for var in orden]
                ]
            }
        cambios["components"] = [componente]
    if not cambios:
        raise HTTPException(status_code=400, detail="Nada que actualizar.")
    creds = _credenciales(db)
    if not creds["access_token"]:
        raise HTTPException(
            status_code=400, detail="WhatsApp Cloud API no configurada."
        )
    _http(
        "POST",
        f"{_API_BASE}/{fila.meta_template_id}",
        headers={
            **_headers(creds["access_token"]),
            "Content-Type": "application/json",
        },
        json=cambios,
    )
    datos_meta = _http(
        "GET",
        f"{_API_BASE}/{fila.meta_template_id}",
        params={"fields": _CAMPOS_META},
        headers=_headers(creds["access_token"]),
    )
    fila = _upsert(db, datos_meta, fila.waba_id, fila.usuario_id)
    if datos.plantilla_id is not None:
        _vincular(db, fila, datos.plantilla_id, usuario_actual_id.get())
    return _serializar(fila, _vinculo_de(db, fila.id, usuario_actual_id.get()))


def eliminar(db: Session, plantilla_meta_id: int) -> dict:
    """Elimina la plantilla en Meta y en la app (si Meta lo permite)."""
    fila = _obtener_local(db, plantilla_meta_id)
    _verificar_edicion(fila)
    creds = _credenciales(db)
    if fila.meta_template_id:
        if not creds["access_token"] or not creds["waba_id"]:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Se requieren WHATSAPP_ACCESS_TOKEN y WHATSAPP_BUSINESS_ACCOUNT_ID "
                    "para eliminar la plantilla en Meta."
                ),
            )
        _http(
            "DELETE",
            f"{_API_BASE}/{creds['waba_id']}/message_templates",
            params={"name": fila.name, "hsm_id": fila.meta_template_id},
            headers=_headers(creds["access_token"]),
        )
    db.query(EnvioMensaje).filter(
        EnvioMensaje.meta_plantilla_id == fila.id
    ).update({EnvioMensaje.meta_plantilla_id: None})
    db.query(PlantillaMetaVinculo).filter(
        PlantillaMetaVinculo.plantilla_meta_id == fila.id
    ).delete()
    db.delete(fila)
    db.commit()
    return {"message": "Plantilla eliminada en la app y en Meta."}


def estadisticas(db: Session, plantilla_meta_id: int) -> dict:
    """Conteos locales por estado + insights disponibles de Meta."""
    fila = _obtener_local(db, plantilla_meta_id)
    query = db.query(EnvioMensaje.estado, func.count(EnvioMensaje.id)).filter(
        EnvioMensaje.meta_plantilla_id == fila.id
    )
    if usuario_actual_rol.get() != "admin":
        query = query.filter(EnvioMensaje.usuario_id == usuario_actual_id.get())
    conteos = {estado: total for estado, total in query.group_by(EnvioMensaje.estado).all()}
    recientes = (
        db.query(EnvioMensaje)
        .filter(EnvioMensaje.meta_plantilla_id == fila.id)
        .order_by(EnvioMensaje.fecha.desc())
        .limit(20)
        .all()
    )
    return {
        "plantilla": _serializar(
            fila, _vinculo_de(db, fila.id, usuario_actual_id.get())
        ),
        "conteos": conteos,
        "insights_meta": {
            "status": fila.status,
            "rejected_reason": fila.rejected_reason,
            "quality_score": fila.quality_score,
            "ultima_sincronizacion": fila.ultima_sincronizacion,
        },
        "envios_recientes": [
            {
                "id": e.id,
                "fecha": str(e.fecha),
                "destinatario": e.destinatario,
                "estado": e.estado,
                "motivo": e.motivo,
                "error_detalle": (e.error_detalle or "")[:500],
                "whatsapp_message_id": e.whatsapp_message_id,
            }
            for e in recientes
        ],
    }


# ---------------------------------------------------------------------------
# Envío con plantilla aprobada
# ---------------------------------------------------------------------------
def _orden_variables(db: Session, fila: PlantillaMeta, usuario_id) -> list[str]:
    """Orden de variables para mapear {{1}}..{{n}} a los datos del contexto."""
    query = (
        db.query(PlantillaMetaVinculo)
        .join(
            PlantillaMensaje,
            PlantillaMetaVinculo.plantilla_id == PlantillaMensaje.id,
        )
        .filter(PlantillaMetaVinculo.plantilla_meta_id == fila.id)
    )
    if usuario_id is not None:
        query = query.filter(
            or_(
                PlantillaMetaVinculo.usuario_id == usuario_id,
                PlantillaMensaje.usuario_id == usuario_id,
            )
        )
    vinculo = query.order_by(PlantillaMetaVinculo.id.desc()).first()
    if vinculo:
        interna = (
            db.query(PlantillaMensaje)
            .filter(PlantillaMensaje.id == vinculo.plantilla_id)
            .first()
        )
        if interna:
            return _orden_de_cuerpo(interna.cuerpo)
    propia = (
        aplicar_filtro_usuario(db.query(PlantillaMensaje), PlantillaMensaje)
        .filter(PlantillaMensaje.clave == fila.name, PlantillaMensaje.canal == "whatsapp")
        .first()
    )
    if propia:
        return _orden_de_cuerpo(propia.cuerpo)
    for defecto in PLANTILLAS_POR_DEFECTO:
        if defecto.get("clave") == fila.name and defecto.get("canal") == "whatsapp":
            return _orden_de_cuerpo(defecto.get("cuerpo") or "")
    return []


def _cuota_objetivo(
    db: Session, cliente_id: int, cuota_id: int | None
) -> tuple[PrestamoCuota | None, Prestamo | None]:
    if cuota_id is not None:
        cuota = (
            aplicar_filtro_usuario(db.query(PrestamoCuota), PrestamoCuota)
            .filter(PrestamoCuota.id == cuota_id)
            .first()
        )
        if not cuota or cuota.prestamo is None or cuota.prestamo.cliente_id != cliente_id:
            raise HTTPException(
                status_code=404, detail="Cuota no encontrada para este cliente."
            )
        return cuota, cuota.prestamo
    cuota = (
        db.query(PrestamoCuota)
        .join(Prestamo, PrestamoCuota.prestamo_id == Prestamo.id)
        .filter(
            Prestamo.cliente_id == cliente_id,
            PrestamoCuota.estado.in_(("pendiente", "vencido", "parcial", "prorrogada")),
        )
    )
    uid = usuario_actual_id.get()
    if usuario_actual_rol.get() != "admin" and uid is not None:
        cuota = cuota.filter(Prestamo.usuario_id == uid)
    cuota = cuota.order_by(PrestamoCuota.fecha_vencimiento.asc()).first()
    return cuota, (cuota.prestamo if cuota else None)


def enviar_plantilla(
    db: Session,
    meta_template_id: str,
    cliente_id: int,
    cuota_id: int | None = None,
    parametros: list[str] | None = None,
    forzar: bool = False,
) -> dict:
    """Envía un mensaje `type=template` con una plantilla aprobada de Meta.

    Valida el estado real en Meta (solo APPROVED), el consentimiento del
    cliente, completa los parámetros con datos del préstamo/cuota y registra
    el resultado en `envios_mensaje` (el webhook actualiza los estados).
    """
    from app.services.whatsapp import _telefono_limpio

    uid = usuario_actual_id.get()
    creds = _credenciales(db, uid)
    if not creds["access_token"] or not creds["phone_number_id"]:
        raise HTTPException(
            status_code=400,
            detail=(
                "WhatsApp Cloud API no configurada: defina WHATSAPP_ACCESS_TOKEN y "
                "WHATSAPP_PHONE_NUMBER_ID (o las credenciales del prestamista)."
            ),
        )

    fila = _obtener_desde_meta(db, meta_template_id, uid)
    estado = (fila.status or "").upper()
    if estado != "APPROVED":
        raise HTTPException(
            status_code=400,
            detail=(
                f"La plantilla '{fila.name}' no está habilitada en Meta "
                f"(estado: {estado or 'desconocido'})."
            ),
        )
    n_params, texto_body = _parametros_body(_componentes(fila))

    cliente = (
        aplicar_filtro_usuario(db.query(Cliente), Cliente)
        .filter(Cliente.id == cliente_id)
        .first()
    )
    if not cliente:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")
    if (cliente.estado or "activo") != "activo":
        raise HTTPException(
            status_code=400,
            detail="El cliente está inactivo; no se envían notificaciones.",
        )
    if cliente.acepta_notificaciones is False:
        raise HTTPException(
            status_code=400,
            detail="El cliente no acepta notificaciones (opt-out registrado).",
        )
    telefono = _telefono_limpio(cliente.telefono or "")
    if not telefono:
        raise HTTPException(
            status_code=400,
            detail="El cliente no tiene número telefónico registrado.",
        )

    cuota, prestamo = _cuota_objetivo(db, cliente.id, cuota_id)
    if cuota and prestamo:
        from app.services.recordatorios import _contexto as contexto_cuota

        contexto = contexto_cuota(cuota, prestamo, cliente, date.today())
    else:
        contexto = {
            "cliente_nombre": cliente.nombre or "",
            "cliente_documento": cliente.cedula or "",
            "cliente_telefono": cliente.telefono or "",
            "cliente_direccion": cliente.direccion or "",
        }
    from app.services.plantillas import _contexto_extendido

    contexto = _contexto_extendido(db, contexto)

    plantilla_id = _vinculo_de(db, fila.id, uid)
    if parametros is not None:
        valores = [str(p) for p in parametros]
        if len(valores) != n_params:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"La plantilla '{fila.name}' requiere {n_params} parámetro(s); "
                    f"se recibieron {len(valores)}."
                ),
            )
    else:
        orden = _orden_variables(db, fila, uid)
        if len(orden) != n_params:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"La plantilla '{fila.name}' requiere {n_params} parámetro(s) y no "
                    "hay un mapeo configurado. Vincula una plantilla interna o envía "
                    "'parametros' explícitos."
                ),
            )
        valores = [str(contexto.get(var, "") or "") for var in orden]
    if any(not valor.strip() for valor in valores):
        raise HTTPException(
            status_code=400,
            detail="Faltan valores para completar los parámetros de la plantilla.",
        )

    dedupe = (
        f"plantilla_meta:{fila.meta_template_id or meta_template_id}:{cliente.id}:"
        f"{cuota.id if cuota else '-'}:{date.today().isoformat()}"
    )
    from app.services.eventos_mensajeria import _dedupe

    if not forzar and _dedupe(db, dedupe):
        return {
            "estado": "omitido",
            "motivo": "Evento ya notificado hoy",
            "modo": creds["modo"],
            "destinatario": telefono,
            "plantilla": fila.name,
        }

    componentes_envio = []
    if valores:
        componentes_envio = [
            {
                "type": "body",
                "parameters": [{"type": "text", "text": v} for v in valores],
            }
        ]
    payload = {
        "messaging_product": "whatsapp",
        "to": telefono,
        "type": "template",
        "template": {
            "name": fila.name,
            "language": {"code": fila.language},
        },
    }
    if componentes_envio:
        payload["template"]["components"] = componentes_envio

    cuerpo_preview = _preview(texto_body, valores)
    try:
        respuesta = _http(
            "POST",
            f"{_API_BASE}/{creds['phone_number_id']}/messages",
            headers={
                **_headers(creds["access_token"]),
                "Content-Type": "application/json",
            },
            json=payload,
        )
    except HTTPException as exc:
        detalle = str(exc.detail)
        registrar_envio(
            db,
            "whatsapp",
            telefono,
            f"Plantilla Meta: {fila.name}",
            cuerpo_preview,
            "fallido",
            detalle[:255],
            plantilla_id,
            dedupe_clave=dedupe,
            usuario_id=uid,
            cliente_id=cliente.id,
            error_detalle=detalle[:4000],
            meta_plantilla_id=fila.id,
        )
        return {
            "estado": "fallido",
            "motivo": detalle[:255],
            "modo": creds["modo"],
            "destinatario": telefono,
            "plantilla": fila.name,
            "meta_template_id": fila.meta_template_id,
        }

    mensajes = respuesta.get("messages") or [{}]
    wamid = mensajes[0].get("id")
    registrar_envio(
        db,
        "whatsapp",
        telefono,
        f"Plantilla Meta: {fila.name}",
        cuerpo_preview,
        "enviado",
        None,
        plantilla_id,
        dedupe_clave=dedupe,
        usuario_id=uid,
        cliente_id=cliente.id,
        respuesta_proveedor=json.dumps(respuesta, ensure_ascii=False)[:2000],
        whatsapp_message_id=wamid,
        meta_plantilla_id=fila.id,
    )
    return {
        "estado": "enviado",
        "motivo": None,
        "modo": creds["modo"],
        "destinatario": telefono,
        "whatsapp_message_id": wamid,
        "plantilla": fila.name,
        "meta_template_id": fila.meta_template_id,
    }
