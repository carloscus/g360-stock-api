"""Tests del TTL por fuente.

La fuente general la consume /stock, que es el endpoint de trafico. La de
sucursales solo alimenta /almacenes y /resumen, de baja frecuencia. Con un
TTL igual para las dos, el ERP recibia 192 descargas al dia (96 de cada una)
para datos que casi nadie consulta.

Medido en produccion (Render): cada descarga del ERP tarda ~8,3s desde
Render, y el request que la dispara paga esa espera entera.
"""
from __future__ import annotations

from app.config import settings
from app.services.s1_service import ServicioStock


class TestTtlPorFuente:
    def test_general_y_sucursales_tienen_ttl_distinto(self):
        assert settings.cache_ttl_segundos != settings.cache_ttl_sucursales_segundos, (
            "las dos fuentes necesitan TTL distintos: la general es trafico, "
            "la de sucursales no"
        )

    def test_la_general_es_mas_corta(self):
        """La fuente de trafico debe refrescar mas seguido que la de baja frecuencia."""
        assert settings.cache_ttl_segundos < settings.cache_ttl_sucursales_segundos

    def test_ttl_de_devuelve_el_correcto(self):
        assert ServicioStock._ttl_de("general") == settings.cache_ttl_segundos
        assert (
            ServicioStock._ttl_de("sucursales")
            == settings.cache_ttl_sucursales_segundos
        )

    def test_ttl_de_para_todas_usa_el_de_general(self):
        """'todas' combina ambas: el TTL efectivo es el de la que manda."""
        assert ServicioStock._ttl_de("todas") == settings.cache_ttl_segundos

    def test_el_ttl_de_general_es_al_menos_una_hora(self):
        """Debe ser un valor de negocio, no un default accidental de 0 o 60."""
        assert settings.cache_ttl_segundos >= 3600

    def test_el_ttl_de_sucursales_cubre_un_dia(self):
        assert settings.cache_ttl_sucursales_segundos >= 86400


class TestRefreshPorFuente:
    def test_el_refresh_usa_el_ttl_de_cada_fuente(self, monkeypatch):
        """Verifica que _refrescar_si_es_necesario consulta el TTL de SU fuente."""
        from datetime import datetime, timedelta, timezone

        from app.services.s1_service import servicio_stock

        consultados = []

        def ttl_de(fuente):
            consultados.append(fuente)
            return 86400  # TTL largo: no debe descargar

        monkeypatch.setattr(servicio_stock, "_ttl_de", ttl_de)

        servicio_stock._fecha_general = datetime.now(timezone.utc) - timedelta(seconds=3600)
        servicio_stock._fecha_sucursales = datetime.now(timezone.utc) - timedelta(seconds=3600)

        # No debe descargar (TTL de 24h y el cache tiene 1h)
        servicio_stock._refrescar_si_es_necesario("general")
        servicio_stock._refrescar_si_es_necesario("sucursales")

        assert "general" in consultados
        assert "sucursales" in consultados

    def test_la_metadata_informa_el_ttl_de_la_fuente(self, monkeypatch):
        """cache_expiro_en debe ser el TTL de la fuente consultada."""
        import json
        import tempfile
        from pathlib import Path

        from app.services.s1_service import servicio_stock

        # Catalog fixture minimo para que la respuesta se construya
        cat = Path(tempfile.gettempdir()) / "cat_ttl_test.json"
        cat.write_text(
            json.dumps({"metadata": {}, "productos": []}), encoding="utf-8"
        )
        from app.services.catalog_service import catalog_service

        catalog_service.cargar_desde_json(json.loads(cat.read_text(encoding="utf-8")))

        r = servicio_stock.obtener_stock(fuente="sucursales", limit=1)
        assert r.metadata.cache_expiro_en == settings.cache_ttl_sucursales_segundos

        r2 = servicio_stock.obtener_stock(fuente="general", limit=1)
        assert r2.metadata.cache_expiro_en == settings.cache_ttl_segundos
