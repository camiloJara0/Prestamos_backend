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
import threading
from datetime import date, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import and_, exists, func, or_
from sqlalchemy.orm import Session

from app.core.context import usuario_actual_id, usuario_actual_rol
from app.models.models import (
    Cliente,
    EnvioMensaje,
    PlantillaMensaje,
    PlantillaMeta,
    PlantillaMetaVinculo,
    Prestamo,
    PrestamoCuota,
    Usuario,
)
from app.services import plantillas as plantillas_service
from app.services.plantillas import (
    META_PLANTILLAS_PREDETERMINADAS,
    PLANTILLAS_POR_DEFECTO,
    VARIABLES_CONOCIDAS,
    es_meta_plantilla_fija,
    es_plantilla_fija,
    registrar_envio,
)

_WABA_FIJAS = "corporativo"
_VINCULACION_LOCK = threading.Lock()

_API_BASE = "https://graph.facebook.com/v21.0"
_CAMPOS_META = (
    "id,name,language,status,category,components,rejected_reason,quality_score"
)
_VARIABLE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
_PLACEHOLDER = re.compile(r"\{\{\s*(\d+)\s*\}\}")


# ---------------------------------------------------------------------------
# Credenciales y cliente HTTP de Meta
# ---------------------------------------------------------------------------
def _waba_valido(valor) -> str:
    texto = str(valor or "").strip()
    return texto if texto.isdigit() else ""


def _credenciales_corporativas() -> dict:
    return {
        "access_token": (os.getenv("WHATSAPP_ACCESS_TOKEN") or "").strip(),
        "phone_number_id": (os.getenv("WHATSAPP_PHONE_NUMBER_ID") or "").strip(),
        "waba_id": _waba_valido(os.getenv("WHATSAPP_BUSINESS_ACCOUNT_ID")),
        "modo": "corporativo",
    }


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
        corporativas = _credenciales_corporativas()
        return corporativas
    return {
        "access_token": (token or "").strip(),
        "phone_number_id": (phone or "").strip(),
        "waba_id": _waba_valido(waba),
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


def _encabezado(components) -> dict | None:
    return next(
        (c for c in components or [] if str(c.get("type", "")).upper() == "HEADER"),
        None,
    )


def _formato_encabezado(components) -> str:
    header = _encabezado(components)
    return str((header or {}).get("format") or "").upper()


def _subir_documento(creds: dict, documento: bytes, nombre_archivo: str) -> str:
    """Sube el PDF a Meta y devuelve su media_id para el encabezado DOCUMENT."""
    phone_id = creds.get("phone_number_id")
    if not phone_id:
        raise HTTPException(
            status_code=400,
            detail="WhatsApp Cloud API no configurada: falta phone_number_id para subir el documento.",
        )
    respuesta = _http(
        "POST",
        f"{_API_BASE}/{phone_id}/media",
        headers=_headers(creds["access_token"]),
        files={"file": (nombre_archivo or "documento.pdf", documento, "application/pdf")},
        data={"messaging_product": "whatsapp", "type": "document"},
    )
    media_id = str(respuesta.get("id") or "").strip()
    if not media_id:
        raise HTTPException(
            status_code=502,
            detail="Meta no devolvió el identificador del documento adjunto.",
        )
    return media_id


def _contar_parametros(components) -> int:
    body = next(
        (c for c in components or [] if str(c.get("type", "")).upper() == "BODY"),
        None,
    )
    texto = str((body or {}).get("text") or "")
    orden = _orden_de_cuerpo(texto)
    if not orden:
        return 0
    if all(nombre.isdigit() for nombre in orden):
        return max(int(nombre) for nombre in orden)
    return len(orden)


def _detalle_parametros_body(
    components,
) -> tuple[int, str, str, list[str]]:
    """Devuelve (n parámetros, cuerpo, formato, nombres) del componente BODY.

    Meta admite plantillas POSITIONAL (`{{1}}`, `{{2}}`...) y NAMED
    (`{{cliente_nombre}}`, ...). Aquí se detecta el formato desde el cuerpo
    para enviar el payload correcto en cada caso.
    """
    body = next(
        (c for c in components or [] if str(c.get("type", "")).upper() == "BODY"),
        None,
    )
    texto = str((body or {}).get("text") or "")
    orden = _orden_de_cuerpo(texto)
    if not orden:
        return 0, texto, "positional", []
    if all(nombre.isdigit() for nombre in orden):
        numeros = sorted({int(nombre) for nombre in orden})
        n = max(numeros)
        if numeros != list(range(1, n + 1)):
            raise HTTPException(
                status_code=400,
                detail=(
                    "La plantilla de Meta tiene parámetros no consecutivos; "
                    "no es compatible con el envío automático."
                ),
            )
        return n, texto, "positional", []
    if any(nombre.isdigit() for nombre in orden):
        raise HTTPException(
            status_code=400,
            detail=(
                "La plantilla de Meta mezcla parámetros posicionales y con "
                "nombre; no es compatible con el envío automático."
            ),
        )
    return len(orden), texto, "named", orden


def _parametros_body(components) -> tuple[int, str]:
    """Valida la estructura de la plantilla y devuelve (n parámetros, cuerpo)."""
    n, texto, _, _ = _detalle_parametros_body(components)
    header = _encabezado(components)
    if header:
        formato = str(header.get("format", "")).upper()
        if formato in ("IMAGE", "VIDEO"):
            raise HTTPException(
                status_code=400,
                detail=(
                    "La plantilla usa un encabezado multimedia distinto de DOCUMENT; "
                    "no soportado para comprobantes PDF."
                ),
            )
        if formato == "DOCUMENT":
            return n, texto
        if _VARIABLE.search(str(header.get("text") or "")):
            raise HTTPException(
                status_code=400,
                detail="La plantilla requiere parámetros de encabezado; no soportado.",
            )
    for comp in components or []:
        if str(comp.get("type", "")).upper() == "BUTTONS":
            for boton in comp.get("buttons") or []:
                if _VARIABLE.search(str(boton.get("url") or "")):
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


def _preview(
    texto_body: str,
    valores: list[str],
    formato: str = "positional",
    nombres: list[str] | None = None,
) -> str:
    if formato == "named" and nombres:
        mapa = {
            nombre: (valores[i] if i < len(valores) else "")
            for i, nombre in enumerate(nombres)
        }

        def _reemplazar_nombre(match: re.Match) -> str:
            return mapa.get(match.group(1), match.group(0))

        return _VARIABLE.sub(_reemplazar_nombre, texto_body or "")[:4000]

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
    header_formato = _formato_encabezado(_componentes(fila))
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
        "fija": es_meta_plantilla_fija(fila.meta_template_id),
        "header_formato": header_formato or None,
        "adjunto_documento": header_formato == "DOCUMENT",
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
        fija = es_meta_plantilla_fija(fila.meta_template_id)
        vinculo_propio = False
        if uid is not None:
            vinculo_propio = db.query(
                exists().where(
                    and_(
                        PlantillaMetaVinculo.plantilla_meta_id == fila.id,
                        PlantillaMensaje.id == PlantillaMetaVinculo.plantilla_id,
                        PlantillaMensaje.usuario_id == uid,
                    )
                )
            ).scalar()
        if not (propio or compartida or fija or vinculo_propio):
            raise HTTPException(status_code=404, detail="Plantilla de Meta no encontrada.")
    return fila


def _verificar_edicion(fila: PlantillaMeta) -> None:
    if es_meta_plantilla_fija(fila.meta_template_id):
        raise HTTPException(
            status_code=400,
            detail=(
                "Las plantillas predeterminadas de WhatsApp están bloqueadas "
                "durante la etapa de pruebas."
            ),
        )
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
    db: Session, meta_template_id: str, usuario_id=None, corporativo: bool = False
) -> PlantillaMeta:
    """Consulta la plantilla en Meta (estado real) y actualiza la copia local."""
    es_fija = es_meta_plantilla_fija(meta_template_id)
    creds = (
        _credenciales_corporativas()
        if (corporativo or es_fija)
        else _credenciales(db, usuario_id)
    )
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
    if es_fija or corporativo:
        waba = _WABA_FIJAS
    else:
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


