from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query

from app.models.schemas import (
    ItemStockEnriched,
    StockCompactResponse,
    StockEnrichedResponse,
)
from app.services.s1_service import servicio_stock

router = APIRouter(tags=["stock"])


@router.get(
    "/api/v1/stock",
    response_model=StockEnrichedResponse,
    summary="Listar stock de todos los productos",
    description="Obtiene el stock consolidado desde la fuente S1 (appweb.cipsa.com.pe). "
    "Acepta filtros opcionales, paginacion y categorizacion. "
    "Los campos enriquecidos (precio, ean, keywords, etc.) se completan cuando "
    "el catalogo maestro esta cargado; de lo contrario se retornan con valores por defecto.",
)
async def listar_stock(
    almacen: Optional[str] = Query(
        None, description="Filtrar por codigo de almacen (ej: VES, 40, 118)"
    ),
    search: Optional[str] = Query(
        None, description="Buscar por SKU o descripcion del producto"
    ),
    linea: Optional[str] = Query(
        None, description="Filtrar por linea de producto (ej: PELOTAS, FORROS)"
    ),
    grupo: Optional[str] = Query(
        None, description="Filtrar por grupo de producto (ej: NACIONAL, FOLDER)"
    ),
    um: Optional[str] = Query(
        None, description="Filtrar por unidad de medida (ej: UND, BST, KGR, CJA)"
    ),
    categoria: Optional[str] = Query(
        None, description="Filtrar por categoria de negocio (ej: VINIBALL, VINIFAN)"
    ),
    tipo: Optional[str] = Query(
        None, description="Filtrar por tipo de almacen: venta, mktd"
    ),
    fuente: Literal["general", "sucursales", "todas"] = Query(
        "general", description="Fuente de datos: general, sucursales, todas"
    ),
    limit: Optional[int] = Query(
        None, description="Maximo de items (paginacion). Ej: 100", ge=1, le=5000
    ),
    offset: int = Query(0, description="Items a saltar (paginacion). Ej: 100", ge=0),
):
    return await servicio_stock.obtener_stock_async(
        almacen=almacen,
        busqueda=search,
        linea=linea,
        grupo=grupo,
        um=um,
        categoria=categoria,
        tipo=tipo,
        fuente=fuente,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/api/v1/stock/skus",
    response_model=StockCompactResponse,
    summary="Universo de stock consolidado por SKU",
    description="Devuelve el universo de SKUs con stock o compromiso, consolidado por SKU "
    "(sin desglose por almacen) y con la ficha mínima: descripción, línea, grupo, tipo, "
    "familia, UM y categoría. Pensado para que g360-master-data arme el catálogo sin "
    "descargar el reporte completo. Debe declararse ANTES de /api/v1/stock/{sku}.",
)
async def listar_skus_compactos(
    fuente: Literal["general", "sucursales", "todas"] = Query(
        "general", description="Fuente de datos: general, sucursales, todas"
    ),
    solo_con_movimiento: bool = Query(
        True,
        description="Si es true, omite los SKUs sin stock y sin compromiso",
    ),
):
    return await servicio_stock.obtener_skus_compactos_async(
        fuente=fuente, solo_con_movimiento=solo_con_movimiento
    )


@router.get(
    "/api/v1/stock/{sku}",
    response_model=ItemStockEnriched,
    summary="Obtener detalle de un SKU",
    description="Busca un producto por su codigo SKU y devuelve su detalle "
    "con desglose por almacen. Los campos enriquecidos se completan cuando "
    "el catalogo maestro esta cargado.",
)
async def obtener_sku(
    sku: str,
    fuente: Literal["general", "sucursales", "todas"] = Query(
        "general",
        description="Fuente de datos: general, sucursales, todas",
    ),
):
    return await servicio_stock.obtener_sku_enriched_async(sku.strip().upper(), fuente=fuente)


@router.get(
    "/api/v1/almacenes",
    summary="Listar almacenes disponibles",
    description="Devuelve la lista de codigos de almacen con la cantidad "
    "de SKU que tienen stock registrado en cada uno. Opcionalmente filtra por tipo: venta, mktd o todas.",
)
async def listar_almacenes(
    tipo: Optional[str] = Query(
        None, description="Filtrar por tipo: venta, mktd, todas"
    ),
):
    return await servicio_stock.listar_almacenes_async(tipo=tipo)


@router.get(
    "/api/v1/lineas",
    summary="Listar lineas de producto disponibles",
    description="Devuelve la lista de lineas de producto con la cantidad "
    "de SKU registrados en cada una (solamente disponible en formato completo).",
)
async def listar_lineas():
    return await servicio_stock.listar_lineas_async()


@router.get(
    "/api/v1/categorias",
    summary="Listar categorias de negocio",
    description="Devuelve la lista de categorias de negocio con las lineas "
    "que las componen y la cantidad de SKU en cada una.",
)
async def listar_categorias():
    return await servicio_stock.listar_categorias_async()
