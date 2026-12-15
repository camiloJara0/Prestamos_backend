"""Estados operativos de cartera (Etapa 5, T5.2 / NR11).

Estados del PRÉSTAMO: juridico | en_cobranza | demanda | castigado.
Son estados OPERATIVOS de cobranza: no cambian saldos, ni pagabilidad,
ni la vida de la deuda. CASTIGADO ≠ CONDONACIÓN: la obligación sigue
viva para cobro e informes (solo cambia su clasificación contable/
operativa; provisiones diferidas a fase futura).

Transiciones permitidas (auditadas, con motivo):
    activo → en_cobranza | juridico
    juridico → demanda | en_cobranza
    demanda → juridico | en_cobranza
    en_cobranza → juridico | activo (normalización)
    (desde cualquier estado operativo) → castigado
    castigado → en_cobranza (reactivación explícita)

Castigo automático (NR12 del plan): dominio 'cartera'
(`politica_cartera.castigo_auto_dias`, 0 = nunca). El cron diario marca
`castigado` a los préstamos activos cuya cuota pendiente más antigua
supera el umbral de días de atraso.
"""
from datetime import date

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.models import Prestamo, PrestamoCuota
from app.core.context import aplicar_filtro_usuario
from app.services.estados_cuota import ESTADOS_PENDIENTES

ESTADOS_CARTERA = ("juridico", "en_cobranza", "demanda", "castigado")

# Transiciones válidas (desde → a)
TRANSICIONES_CARTERA = {
    "activo": {"en_cobranza", "juridico", "castigado"},
    "en_cobranza": {"juridico", "activo", "castigado"},
    "juridico": {"demanda", "en_cobranza", "castigado"},
    "demanda": {"juridico", "en_cobranza", "castigado"},
    "castigado": {"en_cobranza"},
    # Estados terminales financieros no admiten re-clasificación de cartera
    "pagado": set(),
    "perdido": set(),
    "renovado": set(),
    "refinanciado": set(),
}


def cambiar_estado_cartera(db: Session, prestamo_id: int, estado: str, motivo: str | None, usuario_id: int):
    if estado not in ESTADOS_CARTERA:
        raise HTTPException(
            status_code=422,
            detail=f"Estado de cartera inválido. Opciones: {', '.join(ESTADOS_CARTERA)}",
        )
    prestamo = (
        aplicar_filtro_usuario(db.query(Prestamo), Prestamo)
        .with_for_update()
        .filter(Prestamo.id == prestamo_id)
        .first()
    )
    if not prestamo:
        raise HTTPException(status_code=404, detail="Préstamo no encontrado")

    permitidas = TRANSICIONES_CARTERA.get(prestamo.estado, set())
    if prestamo.estado != estado and estado not in permitidas:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Transición '{prestamo.estado}' → '{estado}' no permitida. "
                f"Desde '{prestamo.estado}': {', '.join(sorted(permitidas)) or 'ninguna'}."
            ),
        )
    if prestamo.estado == estado:
        raise HTTPException(status_code=400, detail=f"El préstamo ya está en estado '{estado}'")

    anterior = prestamo.estado
    prestamo.estado = estado
    db.commit()

    from app.services.auditoria import registrar_auditoria

    registrar_auditoria(
        db,
        usuario_id=usuario_id,
        tabla_afectada="prestamos",
        tipo_operacion="UPDATE",
        registro_id=prestamo.id,
        valores_anteriores={"estado": anterior},
        valores_nuevos={"estado": estado, "motivo": motivo},
        descripcion=(
            f"Cartera: préstamo #{prestamo.id} '{anterior}' → '{estado}'"
            + (f" (motivo: {motivo})" if motivo else "")
        ),
    )
    return prestamo


def dias_atraso_prestamo(db: Session, prestamo_id: int, hoy: date) -> int:
    """Días de atraso de la cuota pendiente más antigua (0 si no hay)."""
    mas_antigua = (
        db.query(PrestamoCuota)
        .filter(
            PrestamoCuota.prestamo_id == prestamo_id,
            PrestamoCuota.estado.in_(ESTADOS_PENDIENTES),
            PrestamoCuota.fecha_vencimiento < hoy,
        )
        .order_by(PrestamoCuota.fecha_vencimiento.asc())
        .first()
    )
    if not mas_antigua:
        return 0
    return (hoy - mas_antigua.fecha_vencimiento).days


def _dias_atraso_supera(prestamo_id: int, umbral: int, atrasos: dict[int, int]) -> bool:
    """Regla pura de castigo (testeable): atraso máximo >= umbral."""
    return atrasos.get(prestamo_id, 0) >= umbral


def procesar_castigos(db: Session, hoy: date | None = None) -> int:
    """Castigo automático por días de atraso según `politica_cartera`.

    Solo aplica a préstamos ACTIVOS (nunca automático sobre perdidos/
    refinanciados/terminales). Devuelve la cantidad castigada.
    """
    hoy = hoy or date.today()
    from app.services import politicas as politicas_svc

    umbral_global = (politicas_svc.resolver_config(db, "cartera")).get("castigo_auto_dias") or 0
    if umbral_global <= 0:
        return 0

    activos = db.query(Prestamo).filter(Prestamo.estado == "activo").all()
    if not activos:
        return 0

    # Resuelve el atraso una vez por préstamo (2 consultas: lista + detalle).
    atrasos: dict[int, int] = {}
    for p in activos:
        politica = politicas_svc.resolver_prestamo(db, p, "cartera")
        umbral = politica.get("castigo_auto_dias") or umbral_global
        if umbral <= 0:
            continue
        dias = dias_atraso_prestamo(db, p.id, hoy)
        atrasos[p.id] = dias
        if _dias_atraso_supera(p.id, umbral, atrasos):
            p.estado = "castigado"

    castigados = [p for p in activos if p.estado == "castigado"]
    if castigados:
        db.commit()
        from app.services.auditoria import registrar_auditoria

        for p in castigados:
            registrar_auditoria(
                db,
                tabla_afectada="prestamos",
                tipo_operacion="UPDATE",
                registro_id=p.id,
                valores_anteriores={"estado": "activo"},
                valores_nuevos={"estado": "castigado"},
                descripcion=(
                    f"Castigo automático: préstamo #{p.id} con "
                    f"{atrasos.get(p.id, 0)} día(s) de atraso (umbral por política de cartera)"
                ),
            )
    return len(castigados)
