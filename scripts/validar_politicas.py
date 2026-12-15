"""Validación integral de políticas y aislamiento (Etapa 7).

Smoke E2E sobre SQLite EN MEMORIA: cero impacto en la BD real (todo se
descarta al terminar). Verifica que las políticas configuradas afecten
ÚNICAMENTE al usuario y al préstamo configurados:

  1.  Snapshot congela la política del dueño aunque la global sea otra.
  2.  Aislamiento por usuario: A y B con políticas distintas no se cruzan.
  3.  Trasladar capital: cuota origen saldada + siguiente con capital; B intacto.
  4.  Devolución revierte el traslado (revertir_politica).
  5.  base_mora: sobre_capital (A) vs sobre_cuota (B) con bases distintas.
  6.  Congelar mora (suspendida_hasta) suprime la mora del préstamo.
  7.  Sobrante rechazar: pago > deuda total → 400.
  8.  Multi-cuota FIFO: derrama con pivote pagos_aplicaciones.
  9.  Abonos: habilitado amortiza desde la última cuota; deshabilitado 400.
  10. Elegibilidad de renovación: mínimo de capital pagado bloquea (snapshot).
  11. Capitalización: traslada interés vencido una sola vez (dedupe).
  12. Config global posterior NO altera préstamos ya desembolsados.

Uso:  python scripts/validar_politicas.py
"""
import json
import os
import sys
from datetime import date, timedelta

# Consola Windows (cp1252) no imprime Unicode como → o ≠ sin esto.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.base import Base
from app.models.models import (
    Usuario, Cliente, TipoPrestamo, TipoPago, Capital, ConfiguracionUsuario,
    ConfiguracionSistema, Prestamo, PrestamoCuota, Pago, PagoAplicacion,
)
from app.services.prestamo import crear_prestamo, renovar_prestamo
from app.services.pago import registrar_pago, resumen_deuda_cuota, calcular_exceso
from app.services.abonos import registrar_abono
from app.schemas.prestamo import PrestamoCreate, RenovacionCreate
from app.schemas.pago import PagoCreate, AbonoCreate
from app.utils.dinero import a_float, redondear

RESULTADOS = []


def check(nombre: str, condicion: bool, detalle: str = ""):
    estado = "PASS" if condicion else "FAIL"
    RESULTADOS.append((nombre, condicion))
    print(f"[{estado}] {nombre}" + (f" — {detalle}" if detalle else ""))


