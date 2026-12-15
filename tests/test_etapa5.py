"""Pruebas de Etapa 5: garantías (validación) y cartera (transiciones y castigo)."""
import unittest

from fastapi import HTTPException

from app.services.garantias import TIPOS_GARANTIA
from app.services.cartera import TRANSICIONES_CARTERA, ESTADOS_CARTERA, _dias_atraso_supera


class TestGarantias(unittest.TestCase):
    def test_tipos_validos(self):
        self.assertEqual(set(TIPOS_GARANTIA), {
            "sin_garantia", "prenda", "vehiculo", "hipoteca",
            "codeudor", "fiador", "otra",
        })


class TestTransicionesCartera(unittest.TestCase):
    def test_estados_definidos(self):
        self.assertEqual(set(ESTADOS_CARTERA), {"juridico", "en_cobranza", "demanda", "castigado"})

    def test_activo_puede_ir_a_cobranza_y_juridico(self):
        permitidas = TRANSICIONES_CARTERA["activo"]
        self.assertIn("en_cobranza", permitidas)
        self.assertIn("juridico", permitidas)
        self.assertIn("castigado", permitidas)
        self.assertNotIn("demanda", permitidas)  # demanda requiere pasar por jurídico

    def test_terminales_no_se_reclasifican(self):
        for terminal in ("pagado", "perdido", "renovado", "refinanciado"):
            self.assertEqual(TRANSICIONES_CARTERA[terminal], set())

    def test_castigado_solo_reactiva_a_cobranza(self):
        self.assertEqual(TRANSICIONES_CARTERA["castigado"], {"en_cobranza"})

    def test_demanda_vuelve_a_juridico(self):
        self.assertIn("juridico", TRANSICIONES_CARTERA["demanda"])


class TestCastigoAutomatico(unittest.TestCase):
    def test_umbral_supera(self):
        atrasos = {1: 95, 2: 10}
        self.assertTrue(_dias_atraso_supera(1, 90, atrasos))
        self.assertFalse(_dias_atraso_supera(2, 90, atrasos))
        self.assertFalse(_dias_atraso_supera(99, 90, atrasos))

    def test_umbral_exacto_castiga(self):
        # >= (a los 90 días exactos ya castiga)
        self.assertTrue(_dias_atraso_supera(1, 90, {1: 90}))

    def test_validador_cartera(self):
        from app.services.politicas import validar_cartera

        datos = validar_cartera({"castigo_auto_dias": 180})
        self.assertEqual(datos["castigo_auto_dias"], 180)
        self.assertEqual(validar_cartera({})["castigo_auto_dias"], 0)
        with self.assertRaises(HTTPException):
            validar_cartera({"castigo_auto_dias": -5})


if __name__ == "__main__":
    unittest.main()
