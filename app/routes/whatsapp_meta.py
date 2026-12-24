"""Gestión de plantillas oficiales de WhatsApp (Meta Cloud API).

Endpoints (prefijo /whatsapp/plantillas):
- GET    ""                      → catálogo local sincronizado (por WABA)
- POST   "/sincronizar"          → importa/actualiza el catálogo desde Meta
- POST   "/crear"                → crea la plantilla en Meta desde una interna
- GET    "/{id}/estado"          → consulta el estado real en Meta
- PUT    "/{id}"                 → edita categoría y/o cuerpo en Meta
- DELETE "/{id}"                 → elimina en Meta y en la app
- GET    "/{id}/estadisticas"    → conteos locales + insights de Meta
- POST   "/{meta_template_id}/enviar" → envía un mensaje type=template

El envío usa el ID de la plantilla de Meta (no el phone_number_id) para
localizarla; el payload a Meta usa `name` + `language.code` como exige la
Cloud API.
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.context import usuario_actual_id, usuario_actual_rol
from app.db.database import SessionLocal
from app.dependencies.auth import get_current_user
from app.schemas.plantilla_meta import (
    ActualizarPlantillaMetaIn,
    CrearPlantillaMetaIn,
    EnvioPlantillaIn,
)
from app.services import plantillas_meta as service
from app.services.rate_limit import verificar_rate_limit

router = APIRouter(prefix="/whatsapp/plantillas", tags=["WhatsApp Plantillas Meta"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@router.get("")
def listar_plantillas(
    db: Session = Depends(get_db),
    _usuario: dict = Depends(get_current_user),
):
    """Plantillas oficiales del WABA del prestamista (o todas para admin)."""
    return service.listar(db)


@router.post("/sincronizar")
def sincronizar_plantillas(
    db: Session = Depends(get_db),
    _usuario: dict = Depends(get_current_user),
):
    """Sincroniza el catálogo del WABA con la base local (upsert por ID/nombre)."""
    uid = usuario_actual_id.get()
    verificar_rate_limit(f"wa_meta_sync:{uid}", maximo=5, ventana_segundos=60)
    return service.sincronizar(db)


@router.post("/vincular-fijas")
def vincular_plantillas_fijas(
    refrescar: bool = Query(False),
    db: Session = Depends(get_db),
    _usuario: dict = Depends(get_current_user),
):
    """Reintenta la vinculación de las plantillas predeterminadas con Meta."""
    uid = usuario_actual_id.get()
    rol = usuario_actual_rol.get()
    verificar_rate_limit(f"wa_meta_vincular:{uid}", maximo=10, ventana_segundos=60)
    if rol == "admin":
        ids = None
    elif uid is not None:
        ids = [uid]
    else:
        from fastapi import HTTPException

        raise HTTPException(status_code=401, detail="Sin usuario autenticado")
    return service.vincular_fijas(db, usuario_ids=ids, refrescar=refrescar)


@router.post("/crear", status_code=201)
def crear_plantilla_meta(
    datos: CrearPlantillaMetaIn,
    db: Session = Depends(get_db),
    _usuario: dict = Depends(get_current_user),
):
    """Registra una plantilla interna ({{variable}}) en Meta como UTILITY."""
    uid = usuario_actual_id.get()
    verificar_rate_limit(f"wa_meta_crear:{uid}", maximo=10, ventana_segundos=60)
    return service.crear(db, datos)


@router.get("/{plantilla_meta_id}/estado")
def estado_plantilla_meta(
    plantilla_meta_id: int,
    db: Session = Depends(get_db),
    _usuario: dict = Depends(get_current_user),
):
    """Consulta en Meta el estado real (APPROVED/PENDING/REJECTED/...)."""
    return service.estado(db, plantilla_meta_id)


@router.put("/{plantilla_meta_id}")
def actualizar_plantilla_meta(
    plantilla_meta_id: int,
    datos: ActualizarPlantillaMetaIn,
    db: Session = Depends(get_db),
    _usuario: dict = Depends(get_current_user),
):
    """Edita la plantilla en Meta (solo categoría y/o cuerpo; nombre fijo)."""
    uid = usuario_actual_id.get()
    verificar_rate_limit(f"wa_meta_editar:{uid}", maximo=10, ventana_segundos=60)
    return service.actualizar(db, plantilla_meta_id, datos)


@router.delete("/{plantilla_meta_id}")
def eliminar_plantilla_meta(
    plantilla_meta_id: int,
    db: Session = Depends(get_db),
    _usuario: dict = Depends(get_current_user),
):
    """Elimina la plantilla en Meta (si es posible) y en la app."""
    uid = usuario_actual_id.get()
    verificar_rate_limit(f"wa_meta_eliminar:{uid}", maximo=10, ventana_segundos=60)
    return service.eliminar(db, plantilla_meta_id)


@router.get("/{plantilla_meta_id}/estadisticas")
def estadisticas_plantilla_meta(
    plantilla_meta_id: int,
    db: Session = Depends(get_db),
    _usuario: dict = Depends(get_current_user),
):
    """Conteos locales de envíos por estado + calidad/estado de Meta."""
    return service.estadisticas(db, plantilla_meta_id)


@router.post("/{meta_template_id}/enviar")
def enviar_con_plantilla_meta(
    meta_template_id: str,
    datos: EnvioPlantillaIn,
    db: Session = Depends(get_db),
    _usuario: dict = Depends(get_current_user),
):
    """Envía un mensaje `type=template` (proactivo, sin ventana de 24h).

    Completa los parámetros {{1}}..{{n}} con el contexto del cliente/cuota
    o con `parametros` explícitos; aplica dedupe diario salvo `forzar`.
    """
    uid = usuario_actual_id.get()
    verificar_rate_limit(f"wa_meta_envio:{uid}", maximo=30, ventana_segundos=60)
    return service.enviar_plantilla(
        db,
        meta_template_id=meta_template_id,
        cliente_id=datos.cliente_id,
        cuota_id=datos.cuota_id,
        pago_id=datos.pago_id,
        parametros=datos.parametros,
        forzar=datos.forzar,
    )
