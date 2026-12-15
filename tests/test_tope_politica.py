"""Pruebas de validación de la política y del tope de pago (T1.1/T1.2)."""
import json
import unittest

from fastapi import HTTPException

from app.services.politica_pago import validar_politica_json
from app.services.pago import calcular_exceso


class TestValidarPolitica(unittest.TestCase):
    def test_sobrante_rechazar_aceptado(self):
        datos = json.loads(validar_politica_json(json.dumps({"sobrante": "rechazar"})))
        self.assertEqual(datos["sobrante"], "rechazar")

    def test_sobrante_invalido_422(self):
        with self.assertRaises(HTTPException) as ctx:
            validar_politica_json(json.dumps({"sobrante": "condonar"}))
        self.assertEqual(ctx.exception.status_code, 422)

    def test_default_incluye_sobrante(self):
        datos = json.loads(validar_politica_json(json.dumps({})))
        self.assertEqual(datos["sobrante"], "rechazar")


class TestTopePago(unittest.TestCase):
    def test_exceso_exacto(self):
        self.assertEqual(calcular_exceso(100.0, 100.0), 0.0)
        self.assertEqual(calcular_exceso(99.99, 100.0), 0.0)
        self.assertEqual(calcular_exceso(100.01, 100.0), 0.01)
        self.assertAlmostEqual(calcular_exceso(150.0, 100.0), 50.0)

    def test_tolerancia_registrar_pago(self):
        # El umbral de registrar_pago es exceso > 0.01: 1 centavo extra pasa.
        self.assertFalse(calcular_exceso(100.01, 100.0) > 0.01)
        self.assertTrue(calcular_exceso(100.02, 100.0) > 0.01)


if __name__ == "__main__":
    unittest.main()