def vincular_fijas(
    db: Session,
    usuario_ids: list[int] | None = None,
    refrescar: bool = False,
) -> dict:
    """Vincula las plantillas predeterminadas con sus IDs oficiales de Meta."""
    if usuario_ids is None:
        usuario_ids = [
            uid
            for (uid,) in (
                db.query(Usuario.id)
                .filter(Usuario.rol == "prestamista", Usuario.estado == "activo")
                .order_by(Usuario.id.asc())
                .all()
            )
        ]
    else:
        usuario_ids = sorted({int(uid) for uid in usuario_ids if uid is not None})

    resumen = {
        "usuarios": len(usuario_ids),
        "vinculadas": 0,
        "errores": [],
        "plantillas": {},
    }
    creds = _credenciales_corporativas()
    if not creds["access_token"]:
        resumen["errores"].append(
            "Falta WHATSAPP_ACCESS_TOKEN para consultar las plantillas de Meta."
        )
        return resumen

    metas: dict[str, PlantillaMeta] = {}
    for clave, meta_id in META_PLANTILLAS_PREDETERMINADAS.items():
        fila = (
            db.query(PlantillaMeta)
            .filter(PlantillaMeta.meta_template_id == str(meta_id))
            .first()
        )
        if fila is None or refrescar:
            try:
                fila = _obtener_desde_meta(
                    db, str(meta_id), corporativo=True
                )
            except HTTPException as exc:
                resumen["errores"].append(f"{clave}: {exc.detail}")
                if fila is None:
                    continue
        metas[clave] = fila
        resumen["plantillas"][clave] = {
            "meta_template_id": fila.meta_template_id,
            "name": fila.name,
            "language": fila.language,
            "status": fila.status,
            "fija": True,
        }

    for uid in usuario_ids:
        try:
            plantillas_service.sembrar_plantillas_base(db, uid)
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            resumen["errores"].append(
                f"usuario {uid}: no se pudieron preparar las plantillas ({type(exc).__name__})"
            )
            continue
        for clave, fila in metas.items():
            interna = (
                db.query(PlantillaMensaje)
                .filter(
                    PlantillaMensaje.usuario_id == uid,
                    PlantillaMensaje.canal == "whatsapp",
                    PlantillaMensaje.clave == clave,
                )
                .first()
            )
            if not interna:
                resumen["errores"].append(
                    f"usuario {uid}: falta la plantilla interna '{clave}'."
                )
                continue
            vinculo = (
                db.query(PlantillaMetaVinculo)
                .filter(PlantillaMetaVinculo.plantilla_id == interna.id)
                .first()
            )
            if vinculo and vinculo.plantilla_meta_id == fila.id and vinculo.usuario_id == uid:
                continue
            _vincular(db, fila, interna.id, uid)
            resumen["vinculadas"] += 1
    return resumen


