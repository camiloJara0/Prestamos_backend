# Servicio de prestamos : maneja la logica de creacion de prestamos
# calcula interes, monto total, genera cuotas y registra movimiento de capital
# usa transacciones para garantizar consistencia en la DB

import json
import logging
import secrets
import string
from app.utils.dinero import a_decimal, a_float

from sqlalchemy.orm import Session, selectinload
from fastapi import HTTPException
from calendar import monthrange
from datetime import date, timedelta
from dateutil.relativedelta import relativedelta
from sqlalchemy import or_, func

from app.models.models import Prestamo, PrestamoCuota, MovimientoCapital, Capital, Cliente, TipoPrestamo, PrestamoRenovacion, PrestamoPerdido, PrestamoReestructuracion, Mora, Pago
from app.schemas.prestamo import PrestamoCreate
from app.services.capital import get_or_create_capital
from app.core.context import aplicar_filtro_usuario, usuario_actual_id
from app.utils.frecuencia import parsear_dias_cobro
from app.utils.pagination import paginate

logger = logging.getLogger(__name__)


def _d(monto) -> float:
    """Redondeo a centavos en Decimal (Etapa 1, cierre).

    Reemplaza `round()` de Python (redondeo bancario) por ROUND_HALF_UP,
    alineando el backend con el frontend y eliminando divergencias de
    centavos por punto flotante en la generación de cronogramas.
    """
    from app.utils.dinero import a_float, redondear

    return a_float(redondear(monto))


def _redondeo_financiero(db: Session, monto: float) -> float:
    """Redondeo financiero configurable (T3.5): unidad y modo desde config.

    Clave `redondeo_financiero` JSON: {"unidad": 1|10|100|..., "modo":
    "medio_arriba"|"bancario"}. Default unidad=1 → sin cambio. Aplica al
    valor de cuota regular; la última absorbe el residuo (cuadre intacto).
    """
    try:
        import json as _json
        from app.services.configuracion import resolver_parametro
        from app.utils.dinero import a_float, redondear_a_unidad

        valor, _origen = resolver_parametro(db, "redondeo_financiero", None)
        datos = _json.loads(valor) if valor else {}
        unidad = int(datos.get("unidad") or 1)
        modo = datos.get("modo", "medio_arriba")
        return a_float(redondear_a_unidad(monto, unidad, modo))
    except Exception:  # noqa: BLE001 - sin redondeo especial si falla la config
        return round(monto, 2)


def _construir_snapshot(
    db: Session,
    usuario_id: int | None,
    overrides: dict | None = None,
    tipo_prestamo=None,
) -> str | None:
    """JSON completo de políticas a congelar en el préstamo nuevo (T2.2).

    Cascada: override del USUARIO → TIPO DE PRÉSTAMO → global → default.
    `overrides` permite excepciones por préstamo (UI: 'Condiciones
    específicas'); cada dominio se valida (422 ante valores inválidos).
    El desembolso nunca falla por la resolución de política, pero un
    override inválido SÍ se rechaza (es una decisión explícita del usuario).
    """
    try:
        import json as _json
        from app.services import politicas as politicas_svc

        base = politicas_svc.resolver_todas(db, usuario_id, tipo_prestamo)
    except Exception:  # noqa: BLE001
        logger.exception("No se pudo resolver la política para el desembolso")
        return None

    for dominio, datos in (overrides or {}).items():
        base[dominio] = politicas_svc.validar_dominio(dominio, datos)
    return _json.dumps(base, ensure_ascii=False)


def _politica_legacy(snapshot: str | None) -> str | None:
    """Espejo del dominio 'pagos' en `politica_pago` (compatibilidad de lectura).

    Devuelve el JSON SERIALIZADO del dominio 'pagos' (el formato legacy que
    `resolver_politica_prestamo` espera): el snapshot completo es
    {"pagos": {...}, ...}; el espejo es '{"comportamiento": ...}'.
    """
    if not snapshot:
        return None
    try:
        datos = json.loads(snapshot).get("pagos")
        return json.dumps(datos, ensure_ascii=False) if isinstance(datos, dict) else None
    except (TypeError, ValueError):
        return None


def generar_referencia_unica_cuota(prestamo_id: int, numero_cuota: int) -> str:
    """
    Genera un código de referencia de pago único e impredecible para cada cuota.
    Ejemplo de salida: REF-P12C1-9F2B
    """
    caracteres = string.ascii_uppercase + string.digits
    hash_aleatorio = ''.join(secrets.choice(caracteres) for _ in range(4))
    return f"REF-P{prestamo_id}C{numero_cuota}-{hash_aleatorio}"


def fecha_dia_fijo_mes(
    fecha_base: date,
    numero_cuota: int,
    dias_cobro,
) -> date:
    """Enésima fecha de cobro en los días fijos del mes posteriores a fecha_base."""
    dias = parsear_dias_cobro(dias_cobro) or [30]
    if numero_cuota <= 0:
        return fecha_base
    anio, mes = fecha_base.year, fecha_base.month
    anterior: date | None = None
    contador = 0
    while True:
        ultimo_dia = monthrange(anio, mes)[1]
        for dia in dias:
            actual = date(anio, mes, min(dia, ultimo_dia))
            if actual <= fecha_base:
                continue
            if anterior is not None and actual <= anterior:
                continue
            contador += 1
            anterior = actual
            if contador == numero_cuota:
                return actual
        mes += 1
        if mes > 12:
            mes = 1
            anio += 1


def fecha_vencimiento_cuota(
    fecha_base: date,
    numero_cuota: int,
    intervalo_pago: str | None = "mensual",
    intervalo_dias: int | None = None,
    dias_cobro=None,
) -> date:
    """RF-076: fecha de vencimiento de la cuota según el intervalo de cobro del tipo de préstamo."""
    intervalo = intervalo_pago or "mensual"
    if intervalo == "quincenal":
        return fecha_base + timedelta(days=15 * numero_cuota)
    if intervalo == "bimestral":
        return fecha_base + relativedelta(months=2 * numero_cuota)
    if intervalo == "personalizado":
        return fecha_base + timedelta(days=(intervalo_dias or 30) * numero_cuota)
    if intervalo == "dias_fijos":
        return fecha_dia_fijo_mes(fecha_base, numero_cuota, dias_cobro)
    return fecha_base + relativedelta(months=numero_cuota)


def dias_intervalo(tipo: TipoPrestamo | None) -> int:
    """Días promedio entre cuotas según la periodicidad del tipo de préstamo."""
    if not tipo:
        return 30
    intervalo = getattr(tipo, "intervalo_pago", None) or "mensual"
    if intervalo == "quincenal":
        return 15
    if intervalo == "bimestral":
        return 60
    if intervalo == "personalizado":
        return int(getattr(tipo, "intervalo_dias", None) or 30)
    if intervalo == "dias_fijos":
        dias = parsear_dias_cobro(getattr(tipo, "dias_cobro", None)) or [30]
        return max(1, round(30 / len(dias)))
    return 30


def calcular_interes_total(
    capital: float,
    porcentaje: float,
    numero_cuotas: int,
    aplicacion: str = "por_pago",
    dias_entre_cuotas: int = 30,
) -> float:
    """Total de intereses según el modo de aplicación del tipo de préstamo.

    - "por_pago": el % se cobra por cada cuota/pago (4 cuotas = 4 × %).
    - "mensual": el % es mensual y se cobra por los meses cubiertos
      (4 cuotas quincenales = 2 meses = 2 × %).
    """
    if aplicacion == "mensual":
        meses = max(1, round(numero_cuotas * dias_entre_cuotas / 30))
        return _d(a_decimal(capital) * a_decimal(porcentaje) / 100 * meses)
    return _d(a_decimal(capital) * a_decimal(porcentaje) / 100 * numero_cuotas)


