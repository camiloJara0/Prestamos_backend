"""Pruebas de Etapa 3: FIFO, mora escalonada y redondeo por unidad."""
import unittest

from app.services.pago import reparto_fifo
from app.services.mora import tasa_escalonada
from app.utils.dinero import a_float, redondear_a_unidad


class TestRepartoFifo(unittest.TestCase):
    TOTALES = [100.0, 250.0, 300.0]

    def test_cubre_primera_y_derrama(self):
        m = reparto_fifo(self.TOTALES, 150.0)
        self.assertEqual(m, [100.0, 50.0, 0.0])

    def test_cubre_todas(self):
        m = reparto_fifo(self.TOTALES, 650.0)
        self.assertEqual(m, [100.0, 250.0, 300.0])

    def test_no_devuelve_negativos_con_exceso(self):
        m = reparto_fifo(self.TOTALES, 999.0)
        self.assertEqual(m, [100.0, 250.0, 300.0])
        self.assertAlmostEqual(sum(m), 650.0)

    def test_pago_pequeno(self):
        m = reparto_fifo(self.TOTALES, 40.0)
        self.assertEqual(m, [40.0, 0.0, 0.0])

    def test_suma_coincide_con_valor_cubierto(self):
        for valor in (0.5, 99.99, 150.0, 649.0, 1000.0):
            m = reparto_fifo(self.TOTALES, valor)
            esperado = min(valor, sum(self.TOTALES))
            self.assertAlmostEqual(sum(m), esperado, places=2, msg=f"valor={valor}")


class TestMoraEscalonada(unittest.TestCase):
    ESCALONAS = [
        {"dias_desde": 1, "tasa": 2},
        {"dias_desde": 31, "tasa": 4},
        {"dias_desde": 61, "tasa": 6},
    ]

    def test_tramo_1_30(self):
        self.assertEqual(tasa_escalonada(self.ESCALONAS, 15, 0.5), 2.0)

    def test_tramo_31_60(self):
        self.assertEqual(tasa_escalonada(self.ESCALONAS, 45, 0.5), 4.0)

    def test_tramo_61_mas(self):
        self.assertEqual(tasa_escalonada(self.ESCALONAS, 90, 0.5), 6.0)

    def test_sin_escalonas_devuelve_default(self):
        self.assertEqual(tasa_escalonada(None, 90, 0.5), 0.5)
        self.assertEqual(tasa_escalonada([], 90, 0.5), 0.5)

    def test_tramos_invalidos_se_ignoran(self):
        sucias = [{"dias_desde": 0, "tasa": 9}, {"dias_desde": 5, "tasa": -1}, {"dias_desde": 10, "tasa": 3}]
        self.assertEqual(tasa_escalonada(sucias, 12, 0.5), 3.0)


class TestRedondeoUnidad(unittest.TestCase):
    def test_unidad_1_sin_cambio(self):
        self.assertEqual(a_float(redondear_a_unidad(83333.333, 1)), 83333.33)

    def test_unidad_100_medio_arriba(self):
        self.assertEqual(a_float(redondear_a_unidad(83333.333, 100)), 83300.0)
        self.assertEqual(a_float(redondear_a_unidad(83360.0, 100)), 83400.0)

    def test_unidad_1000_bancario(self):
        self.assertEqual(
            a_float(redondear_a_unidad(2500.0, 1000, "bancario")), 2000.0
        )
        self.assertEqual(
            a_float(redondear_a_unidad(3500.0, 1000, "bancario")), 4000.0
        )


if __name__ == "__main__":
    unittest.main()
