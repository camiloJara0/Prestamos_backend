from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from fastapi import HTTPException
from app.models.models import Mora, Prestamo, PrestamoCuota, Pago
from app.schemas.mora import MoraCreate, MoraUpdate, MoraOut
from app.core.context import aplicar_filtro_usuario
from app.services.estados_cuota import ESTADOS_PENDIENTES, es_saldada
from datetime import date, timedelta


def _dmonto(m) -> float:
    """Redondeo a centavos en Decimal (Etapa 1, cierre): alinea con el FE."""
    from app.utils.dinero import a_float, redondear

    return a_float(redondear(m))


def obtener_parametro_config(db: Session, clave: str, default_value: str = "0.0") -> float:
    """Obtiene un parámetro de configuración (override del usuario → global), retorna float"""
    from app.services.configuracion import resolver_parametro

    valor, _origen = resolver_parametro(db, clave, default_value)
    if valor is None:
        return float(default_value)
    try:
        return float(valor)
    except ValueError:
        return float(default_value)


def obtener_parametro_texto(db: Session, clave: str, default_value: str = "") -> str:
    """Obtiene un parámetro de configuración (override del usuario → global) como texto."""
    from app.services.configuracion import resolver_parametro

    valor, _origen = resolver_parametro(db, clave, default_value)
    if valor is None:
        return default_value
    return str(valor).strip()


def _mora_suspendida_hasta(db: Session, prestamo) -> date | None:
    """Suspensión de mora congelada en el snapshot (reestructuración, T4.1).

    `politica_json["mora"]["suspendida_hasta"]` = fecha ISO hasta la que NO
    se genera mora. Solo nace del snapshot: la config global no suspende.
    """
    if prestamo is None:
        return None
    import json
    from app.services.politicas import _snapshot_prestamo

    snap = _snapshot_prestamo(prestamo)
    mora_pol = snap.get("mora") if isinstance(snap.get("mora"), dict) else {}
    texto = (mora_pol or {}).get("suspendida_hasta")
    if not texto:
        return None
    try:
        return date.fromisoformat(str(texto))
    except (TypeError, ValueError):
        return None


def resolver_base_mora(db: Session, cuota: PrestamoCuota) -> str:
    """Base sobre la que se genera la mora de la cuota (política del préstamo).

    - sobre_cuota  (default): sobre el valor de la cuota (comportamiento histórico)
    - sobre_capital: sobre el capital pendiente de la cuota
    - sin_mora: no se genera mora

    Se lee del snapshot `Prestamo.politica_pago` (desembolso) o, si el préstamo
    es anterior a la función, de la configuración vigente del usuario.
    """
    prestamo = cuota.prestamo
    if prestamo is None:
        return "sobre_cuota"
    if prestamo.politica_pago:
        import json

        try:
            datos = json.loads(prestamo.politica_pago)
            base = (datos or {}).get("base_mora", "sobre_cuota")
            return base if base in ("sobre_cuota", "sobre_capital", "sin_mora") else "sobre_cuota"
        except (TypeError, ValueError):
            return "sobre_cuota"
    from app.services.politica_pago import resolver_politica_config

    return resolver_politica_config(db).get("base_mora", "sobre_cuota")


def valor_mora_diaria(db: Session, cuota: PrestamoCuota, tasa_forzada: float | None = None, base: float | None = None) -> float:
    """Mora diaria según el modo configurado (RF: porcentaje o valor fijo).

    - mora_tipo = "porcentaje" (default): base * (tasa_mora_diaria / 100)
    - mora_tipo = "fijo": mora_valor_fijo por día de atraso (ej. 3000)
    """
    if tasa_forzada is not None:
        return (base if base is not None else cuota.valor_cuota) * (tasa_forzada / 100)

    modo = obtener_parametro_texto(db, "mora_tipo", "porcentaje").lower()
    if modo == "fijo":
        return obtener_parametro_config(db, "mora_valor_fijo", "0.0")
    tasa_diaria = obtener_parametro_config(db, "tasa_mora_diaria", "0.5") / 100
    return (base if base is not None else cuota.valor_cuota) * tasa_diaria


