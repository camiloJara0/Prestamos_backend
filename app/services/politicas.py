"""Motor de políticas financieras por dominio (Etapa 2, T2.1).

Generaliza el patrón validado con `politica_pago`:

  CONFIG (clave por dominio, cascada usuario→global→default)
      → SNAPSHOT del préstamo (`Prestamo.politica_json`, congelado al
        desembolsar/renovar/refinanciar)
      → RESOLUCIÓN al operar (snapshot manda sobre la config vigente)

Cada dominio se registra en `DOMINIOS` con su clave de configuración, sus
defaults y su validador (HTTPException 422 ante valores inválidos). Añadir
un dominio nuevo (mora, abonos, renovación, cartera) es registrar una
entrada aquí + su validador; ningún servicio de negocio debe leer claves
de política por su cuenta.

Estructura del snapshot (`Prestamo.politica_json`):
    {"pagos": {...}, "mora": {...}, ...}
"""
import json

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.services.politica_pago import (
    CLAVE_CONFIG as CLAVE_PAGOS,
    POLITICA_DEFAULT as DEFAULT_PAGOS,
    validar_politica,
)

# --- Dominio abonos (T3.3): abonos extraordinarios / pagos anticipados ---
DEFAULTS_ABONOS = {
    "permitir": False,
    "minimo": 0.0,
    "maximo": 0.0,
    "efecto": "reducir_plazo",  # único efecto implementado (Etapa 3)
}
EFECTOS_ABONO = ("reducir_plazo",)


def validar_abonos(datos) -> dict:
    """Valida la política de abonos extraordinarios (422 ante valores inválidos)."""
    if not isinstance(datos, dict):
        raise HTTPException(status_code=422, detail="La política de abonos debe ser un objeto JSON.")
    datos = {**DEFAULTS_ABONOS, **datos}
    if not isinstance(datos["permitir"], bool):
        raise HTTPException(status_code=422, detail="'permitir' debe ser true o false.")
    try:
        minimo = round(float(datos["minimo"] or 0.0), 2)
        maximo = round(float(datos["maximo"] or 0.0), 2)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="Los límites del abono deben ser numéricos.")
    if minimo < 0 or maximo < 0:
        raise HTTPException(status_code=422, detail="Los límites del abono no pueden ser negativos.")
    if datos["efecto"] not in EFECTOS_ABONO:
        raise HTTPException(
            status_code=422,
            detail=f"Efecto del abono inválido. Opciones: {', '.join(EFECTOS_ABONO)}",
        )
    datos["minimo"], datos["maximo"] = minimo, maximo
    return datos


# --- Dominio capitalización (T4.3): interés vencido no pagado ---
DEFAULTS_CAPITALIZACION = {
    "habilitada": False,
    "destino": "siguiente_cuota_capital",  # o siguiente_cuota_interes
}
DESTINOS_CAPITALIZACION = ("siguiente_cuota_capital", "siguiente_cuota_interes")


def validar_capitalizacion(datos) -> dict:
    if not isinstance(datos, dict):
        raise HTTPException(status_code=422, detail="La política de capitalización debe ser un objeto JSON.")
    datos = {**DEFAULTS_CAPITALIZACION, **datos}
    if not isinstance(datos["habilitada"], bool):
        raise HTTPException(status_code=422, detail="'habilitada' debe ser true o false.")
    if datos["destino"] not in DESTINOS_CAPITALIZACION:
        raise HTTPException(
            status_code=422,
            detail=f"Destino de capitalización inválido. Opciones: {', '.join(DESTINOS_CAPITALIZACION)}",
        )
    return datos


# --- Dominio renovación (T4.3): elegibilidad de renovación ---
DEFAULTS_RENOVACION = {
    "capital_pagado_min_pct": 0.0,   # default permisivo: no bloquea el flujo actual
    "exigir_sin_vencidas": False,
    "aprobacion": "auto",            # auto | manual
}
APROBACIONES_RENOVACION = ("auto", "manual")


