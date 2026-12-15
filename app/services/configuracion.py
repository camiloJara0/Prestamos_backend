import os

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.context import usuario_actual_id, usuario_actual_rol
from app.models.models import ConfiguracionSistema, ConfiguracionUsuario
from app.schemas.configuracion import ConfiguracionCreate, ConfiguracionUpdate


def _uid_override() -> int | None:
    """Id del usuario si debe leer/escribir sus propios overrides (no admin)."""
    uid = usuario_actual_id.get()
    if uid and usuario_actual_rol.get() != "admin":
        return uid
    return None


# Claves de plataforma: se gestionan EXCLUSIVAMENTE desde el Backoffice (admin).
# Nunca se exponen a prestamistas/usuarios finales en /configuracion.
CLAVES_PLATAFORMA = {
    "sesiones_maximas",
    "login_max_intentos",
    "login_ventana_min",
    "tokens_retencion_dias",
    "errores_retencion_dias",
    "metricas_retencion_dias",
    "idempotency_retencion_horas",
    "notificaciones_retencion_dias",
    "envios_retencion_dias",
    "auditoria_retencion_dias",
    "whatsapp_max_por_minuto",
}


def override_parametro(db: Session, clave: str) -> ConfiguracionUsuario | None:
    """Override propio del usuario actual para una clave, si existe."""
    uid = _uid_override()
    if not uid:
        return None
    return (
        db.query(ConfiguracionUsuario)
        .filter(
            ConfiguracionUsuario.usuario_id == uid,
            ConfiguracionUsuario.clave == clave,
            ConfiguracionUsuario.activo == True,
        )
        .first()
    )


def resolver_parametro(db: Session, clave: str, default_value: str | None = None):
    """Valor efectivo de un parámetro en cascada: override del usuario → global.

    Devuelve (valor, origen) donde origen es 'usuario', 'global' o 'default'.
    Es el punto único de lectura para todo el sistema (mora, mensajería, etc.).
    """
    propio = override_parametro(db, clave)
    if propio is not None:
        return propio.valor, "usuario"
    config = (
        db.query(ConfiguracionSistema)
        .filter(
            ConfiguracionSistema.clave == clave,
            ConfiguracionSistema.activo == True,
        )
        .first()
    )
    if config is not None:
        return config.valor, "global"
    return default_value, "default"


def get_configuracion_por_clave(db: Session, clave: str):
    """Configuración efectiva (override propio si existe, si no la global)."""
    if clave in CLAVES_PLATAFORMA and _uid_override():
        raise HTTPException(status_code=404, detail=f"Configuración '{clave}' no encontrada")
    propio = override_parametro(db, clave)
    if propio is not None:
        if not hasattr(propio, "origen"):
            propio.origen = "usuario"
        return propio
    config = (
        db.query(ConfiguracionSistema)
        .filter(
            ConfiguracionSistema.clave == clave,
            ConfiguracionSistema.activo == True,
        )
        .first()
    )
    if not config:
        raise HTTPException(status_code=404, detail=f"Configuración '{clave}' no encontrada")
    if not hasattr(config, "origen"):
        config.origen = "global"
    return config


def get_todas_configuraciones(db: Session):
    """Todas las claves activas con el valor efectivo de cada usuario."""
    globales = (
        db.query(ConfiguracionSistema)
        .filter(ConfiguracionSistema.activo == True)
        .all()
    )
    for g in globales:
        g.origen = "global"

    uid = _uid_override()
    if not uid:
        return globales

    # Los prestamistas/usuarios finales no ven los parámetros de plataforma.
    globales = [g for g in globales if g.clave not in CLAVES_PLATAFORMA]

    propios = {
        o.clave: o
        for o in (
            db.query(ConfiguracionUsuario)
            .filter(
                ConfiguracionUsuario.usuario_id == uid,
                ConfiguracionUsuario.activo == True,
            )
            .all()
        )
    }
    if not propios:
        return globales

    efectivas = []
    for g in globales:
        propio = propios.get(g.clave)
        if propio is not None:
            propio.origen = "usuario"
            efectivas.append(propio)
        else:
            efectivas.append(g)
    return efectivas


