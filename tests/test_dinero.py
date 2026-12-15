"""Pruebas de la capa monetaria Decimal (Etapa 1, T1.3)."""
import unittest

from app.utils.dinero import a_decimal, a_float, cuantizar, es_cero, exceso, redondear, suma


class TestRedondeo(unittest.TestCase):
    def test_medio_arriba_comercial(self):
        self.assertEqual(str(redondear("10.005", "medio_arriba")), "10.01")
        self.assertEqual(str(redondear("10.004", "medio_arriba")), "10.00")

    def test_bancario_redondea_al_par(self):
        self.assertEqual(str(redondear("10.005", "bancario")), "10.00")
        self.assertEqual(str(redondear("10.015", "bancario")), "10.02")

    def test_flotantes_ruidosos_se_corigen(self):
        # 0.1 + 0.2 = 0.30000000000000004 en float; Decimal vía str lo limpia.
        self.assertEqual(str(redondear(0.1 + 0.2)), "0.30")


class TestConversiones(unittest.TestCase):
    def test_a_decimal_desde_float_str_none(self):
        self.assertEqual(str(a_decimal(1500.25)), "1500.25")
        self.assertEqual(str(a_decimal(None)), "0")
        self.assertEqual(str(a_decimal("$ 1,500.25")), "1500.25")

    def test_a_float_devuelve_2_decimales(self):
        self.assertEqual(a_float(a_decimal("10.005")), 10.01)

    def test_suma_exacta(self):
        self.assertEqual(suma([0.1, 0.2, 0.3]), a_decimal("0.60"))
        self.assertEqual(suma([None, 1.5]), a_decimal("1.50"))


class TestTolerancias(unittest.TestCase):
    def test_es_cero_con_tolerancia_de_centavo(self):
        self.assertTrue(es_cero(0.009))
        self.assertFalse(es_cero(0.02))

    def test_exceso_solo_positivo(self):
        self.assertEqual(exceso(150.0, 100.0), a_decimal("50.00"))
        self.assertEqual(exceso(100.0, 100.0), a_decimal("0.00"))
        self.assertEqual(exceso(99.99, 100.0), a_decimal("0.00"))

    def test_cuantizar_no_redondea(self):
        self.assertEqual(str(cuantizar("10.999")), "10.99")