def simular_prestamo(
    db: Session,
    tipo_id: int,
    capital: float,
    cuotas: int,
    porcentaje: float | None = None,
    fecha: date | None = None,
) -> dict:
    """RF-081/HU-6.2: simulación server-side con EXACTAMENTE la misma lógica de montos y
    fechas que crear_prestamo (interés por cuota, R1 intervalos) — CA-R6-3."""
    tipo = (
        db.query(TipoPrestamo)
        .filter(TipoPrestamo.id == tipo_id, TipoPrestamo.estado == "activo")
        .first()
    )
    if not tipo:
        raise HTTPException(status_code=404, detail="Tipo de préstamo no encontrado o inactivo")
    if capital <= 0:
        raise HTTPException(status_code=400, detail="El capital debe ser mayor a 0")
    if cuotas < 1:
        raise HTTPException(status_code=400, detail="El plazo debe ser al menos 1 cuota")
    if tipo.max_cuotas and cuotas > tipo.max_cuotas:
        raise HTTPException(
            status_code=400,
            detail=f"El plazo no puede superar las {tipo.max_cuotas} cuotas del tipo de préstamo",
        )

    pct = porcentaje if porcentaje is not None else (tipo.interes_mensual or 0.0)

    interes_total = calcular_interes_total(
        capital,
        pct,
        cuotas,
        aplicacion=getattr(tipo, "aplicacion_interes", "por_pago") or "por_pago",
        dias_entre_cuotas=dias_intervalo(tipo),
    )
    monto_total = round(capital + interes_total, 2)
    valor_cuota = round(monto_total / cuotas, 2)

    hoy = fecha or date.today()
    calendario = []
    for i in range(1, cuotas + 1):
        fecha = fecha_vencimiento_cuota(
            hoy, i, tipo.intervalo_pago, tipo.intervalo_dias, tipo.dias_cobro
        )
        val = (
            round(monto_total - (valor_cuota * (cuotas - 1)), 2)
            if i == cuotas
            else valor_cuota
        )
        calendario.append({"numero_cuota": i, "fecha_vencimiento": fecha, "valor_cuota": val})

    from app.services.contratos import etiqueta_frecuencia

    return {
        "tipo_prestamo_id": tipo.id,
        "tipo_nombre": tipo.nombre,
        "capital": capital,
        "porcentaje_interes": pct,
        "numero_cuotas": cuotas,
        "interes_total": interes_total,
        "monto_total": monto_total,
        "valor_cuota": valor_cuota,
        "fecha_primera_cuota": calendario[0]["fecha_vencimiento"],
        "frecuencia": etiqueta_frecuencia(tipo.intervalo_pago, tipo.intervalo_dias, tipo.dias_cobro),
        "calendario": calendario,
    }


def get_planes_publicos(db: Session, prestamista_id: int | None = None) -> list[dict]:
    """RF-081/HU-6.1: planes activos con campos públicos seguros (sin estados internos).

    Si `prestamista_id` viene dado, devuelve solo los planes de ese usuario
    (enlace personalizado /solicitud?prestamista=ID).
    """
    from app.services.contratos import etiqueta_frecuencia

    query = db.query(TipoPrestamo).filter(TipoPrestamo.estado == "activo")
    if prestamista_id is not None:
        query = query.filter(TipoPrestamo.usuario_id == prestamista_id)
    tipos = (
        query
        .order_by(TipoPrestamo.interes_mensual.asc(), TipoPrestamo.id.asc())
        .all()
    )
    return [
        {
            "id": t.id,
            "nombre": t.nombre,
            "descripcion": t.descripcion,
            "interes_mensual": t.interes_mensual,
            "max_cuotas": t.max_cuotas,
            "intervalo_pago": t.intervalo_pago or "mensual",
            "intervalo_dias": t.intervalo_dias,
            "dias_cobro": t.dias_cobro,
            "frecuencia": etiqueta_frecuencia(t.intervalo_pago, t.intervalo_dias, t.dias_cobro),
        }
        for t in tipos
    ]


def crear_prestamo(db: Session, prestamo: PrestamoCreate, usuario_id: int, ip_address: str | None = None):
    # Dueño del préstamo: usuario autenticado que realiza la operación.
    # (Las rutas pasan el id numérico del token; fallback al contexto.)
    dueño = usuario_id if isinstance(usuario_id, int) else usuario_actual_id.get()

    cliente = aplicar_filtro_usuario(db.query(Cliente), Cliente).filter(
        Cliente.id == prestamo.cliente_id, Cliente.estado == "activo"
    ).first()
    if not cliente:
        raise HTTPException(status_code=404, detail="Cliente no encontrado o inactivo")

    cuotas_vencidas = (
        db.query(PrestamoCuota)
        .join(Prestamo, PrestamoCuota.prestamo_id == Prestamo.id)
        .filter(
            Prestamo.usuario_id == dueño,
            Prestamo.cliente_id == prestamo.cliente_id,
            PrestamoCuota.estado.in_(["vencido", "parcial", "prorrogada"]),
            PrestamoCuota.fecha_vencimiento < date.today()
        )
        .all()
    )

    if cuotas_vencidas:
        cuotas_pendientes = len(cuotas_vencidas)
        valor_pendiente = sum(c.valor_cuota for c in cuotas_vencidas)
        raise HTTPException(
            status_code=400,
            detail=f"Cliente tiene {cuotas_pendientes} cuota(s) vencida(s) sin pagar. Monto pendiente: ${valor_pendiente:,.2f}. Debe pagar antes de solicitar nuevo préstamo."
        )

    tipo_prestamo = aplicar_filtro_usuario(db.query(TipoPrestamo), TipoPrestamo).filter(
        TipoPrestamo.id == prestamo.tipo_prestamo_id,
        TipoPrestamo.estado == "activo"
    ).first()
    if not tipo_prestamo:
        raise HTTPException(status_code=404, detail="Tipo de préstamo no encontrado o inactivo")

    # RF: respetar la fecha informada por el usuario (préstamos con fecha anterior).
    fecha_base = prestamo.fecha_prestamo or date.today()

    # RF aislamiento: SOLO el capital del usuario autenticado.
    capital = aplicar_filtro_usuario(db.query(Capital), Capital).first()
    if not capital or capital.monto_total < prestamo.capital_prestado:
        raise HTTPException(status_code=400, detail="Capital insuficiente para otorgar el préstamo")

    snapshot_politica = _construir_snapshot(
        db, dueño, getattr(prestamo, "politica_especifica", None), tipo_prestamo
    )
    db_prestamo = Prestamo(
        cliente_id=prestamo.cliente_id,
        tipo_prestamo_id=prestamo.tipo_prestamo_id,
        fecha_prestamo=fecha_base,
        capital_prestado=prestamo.capital_prestado,
        porcentaje_interes=prestamo.porcentaje_interes,
        numero_cuotas=prestamo.numero_cuotas,
        estado="activo",
        usuario_id=dueño,
        # Políticas congeladas al desembolso: cambios futuros de la
        # configuración no afectan este préstamo. `politica_pago` queda como
        # espejo legacy del dominio 'pagos' hasta migrar todas las lecturas.
        politica_json=snapshot_politica,
        politica_pago=_politica_legacy(snapshot_politica),
    )
    
    db_prestamo.interes_total = calcular_interes_total(
        prestamo.capital_prestado,
        prestamo.porcentaje_interes,
        prestamo.numero_cuotas,
        aplicacion=getattr(tipo_prestamo, "aplicacion_interes", "por_pago") or "por_pago",
        dias_entre_cuotas=dias_intervalo(tipo_prestamo),
    )
    db_prestamo.monto_total = _d(a_decimal(prestamo.capital_prestado) + a_decimal(db_prestamo.interes_total))
    # T3.5: redondeo financiero configurable del valor de cuota (unidad 1 = sin cambio).
    db_prestamo.valor_cuota = _redondeo_financiero(
        db, _d(a_decimal(db_prestamo.monto_total) / prestamo.numero_cuotas)
    )
    db_prestamo.saldo_pendiente = db_prestamo.monto_total

    db.add(db_prestamo)
    db.flush()

    cuota_regular = db_prestamo.valor_cuota
    interes_regular = _d(a_decimal(db_prestamo.interes_total) / prestamo.numero_cuotas)
    capital_regular = _d(a_decimal(prestamo.capital_prestado) / prestamo.numero_cuotas)

    for i in range(1, prestamo.numero_cuotas + 1):
        fecha_vencimiento = fecha_vencimiento_cuota(
            fecha_base, i, tipo_prestamo.intervalo_pago, tipo_prestamo.intervalo_dias,
            tipo_prestamo.dias_cobro,
        )

        if i == prestamo.numero_cuotas:
            val_cuota = _d(a_decimal(db_prestamo.monto_total) - a_decimal(cuota_regular) * (prestamo.numero_cuotas - 1))
            val_interes = _d(a_decimal(db_prestamo.interes_total) - a_decimal(interes_regular) * (prestamo.numero_cuotas - 1))
            val_capital = _d(a_decimal(prestamo.capital_prestado) - a_decimal(capital_regular) * (prestamo.numero_cuotas - 1))
        else:
            val_cuota = cuota_regular
            val_interes = interes_regular
            val_capital = capital_regular

        cuota = PrestamoCuota(
            prestamo_id=db_prestamo.id,
            numero_cuota=i,
            fecha_vencimiento=fecha_vencimiento,
            valor_cuota=val_cuota,
            monto_interes=val_interes,
            capital=val_capital,
            interes=val_interes,
            mora=0.0,
            referencia_pago=generar_referencia_unica_cuota(db_prestamo.id, i),  # <-- REFERENCIA AUTO-GENERADA
            estado="pendiente"
        )
        db.add(cuota)
    
    capital.monto_total -= prestamo.capital_prestado
    movimiento = MovimientoCapital(
        tipo_movimiento="prestamo_otorgado",
        descripcion=f"Préstamo #{db_prestamo.id} al cliente {cliente.nombre}",
        valor=prestamo.capital_prestado,
        fecha=date.today(),
        prestamo_id=db_prestamo.id,
        usuario_id=dueño
    )
    db.add(movimiento)
    
    db.commit()
    db.refresh(db_prestamo)
    
    from app.services.auditoria import registrar_auditoria
    registrar_auditoria(
        db,
        usuario_id=usuario_id,
        tabla_afectada="prestamos",
        tipo_operacion="CREATE",
        registro_id=db_prestamo.id,
        valores_nuevos={
            "cliente_id": db_prestamo.cliente_id,
            "capital_prestado": db_prestamo.capital_prestado,
            "porcentaje_interes": db_prestamo.porcentaje_interes,
            "numero_cuotas": db_prestamo.numero_cuotas,
            "monto_total": db_prestamo.monto_total,
            "estado": db_prestamo.estado
        },
        descripcion=f"Préstamo creado para cliente {cliente.nombre}",
        ip_address=ip_address,
    )

    _correo_prestamo_creado(db, db_prestamo, cliente, usuario_id)

    try:
        # Resumen inicial del préstamo por WhatsApp al cliente (no revierte).
        from app.services.eventos_mensajeria import notificar_prestamo_creado

        primera = (
            db.query(PrestamoCuota)
            .filter(
                PrestamoCuota.prestamo_id == db_prestamo.id,
                PrestamoCuota.numero_cuota == 1,
            )
            .first()
        )
        notificar_prestamo_creado(db, db_prestamo, cliente, primera)
    except Exception:  # noqa: BLE001
        pass

    try:
        # RF-080: eventos de vencimiento en la agenda; idempotente, no revierte el préstamo.
        from app.services.agenda import generar_eventos_cuota

        generar_eventos_cuota(db, db_prestamo.id)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "[PRESTAMOS] Fallo generando eventos de agenda del préstamo #%s: %s",
            db_prestamo.id, exc,
        )
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            logger.error(
                "[PRESTAMOS] No se pudo limpiar la sesión tras el fallo de agenda del préstamo #%s",
                db_prestamo.id,
            )

    return db_prestamo


