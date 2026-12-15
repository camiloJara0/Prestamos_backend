"""Pruebas del motor de políticas por dominio (Etapa 2, T2.1/T2.2)."""
import json
import unittest

from fastapi import HTTPException

from app.services import politicas
from app.services.politica_pago import es_pago_solo_interes, asignar_desglose


class _FakePrestamo:
    def __init__(self, politica_json=None, politica_pago=None):
        self.politica_json = politica_json
        self.politica_pago = politica_pago


class TestRegistroDominios(unittest.TestCase):
    def test_dominio_pagos_registrado(self):
        self.assertIn("pagos", politicas.DOMINIOS)
        self.assertEqual(politicas.DOMINIOS["pagos"]["clave"], "politica_pago_interes")

    def test_dominio_desconocido_422(self):
        with self.assertRaises(HTTPException) as ctx:
            politicas.validar_dominio("inexistente", {})
        self.assertEqual(ctx.exception.status_code, 422)


class TestValidacion(unittest.TestCase):
    def test_validar_config_json_normaliza(self):
        salida = politicas.validar_config_json("pagos", json.dumps({"comportamiento": "nueva_cuota"}))
        datos = json.loads(salida)
        self.assertEqual(datos["comportamiento"], "nueva_cuota")
        self.assertEqual(datos["sobrante"], "rechazar")

    def test_json_invalido_422(self):
        with self.assertRaises(HTTPException) as ctx:
            politicas.validar_config_json("pagos", "{no-json")
        self.assertEqual(ctx.exception.status_code, 422)

    def test_acepta_dict_directo(self):
        datos = politicas.validar_dominio("pagos", {"prioridad": "capital_interes"})
        self.assertEqual(datos["prioridad"], "capital_interes")


class TestSnapshotPrestamo(unittest.TestCase):
    def test_snapshot_nuevo_manda(self):
        prestamo = _FakePrestamo(politica_json=json.dumps({
            "pagos": {"comportamiento": "reamortizar", "base_mora": "sobre_capital"}
        }))
        politica = politicas.resolver_prestamo(None, prestamo, "pagos")
        self.assertEqual(politica["comportamiento"], "reamortizar")
        self.assertEqual(politica["base_mora"], "sobre_capital")
        self.assertEqual(politica["prioridad"], "mora_interes_capital")  # default completa

    def test_snapshot_legacy_se_interpreta_como_pagos(self):
        prestamo = _FakePrestamo(politica_pago=json.dumps({"comportamiento": "extender_plazo"}))
        politica = politicas.resolver_prestamo(None, prestamo, "pagos")
        self.assertEqual(politica["comportamiento"], "extender_plazo")

    def test_sin_snapshot_toca_config(self):
        # Sin snapshot y sin DB: debe delegar en resolver_config (DB).
        with self.assertRaises(Exception):
            politicas.resolver_prestamo(None, _FakePrestamo(), "pagos")

    def test_snapshot_completo_todos_los_dominios(self):
        prestamo = _FakePrestamo(politica_json=json.dumps({
            "pagos": {"comportamiento": "solo_interes"},
            "abonos": {},
            "capitalizacion": {},
            "renovacion": {},
            "cartera": {},
        }))
        todas = politicas.resolver_prestamo_todas(None, prestamo)
        self.assertEqual(todas["pagos"]["comportamiento"], "solo_interes")
        self.assertEqual(todas["abonos"]["permitir"], False)
        self.assertEqual(todas["capitalizacion"]["habilitada"], False)
        self.assertEqual(todas["renovacion"]["aprobacion"], "auto")


class TestCompatibilidadPago(unittest.TestCase):
    """El flujo existente sigue operando vía politica_pago.py (delegación)."""

    RESUMEN = {"mora_pendiente": 100.0, "interes_pendiente": 200.0, "capital_pendiente": 300.0}

    def test_resolucion_desde_snapshot_nuevo(self):
        prestamo = _FakePrestamo(politica_json=json.dumps({
            "pagos": {"prioridad": "capital_interes"}
        }))
        from app.services.politica_pago import resolver_politica_prestamo
        politica = resolver_politica_prestamo(None, prestamo)
        d = asignar_desglose(self.RESUMEN, 150.0, politica)
        self.assertEqual(d["capital_pagado"], 150.0)
        self.assertEqual(d["mora_pagada"], 0.0)


if __name__ == "__main__":
    unittest.main()