def vincular_fijas_en_segundo_plano(usuario_ids: list[int] | None = None) -> None:
    def _ejecutar() -> None:
        with _VINCULACION_LOCK:
            from app.db.database import SessionLocal

            db = SessionLocal()
            try:
                vincular_fijas(db, usuario_ids=usuario_ids)
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                print(
                    "[WhatsApp] No se pudo completar la vinculación de plantillas fijas:",
                    type(exc).__name__,
                )
            finally:
                db.close()

    threading.Thread(
        target=_ejecutar, daemon=True, name="whatsapp-vincular-fijas"
    ).start()


def listar(db: Session) -> list[dict]:
    """Plantillas del WABA del prestamista (o todas para admin)."""
    uid = usuario_actual_id.get()
    creds = _credenciales(db, uid)
    query = db.query(PlantillaMeta)
    if usuario_actual_rol.get() != "admin":
        filtros = []
        if uid is not None:
            filtros.append(PlantillaMeta.usuario_id == uid)
            filtros.append(
                exists().where(
                    and_(
                        PlantillaMetaVinculo.plantilla_meta_id == PlantillaMeta.id,
                        PlantillaMensaje.id == PlantillaMetaVinculo.plantilla_id,
                        PlantillaMensaje.usuario_id == uid,
                    )
                )
            )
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
    if plantillas_service.es_plantilla_fija(plantilla):
        raise HTTPException(
            status_code=400,
            detail="Las plantillas predeterminadas de WhatsApp ya están vinculadas a Meta.",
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
    componentes = []
    if getattr(plantilla, "adjunto", None) == "comprobante_pago":
        header = {"type": "HEADER", "format": "DOCUMENT"}
        header_handle = (
            getattr(datos, "header_handle", None)
            or os.getenv("WHATSAPP_META_HEADER_HANDLE_COMPROBANTE_PAGO")
            or ""
        ).strip()
        if header_handle:
            header["example"] = {"header_handle": [header_handle]}
        componentes.append(header)
    componente_cuerpo = {"type": "BODY", "text": texto}
    if orden:
        componente_cuerpo["example"] = {
            "body_text": [[VARIABLES_CONOCIDAS.get(var, "ejemplo") for var in orden]]
        }
    componentes.append(componente_cuerpo)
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
def _clave_fija_por_meta(meta_template_id) -> str | None:
    meta_id = str(meta_template_id or "").strip()
    for clave, valor in META_PLANTILLAS_PREDETERMINADAS.items():
        if str(valor) == meta_id:
            return clave
    return None


def _telefono_clave_ventana(telefono: str) -> str:
    digitos = "".join(c for c in (telefono or "") if c.isdigit())
    return digitos[-10:] if len(digitos) > 10 else digitos


def estado_ventana_24h(
    db: Session,
    usuario_id: int | None,
    telefono: str,
    ahora: datetime | None = None,
) -> dict:
    """Estado de la ventana de conversación de 24 h para un cliente.

    La ventana se cuenta desde el último mensaje entrante del cliente hacia
    el mismo prestamista. Sin entrante reciente no se permite texto libre ni
    documentos; solo plantillas aprobadas.
    """
    clave = _telefono_clave_ventana(telefono)
    momento = ahora or datetime.utcnow()
    if not clave:
        return {
            "abierta": False,
            "telefono": "",
            "ultimo_entrante": None,
            "expira_en": None,
            "restante_segundos": 0,
        }
    ultimo = None
    if usuario_id is not None:
        ultimo = (
            db.query(EnvioMensaje.fecha)
            .filter(
                EnvioMensaje.canal == "whatsapp",
                EnvioMensaje.estado == "recibido",
                EnvioMensaje.usuario_id == usuario_id,
                EnvioMensaje.destinatario.like(f"%{clave}"),
            )
            .order_by(EnvioMensaje.fecha.desc(), EnvioMensaje.id.desc())
            .first()
        )
    if ultimo:
        ultimo = ultimo[0]
    expira = ultimo + timedelta(hours=24) if ultimo else None
    abierta = bool(expira and momento <= expira)
    restante = (
        max(0, int((expira - momento).total_seconds())) if abierta and expira else 0
    )
    return {
        "abierta": abierta,
        "telefono": clave,
        "ultimo_entrante": ultimo.isoformat() if ultimo else None,
        "expira_en": expira.isoformat() if expira else None,
        "restante_segundos": restante,
    }


def validar_ventana_24h(
    db: Session,
    usuario_id: int | None,
    telefono: str,
    ahora: datetime | None = None,
) -> dict:
    estado = estado_ventana_24h(db, usuario_id, telefono, ahora=ahora)
    if not estado["abierta"]:
        raise HTTPException(
            status_code=400,
            detail=(
                "Fuera de la ventana de 24 h de WhatsApp: solo es posible enviar "
                "plantillas aprobadas por Meta."
            ),
        )
    return estado


def _orden_variables(
    db: Session,
    fila: PlantillaMeta,
    usuario_id,
    plantilla_id: int | None = None,
) -> list[str]:
    """Orden de variables para mapear {{1}}..{{n}} a los datos del contexto."""
    if plantilla_id is not None:
        q = db.query(PlantillaMensaje).filter(PlantillaMensaje.id == plantilla_id)
        if usuario_id is not None:
            q = q.filter(
                or_(
                    PlantillaMensaje.usuario_id == usuario_id,
                    PlantillaMensaje.usuario_id.is_(None),
                )
            )
        interna = q.first()
        if interna:
            return _orden_de_cuerpo(interna.cuerpo)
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
    propia_q = db.query(PlantillaMensaje).filter(
        PlantillaMensaje.clave == fila.name, PlantillaMensaje.canal == "whatsapp"
    )
    if usuario_id is not None:
        propia_q = propia_q.filter(
            or_(
                PlantillaMensaje.usuario_id == usuario_id,
                PlantillaMensaje.usuario_id.is_(None),
            )
        )
    propia = propia_q.first()
    if propia:
        return _orden_de_cuerpo(propia.cuerpo)
    for defecto in PLANTILLAS_POR_DEFECTO:
        if defecto.get("clave") == fila.name and defecto.get("canal") == "whatsapp":
            return _orden_de_cuerpo(defecto.get("cuerpo") or "")
    return []


def _cuota_objetivo(
    db: Session,
    cliente_id: int,
    cuota_id: int | None,
    usuario_id: int | None = None,
) -> tuple[PrestamoCuota | None, Prestamo | None]:
    if cuota_id is not None:
        query = (
            db.query(PrestamoCuota)
            .join(Prestamo, PrestamoCuota.prestamo_id == Prestamo.id)
            .filter(
                PrestamoCuota.id == cuota_id,
                Prestamo.cliente_id == cliente_id,
            )
        )
        if usuario_id is not None:
            query = query.filter(
                or_(
                    Prestamo.usuario_id == usuario_id,
                    Prestamo.usuario_id.is_(None),
                )
            )
        cuota = query.first()
        if not cuota or cuota.prestamo is None or cuota.prestamo.cliente_id != cliente_id:
            raise HTTPException(
                status_code=404, detail="Cuota no encontrada para este cliente."
            )
        return cuota, cuota.prestamo
    query = (
        db.query(PrestamoCuota)
        .join(Prestamo, PrestamoCuota.prestamo_id == Prestamo.id)
        .filter(
            Prestamo.cliente_id == cliente_id,
            PrestamoCuota.estado.in_(("pendiente", "vencido", "parcial", "prorrogada")),
        )
    )
    if usuario_id is not None:
        query = query.filter(
            or_(
                Prestamo.usuario_id == usuario_id,
                Prestamo.usuario_id.is_(None),
            )
        )
    cuota = query.order_by(PrestamoCuota.fecha_vencimiento.asc()).first()
    return cuota, (cuota.prestamo if cuota else None)


def _plantilla_interna_envio(
    db: Session,
    *,
    usuario_id: int | None,
    clave: str | None = None,
    plantilla_id: int | None = None,
    exigir_activa: bool = True,
) -> PlantillaMensaje | None:
    if plantilla_id is not None:
        query = db.query(PlantillaMensaje).filter(PlantillaMensaje.id == plantilla_id)
        if usuario_id is not None:
            query = query.filter(
                or_(
                    PlantillaMensaje.usuario_id == usuario_id,
                    PlantillaMensaje.usuario_id.is_(None),
                )
            )
        fila = query.first()
    elif clave:
        fila = None
        if usuario_id is not None:
            fila = (
                db.query(PlantillaMensaje)
                .filter(
                    PlantillaMensaje.usuario_id == usuario_id,
                    PlantillaMensaje.canal == "whatsapp",
                    PlantillaMensaje.clave == clave,
                )
                .first()
            )
        if fila is None:
            fila = (
                db.query(PlantillaMensaje)
                .filter(
                    PlantillaMensaje.usuario_id.is_(None),
                    PlantillaMensaje.canal == "whatsapp",
                    PlantillaMensaje.clave == clave,
                )
                .first()
            )
    else:
        fila = None
    if fila is None:
        return None
    if exigir_activa and not fila.activa:
        raise HTTPException(
            status_code=400,
            detail=f"La plantilla '{fila.clave}' está inactiva",
        )
    return fila


def _meta_vinculada_a_plantilla(
    db: Session, plantilla_id: int
) -> tuple[PlantillaMeta | None, PlantillaMetaVinculo | None]:
    vinculo = (
        db.query(PlantillaMetaVinculo)
        .filter(PlantillaMetaVinculo.plantilla_id == plantilla_id)
        .first()
    )
    if not vinculo:
        return None, None
    fila = (
        db.query(PlantillaMeta)
        .filter(PlantillaMeta.id == vinculo.plantilla_meta_id)
        .first()
    )
    if not fila:
        return None, None
    return fila, vinculo


def _contexto_envio(
    db: Session,
    cliente: Cliente,
    cuota: PrestamoCuota | None,
    prestamo: Prestamo | None,
    contexto_extra: dict | None = None,
) -> dict:
    from app.services.plantillas import _contexto_extendido

    base = {
        "nombre": (cliente.nombre or "").split()[0] if cliente.nombre else "cliente",
        "cliente_nombre": cliente.nombre or "",
        "cliente_documento": cliente.cedula or "",
        "cliente_telefono": cliente.telefono or "",
        "cliente_direccion": cliente.direccion or "",
    }
    if cuota is not None and prestamo is not None:
        from app.services.recordatorios import _contexto as contexto_cuota

        base.update(contexto_cuota(cuota, prestamo, cliente, date.today()))
    if contexto_extra:
        base.update(contexto_extra)
    return _contexto_extendido(db, base)


def _credenciales_envio(
    db: Session, usuario_id: int | None, es_fija: bool, simular: bool
) -> dict:
    if es_fija:
        creds = _credenciales_corporativas()
        creds = {**creds, "modo": "corporativo"}
        if not simular and (not creds["access_token"] or not creds["phone_number_id"]):
            raise HTTPException(
                status_code=400,
                detail=(
                    "WhatsApp Cloud API corporativa no configurada: faltan "
                    "WHATSAPP_ACCESS_TOKEN o WHATSAPP_PHONE_NUMBER_ID."
                ),
            )
        return creds
    creds = _credenciales(db, usuario_id)
    if not simular and (not creds["access_token"] or not creds["phone_number_id"]):
        raise HTTPException(
            status_code=400,
            detail=(
                "WhatsApp Cloud API no configurada: defina WHATSAPP_ACCESS_TOKEN y "
                "WHATSAPP_PHONE_NUMBER_ID (o las credenciales del prestamista)."
            ),
        )
    return creds


def _registrar_intento_plantilla(
    db: Session,
    *,
    fila: PlantillaMeta | None,
    plantilla: PlantillaMensaje | None,
    telefono: str,
    asunto: str | None,
    cuerpo: str,
    estado: str,
    motivo: str | None,
    usuario_id: int | None,
    cliente_id: int | None,
    dedupe_clave: str | None,
    error_detalle: str | None = None,
    respuesta_proveedor: str | None = None,
    whatsapp_message_id: str | None = None,
) -> EnvioMensaje:
    return registrar_envio(
        db,
        "whatsapp",
        telefono or "(sin destinatario)",
        asunto or (f"Plantilla Meta: {fila.name}" if fila else "Plantilla Meta"),
        cuerpo,
        estado,
        motivo,
        plantilla.id if plantilla else None,
        dedupe_clave=dedupe_clave,
        usuario_id=usuario_id,
        cliente_id=cliente_id,
        error_detalle=error_detalle,
        respuesta_proveedor=respuesta_proveedor,
        whatsapp_message_id=whatsapp_message_id,
        meta_plantilla_id=fila.id if fila else None,
    )


def _resolver_objetivo_plantilla(
    db: Session,
    *,
    usuario_id: int | None,
    meta_template_id: str | None = None,
    clave: str | None = None,
    plantilla_id: int | None = None,
) -> tuple[PlantillaMeta | None, PlantillaMensaje | None, str]:
    if meta_template_id is not None:
        meta_id = str(meta_template_id).strip()
        if not meta_id:
            raise HTTPException(
                status_code=400,
                detail="El ID de plantilla de Meta es obligatorio.",
            )
        interna = None
        if plantilla_id is not None or clave:
            interna = _plantilla_interna_envio(
                db,
                usuario_id=usuario_id,
                clave=clave,
                plantilla_id=plantilla_id,
                exigir_activa=True,
            )
            if interna is None:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"No se encontró la plantilla interna '{clave or plantilla_id}' "
                        "del usuario."
                    ),
                )
        fila = (
            db.query(PlantillaMeta)
            .filter(PlantillaMeta.meta_template_id == meta_id)
            .first()
        )
        if interna is None:
            clave_candidata = (
                clave
                or _clave_fija_por_meta(meta_id)
                or ((fila.name or "").strip() if fila else "")
            )
            if clave_candidata:
                interna = _plantilla_interna_envio(
                    db,
                    usuario_id=usuario_id,
                    clave=clave_candidata,
                    exigir_activa=False,
                )
        return fila, interna, meta_id

    if not clave and plantilla_id is None:
        raise HTTPException(
            status_code=400,
            detail="Debe indicar la plantilla interna o el ID de plantilla de Meta.",
        )
    interna = _plantilla_interna_envio(
        db,
        usuario_id=usuario_id,
        clave=clave,
        plantilla_id=plantilla_id,
        exigir_activa=True,
    )
    if interna is None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"No se encontró la plantilla interna '{clave or plantilla_id}' "
                "para el prestamista."
            ),
        )
    fila, _ = _meta_vinculada_a_plantilla(db, interna.id)
    if fila is None and es_plantilla_fija(interna):
        resumen = vincular_fijas(db, usuario_ids=[usuario_id], refrescar=False)
        fila, _ = _meta_vinculada_a_plantilla(db, interna.id)
        if fila is None:
            detalle = (
                resumen["errores"][0]
                if resumen.get("errores")
                else "no se pudo consultar Meta"
            )
            raise HTTPException(
                status_code=400,
                detail=(
                    f"No se pudo vincular la plantilla '{interna.clave}' con Meta: "
                    f"{detalle}"
                ),
            )
    if fila is None:
        candidatos = (
            db.query(PlantillaMeta)
            .filter(PlantillaMeta.name == interna.clave)
            .order_by(PlantillaMeta.id.desc())
            .all()
        )
        if usuario_id is not None:
            try:
                waba_usuario = _credenciales(db, usuario_id).get("waba_id") or ""
            except Exception:  # noqa: BLE001
                waba_usuario = ""
            candidatos = [
                item
                for item in candidatos
                if item.usuario_id == usuario_id
                or (waba_usuario and item.waba_id == waba_usuario)
                or es_meta_plantilla_fija(item.meta_template_id)
            ]
        if candidatos:
            candidatos.sort(
                key=lambda item: (
                    0 if str(item.status or "").upper() == "APPROVED" else 1,
                    0 if str(item.language or "").lower().startswith("es") else 1,
                )
            )
            fila = candidatos[0]
            _vincular(db, fila, interna.id, usuario_id)
    if fila is None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"La plantilla '{interna.clave}' no está vinculada a una plantilla "
                "aprobada de Meta."
            ),
        )
    meta_id = (fila.meta_template_id or "").strip()
    if not meta_id:
        raise HTTPException(
            status_code=400,
            detail=(
                f"La plantilla '{interna.clave}' no tiene ID de plantilla de Meta; "
                "sincroniza el catálogo."
            ),
        )
    return fila, interna, meta_id


