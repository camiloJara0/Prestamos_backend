"""Política de manejo de pago parcial de intereses (RF configurable).

Cada prestamista configura QUÉ ocurre cuando un pago cubre únicamente el
interés de una cuota y no amortiza capital. Seis comportamientos posibles:

1. mantener_parcial  — interés pagado, capital pendiente, cuota PARCIAL
2. trasladar_capital — capital pendiente se suma a la siguiente cuota
3. reamortizar       — capital redistribuido entre cuotas restantes
4. nueva_cuota       — nueva cuota al final del cronograma
5. extender_plazo    — vencimiento(s) movido(s) hacia adelante (prórroga)
6. solo_interes      — solo registra el pago; nada cambia automáticamente

Además parametriza: prioridad de aplicación del pago, generación de mora
(sobre capital / sobre cuota / sin mora) y la variante de interés de la
cuota generada (opción 4).

RESTRICCIÓN DE DISEÑO: la política vigente se CONGELA en el préstamo al
momento del desembolso (`Prestamo.politica_pago`, JSON). Cambios futuros
de la configuración no afectan préstamos ya desembolsados; los préstamos
anteriores a la función (politica NULL) resuelven la configuración
vigente al momento del pago.
"""
import json
from datetime import date

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.models import Prestamo, PrestamoCuota

CLAVE_CONFIG = "politica_pago_interes"

COMPORTAMIENTOS = (
    "mantener_parcial",
    "trasladar_capital",
    "reamortizar",
    "nueva_cuota",
    "extender_plazo",
    "solo_interes",
)
PRIORIDADES = ("mora_interes_capital", "interes_mora_capital", "capital_interes", "personalizada")
BASES_MORA = ("sobre_cuota", "sobre_capital", "sin_mora")
SOBRANTES = ("rechazar",)
MULTI_CUOTA = ("manual", "fifo")
VARIANTES_NUEVA_CUOTA = (
    "solo_capital",
    "capital_interes",
    "interes_recalculado",
    "condiciones_originales",
)
ORDEN_COMPONENTES = ("mora", "interes", "capital")
# Clave de salida por concepto ('mora_pagada' es irregular; el resto '_pagado').
# Conceptos nuevos (seguros/comisiones/gastos, Etapa 5) se agregan aquí.
CLAVE_SALIDA = {"mora": "mora_pagada", "interes": "interes_pagado", "capital": "capital_pagado"}

POLITICA_DEFAULT = {
    "comportamiento": "mantener_parcial",
    "prioridad": "mora_interes_capital",
    "base_mora": "sobre_cuota",
    "extension_periodos": 1,
    "nueva_cuota_interes": "condiciones_originales",
    "orden_personalizado": ["mora", "interes", "capital"],
    # Qué hacer cuando el pago excede la deuda pendiente de la cuota.
    # Etapa 1 solo implementa "rechazar"; saldo_favor/siguiente_cuota en Etapa 3.
    "sobrante": "rechazar",
    # Distribución entre varias cuotas vencidas (T3.2):
    # manual = un pago por cuota (histórico); fifo = el exceso de la cuota
    # principal derrama hacia las siguientes cuotas pendientes en orden.
    "multi_cuota": "manual",
}


# ---------------------------------------------------------------------------
# Resolución y validación
# ---------------------------------------------------------------------------

def _cargar(valor) -> dict:
    """JSON de configuración → dict (tolerante a errores: vacío = default)."""
    if isinstance(valor, dict):
        return valor
    if not valor:
        return {}
    try:
        datos = json.loads(valor)
        return datos if isinstance(datos, dict) else {}
    except (TypeError, ValueError):
        return {}


def fusionar(datos: dict | None) -> dict:
    """Completa un dict parcial con los defaults conocidos."""
    return {**POLITICA_DEFAULT, **(datos or {})}


