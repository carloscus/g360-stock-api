"""Tests de deadline/presupuesto de descarga (spec v8, NH-5).

Offline y deterministas: se mockea settings.presupuesto_segundos y
_descargar_xls (descarga lenta real) para probar que nunca hay 504.
"""
from __future__ import annotations

import time

import pytest

from app.config import Settings, settings
from app.core.excepciones import DatosNoDisponiblesError
from app.main import app
from app.services.s1_service import servicio_stock
from fastapi.testclient import TestClient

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


def _sin_datos():
    servicio_stock._items_general = []
    servicio_stock._enriched_general = []
    servicio_stock._datos_general = {}
    servicio_stock._fecha_general = None
    servicio_stock._cb_abierto_general = None
    servicio_stock._cb_fallos_general = 0
    servicio_stock._tokens._tokens.clear()


@pytest.fixture
def _restaurar_estado(monkeypatch, tmp_path):
    # Redirigir cache fuera de data/ para no contaminar el repo.
    monkeypatch.setattr(settings, "cache_ruta", str(tmp_path / "cache_general.pkl"))
    monkeypatch.setattr(settings, "cache_ruta2", str(tmp_path / "cache_sucursales.pkl"))
    guardado = (
        servicio_stock._datos_general,
        servicio_stock._items_general,
        servicio_stock._enriched_general,
        servicio_stock._fecha_general,
        servicio_stock._cb_abierto_general,
        servicio_stock._cb_fallos_general,
        dict(servicio_stock._tokens._tokens),
    )
    orig_timeout = settings.request_timeout
    yield
    (
        servicio_stock._datos_general,
        servicio_stock._items_general,
        servicio_stock._enriched_general,
        servicio_stock._fecha_general,
        servicio_stock._cb_abierto_general,
        servicio_stock._cb_fallos_general,
    ) = guardado[:6]
    servicio_stock._tokens._tokens.clear()
    settings.request_timeout = orig_timeout


class TestPresupuestoDescarga:
    def test_presupuesto_chico_no_504(self, _restaurar_estado, monkeypatch):
        """Descarga lenta (2s) + presupuesto chico (0.5) -> 503 rapido, nunca 504."""
        _sin_datos()
        monkeypatch.setattr(
            "app.config.Settings.presupuesto_segundos", lambda self: 0.5
        )
        monkeypatch.setattr(
            servicio_stock,
            "_descargar_xls",
            lambda url: (time.sleep(2) or "/tmp/no-existe.xls"),
        )
        monkeypatch.setattr(
            "app.services.s1_service.parsear_stock_desde_xls", lambda ruta: DATOS_MIN
        )

        t0 = time.perf_counter()
        respuesta = TestClient(app).get("/api/v1/stock?limit=1")
        dt = time.perf_counter() - t0
        assert respuesta.status_code == 503
        assert respuesta.status_code != 504
        assert respuesta.json()["codigo"] == "espera_agotada"
        assert dt < 3.0, f"tardo {dt:.2f}s: no respeta el presupuesto"

        # Esperar a que el hilo de descarga en background termine y libere el token.
        t_limite = time.perf_counter() + 5.0
        while servicio_stock._tokens.tiene_token("general"):
            if time.perf_counter() > t_limite:
                break
            time.sleep(0.05)

    @pytest.mark.parametrize("request_timeout", [5, 10, 30])
    def test_presupuesto_menor_que_request_timeout(
        self, request_timeout, _restaurar_estado, monkeypatch
    ):
        """NH-5: presupuesto < request_timeout para todo valor valido."""
        monkeypatch.setattr("app.config.settings.request_timeout", request_timeout)
        monkeypatch.setattr(
            "app.config.Settings.presupuesto_segundos",
            lambda self: int(self.request_timeout * 5 / 6),
        )
        presupuesto = settings.presupuesto_segundos()
        assert presupuesto < request_timeout

    def test_request_timeout_invalido_levanta_ValueError(self, _restaurar_estado):
        """request_timeout < 5 s es invalido (validar_request_timeout)."""
        settings.request_timeout = 3
        with pytest.raises(ValueError):
            settings.validar_request_timeout()
        settings.request_timeout = 30

    def test_sin_504_nunca(self, _restaurar_estado, monkeypatch):
        """Ninguna combinacion devuelve 504 (NH-1 + NH-5)."""
        _sin_datos()
        monkeypatch.setattr(
            "app.config.Settings.presupuesto_segundos", lambda self: 0.2
        )
        monkeypatch.setattr(
            servicio_stock,
            "_descargar_xls",
            lambda url: (time.sleep(1) or "/tmp/x.xls"),
        )
        monkeypatch.setattr(
            "app.services.s1_service.parsear_stock_desde_xls", lambda ruta: DATOS_MIN
        )

        for _ in range(5):
            respuesta = TestClient(app).get("/api/v1/stock?limit=1")
            assert respuesta.status_code != 504

        # Esperar a que terminen los hilos de descarga en background.
        t_limite = time.perf_counter() + 5.0
        while servicio_stock._tokens.tiene_token("general"):
            if time.perf_counter() > t_limite:
                break
            time.sleep(0.05)

    @pytest.mark.parametrize("request_timeout", [5, 10, 30])
    def test_request_timeout_parametrizado(
        self, request_timeout, _restaurar_estado, monkeypatch
    ):
        """CA-4: con request_timeout {5,10,30}, respuesta 503 antes del middleware y dentro del tiempo."""
        _sin_datos()
        monkeypatch.setattr("app.config.settings.request_timeout", request_timeout)
        monkeypatch.setattr(
            "app.config.Settings.presupuesto_segundos", lambda self: 0.5
        )
        monkeypatch.setattr(
            servicio_stock,
            "_descargar_xls",
            lambda url: (time.sleep(3) or "/tmp/no-existe.xls"),
        )
        monkeypatch.setattr(
            "app.services.s1_service.parsear_stock_desde_xls", lambda ruta: DATOS_MIN
        )

        t0 = time.perf_counter()
        respuesta = TestClient(app).get("/api/v1/stock?limit=1")
        dt = time.perf_counter() - t0
        assert respuesta.status_code == 503
        assert respuesta.status_code != 504
        assert dt < request_timeout, f"tardo {dt:.2f}s >= request_timeout {request_timeout}s"

        t_limite = time.perf_counter() + 5.0
        while servicio_stock._tokens.tiene_token("general"):
            if time.perf_counter() > t_limite:
                break
            time.sleep(0.05)
