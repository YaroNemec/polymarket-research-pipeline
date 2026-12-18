# Convenciones

Reglas para quien escriba código aquí, humano o agente. La arquitectura está en
[ARQUITECTURA.md](ARQUITECTURA.md); los contratos, en `pmidas/models.py`, `pmidas/venue/base.py` y
`pmidas/stratia/base.py`.

## Idioma

- Identificadores, código y comentarios: **inglés**.
- Lo que lee el usuario: **español**. Eso incluye la salida del CLI, los logs, los reportes del explorador y la documentación en `docs/`.

## Entorno

- Python 3.13, gestionado con `uv` (`.python-version`). Las dependencias van solo en `pyproject.toml`.
- Pruebas: `uv run pytest`. Sin red por defecto. Las pruebas que tocan la red llevan
  `@pytest.mark.network` y se corren con `uv run pytest -m network`.
- Respuestas reales de la API para pruebas: `tests/fixtures/` (JSON chico, recortado a mano).

## Diseño

- Las decisiones son **funciones puras**: hojas, tronco, planner y risk. La red, el reloj y el
  dinero viven en `venue/`, `core/executor.py` y `core/journal.py`.
- Archivos chicos (hasta ~400 líneas), dataclasses inmutables, type hints, docstrings cortos que
  digan **por qué**. Nada de estado global.
- El venue **no lanza** por un rechazo del mercado: devuelve `OrderResult(ok=False, error=...)`.
  Lanzar queda para bugs y para fallas de red que impiden seguir.
- Logs con `logging` (configurado en `cli.py`). `print` solo en el CLI y en los reportes.
- `models.py` y los `base.py` son contratos: solo cambios aditivos, campos nuevos con valor por
  defecto, hechos con ediciones chicas y nunca reescribiendo el archivo.

## Windows y Linux

- `pathlib` para rutas; nunca `/tmp`, `~` sin expandir ni separadores escritos a mano.
- `encoding="utf-8"` en todo `open()` y en todo `read_text`/`write_text`, porque en Windows el
  valor por defecto es cp1252.
- Escrituras atómicas: escribir en `x.tmp` y después `os.replace`.
- Una corrida a la vez: `filelock`. Nada de `fcntl`, `os.fork` ni señales POSIX.
- Datetimes con zona horaria UTC; las horas locales solo al mostrar.
- Scripts `.ps1` solo en ASCII, porque PowerShell 5.1 lee sin BOM como Latin-1. Los `.sh` llevan `set -euo pipefail`.

## Seguridad

- Nadie corre `live` salvo el usuario. Ningún agente ni prueba pone `PMIDAS_LIVE=1`, usa
  `--live`, llama a métodos que firman u ordenan (`place_*`, `post_order*`, `cancel*`,
  `redeem*`, `approve*`, `split*`, `merge*`, `transfer*`) ni registra tareas programadas.
- Nunca imprimir valores de `.env` ni guardarlos en logs, reportes o fixtures.
- Los topes `SAFETY_*` se validan al arrancar: si faltan o son absurdos, no se opera.

## Para agentes que trabajan en paralelo

- Toca solo los archivos de tu encargo. En los compartidos, `models.py` y `base.py`, solo ediciones aditivas.
- No toques `pyproject.toml`: si necesitas una dependencia, pídela en tu informe.
- Al terminar informa qué hiciste, qué probaste (comando y resultado), qué no pudiste verificar y
  qué cambiaste fuera de tus archivos.
