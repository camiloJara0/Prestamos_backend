import json
import os
import unittest
from datetime import date
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.base import Base
from app.models.models import (
    Cliente,
    PlantillaMensaje,
    PlantillaMeta,
    Prestamo,
    PrestamoCuota,
    TipoPrestamo,
    Usuario,
)
from app.services import plantillas_meta
from app.services.comprobante_whatsapp import enviar_comprobante_pago


class TestComprobanteWhatsAppMeta(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.usuario = Usuario(
            nombre="Prestamista",
            email="p@test.com",
            hashed_password="x",
            rol="prestamista",
            estado="activo",
        )
        self.db.add(self.usuario)
        self.db.flush()
        self.cliente = Cliente(
            nombre="Juan Perez",
            cedula="123",
            telefono="3001234567",
            estado="activo",
            usuario_id=self.usuario.id,
        )
        self.db.add(self.cliente)
        self.db.flush()
        self.tipo = TipoPrestamo(
            nombre="Personal",
            interes_mensual=2.0,
            max_cuotas=12,
            intervalo_pago="mensual",
            usuario_id=self.usuario.id,
        )
        self.db.add(self.tipo)
        self.db.flush()
        self.prestamo = Prestamo(
            cliente_id=self.cliente.id,
            tipo_prestamo_id=self.tipo.id,
            fecha_prestamo=date.today(),
            capital_prestado=500000.0,
            porcentaje_interes=2.0,
            interes_total=10000.0,
            monto_total=510000.0,
            numero_cuotas=1,
            valor_cuota=510000.0,
            saldo_pendiente=0.0,
            estado="pagado",
            usuario_id=self.usuario.id,
        )
        self.db.add(self.prestamo)
        self.db.flush()
        self.cuota = PrestamoCuota(
            prestamo_id=self.prestamo.id,
            numero_cuota=1,
            fecha_vencimiento=date.today(),
            valor_cuota=510000.0,
            capital=500000.0,
            interes=10000.0,
            mora=0.0,
            estado="pagado",
            referencia_pago="REF-P1C1-AAAA",
        )
        self.db.add(self.cuota)
        self.db.flush()
        self.plantilla = PlantillaMensaje(
            usuario_id=self.usuario.id,
            clave="comprobante_pago",
            canal="whatsapp",
            nombre="Envío de comprobante de pago",
            asunto="Comprobante de pago",
            cuerpo="Hola {{cliente_nombre}}, recibo {{recibo_referencia}}",
            activa=True,
            adjunto="comprobante_pago",
        )
        self.db.add(self.plantilla)
        self.db.flush()
        self.meta = PlantillaMeta(
            usuario_id=self.usuario.id,
            waba_id="waba1",
            meta_template_id="META-1",
            name="comprobante_pago",
            language="es",
            category="UTILITY",
            status="APPROVED",
            components=json.dumps([
                {"type": "HEADER", "format": "DOCUMENT"},
                {
                    "type": "BODY",
                    "text": "Hola {{cliente_nombre}}, recibo {{recibo_referencia}}",
                },
            ]),
            parametros=2,
        )
        self.db.add(self.meta)
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_envia_pdf_por_encabezado_document_y_vincula_por_nombre(self):
        from app.models.models import Pago, TipoPago

        tipo_pago = TipoPago(nombre="Efectivo", usuario_id=self.usuario.id)
        self.db.add(tipo_pago)
        self.db.flush()
        pago = Pago(
            prestamo_id=self.prestamo.id,
            cliente_id=self.cliente.id,
            cuota_id=self.cuota.id,
            tipo_pago_id=tipo_pago.id,
            fecha_pago=date.today(),
            valor_pagado=510000.0,
            capital_pagado=500000.0,
            interes_pagado=10000.0,
            mora_pagada=0.0,
            referencia_recibo="REC-1",
            estado_pago="confirmado",
            usuario_id=self.usuario.id,
        )
        self.db.add(pago)
        self.db.commit()

        capturado = {}

        def _http_falso(metodo, url, **kwargs):
            if url.endswith("/messages"):
                capturado["payload"] = kwargs.get("json")
                return {"messages": [{"id": "wamid-1"}]}
            return {}

        with patch.dict(
            os.environ,
            {"WHATSAPP_PROVIDER": "externo", "WHATSAPP_ACCESS_TOKEN": "tok", "WHATSAPP_PHONE_NUMBER_ID": "123"},
        ), patch.object(plantillas_meta, "_obtener_desde_meta", side_effect=lambda db, meta, uid, corporativo=False: self.meta), \
                patch.object(plantillas_meta, "_subir_documento", return_value="MEDIA-123"), \
                patch.object(plantillas_meta, "_http", side_effect=_http_falso):
            resultado = enviar_comprobante_pago(
                self.db, pago, self.cuota, self.cliente, usuario_id=self.usuario.id
            )

        self.assertEqual(resultado["estado"], "enviado", resultado)
        payload = capturado["payload"]
        self.assertEqual(payload["type"], "template")
        header = payload["template"]["components"][0]
        self.assertEqual(header["type"], "header")
        documento = header["parameters"][0]
        self.assertEqual(documento["type"], "document")
        self.assertEqual(documento["document"]["id"], "MEDIA-123")
        self.assertEqual(documento["document"]["filename"], "Comprobante_REC-1.pdf")


if __name__ == "__main__":
    unittest.main()
