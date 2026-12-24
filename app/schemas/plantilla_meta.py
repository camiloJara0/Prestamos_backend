"""Schemas de plantillas oficiales de WhatsApp (Meta Cloud API)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

CategoriaMeta = Literal["UTILITY", "MARKETING", "AUTHENTICATION"]


class PlantillaMetaOut(BaseModel):
    id: int
    meta_template_id: str | None = None
    name: str
    language: str
    category: str | None = None
    status: str | None = None
    rejected_reason: str | None = None
    parametros: int = 0
    quality_score: str | None = None
    plantilla_id: int | None = None
    fija: bool = False
    header_formato: str | None = None
    adjunto_documento: bool = False
    ultima_sincronizacion: datetime | None = None


class CrearPlantillaMetaIn(BaseModel):
    plantilla_id: int
    name: str | None = Field(default=None, max_length=512)
    language: str = Field(default="es", max_length=20)
    category: CategoriaMeta = "UTILITY"
    header_handle: str | None = Field(default=None, max_length=2000)


class ActualizarPlantillaMetaIn(BaseModel):
    category: CategoriaMeta | None = None
    # Regenerar componentes desde una plantilla interna (con {{variables}})
    # o desde un cuerpo explícito. Meta no permite cambiar nombre ni idioma.
    plantilla_id: int | None = None
    cuerpo: str | None = Field(default=None, max_length=4000)
    header_handle: str | None = Field(default=None, max_length=2000)


class EnvioPlantillaIn(BaseModel):
    cliente_id: int
    cuota_id: int | None = None
    pago_id: int | None = None
    # Override de parámetros posicionales del cuerpo ({{1}}, {{2}}, ...).
    parametros: list[str] | None = Field(default=None, max_length=20)
    forzar: bool = False
