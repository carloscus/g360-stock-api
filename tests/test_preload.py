"""Tests de la precarga del stock al arrancar el servicio.

El disco de Render es efimero: cada reinicio del dyno (deploy o spindown)
pierde el cache. Sin precarga, el primer request tras el reinicio descarga
del ERP de forma sincrona: se observaron 504 Gateway Timeout en produccion
cuando la descarga tardaba 38s.

La precarga se apoya en el refresh en background: corre en un hilo aparte, no
bloquea el arranque y no duplica descargas.
"""
from __future__ import annotations

import ast
import threading
import time
from pathlib import Path

import pytest

from app.services.s1_service import servicio_stock

RAIZ = Path(__file__).parent.parent

# NH-1: parsear_stock_desde_xls nunca debe devolver datos vacios en los tests
# de precarga; un parseo vacio ahora se rechaza (no se publica snapshot vacio).
DATOS_MIN = {
    "VES": {
        "T100": {
            "descripcion": "PRODUCTO T100",
            "um": "UND",
            "linea": "01 - X",
            "grupo": "G",
            "tipo": "T",
            "familia": "F",
            "stock": 1,
            "predespacho": 0,
        }
    }
}


@pytest.fixture
def _sin_cache():
    """Dejar el servicio sin datos, como tras un reinicio con disco efimero."""
    guardados = (
        servicio_stock._datos_general,
        servicio_stock._items_general,
        servicio_stock._enriched_general,
        servicio_stock._fecha_general,
        servicio_stock._datos_sucursales,
        servicio_stock._items_sucursales,
        servicio_stock._enriched_sucursales,
        servicio_stock._fecha_sucursales,
    )
    servicio_stock._datos_general = {}
    servicio_stock._items_general = []
    servicio_stock._enriched_general = []
    servicio_stock._fecha_general = None
    servicio_stock._datos_sucursales = {}
    servicio_stock._items_sucursales = []
    servicio_stock._enriched_sucursales = []
    servicio_stock._fecha_sucursales = None
    yield
    (
        servicio_stock._datos_general,
        servicio_stock._items_general,
        servicio_stock._enriched_general,
        servicio_stock._fecha_general,
        servicio_stock._datos_sucursales,
        servicio_stock._items_sucursales,
        servicio_stock._enriched_sucursales,
        servicio_stock._fecha_sucursales,
    ) = guardados


class TestPrecargarFuentes:
    def test_carga_ambas_fuentes(self, _sin_cache, monkeypatch):
        """precargar_fuentes debe dejar las dos fuentes pobladas."""
        llamadas = []

        def descarga(url):
            llamadas.append(url)
            return "/tmp/no-existe.xls"

        monkeypatch.setattr(servicio_stock, "_descargar_xls", descarga)
        monkeypatch.setattr(
            "app.services.s1_service.parsear_stock_desde_xls", lambda ruta: DATOS_MIN
        )

        servicio_stock.precargar_fuentes()

        assert len(llamadas) == 2, "debe precargar general y sucursales"
        assert servicio_stock._fecha_general is not None
        assert servicio_stock._fecha_sucursales is not None

    def test_es_idempotente(self, _sin_cache, monkeypatch):
        """Con el cache ya vigente no debe volver a descargar."""
        llamadas = []

        def descarga(url):
            llamadas.append(url)
            return "/tmp/no-existe.xls"

        monkeypatch.setattr(servicio_stock, "_descargar_xls", descarga)
        monkeypatch.setattr(
            "app.services.s1_service.parsear_stock_desde_xls", lambda ruta: DATOS_MIN
        )

        servicio_stock.precargar_fuentes()
        servicio_stock.precargar_fuentes()

        assert len(llamadas) == 2, (
            "la segunda pasada no debe descargar: el cache ya esta vigente"
        )

    def test_una_fuente_fallida_no_impide_la_otra(self, _sin_cache, monkeypatch):
        """Si general falla, sucursales debe cargarse igual."""
        from app.config import settings

        llamadas = []

        def descarga(url):
            llamadas.append(url)
            if url == settings.source1_url:
                raise RuntimeError("ERP caido")
            return "/tmp/no-existe.xls"

        monkeypatch.setattr(servicio_stock, "_descargar_xls", descarga)
        monkeypatch.setattr(
            "app.services.s1_service.parsear_stock_desde_xls", lambda ruta: DATOS_MIN
        )

        servicio_stock.precargar_fuentes()  # no debe levantar

        assert len(llamadas) == 2, "debe intentar las dos fuentes"


class TestPrecargaNoBloqueaElArranque:
    def test_el_lifespan_usa_create_task(self):
        """La precarga no puede ser un await: bloquearia el arranque."""
        fuente = (RAIZ / "app" / "main.py").read_text(encoding="utf-8")
        assert "asyncio.create_task(" in fuente, (
            "la precarga debe lanzarse con create_task: un await bloquearia "
            "el arranque y el healthcheck de Render"
        )
        assert "precargar_fuentes" in fuente

    def test_el_lifespan_cancela_la_precarga(self):
        fuente = (RAIZ / "app" / "main.py").read_text(encoding="utf-8")
        assert "tarea_preload.cancel()" in fuente, (
            "la tarea de precarga debe cancelarse al cerrar el servicio"
        )

    def test_la_precarga_usa_el_refresh_en_background(self):
        """precargar_fuentes debe apoyarse en el refresh en background."""
        arbol = ast.parse((RAIZ / "app" / "services" / "s1_service.py").read_text(encoding="utf-8"))
        metodos = {}
        for nodo in ast.walk(arbol):
            if isinstance(nodo, ast.FunctionDef):
                metodos[nodo.name] = ast.unparse(nodo)
        cuerpo = metodos.get("precargar_fuentes", "")
        assert "_refrescar_si_es_necesario" in cuerpo, (
            "la precarga debe pasar por _refrescar_si_es_necesario: es la via "
            "que respeta el horario laboral y el circuit breaker"
        )


class TestRefreshEnBackground:
    def test_el_flag_se_limpia(self, _sin_cache, monkeypatch):
        monkeypatch.setattr(
            servicio_stock, "_descargar_xls", lambda url: "/tmp/no-existe.xls"
        )
        monkeypatch.setattr(
            "app.services.s1_service.parsear_stock_desde_xls", lambda ruta: DATOS_MIN
        )
        servicio_stock.precargar_fuentes()
        for _ in range(60):
            if not any(
                servicio_stock._tokens.tiene_token(f)
                for f in ("general", "sucursales")
            ):
                break
            time.sleep(0.1)
        assert not any(
            servicio_stock._tokens.tiene_token(f) for f in ("general", "sucursales")
        ), (
            "los tokens quedaron prendidos: los refreshes siguientes no se "
            "dispararian"
        )

    def test_no_se_duplica_la_descarga(self, _sin_cache, monkeypatch):
        """Varias precargas no pueden lanzar descargas repetidas."""
        llamadas = []
        bloqueo = threading.Event()

        def descarga(url):
            llamadas.append(url)
            bloqueo.wait(timeout=5)
            return "/tmp/no-existe.xls"

        monkeypatch.setattr(servicio_stock, "_descargar_xls", descarga)
        monkeypatch.setattr(
            "app.services.s1_service.parsear_stock_desde_xls", lambda ruta: DATOS_MIN
        )

        servicio_stock.precargar_fuentes()
        servicio_stock.precargar_fuentes()

        assert len(llamadas) <= 2, f"se dispararon {len(llamadas)} descargas"
        bloqueo.set()
