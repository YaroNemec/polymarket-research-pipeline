# Oráculo `futbol.cuotas`

Precio de los mercados de partidos de fútbol de Polymarket («Will Arsenal FC win on 2026-08-22?»,
«Will Leeds United FC vs. Manchester United FC end in a draw?») a partir de las cuotas 1X2 de las
casas de apuestas, sin el margen de la casa. Código: `pmidas/oracles/futbol*.py`. Pruebas:
`tests/test_oracle_futbol.py`. Solo lectura: baja datos públicos, no firma ni opera.

<!-- RESULTADOS -->

## 1. Mercados cubiertos

Cada partido de liga es un evento de Polymarket con tres mercados binarios de un mismo set
negRisk: gana el local, gana el visitante y empate (siempre a los 90 minutos). En el explorador
(copia del 12-dic-2026, 03:32 UTC) hay ~15 800 eventos así, del 1-dic-2025 al 11-dic-2026.

El oráculo cubre las ligas que publica football-data.co.uk (`futbol_data.LEAGUES`), agrupadas
para el reporte:

| Grupo | Ligas | Cuotas |
|---|---|---|
| `top5` | Premier League, LaLiga, Serie A, Bundesliga, Ligue 1 | previas y de cierre |
| `europa` | Championship, League One, League Two, National League, Escocia, 2. Bundesliga, Serie B, Segunda, Ligue 2, Eredivisie, Bélgica, Portugal, Turquía, Grecia | previas y de cierre |
| `nuevas` | Argentina, Austria, Brasil, China, Dinamarca, Finlandia, Irlanda, Japón, México, Noruega, Polonia, Rumanía, Rusia, Suecia, Suiza, MLS | solo de cierre |

Quedan fuera las copas, las competiciones europeas, las selecciones y los playoffs (football-data
no los publica), el «Scottish Championship» (no está en Polymarket; el prefijo `scoc` es la Copa
de Escocia) y la media temporada especial japonesa de 2026 (`j1100`, no está en el archivo).

## 2. Fuentes y por qué son punto en el tiempo

**Cuotas: football-data.co.uk.** Un CSV por liga y temporada (`mmz4281/2526/E0.csv`, `2627`) y
uno por país con todas las temporadas para las «ligas nuevas» (`new/BRA.csv`). Las notas
(`notes.txt`, guardada en `data/oracles/futbol/`) dicen cuándo se toman:

- **Cuotas previas** («pre-closing»): *los viernes por la tarde para los partidos del fin de
  semana y los martes por la tarde para los de entre semana*. Tomamos la lectura más tardía de
  «tarde», **18:00 hora del Reino Unido**, como el momento en que eran públicas: viernes para los
  partidos de viernes a lunes, martes para los de martes a jueves (`futbol_model.collection_time`).
  Un partido que empieza antes de esa hora (viernes o martes temprano, ~5 %) no tiene decisión
  «previa».
- **Cuotas de cierre**: las últimas antes del inicio; públicas en el saque inicial.

El CSV se reescribe después de cada jornada, pero cada cuota es una cotización que fue pública en
su momento: usarla «a partir de» ese momento no mira el futuro. Lo comprobamos de tres formas
(sección 6): la hora del CSV coincide con la de Polymarket, la distancia entre cuota previa y de
cierre crece con las horas que faltaban al partido, y las cuotas previas se parecen más al precio
de Polymarket de antes de las 18:00 del viernes que al de después.

Dos detalles de los archivos que cambian el diseño:

- **Pinnacle ya no está.** Las columnas `PSH/PSD/PSA` vienen en parte de la temporada 2025/26 y
  vacías en la 2026/27 (Pinnacle cerró su API pública en 2025). Un modelo elegido con Pinnacle no
  se podría usar después del corte, así que no es candidato; sí se usa como diagnóstico donde está.
- **Las ligas nuevas solo traen cuotas de cierre** (Pinnacle, máximo, promedio, Betfair Exchange y
  Bet365 de cierre). Ahí solo hay decisión «cierre».

La hora del CSV es la del Reino Unido: convertida a UTC coincide con el `game_start_time` de
Polymarket en el 99 % de los partidos emparejados (mediana 0 minutos). Los que difieren en más de
30 minutos (0,4 %: partidos reprogramados) se descartan, porque ahí ni la regla de recolección ni
«cierre = saque inicial» son confiables.

**Mercados y precios: Polymarket.** Los mercados salen de la copia de lectura del explorador
(`open_for_reading`, nunca la base que escribe la recolección) y se guardan en
`data/oracles/futbol/polymarket_markets.parquet`. El precio del mercado en cada decisión es el
último precio negociable conocido en ese momento según la regla única del explorador
(`history.prices_at`): el punto de un bucket se conoce al final del bucket. Las historias que el
explorador ya tenía se leen de su copia; el resto se bajó una vez a
`data/oracles/futbol/prices.duckdb` (`PriceCache`, al 5 % del límite documentado, ~1 por segundo).

Antes de julio de 2026 las historias de 3 h llegan cada 12 h (lo dice `docs/DATOS.md`), así que en
el período de descubrimiento el precio que se ve en cada decisión es más viejo que en el de
confirmación (sección 6).