def enviar_plantilla(
    db: Session,
    meta_template_id: str | None,
    cliente_id: int | None,
    cuota_id: int | None = None,
    parametros: list[str] | None = None,
    forzar: bool = False,
    *,
    usuario_id: int | None = None,
    clave: str | None = None,
    plantilla_id: int | None = None,
    contexto: dict | None = None,
    dedupe_clave: str | None = None,
    destinatario: str | None = None,
    asunto: str | None = None,
    simular: bool = False,
    pago_id: int | None = None,
    documento: bytes | None = None,
    nombre_archivo: str | None = None,
) -> dict:
    """Envía un mensaje `type=template` con una plantilla aprobada de Meta.

    Valida el estado real en Meta (solo APPROVED), el consentimiento del
    cliente, completa los parámetros con datos del préstamo/cuota y registra
    el resultado en `envios_mensaje` (el webhook actualiza los estados).
    Es el punto único para envíos proactivos; `simular=True` solo registra el
    resultado del proveedor piloto sin llamar a Meta.
    """
    from app.services.whatsapp import _telefono_limpio

    if cliente_id is None:
        raise HTTPException(
            status_code=400,
            detail="cliente_id es obligatorio para enviar una plantilla de WhatsApp.",
        )
    cliente = db.query(Cliente).filter(Cliente.id == cliente_id).first()
    if not cliente:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")

    uid = usuario_id
    if cliente.usuario_id is not None:
        if uid is not None and uid != cliente.usuario_id:
            raise HTTPException(
                status_code=403,
                detail="El cliente no pertenece al prestamista indicado.",
            )
        uid = cliente.usuario_id
    if uid is None:
        uid = usuario_actual_id.get()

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
    telefono = _telefono_limpio(destinatario or cliente.telefono or "")
    if not telefono:
        raise HTTPException(
            status_code=400,
            detail="El cliente no tiene número telefónico registrado.",
        )

    if documento is not None and not isinstance(documento, (bytes, bytearray)):
        if hasattr(documento, "getvalue"):
            documento = documento.getvalue()
        else:
            documento = bytes(documento)
    if isinstance(documento, bytearray):
        documento = bytes(documento)

    pago = None
    if pago_id is not None:
        from app.models.models import Pago

        pago = (
            db.query(Pago)
            .filter(Pago.id == pago_id, Pago.cliente_id == cliente.id)
            .first()
        )
        if not pago:
            raise HTTPException(
                status_code=404, detail="Pago no encontrado para este cliente."
            )
        if pago.estado_pago == "devuelto":
            raise HTTPException(
                status_code=400,
                detail="El pago está devuelto; no se puede enviar su comprobante.",
            )
        if cuota_id is None:
            cuota_id = pago.cuota_id
        if documento is None:
            from app.services.comprobante import generar_pdf_comprobante

            cuota_pdf = (
                db.query(PrestamoCuota)
                .filter(PrestamoCuota.id == pago.cuota_id)
                .first()
            )
            if not cuota_pdf:
                raise HTTPException(
                    status_code=404,
                    detail="La cuota asociada al pago no existe.",
                )
            pdf = generar_pdf_comprobante(db, cuota_pdf, pago)
            documento = pdf.getvalue()
        nombre_archivo = nombre_archivo or f"Comprobante_{pago.referencia_recibo}.pdf"
        base_contexto: dict = {}
        try:
            from app.services.comprobante_whatsapp import contexto_comprobante

            cuota_ctx = (
                db.query(PrestamoCuota)
                .filter(PrestamoCuota.id == pago.cuota_id)
                .first()
            )
            prestamo_ctx = (
                db.query(Prestamo).filter(Prestamo.id == pago.prestamo_id).first()
            )
            base_contexto = contexto_comprobante(
                db, pago, cuota_ctx, cliente, prestamo_ctx
            )
        except Exception:  # noqa: BLE001
            base_contexto = {}
        contexto = {**base_contexto, **(contexto or {})}

    cuota, prestamo = _cuota_objetivo(db, cliente.id, cuota_id, uid)
    fila, interna, meta_id = _resolver_objetivo_plantilla(
        db,
        usuario_id=uid,
        meta_template_id=meta_template_id,
        clave=clave,
        plantilla_id=plantilla_id,
    )
    es_fija = es_meta_plantilla_fija(meta_id)
    if simular:
        if fila is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    "La plantilla de Meta no está sincronizada localmente para "
                    "el envío simulado."
                ),
            )
    else:
        fila = _obtener_desde_meta(db, meta_id, uid)

    estado_meta = (fila.status or "").upper()
    if estado_meta != "APPROVED":
        raise HTTPException(
            status_code=400,
            detail=(
                f"La plantilla '{fila.name}' no está habilitada en Meta "
                f"(estado: {estado_meta or 'desconocido'})."
            ),
        )
    nombre = str(fila.name or "").strip()
    idioma = str(fila.language or "").strip()
    if not nombre or not idioma:
        raise HTTPException(
            status_code=400,
            detail="La plantilla de Meta no tiene nombre o idioma configurados.",
        )
    if es_fija:
        esperada = _clave_fija_por_meta(meta_id)
        if esperada and nombre != esperada:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"La plantilla de Meta '{nombre}' no coincide con la clave "
                    f"predeterminada '{esperada}'."
                ),
            )

    components_meta = _componentes(fila)
    n_params, texto_body, formato_body, nombres_body = _detalle_parametros_body(
        components_meta
    )
    header_meta = _encabezado(components_meta)
    formato_header = _formato_encabezado(components_meta)
    if header_meta and formato_header not in ("", "TEXT", "DOCUMENT"):
        raise HTTPException(
            status_code=400,
            detail=(
                f"La plantilla '{fila.name}' usa un encabezado multimedia no "
                "soportado; solo se admite DOCUMENT para el comprobante PDF."
            ),
        )
    if (
        header_meta
        and formato_header in ("", "TEXT")
        and _VARIABLE.search(str(header_meta.get("text") or ""))
    ):
        raise HTTPException(
            status_code=400,
            detail="La plantilla requiere parámetros de encabezado; no soportado.",
        )
    if formato_header == "DOCUMENT":
        if not documento:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"La plantilla '{fila.name}' requiere el documento PDF adjunto "
                    "del comprobante."
                ),
            )
    elif documento is not None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"La plantilla '{fila.name}' no tiene encabezado DOCUMENT; "
                "no se puede adjuntar el PDF."
            ),
        )
    contexto_envio = _contexto_envio(db, cliente, cuota, prestamo, contexto)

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
    elif n_params == 0:
        valores = []
    elif formato_body == "named":
        valores = []
        faltantes: list[str] = []
        for nombre_param in nombres_body:
            valor = contexto_envio.get(nombre_param)
            texto_valor = "" if valor is None else str(valor)
            if not texto_valor.strip():
                faltantes.append(nombre_param)
            valores.append(texto_valor)
        if faltantes:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Faltan valores para los parámetros de '{fila.name}': "
                    f"{', '.join(faltantes)}."
                ),
            )
    else:
        orden = _orden_variables(
            db, fila, uid, interna.id if interna is not None else None
        )
        if len(orden) != n_params:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"La plantilla '{fila.name}' requiere {n_params} parámetro(s) y no "
                    "hay un mapeo configurado. Vincula una plantilla interna o envía "
                    "'parametros' explícitos."
                ),
            )
        valores = [str(contexto_envio.get(var, "") or "") for var in orden]
    if valores and any(not valor.strip() for valor in valores):
        raise HTTPException(
            status_code=400,
            detail="Faltan valores para completar los parámetros de la plantilla.",
        )

    creds = _credenciales_envio(db, uid, es_fija, simular)
    dedupe = dedupe_clave or (
        f"plantilla_meta:{fila.meta_template_id or meta_id}:{cliente.id}:"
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
    if formato_header == "DOCUMENT":
        archivo = nombre_archivo or "documento.pdf"
        if simular:
            media_id = "documento_simulado"
        else:
            try:
                media_id = _subir_documento(creds, documento, archivo)
            except HTTPException as exc:
                detalle = str(exc.detail)
                _registrar_intento_plantilla(
                    db,
                    fila=fila,
                    plantilla=interna,
                    telefono=telefono,
                    asunto=asunto or f"Plantilla Meta: {nombre}",
                    cuerpo="[Documento adjunto: " + archivo + "]",
                    estado="fallido",
                    motivo=detalle[:255],
                    usuario_id=uid,
                    cliente_id=cliente.id,
                    dedupe_clave=dedupe,
                    error_detalle=detalle[:4000],
                )
                return {
                    "estado": "fallido",
                    "motivo": detalle[:255],
                    "modo": creds["modo"],
                    "destinatario": telefono,
                    "plantilla": nombre,
                    "meta_template_id": fila.meta_template_id,
                }
        componentes_envio.append(
            {
                "type": "header",
                "parameters": [
                    {
                        "type": "document",
                        "document": {"id": media_id, "filename": archivo},
                    }
                ],
            }
        )
    if valores:
        if formato_body == "named" and nombres_body:
            parametros_componente = [
                {"type": "text", "parameter_name": nombre, "text": valor}
                for nombre, valor in zip(nombres_body, valores)
            ]
        else:
            parametros_componente = [
                {"type": "text", "text": valor} for valor in valores
            ]
        componentes_envio.append(
            {
                "type": "body",
                "parameters": parametros_componente,
            }
        )
    payload = {
        "messaging_product": "whatsapp",
        "to": telefono,
        "type": "template",
        "template": {
            "name": nombre,
            "language": {"code": idioma},
        },
    }
    if componentes_envio:
        payload["template"]["components"] = componentes_envio

    cuerpo_preview = _preview(texto_body, valores, formato_body, nombres_body)
    plantilla_tracking = (
        interna.id if interna is not None else _vinculo_de(db, fila.id, uid)
    )
    asunto_tracking = asunto or f"Plantilla Meta: {nombre}"

    if simular:
        detalle = f"Envío simulado por proveedor piloto (plantilla {nombre})"
        _registrar_intento_plantilla(
            db,
            fila=fila,
            plantilla=interna,
            telefono=telefono,
            asunto=asunto_tracking,
            cuerpo=cuerpo_preview,
            estado="enviado",
            motivo=detalle,
            usuario_id=uid,
            cliente_id=cliente.id,
            dedupe_clave=dedupe,
            respuesta_proveedor=json.dumps(
                {"simulado": True, "payload": payload}, ensure_ascii=False
            )[:2000],
        )
        return {
            "estado": "enviado",
            "motivo": None,
            "modo": creds["modo"],
            "destinatario": telefono,
            "plantilla": nombre,
            "meta_template_id": fila.meta_template_id,
            "simulado": True,
        }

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
        _registrar_intento_plantilla(
            db,
            fila=fila,
            plantilla=interna,
            telefono=telefono,
            asunto=asunto_tracking,
            cuerpo=cuerpo_preview,
            estado="fallido",
            motivo=detalle[:255],
            usuario_id=uid,
            cliente_id=cliente.id,
            dedupe_clave=dedupe,
            error_detalle=detalle[:4000],
        )
        return {
            "estado": "fallido",
            "motivo": detalle[:255],
            "modo": creds["modo"],
            "destinatario": telefono,
            "plantilla": nombre,
            "meta_template_id": fila.meta_template_id,
        }

    mensajes = respuesta.get("messages") or [{}]
    wamid = mensajes[0].get("id")
    _registrar_intento_plantilla(
        db,
        fila=fila,
        plantilla=interna,
        telefono=telefono,
        asunto=asunto_tracking,
        cuerpo=cuerpo_preview,
        estado="enviado",
        motivo=None,
        usuario_id=uid,
        cliente_id=cliente.id,
        dedupe_clave=dedupe,
        respuesta_proveedor=json.dumps(respuesta, ensure_ascii=False)[:2000],
        whatsapp_message_id=wamid,
    )
    return {
        "estado": "enviado",
        "motivo": None,
        "modo": creds["modo"],
        "destinatario": telefono,
        "whatsapp_message_id": wamid,
        "plantilla": nombre,
        "meta_template_id": fila.meta_template_id,
    }
