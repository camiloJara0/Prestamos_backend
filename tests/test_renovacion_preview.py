from datetime import date, timedelta
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.base import Base
from app.models.models import (
    Capital,
    Cliente,
    Prestamo,
    PrestamoCuota,
    PrestamoRenovacion,
    TipoPrestamo,
    Usuario,
)
from app.schemas.prestamo import RenovacionCreate
from app.services import recordatorios
from app.services.prestamo import renovar_prestamo, simular_renovacion


class TestRenovacionYRecordatorios(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.usuario = Usuario(
            nombre="Prestamista",
            email="p@test.com",
            hashed_password="x",
            rol="prestamista",
            estado="activo",
        )
        self.db.add(self.usuario)
        self.db.flush()
        self.db.add(Capital(usuario_id=self.usuario.id, monto_total=10000000.0))
        self.cliente = Cliente(
            nombre="Juan Perez",
            cedula="123",
            telefono="3001234567",
            estado="activo",
            usuario_id=self.usuario.id,
        )
        self.db.add(self.cliente)
        self.db.flush()
        self.tipo = TipoPrestamo(
            nombre="Personal",
            interes_mensual=10.0,
            max_cuotas=12,
            intervalo_pago="mensual",
            aplicacion_interes="por_pago",
            usuario_id=self.usuario.id,
        )
        self.db.add(self.tipo)
        self.db.flush()

    def tearDown(self):
        self.db.close()

    def _crear_prestamo(self, capital=500000.0, interes=75000.0, estado_cuota="pendiente", fecha=None):
        prestamo = Prestamo(
            cliente_id=self.cliente.id,
            tipo_prestamo_id=self.tipo.id,
            fecha_prestamo=date.today() - timedelta(days=30),
            capital_prestado=capital,
            porcentaje_interes=10.0,
            interes_total=interes,
            monto_total=capital + interes,
            numero_cuotas=1,
            valor_cuota=capital + interes,
            saldo_pendiente=capital + interes,
            estado="activo",
            usuario_id=self.usuario.id,
        )
        self.db.add(prestamo)
        self.db.flush()
        self.db.add(
            PrestamoCuota(
                prestamo_id=prestamo.id,
                numero_cuota=1,
                fecha_vencimiento=fecha or date.today(),
                valor_cuota=capital + interes,
                capital=capital,
                interes=interes,
                mora=0.0,
                estado=estado_cuota,
            )
        )
        self.db.commit()
        return prestamo

    def test_recordatorio_proximos_dias_cero_solo_hoy(self):
        hoy = self._crear_prestamo(fecha=date.today())
        self._crear_prestamo(fecha=date.today() - timedelta(days=2), estado_cuota="vencido")
        filas = recordatorios.destinatarios(self.db, "proximos", 0)
        self.assertEqual([f["prestamo_id"] for f in filas], [hoy.id])

    def test_renovacion_absorbe_capital_y_traslada_interes(self):
        prestamo = self._crear_prestamo()
        datos = RenovacionCreate(
            porcentaje_interes=10.0,
            numero_cuotas=2,
            fecha_renovacion=date.today(),
            monto_nuevo=2000000.0,
        )
        preview = simular_renovacion(self.db, prestamo.id, datos)
        self.assertEqual(preview["capital_pendiente"], 500000.0)
        self.assertEqual(preview["interes_pendiente"], 75000.0)
        self.assertEqual(preview["interes_anterior"], 75000.0)
        self.assertEqual(preview["interes_nuevo"], 400000.0)
        self.assertEqual(preview["interes_total"], 475000.0)
        self.assertEqual(preview["monto_total"], 2475000.0)
        self.assertEqual(preview["capital_adicional"], 1500000.0)
        self.assertEqual(len(preview["cuotas"]), 2)
        self.assertAlmostEqual(sum(c["capital"] for c in preview["cuotas"]), 2000000.0)

        nuevo = renovar_prestamo(self.db, prestamo.id, datos)
        self.assertEqual(nuevo.capital_prestado, 2000000.0)
        self.assertEqual(nuevo.interes_total, 475000.0)
        self.assertEqual(nuevo.monto_total, 2475000.0)
        self.db.refresh(prestamo)
        self.assertEqual(prestamo.estado, "renovado")
        self.assertEqual(prestamo.cuotas[0].estado, "refinanciada")
        registro = self.db.query(PrestamoRenovacion).first()
        self.assertEqual(registro.monto_nuevo, 2000000.0)
        self.assertEqual(registro.capital_anterior, 500000.0)
        self.assertEqual(registro.interes_anterior, 75000.0)
        capital = self.db.query(Capital).filter(Capital.usuario_id == self.usuario.id).first()
        self.assertEqual(capital.monto_total, 8500000.0)


if __name__ == "__main__":
    unittest.main()
