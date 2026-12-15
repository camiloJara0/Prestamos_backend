"""Verificador de integridad de saldos (Etapa 1, T1.6 - Ledger).

Para cada préstamo recalcula el saldo esperado a partir de los movimientos
registrados y lo compara con `saldo_pendiente`:

    esperado = monto_total - Σ(pagos efectivos: capital_pagado + interes_pagado)

Solo LEE datos (diagnóstico, no escribe). Registra divergencias con su
posible causa conocida (reestructuraciones/ajustes reescriben montos) para
revisión manual. Uso:

    python -m scripts.validar_saldos
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db.database import SessionLocal
from app.models.models import Pago, Prestamo


def validar_saldos(tolerancia: float = 0.02) -> int:
    db = SessionLocal()
    divergencias = []
    pivote_problemas = []
    ledger_problemas = []
    try:
        prestamos = db.query(Prestamo).all()
        for p in prestamos:
            if p.estado == "perdido":
                continue  # el saldo de un préstamo perdido no es exigible
            pagos = (
                db.query(Pago)
                .filter(Pago.prestamo_id == p.id, Pago.estado_pago != "devuelto")
                .all()
            )
            efectivos = sum((pg.capital_pagado or 0.0) + (pg.interes_pagado or 0.0) for pg in pagos)
            esperado = round((p.monto_total or 0.0) - efectivos, 2)
            actual = round(p.saldo_pendiente or 0.0, 2)
            if abs(esperado - actual) > tolerancia:
                divergencias.append({
                    "prestamo": p.id,
                    "estado": p.estado,
                    "monto_total": round(p.monto_total or 0.0, 2),
                    "pagos_efectivos": round(efectivos, 2),
                    "esperado": esperado,
                    "saldo_pendiente": actual,
                    "diferencia": round(actual - esperado, 2),
                })

            # Pivote (Etapa 7): el desglose del Pago debe cuadrar con sus
            # aplicaciones (un pago convencional = 1 fila; FIFO/abono = varias).
            for pg in pagos:
                from app.models.models import PagoAplicacion

                apps = db.query(PagoAplicacion).filter(PagoAplicacion.pago_id == pg.id).all()
                if not apps:
                    continue
                suma_apps = round(sum(a.valor or 0.0 for a in apps), 2)
                if abs(suma_apps - round(pg.valor_pagado or 0.0, 2)) > tolerancia:
                    pivote_problemas.append(
                        f"pago #{pg.id} (préstamo #{p.id}): aplicaciones ${suma_apps:,.2f} "
                        f"vs valor ${pg.valor_pagado or 0.0:,.2f}"
                    )

            # Ledger (Etapa 7): el último saldo_despues de pagos vigentes debe
            # coincidir con el saldo actual (excepto si hubo devolución posterior
            # —la devolución recalcula el saldo sin nueva fila de ledger—).
            ledger = (
                db.query(Pago)
                .filter(Pago.prestamo_id == p.id, Pago.estado_pago != "devuelto",
                        Pago.saldo_despues.isnot(None))
                .order_by(Pago.id.desc())
                .first()
            )
            if ledger and abs(round(ledger.saldo_despues or 0.0, 2) - actual) > tolerancia:
                tiene_devoluciones = (
                    db.query(Pago)
                    .filter(Pago.prestamo_id == p.id, Pago.estado_pago == "devuelto")
                    .count()
                )
                causa = " (posible devolución posterior: se recalculó sin ledger)" if tiene_devoluciones else ""
                ledger_problemas.append(
                    f"préstamo #{p.id}: último ledger ${ledger.saldo_despues:,.2f} "
                    f"vs saldo actual ${actual:,.2f}{causa}"
                )
    finally:
        db.close()

    if divergencias:
        print(f"DIVERGENCIAS DE SALDO: {len(divergencias)}")
        for d in divergencias:
            print(
                f"  préstamo #{d['prestamo']} ({d['estado']}): "
                f"esperado ${d['esperado']:,.2f} vs saldo ${d['saldo_pendiente']:,.2f} "
                f"(dif. ${d['diferencia']:,.2f}; pagos efectivos ${d['pagos_efectivos']:,.2f})"
            )
        print("Nota: reestructuraciones/ajustes de capital reescriben montos; revisar caso por caso.")
    else:
        print("INTEGRIDAD OK: todos los saldos coinciden con la suma de movimientos.")

    if pivote_problemas:
        print(f"PIVOTE pagos_aplicaciones: {len(pivote_problemas)} desglose(s) que no cuadran")
        for t in pivote_problemas:
            print(f"  {t}")
    else:
        print("PIVOTE OK: todo pago cuadra con sus aplicaciones.")

    if ledger_problemas:
        print(f"LEDGER saldo_despues: {len(ledger_problemas)} diferencia(s)")
        for t in ledger_problemas:
            print(f"  {t}")
    else:
        print("LEDGER OK: el último saldo por pago coincide con el saldo actual.")
    return len(divergencias)


if __name__ == "__main__":
    n = validar_saldos()
    sys.exit(0)  # diagnóstico: nunca interrumpe pipelines; ver el reporte
