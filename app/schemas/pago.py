from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime, date


class PagoCreate(BaseModel):
    prestamo_id: int
    cliente_id: int
    cuota_id: int
    tipo_pago_id: int
    fecha_pago: Optional[datetime] = None
    valor_pagado: float
    capital_pagado: float
    interes_pagado: float
    mora_pagada: float = 0.0
    observaciones: Optional[str] = None
    # Opt-in: el servidor recalcula capital/interés/mora según la prioridad
    # de la política de pago del préstamo. Solo lo envía el formulario;
    # importación, pasarela y conciliación mantienen su propio reparto.
    aplicar_prioridad: bool = False


class AbonoCreate(BaseModel):
    """Abono extraordinario (Etapa 3): efecto según la política del préstamo."""
    prestamo_id: int
    valor: float
    tipo_pago_id: Optional[int] = None
    fecha_pago: Optional[datetime] = None
    observaciones: Optional[str] = None


class AbonoPreviewCuotaOut(BaseModel):
    cuota_id: int
    numero_cuota: int
    fecha_vencimiento: date
    valor_cuota: float
    estado: str
    valor_pendiente_antes: float
    valor_aplicado: float
    valor_pendiente_despues: float
    capital_pagado: float = 0.0
    interes_pagado: float = 0.0
    mora_pagada: float = 0.0
    capital_restante: float = 0.0
    interes_restante: float = 0.0
    mora_restante: float = 0.0
    estado_resultante: str


class AbonoPreviewOut(BaseModel):
    prestamo_id: int
    valor: float
    saldo_pendiente_antes: float
    nuevo_saldo_pendiente: float
    total_capital: float
    total_interes: float
    total_mora: float
    cuotas_amortizadas: int
    cuotas: list[AbonoPreviewCuotaOut]


class PagoDevolucionCreate(BaseModel):
    motivo_devolucion: str = Field(
        ..., 
        min_length=5, 
        description="Justificación detallada del porqué se devuelve o anula el pago"
    )


class PagoOut(BaseModel):
    id: int
    prestamo_id: int
    cliente_id: int
    cuota_id: Optional[int] = None
    tipo_pago_id: int
    fecha_pago: datetime
    valor_pagado: float
    capital_pagado: float
    interes_pagado: float
    mora_pagada: float
    observaciones: Optional[str] = None
    
    # Nuevos campos de referencia y devolución
    referencia_recibo: str
    estado_pago: str
    fecha_devolucion: Optional[datetime] = None
    motivo_devolucion: Optional[str] = None

    class Config:
        from_attributes = True


class PagoHistorialOut(PagoOut):
    """Item del historial global de pagos con nombres resueltos (RF-041)."""
    cliente_nombre: Optional[str] = None
    tipo_pago_nombre: Optional[str] = None