# Endpoints de garantías (Etapa 5, T5.1)
# POST /garantias : crea garantía de un préstamo
# GET /garantias/prestamo/{id} : garantías de un préstamo
# GET /garantias/cliente/{id} : garantías de todos los préstamos del cliente
# PUT /garantias/{id} : edita datos (solo activas)
# PATCH /garantias/{id}/estado : liberada | ejecutada
# DELETE /garantias/{id} : elimina (solo no activas)

from fastapi import APIRouter, Depends, HTTPException, Request, Query
from sqlalchemy.orm import Session

from app.db.database import SessionLocal
from app.schemas.garantia import GarantiaCreate, GarantiaUpdate, GarantiaOut
from app.services.garantias import (
    crear_garantia, listar_por_prestamo, listar_por_cliente,
    actualizar_garantia, cambiar_estado_garantia, eliminar_garantia,
)
from app.dependencies.auth import get_current_user, get_usuario_id

router = APIRouter(prefix="/garantias", tags=["Garantias"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


@router.post("/", response_model=GarantiaOut, status_code=201)
def crear(
    datos: GarantiaCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return crear_garantia(db, datos, get_usuario_id(current_user))


@router.get("/prestamo/{prestamo_id}", response_model=list[GarantiaOut])
def por_prestamo(
    prestamo_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return listar_por_prestamo(db, prestamo_id)


@router.get("/cliente/{cliente_id}", response_model=list[GarantiaOut])
def por_cliente(
    cliente_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return listar_por_cliente(db, cliente_id)


@router.put("/{garantia_id}", response_model=GarantiaOut)
def actualizar(
    garantia_id: int,
    datos: GarantiaUpdate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return actualizar_garantia(db, garantia_id, datos, get_usuario_id(current_user))


@router.patch("/{garantia_id}/estado", response_model=GarantiaOut)
def cambiar_estado(
    garantia_id: int,
    estado: str = Query(..., description="liberada | ejecutada"),
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return cambiar_estado_garantia(db, garantia_id, estado, get_usuario_id(current_user))


@router.delete("/{garantia_id}", status_code=200)
def eliminar(
    garantia_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    eliminar_garantia(db, garantia_id, get_usuario_id(current_user))
    return {"mensaje": "Garantía eliminada"}