def _usuario_para_aviso(db: Session, usuario_id):
    """El aviso debe llegar aunque se pase el email (sub del JWT) o el id numérico."""
    from app.models.models import Usuario

    valor = str(usuario_id)
    if valor.isdigit():
        usuario = db.query(Usuario).filter(Usuario.id == int(valor)).first()
        if usuario:
            return usuario
    return db.query(Usuario).filter(Usuario.email == valor).first()


def _correo_prestamo_creado(db: Session, prestamo, cliente, usuario_id: int) -> None:
    """RF-061: aviso por correo al usuario responsable (sin plantilla: texto
    directo, ya que el canal principal para clientes es WhatsApp y la
    plantilla 'prestamo_creado' migró a WhatsApp). Un fallo no revierte."""
    try:
        from app.services.email import enviar_correo
        from app.services.configuracion import obtener_nombre_empresa

        usuario = _usuario_para_aviso(db, usuario_id)
        if not usuario:
            return
        empresa = obtener_nombre_empresa(db)
        enviado = enviar_correo(
            usuario.email,
            f"Préstamo #{{}} registrado".format(prestamo.id),
            (
                f"<p>Hola {usuario.nombre},</p>"
                f"<p>Se registró el préstamo #{prestamo.id} por "
                f"${prestamo.capital_prestado:,.0f} a {prestamo.numero_cuotas} "
                f"cuotas (cliente {cliente.nombre}). — {empresa}</p>"
            ),
            texto_plano=(
                f"Se registró el préstamo #{prestamo.id} por "
                f"${prestamo.capital_prestado:,.0f} a {prestamo.numero_cuotas} "
                f"cuotas (cliente {cliente.nombre}). — {empresa}"
            ),
        )
        if not enviado:
            logger.warning(
                "[PRESTAMOS] Aviso de creación del préstamo #%s no entregado por correo (SMTP no disponible).",
                prestamo.id,
            )
    except Exception as exc:  # noqa: BLE001 - el fallo de correo no revierte la creación
        logger.error(
            "[PRESTAMOS] Fallo enviando correo de creación del préstamo #%s: %s",
            prestamo.id, exc,
        )
        # El préstamo ya quedó commiteado; se limpia la sesión para que la
        # serialización de la respuesta no falle con PendingRollbackError.
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            logger.error(
                "[PRESTAMOS] No se pudo limpiar la sesión tras el fallo de correo del préstamo #%s",
                prestamo.id,
            )


def get_prestamos(
    db: Session, 
    page: int = 1, 
    limit: int = 10, 
    estado: str = "activo",
    cliente_id: int = None, 
    fecha_desde: date = None, 
    fecha_hasta: date = None,
    busqueda: str = None
):
    query = (
        aplicar_filtro_usuario(db.query(Prestamo), Prestamo)
        .join(Cliente)
    )
    if estado and estado != "todos":
        query = query.filter(Prestamo.estado == estado)
    if cliente_id:
        query = query.filter(Prestamo.cliente_id == cliente_id)
    if fecha_desde:
        query = query.filter(Prestamo.fecha_prestamo >= fecha_desde)
    if fecha_hasta:
        query = query.filter(Prestamo.fecha_prestamo <= fecha_hasta)
    if busqueda:
        query = query.join(Cliente).filter(
            or_(Cliente.nombre.ilike(f"%{busqueda}%"), Cliente.cedula.ilike(f"%{busqueda}%"))
        )
    
    query = query.order_by(Prestamo.id.desc())
    return paginate(query, page=page, limit=limit)


def obtener_prestamo(db: Session, prestamo_id: int):
    query = aplicar_filtro_usuario(db.query(Prestamo), Prestamo).options(
        selectinload(Prestamo.cliente),
        selectinload(Prestamo.tipo_prestamo),
        selectinload(Prestamo.cuotas),
        selectinload(Prestamo.pagos),
    )
    return query.filter(Prestamo.id == prestamo_id).first()


