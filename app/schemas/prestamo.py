from pydantic import BaseModel, Field, field_validator, computed_field
from typing import Optional
from datetime import date

from app.schemas.clientes import ClienteOut
from app.schemas.tipo_prestamo import TipoPrestamoOut
from app.schemas.pago import PagoOut

class PrestamoCreate(BaseModel):
    cliente_id: int
    tipo_prestamo_id: int
    capital_prestado: float
    porcentaje_interes: float
    numero_cuotas: int
    fecha_prestamo: Optional[date] = None
    observaciones: Optional[str] = None
    # Excepciones de política para ESTE préstamo (UI: 'Condiciones
    # específicas'). Dict por dominio: {"pagos": {...}}. Se valida 422.
    politica_especifica: Optional[dict] = None

class PrestamoOut(BaseModel):
    id: int
    cliente_id: int
    tipo_prestamo_id: int
    fecha_prestamo: date
    capital_prestado: float
    porcentaje_interes: float
    interes_total: float
    monto_total: float
    numero_cuotas: int
    valor_cuota: float
    saldo_pendiente: float
    estado: str
    observaciones: Optional[str] = None
    
    class Config:
        from_attributes = True

class CuotaOut(BaseModel):
    id: int
    prestamo_id: int
    numero_cuota: int
    fecha_vencimiento: date
    valor_cuota: float
    capital: float
    interes: float
    mora: float = 0.0
    referencia_pago: Optional[str] = None  # <--- AGREGADO AQUÍ
    estado: str

    @field_validator("mora", mode="before")
    @classmethod
    def normalizar_mora(cls, valor):
        # La columna mora es nullable en BD: las cuotas sin mora calculada
        # deben salir como 0.0 y no como null (rompería el detalle del préstamo).
        return 0.0 if valor is None else valor

    class Config:
        from_attributes = True


class PrestamoDetalleOut(PrestamoOut):
    cliente: Optional[ClienteOut] = None
    tipo_prestamo: Optional[TipoPrestamoOut] = None
    cuotas: list[CuotaOut] = Field(default_factory=list)
    pagos: list[PagoOut] = Field(default_factory=list)
    mora_vigente: Optional[dict] = None  # mora/total al día de hoy (tiempo real)


class AcuerdoCreate(BaseModel):
    fecha_compromiso: date
    monto: float = Field(ge=0)
    observaciones: Optional[str] = None


class AcuerdoOut(BaseModel):
    id: int
    prestamo_id: int
    fecha_compromiso: date
    monto: float
    estado: str
    observaciones: Optional[str] = None

    class Config:
        from_attributes = True


class RenovacionCreate(BaseModel):
    porcentaje_interes: float
    numero_cuotas: int
    abono: Optional[float] = 0.0
    fecha_renovacion: date
    observaciones: Optional[str] = None
    # Capital total del nuevo préstamo (incluye el capital pendiente que se renueva).
    # Si se omite, se renueva únicamente el capital pendiente.
    monto_nuevo: Optional[float] = None
    # T4.3: requerida cuando la política de renovación pide aprobación manual.
    aprobada: bool = False


class CuotaProyeccionOut(BaseModel):
    numero_cuota: int
    fecha_vencimiento: date
    valor_cuota: float
    capital: float
    interes: float
    mora: float = 0.0
    estado: str = "pendiente"
    saldo: Optional[float] = None
    aplicado: Optional[float] = None
    nota: Optional[str] = None


class RenovacionPreviewOut(BaseModel):
    prestamo_id: int
    saldo_pendiente_actual: float
    capital_pendiente: float
    interes_pendiente: float
    mora_pendiente: float
    total_pendiente: float
    abono: float
    abono_aplicado_mora: float
    abono_aplicado_interes: float
    abono_aplicado_capital: float
    capital_absorbido: float
    capital_adicional: float
    monto_nuevo: float
    porcentaje_interes: float
    numero_cuotas: int
    fecha_renovacion: date
    interes_anterior: float
    interes_nuevo: float
    interes_total: float
    monto_total: float
    valor_cuota: float
    capital_requerido: float
    capital_disponible: float
    capital_suficiente: bool
    cuotas: list[CuotaProyeccionOut]


class ReestructuracionPreviewOut(BaseModel):
    prestamo_id: int
    saldo_anterior: float
    residuales: float
    base: float
    interes_nuevo: float
    plan_total: float
    numero_cuotas: int
    porcentaje_interes: float
    valor_cuota: float
    fecha_inicio: date
    cuotas_reemplazadas: int
    cuotas: list[CuotaProyeccionOut]


class AjusteCapitalPreviewOut(BaseModel):
    prestamo_id: int
    capital_anterior: float
    nuevo_capital: float
    interes_total: float
    monto_total: float
    valor_cuota: float
    saldo_pendiente: float
    capital_requerido: float
    capital_disponible: float
    capital_suficiente: bool
    cuotas: list[CuotaProyeccionOut]

class PrestamoPerdidoOut(BaseModel):
    id: int
    prestamo_id: int
    fecha: date
    valor_perdido: float
    motivo: Optional[str] = None

    class Config:
        from_attributes = True

class MarcarPerdidoRequest(BaseModel):
    motivo: Optional[str] = None
    fecha: date

class ReestructuracionCreate(BaseModel):
    numero_cuotas: int = Field(ge=1, le=120)
    porcentaje_interes: float = Field(ge=0, le=100)
    fecha_inicio: date
    motivo: str = Field(min_length=5)
    # T4.1: congelar la generación de mora N días desde la reestructuración.
    congelar_mora_dias: Optional[int] = Field(0, ge=0, le=365)


class RefinanciacionCreate(BaseModel):
    """Refinanciación consolidada (T4.2): N orígenes → nuevo préstamo."""
    prestamos_ids: list[int]
    porcentaje_interes: float = Field(ge=0, le=100)
    numero_cuotas: int = Field(ge=1, le=120)
    fecha: Optional[date] = None
    incluir_interes_vencido: bool = False
    incluir_mora: bool = False
    motivo: Optional[str] = None
    observaciones: Optional[str] = None

class ReestructuracionOut(BaseModel):
    id: int
    prestamo_id: int
    fecha: date
    motivo: Optional[str] = None
    saldo_anterior: float
    numero_cuotas: int
    porcentaje_interes: float
    valor_cuota: float
    monto_plan: float
    estado: str

    class Config:
        from_attributes = True