def validar_politica(datos: dict) -> dict:
    """Valida y normaliza una política; lanza 422 con detalle del error."""
    if not isinstance(datos, dict):
        raise HTTPException(status_code=422, detail="La política debe ser un objeto JSON.")
    datos = fusionar(datos)

    if datos["comportamiento"] not in COMPORTAMIENTOS:
        raise HTTPException(
            status_code=422,
            detail=f"Comportamiento inválido. Opciones: {', '.join(COMPORTAMIENTOS)}",
        )
    if datos["prioridad"] not in PRIORIDADES:
        raise HTTPException(
            status_code=422,
            detail=f"Prioridad inválida. Opciones: {', '.join(PRIORIDADES)}",
        )
    if datos["base_mora"] not in BASES_MORA:
        raise HTTPException(
            status_code=422,
            detail=f"Generación de mora inválida. Opciones: {', '.join(BASES_MORA)}",
        )
    if datos["nueva_cuota_interes"] not in VARIANTES_NUEVA_CUOTA:
        raise HTTPException(
            status_code=422,
            detail=f"Variante de nueva cuota inválida. Opciones: {', '.join(VARIANTES_NUEVA_CUOTA)}",
        )
    if datos.get("sobrante", "rechazar") not in SOBRANTES:
        raise HTTPException(
            status_code=422,
            detail=f"Política de sobrante inválida. Opciones: {', '.join(SOBRANTES)}",
        )
    if datos.get("multi_cuota", "manual") not in MULTI_CUOTA:
        raise HTTPException(
            status_code=422,
            detail=f"Distribución multi-cuota inválida. Opciones: {', '.join(MULTI_CUOTA)}",
        )
    try:
        periodos = int(datos["extension_periodos"])
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="La extensión de plazo debe ser un entero >= 1.")
    if periodos < 1 or periodos > 120:
        raise HTTPException(status_code=422, detail="La extensión de plazo debe estar entre 1 y 120 períodos.")
    datos["extension_periodos"] = periodos

    if datos["prioridad"] == "personalizada":
        orden = [c for c in (datos.get("orden_personalizado") or []) if c in ORDEN_COMPONENTES]
        if len(orden) != len(ORDEN_COMPONENTES):
            raise HTTPException(
                status_code=422,
                detail="La prioridad personalizada debe incluir exactamente: mora, interes y capital.",
            )
        datos["orden_personalizado"] = orden

    return datos


def validar_politica_json(valor: str) -> str:
    """Valida el valor JSON de la configuración y lo devuelve normalizado."""
    try:
        datos = json.loads(valor)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="El valor debe ser un JSON válido.")
    return json.dumps(validar_politica(datos), ensure_ascii=False)


def resolver_politica_config(db: Session, usuario_id: int | None = None) -> dict:
    """Política configurada del dominio 'pagos': override → global → default.

    Delega en el motor general `politicas.py` (fuente única de resolución).
    """
    from app.services.politicas import resolver_config

    return resolver_config(db, "pagos", usuario_id)


def resolver_politica_prestamo(db: Session, prestamo: Prestamo) -> dict:
    """Política EFECTIVA del dominio 'pagos' para un préstamo.

    Delega en el motor general: snapshot `politica_json` (manda) →
    `politica_pago` legacy → configuración vigente. Es el punto único de
    lectura durante el registro de pagos.
    """
    from app.services.politicas import resolver_prestamo

    return resolver_prestamo(db, prestamo, "pagos")


def politica_para_desembolso(db: Session, usuario_id: int | None = None) -> str:
    """Política a congelar en el préstamo nuevo: TODOS los dominios (JSON)."""
    from app.services.politicas import politica_para_desembolso as congelar

    return congelar(db, usuario_id)


# ---------------------------------------------------------------------------
# Detección y asignación
# ---------------------------------------------------------------------------

def es_pago_solo_interes(pago, resumen: dict) -> bool:
    """¿El pago cubre únicamente el interés de la cuota (sin amortizar capital)?

    Disparador de la política: capital ≈ 0, interés > 0 y el interés cubre
    el pendiente de la cuota (la mora acompañante no invalida el disparador).
    """
    capital = round(float(pago.capital_pagado or 0.0), 2)
    interes = round(float(pago.interes_pagado or 0.0), 2)
    interes_pendiente = round(float(resumen.get("interes_pendiente") or 0.0), 2)
    if capital > 0.01 or interes <= 0.01 or interes_pendiente <= 0.01:
        return False
    return interes >= interes_pendiente - 0.01


def _orden_prioridad(politica: dict) -> list[str]:
    prioridad = politica.get("prioridad", "mora_interes_capital")
    if prioridad == "personalizada":
        orden = [c for c in (politica.get("orden_personalizado") or []) if c in ORDEN_COMPONENTES]
        if len(orden) == len(ORDEN_COMPONENTES):
            return orden
    if prioridad == "interes_mora_capital":
        return ["interes", "mora", "capital"]
    if prioridad == "capital_interes":
        return ["capital", "interes", "mora"]
    return ["mora", "interes", "capital"]