def actualizar_configuracion(db: Session, clave: str, datos: ConfiguracionUpdate):
    """Actualiza un parámetro validando tipo y rango.

    - Admin: escribe la fila global (comportamiento histórico).
    - Usuario normal: escribe su propio override (upsert), de modo que la
      configuración queda personalizada por usuario sin tocar la global.
    """
    global_fila = (
        db.query(ConfiguracionSistema)
        .filter(
            ConfiguracionSistema.clave == clave,
            ConfiguracionSistema.activo == True,
        )
        .first()
    )
    if not global_fila:
        raise HTTPException(status_code=404, detail=f"Configuración '{clave}' no encontrada")
    if clave in CLAVES_PLATAFORMA and _uid_override():
        raise HTTPException(
            status_code=403,
            detail="Este parámetro de plataforma solo se administra desde el Backoffice.",
        )

    nuevo_valor = _validar_valor(global_fila.tipo_valor, datos.valor)

    # Claves de política (politica_*): JSON estricto validado por dominio
    # (pagos, abonos, capitalización, renovación...). T4.3.
    es_politica = clave.startswith("politica_")
    if es_politica:
        from app.services import politicas

        dominio = next(
            (d for d, cfg in politicas.DOMINIOS.items() if cfg["clave"] == clave), None
        )
        if dominio is None:
            raise HTTPException(
                status_code=422,
                detail=f"Clave de política desconocida: '{clave}'. Dominios: "
                + ", ".join(cfg["clave"] for cfg in politicas.DOMINIOS.values()),
            )
        nuevo_valor = politicas.validar_config_json(dominio, nuevo_valor)
    elif clave == "mora_escalonas":
        nuevo_valor = _validar_mora_escalonas(nuevo_valor)
    elif clave == "redondeo_financiero":
        nuevo_valor = _validar_redondeo_financiero(nuevo_valor)
    elif clave == "recordatorio_etapas":
        nuevo_valor = _validar_recordatorio_etapas(nuevo_valor)

    valor_anterior = global_fila.valor

    uid = _uid_override()
    if uid is None:
        global_fila.valor = nuevo_valor
        if datos.descripcion:
            global_fila.descripcion = datos.descripcion
        db.commit()
        db.refresh(global_fila)
        global_fila.origen = "global"
    else:
        propio = override_parametro(db, clave)
        if propio is not None:
            propio.valor = nuevo_valor
            if datos.descripcion:
                propio.descripcion = datos.descripcion
            registro = propio
        else:
            registro = ConfiguracionUsuario(
                usuario_id=uid,
                clave=clave,
                valor=nuevo_valor,
                descripcion=datos.descripcion or global_fila.descripcion,
                tipo_valor=global_fila.tipo_valor,
                activo=True,
            )
            db.add(registro)
        db.commit()
        db.refresh(registro)
        registro.origen = "usuario"

    # Historial de políticas (T2.3): todo cambio de una clave `politica_*`
    # queda registrado con su justificación. Los préstamos existentes no
    # cambian (conservan su snapshot congelado al desembolso).
    if es_politica:
        from app.models.models import PoliticaHistorial

        db.add(PoliticaHistorial(
            clave=clave,
            valor_anterior=valor_anterior,
            valor_nuevo=nuevo_valor,
            usuario_id=uid,
            justificacion=datos.justificacion,
        ))
        db.commit()

        from app.services.auditoria import registrar_auditoria

        registrar_auditoria(
            db,
            usuario_id=uid,
            tabla_afectada="configuracion_sistema",
            tipo_operacion="UPDATE",
            registro_id=global_fila.id,
            valores_anteriores={"valor": valor_anterior},
            valores_nuevos={"valor": nuevo_valor, "justificacion": datos.justificacion},
            descripcion=f"Cambio de política {clave}",
        )

    return global_fila if uid is None else registro


def obtener_nombre_empresa(db: Session) -> str:
    """Nombre de la empresa para documentos y comunicaciones.

    Se resuelve en cascada: override del usuario (cada prestamista puede
    personalizarla) → global → 'LoanSoft'. Se usa en PDFs, Excel/CSV,
    comprobantes, contratos, reportes, plantillas y mensajes de WhatsApp.
    """
    try:
        valor, _ = resolver_parametro(db, "nombre_empresa", "LoanSoft")
        return (valor or "LoanSoft").strip() or "LoanSoft"
    except Exception:  # noqa: BLE001 - el documento nunca debe fallar por esto
        return "LoanSoft"


