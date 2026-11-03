# CMS BlogDev API 1

API 1 es el nucleo REST del CMS BlogDev. Gestiona contenido editorial, revisiones
publicas, construcciones, despliegues, seguridad administrativa y el Outbox que
coordina operaciones con otros servicios. Incluye clientes para API 2 (Astro,
artefactos y Vercel) y API 3 (GraphQL y metricas); sus contratos se verifican con
transportes simulados en las pruebas unitarias.

## Tecnologias y estructura

- Python, FastAPI, Pydantic v2, SQLAlchemy 2.x, PostgreSQL, Alembic, HTTPX y Pytest.
- `app/api`: rutas, dependencias y preview privado.
- `app/core`: configuracion, seguridad, base de datos y seguridad de migraciones.
- `app/models`, `app/schemas`, `app/services`: persistencia, contratos y negocio.
- `app/worker.py`: despachador Outbox.
- `alembic`, `tests` y `docs`: migraciones, pruebas y especificacion v16.

## Instalacion y ejecucion

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
Copy-Item .env.example .env
```

Configure PostgreSQL y las variables de `.env` antes de iniciar el servicio.
Ejecute FastAPI con:

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

- Salud: `http://127.0.0.1:8000/health`
- OpenAPI/Swagger: `http://127.0.0.1:8000/docs`

## Configuracion

`DATABASE_URL` es la conexion de desarrollo y `TEST_DATABASE_URL` corresponde a
la base aislada de pruebas. No comparta credenciales ni tokens. Consulte
`.env.example` para las variables disponibles.

- Sesion: `ALLOWED_ORIGINS`, `COOKIE_SECURE`, `COOKIE_SAMESITE`.
- API 2: `API2_SERVICE_TOKEN` protege callbacks y autorizacion entrantes;
  `API2_OUTBOUND_SERVICE_TOKEN` autentica solicitudes salientes. Son secretos
  distintos. `API2_BASE_URL` usa HTTPS en produccion.
- API 3: `API3_BASE_URL`, `API3_SERVICE_TOKEN` y
  `API3_HTTP_TIMEOUT_SECONDS`. API 3 tambien exige HTTPS en produccion.
- Preview: `PREVIEW_ORIGIN`, `PREVIEW_TOKEN_SECRET` y sus limites de timeout y
  tamano.
- Worker: `OUTBOX_LEASE_SECONDS`, `OUTBOX_BATCH_SIZE`,
  `OUTBOX_HTTP_TIMEOUT_SECONDS`, `OUTBOX_POLL_INTERVAL_SECONDS`,
  `OUTBOX_MAX_ATTEMPTS`, `OUTBOX_RETRY_BASE_SECONDS` y
  `OUTBOX_RETRY_MAX_SECONDS`.

HTTP se permite solo para destinos loopback locales en desarrollo. Las URL remotas
de API 2, API 3 y preview deben usar HTTPS en todos los entornos.

## Seguridad y OpenAPI

Las rutas administrativas requieren la cookie `cms_blogdev_session`, emitida por
`POST /auth/login`. Las mutaciones administrativas requieren ademas el header
`X-CSRF-Token` devuelto por ese login y un header `Origin` incluido en
`ALLOWED_ORIGINS`; una ausencia o valor invalido devuelve 403.

Las rutas internas destinadas a API 2 usan Bearer entrante mediante
`API2_SERVICE_TOKEN`. Los tokens salientes de API 2 y API 3 nunca son credenciales
para consumidores administrativos. OpenAPI documenta la cookie administrativa,
el Bearer interno y los headers CSRF/Origin; las validaciones de sesion, caducidad
y revocacion siguen siendo aplicadas por el servidor.

## Flujo editorial

El flujo es `Guardar -> Generar -> Previsualizar -> Subir`.

- Guardar contenido no genera ni despliega.
- Generar crea una solicitud de construccion y una entrega Outbox.
- Previsualizar emite acceso temporal al artefacto privado.
- Subir crea una orden de despliegue para el artefacto generado.
- El worker entrega y reconcilia las operaciones externas.

## Worker y Outbox

Ejecute un lote controlado:

```powershell
.\.venv\Scripts\python.exe -m app.worker --once
```

Para modo continuo:

```powershell
.\.venv\Scripts\python.exe -m app.worker
```

El worker reclama entregas con leases y fencing. Un fallo transitorio de
PostgreSQL se reintenta en modo continuo; `--once` informa el fallo sin bucle
infinito. Despues de un POST incierto se consulta API 2 antes de considerar otro
POST. Un `404`, conflicto, contradiccion o limite de intentos puede dejar
`ultimo_error` como `INTERVENCION_MANUAL_*`; esas entregas quedan suspendidas y
no se reclaman automaticamente.

Tras investigar, un proceso operativo autorizado dentro de API 1 puede llamar a
`resume_manual_delivery()` dentro de una transaccion SQLAlchemy. Solo reanuda una
entrega pendiente, suspendida y sin claim activo. Conserva intentos y diagnostico,
no libera el bloqueo editorial y no envia HTTP: si hubo un POST previo, el worker
reconciliara primero mediante GET. Los logs `event=outbox_*` nunca incluyen
tokens, cabeceras, payloads ni respuestas externas completas.

## Pruebas

Ejecute una sola instancia de Pytest contra la base aislada:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Las pruebas sustituyen `DATABASE_URL` por `TEST_DATABASE_URL` y rechazan que
ambas apunten a la misma base. No ejecute pruebas simultaneas sobre esa base.

## Migraciones

Alembic exige `ALEMBIC_TARGET` explicito y valida el destino antes de operar.
Para consultar el estado de pruebas:

```powershell
$env:ALEMBIC_TARGET = "test"
.\.venv\Scripts\alembic.exe current
.\.venv\Scripts\alembic.exe check
```

No infiera el estado de una base desde esta documentacion. Compruebelo con
`alembic current` y el destino explicito correspondiente antes de ejecutar el
worker. No use el destino de pruebas como alternativa para desarrollo ni ejecute
migraciones por accidente.