def _elegibilidad_renovacion(db: Session, prestamo_original: Prestamo, renovacion) -> None:
    """Reglas de elegibilidad de renovación (T4.3, dominio 'renovacion').

    Defaults permisivos (min 0%, sin_vencidas false, aprobación auto): el
    flujo actual no cambia salvo que el prestamista configure la política.
    """
    from app.services import politicas as politicas_svc
    from app.services.estados_cuota import ESTADOS_PENDIENTES
    from datetime import date as _date

    politica = politicas_svc.resolver_prestamo(db, prestamo_original, "renovacion")
    min_pct = politica.get("capital_pagado_min_pct") or 0.0
    if min_pct > 0:
        pendientes = (
            db.query(PrestamoCuota)
            .filter(
                PrestamoCuota.prestamo_id == prestamo_original.id,
                PrestamoCuota.estado.in_(ESTADOS_PENDIENTES),
            )
            .all()
        )
        capital_pendiente = sum((c.capital or 0.0) for c in pendientes)
        capital_prestado = prestamo_original.capital_prestado or 0.0
        pagado_pct = (
            ((capital_prestado - capital_pendiente) / capital_prestado * 100)
            if capital_prestado > 0 else 0.0
        )
        if pagado_pct < min_pct:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Renovación no elegible: capital pagado {pagado_pct:.1f}% "
                    f"(mínimo requerido: {min_pct:.1f}%)."
                ),
            )
    if politica.get("exigir_sin_vencidas"):
        vencidas = (
            db.query(PrestamoCuota)
            .filter(
                PrestamoCuota.prestamo_id == prestamo_original.id,
                PrestamoCuota.estado.in_(ESTADOS_PENDIENTES),
                PrestamoCuota.fecha_vencimiento < _date.today(),
            )
            .count()
        )
        if vencidas > 0:
            raise HTTPException(
                status_code=400,
                detail="Renovación no elegible: el préstamo tiene cuotas vencidas sin pagar.",
            )
    if politica.get("aprobacion") == "manual" and not getattr(renovacion, "aprobada", False):
        raise HTTPException(
            status_code=400,
            detail="La política de renovación exige aprobación manual (envía 'aprobada': true).",
        )


def _capital_disponible(db: Session, usuario_id: int | None) -> float:
    fila = (
        db.query(Capital)
        .filter(Capital.usuario_id == usuario_id)
        .first()
        if usuario_id is not None
        else db.query(Capital).first()
    )
    return float(fila.monto_total or 0.0) if fila is not None else 0.0


def _desglose_renovacion(db: Session, prestamo: Prestamo) -> dict:
    """Separa el saldo pendiente del préstamo en capital, interés y mora."""
    from app.services.estados_cuota import ESTADOS_PENDIENTES
    from app.services.pago import _abonos_cuota, resumen_deuda_prestamo

    cuotas = (
        db.query(PrestamoCuota)
        .filter(
            PrestamoCuota.prestamo_id == prestamo.id,
            PrestamoCuota.estado.in_(ESTADOS_PENDIENTES),
        )
        .all()
    )
    capital = a_decimal(0)
    interes = a_decimal(0)
    for c in cuotas:
        abonos = _abonos_cuota(db, c.id)
        capital += a_decimal(c.capital or 0.0) - a_decimal(abonos.get("capital") or 0.0)
        interes += a_decimal(c.interes or 0.0) - a_decimal(abonos.get("interes") or 0.0)
    capital = max(capital, a_decimal(0))
    interes = max(interes, a_decimal(0))
    mora = a_decimal(0)
    try:
        resumen = resumen_deuda_prestamo(db, prestamo)
        mora = a_decimal(resumen.get("mora_pendiente") or 0.0)
    except Exception:  # noqa: BLE001
        mora = a_decimal(0)
    capital_f = _d(capital)
    interes_f = _d(interes)
    mora_f = _d(mora)
    return {
        "capital": capital_f,
        "interes": interes_f,
        "mora": mora_f,
        "total": _d(a_decimal(capital_f) + a_decimal(interes_f) + a_decimal(mora_f)),
        "saldo_pendiente": float(prestamo.saldo_pendiente or 0.0),
        "cuotas_pendientes": len(cuotas),
    }


def _aplicar_abono_renovacion(abono: float, desglose: dict) -> dict:
    restante = a_decimal(abono)

    def _tomar(monto: float) -> float:
        nonlocal restante
        if restante <= a_decimal(0):
            return 0.0
        tomado = min(a_decimal(monto), restante)
        restante -= tomado
        return _d(tomado)

    mora_pagada = _tomar(desglose["mora"])
    interes_pagado = _tomar(desglose["interes"])
    capital_pagado = _tomar(desglose["capital"])
    mora_restante = _d(a_decimal(desglose["mora"]) - a_decimal(mora_pagada))
    interes_restante = _d(a_decimal(desglose["interes"]) - a_decimal(interes_pagado))
    capital_restante = _d(a_decimal(desglose["capital"]) - a_decimal(capital_pagado))
    return {
        "mora_pagada": mora_pagada,
        "interes_pagado": interes_pagado,
        "capital_pagado": capital_pagado,
        "mora_restante": mora_restante,
        "interes_restante": interes_restante,
        "capital_restante": capital_restante,
    }


def _planificar_renovacion(db: Session, prestamo: Prestamo, datos, tipo_prestamo=None) -> dict:
    desglose = _desglose_renovacion(db, prestamo)
    if desglose["total"] <= 0.01:
        raise HTTPException(
            status_code=400, detail="El préstamo no tiene saldo pendiente para renovar"
        )
    abono = _d(a_decimal(datos.abono or 0.0))
    if abono < 0:
        raise HTTPException(status_code=400, detail="El abono no puede ser negativo")
    if abono > _d(a_decimal(desglose["total"]) + a_decimal(0.01)):
        raise HTTPException(
            status_code=400, detail="El abono no puede ser mayor al saldo pendiente"
        )
    aplicado = _aplicar_abono_renovacion(abono, desglose)

    monto_nuevo_valor = getattr(datos, "monto_nuevo", None)
    if monto_nuevo_valor is None:
        monto_nuevo = aplicado["capital_restante"]
    else:
        monto_nuevo = _d(a_decimal(monto_nuevo_valor))
    if monto_nuevo <= 0:
        raise HTTPException(
            status_code=400, detail="El monto nuevo del préstamo debe ser mayor a 0"
        )
    if monto_nuevo < _d(a_decimal(aplicado["capital_restante"]) - a_decimal(0.01)):
        raise HTTPException(
            status_code=400,
            detail=(
                "El monto nuevo debe cubrir al menos el capital pendiente "
                f"(${aplicado['capital_restante']:,.2f})"
            ),
        )

    porcentaje = float(datos.porcentaje_interes or 0.0)
    if porcentaje < 0:
        raise HTTPException(
            status_code=400, detail="El porcentaje de interés no puede ser negativo"
        )
    numero_cuotas = int(datos.numero_cuotas or 0)
    if numero_cuotas < 1:
        raise HTTPException(
            status_code=400, detail="Debe haber al menos 1 cuota"
        )

    interes_anterior = _d(
        a_decimal(aplicado["interes_restante"]) + a_decimal(aplicado["mora_restante"])
    )
    aplicacion = getattr(tipo_prestamo, "aplicacion_interes", "por_pago") or "por_pago"
    dias_entre_cuotas = dias_intervalo(tipo_prestamo)
    interes_nuevo = _d(
        calcular_interes_total(
            monto_nuevo,
            porcentaje,
            numero_cuotas,
            aplicacion=aplicacion,
            dias_entre_cuotas=dias_entre_cuotas,
        )
    )
    interes_total = _d(a_decimal(interes_anterior) + a_decimal(interes_nuevo))
    monto_total = _d(a_decimal(monto_nuevo) + a_decimal(interes_total))
    valor_cuota = _redondeo_financiero(
        db, _d(a_decimal(monto_total) / numero_cuotas)
    )

    capital_regular = _d(a_decimal(monto_nuevo) / numero_cuotas)
    interes_regular = _d(a_decimal(interes_total) / numero_cuotas)
    cuotas: list[dict] = []
    for i in range(1, numero_cuotas + 1):
        if i == numero_cuotas:
            v_cap = _d(a_decimal(monto_nuevo) - a_decimal(capital_regular) * (numero_cuotas - 1))
            v_int = _d(a_decimal(interes_total) - a_decimal(interes_regular) * (numero_cuotas - 1))
        else:
            v_cap = capital_regular
            v_int = interes_regular
        v_cuota = _d(a_decimal(v_cap) + a_decimal(v_int))
        fecha = fecha_vencimiento_cuota(
            datos.fecha_renovacion,
            i,
            tipo_prestamo.intervalo_pago if tipo_prestamo else None,
            tipo_prestamo.intervalo_dias if tipo_prestamo else None,
            tipo_prestamo.dias_cobro if tipo_prestamo else None,
        )
        cuotas.append(
            {
                "numero_cuota": i,
                "fecha_vencimiento": fecha,
                "valor_cuota": v_cuota,
                "capital": v_cap,
                "interes": v_int,
                "mora": 0.0,
                "estado": "pendiente",
                "saldo": v_cuota,
                "aplicado": None,
                "nota": None,
            }
        )

    capital_adicional = _d(
        a_decimal(monto_nuevo) - a_decimal(aplicado["capital_restante"])
    )
    capital_requerido = max(
        0.0, _d(a_decimal(monto_nuevo) - a_decimal(desglose["capital"]))
    )
    capital_disponible = _capital_disponible(db, prestamo.usuario_id)
    return {
        "prestamo_id": prestamo.id,
        "saldo_pendiente_actual": desglose["saldo_pendiente"],
        "capital_pendiente": desglose["capital"],
        "interes_pendiente": desglose["interes"],
        "mora_pendiente": desglose["mora"],
        "total_pendiente": desglose["total"],
        "abono": abono,
        "abono_aplicado_mora": aplicado["mora_pagada"],
        "abono_aplicado_interes": aplicado["interes_pagado"],
        "abono_aplicado_capital": aplicado["capital_pagado"],
        "capital_absorbido": aplicado["capital_restante"],
        "capital_adicional": capital_adicional,
        "monto_nuevo": monto_nuevo,
        "porcentaje_interes": porcentaje,
        "numero_cuotas": numero_cuotas,
        "fecha_renovacion": datos.fecha_renovacion,
        "interes_anterior": interes_anterior,
        "interes_nuevo": interes_nuevo,
        "interes_total": interes_total,
        "monto_total": monto_total,
        "valor_cuota": valor_cuota,
        "capital_requerido": capital_requerido,
        "capital_disponible": capital_disponible,
        "capital_suficiente": capital_disponible + 0.01 >= capital_requerido,
        "cuotas": cuotas,
    }