def asignar_desglose(resumen: dict, valor: float, politica: dict) -> dict:
    """Reparte `valor` entre los conceptos según la prioridad configurada.

    Waterfall genérico (T3.1): los conceptos válidos se declaran en
    `ORDEN_COMPONENTES` (hoy mora/interes/capital; `conceptos_cargo` de
    seguros/comisiones/gastos se pluga aquí en Etapa 5). Cada concepto se
    cubre hasta su pendiente (`<concepto>_pendiente` en `resumen`); el
    exceso (si lo hay) va al último componente del orden.
    """
    valor = round(max(float(valor or 0.0), 0.0), 2)
    orden = _orden_prioridad(politica)
    pendientes = {
        concepto: max(0.0, round(float(resumen.get(f"{concepto}_pendiente") or 0.0), 2))
        for concepto in orden
    }
    salida = {CLAVE_SALIDA[concepto]: 0.0 for concepto in orden}

    resto = valor
    for concepto in orden:
        tomar = round(min(resto, pendientes[concepto]), 2)
        if tomar > 0:
            clave_salida = CLAVE_SALIDA[concepto]
            salida[clave_salida] = round(salida[clave_salida] + tomar, 2)
            resto = round(resto - tomar, 2)
    if resto > 0.009:
        ultimo = CLAVE_SALIDA[orden[-1]]
        salida[ultimo] = round(salida[ultimo] + resto, 2)
    return salida


# ---------------------------------------------------------------------------
# Aplicación de los 6 comportamientos
# ---------------------------------------------------------------------------

def _snapshot(cuota: PrestamoCuota, campos: tuple[str, ...]) -> dict:
    return {c: getattr(cuota, c) for c in campos}


def _capital_pendiente_cuota(cuota: PrestamoCuota, abonos_prev: dict) -> float:
    """Capital de la cuota aún no amortizado ANTES de este pago."""
    return max(0.0, round((cuota.capital or 0.0) - (abonos_prev.get("capital") or 0.0), 2))


def _cuotas_restantes(db: Session, prestamo: Prestamo, excluir_id: int) -> list[PrestamoCuota]:
    from app.services.estados_cuota import ESTADOS_PENDIENTES

    return (
        db.query(PrestamoCuota)
        .filter(
            PrestamoCuota.prestamo_id == prestamo.id,
            PrestamoCuota.id != excluir_id,
            PrestamoCuota.estado.in_(ESTADOS_PENDIENTES),
        )
        .order_by(PrestamoCuota.numero_cuota.asc())
        .all()
    )


def _crear_cuota_final(
    db: Session,
    prestamo: Prestamo,
    capital_pendiente: float,
    politica: dict,
) -> PrestamoCuota:
    """Crea una cuota nueva al final del cronograma (opción 4 / fallback)."""
    from app.services.prestamo import fecha_vencimiento_cuota, generar_referencia_unica_cuota

    ultima = (
        db.query(PrestamoCuota)
        .filter(PrestamoCuota.prestamo_id == prestamo.id)
        .order_by(PrestamoCuota.numero_cuota.desc())
        .first()
    )
    numero = (ultima.numero_cuota if ultima else 0) + 1
    interes_regular = (
        round((prestamo.interes_total or 0.0) / prestamo.numero_cuotas, 2)
        if prestamo.numero_cuotas
        else 0.0
    )
    variante = politica.get("nueva_cuota_interes", "condiciones_originales")
    if variante == "solo_capital":
        interes_nuevo = 0.0
    elif variante == "interes_recalculado":
        interes_nuevo = round(capital_pendiente * ((prestamo.porcentaje_interes or 0.0) / 100.0), 2)
    else:
        # capital_interes y condiciones_originales: mismo interés regular que
        # el resto del cronograma (en modelo add-on flat coinciden).
        interes_nuevo = interes_regular

    tipo = prestamo.tipo_prestamo
    fecha_base = ultima.fecha_vencimiento if ultima else (prestamo.fecha_prestamo or date.today())
    fecha_nueva = fecha_vencimiento_cuota(
        fecha_base,
        1,
        getattr(tipo, "intervalo_pago", None),
        getattr(tipo, "intervalo_dias", None),
        getattr(tipo, "dias_cobro", None),
    )

    nueva = PrestamoCuota(
        prestamo_id=prestamo.id,
        numero_cuota=numero,
        fecha_vencimiento=fecha_nueva,
        valor_cuota=round(capital_pendiente + interes_nuevo, 2),
        monto_interes=interes_nuevo,
        capital=round(capital_pendiente, 2),
        interes=interes_nuevo,
        mora=0.0,
        referencia_pago=generar_referencia_unica_cuota(prestamo.id, numero),
        estado="pendiente",
    )
    db.add(nueva)
    prestamo.numero_cuotas = (prestamo.numero_cuotas or 0) + 1
    db.flush()
    return nueva


