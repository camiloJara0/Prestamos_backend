import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.base import Base
from app.models.models import Usuario, Cliente, TipoPrestamo, TipoPago, Capital
from app.schemas.prestamo import PrestamoCreate

engine = create_engine("sqlite://")
Base.metadata.create_all(engine)
db = sessionmaker(bind=engine)()

usuario = Usuario(nombre="P", email="p@t.local", hashed_password="x", rol="prestamista", estado="activo")
tipo = TipoPrestamo(nombre="T", descripcion="", interes_mensual=2.0, max_cuotas=12, intervalo_pago="mensual", estado="activo")
cliente = Cliente(nombre="C", cedula="111111", estado="activo")
db.add_all([usuario, tipo, cliente])
db.add(Capital(monto_total=100_000_000.0, usuario_id=None))
db.commit()

from app.services import prestamo as ps

_original = ps._politica_legacy
def _politica_legacy_debug(snapshot):
    salida = _original(snapshot)
    print("politica_legacy:", type(salida), type(salida) if salida is None else type(salida), repr(salida)[:80] if salida else None)
    return salida
ps._politica_legacy = _politica_legacy_debug

_original_snapshot = ps._construir_snapshot
def _snapshot_debug(db, usuario_id, overrides=None):
    salida = _original_snapshot(db, usuario_id, overrides)
    print("snapshot:", type(salida), repr(salida)[:120] if salida else None)
    return salida
ps._construir_snapshot = _snapshot_debug

try:
    prestamo = ps.crear_prestamo(db, PrestamoCreate(
        cliente_id=cliente.id, tipo_prestamo_id=tipo.id,
        capital_prestado=100_000.0, porcentaje_interes=2.0, numero_cuotas=2,
    ), usuario_id=usuario.id)
    print("OK crear")
except Exception as exc:
    import traceback
    traceback.print_exc()