def _preparar_renovacion(db: Session, prestamo_id: int, renovacion, usuario_id=None) -> tuple[Prestamo, dict]:
    prestamo_original = (
        aplicar_filtro_usuario(db.query(Prestamo), Prestamo)
        .filter(Prestamo.id == prestamo_id)
        .first()
    )
    if not prestamo_original:
        raise HTTPException(status_code=404, detail="Prestamo no encontrado")
    if prestamo_original.estado in ["pagado", "perdido", "renovado"]:
        raise HTTPException(
            status_code=400,
            detail=f"No se puede renovar un prestamo en estado {prestamo_original.estado}",
        )
    tipo_renovacion = (
        db.query(TipoPrestamo)
        .filter(TipoPrestamo.id == prestamo_original.tipo_prestamo_id)
        .first()
    )
    _elegibilidad_renovacion(db, prestamo_original, renovacion)
    plan = _planificar_renovacion(db, prestamo_original, renovacion, tipo_renovacion)
    return prestamo_original, plan


def simular_renovacion(db: Session, prestamo_id: int, renovacion, usuario_id=None) -> dict:
    _, plan = _preparar_renovacion(db, prestamo_id, renovacion, usuario_id)
    return plan


def renovar_prestamo(db: Session, prestamo_id: int, renovacion, usuario_id=None, ip_address: str | None = None):
    prestamo_original, plan = _preparar_renovacion(db, prestamo_id, renovacion, usuario_id)
    if plan["capital_requerido"] > 0 and not plan["capital_suficiente"]:
        raise HTTPException(
            status_code=400,
            detail=(
                "Capital insuficiente para la renovación: se requieren "
                f"${plan['capital_requerido']:,.2f} y hay disponibles "
                f"${plan['capital_disponible']:,.2f}"
            ),
        )
    dueño = prestamo_original.usuario_id
    tipo_renovacion = (
        db.query(TipoPrestamo)
        .filter(TipoPrestamo.id == prestamo_original.tipo_prestamo_id)
        .first()
    )
    snapshot_politica = _construir_snapshot(db, dueño, tipo_prestamo=tipo_renovacion)

    try:
        nuevo_prestamo = Prestamo(
            cliente_id=prestamo_original.cliente_id,
            tipo_prestamo_id=prestamo_original.tipo_prestamo_id,
            fecha_prestamo=renovacion.fecha_renovacion,
            capital_prestado=plan["monto_nuevo"],
            porcentaje_interes=plan["porcentaje_interes"],
            interes_total=plan["interes_total"],
            monto_total=plan["monto_total"],
            numero_cuotas=plan["numero_cuotas"],
            valor_cuota=plan["valor_cuota"],
            saldo_pendiente=plan["monto_total"],
            estado="activo",
            observaciones=renovacion.observaciones,
            usuario_id=dueño,
            politica_json=snapshot_politica,
            politica_pago=_politica_legacy(snapshot_politica),
        )
        db.add(nuevo_prestamo)
        db.flush()

        for cuota_plan in plan["cuotas"]:
            db.add(
                PrestamoCuota(
                    prestamo_id=nuevo_prestamo.id,
                    numero_cuota=cuota_plan["numero_cuota"],
                    fecha_vencimiento=cuota_plan["fecha_vencimiento"],
                    valor_cuota=cuota_plan["valor_cuota"],
                    monto_interes=cuota_plan["interes"],
                    capital=cuota_plan["capital"],
                    interes=cuota_plan["interes"],
                    mora=0.0,
                    referencia_pago=generar_referencia_unica_cuota(
                        nuevo_prestamo.id, cuota_plan["numero_cuota"]
                    ),
                    estado="pendiente",
                )
            )

        from app.services.estados_cuota import ESTADOS_PENDIENTES

        db.query(PrestamoCuota).filter(
            PrestamoCuota.prestamo_id == prestamo_original.id,
            PrestamoCuota.estado.in_(ESTADOS_PENDIENTES),
        ).update({"estado": "refinanciada"}, synchronize_session=False)
        db.query(Mora).filter(
            Mora.prestamo_id == prestamo_original.id,
            Mora.estado == "generada",
        ).update({"estado": "cancelada"}, synchronize_session=False)
        prestamo_original.estado = "renovado"
        prestamo_original.saldo_pendiente = 0.0

        renovacion_registro = PrestamoRenovacion(
            prestamo_anterior_id=prestamo_original.id,
            prestamo_nuevo_id=nuevo_prestamo.id,
            fecha=renovacion.fecha_renovacion,
            observaciones=renovacion.observaciones,
            usuario_id=dueño,
            capital_anterior=plan["capital_pendiente"],
            interes_anterior=plan["interes_pendiente"],
            mora_anterior=plan["mora_pendiente"],
            abono=plan["abono"],
            monto_nuevo=plan["monto_nuevo"],
            interes_nuevo=plan["interes_nuevo"],
        )
        db.add(renovacion_registro)

        delta_capital = _d(
            a_decimal(plan["monto_nuevo"]) - a_decimal(plan["capital_pendiente"])
        )
        if delta_capital != 0 or plan["abono"] > 0:
            capital_obj = (
                db.query(Capital).filter(Capital.usuario_id == dueño).first()
            )
            if capital_obj is None:
                capital_obj = Capital(usuario_id=dueño, monto_total=0.0)
                db.add(capital_obj)
            if delta_capital != 0:
                capital_obj.monto_total = _d(
                    a_decimal(capital_obj.monto_total or 0.0) - a_decimal(delta_capital)
                )
                if delta_capital > 0:
                    db.add(
                        MovimientoCapital(
                            tipo_movimiento="prestamo_otorgado",
                            descripcion=(
                                f"Renovación préstamo #{prestamo_original.id} → "
                                f"#{nuevo_prestamo.id} (capital adicional)"
                            ),
                            valor=delta_capital,
                            fecha=renovacion.fecha_renovacion,
                            prestamo_id=nuevo_prestamo.id,
                            usuario_id=dueño,
                        )
                    )
                else:
                    db.add(
                        MovimientoCapital(
                            tipo_movimiento="pago_recibido",
                            descripcion=(
                                f"Renovación préstamo #{prestamo_original.id}: "
                                "capital no renovado"
                            ),
                            valor=_d(a_decimal(0) - a_decimal(delta_capital)),
                            fecha=renovacion.fecha_renovacion,
                            prestamo_id=nuevo_prestamo.id,
                            usuario_id=dueño,
                        )
                    )

        db.commit()
        db.refresh(nuevo_prestamo)

        from app.services.auditoria import registrar_auditoria
        registrar_auditoria(
            db,
            usuario_id=usuario_id,
            tabla_afectada="prestamos_renovaciones",
            tipo_operacion="CREATE",
            registro_id=renovacion_registro.id,
            valores_nuevos={
                "prestamo_anterior_id": prestamo_original.id,
                "prestamo_nuevo_id": nuevo_prestamo.id,
                "capital_anterior": plan["capital_pendiente"],
                "interes_anterior": plan["interes_pendiente"],
                "mora_anterior": plan["mora_pendiente"],
                "abono": plan["abono"],
                "monto_nuevo": plan["monto_nuevo"],
                "interes_nuevo": plan["interes_nuevo"],
                "monto_total": plan["monto_total"],
            },
            descripcion=(
                f"Renovación del préstamo #{prestamo_original.id} → "
                f"nuevo préstamo #{nuevo_prestamo.id}"
            ),
            ip_address=ip_address,
        )
        return nuevo_prestamo

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error al renovar el prestamo: {str(e)}")