def tasa_escalonada(escalonas: list | None, dias_mora: int, tasa_default: float) -> float:
    """Tasa diaria según el tramo de días de atraso (T3.4). Función pura.

    `escalonas` = [{"dias_desde": 1, "tasa": 2}, {"dias_desde": 31, "tasa": 4}]
    Gana el tramo con el `dias_desde` más alto que ya se alcanzó.
    """
    if not escalonas:
        return tasa_default
    tramos = []
    for e in escalonas:
        if not isinstance(e, dict):
            continue
        try:
            dias_raw = e.get("dias_desde")
            dias_desde = int(dias_raw) if dias_raw is not None else 1
            tasa = float(e.get("tasa") or 0.0)
        except (TypeError, ValueError):
            continue
        if dias_desde < 1 or tasa < 0:
            continue
        tramos.append((dias_desde, tasa))
    if not tramos:
        return tasa_default
    aplicable = max((t for d, t in tramos if dias_mora >= d), default=None)
    return float(aplicable) if aplicable is not None else tasa_default


def _cargar_escalonas(db: Session) -> list:
    """Tramos de mora escalonada desde la config (JSON opcional)."""
    import json

    texto = obtener_parametro_texto(db, "mora_escalonas", "")
    if not texto:
        return []
    try:
        datos = json.loads(texto)
        return datos if isinstance(datos, list) else []
    except (TypeError, ValueError):
        return []


def parametros_mora(db: Session) -> dict:
    """Configuración de mora vigente del usuario (para calcular y mostrar)."""
    return {
        # 'porcentaje' (% de la cuota/día) o 'fijo' (monto por día)
        "modo": (obtener_parametro_texto(db, "mora_tipo", "porcentaje") or "porcentaje").lower(),
        # 'simple' (lineal) o 'compuesta' (interés sobre interés) - preparado
        # para futuras ampliaciones.
        "tipo": (obtener_parametro_texto(db, "mora_tipo_calculo", "simple") or "simple").lower(),
        "tasa_diaria_pct": obtener_parametro_config(db, "tasa_mora_diaria", "0.5"),
        "valor_fijo": obtener_parametro_config(db, "mora_valor_fijo", "0.0"),
        "dias_gracia": int(obtener_parametro_config(db, "dias_gracia_mora", "3")),
        # Mora escalonada (T3.4): tramos [{dias_desde, tasa}] opcionales.
        "escalonas": _cargar_escalonas(db),
    }


