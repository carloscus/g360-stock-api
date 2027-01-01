from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import shutil
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import httpx
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.config import settings
from app.core.estado import cuerpo_error_503
from app.core.excepciones import DatosNoDisponiblesError
from app.core.constants import (
    ENCABEZADOS_HTTP,
    ALMACEN_PRINCIPAL,
    ALMACENES_MKTD,
    obtener_nombre_almacen,
    obtener_nombre_um,
    asignar_categoria,
    categoria_venta,
)
from app.core.parsers import parsear_stock_desde_xls
from app.core.tokens import Token, TokensFuente
from app.models.schemas import (
    AlmacenStock,
    ItemStock,
    ItemStockCompact,
    ItemStockEnriched,
    MetadataStock,
    MetadataStockCompact,
    StockCompactResponse,
    StockEnrichedResponse,
    ResumenStock,
    HealthResponse,
)
from app.services.catalog_service import catalog_service

logger = logging.getLogger(__name__)

LIMA_TZ = timezone(timedelta(hours=-5))

_PLACEHOLDERS = frozenset({"", "TODOS"})

# Desfasaje entre descargas al ERP para evitar que el ERP rechace
# descargas simultaneas (sesion ASP.NET). Medido: 0,2 s entre descargas
# evita el HTTP 500 del ERP.
DESFASE_ERP_SEG = 0.2

# Regex consolidados para linea
_RE_2CHAR = re.compile(r"^([0-9A-Z]{2})$")
_RE_4DIGIT = re.compile(r"^01([0-9]{2})$")
_RE_4ALNUM = re.compile(r"^01([0-9A-Z]+)$")
_RE_4ALNUM_DASH = re.compile(r"^01([0-9A-Z]+)\s*-\s*(.+)$")
_RE_ANY_DASH = re.compile(r"^([0-9A-Z]{2,4})\s*-")