def aplicar_politica(
    db: Session,
    prestamo: Prestamo,
    cuota: PrestamoCuota,
    pago,
    politica: dict,
    abonos_prev: dict,
) -> dict:
    """Aplica el comportamiento configurado a un pago que cubre solo interés.

    Devuelve el detalle para auditoría y reversión (snapshots antes/después).
    La función NO toca `saldo_pendiente` ni registra el Pago (eso lo hace
    `registrar_pago`); solo modifica el cronograma cuando la política lo indica.
    """
    comportamiento = politica.get("comportamiento", "mantener_parcial")
    detalle = {
        "comportamiento": comportamiento,
        "cuotas_afectadas": [],
        "cuotas_generadas": [],
        "prestamo_antes": {"numero_cuotas": prestamo.numero_cuotas},
        "notas": "",
    }

    if comportamiento in ("mantener_parcial", "solo_interes"):
        detalle["notas"] = (
            "Interés cubierto; capital programado permanece pendiente "
            "en la cuota (estado parcial)."
        )
        return detalle

    capital_pendiente = _capital_pendiente_cuota(cuota, abonos_prev)
    if capital_pendiente <= 0.01:
        detalle["notas"] = "Sin capital pendiente: no se requiere transformación del cronograma."
        return detalle

    if comportamiento == "trasladar_capital":
        siguiente = (
            db.query(PrestamoCuota)
            .filter(
                PrestamoCuota.prestamo_id == prestamo.id,
                PrestamoCuota.numero_cuota > cuota.numero_cuota,
                PrestamoCuota.estado.in_(("pendiente", "vencido", "parcial", "prorrogada")),
            )
            .order_by(PrestamoCuota.numero_cuota.asc())
            .first()
        )
        if siguiente is None:
            # Sin cuota siguiente: el capital se traslada a una nueva al final.
            nueva = _crear_cuota_final(db, prestamo, capital_pendiente, politica)
            detalle["cuotas_generadas"].append(nueva.id)
            detalle["notas"] = "Sin cuota siguiente: capital trasladado a cuota nueva al final."
        else:
            campos = ("capital", "valor_cuota")
            antes = _snapshot(siguiente, campos)
            siguiente.capital = round((siguiente.capital or 0.0) + capital_pendiente, 2)
            siguiente.valor_cuota = round((siguiente.valor_cuota or 0.0) + capital_pendiente, 2)
            detalle["cuotas_afectadas"].append({
                "id": siguiente.id,
                "numero": siguiente.numero_cuota,
                "antes": antes,
                "despues": _snapshot(siguiente, campos),
            })
            detalle["notas"] = (
                f"Capital ${capital_pendiente:,.2f} trasladado a la cuota "
                f"#{siguiente.numero_cuota}."
            )
        # La cuota actual queda saldada (interés pagado, capital trasladado).
        detalle["cuotas_afectadas"].append({
            "id": cuota.id,
            "numero": cuota.numero_cuota,
            "antes": {"estado": cuota.estado},
            "despues": {"estado": "pagado"},
        })
        cuota.estado = "pagado"
        return detalle

    if comportamiento == "reamortizar":
        restantes = _cuotas_restantes(db, prestamo, cuota.id)
        if not restantes:
            nueva = _crear_cuota_final(db, prestamo, capital_pendiente, politica)
            detalle["cuotas_generadas"].append(nueva.id)
            detalle["notas"] = "Sin cuotas restantes: capital redistribuido en cuota nueva."
        else:
            n = len(restantes)
            reparto = round(capital_pendiente / n, 2)
            acumulado = 0.0
            for i, c in enumerate(restantes):
                extra = round(capital_pendiente - acumulado, 2) if i == n - 1 else reparto
                acumulado = round(acumulado + extra, 2)
                campos = ("capital", "valor_cuota")
                antes = _snapshot(c, campos)
                c.capital = round((c.capital or 0.0) + extra, 2)
                c.valor_cuota = round((c.capital or 0.0) + (c.interes or 0.0), 2)
                detalle["cuotas_afectadas"].append({
                    "id": c.id,
                    "numero": c.numero_cuota,
                    "antes": antes,
                    "despues": _snapshot(c, campos),
                })
            detalle["notas"] = (
                f"Capital ${capital_pendiente:,.2f} redistribuido entre "
                f"{n} cuota(s) restante(s)."
            )
        detalle["cuotas_afectadas"].append({
            "id": cuota.id,
            "numero": cuota.numero_cuota,
            "antes": {"estado": cuota.estado},
            "despues": {"estado": "pagado"},
        })
        cuota.estado = "pagado"
        return detalle

    if comportamiento == "nueva_cuota":
        nueva = _crear_cuota_final(db, prestamo, capital_pendiente, politica)
        detalle["cuotas_generadas"].append(nueva.id)
        detalle["cuotas_afectadas"].append({
            "id": cuota.id,
            "numero": cuota.numero_cuota,
            "antes": {"estado": cuota.estado},
            "despues": {"estado": "pagado"},
        })
        cuota.estado = "pagado"
        detalle["notas"] = (
            f"Generada cuota #{nueva.numero_cuota} por ${capital_pendiente:,.2f} "
            f"(interés: {politica.get('nueva_cuota_interes')})."
        )
        return detalle

    if comportamiento == "extender_plazo":
        periodos = int(politica.get("extension_periodos") or 1)
        from app.services.prestamo import fecha_vencimiento_cuota

        tipo = prestamo.tipo_prestamo
        afectadas = (
            db.query(PrestamoCuota)
            .filter(
                PrestamoCuota.prestamo_id == prestamo.id,
                PrestamoCuota.numero_cuota >= cuota.numero_cuota,
            )
            .order_by(PrestamoCuota.numero_cuota.asc())
            .all()
        )
        for c in afectadas:
            campos = ("fecha_vencimiento", "estado")
            antes = _snapshot(c, campos)
            c.fecha_vencimiento = fecha_vencimiento_cuota(
                c.fecha_vencimiento,
                periodos,
                getattr(tipo, "intervalo_pago", None),
                getattr(tipo, "intervalo_dias", None),
                getattr(tipo, "dias_cobro", None),
            )
            detalle["cuotas_afectadas"].append({
                "id": c.id,
                "numero": c.numero_cuota,
                "antes": antes,
                "despues": _snapshot(c, campos),
            })
        cuota.estado = "prorrogada"
        # La cuota actual ya tiene su snapshot en el bucle; actualizarlo.
        for af in detalle["cuotas_afectadas"]:
            if af["id"] == cuota.id:
                af["despues"]["estado"] = "prorrogada"
        detalle["notas"] = (
            f"Plazo extendido {periodos} período(s): vencimientos movidos "
            f"hacia adelante sin generación de mora."
        )
        return detalle

    return detalle


