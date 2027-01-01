"""Excepciones de dominio del servicio de stock.

Ninguna de estas excepciones depende del framework web: se pueden levantar
desde los servicios y traducir a respuestas HTTP en un unico lugar
(app/main.py).
"""
from __future__ import annotations


class DatosNoDisponiblesError(Exception):
    """No hay datos para satisfecer el request y la reposicion fallo o no es posible.

    Atributos:
        codigo: codigo de error estable para el cliente (p. ej. 'sin_datos',
                'descarga_fallida').
        fuente: origen de datos que fallo ('general', 'sucursales', 'catalogo').
        razon: descripcion legible de por que no hay datos.
        cache_expirado: si se sirvio (o se podria servir) cache vencido.
    """

    def __init__(
        self,
        codigo: str,
        fuente: str = "general",
        razon: str = "",
        cache_expirado: bool = False,
    ):
        super().__init__(razon or f"No hay datos disponibles (fuente={fuente})")
        self.codigo = codigo
        self.fuente = fuente
        self.razon = razon
        self.cache_expirado = cache_expirado