def _a_lima(dt: Optional[datetime]) -> Optional[datetime]:
    """Convierte un datetime UTC a zona Lima (-05:00) para display al usuario."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(LIMA_TZ)


def _normalizar_linea(linea: str) -> str:
    """Normaliza el formato de la linea para display.
    Maneja: '0101' -> '01', '0101 - PELOTAS' -> '01 - PELOTAS',
    '01AD - ACCESORIOS' -> 'AD - ACCESORIOS', '01 - PELOTAS' -> '01 - PELOTAS'
    """
    if not linea:
        return ""
    # '0101' -> '01'
    m = _RE_4DIGIT.match(linea)
    if m:
        return m.group(1)
    # '01AD' -> 'AD'
    m = _RE_4ALNUM.match(linea)
    if m:
        suffix = m.group(1)
        return suffix[:2] if suffix[0].isdigit() else suffix
    # '0101 - PELOTAS' or '01AD - ACCESORIOS'
    m = _RE_4ALNUM_DASH.match(linea)
    if m:
        suffix = m.group(1)
        rest = m.group(2).strip()
        return f"{suffix[:2]} - {rest}" if suffix[0].isdigit() else f"{suffix} - {rest}"
    # '01 - PELOTAS' or 'AD - ACCESORIOS'
    if _RE_ANY_DASH.match(linea):
        return linea
    return linea


def _extraer_linea_id(linea: str) -> Optional[str]:
    """Extrae el identificador corto de la linea a partir del codigo.
    Soporta: '0101' -> '01', '0101 - PELOTAS' -> '01',
    'AD - ACCESORIOS' -> 'AD', '78' -> '78', 'MA' -> 'MA'
    """
    if not linea:
        return None
    m = _RE_2CHAR.match(linea)
    if m:
        return m.group(1)
    m = _RE_4DIGIT.match(linea)
    if m:
        return m.group(1)
    m = _RE_4ALNUM.match(linea)
    if m:
        suffix = m.group(1)
        return suffix[:2] if suffix[0].isdigit() else suffix
    m = _RE_4ALNUM_DASH.match(linea)
    if m:
        suffix = m.group(1)
        return suffix[:2] if suffix[0].isdigit() else suffix
    m = _RE_ANY_DASH.match(linea)
    if m:
        return m.group(1)
    return None


# Nombres de linea que designan a MAS de una linea: el S1 los trae iguales
# para productos de lineas distintas, asi que el nombre por si solo no
# resuelve el codigo. Caso real: "ACCESORIOS" es la linea 79 (VINIFAN:
# tijeras, tajadores, borradores) y tambien la CD (pinceles Crayola); el
# GRUPO los desambigua y el catalogo ya publica el linea_codigo correcto.
# Un nombre ambiguo NUNCA debe resolver la linea por si solo.
LINEAS_NOMBRE_AMBIGUO = frozenset({"ACCESORIOS"})


def _nombre_linea(linea: str) -> str:
    """Nombre legible de la linea ('79 - ACCESORIOS' -> 'ACCESORIOS').

    Si viene solo el codigo ('79'), no hay nombre y retorna ''.
    """
    if not linea or " - " not in linea:
        return ""
    return linea.split(" - ", 1)[1].strip().upper()


def _linea_display(codigo: str, nombre: str) -> str:
    """'CB - ESCRITURA' con codigo y nombre, o solo el codigo si no hay nombre.

    Sin esto salia 'CB - CB' cuando el catalogo no trae linea_nombre.
    """
    codigo = (codigo or "").strip()
    nombre = (nombre or "").strip()
    if not codigo:
        return ""
    if not nombre or nombre.upper() == codigo.upper():
        return codigo
    return f"{codigo} - {nombre}"


def _categoria_de_item(sku: str, linea: str) -> str:
    """Categoria de un item del reporte de stock.

    La MARCA manda sobre la linea, misma regla que g360-master-data
    (categoria_de_producto): todo SKU C* es Crayola -> REPRESENTADAS.

    Importa que aplique TAMBIEN cuando el SKU todavia no esta en el
    catalogo (lo acaba de entrar al ERP y el catalogo aun no se
    regenero): si no, un Crayola nuevo reported en una linea generica
    (72/76/77/79) salia como VINIFAN y en una sub-marca nueva (CG) como
    OTROS, que es justo el ruido que la regla busca evitar.
    """
    if str(sku or "").strip().upper().startswith("C"):
        return "REPRESENTADAS"
    return asignar_categoria(linea)


def _tipo_almacen(codigo: str) -> str:
    if codigo in ALMACENES_MKTD or codigo.upper().startswith("S"):
        return "mktd"
    return "venta"


def _nombre_sin_codigo(valor) -> str:
    """'03 - BORRADOR' -> 'BORRADOR'.

    El reporte S1 trae grupo/tipo/familia con el codigo adelante y el catalogo
    los publica limpios: sin normalizar, /stock mostraba '01 - RESALTADOR' y
    /catalog 'RESALTADOR' para el mismo SKU.
    """
    txt = str(valor or "").strip()
    if not txt:
        return ""
    sin_codigo = re.sub(r"^[0-9A-Z]{2,4}\s*-\s*", "", txt).strip()
    return sin_codigo or txt


def _extraer_id_display(valor) -> Optional[str]:
    """'02 - FUTBOL' -> '02', 'FUTBOL' -> None, '' -> None."""
    if not valor:
        return None
    m = re.match(r"^([0-9A-Z]{2,4})\s*-\s*", str(valor).strip())
    return m.group(1).upper() if m else None


def _flags_desde_catalogo(cat: Optional[dict]) -> dict:
    """Flags de negocio del item, tomados de la entrada del catalogo.

    Los publica g360-master-data (v3.6.0). Si el catalogo esta cargado pero es
    de una version vieja, los flags salen en su valor neutro (falso) y
    `categoria_venta` se deriva de la categoria: nunca se inventa un
    `cotizable=True` para un SKU sin precio.
    """
    cat = cat or {}
    cat_venta = str(cat.get("categoria_venta") or "").strip().upper()
    if not cat_venta:
        cat_venta = categoria_venta(cat.get("categoria", ""))
    descontinuado = bool(cat.get("descontinuado", False))
    return {
        "categoria_venta": cat_venta,
        "en_guia": bool(cat.get("en_guia", False)),
        "compromiso": bool(cat.get("compromiso", False)),
        "cotizable": bool(cat.get("cotizable", False)),
        "por_activar": bool(cat.get("por_activar", False)),
        "vigente": bool(cat.get("vigente", not descontinuado)),
        "origen": str(cat.get("origen", "") or ""),
        "derivado_de": str(cat.get("derivado_de", "") or ""),
    }


def _revision_de_item(
    *,
    sin_catalogo: bool,
    categoria_venta_: str,
    por_activar: bool,
    descontinuado: bool,
    compromiso: bool,
) -> str:
    """Badge de estado para el frontend (una sola palabra, orden de prioridad).

    El API no manda un booleano por cada caso: manda el estado mas importante
    para que el cliente no tenga que repetir la regla de negocio y para que
    /stock y /catalog coincidan.
    """
    if sin_catalogo:
        return "sin_catalogo"
    if por_activar:
        return "por_activar"
    if categoria_venta_ == "REVISION_VENTA":
        return "revision_venta"
    if descontinuado:
        return "descontinuado"
    if compromiso:
        return "compromiso"
    return ""


class ServicioStock:
    # ContextVar para saber si estamos dentro de un request async (para no
    # descargar sincronico en el camino del request).
    _EN_REQUEST_ASYNC: contextvars.ContextVar[bool] = contextvars.ContextVar(
        "en_request_async", default=False
    )

    def __init__(self):
        self._lock = threading.Lock()
        # Fuente general
        self._datos_general: dict[str, dict[str, dict]] = {}
        self._items_general: list[ItemStock] = []
        self._enriched_general: list[ItemStockEnriched] = []
        self._fecha_general: Optional[datetime] = None
        # Fuente sucursales
        self._datos_sucursales: dict[str, dict[str, dict]] = {}
        self._items_sucursales: list[ItemStock] = []
        self._enriched_sucursales: list[ItemStockEnriched] = []
        self._fecha_sucursales: Optional[datetime] = None
        # Fuente combinada
        self._enriched_todas: list[ItemStockEnriched] = []
        # Circuit breaker
        self._cb_fallos_general: int = 0
        self._cb_fallos_sucursales: int = 0
        self._cb_abierto_general: Optional[datetime] = None
        self._cb_abierto_sucursales: Optional[datetime] = None

        # Turnstile global de descarga al ERP: serializa las descargas para
        # que el ERP (sesion ASP.NET) no reciba dos peticiones en paralelo.
        self._turnstile_erp = threading.Lock()
        # Momento de la ultima descarga al ERP (para el desfase de 0,2 s).
        self._ultima_descarga_erp: Optional[float] = None
        # Tokens por fuente con owner + generation (deteccion de huerfanos).
        self._tokens = TokensFuente(umbral_huerfano_seg=600.0, reloj=time.monotonic)

        self._cargar_cache(settings.cache_ruta, "general")
        self._cargar_cache(settings.cache_ruta2, "sucursales")
        self._enriquecer_todo()

    # ── Metodos publicos ────────────────────────────────────────────────

    def obtener_stock(
        self,
        almacen: Optional[str] = None,
        busqueda: Optional[str] = None,
        linea: Optional[str] = None,
        grupo: Optional[str] = None,
        um: Optional[str] = None,
        categoria: Optional[str] = None,
        tipo: Optional[str] = None,
        fuente: str = "general",
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> StockEnrichedResponse:
        # Si se filtra por almacen y no se especifica fuente, usar todas para detectar S*
        if almacen and fuente == "general":
            fuente = "todas"
        self._refrescar_si_es_necesario(fuente)
        items = self._obtener_enriched_segun_fuente(fuente)
        return self._construir_respuesta(
            items,
            fuente,
            almacen,
            busqueda,
            linea,
            grupo,
            um,
            categoria,
            limit,
            offset,
            tipo=tipo,
        )

    def obtener_sku_enriched(
        self, sku: str, fuente: str = "general"
    ) -> Optional[ItemStockEnriched]:
        # Auto-detect: si la fuente es general pero el SKU existe en sucursales,
        # usar todas. Primero verificamos el cache existente sin forzar refresh:
        # si el SKU ya esta en sucursales cached, no necesitamos descargar nada.
        if fuente == "general":
            if any(i.sku == sku for i in self._items_sucursales):
                fuente = "todas"
            elif any(i.sku == sku for i in self._items_general):
                pass  # SKU ya esta en general, no hace falta refrescar
            else:
                # No esta en ningun cache: refrescar sucursales por si acaso
                self._refrescar_si_es_necesario("sucursales")
        self._refrescar_si_es_necesario(fuente)
        items = self._obtener_enriched_segun_fuente(fuente)
        mapa = {i.sku: i for i in items}
        item = mapa.get(sku)
        if item is not None:
            return item
        # Sin stock en el reporte: si el SKU esta en el catalogo maestro,
        # responder la ficha con almacenes vacíos y sin_stock=True en vez de
        # 404, para que el consumidor distinga "producto vigente sin stock"
        # de "SKU inexistente".
        return self._item_desde_catalogo(sku)

    def _item_desde_catalogo(self, sku: str) -> ItemStockEnriched | None:
        """Construye una ficha de catalogo para un SKU sin stock en el reporte."""
        cat = catalog_service.buscar(sku.upper())
        if not cat:
            return None
        linea = cat.get("linea", "").strip()
        linea_codigo = cat.get("linea_codigo", "").strip().upper()
        linea_id = linea_codigo or _extraer_linea_id(linea) or sku[:2]
        flags = _flags_desde_catalogo(cat)
        if not flags["categoria_venta"]:
            flags["categoria_venta"] = categoria_venta(cat.get("categoria", ""))
        revision = _revision_de_item(
            sin_catalogo=False,
            categoria_venta_=flags["categoria_venta"],
            por_activar=flags["por_activar"],
            descontinuado=bool(cat.get("descontinuado", False)),
            compromiso=flags["compromiso"],
        )
        return ItemStockEnriched(
            sku=sku.upper(),
            descripcion=cat.get("nombre", ""),
            um=cat.get("um", ""),
            um_nombre=obtener_nombre_um(cat.get("um", "")),
            linea=_linea_display(linea_id, cat.get("linea_nombre", "")),
            linea_id=linea_id,
            grupo=cat.get("grupo", ""),
            grupo_id=cat.get("grupo_id", "").strip() or None,
            tipo=cat.get("tipo", ""),
            tipo_id=cat.get("tipo_id", "").strip() or None,
            familia=cat.get("familia", ""),
            familia_id=cat.get("familia_id", "").strip() or None,
            categoria=cat.get("categoria", ""),
            almacenes=[],
            estado_linea=cat.get("estado_linea", ""),
            sin_catalogo=False,
            un_bx=cat.get("un_bx", 1),
            peso_kg=cat.get("peso_kg", 0.0),
            precio=cat.get("precio", 0.0),
            nombre_corto=cat.get("nombre_corto", ""),
            ean13=cat.get("ean13", ""),
            ean14=cat.get("ean14", ""),
            keywords=cat.get("keywords", []),
            orden=cat.get("orden", 0),
            sin_stock=True,
            descontinuado=bool(cat.get("descontinuado", False)),
            revision=revision,
            **flags,
        )

    def re_enriquecer(self) -> None:
        """Re-enriquece todos los items con el catalogo actual.
        Llamar despues de cargar/recargar el catalogo."""
        self._enriquecer_todo()

    def obtener_resumen(self) -> ResumenStock:
        self._refrescar_si_es_necesario("general")
        return self._calcular_resumen()

    def obtener_health(self) -> HealthResponse:
        ahora = datetime.now(timezone.utc)
        valido = bool(
            self._fecha_general
            and ahora - self._fecha_general
            <= timedelta(seconds=self._ttl_de("general"))
        )
        return HealthResponse(
            status="ok",
            timestamp=_a_lima(ahora),
            cache_skus=len(self._items_general),
            cache_valido=valido,
        )

    def procesar_archivo_local(
        self, ruta: str, fuente: str = "general"
    ) -> tuple[int, int]:
        if fuente not in ("general", "sucursales"):
            raise ValueError(f"fuente debe ser 'general' o 'sucursales', no '{fuente}'")
        datos = parsear_stock_desde_xls(ruta)
        with self._lock:
            if fuente == "sucursales":
                self._datos_sucursales = datos
                self._items_sucursales = self._transformar_items(datos)
                self._enriched_sucursales = self._enriquecer_items(
                    self._items_sucursales
                )
                self._fecha_sucursales = datetime.now(timezone.utc)
                self._guardar_cache(settings.cache_ruta2, "sucursales")
            else:
                self._datos_general = datos
                self._items_general = self._transformar_items(datos)
                self._enriched_general = self._enriquecer_items(self._items_general)
                self._fecha_general = datetime.now(timezone.utc)
                self._guardar_cache(settings.cache_ruta, "general")
            self._rebuild_todas()
        codigos = self._obtener_codigos_almacen(datos)
        return len(self._obtener_enriched_segun_fuente(fuente)), len(codigos)

    def listar_almacenes(self, tipo: Optional[str] = None) -> list[dict]:
        self._refrescar_si_es_necesario("general")
        self._refrescar_si_es_necesario("sucursales")
        almacenes_vistos: dict[str, int] = {}
        for item in self._items_general:
            for alm in item.almacenes:
                almacenes_vistos[alm.almacen] = almacenes_vistos.get(alm.almacen, 0) + 1
        for item in self._items_sucursales:
            for alm in item.almacenes:
                almacenes_vistos[alm.almacen] = almacenes_vistos.get(alm.almacen, 0) + 1
        # Obtener nombres de almacenes desde catalogo si hay
        catalog_nombres = catalog_service.almacenes_nombres()

        resultado = sorted(
            [
                {
                    "almacen": k,
                    "nombre": obtener_nombre_almacen(k, catalog_nombres),
                    "total_skus": v,
                    "tipo": _tipo_almacen(k),
                }
                for k, v in almacenes_vistos.items()
            ],
            key=lambda x: (0 if x["almacen"] == ALMACEN_PRINCIPAL else 1, x["almacen"]),
        )
        if tipo and tipo != "todas":
            resultado = [a for a in resultado if a["tipo"] == tipo]
        return resultado

    def listar_lineas(self) -> list[dict]:
        self._refrescar_si_es_necesario("general")
        lineas_vistas: dict[str, int] = {}
        for item in self._items_general:
            lid = item.linea_id or ""
            if lid:
                lineas_vistas[lid] = lineas_vistas.get(lid, 0) + 1
        return sorted(
            [{"linea": k, "total_skus": v} for k, v in lineas_vistas.items()],
            key=lambda x: x["linea"],
        )

    def listar_categorias(self) -> list[dict]:
        self._refrescar_si_es_necesario("general")
        cats: dict[str, dict] = {}
        for item in self._items_general:
            cat = item.categoria or "SIN CATEGORIA"
            if cat not in cats:
                cats[cat] = {"categoria": cat, "total_skus": 0, "lineas": set()}
            cats[cat]["total_skus"] += 1
            lid = item.linea_id or ""
            if lid:
                cats[cat]["lineas"].add(lid)
        return sorted(
            [
                {
                    "categoria": v["categoria"],
                    "total_skus": v["total_skus"],
                    "lineas": sorted(v["lineas"]),
                }
                for v in cats.values()
            ],
            key=lambda x: x["categoria"],
        )

    # ── Metodos internos ────────────────────────────────────────────────

    def _enriquecer_todo(self) -> None:
        """Re-enriquece todas las fuentes y reconstruye el merge."""
        self._enriched_general = self._enriquecer_items(self._items_general)
        self._enriched_sucursales = self._enriquecer_items(self._items_sucursales)
        self._rebuild_todas()

    def _rebuild_todas(self) -> None:
        """Reconstruye el merge de enriched_general + enriched_sucursales."""
        self._enriched_todas = self._merge_items_por_sku(
            self._enriched_general,
            self._enriched_sucursales,
        )

    @staticmethod
    def _ttl_de(fuente: str) -> int:
        """TTL de cada fuente, en segundos.

        La general manda: la consume /stock, que es el endpoint de trafico.
        La de sucursales solo alimenta /almacenes y /resumen, de baja
        frecuencia, asi que puede vivir mucho mas tiempo vigente.
        """
        if fuente == "sucursales":
            return settings.cache_ttl_sucursales_segundos
        return settings.cache_ttl_segundos

    @staticmethod
    def _es_momento_valido() -> bool:
        """Verifica si es horario laboral en Lima para descargar datos.

        Horario: Lunes a Sabado, 7:00 a 22:59 hora de Lima (-05:00).
        Domingos y fuera de horario se sirve cache vencido en vez de descargar.
        """
        ahora = datetime.now(LIMA_TZ)
        if ahora.weekday() == 6:  # domingo
            return False
        return 7 <= ahora.hour < 23  # 7:00 a 22:59

    def _obtener_enriched_segun_fuente(self, fuente: str) -> list[ItemStockEnriched]:
        if fuente == "sucursales":
            return self._enriched_sucursales
        if fuente == "todas":
            return self._enriched_todas
        return self._enriched_general

    def _enriquecer_items(self, items: list[ItemStock]) -> list[ItemStockEnriched]:
        """Merge stock items with catalog data."""
        sku_index: dict[str, int] = {}
        for i, sku in enumerate(catalog_service._catalog):
            sku_index[sku] = i

        enriched = []
        for item in items:
            cat = catalog_service.buscar(item.sku)

            # El catalogo solo manda en TAXONOMIA si trae conocimiento
            # propio (origen ERP). Un item S1-only repite en el catalogo
            # lo que el S1 dijo: si mandara el catalogo ahi, seria un eco
            # que fija para siempre la primera lectura (incluso si fue
            # vacia o un placeholder). Los catalogos viejos no traen
            # 'origen': se asume ERP para no cambiar su comportamiento.
            cat_es_erp = (cat or {}).get("origen", "erp") == "erp"

            linea_id = _extraer_linea_id(item.linea)
            # Codigo de linea tal como viene del reporte S1, antes de que el
            # catalogo lo sobrescriba: sirve para saber si el display debe
            # seguir al S1 o al catalogo.
            linea_id_s1 = linea_id
            # REGLA DE NEGOCIO: SKUs Crayola (C*) tienen lineas propias
            # (CA/CB/CC/CD/CE/CF) que mandan SIEMPRE que S1 no traiga una
            # linea resolvable. Esto protege tanto a SKUs ya catalogados como
            # a los nuevos que aun no han sido agregados al master-data.
            # NO aplica si S1 ya resolvio la linea correctamente (ej: CA001
            # viene de S1 como "CA - PINTURA" -> linea_id="CA" -> no sobreescribir).
            if (
                (not linea_id or linea_id in ("77", "76", "72", "79"))
                and item.sku.upper().startswith("C")
                and len(item.sku) >= 2
            ):
                linea_id = item.sku[:2].upper()
            # Un NOMBRE de linea ambiguo ("ACCESORIOS" = 79 y CD) no resuelve
            # la linea por si solo: si el S1 lo trae, manda el catalogo, que
            # ya la desambigua por grupo (pinceles Crayola -> CD). Sin esto,
            # los Crayola quedaban como 79, mezclados con las tijeras.
            nombre_ambiguo = _nombre_linea(item.linea) in LINEAS_NOMBRE_AMBIGUO
            if cat and cat_es_erp:
                # El catalogo publica `linea` como CODIGO canonico: es mas
                # fiable que asumir que el prefijo del SKU es la linea
                # (no lo es: 201737 es linea 21, 03117 es linea 78).
                # Si el catalogo tiene el SKU, su linea manda siempre —
                # incluso cuando S1 trae un nombre no ambiguo (ej. CA001
                # viene de S1 como "77 - PINTURA", pero el catalogo dice CA).
                # Solo cuando el catalogo trae conocimiento propio (origen
                # ERP): un item S1-only repite lo del S1 y no manda nada.
                cat_linea = (
                    cat.get("linea_codigo", "").strip().upper()
                    or cat.get("linea", "").strip().upper()
                )
                if cat_linea:
                    linea_id = cat_linea
            elif not linea_id or nombre_ambiguo:
                linea_id = item.sku[:2]

            if cat:
                # estado_linea: SOLO lo que diga el catálogo (guía ERP SKU_BX:
                # NUEVO / IMPORTADO / TRADICIONAL / NACIONAL).
                # Antes, si el catálogo no lo tenía, se rellenaba con el GRUPO
                # del producto: eso metía "TAJADORES" / "RESALTADORES" como si
                # fueran estados y contaminaba la segmentación por estado.
                # El grupo tiene su propia columna.
                cat_estado_linea = cat.get("estado_linea", "").strip()
                cat_linea = cat.get("linea", "").strip()
                # `linea_nombre` es el nombre legible: el catalogo publica
                # `linea` como codigo canonico y el nombre aparte.
                cat_linea_nombre = (
                    cat.get("linea_nombre", "") or ""
                ).strip() or cat_linea
                cat_grupo = cat.get("grupo", "").strip()
                cat_grupo_id = cat.get("grupo_id", "").strip() or None
                cat_tipo = cat.get("tipo", "").strip()
                cat_tipo_id = cat.get("tipo_id", "").strip() or None
                cat_familia = cat.get("familia", "").strip()
                cat_familia_id = cat.get("familia_id", "").strip() or None
                cat_categoria = cat.get("categoria", "").strip()

                display_linea = item.linea if item.linea not in _PLACEHOLDERS else ""
                display_grupo = item.grupo if item.grupo not in _PLACEHOLDERS else ""
                display_tipo = item.tipo if item.tipo not in _PLACEHOLDERS else ""
                display_familia = (
                    item.familia if item.familia not in _PLACEHOLDERS else ""
                )
                display_categoria = (
                    item.categoria if item.categoria not in _PLACEHOLDERS else ""
                )
                if (
                    display_linea
                    and " - " not in display_linea
                    and cat_linea_nombre
                    and cat_es_erp
                ):
                    # No duplicar si el XLS ya traia el nombre.
                    if display_linea.upper() != cat_linea_nombre.upper():
                        display_linea = f"{display_linea} - {cat_linea_nombre}"
                if nombre_ambiguo and linea_id and cat_es_erp:
                    # El S1 traia un nombre ambiguo ("79 - ACCESORIOS") y el
                    # catalogo lo desambiguo (p.ej. CD): el display debe reflejar
                    # el codigo corregido, no el del S1.
                    display_linea = _linea_display(linea_id, cat_linea_nombre)
                elif (
                    cat_linea
                    and linea_id_s1
                    and cat_linea.upper() != linea_id_s1
                    and cat_es_erp
                ):
                    # La linea canonica del catalogo difiere de la del reporte
                    # (p.ej. CB007 viene de S1 como "76 - ESCRITURA" pero el
                    # catalogo lo ubica en la linea Crayola "CB"): manda el
                    # catalogo, que es la misma fuente que usa /catalog. Si no,
                    # /stock y /catalog mostrarian lineas distintas para el
                    # mismo SKU.
                    display_linea = _linea_display(cat_linea, cat_linea_nombre)
                display_grupo = display_grupo or cat_grupo
                display_tipo = display_tipo or cat_tipo
                display_familia = display_familia or cat_familia
                # La categoria la MANDA el catalogo: es la taxonomia publicada
                # (metadata.categorias_por_linea) y la que el API usa para
                # /catalog. Antes ganaba la categoria calculada aca con
                # constants.py, que estaba desactualizada (CE/CF y las lineas
                # Crayola seguian como VINIFAN) y hacia que /stock y /catalog
                # clasificaran el mismo SKU de forma distinta.
                display_categoria = cat_categoria or display_categoria

                flags = _flags_desde_catalogo(cat)
                if not flags["categoria_venta"]:
                    flags["categoria_venta"] = categoria_venta(display_categoria)
                revision = _revision_de_item(
                    sin_catalogo=False,
                    categoria_venta_=flags["categoria_venta"],
                    por_activar=flags["por_activar"],
                    descontinuado=bool(cat.get("descontinuado", False)),
                    compromiso=flags["compromiso"],
                )

                enriched.append(
                    ItemStockEnriched(
                        sku=item.sku,
                        descripcion=item.descripcion,
                        um=item.um,
                        um_nombre=obtener_nombre_um(item.um),
                        linea=display_linea,
                        linea_id=linea_id,
                        grupo=display_grupo,
                        grupo_id=cat_grupo_id or item.grupo_id,
                        tipo=display_tipo,
                        tipo_id=cat_tipo_id or item.tipo_id,
                        familia=display_familia,
                        familia_id=cat_familia_id or item.familia_id,
                        categoria=display_categoria,
                        un_bx=cat.get("un_bx", 1),
                        peso_kg=cat.get("peso_kg", 0.0),
                        precio=cat.get("precio", 0.0),
                        nombre_corto=cat.get("nombre_corto", ""),
                        ean13=cat.get("ean13", ""),
                        ean14=cat.get("ean14", ""),
                        estado_linea=cat_estado_linea,
                        keywords=cat.get("keywords", []),
                        orden=cat.get("orden", sku_index.get(item.sku, 0)),
                        sin_catalogo=False,
                        descontinuado=bool(cat.get("descontinuado", False)),
                        almacenes=item.almacenes,
                        revision=revision,
                        **flags,
                    )
                )
            else:
                display_linea = item.linea or (
                    f"{linea_id} - UNKNOWN" if linea_id else ""
                )
                cat_venta = categoria_venta(item.categoria)
                enriched.append(
                    ItemStockEnriched(
                        sku=item.sku,
                        descripcion=item.descripcion,
                        um=item.um,
                        um_nombre=obtener_nombre_um(item.um),
                        linea=display_linea,
                        linea_id=linea_id,
                        grupo=item.grupo,
                        grupo_id=item.grupo_id,
                        tipo=item.tipo,
                        tipo_id=item.tipo_id,
                        familia=item.familia,
                        familia_id=item.familia_id,
                        categoria=item.categoria,
                        un_bx=1,
                        peso_kg=0.0,
                        precio=0.0,
                        nombre_corto="",
                        ean13="",
                        ean14="",
                        keywords=[],
                        orden=0,
                        sin_catalogo=True,
                        almacenes=item.almacenes,
                        categoria_venta=cat_venta,
                        revision="sin_catalogo",
                    )
                )
        return enriched

    @staticmethod
    def _merge_items_por_sku(
        items_a: list[ItemStockEnriched],
        items_b: list[ItemStockEnriched],
    ) -> list[ItemStockEnriched]:
        """Mergea dos listas de items por SKU, combinando los almacenes de ambos.
        Crea copias de los items para evitar mutar los originales."""

        mapa: dict[str, ItemStockEnriched] = {}
        for item in items_a:
            mapa[item.sku] = item.model_copy(deep=True)
        for item in items_b:
            if item.sku in mapa:
                existentes = {a.almacen for a in mapa[item.sku].almacenes}
                for alm in item.almacenes:
                    if alm.almacen not in existentes:
                        mapa[item.sku].almacenes.append(alm.model_copy())
                mapa[item.sku].almacenes.sort(
                    key=lambda a: (
                        0 if a.almacen == ALMACEN_PRINCIPAL else 1,
                        a.almacen,
                    )
                )
            else:
                mapa[item.sku] = item.model_copy(deep=True)
        return sorted(mapa.values(), key=lambda x: x.sku)

    def _refrescar_si_es_necesario(self, fuente: str) -> None:
        """Decide si descargar datos frescos o servir el cache.

        Reglas:
        1. Sin cache → descarga forzada (sin importar dia/hora).
           Nunca responder mudo: es preferible datos viejos que nada.
        2. Cache vigente (< TTL) → sirve directo.
        3. Cache vencido + horario laboral (L-S 7:00-22:59 Lima) → descarga fresh.
        4. Cache vencido + fuera de horario / domingo → sirve cache vencido.
           El campo metadata.cache_expirado=True avisa al consumidor.
        5. Circuit breaker abierto → sirve cache sin intentar descargar.
        """
        ahora = datetime.now(timezone.utc)
        chequear = []
        if fuente in ("general", "todas"):
            chequear.append("general")
        if fuente in ("sucursales", "todas"):
            chequear.append("sucursales")
        for f in chequear:
            if f == "general":
                fecha = self._fecha_general
                hay_cache = bool(self._items_general)
                cb_abierto = self._cb_abierto_general
            else:
                fecha = self._fecha_sucursales
                hay_cache = bool(self._items_sucursales)
                cb_abierto = self._cb_abierto_sucursales

            if not hay_cache:
                # Sin datos: nunca descargar sincronico en el request path
                # (evita 504). En request async se dispara en background y
                # sigue; fuera de request (precarga/tests sync) se descarga.
                if self._EN_REQUEST_ASYNC.get():
                    self._refrescar_en_background(f)
                    continue
                # Sin datos: descarga forzada sin importar horario.
                # Es preferible un error que responder vacio.
                # Se adquiere el token y se pasa a _actualizar_desde_origen
                # (no se re-adquiere adentro: M3).
                owner_sync = f"thread:{threading.get_ident()}:{f}"
                token_sync = self._tokens.intentar_adquirir(f, owner_sync)
                if token_sync is not None:
                    self._actualizar_desde_origen(f, token_sync)
                    self._tokens.release(f, token_sync)
                continue

            # Circuit breaker: si esta abierto, no intentar descargar
            if cb_abierto and ahora < cb_abierto:
                logger.warning(
                    "Circuit breaker abierto para %s hasta %s",
                    f,
                    cb_abierto.isoformat(),
                )
                continue
            # Si el circuit breaker expiro, cerrarlo y permitir intento
            if cb_abierto and ahora >= cb_abierto:
                logger.info("Circuit breaker reseteado para %s", f)
                if f == "general":
                    self._cb_abierto_general = None
                    self._cb_fallos_general = 0
                else:
                    self._cb_abierto_sucursales = None
                    self._cb_fallos_sucursales = 0

            if not fecha:
                edad = timedelta.max
            else:
                edad = ahora - fecha

            if (
                edad > timedelta(seconds=self._ttl_de(f))
                and self._es_momento_valido()
            ):
                self._refrescar_en_background(f)

    def precargar_fuentes(self) -> None:
        """Repone el cache de ambas fuentes al arrancar el servicio.

        Motivo, medido en produccion: el disco de Render es efimero, asi que
        cada reinicio del dyno (deploy, spindown) pierde el cache. El primer
        request tras el reinicio encuentra el cache vacio y por eso tiene que
        descargar del ERP de forma sincrona: se observaron 504 Gateway Timeout
        cuando la descarga tardaba 38s (el timeout del middleware es 60s, pero
        el pico seaproxima).

        Con esta precarga el cache se repone solo en cuanto arranca el
        servicio, sin que ningun request la espere. El arranque NO se bloquea:
        la descarga corre en un hilo aparte.

        Se apoya en el refresh en background, asi que es idempotente y no
        duplica descargas.
        """
        for fuente in ("general", "sucursales"):
            try:
                self._refrescar_si_es_necesario(fuente)
            except Exception:
                # Una fuente fallida no debe impedir la otra: el servicio
                # arranca igual y el circuit breaker se encarga de reintentar.
                logger.exception("Precarga de %s fallo", fuente)

    def _refrescar_en_background(self, fuente: str) -> None:
        """Dispara el refresh en un hilo aparte y devuelve de inmediato.

        El cache vencido se sirve tal cual (con metadata.cache_expirado=true
        para que el consumidor lo sepa) mientras se actualiza en background.

        Motivo, medido en produccion: la descarga del ERP tarda ~8,3s desde
        Render y el request que la disparaba pagaba esa espera entera
        (10,2s y 11,7s observados). Con el refresh en background el request
        responde en ~2ms con el dato del cache, y el ERP se actualiza igual.

        Si no hay cache no hay nada que servir: en ese caso se descarga de
        forma sincrona, porque responder vacio seria peor que esperar.
        """
        # try_acquire como unicidad: si otro refresh ya tiene el token vigente,
        # no duplicar (evita race check-then-act del flag).
        owner = f"background:{fuente}"
        token = self._tokens.intentar_adquirir(fuente, owner)
        if token is None:
            # Ya hay un refresh en curso para esta fuente: no duplicar.
            return

        def _worker() -> None:
            try:
                self._actualizar_desde_origen(fuente, token)
            except Exception:
                logger.exception("Refresh en background de %s fallo", fuente)
            finally:
                # Liberar el token para permitir el próximo refresh.
                self._tokens.release(fuente, token)

        hilo = threading.Thread(
            target=_worker, name=f"refresh-{fuente}", daemon=True
        )
        hilo.start()
        logger.info("Refresh de %s enviado a background", fuente)

    def _actualizar_desde_origen(
        self, fuente: str, token: Token
    ) -> None:
        """Descarga del ERP y publica el cache de forma atomica.

        Reglas de concurrency (NH-4):
        - self._lock solo protege el swap atomico de datos: nunca se mantiene
          durante I/O (descarga/parseo).
        - Se libera self._lock ANTES de adquirir el token y el turnstile.
        - Orden de adquisicion: _lock_tokens (verificar generation/owner)
          -> stock._lock (swap) -> liberar token + evento -> liberar _lock_tokens.
        - turno_no_adquirido no cuenta como fallo del CB (NH-2);
          descarga_fallida si cuenta.
        - `token` lo adquiere quien llama (request path o background worker);
          no se re-adquiere aqui para no robar la generation (M3).
        """
        url = settings.source2_url if fuente == "sucursales" else settings.source1_url
        cache_ruta = (
            settings.cache_ruta2 if fuente == "sucursales" else settings.cache_ruta
        )

        # Fuera del lock: turnstile (nunca I/O bajo _lock).
        # El token ya lo adquiro quien llama (request path o background worker);
        # no se re-adquiere aqui para no robar la generation (M3).
        turno_adquirido = False
        try:
            # Doble verificacion bajo lock: si otro hilo ya actualizo mientras
            # esperamos, salir sin descargar. (Dentro del try para que el
            # finally libere siempre el token, incluido este early return.)
            with self._lock:
                fecha, hay_items = self._estado_fuente(fuente)
                if fecha and datetime.now(timezone.utc) - fecha < timedelta(
                    seconds=self._ttl_de(fuente)
                ):
                    return
            # Turnstile global del ERP con timeout del presupuesto restante.
            restante = settings.presupuesto_segundos()
            turno_adquirido = self._turnstile_erp.acquire(timeout=restante)
            if not turno_adquirido:
                # NH-2: turno_no_adquirido NO cuenta como fallo del CB.
                raise DatosNoDisponiblesError(
                    codigo="turno_no_adquirido",
                    fuente=fuente,
                    razon="No se obtuvo el turno de descarga del ERP dentro del presupuesto",
                )
            try:
                ruta_tmp = None
                try:
                    t_descarga = time.perf_counter()
                    ruta_tmp = self._descargar_xls(url)
                    t_parseo = time.perf_counter()
                    datos = parsear_stock_desde_xls(ruta_tmp)
                    t_transform = time.perf_counter()
                    items = self._transformar_items(datos)
                    if not items:
                        # NH-1: prohibido publicar snapshot vacio. Conservar
                        # cache previa y contar fallo CB.
                        self._registrar_fallo_cb(fuente)
                        raise DatosNoDisponiblesError(
                            codigo="parseo_fallido",
                            fuente=fuente,
                            razon="El reporte no tiene filas; no se publica un snapshot vacio",
                        )
                    enriched = self._enriquecer_items(items)
                    t_fin = time.perf_counter()
                    ahora = datetime.now(timezone.utc)
                    # D8: validar que el token sigue vigente antes de publicar.
                    # Si es huerfano (otro hilo ya descargo mas reciente),
                    # descartar sin publicar y sin tocar el CB. Levantar una
                    # excepcion para que no quede un retorno silencioso (M5).
                    # Codigo elegido: datos_no_disponible (paraguas de "no hay
                    # datos nuevos que publicar desde este intento"). No es
                    # descarga_fallida porque la descarga del ERP si ocurrio y
                    # no fallo; simplemente no se publica porque otro hilo gano.
                    if not self._tokens.es_valido(fuente, token):
                        logger.warning(
                            "Token huerfano para %s: descarga descartada sin publicar", fuente
                        )
                        raise DatosNoDisponiblesError(
                            codigo="datos_no_disponible",
                            fuente=fuente,
                            razon=(
                                "Token huérfano: otro hilo ya publico datos mas "
                                "recientes; esta descarga no se publica"
                            ),
                            cache_expirado=False,
                        )
                    # Swap atomico de datos bajo self._lock (solo publicacion).
                    with self._lock:
                        if fuente == "sucursales":
                            self._datos_sucursales = datos
                            self._items_sucursales = items
                            self._enriched_sucursales = enriched
                            self._fecha_sucursales = ahora
                            self._cb_fallos_sucursales = 0
                            self._cb_abierto_sucursales = None
                        else:
                            self._datos_general = datos
                            self._items_general = items
                            self._enriched_general = enriched
                            self._fecha_general = ahora
                            self._cb_fallos_general = 0
                            self._cb_abierto_general = None
                        self._rebuild_todas()
                    self._guardar_cache(cache_ruta, fuente)
                    logger.info("Cache %s actualizado: %d SKUs", fuente, len(items))
                    logger.info(
                        "Refresh %s: descarga=%.2fs parseo=%.2fs transformacion=%.2fs total=%.2fs",
                        fuente,
                        t_parseo - t_descarga,
                        t_transform - t_parseo,
                        t_fin - t_transform,
                        t_fin - t_descarga,
                    )
                finally:
                    if ruta_tmp:
                        Path(ruta_tmp).unlink(missing_ok=True)
            except DatosNoDisponiblesError:
                # NH-2: relanzar sin re-empaquetar.
                raise
            except Exception as e:
                # NH-2: descarga_fallida SÍ cuenta para el CB.
                self._registrar_fallo_cb(fuente)
                logger.exception("Error actualizando cache %s", fuente)
                # M6 + F5: en un error 503 no hay cache que se esté sirviendo, así que
                # cache_expirado debe ser False. La razon es estable: no se interpola
                # la excepcion cruda (podría incluir host/puerto internos del ERP).
                raise DatosNoDisponiblesError(
                    codigo="descarga_fallida",
                    fuente=fuente,
                    razon="Error al descargar el reporte del ERP",
                    cache_expirado=False,
                ) from e
        finally:
            if turno_adquirido:
                self._turnstile_erp.release()
            self._tokens.release(fuente, token)

    def _registrar_fallo_cb(self, fuente: str) -> None:
        """Actualiza el circuit breaker tras una descarga_fallida."""
        ahora = datetime.now(timezone.utc)
        if fuente == "sucursales":
            self._cb_fallos_sucursales += 1
            if self._cb_fallos_sucursales >= settings.circuit_breaker_max_fallos:
                self._cb_abierto_sucursales = ahora + timedelta(
                    seconds=settings.circuit_breaker_reset_seg
                )
                logger.error(
                    "Circuit breaker ABIERTO para sucursales por %ds (fallos: %d)",
                    settings.circuit_breaker_reset_seg,
                    self._cb_fallos_sucursales,
                )
        else:
            self._cb_fallos_general += 1
            if self._cb_fallos_general >= settings.circuit_breaker_max_fallos:
                self._cb_abierto_general = ahora + timedelta(
                    seconds=settings.circuit_breaker_reset_seg
                )
                logger.error(
                    "Circuit breaker ABIERTO para general por %ds (fallos: %d)",
                    settings.circuit_breaker_reset_seg,
                    self._cb_fallos_general,
                )

    def _estado_fuente(self, fuente: str):
        """Lee (fecha, hay_items) de una fuente bajo self._lock.

        Devuelve tupla para evitar exponer el estado interno. Se usa en la
        doble verificacion de _actualizar_desde_origen.
        """
        if fuente == "sucursales":
            return self._fecha_sucursales, bool(self._items_sucursales)
        return self._fecha_general, bool(self._items_general)

    def _esperar_desfasaje_erp(self) -> None:
        """Espera el desfase de 0,2 s desde la ultima descarga al ERP.

        El ERP (sesion ASP.NET) no tolera dos descargas simultaneas: con dos
        requests en paralelo responde HTTP 500. Medido: un desfasaje de 0,2 s
        entre las dos descargas lo evita. Bloquea el hilo llamante (que es un
        hilo de descarga, nunca el event loop).
        """
        ahora = time.monotonic()
        ultima = self._ultima_descarga_erp
        if ultima is not None:
            transcurrido = ahora - ultima
            if transcurrido < DESFASE_ERP_SEG:
                time.sleep(DESFASE_ERP_SEG - transcurrido)

    def _registrar_descarga_erp(self) -> None:
        """Marca el momento de la ultima descarga al ERP."""
        self._ultima_descarga_erp = time.monotonic()

    def _descargar_xls(self, url: str) -> str:
        max_intentos = 4
        # Desfasaje de 0,2 s entre descargas/intentos al ERP: el ERP (sesion
        # ASP.NET) no tolera dos peticiones simultaneas y responde HTTP 500.
        # Se espera el desfase y se registra el instante justo antes de cada
        # httpx.get (F3), de modo que cada intento quede separado >= 0,2 s del
        # anterior. Si no hay descarga previa, no se duerme.
        for intento in range(max_intentos):
            self._esperar_desfasaje_erp()
            self._registrar_descarga_erp()
            try:
                respuesta = httpx.get(
                    url,
                    headers=ENCABEZADOS_HTTP,
                    timeout=30,
                    follow_redirects=True,
                )
                respuesta.raise_for_status()
                # Limitar tamano de descarga
                content_length = len(respuesta.content)
                if content_length > settings.xls_max_bytes:
                    raise RuntimeError(
                        f"XLS demasiado grande: {content_length} bytes (max: {settings.xls_max_bytes})"
                    )
                break
            except (
                httpx.TimeoutException,
                httpx.NetworkError,
                httpx.HTTPStatusError,
            ) as e:
                if intento == max_intentos - 1:
                    raise  # reintentado todas las veces, fallo de nuevo
                if (
                    isinstance(e, httpx.HTTPStatusError)
                    and e.response.status_code < 500
                ):
                    raise  # 4xx: fallo definitivo, no reintentar
                es_pool = "pool" in str(e).lower()
                backoff = 2 if es_pool else 1
                logger.warning(
                    "Descarga XLS intento %d/%d fallo (%s; pool_timeout=%s), reintentando en %ds",
                    intento + 1,
                    max_intentos,
                    e,
                    es_pool,
                    backoff,
                )
                time.sleep(backoff * (intento + 1))
                continue
        sufijo = self._inferir_extension(respuesta)
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=sufijo)
        tmp.write(respuesta.content)
        ruta = tmp.name
        tmp.close()
        return ruta

    @staticmethod
    def _inferir_extension(respuesta: httpx.Response) -> str:
        ct = (respuesta.headers.get("content-type") or "").lower()
        if "spreadsheetml" in ct or "openxmlformats" in ct:
            return ".xlsx"
        if "excel" in ct:
            return ".xls"
        cd = respuesta.headers.get("content-disposition") or ""
        if ".xlsx" in cd:
            return ".xlsx"
        if ".xls" in cd:
            return ".xls"
        return ".xls"

    @staticmethod
    def _transformar_items(
        datos: dict[str, dict[str, dict]],
    ) -> list[ItemStock]:
        """Transforma los datos crudos del reporte en items estandarizados."""
        # Obtener nombres de almacenes desde catalogo si hay
        try:
            from app.services.catalog_service import catalog_service as _cs
            catalog_nombres = _cs.almacenes_nombres()
        except Exception:
            catalog_nombres = {}

        skus_unicos: dict[str, dict] = {}
        for almacen, productos in datos.items():
            tipo_alm = _tipo_almacen(almacen)
            for sku, info in productos.items():
                if sku not in skus_unicos:
                    linea_txt = info.get("linea", "")
                    linea_norm = _normalizar_linea(linea_txt)
                    skus_unicos[sku] = {
                        "descripcion": info.get("descripcion", ""),
                        "um": info.get("um", ""),
                        "um_nombre": obtener_nombre_um(info.get("um", "")),
                        "linea": linea_norm,
                        "linea_id": _extraer_linea_id(linea_norm),
                        # Grupo/tipo/familia SIN el codigo ("03 - BORRADOR" ->
                        # "BORRADOR"): el catalogo los publica asi y antes
                        # /stock y /catalog mostraban el mismo campo distinto.
                        "grupo": _nombre_sin_codigo(info.get("grupo", "")),
                        "grupo_id": _extraer_id_display(info.get("grupo", "")),
                        "tipo": _nombre_sin_codigo(info.get("tipo", "")),
                        "tipo_id": _extraer_id_display(info.get("tipo", "")),
                        "familia": _nombre_sin_codigo(info.get("familia", "")),
                        "familia_id": _extraer_id_display(info.get("familia", "")),
                        "categoria": _categoria_de_item(sku, linea_norm),
                        "almacenes": {},
                    }
                skus_unicos[sku]["almacenes"][almacen] = {
                    "stock": info.get("stock", 0) or 0,
                    "predespacho": info.get("predespacho", 0) or 0,
                    "tipo": tipo_alm,
                    "nombre": obtener_nombre_almacen(almacen, catalog_nombres),
                }
        items = []
        for sku, data in sorted(skus_unicos.items()):
            almacenes_lista = [
                AlmacenStock(
                    almacen=alm,
                    nombre=obtener_nombre_almacen(alm, catalog_nombres),
                    tipo=val["tipo"],
                    stock=val["stock"],
                    predespacho=val["predespacho"],
                    disponible=max(0, val["stock"] - val["predespacho"]),
                )
                for alm, val in sorted(
                    data["almacenes"].items(),
                    key=lambda x: (0 if x[0] == ALMACEN_PRINCIPAL else 1, x[0]),
                )
            ]
            items.append(
                ItemStock(
                    sku=sku,
                    descripcion=data["descripcion"],
                    um=data["um"],
                    um_nombre=data["um_nombre"],
                    linea=data["linea"],
                    linea_id=data["linea_id"],
                    grupo=data["grupo"],
                    grupo_id=data["grupo_id"],
                    tipo=data["tipo"],
                    tipo_id=data["tipo_id"],
                    familia=data["familia"],
                    familia_id=data["familia_id"],
                    categoria=data["categoria"],
                    almacenes=almacenes_lista,
                    estado_linea="",
                    sin_catalogo=False,
                )
            )
        return items

    def _construir_respuesta(
        self,
        items: list[ItemStockEnriched],
        fuente: str = "general",
        almacen: Optional[str] = None,
        busqueda: Optional[str] = None,
        linea: Optional[str] = None,
        grupo: Optional[str] = None,
        um: Optional[str] = None,
        categoria: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
        tipo: Optional[str] = None,
    ) -> StockEnrichedResponse:
        if almacen:
            almacen_up = almacen.strip().upper()
            items = [
                item
                for item in items
                if any(a.almacen == almacen_up for a in item.almacenes)
            ]
        if busqueda:
            q = busqueda.strip().lower()
            items = [
                item
                for item in items
                if q in item.sku.lower() or q in item.descripcion.lower()
            ]
        if linea:
            q = linea.strip().lower()
            items = [item for item in items if q in item.linea.lower()]
        if grupo:
            q = grupo.strip().lower()
            items = [item for item in items if q in item.grupo.lower()]
        if um:
            q = um.strip().upper()
            items = [item for item in items if item.um == q]
        if categoria:
            q = categoria.strip().upper()
            items = [item for item in items if item.categoria == q]
        if tipo:
            tipo_lower = tipo.strip().lower()
            items = [
                item
                for item in items
                if any(a.tipo == tipo_lower for a in item.almacenes)
            ]

        total = len(items)
        if limit is not None:
            items = items[offset : offset + limit]

        fuente_label = {
            "general": "General (VES, 40, 118...)",
            "sucursales": "Sucursales (S1, S2, S3...)",
            "todas": "General + Sucursales",
        }.get(fuente, fuente)

        ahora = datetime.now(timezone.utc)

        # Determinar fecha de referencia y total_almacenes segun fuente
        if fuente == "sucursales":
            ref_fecha = self._fecha_sucursales
            datos_ref = self._datos_sucursales
        elif fuente == "todas":
            # Vigencia honesta por fuente (M6): ref_fecha es la mas reciente de
            # las fuentes que estan vigentes (o la mas reciente en general si
            # ninguna lo está). cache_expirado=true si ALGUNA fuente con datos
            # esta vencida (incluso si la otra está fresca).
            fuentes_info = []
            if self._fecha_general and self._items_general:
                fuentes_info.append(
                    (
                        "general",
                        self._fecha_general,
                        self._ttl_de("general"),
                    )
                )
            if self._fecha_sucursales and self._items_sucursales:
                fuentes_info.append(
                    (
                        "sucursales",
                        self._fecha_sucursales,
                        self._ttl_de("sucursales"),
                    )
                )
            fechas_vigentes = [
                f
                for _, f, ttl in fuentes_info
                if ahora - f <= timedelta(seconds=ttl)
            ]
            todas_fechas = [f for _, f, _ in fuentes_info]
            ref_fecha = max(fechas_vigentes) if fechas_vigentes else (
                max(todas_fechas) if todas_fechas else None
            )
            datos_ref = {}
            datos_ref.update(self._datos_general)
            datos_ref.update(self._datos_sucursales)
            # cache_expirado=true si alguna fuente con datos esta vencida.
            cache_expirado = bool(
                todas_fechas
                and any(
                    ahora - f > timedelta(seconds=ttl)
                    for _, f, ttl in fuentes_info
                )
            )
        else:
            ref_fecha = self._fecha_general
            datos_ref = self._datos_general

        # El TTL que se informa es el de la fuente consultada: con TTL
        # distintos, informar el de general para todo seria mentiroso.
        ttl_efectivo = self._ttl_de(fuente)
        if fuente != "todas":
            # Para "todas" cache_expirado ya se calculo arriba (vigencia honesta
            # por fuente). Para las fuentes unicas se usa el TTL de cada una.
            cache_expirado = bool(
                ref_fecha
                and ahora - ref_fecha > timedelta(seconds=ttl_efectivo)
            )

        return StockEnrichedResponse(
            metadata=MetadataStock(
                fuente=fuente_label,
                fecha_descarga=_a_lima(ref_fecha),
                total_skus=total,
                total_almacenes=len(self._obtener_codigos_almacen(datos_ref)),
                cache_expirado=cache_expirado,
                cache_expiro_en=ttl_efectivo,
                offset=offset,
                limit=limit,
                enriquecido=catalog_service.cargado,
            ),
            items=list(items),
        )

    def obtener_skus_compactos(
        self, fuente: str = "general", solo_con_movimiento: bool = True
    ) -> StockCompactResponse:
        """Universo de stock consolidado por SKU, sin desglose por almacén.

        Pensado para g360-master-data: necesita saber QUÉ SKUs tienen stock o
        compromiso y su ficha mínima (línea, grupo, familia, UM), nada más.
        El endpoint /stock repite el mismo SKU una vez por almacén y con 8
        almacenes el payload se multiplica sin aportar información.
        """
        self._refrescar_si_es_necesario(fuente)
        items = self._obtener_enriched_segun_fuente(fuente)
        compactos: list[ItemStockCompact] = []
        for item in items:
            stock = sum(a.stock for a in item.almacenes)
            predespacho = sum(a.predespacho for a in item.almacenes)
            disponible = sum(a.disponible for a in item.almacenes)
            if solo_con_movimiento and stock <= 0 and predespacho <= 0:
                continue
            compactos.append(
                ItemStockCompact(
                    sku=item.sku,
                    descripcion=item.descripcion,
                    um=item.um,
                    um_nombre=item.um_nombre,
                    linea=item.linea,
                    linea_id=item.linea_id,
                    grupo=item.grupo,
                    grupo_id=item.grupo_id,
                    tipo=item.tipo,
                    tipo_id=item.tipo_id,
                    familia=item.familia,
                    familia_id=item.familia_id,
                    categoria=item.categoria,
                    categoria_venta=item.categoria_venta
                    or categoria_venta(item.categoria),
                    stock=stock,
                    predespacho=predespacho,
                    disponible=disponible,
                    sin_catalogo=item.sin_catalogo,
                )
            )

        ref_fecha = self._fecha_general
        if fuente == "sucursales":
            ref_fecha = self._fecha_sucursales
        elif fuente == "todas" and self._fecha_sucursales:
            if not ref_fecha or self._fecha_sucursales > ref_fecha:
                ref_fecha = self._fecha_sucursales

        ahora = datetime.now(timezone.utc)
        cache_expirado = bool(
            ref_fecha
            and ahora - ref_fecha > timedelta(seconds=self._ttl_de(fuente))
        )
        fuente_label = {
            "general": "General (VES, 40, 118...)",
            "sucursales": "Sucursales (S1, S2, S3...)",
            "todas": "General + Sucursales",
        }.get(fuente, fuente)

        return StockCompactResponse(
            metadata=MetadataStockCompact(
                fuente=fuente_label,
                fecha_descarga=_a_lima(ref_fecha),
                total_skus=len(compactos),
                cache_expirado=cache_expirado,
                enriquecido=catalog_service.cargado,
            ),
            items=compactos,
        )

    def _calcular_resumen(self) -> ResumenStock:
        total = len(self._items_general)
        con_stock = 0
        sin_stock = 0
        con_predespacho = 0
        for item in self._items_general:
            tiene_disponible = any(a.disponible > 0 for a in item.almacenes)
            tiene_predespacho = any(a.predespacho > 0 for a in item.almacenes)
            if tiene_disponible:
                con_stock += 1
            else:
                sin_stock += 1
            if tiene_predespacho:
                con_predespacho += 1
        almacenes = self.listar_almacenes()
        return ResumenStock(
            total_skus=total,
            total_almacenes=len(almacenes),
            skus_con_stock=con_stock,
            skus_sin_stock=sin_stock,
            skus_con_predespacho=con_predespacho,
            almacenes=almacenes,
        )

    @staticmethod
    def _obtener_codigos_almacen(datos: dict[str, dict[str, dict]]) -> list[str]:
        return sorted(datos.keys())

    def _guardar_cache(self, ruta_cache: str, fuente: str) -> None:
        ruta = Path(ruta_cache)
        ruta_bak = ruta.with_suffix(ruta.suffix + ".bak")
        try:
            ruta.parent.mkdir(parents=True, exist_ok=True)
            datos = (
                self._datos_sucursales
                if fuente == "sucursales"
                else self._datos_general
            )
            fecha = (
                self._fecha_sucursales
                if fuente == "sucursales"
                else self._fecha_general
            )
            payload = {
                "fecha_descarga": fecha.isoformat() if fecha else None,
                "datos": datos,
            }
            ruta.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            shutil.copy2(str(ruta), str(ruta_bak))
        except OSError:
            logger.exception("Error guardando cache %s en %s", fuente, ruta_cache)

    def _cargar_cache(self, ruta_cache: str, fuente: str) -> None:
        for ruta in (
            Path(ruta_cache),
            Path(ruta_cache).with_suffix(Path(ruta_cache).suffix + ".bak"),
        ):
            if not ruta.exists():
                continue
            try:
                payload = json.loads(ruta.read_text(encoding="utf-8"))
                fecha_str = payload.get("fecha_descarga")
                datos = payload.get("datos", {})
                items = self._transformar_items(datos)
                if fuente == "sucursales":
                    if fecha_str:
                        self._fecha_sucursales = datetime.fromisoformat(fecha_str)
                        if self._fecha_sucursales.tzinfo is None:
                            self._fecha_sucursales = self._fecha_sucursales.replace(
                                tzinfo=timezone.utc
                            )
                    self._datos_sucursales = datos
                    self._items_sucursales = items
                else:
                    if fecha_str:
                        self._fecha_general = datetime.fromisoformat(fecha_str)
                        if self._fecha_general.tzinfo is None:
                            self._fecha_general = self._fecha_general.replace(
                                tzinfo=timezone.utc
                            )
                    self._datos_general = datos
                    self._items_general = items
                logger.info(
                    "Cache %s cargado desde %s: %d SKUs", fuente, ruta, len(items)
                )
                return  # exito
            except (OSError, json.JSONDecodeError, ValueError) as e:
                logger.warning("Error cargando cache %s desde %s: %s", fuente, ruta, e)
                continue  # intenta backup

    # ── Maquina de estados P1-P5 para lectura (async) ─────────────────────

    def _estado_lectura(self, fuente: str):
        """Retorna (hay_datos, es_vigente, cb_abierto, fuera_horario, fecha).

        Se ejecuta en hilo (to_thread): solo lee estado, nunca I/O de red.
        Para "todas" se sirve si ALGUNA fuente tiene datos (200 parcial valido).
        """
        ahora = datetime.now(timezone.utc)
        fuera_horario = not self._es_momento_valido()

        if fuente == "sucursales":
            fecha = self._fecha_sucursales
            hay = bool(self._items_sucursales)
            cb = self._cb_abierto_sucursales
            ttl = self._ttl_de("sucursales")
        elif fuente == "todas":
            fecha_g = self._fecha_general
            hay_g = bool(self._items_general)
            cb_g = self._cb_abierto_general
            fecha_s = self._fecha_sucursales
            hay_s = bool(self._items_sucursales)
            cb_s = self._cb_abierto_sucursales
            hay = hay_g or hay_s
            cb_abierto = bool(
                (cb_g is not None and ahora < cb_g)
                or (cb_s is not None and ahora < cb_s)
            )
            # Vigencia honesta (M6): vigente solo si TODAS las fuentes con
            # datos están dentro de su TTL. fecha = la mas reciente de las
            # fuentes vigentes (o la mas reciente en general si ninguna lo está).
            fuentes_info = []
            if fecha_g and hay_g:
                fuentes_info.append((fecha_g, self._ttl_de("general")))
            if fecha_s and hay_s:
                fuentes_info.append((fecha_s, self._ttl_de("sucursales")))
            vigentes = [
                f for f, ttl in fuentes_info
                if ahora - f <= timedelta(seconds=ttl)
            ]
            vigente = bool(fuentes_info) and len(vigentes) == len(fuentes_info)
            fecha = max(vigentes) if vigentes else (
                max([f for f, _ in fuentes_info]) if fuentes_info else None
            )
            return hay, vigente, cb_abierto, fuera_horario, fecha
        else:
            fecha = self._fecha_general
            hay = bool(self._items_general)
            cb = self._cb_abierto_general
            ttl = self._ttl_de("general")
        vigente = bool(fecha and ahora - fecha <= timedelta(seconds=ttl))
        cb_abierto = bool(cb is not None and ahora < cb)
        return hay, vigente, cb_abierto, fuera_horario, fecha

    def _cuerpo_503(self, *, codigo: str, fuente: str, razon: str, cache_expirado: bool = False) -> dict:
        return cuerpo_error_503(
            codigo=codigo,
            detalle=f"No hay datos disponibles para la fuente {fuente}",
            razon=razon,
            fuente=fuente,
            cache_expirado=cache_expirado,
        )

    async def _leer_async(self, fuente: str, construir_fn) -> JSONResponse:
        """Ejecuta la maquina de estados P1-P5 para una lectura de stock.

        - P1/P2: hay datos (validos o vencidos) -> 200.
        - P3: sin datos y (CB abierto o fuera de horario) -> 503 sin_datos.
        - P4/P5: sin datos -> camino sincronico con deadline absoluto;
          exito -> 200, fallo -> 503 datos_no_disponible.

        El deadline se calcula UNA sola vez en este punto de entrada y se
        pasa por parametro a _descargar_o_esperar_async. Nunca se re-entra a
        este metodo: tras la descarga se renderiza directamente con
        _render_respuesta para no reevaluar la maquina ni extender el
        presupuesto (M1).
        """
        # Marca que estamos dentro de un request async: _refrescar_si_es_necesario
        # no descargara sincronico (evita 504); usara refresh en background.
        tok = self._EN_REQUEST_ASYNC.set(True)
        try:
            deadline = time.monotonic() + settings.presupuesto_segundos()

            restante = max(0.001, deadline - time.monotonic())
            hay, vigente, cb_abierto, fuera_horario, fecha = await asyncio.wait_for(
                asyncio.to_thread(self._estado_lectura, fuente), timeout=restante
            )

            if hay:
                # P1 (vigente) o P2 (vencido): hay datos que servir, nunca 503.
                if not vigente and not fuera_horario:
                    # Refresh en background sin bloquear la respuesta.
                    # Para "todas" se evalua cada fuente por separado: si
                    # general esta vigente pero sucursales vencida/vacia, se
                    # refresca solo sucursales (no se deja congelada).
                    if fuente == "todas":
                        for f in ("general", "sucursales"):
                            _, v, _, fh, _ = await asyncio.wait_for(
                                asyncio.to_thread(self._estado_lectura, f),
                                timeout=max(0.001, deadline - time.monotonic()),
                            )
                            if not v and not fh:
                                self._refrescar_en_background(f)
                    else:
                        self._refrescar_en_background(fuente)
                restante = max(0.001, deadline - time.monotonic())
                return await self._render_respuesta(
                    construir_fn, fuente=fuente, timeout=restante
                )

            # Sin datos: nunca 200 (NH-1).
            if cb_abierto or fuera_horario:
                # P3: CB abierto o fuera de horario -> 503 sin_datos, sin red.
                return JSONResponse(
                    status_code=503,
                    content=self._cuerpo_503(
                        codigo="sin_datos",
                        fuente=fuente,
                        razon=(
                            "circuit breaker abierto"
                            if cb_abierto
                            else "fuera de horario laboral o domingo"
                        ),
                        cache_expirado=False,
                    ),
                )

            # P4: intentar descarga del ERP con presupuesto absoluto.
            return await self._descargar_o_esperar_async(fuente, deadline, construir_fn)
        finally:
            self._EN_REQUEST_ASYNC.reset(tok)

    async def _render_respuesta(
        self, construir_fn, fuente: str = "general", timeout: float | None = None
    ) -> JSONResponse:
        """Construye y renderiza la respuesta 200 sin reevaluar la maquina.

        Se usa tras una descarga exitosa (P4) para devolver los datos frescos
        sin volver a pasar por _leer_async (evita recalcular el deadline y
        re-entrar en la maquina de estados). M1/F2: la espera está acotada por
        el tiempo restante del deadline; si se agota, 503 espera_agotada
        (nunca 504 ni 500).
        """
        try:
            if timeout is not None:
                resultado = await asyncio.wait_for(
                    asyncio.to_thread(construir_fn), timeout=timeout
                )
            else:
                resultado = await asyncio.to_thread(construir_fn)
        except asyncio.TimeoutError:
            return JSONResponse(
                status_code=503,
                content=self._cuerpo_503(
                    codigo="espera_agotada",
                    fuente=fuente,
                    razon="Presupuesto de respuesta agotado al serializar",
                    cache_expirado=False,
                ),
            )
        if isinstance(resultado, tuple):
            objeto, status = resultado
        else:
            objeto, status = resultado, 200

        # Serializacion fuera del event loop (P4-NB).
        def _render():
            resp = JSONResponse(
                status_code=status, content=jsonable_encoder(objeto)
            )
            resp.render(jsonable_encoder(objeto))
            return resp

        try:
            if timeout is not None:
                return await asyncio.wait_for(
                    asyncio.to_thread(_render), timeout=timeout
                )
            return await asyncio.to_thread(_render)
        except asyncio.TimeoutError:
            return JSONResponse(
                status_code=503,
                content=self._cuerpo_503(
                    codigo="espera_agotada",
                    fuente=fuente,
                    razon="Presupuesto de respuesta agotado al renderizar",
                    cache_expirado=False,
                ),
            )

    async def _descargar_o_esperar_async(
        self, fuente: str, deadline: float, construir_fn
    ) -> JSONResponse:
        owner = f"thread:{threading.get_ident()}:{fuente}"
        # Si se pidio "todas", se resuelven las fuentes reales faltantes para
        # no descargar solo "general". "_actualizar_desde_origen" nunca recibe
        # "todas".
        fuentes_reales = ("general", "sucursales") if fuente == "todas" else (fuente,)

        for f in fuentes_reales:
            hay, *_ = await asyncio.wait_for(
                asyncio.to_thread(self._estado_lectura, f),
                timeout=max(0.001, deadline - time.monotonic()),
            )
            if hay:
                continue  # Ya tiene datos, no hace falta descargar.

            token = self._tokens.intentar_adquirir(f, owner)

            if token is None:
                # PERDEDOR: otro hilo ya tiene el token de esta fuente. Espera
                # acotada por polling y, si aparece datos, NO descarga (M2):
                # sale con `continue` al for de fuentes sin tocar el ERP.
                while True:
                    # F7: _estado_lectura es O(1) en memoria (no I/O, no toma
                    # self._lock); llamarlo directo en el event loop evita
                    # saturar el threadpool con polling de perdedores.
                    hay, *_ = self._estado_lectura(f)
                    if hay:
                        break  # El ganador ya dejo datos: servir despues, sin descargar.
                    restante = deadline - time.monotonic()
                    if restante <= 0:
                        return JSONResponse(
                            status_code=503,
                            content=self._cuerpo_503(
                                codigo="espera_agotada",
                                fuente=f,
                                razon="Presupuesto de descarga agotado sin datos",
                                cache_expirado=False,
                            ),
                        )
                    await asyncio.sleep(min(0.1, restante))
                # Hay datos (los puso el ganador): no descargar, seguir con la
                # siguiente fuente pendiente.
                continue

            # GANADOR de esta fuente: descarga con el token ya adquirido (M3).
            exito = False
            try:
                restante = max(0.001, deadline - time.monotonic())
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(self._actualizar_desde_origen, f, token),
                        timeout=restante,
                    )
                    exito = True
                except asyncio.TimeoutError:
                    # El hilo sigue vivo y liberara el token en su propio
                    # finally cuando termine (F1: el request NO lo libera
                    # aqui para evitar doble release / fuga si el hilo
                    # tarda mas del presupuesto).
                    exito = False
            finally:
                pass  # el token lo libera siempre _actualizar_desde_origen (hilo)

        # Tras intentar todas las fuentes pendientes, servir lo que haya.
        if fuente == "todas":
            hay, *_ = await asyncio.to_thread(self._estado_lectura, "general")
            hay_suc, *_ = await asyncio.to_thread(self._estado_lectura, "sucursales")
            if hay or hay_suc:
                return await self._render_respuesta(
                    construir_fn,
                    fuente=fuente,
                    timeout=max(0.001, deadline - time.monotonic()),
                )
            return JSONResponse(
                status_code=503,
                content=self._cuerpo_503(
                    codigo="datos_no_disponible",
                    fuente="todas",
                    razon="La descarga desde el ERP no dejo datos disponibles",
                    cache_expirado=False,
                ),
            )

        # Fuente unica
        hay, *_ = await asyncio.to_thread(self._estado_lectura, fuente)
        if hay:
            return await self._render_respuesta(
                construir_fn,
                fuente=fuente,
                timeout=max(0.001, deadline - time.monotonic()),
            )
        # Para fuente unica, si no hay datos despues del intento, es porque el
        # presupuesto se agoto (timeout): devolver espera_agotada inmediatamente.
        return JSONResponse(
            status_code=503,
            content=self._cuerpo_503(
                codigo="espera_agotada",
                fuente=fuente,
                razon="Presupuesto de descarga agotado sin datos",
                cache_expirado=False,
            ),
        )

    # ── Endpoints de lectura async (N-1) ──────────────────────────────────

    async def obtener_stock_async(
        self,
        almacen: Optional[str] = None,
        busqueda: Optional[str] = None,
        linea: Optional[str] = None,
        grupo: Optional[str] = None,
        um: Optional[str] = None,
        categoria: Optional[str] = None,
        tipo: Optional[str] = None,
        fuente: str = "general",
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> JSONResponse:
        if almacen and fuente == "general":
            fuente = "todas"

        def construir():
            items = self._obtener_enriched_segun_fuente(fuente)
            return self._construir_respuesta(
                items,
                fuente,
                almacen,
                busqueda,
                linea,
                grupo,
                um,
                categoria,
                limit,
                offset,
                tipo=tipo,
            )

        return await self._leer_async(fuente, construir)

    async def obtener_skus_compactos_async(
        self, fuente: str = "general", solo_con_movimiento: bool = True
    ) -> JSONResponse:
        def construir():
            return self.obtener_skus_compactos(
                fuente=fuente, solo_con_movimiento=solo_con_movimiento
            )

        return await self._leer_async(fuente, construir)

    async def obtener_sku_enriched_async(
        self, sku: str, fuente: str = "general"
    ) -> JSONResponse:
        sku = sku.strip().upper()

        def construir():
            # Reusa la logica sincronica: si no hay datos, _refrescar_si_es_necesario
            # ya se encarga dentro del _leer_async (maquina de estados).
            item = self.obtener_sku_enriched(sku, fuente=fuente)
            if item is None:
                # SKU inexistente: 404 (NH-1: sin datos de stock ni catalogo -> no 200).
                return (None, 404)
            return item

        respuesta = await self._leer_async(fuente, construir)
        return respuesta

    async def obtener_resumen_async(self) -> JSONResponse:
        def construir():
            return self.obtener_resumen()

        return await self._leer_async("general", construir)

    async def obtener_health_async(self) -> HealthResponse:
        return await asyncio.to_thread(self.obtener_health)

    async def listar_almacenes_async(self, tipo: Optional[str] = None) -> JSONResponse:
        def construir():
            return self.listar_almacenes(tipo=tipo)

        return await self._leer_async("general", construir)

    async def listar_lineas_async(self) -> JSONResponse:
        def construir():
            return self.listar_lineas()

        return await self._leer_async("general", construir)

    async def listar_categorias_async(self) -> JSONResponse:
        def construir():
            return self.listar_categorias()

        return await self._leer_async("general", construir)


servicio_stock = ServicioStock()
