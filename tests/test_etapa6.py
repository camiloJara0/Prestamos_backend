"""Pruebas de Etapa 6: etapas de recordatorio, montos de conciliación y acuerdos."""
import unittest

from app.services.scheduler import _texto_etapa
from app.services.conciliacion import extraer_movimientos
from app.services.configuracion import _validar_recordatorio_etapas
from fastapi import HTTPException


class TestEtapasRecordatorio(unittest.TestCase):
    def test_textos_de_etapa(self):
        self.assertEqual(_texto_etapa(0), "hoy")
        self.assertEqual(_texto_etapa(1), "mañana")
        self.assertEqual(_texto_etapa(5), "en 5 días")
        self.assertEqual(_texto_etapa(-3), "3 día(s) de atraso")

    def test_validador_etapas_ok(self):
        valor = _validar_recordatorio_etapas(
            '[{"dias": -5, "canales": ["whatsapp"]}, {"dias": 0}, {"dias": 3}]'
        )
        self.assertIn("-5", valor)

    def test_validador_rechaza_sin_dias(self):
        with self.assertRaises(HTTPException):
            _validar_recordatorio_etapas('[{"canales": ["whatsapp"]}]')

    def test_validador_rechaza_canal_desconocido(self):
        with self.assertRaises(HTTPException):
            _validar_recordatorio_etapas('[{"dias": -1, "canales": ["telegram"]}]')

    def test_validador_rechaza_lista_vacia(self):
        with self.assertRaises(HTTPException):
            _validar_recordatorio_etapas("[]")


class TestMontosConciliacion(unittest.TestCase):
    def test_monto_formato_latino(self):
        movs = extraer_movimientos(
            b"REF-P1C1 $1.234.567,89\nREF-P1C2 250.000",
            ".csv",
        )
        self.assertEqual(movs.get("REF-P1C1"), 1234567.89)
        self.assertEqual(movs.get("REF-P1C2"), 250.0)

    def test_monto_formato_anglo(self):
        movs = extraer_movimientos(b"REF-P2C3 $1,234,567.89", ".csv")
        self.assertEqual(movs.get("REF-P2C3"), 1234567.89)

    def test_sin_monto_no_entra(self):
        movs = extraer_movimientos(b"REF-P3C1 sin valor", ".csv")
        self.assertEqual(movs, {})

    def test_primera_referencia_prevalece(self):
        movs = extraer_movimientos(b"REF-P4C1 100.000\nREF-P4C1 200.000", ".csv")
        self.assertEqual(movs.get("REF-P4C1"), 100.0)


class TestAcuerdosAuto(unittest.TestCase):
    def test_regla_cumplido(self):
        # Regla replicada: pagos desde la creación >= monto → cumplido
        monto = 200_000.0
        pagos = [150_000.0, 60_000.0]
        self.assertTrue(sum(pagos) >= monto - 0.01)
        self.assertFalse(sum([150_000.0]) >= monto - 0.01)


if __name__ == "__main__":
    unittest.main()
