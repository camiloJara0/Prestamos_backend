import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
)
from sqlalchemy.orm import configure_mappers, relationship

from app.models.base import Base
from app.utils.frecuencia import parsear_dias_cobro, serializar_dias_cobro


def generar_referencia():
    """Genera una referencia única de 6 caracteres. Ejemplo: REF-8A2F9X"""
    return f"REF-{uuid.uuid4().hex[:6].upper()}"


class Cliente(Base):
    __tablename__ = "clientes"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    nombre = Column(String(100), nullable=False)
    # La cédula ya NO es única global: dos prestamistas pueden tener clientes
    # con la misma cédula sin verse entre sí (el servicio valida unicidad
    # dentro del portafolio del usuario).
    cedula = Column(String(20), nullable=False, index=True)
    telefono = Column(String(20))
    email = Column(String(120), nullable=True)  # RF-081: contacto del formulario público
    direccion = Column(String(200))
    persona_referencia = Column(String(100))
    telefono_referencia = Column(String(20))
    observaciones = Column(Text)
    estado = Column(Enum("activo", "inactivo", name="estado_cliente"), default="activo")
    # Consentimiento para recibir notificaciones (NULL = no registrado, se asume
    # aceptado por compatibilidad; False = opt-out explícito, se bloquean envíos).
    acepta_notificaciones = Column(Boolean, default=True, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    prestamos = relationship("Prestamo", back_populates="cliente")
    pagos = relationship("Pago", back_populates="cliente")


class TipoPrestamo(Base):
    __tablename__ = "tipos_prestamo"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    nombre = Column(String(100), nullable=False)
    descripcion = Column(Text)
    interes_mensual = Column(Float)
    max_cuotas = Column(Integer)
    # RF-076: periodicidad de cobro de las cuotas del préstamo
    intervalo_pago = Column(
        Enum("mensual", "quincenal", "bimestral", "personalizado", "dias_fijos", name="intervalo_pago"),
        default="mensual",
        nullable=False,
    )
    intervalo_dias = Column(Integer, nullable=True)  # solo si intervalo_pago = "personalizado"
    _dias_cobro = Column("dias_cobro", Text, nullable=True)  # JSON: [15, 30] si intervalo_pago = "dias_fijos"

    @property
    def dias_cobro(self) -> Optional[list[int]]:
        return parsear_dias_cobro(self._dias_cobro)

    @dias_cobro.setter
    def dias_cobro(self, valor) -> None:
        self._dias_cobro = serializar_dias_cobro(valor)
    # Cómo se aplica el interés de este tipo: "mensual" cobra el % por cada mes
    # calendario; "por_pago" cobra el % por cada cuota/pago (ej. quincenal = 2%
    # por quincena). Ver services/prestamo.calcular_interes_total.
    aplicacion_interes = Column(
        Enum("mensual", "por_pago", name="aplicacion_interes"),
        default="por_pago",
        nullable=False,
    )
    # Configuración de pago POR TIPO DE PRÉSTAMO (Etapa de corrección):
    # `politica_pago` = comportamiento ante pago parcial de intereses
    # (comportamiento, nueva_cuota_interes, extension_periodos);
    # `configuracion_pago` = prioridad/base_mora/multi_cuota/sobrante.
    # Cascada al desembolsar: override del usuario → TIPO → global → default.
    politica_pago = Column(Text, nullable=True)
    configuracion_pago = Column(Text, nullable=True)
    estado = Column(Enum("activo", "inactivo", name="estado_tipo_prestamo"), default="activo")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    prestamos = relationship("Prestamo", back_populates="tipo_prestamo")


class Prestamo(Base):
    __tablename__ = "prestamos"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    cliente_id = Column(Integer, ForeignKey("clientes.id"))
    tipo_prestamo_id = Column(Integer, ForeignKey("tipos_prestamo.id"))

    fecha_prestamo = Column(Date)
    capital_prestado = Column(Float)
    porcentaje_interes = Column(Float)
    interes_total = Column(Float)
    monto_total = Column(Float)

    numero_cuotas = Column(Integer)
    valor_cuota = Column(Float)
    saldo_pendiente = Column(Float)

    estado = Column(
        Enum(
            "activo", "pagado", "perdido", "renovado", "refinanciado",
            # Estados operativos de cartera (T5.2): no cambian saldos ni
            # pagabilidad; castigado ≠ condonación (la deuda sigue viva).
            "juridico", "en_cobranza", "demanda", "castigado",
            name="estado_prestamo",
        ),
        default="activo",
    )
    observaciones = Column(Text)
    # Política de pago parcial de intereses congelada al desembolso (JSON).
    # Si es NULL (préstamos antiguos) se resuelve la configuración vigente.
    politica_pago = Column(Text, nullable=True)
    # Snapshot GENERAL de políticas al desembolso (T2.2): JSON por dominio
    # {"pagos": {...}}. Convive con `politica_pago` (legacy) hasta migrar
    # toda la lectura al nuevo campo; el snapshot manda sobre la config.
    politica_json = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    cliente = relationship("Cliente", back_populates="prestamos")
    tipo_prestamo = relationship("TipoPrestamo", back_populates="prestamos")
    cuotas = relationship("PrestamoCuota", back_populates="prestamo")
    pagos = relationship("Pago", back_populates="pagos" if False else "prestamo")
    reestructuraciones = relationship("PrestamoReestructuracion", back_populates="prestamo")


class PrestamoCuota(Base):
    __tablename__ = "prestamo_cuotas"

    id = Column(Integer, primary_key=True, index=True)
    prestamo_id = Column(Integer, ForeignKey("prestamos.id"))
    numero_cuota = Column(Integer)
    fecha_vencimiento = Column(Date)
    valor_cuota = Column(Float)
    monto_interes = Column(Float, default=0.0)
    capital = Column(Float)
    interes = Column(Float)
    mora = Column(Float)
    estado = Column(
        Enum(
            "pendiente", "pagado", "vencido", "parcial",
            "prorrogada", "trasladada", "reestructurada", "refinanciada",
            name="estado_cuota",
        ),
        default="pendiente",
    )
    reestructuracion_id = Column(Integer, ForeignKey("prestamos_reestructuraciones.id"), nullable=True)

    referencia_pago = Column(
        String(50), 
        unique=True, 
        index=True, 
        default=generar_referencia, 
        nullable=True
    )
    fecha_pago = Column(Date, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    prestamo = relationship("Prestamo", back_populates="cuotas")
    pagos = relationship("Pago", back_populates="cuota")


class TipoPago(Base):
    __tablename__ = "tipos_pago"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    nombre = Column(String(50), nullable=False)
    descripcion = Column(Text)
    estado = Column(Enum("activo", "inactivo", name="estado_tipo_pago"), default="activo")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    pagos = relationship("Pago", back_populates="tipo_pago")


class MetodoPagoPrestamista(Base):
    """Tabla para registrar las cuentas de Nequi, Daviplata, Bancolombia y QR del prestamista."""
    __tablename__ = "metodos_pago_prestamista"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id", ondelete="CASCADE"), nullable=False)
    banco = Column(String(50), nullable=False)        # Ej: Nequi, Daviplata, Bancolombia
    tipo_cuenta = Column(String(50), default="Ahorros") # Ej: Ahorros, Corriente, Llave
    numero_cuenta = Column(String(50), nullable=False)  # Número de cuenta o teléfono
    titular = Column(String(100), nullable=False)       # Nombre del titular
    documento_titular = Column(String(20), nullable=True) # Cédula/NIT para soporte tributario
    qr_code_url = Column(String(255), nullable=True)   # Ruta/URL de la imagen del QR
    activo = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    usuario = relationship("Usuario", back_populates="metodos_pago")


class Pago(Base):
    __tablename__ = "pagos"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    prestamo_id = Column(Integer, ForeignKey("prestamos.id"))
    cliente_id = Column(Integer, ForeignKey("clientes.id"))
    cuota_id = Column(Integer, ForeignKey("prestamo_cuotas.id"), nullable=True)
    tipo_pago_id = Column(Integer, ForeignKey("tipos_pago.id"))

    fecha_pago = Column(Date)
    valor_pagado = Column(Float)
    capital_pagado = Column(Float)
    interes_pagado = Column(Float)
    mora_pagada = Column(Float)
    observaciones = Column(Text)

    # NUEVOS CAMPOS: Referencia de recibo y lógica de devolución
    referencia_recibo = Column(
        String(50),
        unique=True,
        index=True,
        default=generar_referencia,
        nullable=False,
    )
    estado_pago = Column(
        Enum("confirmado", "devuelto", name="estado_pago"),
        default="confirmado",
        nullable=False,
    )
    fecha_devolucion = Column(DateTime, nullable=True)
    motivo_devolucion = Column(Text, nullable=True)

    # Ledger (Etapa 1, T1.6): saldo del préstamo tras este pago, para
    # reconstruir y auditar la trayectoria del saldo. La micro-migración
    # añade la columna automáticamente a tablas existentes.
    saldo_despues = Column(Float, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    prestamo = relationship("Prestamo", back_populates="pagos")
    cliente = relationship("Cliente", back_populates="pagos")
    cuota = relationship("PrestamoCuota", back_populates="pagos")
    tipo_pago = relationship("TipoPago", back_populates="pagos")


class PagoAplicacion(Base):
    """Pivote pago↔cuota (T3.2): desglose de un pago aplicado a una cuota.

    Un pago convencional genera UNA aplicación; un pago multi-cuota (FIFO)
    o un abono extraordinario generan varias. Todo saldo queda explicable
    por aplicaciones, y el retrofill en init_db llena la historia previa.
    """
    __tablename__ = "pagos_aplicaciones"

    id = Column(Integer, primary_key=True, index=True)
    pago_id = Column(Integer, ForeignKey("pagos.id"), index=True)
    cuota_id = Column(Integer, ForeignKey("prestamo_cuotas.id"), index=True)
    valor = Column(Float)
    capital = Column(Float)
    interes = Column(Float)
    mora = Column(Float)
    created_at = Column(DateTime, default=datetime.utcnow)

    @property
    def referencia_pago(self) -> Optional[str]:
        """Obtiene la referencia única del pago/recibo."""
        return self.referencia_recibo or (self.cuota.referencia_pago if self.cuota else None)


class MovimientoCapital(Base):
    __tablename__ = "movimientos_capital"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    tipo_movimiento = Column(Enum(
        "inversion",
        "retiro",
        "prestamo_otorgado",
        "pago_recibido",
        "ajuste_prestamo",
        "devolucion_pago",
        "perdida",
        name="tipo_movimiento"
    ))
    descripcion = Column(Text)
    valor = Column(Float)
    fecha = Column(Date)
    prestamo_id = Column(Integer, ForeignKey("prestamos.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class HistorialPoliticaPago(Base):
    """Auditoría de la política de pago de intereses aplicada a un pago.

    Registra la fecha del pago, el usuario, la regla aplicada, los saldos
    antes/después, las cuotas afectadas, las cuotas generadas
    automáticamente y el snapshot necesario para revertir el cambio
    estructural en caso de devolución (RF: auditoría de recálculos).
    """
    __tablename__ = "historial_politicas_pago"

    id = Column(Integer, primary_key=True, index=True)
    pago_id = Column(Integer, ForeignKey("pagos.id"))
    prestamo_id = Column(Integer, ForeignKey("prestamos.id"))
    cuota_id = Column(Integer, ForeignKey("prestamo_cuotas.id"))
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), nullable=True)
    comportamiento = Column(String(30))
    politica = Column(Text)
    prioridad = Column(String(30))
    saldo_antes = Column(Float)
    saldo_despues = Column(Float)
    cuotas_afectadas = Column(Text)
    cuotas_generadas = Column(Text)
    detalle = Column(Text)
    fecha = Column(DateTime, default=datetime.utcnow)
    created_at = Column(DateTime, default=datetime.utcnow)

    pago = relationship("Pago")
    prestamo = relationship("Prestamo")


class PoliticaHistorial(Base):
    """Historial inmutable de cambios en políticas financieras (T2.3).

    Cada actualización de una clave `politica_*` guarda el valor anterior,
    el nuevo, quién cambió y su justificación. Los préstamos NO cambian:
    conservan el snapshot congelado al desembolso (compatibilidad histórica).
    """
    __tablename__ = "politicas_historial"

    id = Column(Integer, primary_key=True, index=True)
    clave = Column(String(100), index=True)
    valor_anterior = Column(Text, nullable=True)
    valor_nuevo = Column(Text, nullable=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), nullable=True)
    justificacion = Column(Text, nullable=True)
    fecha = Column(DateTime, default=datetime.utcnow)
    created_at = Column(DateTime, default=datetime.utcnow)


class PrestamosRefinanciacion(Base):
    """Refinanciación consolidada (T4.2): N orígenes → un nuevo préstamo.

    Cada origen registra qué se incluyó (capital, interés vencido, mora)
    para trazabilidad exacta del saldo del nuevo préstamo. Las cuotas
    pendientes de los orígenes quedan `refinanciada` (absorbidas, no
    pagables) y el préstamo origen pasa a estado `refinanciado`.
    """
    __tablename__ = "prestamos_refinanciaciones"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    prestamo_nuevo_id = Column(Integer, ForeignKey("prestamos.id"), index=True)
    prestamo_origen_id = Column(Integer, ForeignKey("prestamos.id"), index=True)
    fecha = Column(Date)
    capital = Column(Float)
    interes_vencido = Column(Float)
    mora = Column(Float)
    motivo = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class AcuerdoPago(Base):
    """Acuerdo/promesa de pago (T4.3): compromiso del cliente con fecha.

    Estados: pendiente → cumplido (si hay pago >= monto antes de la fecha)
    o vencido. Se marca manualmente (check del cron deferido a Etapa 6).
    """
    __tablename__ = "acuerdos_pago"

    id = Column(Integer, primary_key=True, index=True)
    prestamo_id = Column(Integer, ForeignKey("prestamos.id"), index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), nullable=True)
    fecha_compromiso = Column(Date)
    monto = Column(Float)
    estado = Column(
        Enum("pendiente", "cumplido", "vencido", name="estado_acuerdo"),
        default="pendiente",
    )
    observaciones = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class Garantia(Base):
    """Garantía de un préstamo (Etapa 5, T5.1 / NR10).

    Tipos: sin_garantia, prenda, vehiculo, hipoteca, codeudor, fiador, otra.
    El codeudor/fiador se vincula a otro cliente existente
    (`codeudor_cliente_id`). Estados: ACTIVA → LIBERADA | EJECUTADA.
    Los documentos se registran como lista JSON de nombres/rutas.
    """
    __tablename__ = "garantias"

    id = Column(Integer, primary_key=True, index=True)
    prestamo_id = Column(Integer, ForeignKey("prestamos.id"), index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), nullable=True)
    tipo = Column(String(20))
    valor = Column(Float, default=0.0)
    estado = Column(
        Enum("activa", "liberada", "ejecutada", name="estado_garantia"),
        default="activa",
    )
    descripcion = Column(Text, nullable=True)
    codeudor_cliente_id = Column(Integer, ForeignKey("clientes.id"), nullable=True)
    documentos = Column(Text, nullable=True)  # JSON: [{"nombre", "ruta"}]
    fecha_registro = Column(Date)
    fecha_liberacion = Column(Date, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class PrestamoRenovacion(Base):
    __tablename__ = "prestamos_renovaciones"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    prestamo_anterior_id = Column(Integer, ForeignKey("prestamos.id"))
    prestamo_nuevo_id = Column(Integer, ForeignKey("prestamos.id"))
    fecha = Column(Date)
    observaciones = Column(Text)
    # Desglose de la renovación: saldo anterior absorbido y condiciones nuevas.
    capital_anterior = Column(Float, nullable=True)
    interes_anterior = Column(Float, nullable=True)
    mora_anterior = Column(Float, nullable=True)
    abono = Column(Float, nullable=True)
    monto_nuevo = Column(Float, nullable=True)
    interes_nuevo = Column(Float, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class PrestamoReestructuracion(Base):
    """Plan de reestructuración de un préstamo en mora (RF-035)."""
    __tablename__ = "prestamos_reestructuraciones"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    prestamo_id = Column(Integer, ForeignKey("prestamos.id"))
    fecha = Column(Date)
    motivo = Column(Text)
    saldo_anterior = Column(Float)
    numero_cuotas = Column(Integer)
    porcentaje_interes = Column(Float)
    valor_cuota = Column(Float)
    monto_plan = Column(Float)
    estado = Column(String(20), default="activa")  # activa | cerrada
    created_at = Column(DateTime, default=datetime.utcnow)

    prestamo = relationship("Prestamo", back_populates="reestructuraciones")


class Mora(Base):
    __tablename__ = "moras"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    prestamo_id = Column(Integer, ForeignKey("prestamos.id"))
    cuota_id = Column(Integer, ForeignKey("prestamo_cuotas.id"))
    fecha = Column(Date)
    valor = Column(Float)
    estado = Column(String(50))
    created_at = Column(DateTime, default=datetime.utcnow)


class PrestamoPerdido(Base):
    __tablename__ = "prestamos_perdidos"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    prestamo_id = Column(Integer, ForeignKey("prestamos.id"))
    fecha = Column(Date)
    valor_perdido = Column(Float)
    motivo = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)


class Usuario(Base):
    __tablename__ = "usuarios"

    id = Column(Integer, primary_key=True, index=True)
    nombre = Column(String(100), nullable=False)
    email = Column(String(100), unique=True, nullable=False)
    hashed_password = Column(String(255), nullable=False)
    rol = Column(Enum("admin", "prestamista", "usuario", name="rol_usuario"), default="usuario")
    estado = Column(Enum("activo", "inactivo", name="estado_usuario"), default="activo")

    reset_token = Column(String(255), nullable=True)
    reset_token_expires = Column(DateTime, nullable=True)

    created_at = Column(
        DateTime,
        default=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
    )
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
        onupdate=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
    )

    tokens = relationship("Token", back_populates="usuario", cascade="all, delete-orphan")
    auditorias = relationship("Auditoria", back_populates="usuario")
    push_subscriptions = relationship(
        "PushSubscription",
        back_populates="usuario",
        cascade="all, delete-orphan",
    )
    metodos_pago = relationship(
        "MetodoPagoPrestamista",
        back_populates="usuario",
        cascade="all, delete-orphan",
    )


