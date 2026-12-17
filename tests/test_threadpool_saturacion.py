"""Tests de saturacion de threadpool y health bajo carga (spec v8).

Offline y deterministas: mockea I/O de red y restaura estado global.
"""
from __future__ import annotations

import inspect
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.routers.health import health_check
from app.routers.resumen import obtener_resumen
from app.routers.stock import (
    listar_almacenes,
    listar_categorias,
    listar_lineas,
    listar_skus_compactos,
    listar_stock,
    obtener_sku,
)
from app.services.s1_service import servicio_stock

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


def _vaciar_estado():
    servicio_stock._items_general = []
    servicio_stock._enriched_general = []
    servicio_stock._datos_general = {}
    servicio_stock._fecha_general = None
    servicio_stock._cb_abierto_general = None
    servicio_stock._cb_fallos_general = 0
    servicio_stock._tokens._tokens.clear()


class TestThreadpoolSaturacion:
    def test_endpoints_lectura_son_coroutine(self):
        """Endpoints de lectura son async (no bloquean el event loop)."""
        assert inspect.iscoroutinefunction(listar_stock)
        assert inspect.iscoroutinefunction(listar_skus_compactos)
        assert inspect.iscoroutinefunction(obtener_sku)
        assert inspect.iscoroutinefunction(listar_almacenes)
        assert inspect.iscoroutinefunction(listar_lineas)
        assert inspect.iscoroutinefunction(listar_categorias)
        assert inspect.iscoroutinefunction(obtener_resumen)
        assert inspect.iscoroutinefunction(health_check)

    def test_health_responde_rapido_bajo_carga(self, monkeypatch, tmp_path):
        """Con descargas lentas, /api/v1/health responde 200 en < 1s."""
        # Redirigir cache fuera de data/ para no contaminar el repo.
        monkeypatch.setattr(settings, "cache_ruta", str(tmp_path / "cache_general.pkl"))
        monkeypatch.setattr(settings, "cache_ruta2", str(tmp_path / "cache_sucursales.pkl"))
        _vaciar_estado()
        monkeypatch.setattr(
            "app.config.Settings.presupuesto_segundos", lambda self: 1.0
        )
        monkeypatch.setattr(
            servicio_stock,
            "_descargar_xls",
            lambda url: (time.sleep(0.3) or "/tmp/no-existe.xls"),
        )
        monkeypatch.setattr(
            "app.services.s1_service.parsear_stock_desde_xls", lambda ruta: DATOS_MIN
        )

        def salud():
            return TestClient(app).get("/api/v1/health")

        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=8) as executor:
            # Carga paralela en /stock (descarga lenta) + salud en paralelo.
            futuros_stock = [
                executor.submit(lambda: TestClient(app).get("/api/v1/stock?limit=1"))
                for _ in range(6)
            ]
            futuros_salud = [executor.submit(salud) for _ in range(3)]
            for f in as_completed(futuros_salud, timeout=15):
                r = f.result()
                assert r.status_code == 200
            for f in as_completed(futuros_stock, timeout=15):
                f.result()  # propaga excepciones si las hay
        dt = time.perf_counter() - t0
        assert dt < 1.0, f"carga+tardanza {dt:.2f}s: demasiado lento"

        # Esperar a que terminen los hilos de descarga en background y liberar tokens.
        t_limite = time.perf_counter() + 5.0
        while servicio_stock._tokens.tiene_token("general"):
            if time.perf_counter() > t_limite:
                break
            time.sleep(0.05)
        servicio_stock._tokens._tokens.clear()
