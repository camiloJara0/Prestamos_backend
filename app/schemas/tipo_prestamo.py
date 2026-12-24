from pydantic import BaseModel, field_validator, model_validator
from typing import Optional
import json

from app.utils.frecuencia import parsear_dias_cobro, separar_dias_cobro

INTERVALOS_PAGO = ("mensual", "quincenal", "bimestral", "personalizado", "dias_fijos")
APLICACIONES_INTERES = ("mensual", "por_pago")

# Configuración de pago POR TIPO DE PRÉSTAMO (cascada: usuario → tipo → global).
CLAVES_POLITICA_PAGO_TIPO = ("comportamiento", "nueva_cuota_interes", "extension_periodos")
CLAVES_CONFIGURACION_PAGO_TIPO = ("prioridad", "base_mora", "multi_cuota", "sobrante", "orden_personalizado")


def _normalizar_politica_tipo(valor: Optional[str], claves: tuple[str, ...], campo: str) -> Optional[str]:
    if valor in (None, ""):
        return None
    try:
        datos = json.loads(valor)
    except (TypeError, ValueError):
        raise ValueError(f"{campo} debe ser un JSON válido.")
    if not isinstance(datos, dict):
        raise ValueError(f"{campo} debe ser un objeto JSON.")
    desconocidas = [k for k in datos if k not in claves]
    if desconocidas:
        raise ValueError(f"{campo}: claves no permitidas: {', '.join(desconocidas)}")
    return json.dumps(datos, ensure_ascii=False)


def validar_politicas_tipo(politica_pago: Optional[str], configuracion_pago: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Valida el par de JSONs del tipo de préstamo (los valores contra la
    política completa; las claves se reparten entre ambos campos)."""
    if politica_pago in (None, "") and configuracion_pago in (None, ""):
        return None, None
    politica_n = _normalizar_politica_tipo(politica_pago, CLAVES_POLITICA_PAGO_TIPO, "politica_pago")
    configuracion_n = _normalizar_politica_tipo(configuracion_pago, CLAVES_CONFIGURACION_PAGO_TIPO, "configuracion_pago")
    # Validación de VALORES contra la política completa del dominio 'pagos'.
    from app.services.politica_pago import validar_politica

    combinada = {}
    if politica_n:
        combinada.update(json.loads(politica_n))
    if configuracion_n:
        combinada.update(json.loads(configuracion_n))
    if combinada:
        completa = validar_politica(combinada)
        politica_n = json.dumps(
            {k: completa[k] for k in CLAVES_POLITICA_PAGO_TIPO if k in completa},
            ensure_ascii=False,
        ) if politica_n is not None else None
        configuracion_n = json.dumps(
            {k: completa[k] for k in CLAVES_CONFIGURACION_PAGO_TIPO if k in completa},
            ensure_ascii=False,
        ) if configuracion_n is not None else None
    return politica_n, configuracion_n


class TipoPrestamoBase(BaseModel):
    nombre: str
    descripcion: str
    interes_mensual: float
    max_cuotas: int
    estado: Optional[str] = "activo"
    intervalo_pago: Optional[str] = "mensual"
    intervalo_dias: Optional[int] = None
    dias_cobro: Optional[list[int]] = None  # días fijos del mes: intervalo_pago = "dias_fijos"
    # Cómo se aplica el interés: "mensual" (% por mes cubierto) o
    # "por_pago" (% por cada cuota/pago).
    aplicacion_interes: Optional[str] = "por_pago"
    # Configuración de pago por tipo (JSON strings; cascada usuario → tipo → global).
    politica_pago: Optional[str] = None
    configuracion_pago: Optional[str] = None

    @field_validator("dias_cobro", mode="before")
    @classmethod
    def normalizar_dias_cobro(cls, valor):
        if valor is None or valor == "":
            return None
        if isinstance(valor, str):
            texto = valor.strip()
            if not texto:
                return None
            try:
                datos = json.loads(texto)
            except (TypeError, ValueError):
                datos = separar_dias_cobro(texto)
            valor = datos
        if isinstance(valor, (int, float)):
            valor = [valor]
        if isinstance(valor, (list, tuple, set)):
            dias = []
            for item in valor:
                try:
                    dias.append(int(str(item).strip()))
                except (TypeError, ValueError):
                    raise ValueError("dias_cobro debe contener días enteros entre 1 y 31")
            return dias
        raise ValueError("dias_cobro debe ser una lista de días entre 1 y 31")

    @model_validator(mode="after")
    def validar_intervalo(self):
        if self.intervalo_pago not in INTERVALOS_PAGO:
            raise ValueError(f"intervalo_pago debe ser uno de: {', '.join(INTERVALOS_PAGO)}")
        if self.intervalo_pago == "personalizado":
            if not self.intervalo_dias or self.intervalo_dias < 1:
                raise ValueError("El intervalo personalizado requiere intervalo_dias >= 1")
        elif self.intervalo_dias is not None:
            raise ValueError("intervalo_dias solo aplica cuando intervalo_pago es 'personalizado'")
        if self.intervalo_pago == "dias_fijos":
            if not self.dias_cobro:
                raise ValueError("El intervalo de días fijos requiere al menos un día del mes (1-31)")
            if any(dia < 1 or dia > 31 for dia in self.dias_cobro):
                raise ValueError("Los días de cobro deben estar entre 1 y 31")
            self.dias_cobro = parsear_dias_cobro(self.dias_cobro)
        elif self.dias_cobro:
            raise ValueError("dias_cobro solo aplica cuando intervalo_pago es 'dias_fijos'")
        else:
            self.dias_cobro = None
        if (self.aplicacion_interes or "por_pago") not in APLICACIONES_INTERES:
            raise ValueError(f"aplicacion_interes debe ser uno de: {', '.join(APLICACIONES_INTERES)}")
        try:
            self.politica_pago, self.configuracion_pago = validar_politicas_tipo(
                self.politica_pago, self.configuracion_pago
            )
        except ValueError as exc:
            raise ValueError(str(exc))
        return self


class TipoPrestamoCreate(TipoPrestamoBase):
    pass


class TipoPrestamoUpdate(TipoPrestamoBase):
    pass


class TipoPrestamoOut(TipoPrestamoBase):
    id: int
    # En BD puede quedar sin descripción (columna nullable): el detalle del
    # préstamo debe poder serializarse igual.
    descripcion: Optional[str] = None

    class Config:
        from_attributes = True