class Token(Base):
    __tablename__ = "tokens"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"))
    access_token = Column(Text, nullable=False)
    refresh_token = Column(Text, nullable=False)
    activo = Column(Integer, default=1)
    created_at = Column(DateTime, default=datetime.utcnow)
    expires_at = Column(DateTime, nullable=False)
    # Backoffice: contexto de la sesión (nunca se almacenan secretos aquí,
    # solo metadatos para el historial de accesos).
    ultimo_uso_at = Column(DateTime, nullable=True)
    ip_address = Column(String(50), nullable=True)
    user_agent = Column(String(255), nullable=True)

    usuario = relationship("Usuario", back_populates="tokens")


class Capital(Base):
    __tablename__ = "capital"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    monto_total = Column(Float, default=0.0)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ConfiguracionSistema(Base):
    __tablename__ = "configuracion_sistema"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    clave = Column(String(100), unique=True, nullable=False)
    valor = Column(String(255), nullable=False)
    descripcion = Column(Text)
    tipo_valor = Column(String(50), default="float")
    activo = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def __repr__(self):
        return f"<ConfiguracionSistema(clave={self.clave}, valor={self.valor})>"


class ConfiguracionUsuario(Base):
    """Override de parámetro (ej. mora) propio de un usuario.

    La lectura siempre es en cascada: si el usuario autenticado tiene esta
    clave, se usa su valor; si no, se usa la fila global de
    `configuracion_sistema`. Esto permite la configuración personalizada
    por usuario (RF de mora configurable) sin tocar el esquema global.
    """

    __tablename__ = "configuracion_usuario"
    __table_args__ = (
        UniqueConstraint("usuario_id", "clave", name="uq_config_usuario_usuario_clave"),
    )

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=False)
    clave = Column(String(100), nullable=False, index=True)
    valor = Column(String(255), nullable=False)
    descripcion = Column(Text)
    tipo_valor = Column(String(50), default="string")
    activo = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def __repr__(self):
        return f"<ConfiguracionUsuario(clave={self.clave}, usuario_id={self.usuario_id})>"


