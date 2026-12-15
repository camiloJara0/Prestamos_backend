"""Pruebas del desglose por prioridad (waterfall, T3.1 base)."""
import unittest

from app.services.politica_pago import asignar_desglose, es_pago_solo_interes

RESUMEN = {"mora_pendiente": 100.0, "interes_pendiente": 200.0, "capital_pendiente": 300.0}


class TestAsignarDesglose(unittest.TestCase):
    def test_mora_interes_capital(self):
        d = asignar_desglose(RESUMEN, 150.0, {"prioridad": "mora_interes_capital"})
        self.assertEqual(d, {"capital_pagado": 0.0, "interes_pagado": 50.0, "mora_pagada": 100.0})

    def test_capital_interes(self):
        d = asignar_desglose(RESUMEN, 600.0, {"prioridad": "capital_interes"})
        self.assertEqual(d, {"capital_pagado": 300.0, "interes_pagado": 200.0, "mora_pagada": 100.0})

    def test_personalizada_exceso_al_ultimo(self):
        d = asignar_desglose(RESUMEN, 999.0, {
            "prioridad": "personalizada",
            "orden_personalizado": ["interes", "capital", "mora"],
        })
        # interes 200 + capital 300 = 500; sobran 499 → todo a mora (última)
        self.assertEqual(d["mora_pagada"], 499.0)
        self.assertEqual(d["interes_pagado"], 200.0)
        self.assertEqual(d["capital_pagado"], 300.0)

    def test_cuadre_siempre_exacto(self):
        for prioridad in ("mora_interes_capital", "interes_mora_capital", "capital_interes", "personalizada"):
            politica = {"prioridad": prioridad, "orden_personalizado": ["mora", "capital", "interes"]}
            for valor in (1.0, 99.99, 150.0, 600.0, 999.0):
                d = asignar_desglose(RESUMEN, valor, politica)
                total = d["capital_pagado"] + d["interes_pagado"] + d["mora_pagada"]
                self.assertAlmostEqual(total, valor, places=2, msg=f"{prioridad}/{valor}")


class TestPagoSoloInteres(unittest.TestCase):
    class _Pago:
        capital_pagado = 0.0
        interes_pagado = 200.0

    def test_dispara_con_interes_exacto(self):
        self.assertTrue(es_pago_solo_interes(self._Pago(), RESUMEN))

    def test_no_dispara_con_capital(self):
        self._Pago.capital_pagado = 10.0
        try:
            self.assertFalse(es_pago_solo_interes(self._Pago(), RESUMEN))
        finally:
            self._Pago.capital_pagado = 0.0

    def test_no_dispara_con_interes_parcial(self):
        self._Pago.interes_pagado = 100.0
        try:
            self.assertFalse(es_pago_solo_interes(self._Pago(), RESUMEN))
        finally:
            self._Pago.interes_pagado = 200.0

    def test_dispara_con_interes_en_exceso(self):
        self._Pago.interes_pagado = 250.0
        try:
            self.assertTrue(es_pago_solo_interes(self._Pago(), RESUMEN))
        finally:
            self._Pago.interes_pagado = 200.0


if __name__ == "__main__":
    unittest.main()