def validar_renovacion(datos) -> dict:
    if not isinstance(datos, dict):
        raise HTTPException(status_code=422, detail="La política de renovación debe ser un objeto JSON.")
    datos = {**DEFAULTS_RENOVACION, **datos}
    try:
        min_pct = float(datos["capital_pagado_min_pct"] or 0.0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="'capital_pagado_min_pct' debe ser numérico.")
    if min_pct < 0 or min_pct > 100:
        raise HTTPException(status_code=422, detail="'capital_pagado_min_pct' debe estar entre 0 y 100.")
    datos["capital_pagado_min_pct"] = min_pct
    if not isinstance(datos["exigir_sin_vencidas"], bool):
        raise HTTPException(status_code=422, detail="'exigir_sin_vencidas' debe ser true o false.")
    if datos["aprobacion"] not in APROBACIONES_RENOVACION:
        raise HTTPException(
            status_code=422,
            detail=f"Aprobación de renovación inválida. Opciones: {', '.join(APROBACIONES_RENOVACION)}",
        )
    return datos


# --- Dominio cartera (T5.2): estados de cobranza y castigo ---
DEFAULTS_CARTERA = {
    "castigo_auto_dias": 0,   # 0 = nunca automático; 90/180/360 según la organización
}


def validar_cartera(datos) -> dict:
    if not isinstance(datos, dict):
        raise HTTPException(status_code=422, detail="La política de cartera debe ser un objeto JSON.")
    datos = {**DEFAULTS_CARTERA, **datos}
    try:
        dias = int(datos["castigo_auto_dias"] or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="'castigo_auto_dias' debe ser un entero >= 0.")
    if dias < 0:
        raise HTTPException(status_code=422, detail="'castigo_auto_dias' no puede ser negativo.")
    datos["castigo_auto_dias"] = dias
    return datos


DOMINIOS = {
    "pagos": {
        "clave": CLAVE_PAGOS,          # politica_pago_interes
        "defaults": DEFAULT_PAGOS,
        "validador": validar_politica,
        "desc": "Pago parcial de intereses: comportamiento, prioridad, base de mora, sobrante",
    },
    "abonos": {
        "clave": "politica_abonos",
        "defaults": DEFAULTS_ABONOS,
        "validador": validar_abonos,
        "desc": "Abonos extraordinarios: permitir, mínimo, máximo, efecto (reducir plazo)",
    },
    "capitalizacion": {
        "clave": "politica_capitalizacion",
        "defaults": DEFAULTS_CAPITALIZACION,
        "validador": validar_capitalizacion,
        "desc": "Capitalización del interés vencido no pagado (habilitada, destino)",
    },
    "renovacion": {
        "clave": "politica_renovacion",
        "defaults": DEFAULTS_RENOVACION,
        "validador": validar_renovacion,
        "desc": "Elegibilidad de renovación: % capital pagado mínimo, sin vencidas, aprobación",
    },
    "cartera": {
        "clave": "politica_cartera",
        "defaults": DEFAULTS_CARTERA,
        "validador": validar_cartera,
        "desc": "Cartera: castigo automático por días de mora (0 = nunca automático)",
    },
    # Dominios futuros (Etapa 6+): registrar aquí su clave/defaults/validador.
}


def _dominio(dominio: str) -> dict:
    if dominio not in DOMINIOS:
        raise HTTPException(status_code=422, detail=f"Dominio de política desconocido: '{dominio}'")
    return DOMINIOS[dominio]


def validar_dominio(dominio: str, datos) -> dict:
    """Valida y normaliza la política de un dominio (422 si es inválida)."""
    return _dominio(dominio)["validador"](datos)


def validar_config_json(dominio: str, valor) -> str:
    """Valida el JSON de una clave de configuración y lo devuelve normalizado."""
    if isinstance(valor, dict):
        datos = valor
    else:
        try:
            datos = json.loads(valor or "{}")
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="El valor debe ser un JSON válido.")
    return json.dumps(validar_dominio(dominio, datos), ensure_ascii=False)


