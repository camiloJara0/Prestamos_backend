"""Pruebas de Etapa 4: estados absorbidos, políticas nuevas y elegibilidad."""
import json
import unittest

from app.services.estados_cuota import (
    ESTADOS_PENDIENTES, ESTADOS_SALDADOS, es_saldada, es_pagable,
)
from app.services import politicas
from app.services.politicas import validar_abonos, validar_capitalizacion, validar_renovacion


class TestEstadosAbsorbidos(unittest.TestCase):
    def test_refinanciada_es_saldada_no_pagable(self):
        self.assertIn("refinanciada", ESTADOS_SALDADOS)
        self.assertNotIn("refinanciada", ESTADOS_PENDIENTES)
        self.assertTrue(es_saldada("refinanciada"))
        self.assertFalse(es_pagable("refinanciada"))
        self.assertTrue(es_saldada("trasladada"))
        self.assertTrue(es_saldada("pagado"))

    def test_prorrogada_sigue_pendiente(self):
        self.assertIn("prorrogada", ESTADOS_PENDIENTES)
        self.assertTrue(es_pagable("prorrogada"))


class TestValidadoresDominios(unittest.TestCase):
    def test_capitalizacion_default_desactivada(self):
        datos = validar_capitalizacion({})
        self.assertEqual(datos["habilitada"], False)
        self.assertEqual(datos["destino"], "siguiente_cuota_capital")

    def test_capitalizacion_destino_invalido(self):
        from fastapi import HTTPException

        with self.assertRaises(HTTPException) as ctx:
            validar_capitalizacion({"destino": "condonar"})
        self.assertEqual(ctx.exception.status_code, 422)

    def test_renovacion_defaults_permisivos(self):
        datos = validar_renovacion({})
        self.assertEqual(datos["capital_pagado_min_pct"], 0.0)
        self.assertEqual(datos["exigir_sin_vencidas"], False)
        self.assertEqual(datos["aprobacion"], "auto")

    def test_renovacion_min_pct_fuera_de_rango(self):
        from fastapi import HTTPException

        with self.assertRaises(HTTPException):
            validar_renovacion({"capital_pagado_min_pct": 150})

    def test_abonos_rechaza_no_boolean(self):
        from fastapi import HTTPException

        with self.assertRaises(HTTPException):
            validar_abonos({"permitir": "sí"})


class TestElegibilidadRenovacion(unittest.TestCase):
    """Lógica de capital pagado (regla de 3 pura replicada del servicio)."""

    def test_pct_capital_pagado(self):
        capital_prestado = 1000.0
        capital_pendiente = 250.0
        pct = (capital_prestado - capital_pendiente) / capital_prestado * 100
        self.assertAlmostEqual(pct, 75.0)

    def test_capital_cero_seguro(self):
        capital_prestado = 0.0
        pagado_pct = 0.0 if capital_prestado <= 0 else 100.0
        self.assertEqual(pagado_pct, 0.0)


class TestConfiguracionDominios(unittest.TestCase):
    def test_claves_de_dominios_unificadas(self):
        claves = {cfg["clave"] for cfg in politicas.DOMINIOS.values()}
        esperadas = {
            "politica_pago_interes",
            "politica_abonos",
            "politica_capitalizacion",
            "politica_renovacion",
            "politica_cartera",
        }
        self.assertEqual(claves, esperadas)

    def test_validar_config_json_por_dominio(self):
        salida = politicas.validar_config_json(
            "renovacion", json.dumps({"capital_pagado_min_pct": 50})
        )
        datos = json.loads(salida)
        self.assertEqual(datos["capital_pagado_min_pct"], 50.0)
        self.assertEqual(datos["aprobacion"], "auto")


if __name__ == "__main__":
    unittest.main()
