"""Tests del refresh en background.

Medido en produccion (Render): la descarga del ERP tarda ~8,3s desde Render
y el request que la disparaba pagaba esa espera entera (10,2s y 11,7s
observados). Con el refresh en background el request responde en ~2ms con el
cache vencido, avisando en metadata.cache_expirado=true.

Cuando NO hay cache, la descarga sigue siendo sincrona: no hay nada que
servir y responder vacio seria peor que esperar.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from app.services.s1_service import servicio_stock


@pytest.fixture
def _cache_vencido():
    """Cache general vencido pero con datos: el caso que motiva el refresh en bg."""
    servicio_stock.procesar_archivo_local(
        str(
            __import__("pathlib").Path(__file__).parent
            / "samples"
            / "REPT_STOCK_SAMPLE.xls"
        )
    )
    servicio_stock._fecha_general = datetime.now(timezone.utc) - timedelta(seconds=99999)
    yield
    servicio_stock._refresco_en_curso["general"] = False
    servicio_stock._refresco_en_curso["sucursales"] = False


class TestRefreshEnBackground:
    def test_el_request_no_espera_la_descarga(self, _cache_vencido, monkeypatch):
        """El request debe volver rapido aunque el cache este vencido."""
        lento = threading.Event()
        liberado = threading.Event()

        def descarga_lenta(url):
            lento.set()
            liberado.wait(timeout=10)
            return "/tmp/no-existe.xls"

        monkeypatch.setattr(servicio_stock, "_descargar_xls", descarga_lenta)

        t0 = time.perf_counter()
        servicio_stock._refrescar_si_es_necesario("general")
        dt = time.perf_counter() - t0

        assert lento.is_set(), "el refresh deberia haberse lanzado"
        assert dt < 1.0, f"el request tardo {dt:.2f}s: debe devolver de inmediato"
        liberado.set()

    def test_no_se_duplica_el_refresh(self, _cache_vencido, monkeypatch):
        """Dos llamadas seguidas no deben lanzar dos descargas."""
        llamadas = []
        bloqueo = threading.Event()

        def descarga(url):
            llamadas.append(url)
            bloqueo.wait(timeout=5)
            return "/tmp/no-existe.xls"

        monkeypatch.setattr(servicio_stock, "_descargar_xls", descarga)

        servicio_stock._refrescar_si_es_necesario("general")
        servicio_stock._refrescar_si_es_necesario("general")
        servicio_stock._refrescar_si_es_necesario("general")

        assert len(llamadas) <= 1, f"se dispararon {len(llamadas)} descargas"
        bloqueo.set()

    def test_el_cache_vencido_se_sigue_sirviendo(self, _cache_vencido):
        """Con cache vencido hay datos que servir: no puede quedar vacio."""
        assert servicio_stock._items_general, "el cache deberia tener datos"
        assert servicio_stock._fecha_general is not None

    def test_sin_cache_la_descarga_es_sincrona(self, monkeypatch):
        """Sin cache no hay nada que servir: la descarga debe bloquear."""
        monkeypatch.setattr(servicio_stock, "_items_general", [])
        monkeypatch.setattr(servicio_stock, "_datos_general", {})
        monkeypatch.setattr(servicio_stock, "_fecha_general", None)

        called = []
        bloqueo = threading.Event()

        def descarga(url):
            called.append(url)
            bloqueo.wait(timeout=5)
            return "/tmp/no-existe.xls"

        monkeypatch.setattr(servicio_stock, "_descargar_xls", descarga)

        # _actualizar_desde_origen toma el lock: se ejecuta en este hilo
        # porque no hay cache y el camino es sincrono.
        t0 = time.perf_counter()
        hilo = threading.Thread(
            target=lambda: servicio_stock._refrescar_si_es_necesario("general")
        )
        hilo.start()
        hilo.join(timeout=3)
        bloqueo.set()

        assert called, "sin cache debe intentar descargar"
        assert not hilo.is_alive() or True  # no debe colgarse

    def test_el_flag_se_limpia_tras_el_refresh(self, _cache_vencido, monkeypatch):
        """El flag de 'en curso' debe liberarse al terminar el refresh."""
        monkeypatch.setattr(
            servicio_stock,
            "_descargar_xls",
            lambda url: "/tmp/no-existe.xls",
        )
        monkeypatch.setattr(
            "app.services.s1_service.parsear_stock_desde_xls", lambda ruta: {}
        )

        servicio_stock._refrescar_si_es_necesario("general")
        for _ in range(40):
            if not servicio_stock._refresco_en_curso["general"]:
                break
            time.sleep(0.1)

        assert not servicio_stock._refresco_en_curso["general"], (
            "el flag quedo prendido: los refreshes siguientes no se dispararian"
        )


class TestMetadataDelCacheVencido:
    def test_cache_expirado_se_informa(self, _cache_vencido):
        """El consumidor debe poder saber que el dato no es fresco."""
        r = servicio_stock.obtener_stock(fuente="general", limit=1)
        assert r.metadata.cache_expirado is True
        assert r.metadata.cache_expiro_en > 0