def mora_vigente_cuota(
    db: Session,
    cuota: PrestamoCuota,
    hoy: date | None = None,
    parametros: dict | None = None,
) -> dict:
    """Mora acumulada AL DÍA DE HOY de una cuota, sin persistir nada.

    Es el cálculo en tiempo real que se muestra en el formulario de pago, el
    detalle del préstamo y las métricas. Respeta la configuración del usuario
    (días de gracia, porcentaje o valor fijo) y está preparada para mora
    simple o compuesta. No toca la base de datos.
    """
    hoy = hoy or date.today()
    p = parametros or parametros_mora(db)
    dias_gracia = p["dias_gracia"]

    # Base de mora según la política del préstamo (snapshot o configuración).
    base_mora = p.get("base_mora")
    bases_cache = p.get("_bases_mora")
    if bases_cache is not None and cuota.prestamo_id in bases_cache:
        base_mora = bases_cache[cuota.prestamo_id]
    elif base_mora is None:
        base_mora = resolver_base_mora(db, cuota)

    # Suspensión de mora (T4.1): la reestructuración puede congelarla N días.
    # Tasa efectiva (inicializada con la plana; el tramo escalonado la
    # sustituye más abajo cuando aplica).
    tasa_pct = p["tasa_diaria_pct"]

    suspendida_hasta = _mora_suspendida_hasta(db, cuota.prestamo)
    if suspendida_hasta is not None and hoy <= suspendida_hasta:
        base_mora = "sin_mora"

    dias_atraso = 0
    dias_mora = 0
    if not es_saldada(cuota.estado) and cuota.fecha_vencimiento and cuota.fecha_vencimiento < hoy:
        dias_atraso = (hoy - cuota.fecha_vencimiento).days
        inicio_mora = cuota.fecha_vencimiento + timedelta(days=dias_gracia)
        if hoy > inicio_mora:
            dias_mora = (hoy - inicio_mora).days

    if dias_mora <= 0 or base_mora == "sin_mora":
        valor = 0.0
        valor_diario = 0.0
    else:
        if base_mora == "sobre_capital":
            from app.services.pago import _abonos_cuota

            abonos = _abonos_cuota(db, cuota.id)
            base = max(0.0, _dmonto((cuota.capital or 0.0) - abonos["capital"]))
        else:
            # sobre_cuota (default histórico): valor total de la cuota.
            base = cuota.valor_cuota or 0.0

        from app.utils.dinero import a_decimal

        # Tasa efectiva (escalonada según el tramo, o plana por defecto).
        tasa_pct = tasa_escalonada(p.get("escalonas"), dias_mora, p["tasa_diaria_pct"])

        if base <= 0:
            valor = 0.0
            valor_diario = 0.0
        elif p["modo"] == "fijo":
            valor_diario = p["valor_fijo"]
            valor = _dmonto(a_decimal(valor_diario) * dias_mora)
        else:
            tasa = tasa_pct / 100
            valor_diario = _dmonto(a_decimal(base) * a_decimal(tasa))
            if p["tipo"] == "compuesta":
                valor = _dmonto(a_decimal(base) * ((1 + a_decimal(tasa)) ** dias_mora - 1))
            else:
                valor = _dmonto(a_decimal(valor_diario) * dias_mora)

    return {
        "valor": valor,
        "valor_diario": valor_diario,
        "dias_atraso": dias_atraso,
        "dias_mora": dias_mora,
        "dias_gracia": dias_gracia,
        "en_gracia": dias_atraso > 0 and dias_mora == 0,
        "modo": p["modo"],
        "tipo": p["tipo"],
        "tasa_diaria_pct": p.get("tasa_diaria_pct"),
        "tasa_aplicada_pct": round(tasa_pct, 4) if p["modo"] == "porcentaje" else None,
        "base_mora": base_mora,
        "fecha_vencimiento": cuota.fecha_vencimiento,
    }


def mora_vigente_prestamo(
    db: Session,
    cuotas: list[PrestamoCuota],
    hoy: date | None = None,
) -> dict:
    """Mora vigente agregada de un conjunto de cuotas (mismo día, misma config)."""
    hoy = hoy or date.today()
    p = parametros_mora(db)
    # Base de mora por préstamo (snapshot de política): se resuelve una vez
    # por préstamo en lugar de una consulta por cuota.
    bases: dict[int, str] = {}
    for c in cuotas:
        if c.prestamo_id not in bases:
            bases[c.prestamo_id] = resolver_base_mora(db, c)
    p = {**p, "_bases_mora": bases}
    detalle = [mora_vigente_cuota(db, c, hoy=hoy, parametros=p) for c in cuotas]
    return {
        "total": round(sum(m["valor"] for m in detalle), 2),
        "cuotas_con_mora": sum(1 for m in detalle if m["valor"] > 0),
        "parametros": p,
        "hoy": hoy.isoformat(),
    }


def mora_vigente_total(db: Session, hoy: date | None = None) -> dict:
    """Mora vigente de todas las cuotas vencidas sin pagar (dashboard/reportes).

    Se calcula en tiempo real con la configuración vigente, por lo que no
    depende de que el procesamiento diario haya corrido.
    """
    hoy = hoy or date.today()
    cuotas = (
        aplicar_filtro_usuario(
            db.query(PrestamoCuota).join(Prestamo, PrestamoCuota.prestamo_id == Prestamo.id),
            Prestamo,
        )
        .filter(
            PrestamoCuota.estado.in_(ESTADOS_PENDIENTES),
            PrestamoCuota.fecha_vencimiento < hoy,
        )
        .all()
    )
    return mora_vigente_prestamo(db, cuotas, hoy=hoy)


def get_moras(db: Session, page: int = 1, limit: int = 10):
    """Obtiene las moras en estado generada con paginación B11."""
    query = aplicar_filtro_usuario(db.query(Mora), Mora).filter(Mora.estado == "generada")
    total = query.count()
    offset = (page - 1) * limit
    items = query.order_by(Mora.fecha.desc()).offset(offset).limit(limit).all()
    pages = (total + limit - 1) // limit if total > 0 else 1

    return {
        "items": items,
        "total": total,
        "page": page,
        "pages": pages,
        "limit": limit
    }

