"""Tests de la maquina de estados P1-P5 de _leer_async (spec v8).

Todos offline: se mockea I/O de red y se restaura el estado global del
singleton con try/finally (sin skip/xfail/assert true).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.core.excepciones import DatosNoDisponiblesError
from app.main import app
from app.services.s1_service import servicio_stock

client = TestClient(app)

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
    servicio_stock._items_sucursales = []
    servicio_stock._enriched_sucursales = []
    servicio_stock._datos_sucursales = {}
    servicio_stock._fecha_sucursales = None
    servicio_stock._cb_abierto_general = None
    servicio_stock._cb_fallos_general = 0
    servicio_stock._cb_abierto_sucursales = None
    servicio_stock._cb_fallos_sucursales = 0
    servicio_stock._tokens._tokens.clear()


def _llenar_estado():
    from app.models.schemas import AlmacenStock, ItemStockEnriched

    item = ItemStockEnriched(
        sku="T100",
        descripcion="PRODUCTO T100",
        um="UND",
        linea="01 - X",
        linea_id="01",
        grupo="G",
        tipo="T",
        familia="F",
        categoria="VINIFAN",
        categoria_venta="VINIFAN",
        almacenes=[AlmacenStock(almacen="VES", stock=1, predespacho=0, disponible=1)],
    )
    servicio_stock._items_general = [item]
    servicio_stock._enriched_general = [item]
    servicio_stock._datos_general = DATOS_MIN
    servicio_stock._fecha_general = datetime.now(timezone.utc)


@pytest.fixture
def _sin_estado(monkeypatch, tmp_path):
    # Redirigir cache fuera de data/ para no contaminar el repo.
    monkeypatch.setattr(settings, "cache_ruta", str(tmp_path / "cache_general.pkl"))
    monkeypatch.setattr(settings, "cache_ruta2", str(tmp_path / "cache_sucursales.pkl"))
    _vaciar_estado()
    yield
    _vaciar_estado()


class TestMatrizRefresco:
    def test_p1_p2_hay_datos_200(self, _sin_estado, monkeypatch):
        """Con datos (vigentes o vencidos) siempre 200, nunca 503."""
        _llenar_estado()
        # Vigente
        respuesta = client.get("/api/v1/stock?limit=1")
        assert respuesta.status_code == 200
        # Vencido: fecha antigua, horario valido -> P2 200 + cache_expirado.
        servicio_stock._fecha_general = datetime.now(timezone.utc) - timedelta(
            seconds=settings.cache_ttl_segundos + 1
        )
        monkeypatch.setattr(servicio_stock, "_es_momento_valido", lambda: True)
        # Bloquear la descarga del background para que no publique fecha nueva
        # antes de leer la respuesta (evitar carrera en P2).
        bloqueo = threading.Event()

        def descarga_bloqueada(url):
            bloqueo.wait(timeout=5)
            return "/tmp/no-existe.xls"

        monkeypatch.setattr(servicio_stock, "_descargar_xls", descarga_bloqueada)
        monkeypatch.setattr(
            "app.services.s1_service.parsear_stock_desde_xls", lambda ruta: DATOS_MIN
        )
        respuesta = client.get("/api/v1/stock?limit=1")
        assert respuesta.status_code == 200
        assert respuesta.json()["metadata"]["cache_expirado"] is True
        bloqueo.set()
        # Esperar a que el background termine (liberar token) para no contaminar.
        t_limite = time.perf_counter() + 5.0
        while servicio_stock._tokens.tiene_token("general"):
            if time.perf_counter() > t_limite:
                break
            time.sleep(0.05)

    def test_p3_cb_abierto_503_sin_descarga(self, _sin_estado, monkeypatch):
        """Sin datos + CB abierto -> 503 sin_datos y 0 descargas."""
        _vaciar_estado()
        servicio_stock._cb_abierto_general = datetime.now(timezone.utc) + timedelta(
            hours=1
        )
        llamadas = []
        monkeypatch.setattr(
            servicio_stock,
            "_descargar_xls",
            lambda url: (llamadas.append(url) or "/tmp/x.xls"),
        )
        respuesta = client.get("/api/v1/stock?limit=1")
        assert respuesta.status_code == 503
        assert respuesta.json()["codigo"] == "sin_datos"
        assert llamadas == []

    def test_p3_fuera_horario_503_sin_descarga(self, _sin_estado, monkeypatch):
        """Sin datos + fuera de horario -> 503 sin_datos y 0 descargas."""
        _vaciar_estado()
        llamadas = []
        monkeypatch.setattr(
            servicio_stock,
            "_descargar_xls",
            lambda url: (llamadas.append(url) or "/tmp/x.xls"),
        )
        monkeypatch.setattr(servicio_stock, "_es_momento_valido", lambda: False)
        respuesta = client.get("/api/v1/stock?limit=1")
        assert respuesta.status_code == 503
        assert respuesta.json()["codigo"] == "sin_datos"
        assert llamadas == []

    def test_p4_token_tomado_no_descarga_propia(self, _sin_estado, monkeypatch):
        """Sin datos + token tomado -> 503 y 0 descargas propias (espera acotada)."""
        _vaciar_estado()
        monkeypatch.setattr(
            "app.config.Settings.presupuesto_segundos", lambda self: 0.3
        )
        llamadas = []
        monkeypatch.setattr(
            servicio_stock,
            "_descargar_xls",
            lambda url: (llamadas.append(url) or "/tmp/x.xls"),
        )
        servicio_stock._tokens.adquirir("general", "otro-owner")
        try:
            respuesta = client.get("/api/v1/stock?limit=1")
            assert respuesta.status_code == 503
        finally:
            servicio_stock._tokens._tokens.clear()
        assert respuesta.json()["codigo"] in ("espera_agotada", "datos_no_disponible")

    def test_nunca_200_con_items_vacios(self, _sin_estado, monkeypatch):
        """Sin datos nunca 200 (NH-1)."""
        _vaciar_estado()
        monkeypatch.setattr(servicio_stock, "_es_momento_valido", lambda: True)
        monkeypatch.setattr(
            servicio_stock,
            "_descargar_xls",
            lambda url: (_ for _ in ()).throw(
                DatosNoDisponiblesError(
                    codigo="descarga_lenta", fuente="general", razon="no hay red"
                )
            ),
        )
        respuesta = client.get("/api/v1/stock?limit=1")
        assert respuesta.status_code != 200

    def test_publicacion_snapshot_vacio_rechazado(self, _sin_estado, monkeypatch):
        """NH-1: _actualizar_desde_origen con parseo {} rechaza y conserva cache previa."""
        _vaciar_estado()
        # Cache previa valida
        _llenar_estado()
        items_prev = len(servicio_stock._items_general)
        enriched_prev = len(servicio_stock._enriched_general)
        # Forzar re-parseo: fecha None para que entre al camino de descarga.
        servicio_stock._fecha_general = None

        monkeypatch.setattr(
            servicio_stock, "_descargar_xls", lambda url: "/tmp/no-existe.xls"
        )
        monkeypatch.setattr(
            "app.services.s1_service.parsear_stock_desde_xls", lambda ruta: {}
        )

        with pytest.raises(DatosNoDisponiblesError) as exc:
            servicio_stock._actualizar_desde_origen("general")
        assert exc.value.codigo == "parseo_fallido"
        # No se publico snapshot vacio: items conservados (no vaciados).
        assert len(servicio_stock._items_general) == items_prev
        assert len(servicio_stock._enriched_general) == enriched_prev