def resolver_config(
    db: Session,
    dominio: str,
    usuario_id: int | None = None,
    tipo_prestamo=None,
) -> dict:
    """Política configurada de un dominio.

    Cascada (Etapa de corrección): override del USUARIO → TIPO DE PRÉSTAMO
    (politica_pago/configuracion_pago si el dominio es 'pagos') → global
    → default. El tipo llena la política específica del producto cuando el
    prestamista no la personalizó en su panel.
    """
    from app.services.configuracion import resolver_parametro

    dom = _dominio(dominio)
    if usuario_id is not None:
        from app.models.models import ConfiguracionUsuario

        propio = (
            db.query(ConfiguracionUsuario)
            .filter(
                ConfiguracionUsuario.usuario_id == usuario_id,
                ConfiguracionUsuario.clave == dom["clave"],
                ConfiguracionUsuario.activo == True,
            )
            .first()
        )
        if propio is not None:
            return {**dom["defaults"], **_cargar_json(propio.valor)}

    # Nivel TIPO DE PRÉSTAMO (solo dominio 'pagos' por ahora).
    if dominio == "pagos" and tipo_prestamo is not None:
        politica_tipo = _cargar_json(getattr(tipo_prestamo, "politica_pago", None))
        configuracion_tipo = _cargar_json(getattr(tipo_prestamo, "configuracion_pago", None))
        combinada = {**politica_tipo, **configuracion_tipo}
        if combinada:
            return {**dom["defaults"], **combinada}

    valor, _origen = resolver_parametro(db, dom["clave"], None)
    return {**dom["defaults"], **_cargar_json(valor)}


def resolver_todas(db: Session, usuario_id: int | None = None, tipo_prestamo=None) -> dict:
    """Todas las políticas configuradas, agrupadas por dominio."""
    return {
        dominio: resolver_config(db, dominio, usuario_id, tipo_prestamo)
        for dominio in DOMINIOS
    }


def politica_para_desembolso(db: Session, usuario_id: int | None = None, tipo_prestamo=None) -> str:
    """JSON completo (todos los dominios) a congelar en el préstamo nuevo."""
    return json.dumps(resolver_todas(db, usuario_id, tipo_prestamo), ensure_ascii=False)


def _cargar_json(valor) -> dict:
    if isinstance(valor, dict):
        return valor
    if not valor:
        return {}
    try:
        datos = json.loads(valor)
        return datos if isinstance(datos, dict) else {}
    except (TypeError, ValueError):
        return {}


def _snapshot_prestamo(prestamo) -> dict:
    """Snapshot del préstamo: `politica_json` (nuevo) → `politica_pago` (legacy)."""
    if getattr(prestamo, "politica_json", None):
        return _cargar_json(prestamo.politica_json)
    if getattr(prestamo, "politica_pago", None):
        # Formato legacy: el JSON era la política del dominio 'pagos' directo.
        legacy = _cargar_json(prestamo.politica_pago)
        return {"pagos": legacy} if legacy else {}
    return {}


def resolver_prestamo(db: Session, prestamo, dominio: str, usuario_id: int | None = None) -> dict:
    """Política EFECTIVA de un dominio para un préstamo.

    Snapshot del préstamo (manda, completado con defaults) → configuración
    vigente. Los cambios posteriores de configuración no afectan préstamos
    ya desembolsados.
    """
    dom = _dominio(dominio)
    snapshot = _snapshot_prestamo(prestamo)
    if dominio in snapshot:
        return {**dom["defaults"], **_cargar_json(snapshot[dominio])}
    # Préstamos anteriores a la función: config vigente al momento del pago.
    return resolver_config(db, dominio, usuario_id)


def resolver_prestamo_todas(db: Session, prestamo, usuario_id: int | None = None) -> dict:
    """Política efectiva completa de un préstamo (todos los dominios)."""
    snapshot = _snapshot_prestamo(prestamo)
    salida = {}
    for dominio, dom in DOMINIOS.items():
        if dominio in snapshot:
            salida[dominio] = {**dom["defaults"], **_cargar_json(snapshot[dominio])}
        else:
            salida[dominio] = resolver_config(db, dominio, usuario_id)
    return salida
