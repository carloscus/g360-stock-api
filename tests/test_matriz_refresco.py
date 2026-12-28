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
        assert respuesta.json()["codigo"] == "espera_agotada"

    def test_nunca_200_con_items_vacios(self, _sin_estado, monkeypatch):
        """Sin datos nunca 200 (NH-1)."""
        _vaciar_estado()
        monkeypatch.setattr(servicio_stock, "_es_momento_valido", lambda: True)
        monkeypatch.setattr(
            servicio_stock,
            "_descargar_xls",
            lambda url: (_ for _ in ()).throw(
                DatosNoDisponiblesError(
                    codigo="descarga_fallida", fuente="general", razon="no hay red"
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

        token = servicio_stock._tokens.intentar_adquirir("general", "test-owner")
        try:
            with pytest.raises(DatosNoDisponiblesError) as exc:
                servicio_stock._actualizar_desde_origen("general", token)
            assert exc.value.codigo == "parseo_fallido"
        finally:
            # _actualizar_desde_origen ya libera el token en su finally; este
            # release es por si acaso no coincidiera (no hace daño si ya se libero).
            servicio_stock._tokens.release("general", token)
        # No se publico snapshot vacio: items conservados (no vaciados).
        assert len(servicio_stock._items_general) == items_prev
        assert len(servicio_stock._enriched_general) == enriched_prev

    def test_503_cuerpo_claves_exactas(self, _sin_estado, monkeypatch):
        """M9: el cuerpo 503 tiene exactamente codigo, detail, razon, fuente
        y metadata.cache_expirado solo cuando es True."""
        _vaciar_estado()
        # Fuera de horario: sin datos, 503 sin_datos, sin metadata.
        monkeypatch.setattr(servicio_stock, "_es_momento_valido", lambda: False)
        respuesta = client.get("/api/v1/stock?limit=1")
        assert respuesta.status_code == 503
        cuerpo = respuesta.json()
        assert set(cuerpo.keys()) == {"codigo", "detail", "razon", "fuente"}
        assert "metadata" not in cuerpo

    def test_503_cuerpo_cache_expirado_solo_si_true(self, _sin_estado, monkeypatch):
        """M9: metadata.cache_expirado solo aparece cuando es True (no en 503 sin cache)."""
        _vaciar_estado()
        servicio_stock._cb_abierto_general = datetime.now(timezone.utc) + timedelta(
            hours=1
        )
        respuesta = client.get("/api/v1/stock?limit=1")
        assert respuesta.status_code == 503
        cuerpo = respuesta.json()
        assert set(cuerpo.keys()) == {"codigo", "detail", "razon", "fuente"}
        assert "metadata" not in cuerpo

    def test_200_stock_forma_exacta(self, _sin_estado):
        """M10: respuesta 200 de /stock tiene claves top-level exactas y metadata completa."""
        _llenar_estado()
        respuesta = client.get("/api/v1/stock?limit=1")
        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert set(cuerpo.keys()) == {"metadata", "items"}
        md = cuerpo["metadata"]
        assert set(md.keys()) == {
            "fuente",
            "fecha_descarga",
            "total_skus",
            "total_almacenes",
            "cache_expirado",
            "cache_expiro_en",
            "offset",
            "limit",
            "enriquecido",
        }

    def test_200_resumen_forma_exacta(self, _sin_estado):
        """M10: respuesta 200 de /resumen tiene claves top-level exactas."""
        _llenar_estado()
        respuesta = client.get("/api/v1/resumen")
        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert set(cuerpo.keys()) == {
            "total_skus",
            "total_almacenes",
            "skus_con_stock",
            "skus_sin_stock",
            "skus_con_predespacho",
            "almacenes",
        }

    def test_dos_requests_concurrentes_una_solo_descarga(self, _sin_estado, monkeypatch):
        """M2: con 2+ requests concurrentes sin datos, exactamente 1 descarga real al ERP.

        El perdedor (token None) hace polling y, al ver datos del ganador, sale
        con `continue` sin descargar (nunca cae al bloque GANADOR).
        """
        _vaciar_estado()
        llamadas = []

        def descarga_lenta(url):
            llamadas.append(url)
            time.sleep(0.5)  # mantiene el token para forzar polling del perdedor
            return "/tmp/stub.xls"

        monkeypatch.setattr(servicio_stock, "_descargar_xls", descarga_lenta)
        monkeypatch.setattr(
            "app.services.s1_service.parsear_stock_desde_xls", lambda ruta: DATOS_MIN
        )

        resultados = []
        barrera = threading.Barrier(2, timeout=5)

        def hacer_request():
            barrera.wait()
            resultados.append(client.get("/api/v1/stock?limit=1"))

        t1 = threading.Thread(target=hacer_request)
        t2 = threading.Thread(target=hacer_request)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        assert len(llamadas) == 1, f"se hicieron {len(llamadas)} descargas, se esperaba 1"
        codigos = [r.status_code for r in resultados]
        assert 200 in codigos, "algun request debio servir 200 con los datos del ganador"

    def test_m6_todas_vigencia_honesta_cache_expirado(self, _sin_estado, monkeypatch):
        """M6: vigencia honesta para 'todas': general fresca + sucursales vencida
        (fuera de TTL 24h) -> 200 con metadata.cache_expirado=true. No se declara
        fresco solo porque una fuente lo este. Con ambas frescas -> false."""
        _vaciar_estado()
        _llenar_estado()  # general fresca (fecha = ahora)

        # Sucursales vencida (25h > TTL 24h).
        from app.models.schemas import AlmacenStock, ItemStockEnriched
        item_s = ItemStockEnriched(
            sku="T200", descripcion="PRODUCTO T200", um="UND", linea="01 - X",
            linea_id="01", grupo="G", tipo="T", familia="F",
            categoria="VINIFAN", categoria_venta="VINIFAN",
            almacenes=[AlmacenStock(almacen="S1", stock=1, predespacho=0, disponible=1)],
        )
        servicio_stock._items_sucursales = [item_s]
        servicio_stock._enriched_sucursales = [item_s]
        servicio_stock._datos_sucursales = {"S1": {"T200": {
            "descripcion": "PRODUCTO T200", "um": "UND", "linea": "01 - X",
            "grupo": "G", "tipo": "T", "familia": "F", "stock": 1, "predespacho": 0,
        }}}
        servicio_stock._fecha_sucursales = datetime.now(timezone.utc) - timedelta(hours=25)
        servicio_stock._rebuild_todas()
        # Evitar refresh en background (conftest fija horario valido).
        monkeypatch.setattr(servicio_stock, "_es_momento_valido", lambda: False)

        respuesta = client.get("/api/v1/stock?fuente=todas&limit=1")
        assert respuesta.status_code == 200
        assert respuesta.json()["metadata"]["cache_expirado"] is True

        # Ambas frescas -> cache_expirado False.
        servicio_stock._fecha_sucursales = datetime.now(timezone.utc)
        respuesta = client.get("/api/v1/stock?fuente=todas&limit=1")
        assert respuesta.status_code == 200
        assert respuesta.json()["metadata"]["cache_expirado"] is False

    def test_503_codigo_desconocido_mapeado_a_datos_no_disponible(self, _sin_estado):
        """F4: un codigo 503 inventado se mapea a datos_no_disponible (no se filtra al cliente)."""
        from app.core.estado import cuerpo_error_503

        cuerpo = cuerpo_error_503(
            codigo="codigo_inexistente",
            detalle="algo",
            razon="prueba",
            fuente="general",
        )
        assert cuerpo["codigo"] == "datos_no_disponible"

        # Los codigos validos pasan sin cambios.
        cuerpo_valido = cuerpo_error_503(
            codigo="espera_agotada",
            detalle="algo",
            razon="prueba",
            fuente="general",
        )
        assert cuerpo_valido["codigo"] == "espera_agotada"

    def test_f1_wait_for_timeout_hilo_publica_y_libera_token(
        self, _sin_estado, monkeypatch
    ):
        """F1(a): wait_for TimeoutError -> 503 espera_agotada; el hilo zombie
        publica al terminar y libera el token (no queda colgado)."""
        _vaciar_estado()
        monkeypatch.setattr(
            "app.config.Settings.presupuesto_segundos", lambda self: 0.2
        )
        monkeypatch.setattr(servicio_stock, "_es_momento_valido", lambda: True)

        def descarga_lenta(url):
            time.sleep(0.6)  # mas largo que el presupuesto (0.2s)
            return "/tmp/stub.xls"

        monkeypatch.setattr(servicio_stock, "_descargar_xls", descarga_lenta)
        monkeypatch.setattr(
            "app.services.s1_service.parsear_stock_desde_xls", lambda ruta: DATOS_MIN
        )

        respuesta = client.get("/api/v1/stock?limit=1")
        assert respuesta.status_code == 503
        assert respuesta.json()["codigo"] == "espera_agotada"

        # El hilo sigue vivo: espero a que termine y libere el token.
        t_limite = time.perf_counter() + 10.0
        while servicio_stock._tokens.tiene_token("general"):
            if time.perf_counter() > t_limite:
                break
            time.sleep(0.05)
        assert not servicio_stock._tokens.tiene_token("general"), "token colgado"
        assert servicio_stock._items_general, "el hilo zombie no publico los datos"

    def test_f1_double_check_early_return_libera_token(self, _sin_estado):
        """F1(b): el return temprano de la doble verificacion libera el token
        (no queda colgado hasta el umbral de huerfano de 600s)."""
        _vaciar_estado()
        _llenar_estado()  # datos frescos: double-check retorna temprano
        token = servicio_stock._tokens.intentar_adquirir("general", "dueno")
        servicio_stock._actualizar_desde_origen("general", token)
        assert not servicio_stock._tokens.tiene_token("general"), "token colgado"

    def test_f3_desfasaje_erp_sin_descarga_previa_no_duerme(self, monkeypatch):
        """F3: sin descarga previa, _esperar_desfasaje_erp no duerme."""
        slept = []
        monkeypatch.setattr(time, "sleep", lambda d: slept.append(d))
        servicio_stock._ultima_descarga_erp = None
        servicio_stock._esperar_desfasaje_erp()
        assert slept == [], "sin descarga previa no debe dormir"

    def test_f3_desfasaje_erp_respeta_02s(self, monkeypatch):
        """F3: dos descargas consecutivas quedan separadas >= 0.2s."""
        slept = []
        monkeypatch.setattr(time, "sleep", lambda d: slept.append(d))
        ahora = 1000.0
        monkeypatch.setattr(time, "monotonic", lambda: ahora)
        servicio_stock._registrar_descarga_erp()  # t=1000.0
        ahora = 1000.1
        monkeypatch.setattr(time, "monotonic", lambda: ahora)
        servicio_stock._esperar_desfasaje_erp()  # debe dormir 0.1 (0.2-0.1)
        assert abs(slept[0] - 0.1) < 1e-9, f"se durmio {slept}, esperado ~0.1"

    def test_turno_no_adquirido_503_sin_descarga_ni_cb(
        self, _sin_estado, monkeypatch
    ):
        """Sin datos + turnstile del ERP no adquiere dentro del presupuesto:
        503 turno_no_adquirido, 0 descargas, y no cuenta como fallo del CB."""
        _vaciar_estado()
        monkeypatch.setattr(servicio_stock, "_es_momento_valido", lambda: True)

        class _TurnstileQueNoAdquiere:
            def acquire(self, timeout=-1):
                return False

            def release(self):
                pass

        monkeypatch.setattr(
            servicio_stock, "_turnstile_erp", _TurnstileQueNoAdquiere()
        )
        llamadas = []
        monkeypatch.setattr(
            servicio_stock,
            "_descargar_xls",
            lambda url: (llamadas.append(url) or "/tmp/x.xls"),
        )
        cb_antes = servicio_stock._cb_fallos_general
        respuesta = client.get("/api/v1/stock?limit=1")
        assert respuesta.status_code == 503
        assert respuesta.json()["codigo"] == "turno_no_adquirido"
        assert llamadas == []
        assert servicio_stock._cb_fallos_general == cb_antes