class Auditoria(Base):
    __tablename__ = "auditoria"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"))
    tabla_afectada = Column(String(100), nullable=False)
    tipo_operacion = Column(String(50), nullable=False)
    registro_id = Column(Integer)
    valores_anteriores = Column(Text)
    valores_nuevos = Column(Text)
    descripcion = Column(Text)
    ip_address = Column(String(50))
    fecha = Column(DateTime, default=datetime.utcnow)
    # Backoffice: trazabilidad de eventos de seguridad.
    user_agent = Column(String(255), nullable=True)
    request_id = Column(String(36), nullable=True)
    resultado = Column(
        Enum("ok", "fallido", name="resultado_auditoria"),
        nullable=True,
    )

    usuario = relationship("Usuario", back_populates="auditorias")

    def __repr__(self):
        return f"<Auditoria(tabla={self.tabla_afectada}, operacion={self.tipo_operacion}, fecha={self.fecha})>"


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"

    key = Column(String(255), primary_key=True, index=True)
    response = Column(Text, nullable=False)
    status_code = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class PushSubscription(Base):
    __tablename__ = "push_subscriptions"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(
        Integer, ForeignKey("usuarios.id", ondelete="CASCADE"), nullable=False
    )
    endpoint = Column(Text, nullable=False, unique=True)
    p256dh = Column(String(255), nullable=False)
    auth = Column(String(255), nullable=False)
    created_at = Column(
        DateTime,
        default=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
    )

    usuario = relationship("Usuario", back_populates="push_subscriptions")


