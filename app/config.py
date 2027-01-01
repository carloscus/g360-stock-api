from __future__ import annotations

from pydantic_settings import BaseSettings


# Margen de seguridad entre el presupuesto absoluto del camino sincronico
# (descarga al ERP + parseo + respuesta) y el timeout del request (middleware).
# El presupuesto debe ser estrictamente menor que request_timeout para que
# nunca lleguemos a 504 por este camino.
#
# NH-5: deadline de pared = request_timeout * 5/6, redondeado hacia abajo.
# Cotas garantizadas: 5 -> 4.0; 10 -> 8.0; 30 -> 25.0.
PRESUPUESTO_MARGEN_FRACCION = 5 / 6  # deadline = request_timeout * 5/6


class Settings(BaseSettings):
    source1_url: str = (
        "http://appweb.cipsa.com.pe:8054/AlmacenStock/DownLoadFiles"
        '?value={"linea":"","porLinea":"tbLinea","grupo":"","porGrupo":"tbGrupo","tipo":"","porTipo":"tbTipo","familia":"","porFamilia":"tbFamilia","parametroX2":"","parametroX1":"0"}'
    )
    source2_url: str = (
        "http://appweb.cipsa.com.pe:8054/AlmacenStock/DownLoadFiles"
        '?value={"linea":"","porLinea":"tbLinea","grupo":"","porGrupo":"tbGrupo","tipo":"","porTipo":"tbTipo","familia":"","porFamilia":"tbFamilia","parametroX2":"1","parametroX1":"0"}'
    )
    api_key: str = ""
    # Clave de lectura para clientes estaticos. Puede ser publica, pero no
    # debe reutilizar la clave administrativa de upload/catalogo.
    read_api_key: str = ""
    cache_ttl_segundos: int = (
        14400  # 4 horas: fuente online + mucha variacion en temporada
    )
    # La fuente de sucursales solo la consulta /almacenes y /resumen, que se
    # piden muy pocas veces. Con el mismo TTL que la general golpeaba al ERP
    # 96 veces al dia sin aportar nada: 96 descargas (8s cada una desde
    # Render) para un endpoint de baja frecuencia.
    cache_ttl_sucursales_segundos: int = 86400  # 24 horas
    cache_ruta: str = "data/stock_cache.json"
    cache_ruta2: str = "data/stock_cache_sucursales.json"
    puerto: int = 8000
    # Catalogo maestro
    catalogo_ruta: str = "data/catalog_cache.json"
    catalogo_ttl_segundos: int = 21600  # 6 horas
    # Tope del JSON de catalogo en bytes (independiente del XLS del S1).
    # El catalogo crece con el negocio (3.6 MB con 3.538 SKUs en v3.6.0) y
    # reutilizar xls_max_bytes (5 MB) lo dejaba a un par de cientos de SKUs
    # de romper la subida con un 413.
    catalogo_max_bytes: int = 33_554_432  # 32 MB
    # Cooldown anti-storm del refresh automatico del catalogo
    catalogo_refresh_max_fallos: int = 2
    catalogo_refresh_cooldown_seg: int = 300  # 5 min sin reintentar tras fallos
    # Fuente remota del catalogo (para auto-cargar cuando el disco es efimero, ej: Render free)
    catalogo_raw_url: str = "https://raw.githubusercontent.com/carloscus/g360-master-data/main/output/catalogo_productos.json"
    # CORS - frontend publicado + desarrollo local
    cors_origins: str = (
        "https://carloscus.github.io,http://localhost:3000,http://localhost:5173"
    )
    # Rate limiting
    rate_limit: str = "60/minute"
    # Tope global (todas las IPs sumadas): protege CPU/costos en Render
    global_rate_limit: str = "150/minute"
    # Request timeout en segundos
    request_timeout: int = 30
    # Maximo tamano de XLS descargado en bytes (5MB)
    xls_max_bytes: int = 5_242_880
    # Nivel de log de la aplicacion. Sin configuracion de logging, el logger
    # raiz queda en WARNING y todos los logger.info (latencia por request,
    # refrescos de cache) se descartan silenciosamente.
    log_nivel: str = 'INFO'
    # Circuit breaker: maximos fallos consecutivos antes de abrir circuito
    circuit_breaker_max_fallos: int = 3
    # Circuit breaker: segundos para resetear despues de abrir
    circuit_breaker_reset_seg: int = 300

    model_config = {"env_file": ".env", "env_prefix": "S1_"}

    def validar_request_timeout(self) -> None:
        """Valida que el request_timeout permita un presupuesto de pared.

        NH-5: request_timeout < 5 s es invalido porque no deja margen para
        el camino sincronico (descarga + parseo + respuesta) antes del 504.
        """
        if self.request_timeout < 5:
            raise ValueError(
                f"S1_REQUEST_TIMEOUT debe ser >= 5 s (valor actual: {self.request_timeout}s). "
                "Por debajo de 5 s no cabe el presupuesto absoluto del camino "
                "sincronico (descarga al ERP + parseo + construccion de respuesta) "
                "antes de que el middleware corte con 504."
            )

    def presupuesto_segundos(self) -> float:
        """Presupuesto absoluto del camino sincronico, en segundos.

        NH-5: deadline de pared = request_timeout * 5/6, redondeado hacia
        abajo para garantizar deadline < request_timeout en todo valor valido.
        Cotas garantizadas: 5 -> 4.0; 10 -> 8.0; 30 -> 25.0.
        """
        return int(self.request_timeout * PRESUPUESTO_MARGEN_FRACCION)


settings = Settings()
settings.validar_request_timeout()
