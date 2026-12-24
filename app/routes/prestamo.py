# Endpoints de prestamos
# POST /prestamos : crea un nuevo prestamo con cuotas automaticas
# GET /prestamos : lista los prestamos con filtros y paginación
# GET /prestamos/{id} : detalle completo con cuotas, pagos y cliente

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session
from datetime import date
from typing import Optional

from app.db.database import SessionLocal
from app.schemas.prestamo import (
    PrestamoCreate, PrestamoOut, PrestamoDetalleOut, RenovacionCreate,
    MarcarPerdidoRequest, ReestructuracionCreate, ReestructuracionOut,
    RefinanciacionCreate, RenovacionPreviewOut, ReestructuracionPreviewOut,
    AjusteCapitalPreviewOut,
)
from app.schemas.pagination import PaginatedResponse
from app.services.prestamo import (
    crear_prestamo, get_prestamos, obtener_prestamo, renovar_prestamo,
    simular_renovacion, marcar_prestamo_perdido, ajustar_capital_prestamo,
    simular_ajuste_capital, reestructurar_prestamo, simular_reestructuracion,
)
from app.services.refinanciacion import refinanciar_consolidada
from app.services.acuerdos import crear_acuerdo, listar_acuerdos, cambiar_estado_acuerdo
from app.schemas.prestamo import AcuerdoCreate, AcuerdoOut
from app.dependencies.auth import get_current_user, require_rol, get_usuario_id
from app.services import prestamo as services

router = APIRouter(prefix="/prestamos", tags=["Prestamos"])

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None