class SolicitudPrestamo(Base):
    """Solicitud de préstamo (RF-020 a RF-022, RF-065)."""
    __tablename__ = "solicitudes_prestamo"

    id = Column(Integer, primary_key=True, index=True)
    cliente_id = Column(Integer, ForeignKey("clientes.id"), nullable=False)
    tipo_prestamo_id = Column(Integer, ForeignKey("tipos_prestamo.id"), nullable=False)

    monto_solicitado = Column(Float, nullable=False)
    plazo_cuotas = Column(Integer, nullable=False)
    porcentaje_interes = Column(Float, nullable=False)
    motivo = Column(Text, nullable=False)

    estado = Column(
        Enum(
            "pendiente",
            "aprobada",
            "rechazada",
            "convertida",
            "expirada",
            name="estado_solicitud",
        ),
        default="pendiente",
        nullable=False,
    )

    usuario_creador_id = Column(Integer, ForeignKey("usuarios.id"))
    evaluador_id = Column(Integer, ForeignKey("usuarios.id"), nullable=True)
    fecha_decision = Column(DateTime, nullable=True)
    motivo_decision = Column(Text, nullable=True)
    fecha_expiracion = Column(Date, nullable=True)

    prestamo_id = Column(Integer, ForeignKey("prestamos.id"), nullable=True)

    puntaje_scoring = Column(Float, nullable=True)
    scoring_detalle = Column(Text, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    cliente = relationship("Cliente")
    tipo_prestamo = relationship("TipoPrestamo")
    prestamo = relationship("Prestamo")
    creador = relationship("Usuario", foreign_keys=[usuario_creador_id])
    evaluador = relationship("Usuario", foreign_keys=[evaluador_id])


class Notificacion(Base):
    """Registro interno de notificaciones (RF-023)."""
    __tablename__ = "notificaciones"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), nullable=False)
    titulo = Column(String(150), nullable=False)
    mensaje = Column(Text, nullable=False)
    url = Column(String(255), nullable=True)
    tipo = Column(String(50), default="solicitud")
    leida = Column(Boolean, default=False)
    push_enviado = Column(Boolean, default=False)
    fecha = Column(DateTime, default=datetime.utcnow)

    usuario = relationship("Usuario")


