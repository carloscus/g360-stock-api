"""Maquina de estados P1-P5 para lectura de stock.

Precedencia inequívoca (NH-1):
  * Datos disponibles      -> 200 (datos, cache_expirado segun vigencia).
  * Sin datos              -> nunca 200.
  * CB abierto / fuera de horario -> 503 sin_datos, sin tocar la red.
  * Sin datos + descargable -> camino sincronico con deadline absoluto.
  * Descarga fallida       -> 503 datos_no_disponible.

Contrato de codigos 503 (`codigo` del cuerpo de error): `sin_datos`,
`datos_no_disponible`, `espera_agotada`, `parseo_fallido`, `turno_no_adquirido`
y `descarga_fallida`. `datos_no_disponible` es el paraguas de "descarga
fallida" cuando no hay datos que servir; `descarga_fallida` se usa
especificamente cuando la descarga del ERP fallo.

Prohibido publicar snapshot vacio (XLS sin filas / parseo a {}).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

import logging

logger = logging.getLogger(__name__)

# Conjunto cerrado de codigos 503 del contrato de resiliencia. Cualquier otro
# codigo se mapea a datos_no_disponible (no se filtra al cliente).
CODIGOS_503 = frozenset(
    {
        "sin_datos",
        "datos_no_disponible",
        "espera_agotada",
        "parseo_fallido",
        "turno_no_adquirido",
        "descarga_fallida",
    }
)


class EstadoLectura(Enum):
    P1_DATOS_VALIDOS = "p1_datos_validos"  # cache vigente -> 200
    P2_DATOS_VENCIDOS = "p2_datos_vencidos"  # cache vencido -> 200 + expira
    P3_SIN_DATOS_CERRADO = "p3_sin_datos_cerrado"  # CB/fuera horario -> 503 sin_datos
    P4_DESCARGA_SINCRONICA = "p4_descarga_sincronica"  # sin datos, se descarga
    P5_DESCARGA_FALLIDA = "p5_descarga_fallida"  # descarga fallo -> 503


@dataclass
class ResultadoLectura:
    """Resultado de atravesar la maquina de estados.

    codigo_http: 200 o 503.
    cuerpo: dict ya serializable (lista o cuerpo de error pineado).
    cache_expirado: si se sirvio cache vencido.
    fuente: origen de datos.
    estado: estado terminal de la maquina.
    """

    codigo_http: int
    cuerpo: dict | list
    cache_expirado: bool = False
    fuente: str = "general"
    estado: EstadoLectura = EstadoLectura.P1_DATOS_VALIDOS
    headers: dict[str, str] = field(default_factory=dict)


def cuerpo_error_503(
    *,
    codigo: str,
    detalle: str,
    razon: str,
    fuente: str,
    cache_expirado: bool = False,
) -> dict:
    """Cuerpo pineado del 503 (N-I).

    Siempre incluye codigo, detail, razon, fuente. metadata.cache_expirado
    es opcional y solo se incluye cuando es True.
    """
    cuerpo: dict = {
        "codigo": codigo,
        "detail": detalle,
        "razon": razon,
        "fuente": fuente,
    }
    if codigo not in CODIGOS_503:
        logger.warning(
            "Codigo 503 no valido '%s' mapeado a 'datos_no_disponible'", codigo
        )
        codigo = "datos_no_disponible"
        cuerpo["codigo"] = codigo
    if cache_expirado:
        cuerpo["metadata"] = {"cache_expirado": True}
    return cuerpo