def get_moras_prestamo(db: Session, prestamo_id: int):
    """Moras en estado generada de un préstamo, más recientes primero (RF-045).
    IDOR: filtra por dueño del préstamo (admin ve todas)."""
    return (
        aplicar_filtro_usuario(db.query(Mora).join(Prestamo, Mora.prestamo_id == Prestamo.id), Prestamo)
        .filter(Mora.prestamo_id == prestamo_id, Mora.estado == "generada")
        .order_by(Mora.fecha.desc())
        .all()
    )

def get_mora(db: Session, mora_id: int):
    return aplicar_filtro_usuario(db.query(Mora), Mora).filter(Mora.id == mora_id).first()

def update_mora(db: Session, mora_id: int, mora: MoraUpdate, usuario_id=None, ip_address: str | None = None):
    db_mora = get_mora(db, mora_id)
    if not db_mora:
        return None
    anteriores = {"valor": db_mora.valor, "estado": db_mora.estado, "fecha": str(db_mora.fecha)}
    for key, value in mora.dict(exclude_unset=True).items():
        setattr(db_mora, key, value)
    db.commit()
    db.refresh(db_mora)

    from app.services.auditoria import registrar_auditoria
    registrar_auditoria(
        db,
        usuario_id=usuario_id,
        tabla_afectada="moras",
        tipo_operacion="UPDATE",
        registro_id=db_mora.id,
        valores_anteriores=anteriores,
        valores_nuevos={"valor": db_mora.valor, "estado": db_mora.estado, "fecha": str(db_mora.fecha)},
        descripcion=f"Mora #{db_mora.id} editada manualmente",
        ip_address=ip_address,
    )
    return db_mora

def delete_mora(db: Session, mora_id: int, usuario_id=None, ip_address: str | None = None):
    db_mora = get_mora(db, mora_id)
    if db_mora:
        anteriores = {
            "prestamo_id": db_mora.prestamo_id,
            "cuota_id": db_mora.cuota_id,
            "valor": db_mora.valor,
            "estado": db_mora.estado,
        }
        registro_id = db_mora.id
        db.delete(db_mora)
        db.commit()

        from app.services.auditoria import registrar_auditoria
        registrar_auditoria(
            db,
            usuario_id=usuario_id,
            tabla_afectada="moras",
            tipo_operacion="DELETE",
            registro_id=registro_id,
            valores_anteriores=anteriores,
            descripcion=f"Mora #{registro_id} eliminada manualmente",
            ip_address=ip_address,
        )
    return db_mora