class PlantillaMensaje(Base):
    """Plantillas de mensajes por canal (RF-063)."""
    __tablename__ = "plantillas_mensaje"
    # La clave es única POR USUARIO: dos prestamistas pueden tener plantillas
    # con la misma clave sin afectarse entre sí (aislamiento multiusuario).
    __table_args__ = (
        UniqueConstraint("usuario_id", "clave", "canal", name="uq_plantillas_usuario_clave"),
    )

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    clave = Column(String(80), nullable=False)
    canal = Column(
        Enum("email", "sms", "whatsapp", name="canal_plantilla"),
        nullable=False,
    )
    nombre = Column(String(120), nullable=False)
    asunto = Column(String(200), nullable=True)
    cuerpo = Column(Text, nullable=False)
    activa = Column(Boolean, default=True)
    # Adjunto que acompaña al mensaje: NULL/"ninguno" o "comprobante_pago" (PDF).
    adjunto = Column(String(30), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    @property
    def fija(self) -> bool:
        from app.services.plantillas import es_plantilla_fija

        return es_plantilla_fija(self)


class Contrato(Base):
    """Contrato electrónico generado y firmado (RF-066)."""
    __tablename__ = "contratos"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    solicitud_id = Column(Integer, ForeignKey("solicitudes_prestamo.id"), nullable=True)
    prestamo_id = Column(Integer, ForeignKey("prestamos.id"), nullable=True)
    estado = Column(
        Enum("emitido", "en_firma", "firmado", "rechazado", name="estado_contrato"),
        default="emitido",
        nullable=False,
    )
    ruta_archivo = Column(String(255), nullable=False)
    hash_documento = Column(String(64), nullable=False)
    firmante_nombre = Column(String(120), nullable=True)
    firmante_documento = Column(String(30), nullable=True)
    fecha_emision = Column(DateTime, default=datetime.utcnow)
    fecha_firma = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    solicitud = relationship("SolicitudPrestamo")
    prestamo = relationship("Prestamo")


class TransaccionPasarela(Base):
    """Transacción de pago en línea vía pasarela (RF-064)."""
    __tablename__ = "transacciones_pasarela"

    id = Column(Integer, primary_key=True, index=True)
    cuota_id = Column(Integer, ForeignKey("prestamo_cuotas.id"), nullable=False)
    monto = Column(Float, nullable=False)
    pasarela = Column(String(50), default="piloto")
    estado = Column(
        Enum("pendiente", "confirmada", "fallida", "expirada", name="estado_pasarela"),
        default="pendiente",
        nullable=False,
    )
    referencia_externa = Column(String(100), nullable=True)
    url_pago = Column(String(255), nullable=True)
    motivo_falla = Column(String(255), nullable=True)
    pago_id = Column(Integer, ForeignKey("pagos.id"), nullable=True)
    creado_por = Column(Integer, ForeignKey("usuarios.id"), nullable=True)
    fecha_creacion = Column(DateTime, default=datetime.utcnow)
    fecha_confirmacion = Column(DateTime, nullable=True)

    cuota = relationship("PrestamoCuota")
    pago = relationship("Pago")


class EnvioMensaje(Base):
    """Registro de envíos y omisiones por canal (RF-061, RF-062).

    Trazabilidad completa: usuario dueño, cliente destinatario, plantilla,
    canal, estado (pendiente/enviado/entregado/leído/omitido/fallido),
    respuesta del proveedor y error detallado.
    """
    __tablename__ = "envios_mensaje"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    cliente_id = Column(Integer, ForeignKey("clientes.id"), index=True, nullable=True)
    canal = Column(Enum("email", "sms", "whatsapp", name="canal_envio"), nullable=False)
    destinatario = Column(String(120), nullable=False)
    asunto = Column(String(200), nullable=True)
    cuerpo = Column(Text, nullable=True)
    plantilla_id = Column(Integer, ForeignKey("plantillas_mensaje.id"), nullable=True)
    # Sin CHECK para permitir los estados de entrega de WhatsApp
    # (pendiente/enviado/entregado/leído) además de omitido/fallido.
    estado = Column(String(30), default="enviado", nullable=False, index=True)
    revisado = Column(Boolean, default=True, nullable=False, index=True)
    motivo = Column(String(255), nullable=True)
    dedupe_clave = Column(String(120), nullable=True)  # RF-079: evita duplicados por evento/día
    fecha = Column(DateTime, default=datetime.utcnow)
    # Trazabilidad WhatsApp
    whatsapp_message_id = Column(String(120), nullable=True)
    respuesta_proveedor = Column(Text, nullable=True)
    error_detalle = Column(Text, nullable=True)
    # Plantilla oficial de Meta usada (estadísticas) y mensaje respondido (hilo).
    meta_plantilla_id = Column(
        Integer, ForeignKey("plantillas_meta.id"), nullable=True, index=True
    )
    responde_a_id = Column(Integer, ForeignKey("envios_mensaje.id"), nullable=True)

    plantilla = relationship("PlantillaMensaje")


class EventoWebhookWhatsApp(Base):
    """Bitácora cruda de eventos recibidos del webhook de WhatsApp (Meta).

    Permite diagnosticar la entrega real de los mensajes: qué reportó Meta
    (sent/delivered/read/failed con sus errores), si el evento siquiera llegó
    y si la firma X-Hub-Signature-256 fue válida.
    """
    __tablename__ = "webhook_eventos_whatsapp"

    id = Column(Integer, primary_key=True, index=True)
    fecha = Column(DateTime, default=datetime.utcnow, index=True)
    firma_valida = Column(Boolean, default=True, nullable=False)
    tipo = Column(String(20), nullable=True)  # status | message | rechazado | otro
    message_id = Column(String(120), nullable=True, index=True)
    estado = Column(String(30), nullable=True)  # sent/delivered/read/failed/recibido
    payload = Column(Text, nullable=True)  # JSON crudo del evento


class PlantillaMeta(Base):
    """Plantilla oficial de WhatsApp (Meta Cloud API) sincronizada con la app.

    El catálogo es por WABA: varios prestamistas pueden compartir la misma
    cuenta de WhatsApp Business y reutilizar las mismas plantillas mediante
    parámetros dinámicos (sin duplicarlas en Meta).
    """
    __tablename__ = "plantillas_meta"
    __table_args__ = (
        UniqueConstraint(
            "waba_id", "name", "language", name="uq_plantillas_meta_waba_nombre_idioma"
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    # Creador de la plantilla (NULL = sincronizada / corporativa).
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    waba_id = Column(String(50), nullable=False, index=True)
    meta_template_id = Column(String(50), nullable=True, index=True)
    name = Column(String(512), nullable=False)
    language = Column(String(20), nullable=False, default="es")
    category = Column(String(30), nullable=True)  # UTILITY | MARKETING | AUTHENTICATION
    # APPROVED | PENDING | REJECTED | PAUSED | DISABLED | ...
    status = Column(String(30), nullable=True, index=True)
    rejected_reason = Column(String(100), nullable=True)
    components = Column(Text, nullable=True)  # JSON crudo de Meta
    parametros = Column(Integer, default=0)  # parámetros del cuerpo ({{1}}..{{n}})
    quality_score = Column(Text, nullable=True)
    ultima_sincronizacion = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class PlantillaMetaVinculo(Base):
    """Vínculo plantilla interna (por prestamista) ↔ plantilla oficial de Meta.

    Una plantilla interna apunta a una sola plantilla de Meta (Unique en
    plantilla_id); varias internas pueden reutilizar la misma de Meta.
    """
    __tablename__ = "plantilla_meta_vinculos"
    __table_args__ = (
        UniqueConstraint("plantilla_id", name="uq_vinculo_plantilla"),
    )

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    plantilla_id = Column(
        Integer, ForeignKey("plantillas_mensaje.id"), nullable=False, index=True
    )
    plantilla_meta_id = Column(
        Integer, ForeignKey("plantillas_meta.id"), nullable=False, index=True
    )
    created_at = Column(DateTime, default=datetime.utcnow)


class HistorialImportacion(Base):
    """Bitácora de importaciones masivas Excel/CSV (Fase 4).

    Registra cada ejecución: entidad, archivo, conteos y el detalle de
    errores por fila (JSON en `bitacora`) para auditoría y reporte.
    """
    __tablename__ = "importaciones_log"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), nullable=False, index=True)
    entidad = Column(String(20), nullable=False)  # clientes|prestamos|pagos|cuotas
    archivo_nombre = Column(String(255), nullable=True)
    total_filas = Column(Integer, default=0)
    exitosos = Column(Integer, default=0)
    errores = Column(Integer, default=0)
    bitacora = Column(Text, nullable=True)  # JSON: lista de errores por fila
    created_at = Column(DateTime, default=datetime.utcnow)


class CampanaMensaje(Base):
    """Campaña de mensajes automáticos programada por el prestamista (Fase 2).

    Combina una plantilla, un criterio de destinatarios (recordatorios:
    próximos a vencer / vencidos) y un horario (diario/semanal/mensual).
    El scheduler registra un job cron por campaña activa y cada ejecución
    queda trazada en `ejecuciones_proceso` con tarea `campana_{id}`.
    """
    __tablename__ = "campanas_mensaje"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), nullable=False, index=True)
    nombre = Column(String(120), nullable=False)
    plantilla_id = Column(Integer, ForeignKey("plantillas_mensaje.id"), nullable=False)
    hora_ejecucion = Column(Time, nullable=False)
    frecuencia = Column(
        Enum("diario", "semanal", "mensual", name="frecuencia_campana"),
        default="diario",
        nullable=False,
    )
    dia_semana = Column(Integer, nullable=True)  # 0=lunes .. 6=domingo (cron APScheduler)
    dia_mes = Column(Integer, nullable=True)  # 1..28
    filtro_tipo = Column(
        Enum("proximos", "vencidos", name="filtro_campana"),
        default="proximos",
        nullable=False,
    )
    filtro_dias = Column(Integer, default=3, nullable=False)
    estado = Column(
        Enum("activo", "inactivo", name="estado_campana"),
        default="activo",
        nullable=False,
        index=True,
    )
    ultima_ejecucion = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    plantilla = relationship("PlantillaMensaje")

    __table_args__ = (
        UniqueConstraint("usuario_id", "nombre", name="uq_campanas_usuario_nombre"),
    )