def marcar_prestamo_perdido(db: Session, prestamo_id: int, datos, usuario_id=None, ip_address: str | None = None):
    # IDOR: solo préstamos propios (admin ve todos).
    prestamo = aplicar_filtro_usuario(db.query(Prestamo), Prestamo).filter(Prestamo.id == prestamo_id).first()
    if not prestamo:
        raise HTTPException(status_code=404, detail="Prestamo no encontrado")
    if prestamo.estado in ["pagado", "perdido", "renovado"]:
        raise HTTPException(status_code=400, detail=f"No se puede marcar como perdido un prestamo en estado {prestamo.estado}")

    dueño = prestamo.usuario_id
    valor_perdido = prestamo.saldo_pendiente

    try:
        perdido = PrestamoPerdido(
            prestamo_id=prestamo.id,
            fecha=datos.fecha,
            valor_perdido=valor_perdido,
            motivo=datos.motivo,
            usuario_id=dueño
        )
        db.add(perdido)

        prestamo.estado = "perdido"

        capital_obj = (
            db.query(Capital)
            .filter(Capital.usuario_id == dueño)
            .first()
        )
        if capital_obj:
            capital_obj.monto_total -= valor_perdido

        movimiento = MovimientoCapital(
            tipo_movimiento="perdida",
            descripcion=f"Prestamo {prestamo.id} marcado como perdido",
            valor=valor_perdido,
            fecha=datos.fecha,
            prestamo_id=prestamo.id,
            usuario_id=dueño
        )
        db.add(movimiento)

        db.commit()
        db.refresh(prestamo)

        from app.services.auditoria import registrar_auditoria
        registrar_auditoria(
            db,
            usuario_id=usuario_id,
            tabla_afectada="prestamos_perdidos",
            tipo_operacion="CREATE",
            registro_id=perdido.id,
            valores_nuevos={
                "prestamo_id": prestamo.id,
                "valor_perdido": valor_perdido,
                "motivo": datos.motivo,
            },
            descripcion=f"Préstamo #{prestamo.id} declarado perdido",
            ip_address=ip_address,
        )
        return {
            "prestamo": prestamo,
            "valor_perdido": valor_perdido,
            "motivo": datos.motivo,
            "fecha": datos.fecha  
        }

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error al marcar prestamo como perdido: {str(e)}")


def ajustar_capital_prestamo(db: Session, prestamo_id: int, nuevo_capital: float, usuario_id: int, ip_address: str | None = None):
    # IDOR: solo préstamos propios (admin ve todos).
    db_prestamo = aplicar_filtro_usuario(db.query(Prestamo), Prestamo).filter(Prestamo.id == prestamo_id).first()
    if not db_prestamo:
        raise HTTPException(status_code=404, detail="Préstamo no encontrado")
    
    if db_prestamo.estado != "activo":
        raise HTTPException(status_code=400, detail="Solo se pueden ajustar préstamos activos")
    if nuevo_capital is None or float(nuevo_capital) <= 0:
        raise HTTPException(status_code=400, detail="El capital debe ser mayor a 0")
    nuevo_capital = round(float(nuevo_capital), 2)

    diferencia = round(nuevo_capital - db_prestamo.capital_prestado, 2)

    if diferencia > 0:
        disponible = _capital_disponible(db, db_prestamo.usuario_id)
        if disponible + 0.01 < diferencia:
            raise HTTPException(status_code=400, detail="Capital insuficiente para el ajuste")
    
    capital_anterior = db_prestamo.capital_prestado
    db_prestamo.capital_prestado = nuevo_capital
    
    db_prestamo.interes_total = round(
        nuevo_capital * (db_prestamo.porcentaje_interes / 100) * db_prestamo.numero_cuotas, 2
    )
    db_prestamo.monto_total = round(nuevo_capital + db_prestamo.interes_total, 2)
    db_prestamo.valor_cuota = round(db_prestamo.monto_total / db_prestamo.numero_cuotas, 2)

    # El saldo pendiente descuenta lo ya efectivamente pagado (RF-034)
    pagado_no_devuelto = (
        db.query(func.coalesce(func.sum(Pago.capital_pagado + Pago.interes_pagado), 0.0))
        .filter(Pago.prestamo_id == prestamo_id, Pago.estado_pago != "devuelto")
        .scalar()
    )
    db_prestamo.saldo_pendiente = max(0.0, round(db_prestamo.monto_total - pagado_no_devuelto, 2))
    
    cuotas = db.query(PrestamoCuota).filter(
        PrestamoCuota.prestamo_id == prestamo_id,
        PrestamoCuota.estado.in_(["pendiente", "vencido", "prorrogada"])
    ).all()
    
    for cuota in cuotas:
        cuota.valor_cuota = db_prestamo.valor_cuota
        cuota.monto_interes = round(db_prestamo.interes_total / db_prestamo.numero_cuotas, 2)
        cuota.capital = round(nuevo_capital / db_prestamo.numero_cuotas, 2)
        cuota.interes = round(db_prestamo.interes_total / db_prestamo.numero_cuotas, 2)
    
    capital = (
        db.query(Capital)
        .filter(Capital.usuario_id == db_prestamo.usuario_id)
        .first()
    )
    if capital is not None and diferencia != 0:
        capital.monto_total = round(capital.monto_total - diferencia, 2)

    if diferencia != 0:
        movimiento = MovimientoCapital(
            tipo_movimiento="ajuste_prestamo",
            descripcion=f"Ajuste de capital en préstamo #{prestamo_id}: ${capital_anterior:,.2f} → ${nuevo_capital:,.2f}",
            valor=abs(diferencia),
            fecha=date.today(),
            prestamo_id=prestamo_id,
            usuario_id=db_prestamo.usuario_id
        )
        db.add(movimiento)
    
    db.commit()
    db.refresh(db_prestamo)
    
    from app.services.auditoria import registrar_auditoria
    registrar_auditoria(
        db,
        usuario_id=usuario_id,
        tabla_afectada="prestamos",
        tipo_operacion="UPDATE",
        registro_id=prestamo_id,
        valores_anteriores={
            "capital_prestado": capital_anterior
        },
        valores_nuevos={
            "capital_prestado": db_prestamo.capital_prestado,
            "monto_total": db_prestamo.monto_total,
            "valor_cuota": db_prestamo.valor_cuota
        },
        descripcion=f"Capital ajustado: ${capital_anterior:,.2f} → ${nuevo_capital:,.2f}",
        ip_address=ip_address,
    )
    
    return db_prestamo