Comisiones: la publicada de cada mercado como en `history.universe` (`fee_type` vacío = sin
comisión, que es el caso de los mercados de 2025; `sports_fees_v3` cobra 0,05 × p(1 − p) por
acción). Clusters: uno por partido (`history.cluster_ids` sobre evento y set negRisk).

## 3. Emparejamiento

Los nombres no coinciden («Man United» / «Manchester United FC», «Ath Madrid» / «Club Atlético de
Madrid», «Buyuksehyr» / «Rams Başakşehir FK», «Athletico-PR» / «CA Paranaense»), y Polymarket
renombra equipos a mitad de temporada («Arsenal» → «Arsenal FC»). Por eso la tabla de nombres se
**aprende del calendario** (`futbol_names.team_table`), liga por liga:

1. Se emparejan partidos uno a uno (algoritmo húngaro) por la suma de la similitud de los dos
   nombres, solo con fechas a un día o menos y en cualquier orden local/visitante; se guardan los
   pares con suma ≥ 0,9 sobre 2.
2. Cada par vota por sus dos equipos. Un nombre de Polymarket queda asignado al equipo de
   football-data con el que salió en al menos 2 pares y el 60 % de sus votos (o en todos, si es
   una grafía casi idéntica vista una vez). Un equipo con nombre muy distinto se encuentra igual,
   porque sus rivales sí se parecen.
3. Con la tabla, cada partido se empareja con el evento de los mismos dos equipos a ±1 día (si
   Polymarket los lista al revés, los resultados se asignan por equipo, no por posición).

`ALIASES` queda para fijar a mano lo que el calendario no decida; no hizo falta ninguno. La tabla
aprendida se guarda en `data/oracles/futbol/equipos.csv` y en el JSON de resultados.

<!-- EMPAREJAMIENTO -->

## 4. Modelo

Para cada partido, las tres cuotas decimales de una columna de casa se convierten en
probabilidades sin margen. Tres métodos (`futbol_model.devig`): proporcional (dividir por la suma
de las inversas), Shin y potencia (elevar las inversas a la k que hace sumar 1); los dos últimos
bajan más a los batacazos que a los favoritos. Se descartan libros absurdos (suma de inversas
fuera de [0,95; 1,30], como un exchange vacío que ofrece 1,01 a todo).

Qué columna y qué método se eligen **solo con partidos jugados antes del corte** (1-jul-2026,
desde el 1-jul-2024), por pérdida logarítmica, comparando las fuentes en los mismos partidos
(`futbol_model.choose_method`). Candidatas: Betfair Exchange, promedio del mercado, máximo del
mercado y Bet365 (las que existen antes y después del corte). Si a un partido le falta la columna
elegida se usa el promedio del mercado (columna `fuente` del marco).

<!-- MODELO -->

Dos etiquetas `h`, puntuadas por separado:

- **`previa`**: cuotas previas; `as_of` = `t` = viernes o martes a las 18:00 del Reino Unido,
  siempre antes del saque inicial y con el mercado ya listado.
- **`cierre`**: cuotas de cierre; `as_of` = `t` = saque inicial, si el mercado sigue abierto y hay
  un precio conocido hasta ese momento.

## 5. Cómo correrlo

```
uv run --frozen python -m pmidas.oracles.futbol_run datos      # CSV de football-data + mercados de Polymarket
uv run --frozen python -m pmidas.oracles.futbol_run precios    # historias que faltan (~3 h, ~1 por segundo)
uv run --frozen python -m pmidas.oracles.futbol_run backtest   # marco, puntaje y reportes
```

`backtest` escribe `reports/oraculos/futbol_frame.parquet` (el marco: columnas de
`oracles/base.FRAME_COLUMNS` más `h`, liga, grupo, lado, fuente, probabilidad de Pinnacle,
antigüedad del precio...), `reports/oraculos/futbol_resultados.json` (puntajes y controles) y
`futbol_resultados.md`. `pmidas oracle backtest futbol.cuotas` también funciona (usa las cachés).

Muestra de precios: el presupuesto de descarga (~3 h) no alcanzaba para todo, así que se bajaron
las historias de **todos** los partidos emparejados del `top5`, del 40 % de los de `europa` y del
25 % de los de `nuevas`, elegidos por un hash del id del evento (nunca por resultado ni precio:
`futbol_run.FETCH_SHARE`). Los partidos que el explorador ya tenía entran todos.

<!-- RESULTADOS_DETALLE -->

## 7. Uso en vivo

`forecast()` da el pronóstico «previa» con `https://www.football-data.co.uk/fixtures.csv`, que
publica las cuotas previas de la próxima jornada de las ligas principales, tomadas en los mismos
momentos que las del backtest (probado el 12-dic-2026: Fulham–Brentford, local 30,5 %, empate
26,8 %, visitante 42,7 %, `as_of` viernes 18:00 UTC). Las ligas nuevas no publican cuotas
previas. Para «cierre» en vivo no hay fuente gratuita: haría falta leer un feed de cuotas minutos
antes del saque inicial (la API de Betfair Exchange, o un agregador pago como The Odds API) y
guardar la hora de cada lectura.
