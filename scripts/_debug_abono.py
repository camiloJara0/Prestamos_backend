import json
import os
import sys
from datetime import date, timedelta

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.base import Base
from app.models.models import Usuario, Cliente, TipoPrestamo, TipoPago, Capital, ConfiguracionSistema, ConfiguracionUsuario, PagoAplicacion
from app.services.prestamo import crear_prestamo
from app.services.abonos import registrar_abono
from app.services.pago import registrar_pago, resumen_deuda_cuota
from app.schemas.prestamo import PrestamoCreate
from app.schemas.pago import PagoCreate, AbonoCreate
from app.utils.dinero import a_decimal, a_float

engine = create_engine("sqlite://")
Base.metadata.create_all(engine)
db = sessionmaker(bind=engine)()

u = Usuario(nombre="A", email="a@t.local", hashed_password="x", rol="prestamista", estado="activo")
db.add(u); db.flush()
db.add(ConfiguracionUsuario(usuario_id=u.id, clave="politica_pago_interes",
    valor=json.dumps({"comportamiento": "trasladar_capital", "multi_cuota": "fifo"}), tipo_valor="string", activo=1))
db.add(ConfiguracionUsuario(usuario_id=u.id, clave="politica_abonos",
    valor=json.dumps({"permitir": True, "minimo": 1000.0}), tipo_valor="string", activo=1))
tipo = TipoPrestamo(nombre="T", descripcion="", interes_mensual=2.0, max_cuotas=12, intervalo_pago="mensual", estado="activo")
tp = TipoPago(nombre="E", estado="activo")
c = Cliente(nombre="C", cedula="1", estado="activo")
db.add_all([tipo, tp, c]); db.add(Capital(monto_total=100_000_000.0, usuario_id=u.id)); db.commit()

p = crear_prestamo(db, PrestamoCreate(cliente_id=c.id, tipo_prestamo_id=tipo.id,
    capital_prestado=200_000.0, porcentaje_interes=2.0, numero_cuotas=2), usuario_id=u.id)
db.refresh(p)
c1, c2 = p.cuotas[0], p.cuotas[1]
print("cuota1", c1.id, c1.valor_cuota, "| cuota2", c2.id, c2.valor_cuota)

registrar_pago(db, PagoCreate(prestamo_id=p.id, cliente_id=c.id, cuota_id=c1.id, tipo_pago_id=tp.id,
    valor_pagado=a_float(a_decimal(c1.valor_cuota) * a_decimal("1.5")),
    capital_pagado=a_float(a_decimal(c1.valor_cuota) * a_decimal("1.5")), interes_pagado=0.0, mora_pagada=0.0), usuario_id=u.id)
db.refresh(c1); db.refresh(c2)
print("post FIFO: c1", c1.estado, "| c2", c2.estado, "capital", c2.capital)
r2 = resumen_deuda_cuota(db, c2)
print("resumen c2:", {k: r2[k] for k in ("capital_pendiente", "interes_pendiente", "mora_pendiente", "total_a_pagar")})
abonos = registrar_abono(db, AbonoCreate(prestamo_id=p.id, valor=54_000.0, fecha_pago=None), usuario_id=u.id)
db.refresh(c2)
print("abono id", abonos.id, "cuota_id", abonos.cuota_id, "valor", abonos.valor_pagado, "cap", abonos.capital_pagado, "int", abonos.interes_pagado)
apps = db.query(PagoAplicacion).filter(PagoAplicacion.pago_id == abonos.id).all()
for a in apps:
    print("app:", a.cuota_id, a.valor, a.capital, a.interes)
print("c2 estado:", c2.estado, "valor_cuota:", c2.valor_cuota)