# ---------------------------------------------------------------------------
# Reversión (devolución de pagos con transformación de cronograma)
# ---------------------------------------------------------------------------

def revertir_politica(db: Session, historial) -> None:
    """Revierte el cambio estructural aplicado por la política de un pago.

    Restaura los snapshots de `detalle`; lanza 400 si la reversión no es
    segura (p. ej. cuota generada que ya tiene pagos).
    """
    from app.models.models import Pago

    try:
        detalle = json.loads(historial.detalle or "{}")
    except (TypeError, ValueError):
        detalle = {}

    for af in detalle.get("cuotas_afectadas", []):
        c = db.query(PrestamoCuota).filter(PrestamoCuota.id == af.get("id")).first()
        if not c:
            continue
        for campo, valor in (af.get("antes") or {}).items():
            setattr(c, campo, valor)

    generadas = detalle.get("cuotas_generadas") or []
    for cid in generadas:
        c = db.query(PrestamoCuota).filter(PrestamoCuota.id == cid).first()
        if not c:
            continue
        pagos_reales = (
            db.query(Pago)
            .filter(Pago.cuota_id == c.id, Pago.estado_pago != "devuelto")
            .count()
        )
        if pagos_reales > 0:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"La cuota #{c.numero_cuota} generada por la política de pago "
                    "ya tiene pagos registrados; no se puede devolver el pago original."
                ),
            )
        db.delete(c)

    prestamo_antes = detalle.get("prestamo_antes") or {}
    if "numero_cuotas" in prestamo_antes:
        prestamo = db.query(Prestamo).filter(Prestamo.id == historial.prestamo_id).first()
        if prestamo:
            prestamo.numero_cuotas = prestamo_antes["numero_cuotas"]
