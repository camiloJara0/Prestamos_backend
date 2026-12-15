from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.dependencies.auth import get_current_user, get_db, get_usuario_id, require_rol
from app.models import TransaccionPasarela
from app.schemas.pagination import PaginatedResponse
from app.schemas.pasarela import ConfirmacionCreate, IntencionPagoCreate, TransaccionOut
from app.services import pasarela as pasarela_service
from app.services.auditoria import registrar_auditoria

router = APIRouter(prefix="/pagos-online", tags=["Pasarela de pago"])


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


@router.get("/", response_model=PaginatedResponse[TransaccionOut])
def listar_transacciones(
    page: int = 1,
    limit: int = 10,
    estado: str | None = None,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return pasarela_service.get_transacciones(db, page=page, limit=limit, estado=estado)


@router.post("/", response_model=TransaccionOut, status_code=201)
def crear_intencion(
    datos: IntencionPagoCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """RF-064: crea la intención de pago; aún no descuenta saldo."""
    transaccion = pasarela_service.crear_intencion_pago(
        db, datos.cuota_id, get_usuario_id(current_user)
    )
    registrar_auditoria(
        db,
        usuario_id=get_usuario_id(current_user),
        tabla_afectada="transacciones_pasarela",
        tipo_operacion="CREATE",
        registro_id=transaccion.id,
        valores_nuevos={"cuota_id": transaccion.cuota_id, "monto": transaccion.monto},
        descripcion=f"Intención de pago en línea #{transaccion.id}",
        ip_address=_ip(request),
    )
    return transaccion


@router.get("/{transaccion_id}", response_model=TransaccionOut)
def obtener_transaccion(
    transaccion_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return pasarela_service.get_transaccion(db, transaccion_id)


@router.post("/webhook", response_model=TransaccionOut, summary="Webhook de la pasarela (confirmación externa)")
async def webhook_pasarela(
    request: Request,
    referencia_externa: str,
    exito: bool = True,
    referencia_nueva: str | None = None,
    db: Session = Depends(get_db),
):
    """Confirmación asíncrona de la pasarela (T6.2): NO requiere sesión de
    usuario; se autentica por firma HMAC-SHA256 del cuerpo en
    `X-Pasarela-Signature` con `PASARELA_WEBHOOK_SECRET` (si está definido
    en el entorno; sin secreto se acepta, modo piloto).

    Idempotente: una transacción ya confirmada/fallida rechaza la segunda
    confirmación (bloqueo pesimista en el servicio).
    """
    import hmac
    import hashlib
    import os
    from fastapi import HTTPException

    secreto = os.getenv("PASARELA_WEBHOOK_SECRET")
    if secreto:
        firma_recibida = request.headers.get("X-Pasarela-Signature", "")
        cuerpo = await request.body()
        firma_esperada = hmac.new(secreto.encode(), cuerpo, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(firma_esperada, firma_recibida):
            raise HTTPException(status_code=401, detail="Firma de webhook inválida")

    transaccion = (
        db.query(TransaccionPasarela)
        .filter(TransaccionPasarela.referencia_externa == referencia_externa)
        .first()
    )
    if not transaccion:
        raise HTTPException(status_code=404, detail="Transacción no encontrada por referencia")

    resultado = pasarela_service.confirmar_transaccion(
        db,
        transaccion.id,
        exito=exito,
        referencia_externa=referencia_nueva or referencia_externa,
        usuario_id=transaccion.creado_por,
    )
    if resultado.estado == "confirmada":
        registrar_auditoria(
            db,
            usuario_id=transaccion.creado_por,
            tabla_afectada="transacciones_pasarela",
            tipo_operacion="UPDATE",
            registro_id=resultado.id,
            valores_nuevos={"estado": "confirmada", "pago_id": resultado.pago_id},
            descripcion=f"Webhook de pasarela confirmó transacción #{resultado.id}",
            ip_address=_ip(request),
        )
    return resultado


@router.post("/{transaccion_id}/confirmar", response_model=TransaccionOut)
def confirmar_transaccion(
    transaccion_id: int,
    datos: ConfirmacionCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Confirmación de la pasarela (webhook en piloto externo, manual en piloto).

    Solo una confirmación exitosa registra el pago y descuenta saldo.
    """
    transaccion = pasarela_service.confirmar_transaccion(
        db,
        transaccion_id,
        exito=datos.exito,
        referencia_externa=datos.referencia_externa,
        usuario_id=get_usuario_id(current_user),
        ip_address=_ip(request),
    )
    if transaccion.estado == "confirmada":
        registrar_auditoria(
            db,
            usuario_id=get_usuario_id(current_user),
            tabla_afectada="transacciones_pasarela",
            tipo_operacion="UPDATE",
            registro_id=transaccion.id,
            valores_nuevos={
                "estado": transaccion.estado,
                "pago_id": transaccion.pago_id,
                "referencia_externa": transaccion.referencia_externa,
            },
            descripcion=f"Transacción #{transaccion.id} confirmada por pasarela",
            ip_address=_ip(request),
        )
    return transaccion
