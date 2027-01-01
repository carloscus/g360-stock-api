"""Tests del refresco periodico del catalogo (R-1).

Verifica que:
  * `refrescar_catalogo_background` llama a `_refrescar_si_es_stale`.
  * `buscar()` es solo memoria (nunca toca red).
  * `app/main.py` contiene el bucle periodico (`create_task` + `_bucle_refresco_catalogo` + `tarea_catalogo.cancel`).
"""
from __future__ import annotations

import app.main as main_mod
from app.services.catalog_service import catalog_service


def test_refrescar_catalogo_background_incrementa_contador(monkeypatch):
    llamadas = []

    def _falso_refrescar():
        llamadas.append(1)

    monkeypatch.setattr(catalog_service, "_refrescar_si_es_stale", _falso_refrescar)

    import asyncio

    asyncio.run(main_mod.refrescar_catalogo_background())

    assert llamadas == [1], "refrescar_catalogo_background debe llamar a _refrescar_si_es_stale"


def test_buscar_no_toca_red(monkeypatch):
    """buscar() es solo memoria: si se llama httpx.get debe fallar (y no se llama)."""
    llamadas = []

    def _explota(url, **kwargs):
        llamadas.append(url)
        raise AssertionError("httpx.get no debe ser invocado por buscar()")

    import httpx

    monkeypatch.setattr(httpx, "get", _explota)

    # Asegurar que el catalogo tenga algo para que buscar devuelva un valor (o None).
    catalog_service._catalog = {"X": {"sku": "X"}}
    resultado = catalog_service.buscar("X")
    assert resultado == {"sku": "X"}
    assert llamadas == [], "buscar() no debe tocar red"


def test_main_contiene_bucle_refresco():
    """app/main.py declara el bucle periodico y cancela la tarea en el finally."""
    fuente = main_mod.__file__
    with open(fuente, encoding="utf-8") as fh:
        contenido = fh.read()
    assert "create_task" in contenido
    assert "_bucle_refresco_catalogo" in contenido
    assert "tarea_catalogo.cancel()" in contenido
