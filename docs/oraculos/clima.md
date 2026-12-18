# Oráculo `clima.temperatura`

Precio de las cubetas diarias de temperatura máxima por ciudad («Highest temperature in London on
December 10?»), a partir de corridas archivadas de modelos meteorológicos y de los METAR del
aeropuerto que decide el mercado. Código: `pmidas/oracles/clima*.py`. Pruebas:
`tests/test_oracle_clima.py`. Solo lectura: baja datos públicos, no firma ni opera.

<!-- RESULTADOS -->

## 1. Mercados cubiertos

Cada día y ciudad hay un evento con ~11 mercados binarios: una cubeta por grado entero en °C
(«be 12°C»), o de dos grados en °F en las ciudades de EE. UU. («between 56-57°F»), más dos colas
(«or below», «or higher»). En el explorador hay 106 605 mercados resueltos de temperatura
(diciembre de 2025 a diciembre de 2026): 97 095 de máxima y 9 510 de mínima, en ~60 ciudades.

La muestra medida son las **máximas** con volumen ≥ 5 000 USD de seis ciudades: Londres (EGLC),
Seúl (RKSI), Nueva York (KLGA), Dallas (KDAL), París (LFPG hasta mediados de abril de 2026, LFPB
desde entonces) y Tokio (RJTT). Son 10 275 mercados en 1 708 eventos. Se eligieron por número de
mercados, por cubrir Europa, Asia y EE. UU. (°C y °F) y porque se resuelven con un aeropuerto.
Quedan fuera:

- **Hong Kong**: se resuelve con el Observatorio de Hong Kong, no con un aeropuerto (no hay
  archivo METAR de esa estación).
- **Mínimas** («lowest temperature»): pocas y chicas fuera de Hong Kong. El modelo sirve igual
  cambiando el máximo por el mínimo, pero no está medido.
- El resto de las ciudades: no por ningún motivo de fondo, sino por el presupuesto de descarga de
  precios (una historia por segundo; estas seis ya son ~3 horas).

`applies()` acepta solo máximas de las estaciones con modelo ajustado (`clima_weather.STATIONS`).

## 2. Cómo se resuelven

Leí las descripciones de Gamma de los 1 708 eventos (`data/oracles/clima/gamma_events.jsonl.gz`).
Hubo tres épocas, las tres sobre los **mismos reportes METAR** del aeropuerto:

| Época | Fuente | Qué cuenta |
|---|---|---|
| dic-2025 a 22-ago-2026 | Weather Underground, tabla «Daily Observations» de la estación | máxima de la tabla, grados enteros |
| 23-ago a 22-oct-2026 | NOAA, `weather.gov/wrh/timeseries?site=XXXX` | máxima de la columna «Temp», grados enteros |
| desde 23-oct-2026 | Aviation Weather Center, METAR rutinarios | la mayor temperatura de los METAR **rutinarios** (los SPECI no cuentan); décimas del grupo T de las observaciones cuando está, si no el grado entero del cuerpo; redondeo a entero con medio hacia arriba en la unidad del mercado (°F = °C × 9/5 + 32) |

El día es el **día local de la estación** (con horario de verano): una observación cuenta si su
hora local cae en la fecha. Los mercados cierran poco después del primer METAR del día siguiente,
y las cubetas imposibles (ya superadas por lo observado) cierran antes.

**La verdad reconstruida coincide con lo que pagaron los mercados.** Con los METAR del archivo de
la Iowa Environmental Mesonet (IEM) y la regla de cada época, la cubeta que contiene el valor
reconstruido es la que pagó 1 en:

<!-- ACUERDO -->

Las diferencias son siempre de un grado (casos de borde de redondeo o reportes que la fuente
mostró distinto). Con eso la verdad para ajustar el error del modelo es la misma que decide los
mercados, y el ajuste puede usar todos los días desde 2024 aunque no hubiera mercado.

Un detalle del archivo IEM: archiva como «especial» todo reporte fuera de la hora en punto, pero
EGLC, RKSI, LFPB, LFPG y RJTT emiten METAR rutinarios cada media hora. Como el texto de IEM no
trae la etiqueta METAR/SPECI, un reporte es rutinario si cae en uno de los minutos habituales de
la estación (cada uno con ≥ 15 % de sus reportes: :20 y :50 en EGLC, :51 en KLGA, :53 en KDAL...).
En vivo se usa el campo `metarType` del Aviation Weather Center.

NOAA NCEI (resúmenes diarios) no se usa: su TMAX es el máximo continuo del sensor, no el mayor de
los reportes, y no es lo que resuelve.

## 3. Datos y por qué son punto en el tiempo

**Pronósticos: Open-Meteo Previous Runs API** (`previous-runs-api.open-meteo.com`), tres modelos
globales: ECMWF IFS 0,25° (`ecmwf_ifs025`), GFS (`gfs_global`) e ICON (`icon_global`), variable
`temperature_2m_previous_dayN` con N = 1, 2, 3, por hora, desde enero de 2024 (ECMWF desde
febrero de 2024). No se usa la Historical Forecast API: está cosida con las primeras horas de
cada corrida y miraría el futuro.

- **Qué corrida alimenta cada valor.** Lo verifiqué contra la Single Runs API (GFS y ECMWF,
  Londres, 2-nov-2026; queda como prueba `@pytest.mark.network`): `previous_dayN` en la hora válida
  T es la corrida inicializada en `piso_6h(T − N × 24 h)`, la última de cada 6 horas con al menos N
  días de antigüedad respecto de T. Por eso se conoce la inicialización exacta de cada número.
