from datetime import date
import unittest

from app.schemas.tipo_prestamo import TipoPrestamoBase
from app.services.prestamo import fecha_vencimiento_cuota, dias_intervalo


class _TipoFake:
    intervalo_pago = "dias_fijos"
    intervalo_dias = None
    dias_cobro = [15, 30]


class TestDiasFijos(unittest.TestCase):
    def test_cobra_dias_fijos_de_cada_mes(self):
        base = date(2026, 1, 10)
        fechas = [
            fecha_vencimiento_cuota(base, i, "dias_fijos", None, [15, 30])
            for i in range(1, 5)
        ]
        self.assertEqual(
            fechas,
            [
                date(2026, 1, 15),
                date(2026, 1, 30),
                date(2026, 2, 15),
                date(2026, 2, 28),
            ],
        )

    def test_no_cobra_el_mismo_dia_del_prestamo(self):
        self.assertEqual(
            fecha_vencimiento_cuota(date(2026, 1, 15), 1, "dias_fijos", None, [15, 30]),
            date(2026, 1, 30),
        )

    def test_dias_duplicados_por_clampeo_no_repiten_fecha(self):
        base = date(2026, 2, 1)
        self.assertEqual(
            fecha_vencimiento_cuota(base, 1, "dias_fijos", None, [28, 31]),
            date(2026, 2, 28),
        )
        self.assertEqual(
            fecha_vencimiento_cuota(base, 2, "dias_fijos", None, [28, 31]),
            date(2026, 3, 28),
        )

    def test_promedio_dias_para_interes_mensual(self):
        self.assertEqual(dias_intervalo(_TipoFake()), 15)

    def test_schema_normaliza_y_valida_dias(self):
        tipo = TipoPrestamoBase(
            nombre="T",
            descripcion="",
            interes_mensual=2,
            max_cuotas=4,
            intervalo_pago="dias_fijos",
            dias_cobro="30, 15, 15",
        )
        self.assertEqual(tipo.dias_cobro, [15, 30])
        with self.assertRaises(ValueError):
            TipoPrestamoBase(
                nombre="T",
                descripcion="",
                interes_mensual=2,
                max_cuotas=4,
                intervalo_pago="dias_fijos",
                dias_cobro=[0, 32],
            )
        with self.assertRaises(ValueError):
            TipoPrestamoBase(
                nombre="T",
                descripcion="",
                interes_mensual=2,
                max_cuotas=4,
                intervalo_pago="mensual",
                dias_cobro=[15],
            )


if __name__ == "__main__":
    unittest.main()
