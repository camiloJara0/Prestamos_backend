import io
import re
import pdfplumber
import pandas as pd
from sqlalchemy.orm import Session

from app.core.context import aplicar_filtro_usuario
from app.models import PrestamoCuota, Cliente, Prestamo
from app.schemas.pago import PagoCreate
from app.services.pago import registrar_pago


def extraer_referencias_de_bytes(contenido: bytes, extension: str) -> set[str]:
    """
    Extrae todas las cadenas que coincidan con el patrón REF-P...
    desde archivos PDF, Excel (.xlsx/.xls) o CSV.
    """
    referencias = set()
    patron_ref = r"REF-P\d+C\d+(?:-[A-Z0-9]+)?"

    # --- CASO 1: Archivo PDF ---
    if extension == ".pdf":
        with pdfplumber.open(io.BytesIO(contenido)) as pdf:
            for page in pdf.pages:
                texto = page.extract_text()
                if texto:
                    coincidencias = re.findall(patron_ref, texto)
                    referencias.update(coincidencias)

    # --- CASO 2: Archivo Excel (.xlsx, .xls) ---
    elif extension in [".xlsx", ".xls"]:
        # Lee todas las hojas del Excel
        dict_hojas = pd.read_excel(io.BytesIO(contenido), sheet_name=None, dtype=str)
        for nombre_hoja, df in dict_hojas.items():
            # Convierte toda la tabla a texto plano para buscar el patrón
            texto_completo = df.astype(str).to_string()
            coincidencias = re.findall(patron_ref, texto_completo)
            referencias.update(coincidencias)

    # --- CASO 3: Archivo CSV ---
    elif extension == ".csv":
        df = pd.read_csv(io.BytesIO(contenido), dtype=str)
        texto_completo = df.astype(str).to_string()
        coincidencias = re.findall(patron_ref, texto_completo)
        referencias.update(coincidencias)

    return referencias


def _texto_de_bytes(contenido: bytes, extension: str) -> str:
    """Texto plano unificado del extracto (PDF/Excel/CSV) para buscar montos."""
    if extension == ".pdf":
        with pdfplumber.open(io.BytesIO(contenido)) as pdf:
            return "\n".join((page.extract_text() or "") for page in pdf.pages)
    if extension in (".xlsx", ".xls"):
        dict_hojas = pd.read_excel(io.BytesIO(contenido), sheet_name=None, dtype=str)
        return "\n".join(df.astype(str).to_string() for df in dict_hojas.values())
    if extension == ".csv":
        # Texto CRUDO: reformatear con pandas corrompería los montos
        # (reasigna columnas y trunca decimales).
        return contenido.decode("utf-8", errors="ignore")
    return ""


def extraer_movimientos(contenido: bytes, extension: str) -> dict[str, float]:
    """Referencias con el MONTO del extracto (T6.2, conciliación con montos).

    Busca cada referencia y captura el primer valor monetario cercano en la
    misma línea (formatos $1.234.567,89 | 1234567.89 | $ 1,234,567.89).
    Sin monto legible, la referencia no entra (fallback al valor de cuota).
    """
    texto = _texto_de_bytes(contenido, extension)
    if not texto:
        return {}
    patron = re.compile(
        r"(REF-P\d+C\d+(?:-[A-Z0-9]+)?)\D*?((?:\$?\s?\d{1,3}(?:[.,]\d{3}){2}(?:[.,]\d{2})?)|(?:\$?\s?\d+(?:[.,]\d{1,2})?))"
    )
    movimientos: dict[str, float] = {}
    for ref, valor_texto in patron.findall(texto):
        crudo = valor_texto.replace("$", "").strip()
        # Formato latino (punto=millares, coma=decimales) vs anglo.
        if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d{2})?", crudo):
            crudo = crudo.replace(".", "").replace(",", ".")
        else:
            crudo = crudo.replace(",", "")
        try:
            monto = round(float(crudo), 2)
        except ValueError:
            continue
        if monto <= 0:
            continue
        movimientos.setdefault(ref, monto)
    return movimientos