def obtener_telefono_empresa(db: Session) -> str:
    """Teléfono de la empresa para mensajes y documentos.

    Cascada: override del usuario → global → variable de entorno
    EMPRESA_TELEFONO → cadena vacía.
    """
    try:
        valor, _ = resolver_parametro(db, "empresa_telefono", "")
        if valor and str(valor).strip():
            return str(valor).strip()
    except Exception:  # noqa: BLE001
        pass
    return (os.getenv("EMPRESA_TELEFONO") or "").strip()


def _validar_mora_escalonas(valor: str) -> str:
    """Tramos de mora escalonada: lista JSON [{dias_desde, tasa}] (T3.4)."""
    import json

    try:
        datos = json.loads(valor)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="mora_escalonas debe ser una lista JSON.")
    if not isinstance(datos, list):
        raise HTTPException(status_code=422, detail="mora_escalonas debe ser una lista JSON.")
    for tramo in datos:
        if not isinstance(tramo, dict) or "dias_desde" not in tramo or "tasa" not in tramo:
            raise HTTPException(
                status_code=422,
                detail="Cada tramo de mora debe tener 'dias_desde' y 'tasa'.",
            )
        try:
            if int(tramo["dias_desde"]) < 1 or float(tramo["tasa"]) < 0:
                raise ValueError
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=422,
                detail="dias_desde debe ser entero >= 1 y tasa numérica >= 0.",
            )
    return valor


def _validar_redondeo_financiero(valor: str) -> str:
    """Unidad y modo del redondeo financiero (T3.5): {"unidad": 100, "modo": "medio_arriba"}."""
    import json

    try:
        datos = json.loads(valor)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="redondeo_financiero debe ser un JSON válido.")
    if not isinstance(datos, dict):
        raise HTTPException(status_code=422, detail="redondeo_financiero debe ser un objeto JSON.")
    try:
        unidad = int(datos.get("unidad") or 1)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="'unidad' debe ser un entero >= 1.")
    if unidad < 1:
        raise HTTPException(status_code=422, detail="'unidad' debe ser un entero >= 1.")
    if datos.get("modo", "medio_arriba") not in ("medio_arriba", "bancario"):
        raise HTTPException(status_code=422, detail="'modo' debe ser 'medio_arriba' o 'bancario'.")
    return valor


def _validar_recordatorio_etapas(valor: str) -> str:
    """Etapas de recordatorio (T6.1): lista JSON [{dias, canales}].

    dias: negativo = antes del vencimiento, 0 = el día, positivo = después.
    canales: subconjunto de whatsapp|push|email (default: los tres).
    """
    import json

    try:
        datos = json.loads(valor)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="recordatorio_etapas debe ser una lista JSON.")
    if not isinstance(datos, list) or not datos:
        raise HTTPException(
            status_code=422,
            detail="recordatorio_etapas debe ser una lista con al menos una etapa.",
        )
    if len(datos) > 10:
        raise HTTPException(status_code=422, detail="Máximo 10 etapas de recordatorio.")
    for etapa in datos:
        if not isinstance(etapa, dict) or "dias" not in etapa:
            raise HTTPException(
                status_code=422,
                detail="Cada etapa necesita 'dias' y opcionalmente 'canales'.",
            )
        try:
            int(etapa["dias"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="'dias' debe ser un entero.")
        canales = etapa.get("canales") or ["whatsapp", "push", "email"]
        if not isinstance(canales, list) or any(
            c not in ("whatsapp", "push", "email") for c in canales
        ):
            raise HTTPException(
                status_code=422,
                detail="Canales válidos: whatsapp, push, email.",
            )
    return valor


def _validar_valor(tipo_valor: str, valor: str) -> str:
    """RF-011: los valores numéricos deben ser no negativos."""
    if tipo_valor in ("float", "int", "number"):
        try:
            numero = float(valor)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="El valor debe ser numérico.")
        if numero < 0:
            raise HTTPException(status_code=422, detail="El valor no puede ser negativo.")
        if tipo_valor == "int" and not numero.is_integer():
            raise HTTPException(status_code=422, detail="El valor debe ser un entero.")
    return valor


def crear_configuracion(db: Session, datos: ConfiguracionCreate):
    """Crea una nueva configuración"""
    config = ConfiguracionSistema(**datos.model_dump())
    db.add(config)
    db.commit()
    db.refresh(config)
    return config