class CredencialesWhatsApp(Base):
    """Credenciales propias de WhatsApp Business por prestamista (Modo 2).

    La empresa administra el modo corporativo (variables de entorno); este
    registro permite que cada usuario use su propia cuenta Business con
    validación de conexión y trazabilidad de la última comprobación.
    """
    __tablename__ = "credenciales_whatsapp"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), nullable=False, index=True)
    proveedor = Column(String(40), default="meta_cloud", nullable=False)
    access_token = Column(Text, nullable=False)
    phone_number_id = Column(String(50), nullable=False)
    business_account_id = Column(String(50), nullable=True)
    api_key = Column(Text, nullable=True)
    estado_conexion = Column(String(20), default="sin_probar", nullable=False)
    ultima_validacion = Column(DateTime, nullable=True)
    detalle_validacion = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("usuario_id", name="uq_credenciales_whatsapp_usuario"),
    )


class TipoCita(Base):
    """Tipos de cita personalizados de la agenda (RF-080 / HU-5.3)."""

    __tablename__ = "tipos_cita"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    nombre = Column(String(100), nullable=False)
    descripcion = Column(String(255), nullable=True)
    color = Column(String(20), default="#7c3aed", nullable=False)
    duracion_minutos = Column(Integer, default=30, nullable=False)
    estado = Column(
        Enum("activo", "inactivo", name="estado_tipo_cita"),
        default="activo",
        nullable=False,
    )
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class EventoAgenda(Base):
    """Eventos del calendario operativo (RF-080): cuotas, recogidas, citas y seguimientos."""

    __tablename__ = "eventos_agenda"

    id = Column(Integer, primary_key=True, index=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), index=True, nullable=True)
    tipo = Column(
        Enum("cuota_vence", "recogida", "cita", "seguimiento", "otro", name="tipo_evento_agenda"),
        nullable=False,
    )
    titulo = Column(String(200), nullable=False)
    descripcion = Column(String(500), nullable=True)
    fecha = Column(Date, nullable=False, index=True)
    hora_inicio = Column(String(5), nullable=True)  # HH:MM
    hora_fin = Column(String(5), nullable=True)  # HH:MM
    prestamo_id = Column(Integer, ForeignKey("prestamos.id"), nullable=True)
    cliente_id = Column(Integer, ForeignKey("clientes.id"), nullable=True)
    tipo_cita_id = Column(Integer, ForeignKey("tipos_cita.id"), nullable=True)
    estado = Column(
        Enum("pendiente", "completado", "cancelado", "vencido", name="estado_evento_agenda"),
        default="pendiente",
        nullable=False,
    )
    observaciones = Column(String(500), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    cliente = relationship("Cliente")
    prestamo = relationship("Prestamo")
    tipo_cita = relationship("TipoCita")


class ErroresApp(Base):
    """Incidentes de error agrupados por fingerprint (Backoffice)."""

    __tablename__ = "errores_app"

    id = Column(Integer, primary_key=True, index=True)
    origen = Column(
        Enum("backend", "frontend", name="origen_error"),
        nullable=False,
    )
    nivel = Column(
        Enum("error", "critico", name="nivel_error"),
        default="error",
        nullable=False,
    )
    tipo_exception = Column(String(150), nullable=False)
    mensaje = Column(Text, nullable=False)
    stack_trace = Column(Text, nullable=True)
    endpoint = Column(String(200), nullable=True)
    componente = Column(String(200), nullable=True)
    metodo_http = Column(String(10), nullable=True)
    status_code = Column(Integer, nullable=True)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), nullable=True, index=True)
    ip_address = Column(String(50), nullable=True)
    user_agent = Column(String(255), nullable=True)
    request_id = Column(String(36), nullable=True, index=True)
    version = Column(String(20), nullable=True)
    fingerprint = Column(String(64), nullable=False, index=True)
    ocurrencias = Column(Integer, default=1, nullable=False)
    primera_ocurrencia = Column(DateTime, default=datetime.utcnow, nullable=False)
    ultima_ocurrencia = Column(DateTime, default=datetime.utcnow, nullable=False)
    estado = Column(
        Enum("abierto", "en_seguimiento", "resuelto", "ignorado", name="estado_error"),
        default="abierto",
        nullable=False,
        index=True,
    )
    responsable_id = Column(Integer, ForeignKey("usuarios.id"), nullable=True)
    resolucion = Column(Text, nullable=True)
    fecha_resolucion = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    usuario = relationship("Usuario", foreign_keys=[usuario_id])
    responsable = relationship("Usuario", foreign_keys=[responsable_id])


