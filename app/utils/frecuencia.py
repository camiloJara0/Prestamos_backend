import json
import re


def separar_dias_cobro(valor) -> list[str]:
    texto = str(valor or "").strip()
    if not texto:
        return []
    try:
        datos = json.loads(texto)
        if isinstance(datos, list):
            return [str(item).strip() for item in datos if str(item).strip()]
    except (TypeError, ValueError):
        pass
    texto = re.sub(r"\s+(?:y|e)\s+", ",", texto, flags=re.IGNORECASE)
    return [parte.strip() for parte in texto.replace(";", ",").split(",") if parte.strip()]


def parsear_dias_cobro(valor) -> list[int] | None:
    """Normaliza los días fijos de cobro mensual (1-31) a una lista ordenada."""
    if valor is None:
        return None
    if isinstance(valor, str):
        texto = valor.strip()
        if not texto:
            return None
        try:
            datos = json.loads(texto)
        except (TypeError, ValueError):
            datos = separar_dias_cobro(texto)
        valor = datos
    if isinstance(valor, (int, float)):
        valor = [valor]
    if not isinstance(valor, (list, tuple, set)):
        return None
    dias: set[int] = set()
    for item in valor:
        try:
            dia = int(str(item).strip())
        except (TypeError, ValueError):
            continue
        if 1 <= dia <= 31:
            dias.add(dia)
    return sorted(dias) or None


def serializar_dias_cobro(valor) -> str | None:
    dias = parsear_dias_cobro(valor)
    if not dias:
        return None
    return json.dumps(dias)


def formatear_dias_cobro(valor) -> str:
    dias = parsear_dias_cobro(valor) or []
    if not dias:
        return "30"
    if len(dias) == 1:
        return str(dias[0])
    return ", ".join(str(dia) for dia in dias[:-1]) + " y " + str(dias[-1])