def simular_ajuste_capital(db: Session, prestamo_id: int, nuevo_capital: float, usuario_id=None) -> dict:
    db_prestamo = (
        aplicar_filtro_usuario(db.query(Prestamo), Prestamo)
        .filter(Prestamo.id == prestamo_id)
        .first()
    )
    if not db_prestamo:
        raise HTTPException(status_code=404, detail="Préstamo no encontrado")
    if db_prestamo.estado != "activo":
        raise HTTPException(status_code=400, detail="Solo se pueden ajustar préstamos activos")
    if nuevo_capital is None or float(nuevo_capital) <= 0:
        raise HTTPException(status_code=400, detail="El capital debe ser mayor a 0")
    nuevo_capital = round(float(nuevo_capital), 2)
    capital_anterior = float(db_prestamo.capital_prestado or 0.0)
    diferencia = round(nuevo_capital - capital_anterior, 2)
    capital_requerido = max(0.0, diferencia)
    capital_disponible = _capital_disponible(db, db_prestamo.usuario_id)
    interes_total = round(
        nuevo_capital * (db_prestamo.porcentaje_interes / 100) * db_prestamo.numero_cuotas,
        2,
    )
    monto_total = round(nuevo_capital + interes_total, 2)
    valor_cuota = round(monto_total / db_prestamo.numero_cuotas, 2)
    pagado_no_devuelto = (
        db.query(func.coalesce(func.sum(Pago.capital_pagado + Pago.interes_pagado), 0.0))
        .filter(
            Pago.prestamo_id == prestamo_id,
            Pago.estado_pago != "devuelto",
        )
        .scalar()
    )
    saldo_pendiente = max(0.0, round(monto_total - pagado_no_devuelto, 2))
    cuotas = (
        db.query(PrestamoCuota)
        .filter(PrestamoCuota.prestamo_id == prestamo_id)
        .order_by(PrestamoCuota.numero_cuota.asc())
        .all()
    )
    proyeccion = []
    for cuota in cuotas:
        afectada = cuota.estado in ("pendiente", "vencido", "prorrogada")
        capital_cuota = (
            round(nuevo_capital / db_prestamo.numero_cuotas, 2)
            if afectada
            else float(cuota.capital or 0.0)
        )
        interes_cuota = (
            round(interes_total / db_prestamo.numero_cuotas, 2)
            if afectada
            else float(cuota.interes or 0.0)
        )
        valor = valor_cuota if afectada else float(cuota.valor_cuota or 0.0)
        proyeccion.append(
            {
                "numero_cuota": cuota.numero_cuota,
                "fecha_vencimiento": cuota.fecha_vencimiento,
                "valor_cuota": valor,
                "capital": capital_cuota,
                "interes": interes_cuota,
                "mora": float(cuota.mora or 0.0),
                "estado": cuota.estado,
                "saldo": valor,
                "aplicado": None,
                "nota": "Recalculada" if afectada else "Sin cambios",
            }
        )
    return {
        "prestamo_id": prestamo_id,
        "capital_anterior": capital_anterior,
        "nuevo_capital": nuevo_capital,
        "interes_total": interes_total,
        "monto_total": monto_total,
        "valor_cuota": valor_cuota,
        "saldo_pendiente": saldo_pendiente,
        "capital_requerido": capital_requerido,
        "capital_disponible": capital_disponible,
        "capital_suficiente": capital_disponible + 0.01 >= capital_requerido,
        "cuotas": proyeccion,
    }


def reestructurar_prestamo(db: Session, prestamo_id: int, datos, usuario_id: int, ip_address: str | None = None):
    """
    Renegocia plazo e interés de un préstamo en mora generando un plan de cuotas
    nuevo vinculado al préstamo original, sin cancelar el histórico (RF-035).
    """
    prestamo = aplicar_filtro_usuario(db.query(Prestamo), Prestamo).filter(Prestamo.id == prestamo_id).first()
    if not prestamo:
        raise HTTPException(status_code=404, detail="Préstamo no encontrado")
    if prestamo.estado != "activo":
        raise HTTPException(status_code=400, detail=f"No se puede reestructurar un préstamo en estado {prestamo.estado}")

    tipo_reestructuracion = db.query(TipoPrestamo).filter(TipoPrestamo.id == prestamo.tipo_prestamo_id).first()

    hoy = date.today()

    cuotas_vencidas = db.query(PrestamoCuota).filter(
        PrestamoCuota.prestamo_id == prestamo_id,
        PrestamoCuota.estado.in_(["vencido", "parcial", "prorrogada"]),
        PrestamoCuota.fecha_vencimiento < hoy,
    ).count()
    moras_generadas = db.query(Mora).filter(
        Mora.prestamo_id == prestamo_id, Mora.estado == "generada"
    ).count()
    if cuotas_vencidas == 0 and moras_generadas == 0:
        raise HTTPException(
            status_code=400,
            detail="El préstamo no tiene cuotas vencidas; la reestructuración aplica solo a préstamos en mora",
        )

    # Una reestructuración múltiple exige cerrar la anterior (RF-035)
    activa = (
        db.query(PrestamoReestructuracion)
        .filter(
            PrestamoReestructuracion.prestamo_id == prestamo_id,
            PrestamoReestructuracion.estado == "activa",
        )
        .first()
    )
    if activa:
        activa.estado = "cerrada"

    # Absorber del plan a generar todas las cuotas sin pagos (se reemplazan)
    cuotas_previas = (
        db.query(PrestamoCuota)
        .filter(
            PrestamoCuota.prestamo_id == prestamo_id,
            PrestamoCuota.estado.in_(["pendiente", "vencido", "prorrogada"]),
        )
        .all()
    )
    ids_con_pago = {
        fila[0]
        for fila in db.query(Pago.cuota_id)
        .filter(Pago.cuota_id.in_([c.id for c in cuotas_previas]))
        .distinct()
        .all()
    } if cuotas_previas else set()
    ids_eliminar = [c.id for c in cuotas_previas if c.id not in ids_con_pago]

    if ids_eliminar:
        db.query(Mora).filter(Mora.cuota_id.in_(ids_eliminar)).update(
            {"estado": "cancelada"}, synchronize_session=False
        )
        db.query(PrestamoCuota).filter(PrestamoCuota.id.in_(ids_eliminar)).delete(
            synchronize_session=False
        )

    # Cuotas parciales conservadas: su residual sigue exigible y no se refinancia
    parciales = (
        db.query(PrestamoCuota)
        .filter(PrestamoCuota.prestamo_id == prestamo_id, PrestamoCuota.estado == "parcial")
        .all()
    )
    pagado_por_cuota = dict(
        db.query(Pago.cuota_id, func.coalesce(func.sum(Pago.valor_pagado), 0.0))
        .filter(
            Pago.cuota_id.in_([c.id for c in parciales]),
            Pago.estado_pago != "devuelto",
        )
        .group_by(Pago.cuota_id)
        .all()
    ) if parciales else {}
    residuales = round(
        sum(max(c.valor_cuota - pagado_por_cuota.get(c.id, 0.0), 0.0) for c in parciales), 2
    )

    saldo_anterior = round(prestamo.saldo_pendiente, 2)
    base = round(max(saldo_anterior - residuales, 0.0), 2)
    if base <= 0:
        raise HTTPException(status_code=400, detail="No hay saldo pendiente para reestructurar")

    interes_nuevo = round(base * (datos.porcentaje_interes / 100) * datos.numero_cuotas, 2)
    plan_total = round(base + interes_nuevo, 2)

    pagado_total = round(prestamo.monto_total - saldo_anterior, 2)
    prestamo.interes_total = round(prestamo.interes_total + interes_nuevo, 2)
    prestamo.saldo_pendiente = round(residuales + plan_total, 2)
    prestamo.monto_total = round(pagado_total + prestamo.saldo_pendiente, 2)
    prestamo.porcentaje_interes = datos.porcentaje_interes
    prestamo.valor_cuota = round(plan_total / datos.numero_cuotas, 2)

    reestructuracion = PrestamoReestructuracion(
        prestamo_id=prestamo_id,
        fecha=hoy,
        motivo=datos.motivo,
        saldo_anterior=saldo_anterior,
        numero_cuotas=datos.numero_cuotas,
        porcentaje_interes=datos.porcentaje_interes,
        valor_cuota=prestamo.valor_cuota,
        monto_plan=plan_total,
        estado="activa",
        usuario_id=prestamo.usuario_id,
    )
    db.add(reestructuracion)
    db.flush()

    max_numero = (
        db.query(func.max(PrestamoCuota.numero_cuota))
        .filter(PrestamoCuota.prestamo_id == prestamo_id)
        .scalar()
        or 0
    )

    capital_regular = round(base / datos.numero_cuotas, 2)
    interes_regular = round(interes_nuevo / datos.numero_cuotas, 2)
    for i in range(datos.numero_cuotas):
        if i == datos.numero_cuotas - 1:
            val_capital = round(base - capital_regular * (i), 2)
            val_interes = round(interes_nuevo - interes_regular * (i), 2)
        else:
            val_capital = capital_regular
            val_interes = interes_regular
        numero = max_numero + i + 1
        db.add(PrestamoCuota(
            prestamo_id=prestamo_id,
            numero_cuota=numero,
            fecha_vencimiento=fecha_vencimiento_cuota(
                datos.fecha_inicio, i,
                tipo_reestructuracion.intervalo_pago if tipo_reestructuracion else None,
                tipo_reestructuracion.intervalo_dias if tipo_reestructuracion else None,
                tipo_reestructuracion.dias_cobro if tipo_reestructuracion else None,
            ),
            valor_cuota=round(val_capital + val_interes, 2),
            monto_interes=val_interes,
            capital=val_capital,
            interes=val_interes,
            mora=0.0,
            estado="pendiente",
            referencia_pago=generar_referencia_unica_cuota(prestamo_id, numero),
            reestructuracion_id=reestructuracion.id,
        ))

    db.commit()
    db.refresh(reestructuracion)

    # T4.1: congelar la generación de mora N días desde la reestructuración.
    # Se escribe en el snapshot del préstamo (dominio 'mora' → suspendida_hasta),
    # es un cambio EXPLÍCITO y autorizado del proceso de reestructuración y
    # queda cubierto por la auditoría de esta operación.
    congelar_dias = int(getattr(datos, "congelar_mora_dias", 0) or 0)
    if congelar_dias > 0:
        try:
            import json as _json
            from datetime import timedelta as _timedelta

            snap = {}
            if prestamo.politica_json:
                try:
                    snap = _json.loads(prestamo.politica_json)
                except (TypeError, ValueError):
                    snap = {}
            if not isinstance(snap, dict):
                snap = {}
            mora_politica = snap.get("mora") if isinstance(snap.get("mora"), dict) else {}
            mora_politica["suspendida_hasta"] = str(hoy + _timedelta(days=congelar_dias))
            snap["mora"] = mora_politica
            prestamo.politica_json = _json.dumps(snap, ensure_ascii=False)
            db.commit()
        except Exception:  # noqa: BLE001 - el freeze nunca revierte la reestructuración
            logger.exception("No se pudo registrar el congelamiento de mora")

    from app.services.auditoria import registrar_auditoria
    registrar_auditoria(
        db,
        usuario_id=usuario_id,
        tabla_afectada="prestamos_reestructuraciones",
        tipo_operacion="CREATE",
        registro_id=reestructuracion.id,
        valores_nuevos={
            "prestamo_id": prestamo_id,
            "saldo_anterior": saldo_anterior,
            "numero_cuotas": datos.numero_cuotas,
            "porcentaje_interes": datos.porcentaje_interes,
            "monto_plan": plan_total,
        },
        descripcion=(
            f"Reestructuración del préstamo #{prestamo_id}: {datos.numero_cuotas} cuotas al "
            f"{datos.porcentaje_interes}% — motivo: {datos.motivo}"
        ),
        ip_address=ip_address,
    )

    return reestructuracion

