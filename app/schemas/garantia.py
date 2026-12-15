from pydantic import BaseModel, Field
from typing import Optional
from datetime import date


class GarantiaCreate(BaseModel):
    prestamo_id: int
    tipo: str = Field(description="sin_garantia|prenda|vehiculo|hipoteca|codeudor|fiador|otra")
    valor: float = Field(0.0, ge=0)
    descripcion: Optional[str] = None
    codeudor_cliente_id: Optional[int] = None
    documentos: Optional[list[dict]] = None  # [{"nombre": ..., "ruta": ...}]
    fecha_registro: Optional[date] = None


class GarantiaUpdate(BaseModel):
    tipo: Optional[str] = None
    valor: Optional[float] = Field(None, ge=0)
    descripcion: Optional[str] = None
    codeudor_cliente_id: Optional[int] = None
    documentos: Optional[list[dict]] = None


class GarantiaOut(BaseModel):
    id: int
    prestamo_id: int
    tipo: str
    valor: float
    estado: str
    descripcion: Optional[str] = None
    codeudor_cliente_id: Optional[int] = None
    documentos: Optional[str] = None
    fecha_registro: Optional[date] = None
    fecha_liberacion: Optional[date] = None

    class Config:
        from_attributes = True
