# Corrección de Import en Despliegues (`cms-blogdev-api1`)

## 1. Identificación del Error
Durante el despliegue del contenedor `cms-api1` en el entorno de AWS Academy Learner Lab con Uvicorn y Alembic, el contenedor fallaba inmediatamente en el arranque con la siguiente traza:

```text
  File "/app/app/services/despliegues.py", line 200, in <module>
    def validate_deployment_destination(site: Sitio | None, *, destino_activado: str | None) -> None:
                                              ^^^^^
NameError: name 'Sitio' is not defined
```

## 2. Análisis de Causa Raíz
En el archivo `app/services/despliegues.py`:
- En la línea 200, la función `validate_deployment_destination` recibe una anotación de tipo `site: Sitio | None`.
- En la línea 8, la declaración de importación desde `app.models` únicamente importaba:
  ```python
  from app.models import EntregaPendiente, OrdenDespliegue, SolicitudConstruccion
  ```
- Dado que el modelo SQLAlchemy `Sitio` está declarado y exportado en `app/models/sitio.py` y `app/models/__init__.py`, su ausencia en la importación de `despliegues.py` provocaba un error de tiempo de importación (`NameError`) al evaluar las anotaciones del módulo en Python 3.12.

## 3. Solución Aplicada
Se actualizó la línea 8 de `app/services/despliegues.py` incorporando el modelo `Sitio`:
```python
from app.models import (
    EntregaPendiente,
    OrdenDespliegue,
    Sitio,
    SolicitudConstruccion,
)
```

## 4. Verificación
1. **Compilación de imagen Docker:** `docker compose build api1` completado sin errores.
2. **Ejecución de migraciones:** `alembic upgrade head` aplicó las revisiones transaccionales con éxito.
3. **Health check del contenedor:** El endpoint `GET /api1/health` respondió `200 OK` con `{"status":"ok"}`.
4. **Outbox Worker:** Inicializado en segundo plano sin bloqueos (`outbox_worker_started`).
