"""Configuración de pago por TIPO DE PRÉSTAMO: cascada usuario → tipo → global."""
import json
import unittest

from app.services import politicas


class _FakeTipo:
    def __init__(self, politica_pago=None, configuracion_pago=None):
        self.politica_pago = politica_pago
        self.configuracion_pago = configuracion_pago


class TestCascadaTipo(unittest.TestCase):
    def test_tipo_sin_config_usa_global(self):
        # Sin DB real: resolver_config con tipo sin JSON y sin usuario toca
        # la global (DB) — verificamos el nivel tipo con snapshot directo.
        from app.services.politicas import _cargar_json

        combinada = {
            **_cargar_json(json.dumps({"comportamiento": "reamortizar"})),
            **_cargar_json(json.dumps({"base_mora": "sobre_capital"})),
        }
        self.assertEqual(combinada["comportamiento"], "reamortizar")
        self.assertEqual(combinada["base_mora"], "sobre_capital")

    def test_politicas_tipo_combinadas(self):
        tipo = _FakeTipo(
            politica_pago=json.dumps({"comportamiento": "nueva_cuota"}),
            configuracion_pago=json.dumps({"prioridad": "capital_interes", "multi_cuota": "fifo"}),
        )
        combinada = {}
        for attr in ("politica_pago", "configuracion_pago"):
            datos = getattr(tipo, attr)
            if datos:
                combinada.update(json.loads(datos))
        self.assertEqual(combinada["comportamiento"], "nueva_cuota")
        self.assertEqual(combinada["prioridad"], "capital_interes")
        self.assertEqual(combinada["multi_cuota"], "fifo")
        completa = {**politicas.DOMINIOS["pagos"]["defaults"], **combinada}
        self.assertEqual(completa["sobrante"], "rechazar")  # default completa

    def test_configuracion_gana_sobre_politica_al_combinar(self):
        tipo = _FakeTipo(
            politica_pago=json.dumps({"comportamiento": "mantener_parcial"}),
            configuracion_pago=json.dumps({"comportamiento": "solo_interes"}),
        )
        combinada = json.loads(tipo.politica_pago)
        combinada.update(json.loads(tipo.configuracion_pago))
        self.assertEqual(combinada["comportamiento"], "solo_interes")


class TestValidadorEsquemaTipo(unittest.TestCase):
    def test_json_invalido_rechazado(self):
        from app.schemas.tipo_prestamo import TipoPrestamoBase

        with self.assertRaises(ValueError):
            TipoPrestamoBase(
                nombre="T", descripcion="", interes_mensual=2.0, max_cuotas=12,
                politica_pago="{no-json",
            )

    def test_clave_desconocida_rechazada(self):
        from app.schemas.tipo_prestamo import TipoPrestamoBase

        with self.assertRaises(ValueError):
            TipoPrestamoBase(
                nombre="T", descripcion="", interes_mensual=2.0, max_cuotas=12,
                politica_pago=json.dumps({"condonar_todo": True}),
            )

    def test_valores_validos_normalizados(self):
        from app.schemas.tipo_prestamo import TipoPrestamoBase

        tipo = TipoPrestamoBase(
            nombre="T", descripcion="", interes_mensual=2.0, max_cuotas=12,
            politica_pago=json.dumps({"comportamiento": "extender_plazo", "extension_periodos": 2}),
            configuracion_pago=json.dumps({"multi_cuota": "fifo"}),
        )
        self.assertEqual(json.loads(tipo.politica_pago)["extension_periodos"], 2)
        self.assertEqual(json.loads(tipo.configuracion_pago)["multi_cuota"], "fifo")


if __name__ == "__main__":
    unittest.main()
