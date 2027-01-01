# g360-stock-api

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="logotypes/logo-g360-light.svg">
  <img alt="G360 Stock API" height="64" src="logotypes/logo-g360-dark.svg">
</picture>

> API REST para datos de stock. Procesa reportes desde la fuente del cliente, los transforma y sirve enriquecidos con catálogo maestro.

[![Version](https://img.shields.io/badge/version-1.8.0-blue)](https://github.com)
[![Skill](https://img.shields.io/badge/skill-cipsa-green)](https://github.com/carloscus/g360-cli)
[![Python](https://img.shields.io/badge/python-3.10+-blue)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-green)](https://fastapi.tiangolo.com/)

## ¿Cómo está organizado el proyecto?

```mermaid
flowchart TD
    ERP["Fuente de datos<br/>XLS General + Sucursales"]
    MASTER["g360-master-data<br/>catalogo_productos.json"]

    subgraph API["g360-stock-api"]
        CACHE1["stock_cache.json<br/>general: VES, 40, 92..."]
        CACHE2["stock_cache_sucursales.json<br/>S1, S2, S3..."]
        CAT_CACHE["catalog_cache.json<br/>3550 SKUs"]
        ENRICH["enriquecimiento<br/>al cachear, no por request"]
        MERGE["_merge_items_por_sku<br/>sin duplicados"]
    end

    ERP --> CACHE1
    ERP --> CACHE2
    MASTER -->|auto-download| CAT_CACHE
    CACHE1 --> ENRICH
    CACHE2 --> ENRICH
    CAT_CACHE --> ENRICH
    ENRICH --> MERGE

    subgraph ENDPOINTS["Endpoints REST"]
        STOCK["GET /api/v1/stock"]
        COMPACTO["GET /api/v1/stock/skus"]
        SKU["GET /api/v1/stock/{sku}"]
        ALM["GET /api/v1/almacenes"]
        RESUMEN["GET /api/v1/resumen"]
        CAT["GET /api/v1/catalog"]
    end

    MERGE --> STOCK
    MERGE --> COMPACTO
    MERGE --> SKU
    CACHE1 --> ALM
    CACHE2 --> ALM
    CACHE1 --> RESUMEN
    CAT_CACHE --> CAT
```

## Tabla de Contenidos

- [Descripción](#descripción)
- [Arquitectura](#arquitectura)
- [Endpoints](#endpoints)
- [Guía rápida](#guía-rápida)
- [Protecciones](#protecciones)
- [Tipos de almacén](#tipos-de-almacén)
- [Fuentes de datos](#fuentes-de-datos)
- [Catálogo maestro](#catálogo-maestro)
- [Contrato de datos y trazabilidad](#contrato-de-datos-y-trazabilidad)
- [Cache](#cache)
- [Configuración](#configuración)
- [Desarrollo](#desarrollo)
- [Deploy en Render](#deploy-en-render)
- [Ecosistema G360](#ecosistema-g360)

---

## Descripción

API REST que consume los reportes de stock desde la fuente del cliente (ERP), los descarga, parsea y sirve como JSON estructurado. Combina dos fuentes (general + sucursales) y las enriquece con el catálogo maestro de productos.

**Tipo**: API REST / Backend  
**Runtime**: Python 3.10+ / FastAPI / Uvicorn  
**Uso**: Frontend estático (GitHub Pages) + app interno CIPSA

---

## Arquitectura

```mermaid
sequenceDiagram
    participant FE as Frontend CIPSA
    participant API as g360-stock-api
    participant SOURCE as Fuente de datos del cliente
    participant GH as GitHub (master-data)

    FE->>API: GET /stock?almacen=S5
    API->>API: _refrescar_si_es_necesario()
    alt Cache vigente (< TTL: 4h general / 24h sucursales)
        API-->>FE: Datos enriquecidos (cache)
    else Cache vencido + horario valido (L-S 7:00-22:59 Lima)
        API-->>FE: Cache vencido (cache_expirado=true), ~2 ms
        API->>API: Descarga XLS en background (1x, turnstile + token)
    else Cache vencido + fuera de horario / domingo
        API-->>FE: Cache viejo (cache_expirado=true), sin red
    else Sin datos (maquina P1-P5)
        API-->>FE: 503 estructurado (codigo, detail, razon, fuente)
    end

    Note over API,GH: Catálogo auto-refresh cada 6h (3 intentos + cooldown anti-storm)
    API->>GH: GET catalogo_productos.json
    GH-->>API: JSON catálogo
    API->>API: Re-enriquecer items
```

---

## Endpoints

| Método | Ruta | Descripción |
|--------|------|-------------|
| `GET` | `/api/v1/health` | Estado del servicio y cache |
| `GET` | `/api/v1/stock` | Listar stock completo con filtros (enriquecido) |
| `GET` | `/api/v1/stock/skus` | Universo consolidado por SKU, **sin** desglose por almacén (para master-data) |
| `GET` | `/api/v1/stock/{sku}` | Detalle de un SKU con desglose por almacén |
| `GET` | `/api/v1/almacenes` | Lista de almacenes disponibles |
| `GET` | `/api/v1/lineas` | Lista de líneas de producto |
| `GET` | `/api/v1/categorias` | Categorías de negocio con líneas |
| `GET` | `/api/v1/resumen` | Resumen y KPIs del stock |
| `POST` | `/api/v1/upload/stock` | Subir archivo XLS manualmente |
| `POST` | `/api/v1/upload/catalog` | Subir catálogo maestro JSON |
| `GET` | `/api/v1/catalog` | Lista del catálogo maestro (sin stock) |
| `GET` | `/api/v1/catalog/health` | Estado del catálogo cargado |

> **SKUs sin stock aún**: si el SKU existe en el catálogo maestro pero no aparece en el reporte (ingreso futuro), `/stock/{sku}` responde **200** con `sin_stock: true` y `almacenes: []`. Obtener **404** significa que el SKU no existe ni en el reporte ni en el catálogo.

### Parámetros de GET /api/v1/stock/skus

| Parámetro | Tipo | Default | Descripción |
|-----------|------|---------|-------------|
| `fuente` | `general`\|`sucursales`\|`todas` | `general` | `general`, `sucursales`, `todas` (validado; cualquier otro valor devuelve 422) |
| `solo_con_movimiento` | bool | `true` | Omite SKUs sin stock y sin compromiso |

Devuelve, por SKU: `descripcion`, `um`, `um_nombre`, `linea`, `linea_id`, `grupo`,
`grupo_id`, `tipo`, `tipo_id`, `familia`, `familia_id`, `categoria`,
`categoria_venta`, `stock`, `predespacho`, `disponible` y `sin_catalogo`. El
payload es ~8 veces más chico que `/stock` (el mismo SKU no se repite por
almacén).

### Flags de negocio

`/stock`, `/stock/skus` y `/catalog` exponen los flags que publica
`g360-master-data` v3.6.0:

| Flag | Significado |
|------|-------------|
| `categoria_venta` | `VINIBALL` / `VINIFAN` / `REPRESENTADAS` o `REVISION_VENTA` |
| `en_guia` | Está curado en la guía SKU_BX |
| `compromiso` | Tenía predespacho al generar el catálogo |
| `cotizable` | `precio > 0` |
| `por_activar` | Está publicado pero sin precio (complementario de `cotizable`) |
| `vigente` | El ERP no lo marca descontinuado |
| `origen` | `erp` o `s1` (fuente de la ficha comercial) |
| `derivado_de` | Siempre vacío (reservado por compatibilidad; el API lo ignora) |
| `revision` | Badge calculado: `sin_catalogo` → `por_activar` → `revision_venta` → `descontinuado` → `compromiso` → `""` |

> El catálogo es el **allowlist** del API: un SKU con stock que no esté
> publicado aparece como `sin_catalogo` (sin precio, peso ni caja) y con
> `revision="sin_catalogo"`.

### Parámetros de GET /api/v1/stock

| Parámetro | Tipo | Ejemplo | Descripción |
|-----------|------|---------|-------------|
| `almacen` | string | `VES`, `40`, `S5` | Filtrar por código (auto-detecta fuente=todas si es S*) |
| `search` | string | `CRACKCITO` | Buscar por SKU o descripción |
| `linea` | string | `01`, `PELOTAS` | Filtrar por línea (tolerante: ID o nombre) |
| `grupo` | string | `NACIONAL` | Filtrar por grupo |
| `categoria` | string | `VINIBALL` | Filtrar por categoría de negocio |
| `tipo` | string | `venta`, `mktd` | Filtrar por tipo de almacén |
| `um` | string | `UND`, `KGR` | Filtrar por unidad de medida |
| `fuente` | `general`\|`sucursales`\|`todas` | `general`, `sucursales`, `todas` | Fuente de datos (default: general; validado, 422 si otro valor) |
| `limit` | int | `100` | Máximo de items (max 5000) |
| `offset` | int | `100` | Paginación |

---

## Guía rápida

### Auto-detección inteligente

```
GET /api/v1/stock?almacen=S5     → fuente=todas automáticamente
GET /api/v1/stock/77145          → mergea almacenes si existe en sucursales
GET /api/v1/stock?linea=ARCHIVO  → busca "78 - ARCHIVO" o "ARCHIVO"
```

### Ejemplos típicos

```bash
# Ver todos los SKUs en VES
GET /api/v1/stock?almacen=VES&limit=20

# Sucursales con stock de pintura
GET /api/v1/stock?fuente=sucursales&categoria=VINIFAN&linea=PINTURA

# Marketing + sucursales combinados
GET /api/v1/stock?tipo=mktd

# Detalle completo de SKU
GET /api/v1/stock/011019?fuente=todas

# Universo consolidado (una fila por SKU, sin almacenes)
GET /api/v1/stock/skus?fuente=todas&solo_con_movimiento=true

# Resumen ejecutivo
GET /api/v1/resumen

# Estado del servicio
GET /api/v1/health
```

---

## Protecciones

| Capa | Qué hace | Qué previene |
|------|----------|--------------|
| **Rate limiting** | Doble capa: 60 req/min por IP + tope global 150/min (`/health` y docs exentas) | Saturación, abuso, costos de Render |
| **Request timeout** | 30s max, devuelve 504 | Requests colgados |
| **Reintentos con backoff** | Descargas con reintentos automáticos (red/timeout/5xx) + backoff progresivo (catálogo: 3 intentos; XLS: 4) | Fallos transitorios de red/ERP |
| **Circuit breaker** | 3 fallos → pausa 5 min | Caída en cascada |
| **Cache stale** | Sirve datos viejos si la fuente cae | Respuestas vacías |
| **XLS size limit** | 5MB max por descarga y por upload (413) | Memoria agotada |
| **Thread-safe lock** | 1 descarga por fuente a la vez | Duplicados |
| **CORS** | Orígenes configurables | Acceso no autorizado |
| **API Key** | Header X-API-Key requerido (`/api/v1/health` público para Render) | Acceso sin auth |
| **GZip** | Compresión automática >500 bytes | Ancho de banda |
| **Request logging** | method, path, status, elapsed, IP | Trazabilidad |

### Circuit breaker en detalle

```
Request → Cache vencido + horario válido
  → Intenta descargar de la fuente
  → Falla (timeout, 500, red)
    → Reintenta con backoff (2-6s)
  → Si sigue fallando → _cb_fallos += 1

3 fallos consecutivos:
  → Circuito ABIERTO por 5 minutos
  → No intenta descargar, sirve cache vencido

Después de 5 min:
  → Circuito se CIERRA
  → Siguiente request intenta descargar de nuevo
```

---

## Tipos de almacén

| Tipo | Almacenes |
|------|-----------|
| `venta` | VES, 40, 92, 106, 121, 122, 129 |
| `mktd` | 118, S1, S2, S3, S5, S6, S9, S11, S13, S14, S15, S16, S17 |

## Nombres de almacenes

Los nombres descriptivos de almacenes vienen del **catálogo maestro** (`metadata.almacenes.nombres`). Si un almacén no tiene nombre en el catálogo, se muestra el ID como fallback.

| ID | Nombre |
|----|--------|
| `VES` | CENTRO LOGISTICO VES |
| `40` | ALMACEN PROD. TERMINADOS |
| `118` | ALMACEN MARKETING |
| `S1` | ALMACEN SUCURSAL TRUJILLO |
| `S11` | ALMACEN SUCURSAL CAJAMARCA |
| `S13` | ALMACEN SUCURSAL PUCALLPA |
| `S5` | ALMACEN SUCURSAL HUANCAYO |
| ... | ... (ver catálogo maestro completo) |

Para agregar o modificar nombres, editar `config/almacenes.json` en `g360-master-data` y regenerar el catálogo.

---

## Fuentes de datos

| Fuente | Parámetros | Almacenes | Cache |
|--------|-----------|-----------|-------|
| `general` | Ver config en Render | VES, 40, 92, 106, 121, 122, 129, 118 | `data/stock_cache.json` |
| `sucursales` | Ver config en Render | S1, S2, S3, S5, S6, S9, S11, S13, S14, S15, S16, S17 | `data/stock_cache_sucursales.json` |
| `todas` | ambas | ambos, mergeados por SKU sin duplicados | ambas |

---

## Catálogo maestro

Cargado desde `g360-master-data` (JSON en GitHub):

> **Desambiguación de líneas:** cuando el ERP trae un nombre de línea que
> designa a más de una línea (ej. `ACCESORIOS` = líneas 79 y CD), el API
> confía en el `linea_codigo` publicado por el catálogo, NO resuelve por nombre.
> El catálogo expone `categorias_por_linea` y `lineas_grupo_a_codigo` en su
> metadata para que los consumidores no dupliquen la lógica.
>
> **Líneas Crayola:** los SKUs con prefijo `C` (CA/CB/CC/CD/CE/CF) viven en
> líneas propias dentro de REPRESENTADAS; las líneas ERP genéricas (72, 76, 77,
> 79) quedan 100% VINIFAN sin contaminación cruzada.
- **`/api/v1/upload/catalog`** — subir archivo JSON manualmente
- **Auto-carga** — al iniciar, si no hay catálogo en disco, descarga desde GitHub
- **Auto-refresh** — cuando TTL expira (6h), refresca automáticamente desde GitHub (cooldown anti-storm: tras 2 fallos consecutivos espera 5 min sin reintentar; la lectura nunca se bloquea por la red)
- **Reintentos** — 3 intentos con backoff (2s, 4s) ante errores de red/timeout/5xx del servidor GitHub; los errores 4xx no se reintentan
- **TTL** — 6 horas (21600s)

Campos usados: `sku`, `linea`, `linea_nombre`, `linea_codigo` (origen preferido de `linea_id`; sin él cae al código del reporte o al prefijo del SKU), `grupo`, `grupo_id`, `tipo`, `tipo_id`, `familia`, `familia_id`, `categoria`, `categoria_venta`, `um`, `um_nombre`, `ean13`, `ean14`, `un_bx`, `peso_kg`, `precio`, `keywords`, `nombre_corto`, `descontinuado`, y los flags `en_guia`, `compromiso`, `cotizable`, `por_activar`, `vigente`, `origen`, `derivado_de` (el reporter usa `descontinuado` para el badge "Descontinuado"/"Últimas unidades"). La UM se integra desde KARDEX_BASE.xlsx (97.9% cobertura).

---

## Contrato de datos y trazabilidad

### Fuente de verdad

| Dominio | Fuente canónica | Qué aporta | Qué NO aporta |
|---------|-----------------|------------|---------------|
| Catálogo / taxonomía / ficha comercial | `g360-master-data` → `output/catalogo_productos.json` | `sku`, `linea/linea_codigo/linea_nombre`, `grupo/tipo/familia` + IDs, `categoria`, `categoria_venta`, `um`, `un_bx`, `peso_kg`, `precio`, EAN, keywords, flags (`en_guia`, `cotizable`, `por_activar`, `vigente`, `descontinuado`, `origen`, `derivado_de`) | Stock en tiempo real por almacén |
| Stock operativo | S1/appweb (XLS general/sucursales) | `stock`, `predespacho`, `disponible`, almacenes, UM reportada, descripción/linea/grupo/tipo/familia del reporte | Precio, peso, caja, EAN maestro, allowlist comercial |
| Integración / respuesta API | `g360-stock-api` | Merge, enriquecimiento, `sin_catalogo`, `sin_stock`, `revision`, normalización, cache/TTL, metadata de traza | No inventa catálogo; no publica ficha comercial completa fuera del allowlist |

### Semántica de respuesta

| Caso | Endpoint | Respuesta | Significado |
|------|----------|-----------|-------------|
| SKU en reporte y/o catálogo, con ficha | `/api/v1/stock/{sku}` | `200`, `sin_stock=false` | SKU con stock/reportado; puede estar enriquecido o `sin_catalogo=true` |
| SKU en catálogo pero ausente en reporte | `/api/v1/stock/{sku}` | `200`, `sin_stock=true`, `almacenes=[]` | Producto vigente/publicado, aún sin stock en reporte |
| SKU con stock pero fuera de catálogo | `/stock`, `/stock/{sku}` | `200`, `sin_catalogo=true` | Existe en reporte, pero no está en allowlist del catálogo maestro; no se asume precio/peso/caja |
| SKU inexistente en reporte y catálogo | `/api/v1/stock/{sku}` | `404` | No existe para el API |
| Cache vencido servido | `/stock*` | `200`, `metadata.cache_expirado=true` | Se sirvió último cache válido por TTL/falla/circuito/fuera de horario |
| Sin datos (sin cache y sin descarga disponible) | `/stock*`, `/resumen`, `/almacenes`, `/lineas`, `/categorias`, `/stock/{sku}` | `503`, `codigo` (`sin_datos` / `datos_no_disponible` / `espera_agotada` / `parseo_fallido` / `turno_no_adquirido` / `descarga_fallida`) | No hay datos que servir: nunca 200 vacío |
| Health siempre rápido | `/api/v1/health` | `200` | Nunca responde 503; no usa la máquina de estados ni toca el ERP |

### Trazabilidad

| Campo | Dónde | Propósito |
|-------|-------|-----------|
| `origen` | item/catalog | Fuente de ficha comercial: `erp` o `s1` |
| `derivado_de` | item/catalog | SKU base cuando aplica derivado (compatibilidad/traza) |
| `stock_snapshot` | `/api/v1/catalog` | Stock S1 al generar el catálogo (trazabilidad, no tiempo real) |
| `predespacho_snapshot` | `/api/v1/catalog` | Compromiso S1 al generar el catálogo (trazabilidad) |
| `metadata.generated_at` | `/api/v1/catalog` | Fecha de generación/carga del catálogo |
| `metadata.categorias_por_linea` | `/api/v1/catalog` | Taxonomía línea(código)→categoría publicada por master-data |
| `metadata.lineas_nombre_a_codigo` | `/api/v1/catalog` | Mapa nombre→código publicado por master-data |
| `revision` | `/stock`, `/stock/skus` | Badge calculado: `sin_catalogo` → `por_activar` → `revision_venta` → `descontinuado` → `compromiso` → `""` |

### Contrato de `/api/v1/catalog`

- Devuelve **catálogo maestro publicado**, sin almacenes y sin stock en tiempo real.
- Incluye metadata de taxonomía para que consumidores no dupliquen reglas locales.
- `stock_snapshot`/`predespacho_snapshot` son **trazabilidad de generación**, no sustituyen `/api/v1/stock`.
- El catálogo es **allowlist**: si un SKU no está publicado, el API puede reportarlo como `sin_catalogo`, pero no debe exponerlo como ficha comercial completa.

## Cache

Archivos en `data/`:
- `stock_cache.json` — fuente general
- `stock_cache_sucursales.json` — fuente sucursales
- `catalog_cache.json` — catálogo maestro

Backup rotativo (`.bak`) si el principal se corrompe. Los items se enriquecen **al cachear**, no por request.

### Reglas de refresco

1. **Sin cache** → se intenta la descarga (ganador por token con `owner`+`generation`, deadline/presupuesto absoluto). Si hay otro refresh en curso, el request espera acotado por el deadline y responde **503** (`espera_agotada`) si no hay datos al agotarse. Nunca se responde 200 vacío.
2. **Cache vigente** (< TTL) → sirve directo
3. **Cache vencido + horario válido** (L-S 7:00–22:59 Lima) → **se sirve el
   cache vencido** (`cache_expirado=true`) y la descarga corre **en background**
4. **Cache vencido + fuera de horario** → sirve cache vencido (`cache_expirado=true`)
5. **Descarga falla + hay cache** → sirve cache vencido, reintenta en ~10 min
6. **Descarga con errores transitorios** → red/timeout/5xx se reintentan con backoff (2–8s) antes de dar el fallo por definitivo

La descarga al ERP está serializada por un **turnstile global** con desfase
0,2 s entre fuentes (el ERP no tolera dos descargas simultáneas). Cada token
de fuente lleva `owner`+`generation` con umbral de huérfano de 600 s: un hilo
que muere con el token no bloquea para siempre.

El TTL es **por fuente**: `S1_CACHE_TTL_SEGUNDOS` (4 h) para la general, que
consume `/stock`, y `S1_CACHE_TTL_SUCURSALES_SEGUNDOS` (24 h) para la de
sucursales, que solo alimenta `/almacenes` y `/resumen`.

El refresh en background existe porque la descarga del ERP tarda ~8,3 s desde
Render: medido en producción, el request que la disparaba pagaba esa espera
entera (10,2 s y 11,7 s observados). Con el refresh en background el request
responde en ~2 ms con el cache vencido y el ERP se actualiza igual. **Sin
cache nunca se sirve 200 vacío**: se usa la máquina de estados con presupuesto
absoluto (`S1_REQUEST_TIMEOUT * 5/6`, p.ej. 25 s con timeout 30 s) y se devuelve
**503** antes del middleware, nunca **504** por este camino. `S1_REQUEST_TIMEOUT`
debe ser >= 5 s (se valida al arrancar, `ValueError` si no).

Con un TTL de 4 h/24 h, las descargas al ERP bajan de **192 a 4 por día**
(contando 16 h de horario laboral).

#### Restricciones del ERP (medidas, no supuestas)

El ERP es una app ASP.NET/IIS 7.5 con estado de sesion. Dos consecuencias
verificadas contra produccion:

- **No tolera dos descargas simultaneas.** Con dos requests en paralelo, una
  responde **HTTP 500** con una pagina HTML de 2.835 bytes (no es el XLS).
  Medido: **7 de 15 rondas (47%)** fallaron en paralelo, contra **0 de 20**
  secuencial. No depende de la URL: falla tambien con el mismo reporte dos
  veces, porque el problema es la sesion del servidor.
- **Un desfasaje de 0,2 s entre las dos descargas lo evita**: 0 fallos de 10.
  Con 0,3 s el tiempo total baja de 9,90 s (secuencial) a 5,94 s, con 0
  fallos.

Por eso las dos fuentes se descargan **secuencialmente**. No es una decision
estetica: hacerlo en paralelo sin desfasaje rompe la mitad de las veces.

#### Que se midio y que se descarto

Medido contra el ERP real:

| Escenario | Resultado |
|---|---|
| Descarga `general` | 5,73 s (897 KB) |
| Descarga `sucursales` | 4,17 s (1,1 MB) |
| Ambas secuenciales | 9,90 s |
| Ambas en paralelo (sin desfasaje) | 5,92 s, **47% de HTTP 500** |
| Ambas en paralelo (desfasaje 0,3 s) | 5,94 s, 0 fallos |
| Parseo del XLS | 0,25-1,13 s |
| Transformacion + enriquecimiento | 0,14-0,26 s |

El **84% del refresh es la descarga**, no el CPU. Por eso el arreglo de raiz,
si toca al refresh, apunta a reducir la dependencia del ERP y no a hacer el
proceso asincrono.

Se evaluo y **se descarto** (variante experimental de medicion antigua) precargar el stock en background al arrancar con un `await` que bloqueara el lifespan: eso habria bloqueado el healthcheck de Render. La precarga actual usa `asyncio.create_task` (ver "Arranque en frio"), con lo que no bloquea el arranque ni el healthcheck.
---

## Configuración

Variables de entorno (prefix `S1_`):

### Fuentes de datos

| Variable | Default | Descripción |
|----------|---------|-------------|
| `S1_SOURCE1_URL` | URL appweb | Fuente general |
| `S1_SOURCE2_URL` | URL appweb | Fuente sucursales |
| `S1_CACHE_TTL_SEGUNDOS` | `14400` | TTL del cache general (4 h): lo consume `/stock` |
| `S1_CACHE_TTL_SUCURSALES_SEGUNDOS` | `86400` | TTL del cache de sucursales (24 h): solo lo usan `/almacenes` y `/resumen` |
| `S1_CACHE_RUTA` | `data/stock_cache.json` | Cache general |
| `S1_CACHE_RUTA2` | `data/stock_cache_sucursales.json` | Cache sucursales |
| `S1_CATALOGO_RUTA` | `data/catalog_cache.json` | Cache catálogo |
| `S1_CATALOGO_TTL_SEGUNDOS` | `21600` | TTL del catálogo (6 horas) |
| `S1_CATALOGO_RAW_URL` | URL GitHub | Fuente remota del catálogo |
| `S1_CATALOGO_MAX_BYTES` | `33554432` | Tope del JSON de catálogo (32 MB), independiente del XLS |
| `S1_LOG_NIVEL` | `INFO` | Nivel de log de la app. `INFO` incluye la latencia por request y la duración de cada refresco de cache |
| `S1_PUERTO` | `8000` | Puerto del servidor |

### Seguridad y protecciones

| Variable | Default | Descripción |
|----------|---------|-------------|
| `S1_API_KEY` | `""` | API Key administrativa. **Setear en Render** |
| `S1_READ_API_KEY` | `""` | API Key de lectura para frontend (`/health` es público para healthcheck) |
| `S1_RATE_LIMIT` | `60/minute` | Rate limiting por IP (middleware propio; `/api/v1/health` exenta) |
| `S1_GLOBAL_RATE_LIMIT` | `150/minute` | Tope global de requests (todas las IPs sumadas). Determinista incluso si el proxy rota la IP percibida |
| `S1_CATALOGO_REFRESH_MAX_FALLOS` | `2` | Fallos consecutivos de auto-refresh del catálogo antes de abrir cooldown |
| `S1_CATALOGO_REFRESH_COOLDOWN_SEG` | `300` | Segundos sin reintentar refresh del catálogo tras fallos (anti-storm) |
| `S1_REQUEST_TIMEOUT` | `30` | Timeout en segundos. Debe ser >= 5 s (se valida al arrancar); deriva el
   presupuesto absoluto de descarga (`request_timeout * 5/6`, p.ej. 25 s con
   30 s) para que nunca haya 504 por este camino |
| `S1_CORS_ORIGINS` | `https://carloscus.github.io,http://localhost:3000,http://localhost:5173` | Orígenes CORS permitidos |

### Límites y rendimiento

| Variable | Default | Descripción |
|----------|---------|-------------|
| `S1_XLS_MAX_BYTES` | `5242880` | Máximo tamaño de XLS/JSON (5 MB) en descargas y uploads |
| `S1_CIRCUIT_BREAKER_MAX_FALLOS` | `3` | Fallos antes de abrir circuito |
| `S1_CIRCUIT_BREAKER_RESET_SEG` | `300` | Segundos para resetear circuito |

### Arranque en frio

El disco de Render es efimero: cada reinicio del dyno (deploy o spindown)
pierde el cache. Sin mas, el primer request tras el reinicio descarga del
ERP de forma sincrona y se observaron **504 Gateway Timeout** cuando la
descarga tardaba 38s (el timeout del middleware es 60s).

Por eso el servicio **precarga el stock en background al arrancar**: la
descarga se adelanta al arranque y ningun request la espera. El arranque no
se bloquea (el healthcheck de Render tiene que responder rapido) y el request
que llegue durante la precarga ve el token tomado, espera acotado por el
deadline y, si al agotarse no hay datos, responde **503** (`espera_agotada`)
sin disparar una descarga duplicada.

Medido: con la precarga lista, el primer request responde en **0,010 s**;
sin ella, en **8,94 s**.

### Plan gratuito (Render Free)

- El servicio corre en **plan Free** (512 MB RAM, 5 GB bandwidth/mes).
- **RAM medido: ~127 MB** con los dos reportes de S1 parseados y el catálogo
  maestro completo (3.622 SKUs) en memoria: 25% del límite. El desglose
  aproximado es 92 MB de intérprete + dependencias, 20 MB por los reportes de
  stock y 10 MB por el catálogo.
- El disco es efimero: los caches (`data/*.json`) se regeneran al arrancar desde GitHub/S1.
- El free tier duerme tras inactividad. `stock_cipsa.yaml` incluye un cron `stock-ping` cada 14 min que hace `GET /api/v1/health` para evitar cold starts.
- `GET /api/v1/health` es publico (sin API key) para que Render healthcheck y el cron funcionen.

#### Presupuesto de bandwidth

El quota mensual de 5 GB se consume con el **trafico de la API**, no con las
descargas al ERP (esas salen de Render hacia `appweb.cipsa.com.pe`).

| Consulta | Peso por request | Polling | GB/mes |
|---|---|---|---|
| `/api/v1/stock?limit=50` | 44 KB | cada 60 s | 1,8 GB |
| `/api/v1/stock?limit=50` | 44 KB | cada 30 s | 3,6 GB |
| `/api/v1/stock?limit=50` | 44 KB | cada 10 s | **10,8 GB (excede)** |
| `/api/v1/catalog` | 2,5 MB | por render | 0,4 GB con 1 carga/dia |

Reglas practicas para no agotar el quota:

- Un front que polea `/stock` no deberia bajar de **30 s** entre llamadas.
- `/api/v1/catalog` pesa 2,5 MB: pedirlo en cada render de pagina es la via
  mas rapida de agotar el quota. Conviene cachearlo en el cliente.
- `GET /api/v1/stock` **sin `limit`** devuelve ~2 MB; usar `limit` siempre.

#### Versionado de dependencias en el deploy

`requirements.txt` declara rangos y `requirements.lock` fija las 36 versiones
exactas que se testean (fastapi 0.162.0, pydantic 2.14.1, starlette 1.9.0,
httpx 0.28.1...). El comando de verificacion **y** el `buildCommand` del
blueprint de Render instalan desde el lock, asi que el deploy corre las mismas
versiones que los tests. El blueprint tambien fija `pythonVersion: 3.13`, la
version con la que se genero el lock: sin ella, un build futuro podria usar
un interpreter incompatible con los wheels compilados (`pydantic-core`,
`httptools`).

Al cambiar dependencias: actualizar `requirements.txt` **y** regenerar el lock,
para que ambas vias instalen lo mismo.

#### Latencia

| Camino | Latencia |
|---|---|
| Cache vigente | 16-42 ms |
| Cache vencido, dentro de horario laboral (L-S 7:00-22:59 Lima) | ~2 ms (se sirve cache vencido con cache_expirado=true; el refresh corre en background, no lo espera el request) |
| Cache vencido, fuera de horario | ~20 ms (se sirve el cache vencido) |
| Cold start (el dyno dormio) | ~10-15 s (lifespan + catalogo) |

El refresh se dispara en background (create_task) y no bloquea el request: el request responde ~2 ms con el cache vencido. El turnstile global con token+generation garantiza que **solo un request/hilo** dispare la descarga al ERP; el resto espera acotado por el deadline y, si se agota, responde 503 (nunca 504).

---

## Desarrollo

```bash
pip install -r requirements.lock
uvicorn app.main:app --reload --port 8000
```

Documentación interactiva en `http://localhost:8000/docs`.

### Tests

El comando de verificacion del repo es `pytest` (instalacion previa con
`pip install -r requirements.lock`):

```bash
pytest
```

Corre **sin red**: los tests no salen a S1 ni al catalogo remoto, usan los
fixtures versionados. Verificado bloqueando toda conexion que no sea
loopback y con `data/` vacio: la suite completa pasa en verde. Ningun test se
saltea: si un fixture falta, la suite falla en rojo.

> La app **si** accede a la red en produccion (auto-carga el catalogo desde
> GitHub porque el disco de Render es efimero). Lo que es offline es la suite.

#### Fixture de stock

`tests/samples/REPT_STOCK_SAMPLE.xls` es el reporte **general** de S1
(`parametroX2=0`) del 02/12/2026: 5.148 filas, 3.339 pares SKU/almacén,
8 almacenes (106, 118, 121, 122, 129, 40, 92, VES) y taxonomía completa
(LINEA/GRUPO/TIPO/FAMILIA). Lo consumen `tests/test_api.py` y
`tests/test_parsers.py`.

`tests/samples/REPT_STOCK_SUCURSALES.xls` es el reporte de **sucursales**
(`parametroX2=1`) del mismo día: 5.863 filas, 4.900 pares SKU/almacén y
12 sucursales (S1, S2, S3, S5, S6, S9, S11, S13, S14, S15, S16, S17).

Los dos hacen falta: `/api/v1/almacenes`, `/api/v1/resumen` y
`/api/v1/stock/{sku}` consultan el reporte de sucursales, y si el cache está
vacío la app intenta descargarlo del ERP. Con un solo fixture, la suite
dependería de la red.

Para regenerarlos hay que bajar los reportes de la URL configurada en
`S1_SOURCE1_URL` con `parametroX2=0` (general) y `parametroX2=1`
(sucursales) — `""` es un tercer valor que devuelve el reporte sin
taxonomía — y copiarlos a `tests/samples/` **sin re-guardarlos**: abrirlo
con Excel rompe las celdas combinadas y el encabezado deja de estar en la
fila 10. Deben cumplir: encabezado en la fila 10 (`ARTICULO`, `ALMACEN`,
`UM`, `STOCK`, `PREDESPACHO`), el SKU `011019`, alguna descripción con
`FUTBOL` y una fila `TOTAL` al final.

El ERP no garantiza el orden de las filas: dos descargas del mismo reporte
pueden tener distinto SHA256 y el mismo contenido.

> Contiene **datos reales de negocio** (SKUs, almacenes, cantidades). Está
> commiteado por decisión explícita del equipo para que `git clone` + `pytest`
> sea autosuficiente.

#### Fixture de catálogo

`tests/fixtures/catalogo_productos.json` es un recorte de 8 productos del
catálogo maestro de `g360-master-data` (v3.8.0), con la metadata que la API
lee de verdad (`categorias_por_linea`, `lineas_nombre_a_codigo`,
`categorias_venta` y `almacenes.nombres` recortado a los 8 almacenes del
reporte) y sin el lastre que nadie consume (`universo_skus`,
`universo_stock`, `estadisticas`, `fuentes`, etc.).

Los 8 SKUs (011019, 33301, 40883, 78340, 79025, 79103, 79104, 79109) están
también en el fixture de stock, así que el enriquecimiento de `/stock` se
verifica de punta a punta: `GET /api/v1/stock?search=011019` devuelve
`un_bx=60` y `precio=9.16`.

Se regenera recortando el `catalogo_productos.json` del maestro y ajustando
`metadata.total_productos` al tamaño real del recorte.

---

## Deploy en Render

El repositorio incluye `stock_cipsa.yaml` (Blueprints). Pasos:

1. Crear repositorio en GitHub y subir el proyecto
2. Render Dashboard → New → Blueprint → seleccionar repositorio
3. Render detecta `stock_cipsa.yaml` y configura automáticamente
4. Configurar variables de entorno en Render Dashboard:
   - `S1_API_KEY` → clave administrativa
   - `S1_READ_API_KEY` → clave de lectura (frontend)
   - `S1_CORS_ORIGINS` → dominios permitidos

---

## Ecosistema G360

Este proyecto forma parte del ecosistema **G360** para apoyo CRM y gestión de datos en CIPSA.

### Herramientas relacionadas

- **[g360-cli](https://github.com/carloscus/g360-cli)** — CLI para inicializar proyectos G360
- **[g360-master-data](https://github.com/carloscus/g360-master-data)** — Catálogo maestro de productos
- **[g360-stock-reporter-lit](https://github.com/carloscus/g360-stock-reporter-lit)** — Frontend PWA
- **[g360-erp-stock-monitor](https://github.com/carloscus/g360-erp-stock-monitor)** — Monitor de stock en tiempo real

---

## Licencia

Proyecto interno del ecosistema **G360 - CIPSA**.

---

**Marca**: G360 · Microherramientas para apoyo CRM y datos en CIPSA  
**Isotipo**: 3 puntos verticales paralelos (gris-verde-gris) + chevron `>`  
**Signature**: G360 by ccusi  
**Powered by**: [g360-signature](https://github.com/carloscus/g360-signature)

> Identidad generada desde `src/assets/brand/brand.json` (Brand System v2.0.0).  
> El logo arriba usa `<picture>` con `prefers-color-scheme` para light/dark.
