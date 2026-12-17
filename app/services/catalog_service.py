"""
Catalog Service - Carga y gestión del catálogo maestro de productos.
Lee el catálogo JSON generado por g360-master-data y lo mantiene en memoria.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.config import settings

logger = logging.getLogger(__name__)


class CatalogService:
    """Maneja el catálogo de productos en memoria con TTL."""

    def __init__(self):
        self._lock = threading.Lock()
        self._catalog: dict[str, dict] = {}
        self._meta: dict = {}
        self._fecha_carga: datetime | None = None
        self._ruta_cache = Path(settings.catalogo_ruta)
        # Anti-storm: cooldown tras fallos consecutivos de refresh
        self._refresh_fallos: int = 0
        self._refresh_bloqueado_hasta: datetime | None = None

        # Cargar al iniciar
        self._cargar_si_existe()

    def _cargar_si_existe(self) -> bool:
        """Carga el catálogo desde disco si existe y no ha expirado."""
        with self._lock:
            if not self._ruta_cache.exists():
                return False

            try:
                payload = json.loads(self._ruta_cache.read_text(encoding="utf-8"))
                productos = payload.get("productos", [])
                fecha_str = payload.get("metadata", {}).get("generated_at")

                # Construir mapa por SKU
                catalog = {}
                for p in productos:
                    sku = p.get("sku", "").strip()
                    if sku:
                        catalog[sku] = p

                self._catalog = catalog
                self._meta = payload.get("metadata", {}) or {}
                if fecha_str:
                    self._fecha_carga = datetime.fromisoformat(fecha_str)
                    if self._fecha_carga.tzinfo is None:
                        self._fecha_carga = self._fecha_carga.replace(tzinfo=timezone.utc)
                else:
                    self._fecha_carga = datetime.now(timezone.utc)

                return True
            except (json.JSONDecodeError, OSError):
                return False

    @property
    def cargado(self) -> bool:
        return bool(self._catalog)

    @property
    def metadata(self) -> dict:
        """Metadata del catalogo (incluye la taxonomia publicada)."""
        return self._meta or {}

    def almacenes_nombres(self) -> dict[str, str]:
        """Mapa nombre descriptivo de almacen publicado por master-data."""
        mapa = self._meta.get("almacenes", {}).get("nombres", {}) or {}
        return {str(k).strip(): str(v).strip() for k, v in mapa.items()}

    @property
    def categorias_por_linea(self) -> dict:
        """Taxonomia linea(codigo) -> categoria, publicada por master-data.

        Evita que cada consumidor mantenga su propia copia (que terminaba
        contradiciendose entre /stock y /catalog).
        """
        mapa = self._meta.get("categorias_por_linea") or {}
        return {str(k).strip().upper(): str(v).strip().upper() for k, v in mapa.items()}

    @property
    def lineas_nombre_a_codigo(self) -> dict:
        """Mapa nombre de linea -> codigo, publicado por master-data."""
        mapa = self._meta.get("lineas_nombre_a_codigo") or {}
        return {str(k).strip().upper(): str(v).strip().upper() for k, v in mapa.items()}

    @property
    def total_skus(self) -> int:
        return len(self._catalog)

    @property
    def edad_segundos(self) -> int:
        if not self._fecha_carga:
            return 0
        return int((datetime.now(timezone.utc) - self._fecha_carga).total_seconds())

    @property
    def stale(self) -> bool:
        if not self._fecha_carga:
            return True
        return (datetime.now(timezone.utc) - self._fecha_carga) > timedelta(seconds=settings.catalogo_ttl_segundos)

    def buscar(self, sku: str) -> dict | None:
        """Busca un SKU en el catalogo en memoria (solo lectura).

        N-A: el refresh del catalogo queda en la precarga/background del
        lifespan; buscar nunca toca la red ni bloquea la lectura del request.
        """
        return self._catalog.get(sku.strip().upper())

    def _refrescar_si_es_stale(self) -> None:
        """Refresca el catálogo desde la URL remota si el TTL expiró.

        Anti-storm:
        - Si un refresh ya está en curso (lock ocupado), otros hilos
          siguen de inmediato con el cache actual (no esperan 30s).
        - Tras N fallos consecutivos, se abre un cooldown de M minutos
          sin reintentar (mismo patrón que el circuit breaker del stock).
        - La lectura del catálogo nunca se bloquea por la red.
        """
        if not self.stale:
            return

        ahora = datetime.now(timezone.utc)
        # Cooldown activo: no reintentar
        if self._refresh_bloqueado_hasta and ahora < self._refresh_bloqueado_hasta:
            return
        # Cooldown expirado: resetear
        if self._refresh_bloqueado_hasta and ahora >= self._refresh_bloqueado_hasta:
            self._refresh_bloqueado_hasta = None
            self._refresh_fallos = 0

        # Non-blocking: si otro hilo ya está refrescando, servir cache y salir
        if not self._lock.acquire(blocking=False):
            return
        try:
            # Doble check: otro hilo pudo refrescar mientras esperábamos
            if not self.stale:
                return
            import httpx
            import time

            respuesta = None
            for intento in range(3):
                try:
                    respuesta = httpx.get(settings.catalogo_raw_url, timeout=30)
                    respuesta.raise_for_status()
                    break
                except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPStatusError) as e:
                    if intento == 2:
                        raise
                    if isinstance(e, httpx.HTTPStatusError) and e.response.status_code < 500:
                        raise
                    logger.warning(
                        "Refresh catalogo intento %d/3 fallo: %s",
                        intento + 1, e,
                    )
                    time.sleep(2 * (intento + 1))
            data = respuesta.json()
            # cargar_desde_json adquiere el lock internamente -> liberar antes
            # para no auto-bloquear (threading.Lock no es reentrante)
        except Exception:
            self._refresh_fallos += 1
            if self._refresh_fallos >= settings.catalogo_refresh_max_fallos:
                self._refresh_bloqueado_hasta = ahora + timedelta(
                    seconds=settings.catalogo_refresh_cooldown_seg
                )
                logger.error(
                    "Cooldown catalogo abierto por %ds tras %d fallos consecutivos",
                    settings.catalogo_refresh_cooldown_seg,
                    self._refresh_fallos,
                )
            else:
                logger.warning("Refresh de catalogo fallo (intento %d/%d)",
                               self._refresh_fallos,
                               settings.catalogo_refresh_max_fallos)
            return
        finally:
            self._lock.release()

        self.cargar_desde_json(data)
        # Refresco exitoso: resetear contador de fallos para no arrastrar
        # fallos antiguos hacia el proximo cooldown.
        self._refresh_fallos = 0
        self._refresh_bloqueado_hasta = None
        logger.info("Catalogo refrescado automaticamente: %d SKUs", len(data.get("productos", [])))

    def cargar_desde_url(self, url: str) -> dict:
        """Descarga el catalogo desde una URL remota y lo carga en memoria."""
        import httpx
        import time

        try:
            respuesta = None
            for intento in range(3):
                try:
                    respuesta = httpx.get(url, timeout=30)
                    respuesta.raise_for_status()
                    break
                except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPStatusError) as e:
                    if intento == 2:
                        raise
                    if isinstance(e, httpx.HTTPStatusError) and e.response.status_code < 500:
                        raise
                    logger.warning(
                        "Descarga catalogo intento %d/3 fallo: %s",
                        intento + 1, e,
                    )
                    time.sleep(2 * (intento + 1))
            data = respuesta.json()
        except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPStatusError, json.JSONDecodeError) as e:
            return {"ok": False, "error": f"No se pudo descargar el catalogo: {e}", "total_skus": 0}

        resultado = self.cargar_desde_json(data)
        resultado["ok"] = True
        return resultado

    def cargar_desde_json(self, data: dict) -> dict:
        """Carga un catálogo desde un dict (usado por upload)."""
        with self._lock:
            productos = data.get("productos", [])
            catalog = {}
            for p in productos:
                sku = p.get("sku", "").strip()
                if sku:
                    catalog[sku] = p
            self._catalog = catalog
            self._meta = data.get("metadata", {}) or {}
            self._fecha_carga = datetime.now(timezone.utc)
            self._guardar_en_disco()
            # Re-enriquecer stock items con el nuevo catálogo
            try:
                from app.services.s1_service import servicio_stock
                servicio_stock.re_enriquecer()
            except Exception as e:
                logger.exception(
                    "Re-enriquecimiento fallo tras cargar catalogo: %s", e
                )
            return {
                "total_skus": len(catalog),
                "con_ean14": sum(1 for p in catalog.values() if p.get("ean14")),
                "con_unbx": sum(1 for p in catalog.values() if p.get("un_bx", 1) > 1),
                "descontinuados": sum(1 for p in catalog.values() if p.get("descontinuado")),
            }

    def _guardar_en_disco(self) -> None:
        """Persiste el catálogo en disco para sobreviver reinicios."""
        try:
            self._ruta_cache.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "metadata": {
                    "generated_at": self._fecha_carga.isoformat() if self._fecha_carga else None,
                    "total_productos": len(self._catalog),
                },
                "productos": list(self._catalog.values()),
            }
            # Backup rotativo
            bak = self._ruta_cache.with_suffix(".bak.json")
            if self._ruta_cache.exists():
                self._ruta_cache.rename(bak)
            self._ruta_cache.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

    def health(self) -> dict:
        return {
            "cargado": self.cargado,
            "total_skus": self.total_skus,
            "edad_segundos": self.edad_segundos,
            "stale": self.stale,
            "ttl_segundos": settings.catalogo_ttl_segundos,
        }


# Instancia global
catalog_service = CatalogService()
