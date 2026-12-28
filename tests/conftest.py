"""Configuracion de pruebas para tests/.

Fixture autouse que:
  (a) fija _es_momento_valido en True (horario laboral) para todos los tests,
      salvo opt-out explícito del test de horario cerrado;
  (b) neutraliza el ERP para que el suite sea 100 % offline: stub de
      _descargar_xls y parsear_stock_desde_xls que no tocan red. Los tests
      que necesitan su propio mock de estos metodos lo pisan con monkeypatch
      (tiene prioridad sobre este fixture);
  (c) resetea los contadores del rate limiter (ventana por IP y global)
      antes de cada test, usando el metodo publico RateLimitMiddleware.reset.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.main import RateLimitMiddleware, app
from app.services.s1_service import ServicioStock, servicio_stock

# Datos minimos validos para que un stub de parseo no rompa el camino de
# descarga cuando algun test no lo monkeypatchea.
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


def _vaciar_estado_servicio():
    """Deja el servicio limpio (sin datos, sin CB, sin tokens) para aislar tests."""
    servicio_stock._items_general = []
    servicio_stock._enriched_general = []
    servicio_stock._datos_general = {}
    servicio_stock._fecha_general = None
    servicio_stock._cb_abierto_general = None
    servicio_stock._cb_fallos_general = 0
    servicio_stock._items_sucursales = []
    servicio_stock._enriched_sucursales = []
    servicio_stock._datos_sucursales = {}
    servicio_stock._fecha_sucursales = None
    servicio_stock._cb_abierto_sucursales = None
    servicio_stock._cb_fallos_sucursales = 0
    servicio_stock._tokens._tokens.clear()


def _reset_rate_limiter():
    node = app.middleware_stack
    while node is not None:
        if isinstance(node, RateLimitMiddleware):
            node.reset()
            break
        node = getattr(node, "app", None)


@pytest.fixture(autouse=True)
def _offline_horario_y_rate_limit(monkeypatch, tmp_path):
    # (a) horario laboral siempre (salvo opt-out del test de horario cerrado).
    monkeypatch.setattr(
        ServicioStock, "_es_momento_valido", staticmethod(lambda: True)
    )

    # (b) neutralizar ERP sin red. stubs que los tests pueden pisar.
    stub_path = str(tmp_path / "stub.xls")
    Path(stub_path).write_bytes(b"stub")
    monkeypatch.setattr(servicio_stock, "_descargar_xls", lambda url: stub_path)
    monkeypatch.setattr(
        "app.services.s1_service.parsear_stock_desde_xls", lambda ruta: DATOS_MIN
    )

    # (c) reset de contadores del rate limiter.
    _reset_rate_limiter()
    yield
    _reset_rate_limiter()