def calcular_mora(db: Session, cuota: PrestamoCuota, pago: Pago = None, tasa_forzada: float | None = None) -> Mora | None:
    """
    Persiste la mora de una cuota. El VALOR se obtiene con el mismo cálculo en
    vivo que muestran el formulario de pago, el detalle y las métricas
    (mora_vigente_cuota), de forma que lo registrado nunca diverge de lo
    mostrado. Respeta días de gracia, modo porcentaje/fijo y simple/compuesta.
    """
    # Si cuota está saldada (pagada o capital trasladado), no hay mora
    if es_saldada(cuota.estado):
        return None
    
    # Si la fecha de vencimiento aún no llegó, no hay mora
    if cuota.fecha_vencimiento >= date.today():
        return None
    
    base_mora = resolver_base_mora(db, cuota)
    # Caso especial histórico: cuota parcial pero intereses ya cubiertos no
    # genera mora. Se mantiene solo para base "sobre_cuota"; con
    # "sobre_capital" la mora se calcula sobre el capital pendiente aunque
    # el interés esté cubierto (regla del prestamista).
    if (
        cuota.estado == "parcial"
        and pago
        and pago.interes_pagado == cuota.interes
        and base_mora != "sobre_capital"
    ):
        return None

    vigente = mora_vigente_cuota(db, cuota)
    if tasa_forzada is not None and vigente["dias_mora"] > 0:
        # Tasa alternativa forzada (procesamiento manual): sólo modo porcentaje.
        vigente["valor"] = round(cuota.valor_cuota * (tasa_forzada / 100) * vigente["dias_mora"], 2)

    # Aún en gracia o sin atraso: no se registra mora
    if vigente["dias_mora"] <= 0 or vigente["valor"] <= 0:
        return None

    valor_mora = vigente["valor"]
    dias_atraso = vigente["dias_atraso"]
    
    # Buscar si ya existe una mora registrada para esta cuota
    mora_existente = (
        db.query(Mora)
        .filter(Mora.cuota_id == cuota.id, Mora.estado == "generada")
        .first()
    )
    
    if mora_existente:
        # Actualizar valor y fecha
        mora_existente.valor = valor_mora
        mora_existente.fecha = date.today()
        db.add(mora_existente)
        db.commit()
        return mora_existente
    else:
        # Crear nueva mora (dueño = propietario del préstamo)
        dueño = (
            db.query(Prestamo.usuario_id)
            .filter(Prestamo.id == cuota.prestamo_id)
            .scalar()
        )
        mora = Mora(
            prestamo_id=cuota.prestamo_id,
            cuota_id=cuota.id,
            fecha=date.today(),
            valor=valor_mora,
            estado="generada",
            usuario_id=dueño
        )
        # Cambiar estado de cuota a vencido
        cuota.estado = "vencido"
        db.add(mora)
        db.commit()
        
        # Registrar en auditoria
        from app.services.auditoria import registrar_auditoria
        registrar_auditoria(
            db,
            usuario_id=1,  # Sistema
            tabla_afectada="moras",
            tipo_operacion="CREATE",
            registro_id=mora.id,
            valores_nuevos={
                "cuota_id": mora.cuota_id,
                "prestamo_id": mora.prestamo_id,
                "valor": mora.valor,
                "estado": mora.estado
            },
            descripcion=f"Mora generada automáticamente para cuota #{mora.cuota_id}"
        )

        try:
            from app.services.eventos_mensajeria import notificar_mora_aviso
            notificar_mora_aviso(db, cuota, valor_mora, dias_atraso)
        except Exception:  # noqa: BLE001 - la mensajería no revierte la mora
            pass

        return mora

def procesar_moras(db: Session, tasa_diaria: float = None):
    """
    Procesa moras para todas las cuotas vencidas.
    Si se proporciona tasa_diaria explícitamente se usa como porcentaje;
    si no, cada cuota lee su modo de mora (porcentaje o fijo) de configuración.
    """
    
    query = db.query(PrestamoCuota).filter(
        PrestamoCuota.estado.in_(ESTADOS_PENDIENTES)
    )
    query = aplicar_filtro_usuario(query, PrestamoCuota)

    cuotas = query.all()
    
    moras_generadas = []

    for cuota in cuotas:
        pago = db.query(Pago).filter(Pago.cuota_id == cuota.id).first()
        # modo fijo no se ve afectado por la tasa explícita (es un valor por día)
        modo = obtener_parametro_texto(db, "mora_tipo", "porcentaje").lower()
        if tasa_diaria is not None and modo != "fijo":
            cuota_valor_forzado = tasa_diaria
        else:
            cuota_valor_forzado = None
        mora = calcular_mora(db, cuota, pago, tasa_forzada=cuota_valor_forzado)
        if mora:
            moras_generadas.append(mora)

    # T4.3: tras la facturación diaria de mora, la capitalización del
    # interés vencido no pagado (si la política del préstamo la habilita).
    try:
        from app.services.capitalizacion import procesar_capitalizacion

        capitalizadas = procesar_capitalizacion(db, date.today())
        if capitalizadas:
            print(f"Capitalización: {capitalizadas} cuota(s) con interés trasladado")
    except Exception:  # noqa: BLE001 - la capitalización nunca rompe el cron de mora
        import logging

        logging.getLogger(__name__).exception("Error en capitalización de interés vencido")

    # T5.2: castigo automático de cartera por días de atraso
    # (politica_cartera.castigo_auto_dias; 0 = nunca automático).
    try:
        from app.services.cartera import procesar_castigos

        castigados = procesar_castigos(db, date.today())
        if castigados:
            print(f"Cartera: {castigados} préstamo(s) castigado(s) automáticamente")
    except Exception:  # noqa: BLE001 - el castigo nunca rompe el cron de mora
        import logging

        logging.getLogger(__name__).exception("Error en castigo automático de cartera")

    return moras_generadas