class MetricaApi(Base):
    """Agregado horario de peticiones API (fuente de series del dashboard)."""

    __tablename__ = "metricas_api"
    __table_args__ = (
        UniqueConstraint(
            "fecha_hora",
            "endpoint",
            "metodo",
            "status_code",
            name="uq_metricas_api_clave",
        ),
    )

    fecha_hora = Column(DateTime, primary_key=True)
    endpoint = Column(String(200), primary_key=True)
    metodo = Column(String(10), primary_key=True)
    status_code = Column(Integer, primary_key=True)
    conteo = Column(Integer, default=0, nullable=False)
    latencia_ms_suma = Column(Float, default=0.0, nullable=False)
    latencia_ms_max = Column(Float, default=0.0, nullable=False)


class EjecucionProceso(Base):
    """Historial de ejecuciones de procesos programados y manuales."""

    __tablename__ = "ejecuciones_proceso"

    id = Column(Integer, primary_key=True, index=True)
    tarea = Column(String(80), nullable=False, index=True)
    origen = Column(
        Enum("programada", "manual", name="origen_ejecucion"),
        default="programada",
        nullable=False,
    )
    estado = Column(
        Enum(
            "pendiente",
            "en_ejecucion",
            "completado",
            "fallido",
            "cancelado",
            name="estado_ejecucion",
        ),
        default="pendiente",
        nullable=False,
        index=True,
    )
    solicitado_por = Column(Integer, ForeignKey("usuarios.id"), nullable=True)
    fecha_solicitud = Column(DateTime, default=datetime.utcnow, nullable=False)
    inicio = Column(DateTime, nullable=True)
    fin = Column(DateTime, nullable=True)
    duracion_ms = Column(Integer, nullable=True)
    intentos = Column(Integer, default=1, nullable=False)
    resultado = Column(Text, nullable=True)
    error_mensaje = Column(Text, nullable=True)

    solicitante = relationship("Usuario", foreign_keys=[solicitado_por])


# Validar relaciones de SQLAlchemy
configure_mappers()