- **Demora de publicación.** Los metadatos de Open-Meteo (12-dic-2026) mostraban las corridas de
  18 UTC disponibles 3,9 h (ICON), 5,5–6,5 h (GFS) y 7,1 h (ECMWF) después de inicializarse. Uso
  **9 horas** para todos, con margen.
- **Regla.** En el instante t, cada hora del día usa el N más chico cuya corrida cumple
  `inicialización + 9 h ≤ t`. El `as_of` del pronóstico es la inicialización más nueva usada más
  9 h, siempre ≤ t. Como N ≥ 1, el oráculo nunca usa corridas de menos de 24 h respecto de la
  hora pronosticada: dentro del día (etiquetas de 12 h y 6 h) pierde frescura frente a lo que ya
  estaba publicado. Es una limitación conservadora.

**Observaciones: METAR del archivo IEM** (`mesonet.agron.iastate.edu/cgi-bin/request/asos.py`,
texto crudo). Un reporte se considera público 10 minutos después de su hora (el AWC los recibe
2–5 minutos después). Para decisiones dentro del día, el oráculo usa el mayor reporte ya público
como piso.

**Precios: Data API de Polymarket** (`/v2/prices-history`, serie de 3 h) por `PriceCache`, solo el
token SÍ. La regla única de disponibilidad (`history.prices_at`) dice que un punto se conoce al
final de su intervalo; antes de julio de 2026 la serie viene cada 12 h.

**Información alineada con el precio.** El precio con que se compara cada decisión fue muestreado
en `ts`, a veces 12–24 h antes de t (series de 12 h del primer semestre). Si el oráculo usara todo
lo público en t (por ejemplo, el METAR de hace una hora) frente a un precio de la mañana, le
ganaría a un precio viejo que nunca habría podido comprar: es el **sesgo de precio viejo**. Por eso
el oráculo calcula cada fila con la información pública en `t_info = ts del precio usado` (≤ t), y
con el error del modelo de esa anticipación. La columna `h` es la etiqueta de la decisión;
`h_info`, la anticipación con que se calculó. La versión sin alinear se reporta solo como
sensibilidad.

Todo lo bajado queda en `data/oracles/clima/` (`markets.parquet`, `gamma_events.jsonl.gz`,
`openmeteo/`, `iem/`, `prices.duckdb`, `modelo.json`): volver a correr la evaluación no usa la red.

## 4. El modelo

Para una estación, un día local y un instante de información τ:

1. **Pronóstico f**: el promedio, entre los tres modelos, de la máxima horaria de cada modelo en
   lo que queda del día después de τ (cada hora con su corrida más fresca publicada).
2. **Piso m**: el mayor reporte ya público en τ (solo si τ cae dentro del día).
3. **Lo que falta del día** alcanza `R = f + sesgo + σ·Z`, con Z normal estándar.
4. **El valor del mercado** es `V = max(redondeo(m), redondeo(R))` en la unidad del mercado, con
   el redondeo de la regla. `P(V ≤ k) = 1[redondeo(m) ≤ k] · P(R < k + 0,5)` y de ahí
   `P(lo ≤ V ≤ hi)` para cada cubeta. Las probabilidades se recortan a [0,001; 0,999].

El sesgo y σ se ajustan **solo con días cuyo día local terminó antes del 1-jul-2026**, por
estación, por anticipación (48, 42, ..., 12, 6 horas antes del fin del día) y por estación del año
(DJF, MAM, JJA, SON): σ es el desvío de los residuos, descontando 1/12 en las estaciones que
reportan grados enteros (el redondeo vuelve a entrar en la probabilidad). Mínimo σ = 0,4 °C.

La forma se eligió por validación dejando un año afuera, también solo con el descubrimiento
(enero 2024–junio 2026, 49 948 filas, puntaje logarítmico del valor entero observado):

<!-- VALIDACION -->

Ganó lo simple: normal, por estación del año, sin término de dispersión entre modelos. En esa
validación el modelo está bien calibrado: el valor real cae dentro del intervalo central del 80 %
el 81 % de las veces (79–83 % por estación) y los deciles del PIT van de 8,7 % a 10,8 %. σ típica:
0,7–1,4 °C en Londres, 1,1–2,1 °C en Dallas; sesgo +1,8 °C en Seúl/Incheon (la celda del modelo
no ve el efecto costero del aeropuerto), entre −0,2 y +0,7 °C en el resto.

## 5. Cómo correrlo

```
UV_LINK_MODE=copy uv run --frozen python -m pmidas.oracles.clima_run descargar      # reanudable
UV_LINK_MODE=copy uv run --frozen python -m pmidas.oracles.clima_run evaluar        # sin red
UV_LINK_MODE=copy uv run --frozen pytest -q -p no:cacheprovider tests/test_oracle_clima.py
```

- `descargar`: lee los mercados de la copia de lectura del explorador (nunca `explorer.duckdb`
  directamente), baja reglas de Gamma, corridas de Open-Meteo, METAR de IEM y precios (Gamma y
  Data API al 5 % de sus límites documentados; IEM una consulta cada 6 s). `--max-historias N`
  corta la descarga de precios.
- `evaluar`: ajusta, arma el marco y lo puntúa con `pmidas.oracles.scoring.evaluate` (corte
  1-jul-2026; medio spread 1¢ y, como control, 2¢). Escribe `reports/oraculos/clima_frame.parquet`,
  `reports/oraculos/clima_resultados.json` y `data/oracles/clima/modelo.json` (el modelo que usa
  `forecast()` en vivo).
- También `pmidas oracle backtest clima.temperatura` (parámetros como `--param cutoff=2026-07-01`).
- En vivo, `forecast()` usa el mismo endpoint de corridas previas (sirve también horas futuras) y
  el feed del AWC, así que construye el pronóstico igual que el backtest.

<!-- RESULTADOS_DETALLE -->
