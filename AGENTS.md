<!-- g360:agents:begin -->
# AGENTS.md — g360-stock-api

API REST para datos de stock. Procesa reportes desde la fuente del cliente, los transforma y sirve enriquecidos con catálogo maestro.

> El bloque entre los markers `g360:agents` lo genera `g360 agents` y se
> regenera sin perder lo que escribas afuera.

## Verificación

Un solo comando deja el repo listo y verifica que todo esté en verde:

```bash
pip install -r requirements.lock
pytest
```

- Stack: python (pip)
- Tests: pytest en `tests/`

## Instalación

```bash
pip install -r requirements.lock
```


## Estructura

- `src/`
- `app/`
- `tests/`
- `data/`
- `app/main.py`

## Convenciones

- Tests con `pytest` en `tests/`.
- Dependencias declaradas en `requirements.txt`.
- Comentarios que expliquen el *por qué*, no el *qué*.

## Reglas de este repo

- **Autosuficiente**: `git clone` + el comando de verificación debe dejar la app levantada y los tests en verde, sin red y sin ayuda de una persona.
- **Tests honestos**: nada de `it.skip`, `pytest.mark.skip`, `xfail` ni `assert true` para forzar verde.
- **Entorno declarativo**: toda variable de entorno va en `.env.example` con un default seguro.
- **Sin paths de tu máquina**: nada de rutas absolutas locales ni secretos en el código.
- **Evidencia**: al entregar, reportá el comando que corriste y su salida. Si no pudiste verificar, decilo.
<!-- g360:agents:end -->

## Notas operativas (fuera del bloque generado)

Esto no lo regenera `g360 agents`. Son reglas del repo que no son obvias
y que evitan romper el comportamiento de cache.

- **El refresco respeta horario laboral** (`app/services/s1_service.py`):
  solo descarga del ERP de lunes a sabado de 7:00 a 22:59 hora de Lima
  (`America/Lima`). Fuera de ese horario -y los domingos- se sirve el
  cache vencido con `metadata.cache_expirado=true`, sin tocar la red. Los
  tests corren en horario laboral, asi que un test que dispare un refresh
  real tarda ~7,5 s.
- **El ERP no tolera dos descargas simultaneas**: con dos requests en
  paralelo responde HTTP 500 con una pagina HTML de 2.835 bytes (no es el
  XLS). Medido: 47% de las rondas en paralelo fallaron, contra 0 de 20
  secuencial. Falla incluso con el mismo reporte dos veces: el problema es
  la sesion de ASP.NET, no la URL. Un desfasaje de 0,2 s entre las dos
  descargas lo evita. Por eso las fuentes se descargan secuencialmente.
- **El disco de Render es efimero**: cada reinicio del dyno (deploy o spindown)
  pierde el cache, y el primer request tendria que descargar del ERP de forma
  sincrona (se observaron 504 Gateway Timeout con descargas de 38s). Por eso el
  lifespan **precarga el stock en background** al arrancar (`precargar_fuentes`):
  la descarga se adelanta y ningun request la espera. Si tocas el lifespan,
  mantenela en `asyncio.create_task`: un await bloquearia el arranque y el
  healthcheck de Render.
- **El lock con doble verificacion** (`_actualizar_desde_origen`) garantiza
  que solo un request dispare la descarga cuando el TTL expiro. Si lo
  tocas, mantene ese doble check: sin el, N requests concurrentes bajan
  el mismo XLS.
- **Los fixtures de tests son datos reales del cliente** y estan versionados a
  proposito (decision explicita del equipo) para que `git clone` + `pytest`
  sea autosuficiente. Hay **dos** reportes: el general (`parametroX2=0`) y
  el de sucursales (`parametroX2=1`). Si falta el de sucursales, `/almacenes`,
  `/resumen` y `/stock/{sku}` intentan descargar del ERP y la suite necesita
  red.
- **Los fixtures nunca se re-guardan** (abrir el XLS con Excel rompe las
  celdas combinadas y el encabezado deja de estar en la fila 10).
- **Dependencias**: `requirements.txt` declara rangos, `requirements.lock` fija
  las versiones. La verificacion usa el lock.
- **Presupuesto de Render Free**: ~127 MB de RAM de 512 MB, y 5 GB/mes de
  bandwidth. `/api/v1/catalog` pesa 2,5 MB por request y `/api/v1/stock` sin
  `limit` devuelve ~2 MB: son las dos vias de agotar el quota. Detalle en el
  README.

- **Contrato de resiliencia (NH-1 / NH-5)**:
  - Los endpoints de lectura son `async def`; el camino sin cache usa
    `asyncio.to_thread` para descarga/parseo y polling acotado por deadline para
    perdedores (no `threading.Event.wait`).
  - `DatosNoDisponiblesError` (`app/core/excepciones.py`) se traduce en un único
    handler en `app/main.py` → 503 con cuerpo `{codigo, detalle, razon, fuente}`.
  - `turno_no_adquirido`/`espera_agotada` no cuentan como fallo del circuit
    breaker; `descarga_fallida` y `parseo_fallido` sí.
  - No se publica snapshot vacío (XLS sin filas): `parseo_fallido`, se conserva
    la cache previa.
  - `S1_REQUEST_TIMEOUT >= 5 s` (ValueError al arrancar si no).