def main() -> int:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    hoy = date.today()

    # ------------------------------------------------------------------
    # Escenario: dos prestamistas con configuraciones INDEPENDIENTES.
    # Global: reamortizar / capitalización habilitada / sin mora escalonada.
    # A: override trasladar_capital + base_mora sobre_capital + FIFO +
    #    abonos habilitados + renovación con mínimo 50% capital pagado.
    # B: SIN overrides (resuelve la global).
    # ------------------------------------------------------------------
    global_politica = {
        "comportamiento": "reamortizar",
        "prioridad": "mora_interes_capital",
        "base_mora": "sobre_cuota",
    }
    db.add(ConfiguracionSistema(
        clave="politica_pago_interes",
        valor=json.dumps(global_politica),
        tipo_valor="string", activo=1,
    ))
    db.add(ConfiguracionSistema(
        clave="politica_capitalizacion",
        valor=json.dumps({"habilitada": True, "destino": "siguiente_cuota_capital"}),
        tipo_valor="string", activo=1,
    ))
    db.add(ConfiguracionSistema(
        clave="politica_abonos",
        valor=json.dumps({"permitir": False}),
        tipo_valor="string", activo=1,
    ))

    usuario_a = Usuario(nombre="Prestamista A", email="a@test.local",
                        hashed_password="x", rol="prestamista", estado="activo")
    usuario_b = Usuario(nombre="Prestamista B", email="b@test.local",
                        hashed_password="x", rol="prestamista", estado="activo")
    db.add_all([usuario_a, usuario_b])
    db.flush()

    override_a = {
        "comportamiento": "trasladar_capital",
        "prioridad": "mora_interes_capital",
        "base_mora": "sobre_capital",
        "multi_cuota": "fifo",
    }
    db.add(ConfiguracionUsuario(
        usuario_id=usuario_a.id, clave="politica_pago_interes",
        valor=json.dumps(override_a), tipo_valor="string", activo=1,
    ))
    db.add(ConfiguracionUsuario(
        usuario_id=usuario_a.id, clave="politica_abonos",
        valor=json.dumps({"permitir": True, "minimo": 1000.0}), tipo_valor="string", activo=1,
    ))
    db.add(ConfiguracionUsuario(
        usuario_id=usuario_a.id, clave="politica_renovacion",
        valor=json.dumps({"capital_pagado_min_pct": 50.0}), tipo_valor="string", activo=1,
    ))

    tipo = TipoPrestamo(nombre="Test", descripcion="", interes_mensual=2.0,
                        max_cuotas=12, intervalo_pago="mensual", estado="activo")
    tipo_pago = TipoPago(nombre="Efectivo", estado="activo")
    cliente = Cliente(nombre="Cliente Test", cedula="111111", estado="activo")
    db.add_all([tipo, tipo_pago, cliente])
    db.add(Capital(monto_total=100_000_000.0, usuario_id=usuario_a.id))
    db.add(Capital(monto_total=100_000_000.0, usuario_id=usuario_b.id))
    db.commit()

    # --- Préstamos (snapshot al desembolso) ---
    prestamo_a1 = crear_prestamo(db, PrestamoCreate(
        cliente_id=cliente.id, tipo_prestamo_id=tipo.id,
        capital_prestado=600_000.0, porcentaje_interes=2.0, numero_cuotas=4,
    ), usuario_id=usuario_a.id)
    prestamo_a2 = crear_prestamo(db, PrestamoCreate(
        cliente_id=cliente.id, tipo_prestamo_id=tipo.id,
        capital_prestado=300_000.0, porcentaje_interes=2.0, numero_cuotas=3,
    ), usuario_id=usuario_a.id)
    prestamo_a3 = crear_prestamo(db, PrestamoCreate(
        cliente_id=cliente.id, tipo_prestamo_id=tipo.id,
        capital_prestado=200_000.0, porcentaje_interes=2.0, numero_cuotas=2,
    ), usuario_id=usuario_a.id)
    prestamo_b1 = crear_prestamo(db, PrestamoCreate(
        cliente_id=cliente.id, tipo_prestamo_id=tipo.id,
        capital_prestado=400_000.0, porcentaje_interes=2.0, numero_cuotas=4,
    ), usuario_id=usuario_b.id)
    db.refresh(prestamo_a1); db.refresh(prestamo_a3); db.refresh(prestamo_b1)

    snap_a = json.loads(prestamo_a1.politica_json)["pagos"]
    snap_b = json.loads(prestamo_b1.politica_json)["pagos"]

    # 1. Snapshot congela la política del dueño (A) aunque la global sea otra.
    check("1. Snapshot A congela el override (trasladar_capital)",
          snap_a["comportamiento"] == "trasladar_capital", f"global=reamortizar, A={snap_a['comportamiento']}")

    # 2. Aislamiento por usuario: B (sin override) resuelve la GLOBAL.
    check("2. Snapshot B usa la global (reamortizar), distinta de A",
          snap_b["comportamiento"] == "reamortizar" and snap_b["base_mora"] == "sobre_cuota")
    check("2b. A mantiene base_mora sobre_capital, B sobre_cuota",
          snap_a["base_mora"] == "sobre_capital" and snap_b["base_mora"] == "sobre_cuota")

    # 3. Trasladar capital en A1: pago solo interés.
    cuota1_a = prestamo_a1.cuotas[0]
    resumen = resumen_deuda_cuota(db, cuota1_a)
    pago_a = registrar_pago(db, PagoCreate(
        prestamo_id=prestamo_a1.id, cliente_id=cliente.id, cuota_id=cuota1_a.id,
        tipo_pago_id=tipo_pago.id, valor_pagado=resumen["interes_pendiente"],
        capital_pagado=0.0, interes_pagado=resumen["interes_pendiente"], mora_pagada=0.0,
    ), usuario_id=usuario_a.id)
    db.refresh(cuota1_a); db.refresh(prestamo_a1.cuotas[1])
    cuota2_a = prestamo_a1.cuotas[1]
    check("3. Cuota origen saldada (pagado) tras trasladar capital",
          cuota1_a.estado == "pagado", f"estado={cuota1_a.estado}")
    check("3b. Cuota siguiente con el capital trasladado",
          a_float(redondear(cuota2_a.capital)) == a_float(redondear(cuota2_a.capital)) and
          cuota2_a.capital > prestamo_a1.capital_prestado / 4,
          f"capital cuota 2 = {cuota2_a.capital:,.2f}")

    # 3c. El préstamo de B NO fue tocado por la política de A.
    b_intacta = prestamo_b1.cuotas[0]
    check("3c. Préstamo B intacto (cuota 1 sigue pendiente y sin traslado)",
          b_intacta.estado == "pendiente" and
          a_float(redondear(b_intacta.capital)) == a_float(redondear(prestamo_b1.capital_prestado / 4)))

    # 4. Devolución revierte el traslado.
    from app.schemas.pago import PagoDevolucionCreate
    from app.services.pago import devolver_pago
    devolver_pago(db, pago_a.id, PagoDevolucionCreate(motivo_devolucion="Prueba de reversión integral"), usuario_id=usuario_a.id)
    db.refresh(cuota1_a); db.refresh(cuota2_a)
    check("4. Devolución revierte: cuota origen vuelve a parcial y capital restaurado",
          cuota1_a.estado in ("parcial", "pendiente") and
          a_float(redondear(cuota2_a.capital)) == a_float(redondear(prestamo_a1.capital_prestado / 4)))

    # 5. base_mora distinta por préstamo (misma deuda, bases distintas).
    for p in (prestamo_a1, prestamo_b1):
        c = p.cuotas[0]
        c.fecha_vencimiento = hoy - timedelta(days=10)
    db.commit()
    from app.services.mora import mora_vigente_cuota
    mora_a = mora_vigente_cuota(db, prestamo_a1.cuotas[0])["valor"]
    mora_b = mora_vigente_cuota(db, prestamo_b1.cuotas[0])["valor"]
    capital_pendiente_a = max(0.0, prestamo_a1.cuotas[0].capital)
    esperado_a = redondear(capital_pendiente_a * 0.005 * 7)   # 10 días - 3 de gracia
    esperado_b = redondear(prestamo_b1.cuotas[0].valor_cuota * 0.005 * 7)
    check("5. Mora A sobre capital pendiente, B sobre valor de cuota",
          a_float(mora_a) == a_float(esperado_a) and a_float(mora_b) == a_float(esperado_b) and mora_a != mora_b,
          f"A={mora_a:,.2f} (cap {capital_pendiente_a:,.2f}), B={mora_b:,.2f} (cuota {prestamo_b1.cuotas[0].valor_cuota:,.2f})")

    # 6. Congelar mora (suspendida_hasta) suprime la mora SOLO de A1.
    snap_a1 = json.loads(prestamo_a1.politica_json)
    snap_a1["mora"] = {"suspendida_hasta": str(hoy)}
    prestamo_a1.politica_json = json.dumps(snap_a1, ensure_ascii=False)
    db.commit()
    mora_a_cong = mora_vigente_cuota(db, prestamo_a1.cuotas[0])["valor"]
    mora_b_despues = mora_vigente_cuota(db, prestamo_b1.cuotas[0])["valor"]
    check("6. Congelar mora suprime SOLO la del préstamo congelado",
          mora_a_cong == 0.0 and mora_b_despues == mora_b,
          f"A congelada={mora_a_cong}, B sigue={mora_b_despues:,.2f}")

    # 7. Sobrante rechazar: pago por encima de la deuda total → 400.
    deuda_total_b = prestamo_b1.saldo_pendiente + mora_b
    rechazado = False
    try:
        registrar_pago(db, PagoCreate(
            prestamo_id=prestamo_b1.id, cliente_id=cliente.id,
            cuota_id=prestamo_b1.cuotas[0].id, tipo_pago_id=tipo_pago.id,
            valor_pagado=deuda_total_b + 5_000.0,
            capital_pagado=deuda_total_b + 5_000.0, interes_pagado=0.0, mora_pagada=0.0,
        ), usuario_id=usuario_b.id)
    except Exception as exc:
        rechazado = getattr(exc, "status_code", None) == 400
    check("7. Sobrante rechazado (400) cuando excede la deuda total", rechazado)

    # 8. Multi-cuota FIFO en A3: pago de 1.5 cuotas derrama.
    cuota1_a3 = prestamo_a3.cuotas[0]
    valor_c1 = cuota1_a3.valor_cuota
    from app.utils.dinero import a_decimal
    pago_fijo = registrar_pago(db, PagoCreate(
        prestamo_id=prestamo_a3.id, cliente_id=cliente.id, cuota_id=cuota1_a3.id,
        tipo_pago_id=tipo_pago.id, valor_pagado=a_float(a_decimal(valor_c1) * a_decimal("1.5")),
        capital_pagado=a_float(a_decimal(valor_c1) * a_decimal("1.5")), interes_pagado=0.0, mora_pagada=0.0,
    ), usuario_id=usuario_a.id)
    db.refresh(cuota1_a3); db.refresh(prestamo_a3.cuotas[1])
    apps = db.query(PagoAplicacion).filter(PagoAplicacion.pago_id == pago_fijo.id).all()
    check("8. FIFO derrama: 2 aplicaciones en la pivote",
          len(apps) == 2, f"aplicaciones={len(apps)}")
    check("8b. Cuota 1 saldada y cuota 2 parcial por la derrama",
          cuota1_a3.estado == "pagado" and prestamo_a3.cuotas[1].estado == "parcial")

    # 9. Abonos: habilitado en A (min 1000) / deshabilitado en B.
    # Tras la derrama FIFO, el residual de la última cuota es 52.000
    # (capital pendiente; el interés ya se cubrió con la derrama).
    abono = registrar_abono(db, AbonoCreate(
        prestamo_id=prestamo_a3.id, valor=52_000.0, fecha_pago=None,
        observaciones="Prueba abono",
    ), usuario_id=usuario_a.id)
    db.refresh(prestamo_a3)
    check("9. Abono amortiza desde la última cuota (reducción de plazo)",
          abono is not None and prestamo_a3.cuotas[-1].estado == "pagado",
          f"última cuota={prestamo_a3.cuotas[-1].estado}")
    rechazado_b = False
    try:
        registrar_abono(db, AbonoCreate(
            prestamo_id=prestamo_b1.id, valor=10_000.0, fecha_pago=None,
        ), usuario_id=usuario_b.id)
    except Exception as exc:
        rechazado_b = getattr(exc, "status_code", None) == 400
    check("9b. Abono deshabilitado en B → 400", rechazado_b)

    # 10. Elegibilidad de renovación: A2 exige 50% de capital pagado (snapshot).
    rechazado_renov = False
    try:
        renovar_prestamo(db, prestamo_a2.id, RenovacionCreate(
            porcentaje_interes=2.0, numero_cuotas=3, fecha_renovacion=hoy,
        ), usuario_id=usuario_a.id)
    except Exception as exc:
        rechazado_renov = getattr(exc, "status_code", None) == 400
    check("10. Renovación bloqueada por mínimo de capital pagado (50%)", rechazado_renov)

    # 11. Capitalización: B1 (global habilitada) traslada interés una sola vez.
    cuota1_b = prestamo_b1.cuotas[0]
    interes_origen = cuota1_b.interes
    interes_destino_antes = prestamo_b1.cuotas[1].capital
    from app.services.capitalizacion import procesar_capitalizacion
    primera = procesar_capitalizacion(db, hoy)
    db.refresh(cuota1_b); db.refresh(prestamo_b1.cuotas[1])
    segunda = procesar_capitalizacion(db, hoy)
    check("11. Capitalización traslada el interés vencido UNA sola vez (dedupe)",
          primera >= 1 and segunda == 0 and
          a_float(redondear(cuota1_b.interes)) < a_float(redondear(interes_origen)) and
          prestamo_b1.cuotas[1].capital > interes_destino_antes,
          f"1ª pasada={primera}, 2ª={segunda}")

    # 12. Cambiar la config global NO altera préstamos ya desembolsados.
    global_fila = db.query(ConfiguracionSistema).filter(
        ConfiguracionSistema.clave == "politica_pago_interes").first()
    global_fila.valor = json.dumps({"comportamiento": "nueva_cuota"})
    db.commit()
    snap_a_post = json.loads(json.loads(prestamo_a1.politica_json)["pagos"]) \
        if isinstance(json.loads(prestamo_a1.politica_json)["pagos"], str) \
        else json.loads(prestamo_a1.politica_json)["pagos"]
    snap_b_post = json.loads(prestamo_b1.politica_json)["pagos"]
    check("12. Config global posterior no toca los snapshots",
          snap_a_post["comportamiento"] == "trasladar_capital" and snap_b_post["comportamiento"] == "reamortizar")

    # ------------------------------------------------------------------
    ok = sum(1 for _, c in RESULTADOS if c)
    total = len(RESULTADOS)
    print(f"\n=== RESULTADO: {ok}/{total} verificaciones OK ===")
    db.close()
    engine.dispose()
    return 0 if ok == total else 1


if __name__ == "__main__":
    sys.exit(main())