def procesar_extracto_bancario(contenido: bytes, nombre_archivo: str, db: Session, usuario_id: int) -> dict:
    """
    Lee el extracto (PDF o Excel), cruza las referencias de pago y 
    liquida de forma automática las cuotas que estaban pendientes.
    """
    ext = "." + nombre_archivo.split(".")[-1].lower() if "." in nombre_archivo else ""
    if ext not in [".pdf", ".xlsx", ".xls", ".csv"]:
        raise ValueError("Formato no soportado. Debe ser un archivo PDF, Excel (.xlsx/.xls) o CSV.")

    # 1. Extraer las referencias únicas y los MONTOS del extracto (T6.2)
    referencias_encontradas = extraer_referencias_de_bytes(contenido, ext)
    try:
        montos = extraer_movimientos(contenido, ext)
    except Exception:  # noqa: BLE001 - sin montos la conciliación sigue por valor de cuota
        montos = {}

    pagados_auto = []
    ya_pagados = []
    no_encontrados = []

    # 2. Iterar sobre cada referencia detectada y cruzar con la BD
    for ref in referencias_encontradas:
        # Solo se pueden liquidar cuotas de préstamos propios del usuario.
        cuota = (
            aplicar_filtro_usuario(
                db.query(PrestamoCuota).join(Prestamo, PrestamoCuota.prestamo_id == Prestamo.id),
                Prestamo,
            )
            .filter(PrestamoCuota.referencia_pago == ref)
            .first()
        )

        if not cuota:
            no_encontrados.append(ref)
            continue

        # Si ya figura como PAGADO (o capital trasladado), no duplicamos el registro
        from app.services.estados_cuota import es_saldada

        if es_saldada(cuota.estado):
            ya_pagados.append({
                "referencia": ref,
                "cuota_id": cuota.id,
                "mensaje": "La cuota ya se encontraba liquidada previamente."
            })
            continue

        # 3. Si está PENDIENTE, registrar el pago automáticamente
        prestamo = aplicar_filtro_usuario(db.query(Prestamo), Prestamo).filter(Prestamo.id == cuota.prestamo_id).first()
        if not prestamo:
            no_encontrados.append(ref)
            continue
        
        # Desglose real según la política del préstamo (Etapa 1): el monto
        # depositado se reparte entre mora/interés/capital pendientes en lugar
        # de cargarse íntegro a capital (distorsionaba la caja y los reportes).
        from app.services.pago import resumen_deuda_cuota
        from app.services.politica_pago import asignar_desglose, resolver_politica_prestamo

        resumen = resumen_deuda_cuota(db, cuota)
        politica = resolver_politica_prestamo(db, prestamo)
        total_exigible = round(resumen["total_a_pagar"], 2)
        # T6.2: si el extracto trae monto, manda (limitado a la deuda real);
        # sin monto legible se conserva el valor de cuota histórico.
        monto_extracto = montos.get(ref)
        valor_referencia = monto_extracto if monto_extracto is not None else round(cuota.valor_cuota or 0.0, 2)
        valor = min(valor_referencia, total_exigible)
        if valor <= 0:
            no_encontrados.append(ref)
            continue
        sugerido = asignar_desglose(resumen, valor, politica)

        pago_schema = PagoCreate(
            prestamo_id=cuota.prestamo_id,
            cliente_id=prestamo.cliente_id,
            cuota_id=cuota.id,
            tipo_pago_id=1,  # ID correspondiente a Transferencia / Extracto Bancario
            fecha_pago=str(cuota.fecha_vencimiento),
            valor_pagado=valor,
            capital_pagado=sugerido["capital_pagado"],
            interes_pagado=sugerido["interes_pagado"],
            mora_pagada=sugerido["mora_pagada"],
            observaciones=f"Pago automático por conciliación de extracto bancario ({ref})"
        )

        nuevo_pago = registrar_pago(db, pago_schema, usuario_id=usuario_id)

        pagados_auto.append({
            "referencia": ref,
            "cuota_id": cuota.id,
            "monto_pagado": valor,
            "pago_id": nuevo_pago.id,
            "estado": "PAGADO_AUTOMATICO"
        })

    return {
        "archivo": nombre_archivo,
        "total_referencias_detectadas": len(referencias_encontradas),
        "pagos_registrados_exitosos": pagados_auto,
        "omitidos_ya_pagados": ya_pagados,
        "referencias_no_encontradas": no_encontrados
    }