@router.post("/", response_model=PrestamoOut)
def crear(
    prestamo: PrestamoCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return services.crear_prestamo(db, prestamo, get_usuario_id(current_user), ip_address=_ip(request))

@router.get("/", response_model=PaginatedResponse[PrestamoOut])
def listar(
    page: int = Query(1, ge=1, description="Número de página"),
    limit: int = Query(10, ge=1, le=100, description="Elementos por página"),
    estado: Optional[str] = "activo",
    cliente_id: Optional[int] = None,
    fecha_desde: Optional[date] = None,
    fecha_hasta: Optional[date] = None,
    busqueda: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return get_prestamos(
        db,
        page=page,
        limit=limit,
        estado=estado,
        cliente_id=cliente_id,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
        busqueda=busqueda,
    )

@router.post("/refinanciar", response_model=PrestamoOut, summary="Refinanciación consolidada (N orígenes → nuevo préstamo)")
def refinanciar(
    datos: RefinanciacionCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return refinanciar_consolidada(db, datos, get_usuario_id(current_user), ip_address=_ip(request))


@router.post("/{prestamo_id}/acuerdos", response_model=AcuerdoOut, summary="Registrar acuerdo de pago (T4.3)")
def crear_acuerdo_ep(
    prestamo_id: int,
    datos: AcuerdoCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return crear_acuerdo(db, prestamo_id, datos, get_usuario_id(current_user))


@router.get("/{prestamo_id}/acuerdos", response_model=list[AcuerdoOut])
def listar_acuerdos_ep(
    prestamo_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return listar_acuerdos(db, prestamo_id)


@router.patch("/{prestamo_id}/acuerdos/{acuerdo_id}/estado", response_model=AcuerdoOut)
def cambiar_estado_acuerdo_ep(
    prestamo_id: int,
    acuerdo_id: int,
    estado: str = Query(..., description="pendiente | cumplido | vencido"),
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return cambiar_estado_acuerdo(db, prestamo_id, acuerdo_id, estado)


@router.post("/{prestamo_id}/estado-cartera", response_model=PrestamoOut, summary="Estado operativo de cartera (T5.2)")
def cambiar_estado_cartera_ep(
    prestamo_id: int,
    estado: str = Query(..., description="juridico | en_cobranza | demanda | castigado"),
    motivo: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Transición auditada de estado operativo de cobranza.

    Castigado ≠ condonación: la deuda sigue viva y pagable.
    """
    from app.services.cartera import cambiar_estado_cartera

    return cambiar_estado_cartera(db, prestamo_id, estado, motivo, get_usuario_id(current_user))


@router.get("/{prestamo_id}", response_model=PrestamoDetalleOut)
def obtener(prestamo_id: int, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    db_prestamo = obtener_prestamo(db, prestamo_id)
    if not db_prestamo:
        raise HTTPException(status_code=404, detail="Prestamo no encontrado")
    from app.services.pago import resumen_deuda_prestamo

    db_prestamo.mora_vigente = resumen_deuda_prestamo(db, db_prestamo)
    return db_prestamo


@router.get("/{prestamo_id}/deuda", summary="Deuda vigente de un préstamo (tiempo real)")
def deuda_vigente(
    prestamo_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Mora vigente, cuotas vencidas y parámetros aplicados del préstamo.

    Se recalcula en cada consulta con la configuración del usuario (para
    refresco en tiempo real del detalle y las métricas).
    """
    db_prestamo = obtener_prestamo(db, prestamo_id)
    if not db_prestamo:
        raise HTTPException(status_code=404, detail="Prestamo no encontrado")
    from app.services.pago import resumen_deuda_prestamo

    return resumen_deuda_prestamo(db, db_prestamo)

@router.post("/{prestamo_id}/renovar/preview", response_model=RenovacionPreviewOut)
def previsualizar_renovacion(
    prestamo_id: int,
    renovacion: RenovacionCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Proyección completa de la renovación (cuotas, montos y capital) sin aplicarla."""
    return simular_renovacion(db, prestamo_id, renovacion, usuario_id=get_usuario_id(current_user))


@router.post("/{prestamo_id}/renovar", response_model=PrestamoOut)
def renovar(
    prestamo_id: int,
    renovacion: RenovacionCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return renovar_prestamo(db, prestamo_id, renovacion, usuario_id=get_usuario_id(current_user), ip_address=_ip(request))

@router.post("/{prestamo_id}/marcar_perdido")
def marcar_perdido(
    prestamo_id: int,
    datos: MarcarPerdidoRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return marcar_prestamo_perdido(db, prestamo_id, datos, usuario_id=get_usuario_id(current_user), ip_address=_ip(request))

@router.get("/{prestamo_id}/ajustar-capital/preview", response_model=AjusteCapitalPreviewOut)
def previsualizar_ajuste_capital(
    prestamo_id: int,
    nuevo_capital: float = Query(..., gt=0),
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Proyección de cuotas y montos tras ajustar el capital."""
    return simular_ajuste_capital(
        db, prestamo_id, nuevo_capital, usuario_id=get_usuario_id(current_user)
    )


@router.put("/{prestamo_id}/ajustar-capital")
def ajustar_capital(
    prestamo_id: int,
    nuevo_capital: float,
    request: Request,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_rol("admin", "prestamista"))
):
    prestamo = ajustar_capital_prestamo(
        db, prestamo_id, nuevo_capital,
        usuario_id=get_usuario_id(current_user), ip_address=_ip(request),
    )
    return {
        "mensaje": "Capital ajustado exitosamente",
        "prestamo_id": prestamo.id,
        "capital_nuevo": prestamo.capital_prestado,
        "monto_total": prestamo.monto_total,
        "valor_cuota": prestamo.valor_cuota
    }


@router.post("/{prestamo_id}/reestructurar/preview", response_model=ReestructuracionPreviewOut)
def previsualizar_reestructuracion(
    prestamo_id: int,
    datos: ReestructuracionCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Proyección del nuevo plan de cuotas sin reestructurar el préstamo."""
    return simular_reestructuracion(
        db, prestamo_id, datos, usuario_id=get_usuario_id(current_user)
    )


@router.post("/{prestamo_id}/reestructurar", response_model=ReestructuracionOut)
def reestructurar(
    prestamo_id: int,
    datos: ReestructuracionCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_rol("admin", "prestamista")),
):
    """Genera un plan de cuotas nuevo para un préstamo en mora (RF-035). Solo administrador."""
    return reestructurar_prestamo(
        db, prestamo_id, datos,
        usuario_id=get_usuario_id(current_user), ip_address=_ip(request),
    )