def simular_reestructuracion(db: Session, prestamo_id: int, datos, usuario_id=None) -> dict:
    prestamo = (
        aplicar_filtro_usuario(db.query(Prestamo), Prestamo)
        .filter(Prestamo.id == prestamo_id)
        .first()
    )
    if not prestamo:
        raise HTTPException(status_code=404, detail="Préstamo no encontrado")
    if prestamo.estado != "activo":
        raise HTTPException(
            status_code=400,
            detail=f"No se puede reestructurar un préstamo en estado {prestamo.estado}",
        )
    tipo_reestructuracion = (
        db.query(TipoPrestamo)
        .filter(TipoPrestamo.id == prestamo.tipo_prestamo_id)
        .first()
    )
    hoy = date.today()
    cuotas_vencidas = (
        db.query(PrestamoCuota)
        .filter(
            PrestamoCuota.prestamo_id == prestamo_id,
            PrestamoCuota.estado.in_(["vencido", "parcial", "prorrogada"]),
            PrestamoCuota.fecha_vencimiento < hoy,
        )
        .count()
    )
    moras_generadas = (
        db.query(Mora)
        .filter(Mora.prestamo_id == prestamo_id, Mora.estado == "generada")
        .count()
    )
    if cuotas_vencidas == 0 and moras_generadas == 0:
        raise HTTPException(
            status_code=400,
            detail=(
                "El préstamo no tiene cuotas vencidas; la reestructuración aplica "
                "solo a préstamos en mora"
            ),
        )
    cuotas_previas = (
        db.query(PrestamoCuota)
        .filter(
            PrestamoCuota.prestamo_id == prestamo_id,
            PrestamoCuota.estado.in_(["pendiente", "vencido", "prorrogada"]),
        )
        .all()
    )
    ids_con_pago = (
        {
            fila[0]
            for fila in db.query(Pago.cuota_id)
            .filter(Pago.cuota_id.in_([c.id for c in cuotas_previas]))
            .distinct()
            .all()
        }
        if cuotas_previas
        else set()
    )
    ids_eliminar = [c.id for c in cuotas_previas if c.id not in ids_con_pago]
    parciales = (
        db.query(PrestamoCuota)
        .filter(
            PrestamoCuota.prestamo_id == prestamo_id,
            PrestamoCuota.estado == "parcial",
        )
        .all()
    )
    pagado_por_cuota = (
        dict(
            db.query(Pago.cuota_id, func.coalesce(func.sum(Pago.valor_pagado), 0.0))
            .filter(
                Pago.cuota_id.in_([c.id for c in parciales]),
                Pago.estado_pago != "devuelto",
            )
            .group_by(Pago.cuota_id)
            .all()
        )
        if parciales
        else {}
    )
    residuales = round(
        sum(
            max(c.valor_cuota - pagado_por_cuota.get(c.id, 0.0), 0.0)
            for c in parciales
        ),
        2,
    )
    saldo_anterior = round(prestamo.saldo_pendiente, 2)
    base = round(max(saldo_anterior - residuales, 0.0), 2)
    if base <= 0:
        raise HTTPException(
            status_code=400, detail="No hay saldo pendiente para reestructurar"
        )
    interes_nuevo = round(
        base * (datos.porcentaje_interes / 100) * datos.numero_cuotas, 2
    )
    plan_total = round(base + interes_nuevo, 2)
    valor_cuota = round(plan_total / datos.numero_cuotas, 2)
    max_numero = (
        db.query(func.max(PrestamoCuota.numero_cuota))
        .filter(PrestamoCuota.prestamo_id == prestamo_id)
        .scalar()
        or 0
    )
    capital_regular = round(base / datos.numero_cuotas, 2)
    interes_regular = round(interes_nuevo / datos.numero_cuotas, 2)
    cuotas = []
    for i in range(datos.numero_cuotas):
        if i == datos.numero_cuotas - 1:
            val_capital = round(base - capital_regular * i, 2)
            val_interes = round(interes_nuevo - interes_regular * i, 2)
        else:
            val_capital = capital_regular
            val_interes = interes_regular
        numero = max_numero + i + 1
        fecha = fecha_vencimiento_cuota(
            datos.fecha_inicio,
            i,
            tipo_reestructuracion.intervalo_pago if tipo_reestructuracion else None,
            tipo_reestructuracion.intervalo_dias if tipo_reestructuracion else None,
            tipo_reestructuracion.dias_cobro if tipo_reestructuracion else None,
        )
        cuotas.append(
            {
                "numero_cuota": numero,
                "fecha_vencimiento": fecha,
                "valor_cuota": round(val_capital + val_interes, 2),
                "capital": val_capital,
                "interes": val_interes,
                "mora": 0.0,
                "estado": "pendiente",
                "saldo": round(val_capital + val_interes, 2),
                "aplicado": None,
                "nota": None,
            }
        )
    return {
        "prestamo_id": prestamo_id,
        "saldo_anterior": saldo_anterior,
        "residuales": residuales,
        "base": base,
        "interes_nuevo": interes_nuevo,
        "plan_total": plan_total,
        "numero_cuotas": datos.numero_cuotas,
        "porcentaje_interes": datos.porcentaje_interes,
        "valor_cuota": valor_cuota,
        "fecha_inicio": datos.fecha_inicio,
        "cuotas_reemplazadas": len(ids_eliminar),
        "cuotas": cuotas,
    }
