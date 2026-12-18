# Datos de Polymarket: lectura y explorador

Cómo `pmidas` lee los datos públicos de Polymarket, qué guarda el explorador en
`data/explorer.duckdb` y cómo se recolecta. Todo es **solo lectura**: ninguna de estas piezas
firma, usa claves ni crea órdenes. Si algo de aquí choca con el código, manda el código.

Fuente de verdad de la API: la copia en `docs/polymarket-api/` (índice `llms.txt`). Los límites
de ritmo no están en la copia: salen de <https://docs.polymarket.com/api-reference/rate-limits.md>
(leída el 11-dic-2026).

## 1. Piezas

| Archivo | Qué hace |
|---|---|
| `pmidas/venue/http.py` | Cliente HTTP común: truststore (la red inspecciona HTTPS), User-Agent descriptivo (Cloudflare rechaza el de urllib), tiempos de espera, reintentos con espera creciente en 429/5xx/errores de red (respeta `Retry-After`), y un limitador por host y familia de endpoint. |
| `pmidas/venue/parse.py` | JSON de Gamma/CLOB → tipos de `pmidas/models.py`. Funciones puras. |
| `pmidas/venue/gamma.py` | Mercados de Gamma (`/markets/keyset`), paginados por cursor. |
| `pmidas/venue/clob.py` | Libros en lote (`POST /books`). |
| `pmidas/venue/polymarket.py` | `PolymarketMarketData`: implementa el protocolo `MarketData` (`now`, `markets`, `market`, `books`). |
| `pmidas/venue/data_api.py` | Data API v2: historial de precios, rankings, PnL, posiciones, trades, holders y resoluciones. |
| `pmidas/explorer/store.py`, `schema.py` | El almacén DuckDB y su esquema. |
| `pmidas/explorer/collect.py`, `wallets.py`, `jobs.py` | Recolectores reanudables: mercados y precios; rankings, wallets y trades; hilos y ventanas de tiempo. |
| `pmidas/explorer/labels.py` | Etiqueta de series recurrentes (up/down de cripto, diarios). |
| `pmidas/explorer/cli.py` | `python -m pmidas.explorer.cli` y `main(argv)` para `pmidas explore`. |

Nada por encima de `venue/` ve JSON crudo ni tipos del SDK: todo sale como `Market`, `Outcome`,
`OrderBook` y los registros de lectura de `models.py` (`PricePoint`, `LeaderboardEntry`,
`PnlPoint`, `WalletPosition`, `TradeRecord`, `Holder`, `ResolutionState`, `EventInfo`, `Page`).

## 2. SDK oficial o clientes propios

**Decisión: clientes propios y delgados sobre httpx para leer; el SDK (`polymarket-client`)
queda para el broker en vivo.** Probé el SDK 0.23 (`PublicClient`) contra la red real y funciona,
pero:

- **Transporte cerrado.** `PublicClient` arma su `SyncTransport` por dentro: no hay forma de
  pasarle un cliente httpx, el contexto TLS de truststore, nuestro User-Agent ni un limitador sin
  tocar `_internal`. Esta red inspecciona HTTPS; si el truststore deja de bastar, no hay arreglo.
- **Reintentos cortos.** Solo reintenta 429 (dos veces, espera máxima 5 s) y nunca 5xx. Una
  recolección de horas necesita reintentar 502/503/524 y frenar de verdad cuando hay 429.
- **Sin ritmo por endpoint.** Los límites documentados son por familia (`/v2/prices-history`
  200 cada 10 s, `/v2/positions` 200, Gamma `/markets` 300...). Con el SDK habría que envolver
  cada llamada.
- **Modelos estrictos.** Pydantic estricto con `Decimal`: un campo nuevo o un `null` inesperado
  rompe la lectura entera. Nuestro parser es tolerante, se queda con lo que el explorador
  necesita (`feeType`, `feeSchedule.exponent`, `series`, `closedTime`...) y guarda el crudo en
  `Market.raw`.
- **Pruebas sin red.** Con httpx, `MockTransport` sirve JSON real recortado
  (`tests/fixtures/api/`) y las pruebas corren sin red en 1 s.

Lo que se pierde: el SDK sigue los cambios de la API sin trabajo nuestro. Para no divergir en lo
que importa, `tests/test_venue_polymarket.py::test_live_token_ids_match_the_official_sdk`
(marcada `network`) compara nuestra elección de ids de token con la del SDK en un mercado V2
vivo. Pasa hoy.

## 3. Fuentes y endpoints

| Dato | Endpoint | Notas |
|---|---|---|
| Mercados (abiertos y cerrados) | Gamma `GET /markets/keyset` | Máx. 100 por página, cursor `after_cursor`/`next_cursor`; `offset` da 422. `closed` vale `false` por defecto; `closed=any` exige filtro por id. `include_tag=true` trae tags. `order` usa nombres camelCase (`volumeNum`); en snake_case da 422 «order fields are not valid». |
| Un mercado (incluso resuelto) | Gamma `GET /markets/keyset?closed=any&condition_ids=...` | Varios ids como claves repetidas. |
| Libros | CLOB `POST /books` `[{"token_id": ...}]` | Hasta 100 por pedido. Llegan con bids ascendentes y asks descendentes (lo mejor AL FINAL); `parse_book` los ordena mejor-primero. Sirve con ids V1 y V2. |
| Hora del servidor | CLOB `GET /time` | |
| Historial de precios | Data `GET /v2/prices-history?token_id&interval=max&bucket_seconds=10800` | Hasta 10 000 puntos por página, cursor. El último punto es la liquidación (`bucket_seconds` 0). Con `start`/`end` explícitos el tramo máximo es 15 días. |
| Rankings | Data `GET /v2/leaderboard` | `time_period` day/week/month/all; `sort_by` PNL/VOLUME; `limit` ≤ 1000; al seguir el cursor se manda **solo** `cursor`. |
| PnL de un wallet | Data `GET /v2/user-pnl?user&interval=all&fidelity=1d` | Serie diaria; ~500 KB para un wallet grande. |
| Posiciones | Data `GET /v2/positions?user&status=CLOSED&sort_by=TIMESTAMP&sort_direction=DESC` | Al seguir el cursor hay que reenviar `user` (ancla). |
| Trades | Data `GET /v2/trades?user&taker_only=false&start=1` | Sin `start` solo devuelve los últimos ~3 años; `start=1` trae todo. |
| Holders | Data `GET /v2/holders?condition` | Agrupados por token. |
| Resoluciones | Data `GET /v2/resolutions?condition=a,b,...` | ≤ 20 por pedido. Filas nativas V2 traen `payouts` (micro-USDC); filas UMA traen `price` («0», «1», «0.5»; «69» = sin fijar). `parse_resolution` normaliza ambas a pagos en [0, 1]. |

Retirados (410): Data API v1, `lb-api` y `clob/prices-history`. `clob-v2.polymarket.com` no
resuelve desde esta red.

### Mercados V1 y V2

Conviven dos protocolos. `Market.protocol_version` lo dice. Los ids negociables son
`clobTokenIds` en V1 y `positionIds` en V2 (en los V2 vistos coinciden, pero se elige por
versión). La resolución se lee de `umaResolutionStatus` (V1) o `resolutionStatus` (V2); un
mercado cerrado con precios exactos 1/0 y estado no disputado cuenta como resuelto; con estado
`resolved` y precios fraccionarios que suman 1 (p. ej. 0.5/0.5) se guarda el pago en `payout`.

### Comisiones

`FeeSchedule` sale de `feesEnabled` + `feeSchedule {rate, exponent, takerOnly, rebateRate}` de
cada mercado (no de la tabla por categoría, que solo es respaldo cuando falta el esquema).
Fórmula: `fee = C × rate × (p·(1−p))^exponent`. Casi todos los mercados tienen `exponent` 1;
los de cripto antiguos (`feeType` `crypto_fees`) usan `rate` 0.25 con `exponent` 2.
`FeeSchedule` modela el exponente tal cual (`FeeSchedule.exponent`): a p = 0.95, la tasa
lineal equivalente en p = 0.5 cobraría 2.8 veces de más. El almacén guarda la tasa publicada
en `taker_fee_rate` y el exponente en `fee_exponent`; las filas escritas antes de este cambio
(que tenían la tasa lineal 0.0625) se corrigen solas al abrir el almacén para escribir.
`Market.fee_type`, `fee_rate` y `fee_exponent` conservan lo publicado. Los mercados de 2025 no traen campos de
comisión: no se cobraba.

### Categoría

Los mercados de 2025 en adelante ya no traen `category`. Se deduce de `feeType`
(`sports_fees_v3` → sports, `politics_elections_fees` → politics, `crypto_*` → crypto...;
`zero_fees` no dice nada) y, si no basta, de los tags (esports, mentions, weather, sports,
crypto, geopolitics, politics, economics, finance, tech, culture, en ese orden). Geopolítica no
tiene `feeType` (no cobra).

## 4. Límites de ritmo

Documentados (pedidos cada 10 s). El cliente usa la mitad (`--safety 0.5`), por host y por
familia: se aplica la regla más específica.

| Host | Familia | Documentado | Usamos |
|---|---|---|---|
| gamma-api | general | 4000 | 200/s |
| gamma-api | `/markets` | 300 | 15/s |
| gamma-api | `/events` | 500 | 25/s |
| data-api | general (`/v2/*`) | 800 | 40/s |
| data-api | `/v2/trades` | 300 | 15/s |
| data-api | `/v2/positions`, `/v2/activity`, `/v2/prices-history` | 200 | 10/s |
| data-api | `/v2/user-pnl` | 200 | 10/s |
| clob | general | 9000 | 450/s |
| clob | `/book` | 1500 | 75/s |
| clob | `/books` | 500 | 25/s |

Cloudflare suele demorar en vez de rechazar. Si llega un 429, el cliente espera lo que diga
`Retry-After` (o una espera creciente con azar) y **baja a la mitad** el ritmo de esa familia;
se recupera un 10 % por minuto sin errores. En las pruebas reales de hoy no apareció ningún 429.

## 5. El almacén: `data/explorer.duckdb`

Un solo escritor a la vez (lo garantiza `data/explorer.lock`); se puede leer con
`read_only=True` cuando nadie escribe. Fechas en `TIMESTAMPTZ` UTC. Escrituras idempotentes
(`INSERT OR REPLACE` por clave primaria): repetir una corrida no duplica nada.

**Leer mientras se recolecta.** DuckDB deja el archivo a un solo proceso, y en Windows nadie
más puede ni leerlo mientras tanto. Por eso el recolector publica una **copia de lectura**,
`data/explorer_snapshot.duckdb`, al empezar, cada `--snapshot-minutes` (30) y al terminar. La
copia la hace DuckDB dentro del proceso que escribe, entre dos escrituras, así que siempre es
coherente: tarda unos segundos por GB. Para leer, usá
`pmidas.explorer.snapshot.open_for_reading()`: abre el almacén si está libre y la copia si
está ocupado (`store.snapshot_time` dice de cuándo es). La copia guarda los datos, no las claves:
es solo para leer. En Windows no se puede reemplazar mientras alguien la lee; el recolector
reintenta a los 5 minutos.

| Tabla | Clave | Contenido |
|---|---|---|
| `markets` | `condition_id` | Mercado: pregunta, slug, evento, categoría, tags, versión, neg-risk, estado, `resolved`, `winner_index` (NULL si no hay un único ganador), fechas (`start_time`, `end_time`, `closed_time`, `game_start_time`), volumen y liquidez USD, tick, tamaño mínimo, comisiones (`taker_fee_rate`, `fee_type`, `fee_rate`, `fee_exponent`), serie (`series_slug`, `recurrence`) y `recurring_kind`. |
| `outcomes` | `token_id` | Resultado de cada mercado: índice, etiqueta, último precio, `winner`, `payout` (1/0, o fracción). |
| `events` | `event_id` | Evento que agrupa mercados: título, categoría, tags, neg-risk, serie, fechas, volumen. |
| `prices` | `token_id, ts, bucket_seconds` | Historial: precio por bucket. `bucket_seconds` 0 = punto de liquidación. |
| `price_fetches` | `token_id, bucket_requested` | Qué token ya se bajó (`ok`/`empty`/`error`), cuántos puntos y su rango. Es la cola de trabajo de precios. |
| `leaderboard` | `snapshot_date, time_period, category, sort_by, wallet` | Rankings, una foto por día UTC. |
| `wallet_pnl` | `wallet, ts` | Serie diaria por wallet: PnL realizado, no realizado, económico, comisiones, volumen, trades, depósitos y retiros (NULL = no disponible, nunca cero). |
| `wallet_positions` | `wallet, token_id, status` | Posiciones cerradas más recientes de cada wallet: precio medio, acciones, PnL realizado, primera entrada, último evento, mercado. Solo `CLOSED`: ver la advertencia sobre las perdedoras sin cobrar en §7. |
| `trades` | `trade_key` | Llenados (maker y taker) de los mejores wallets. |
| `collect_runs` | `kind, unit` | Estado de cada unidad de trabajo: `running`/`done`/`error`, cursor, filas, páginas, parámetros. Es lo que permite reanudar. |

Índices extra: `outcomes(condition_id)`, `wallet_positions(condition_id)`, `trades(condition_id)`.

**Otros archivos del explorador.** `data/explorer_sample.duckdb` es el almacén aparte de la muestra al azar de wallets (`pmidas explore sample`, ver [GANADORES.md](GANADORES.md)): sus propias tablas (`sample_*`) y las posiciones y trades de los wallets sorteados. `reports/lentes/` guarda el resultado de cada lente, `reports/backtests/` las fichas del backtest, `reports/scans/` los escaneos en vivo (`pmidas explore scan`) y `reports/AAAA-MM-DD_explorador.md` el informe que las junta.

`recurring_kind` marca las series que inflan los conteos: `updown_5m`, `updown_15m`,
`updown_1h`, `updown_4h`, `updown_1d`... (cripto sube/baja), `intraday_<n>` (otras series de
menos de un día) y `daily` (series diarias que no son deporte: clima, precio de cierre...). NULL =
mercado «normal». Los deportes diarios no se marcan: cada partido es distinto.

## 6. Recolectar

```powershell
uv run python -m pmidas.explorer.cli collect all          # todo, en orden
uv run python -m pmidas.explorer.cli status               # filas, fechas, categorías, avance
```

`collect all` hace, en este orden: `leaderboard` → `wallets` → `trades` → `markets` → `prices` (lo de personas tarda unos 4 minutos; el primer barrido de mercados, una o dos horas —son más de un millón con volumen ≥ 1000 USD, unos 300 por segundo—; los precios, muchas horas, a unos 10 tokens por segundo).
Cada uno se puede correr suelto (`collect markets`, `collect prices`...).

| Recolector | Unidad (se reanuda por unidad) | Qué baja |
|---|---|---|
| `markets` | un mes de fecha de fin (`2025-03\|vol>=1000`) + «futuro» | Mercados cerrados desde `--since` (2025-01-01) con volumen ≥ `--market-min-volume` (1000 USD). Varios meses a la vez, un cursor por mes guardado tras cada página. Un mes ya completo no se relee si terminó hace más de 7 días; los recientes se releen (para recoger resoluciones tardías) cuando su última lectura tiene más de 12 h. |
| `leaderboard` | un ranking del día | 4 ventanas × 12 categorías × PNL/VOLUME a `--depth` filas (1000); el histórico general por PnL a `--deep-depth` (5000). |
| `wallets` | un wallet | Para los `--top` (400) del ranking histórico por PnL: serie diaria de PnL y las `--max-positions` (2000) posiciones cerradas más recientes. |
| `trades` | un wallet | Los `--max-trades` (5000) llenados más recientes de los `--trades-top` (50) primeros. |
| `prices` | un token | Historial completo (bucket 3 h) de un token por mercado binario resuelto con volumen ≥ `--price-min-volume` (5000 USD), sin series recurrentes (salvo `--include-recurring`). Orden: por turnos entre categorías y al azar dentro de cada una (un azar fijo, para poder reanudar); así una recolección a medias es una muestra pareja de todas las categorías. La primera corrida (11-dic, 21:02–23:02 hora de Bolivia) fue de mayor a menor volumen: los 68 147 mercados más grandes entraron primero, y hasta que termine todo, el resto es una muestra al azar. Por eso conviene estratificar por volumen al analizar datos parciales. Con `--price-order volume` se vuelve al orden por volumen. |

Cortar es seguro (Ctrl+C, apagar el PC, perder la red): al volver a correr el **mismo comando**
sigue donde quedó. `--max-minutes N` corta ordenadamente tras N minutos. `--refresh` rehace lo
terminado. El avance va a la pantalla, a `logs/explorer_collect.json` (lo lee `status` cuando
el almacén está ocupado) y los avisos a `logs/explorer.log`.

Para una muestra rápida en otro archivo:
`uv run python -m pmidas.explorer.cli --db data\muestra.duckdb collect markets --since 2026-11-01 --max-pages 2`.

## 7. Advertencias para quien analice

- **Perdedoras sin cobrar.** Una posición que perdió vale 0 y casi nadie la «cobra», así que no pasa a `CLOSED`: queda en la lista `OPEN` como `redeemable`. El recolector de wallets solo baja `CLOSED`, de modo que el PnL que sale de `wallet_positions` es **optimista**. Además, la lista `OPEN` trae una sola página de 500: un wallet que la llena pierde las perdedoras más viejas. La muestra (`sample.py`) lee las dos listas y descarta los meses que el tope deja incompletos; para medir a quién le va bien, usar la muestra.
- **V1 y V2 conviven.** Ids, campos de resolución y colateral (USDC.e en V1, pUSD en V2) difieren.
  Filtrar o separar por `protocol_version` cuando importe.
- **Granularidad.** El historial completo es de 3 h (o 12 h). Más fino solo para los últimos 30
  días. Además, la historia vieja pedida a 3 h llega **espaciada a 12 h** aunque diga
  `bucket_seconds` 10800: en la muestra, todo lo anterior a julio de 2026 viene cada 12 h y desde
  julio cada 3 h. Medir el espaciado real (`ts` consecutivos), no confiar en la etiqueta.
- **Cuándo se conoce un precio.** `ts` es el inicio del bucket y el precio resume lo operado
  hasta su final. Ejemplo: en «¿Sin cambio de tasas tras la reunión de la Fed de abril de
  2026?», el punto de las 12:00 del 29-abr (marcado 10800) ya refleja la decisión de las 18:00.
  Regla única para lentes y backtest (`pmidas/explorer/history.py`): ancho efectivo =
  max(`bucket_seconds`, min(hueco con el punto anterior del mismo token, 12 h)); el primer
  punto usa el hueco con el siguiente; el precio se conoce en `ts` + ancho efectivo. Un bucket
  que falta solo retrasa el dato, nunca lo adelanta.
- **A qué hora corresponde un precio.** Comparado hora por hora con el libro de Kalshi en 12 000
  partidos de EE. UU., el precio de un punto se parece más al mercado del **inicio** de su bucket
  que al del final. Con buckets de 3 h queda a 0,74 puntos de Kalshi al inicio y a 1,00 al final;
  con los de 12 h, a 2,07 y a 2,75. El precio se conoce al final, pero cuenta lo que pasaba al
  inicio. Por eso `prices_at` devuelve también `price_ts` (el inicio), y todo dato de afuera que se
  compare con ese precio se lee a esa hora, nunca en t. El ejemplo de la Fed de arriba es el último
  punto antes del cierre: ese sí reflejaba algo posterior, pero se conoce después del cierre y
  nunca entra en una decisión.
- **Precios después del cierre.** Los historiales siguen después de `closed_time` y terminan
  con el punto de liquidación (`bucket_seconds` 0, precio 0/1): ninguno de los dos se puede
  operar.
- **Cierres anticipados.** Unos 83 000 mercados resueltos cerraron más de un día antes de su
  `end_time` programado (los «¿pasará X antes de tal fecha?» cierran cuando X pasa). Anclar las
  decisiones en `end_time` o en el calendario, nunca en `closed_time`, que se conoce después.
- **Series recurrentes.** Los up/down de cripto de 5 y 15 minutos son miles por día (≈ 1 300
  diarios con volumen ≥ 1000 USD en dic-2026, más de un tercio del total). Cualquier conteo,
  tasa de acierto o calibración sin filtrar `recurring_kind` queda dominada por ellos. También
  hay series de props deportivos enormes (un solo día de UEL trajo 1 852 mercados).
- **Sesgo de supervivencia en los rankings.** El ranking solo muestra a quien hoy está arriba;
  los que perdieron no aparecen. `all` es **PnL realizado** de toda la vida; las ventanas
  finitas son cambio de patrimonio marcado a mercado: no son comparables. El primero del
  ranking histórico no opera desde ene-2025. El volumen del ranking va en acciones, no en USD.
- **Posiciones bajo el wallet del ranking.** El ranking puede listar la wallet proxy y la API de
  posiciones devolver la de la cuenta; se guardan bajo la del ranking para poder unir.
- **Mercados V2 sin volumen.** Muchos V2 cerrados traen `volumeNum` nulo (sin operaciones);
  con el filtro de volumen quedan fuera.
- **Tamaño mínimo de orden.** La documentación dice que `orderMinSize` es nocional en USDC; el
  modelo lo trata como acciones. Sin verificar contra una orden real.
- **Universo abierto enorme.** Más de 80 000 mercados abiertos (casi todo props deportivos),
  ~8 KB cada uno con tags. `PolymarketMarketData` admite `min_liquidity_usd` /
  `min_volume_usd` y guarda el universo 5 minutos. Medido el 11-dic: con liquidez ≥ 10 000 USD
  son 9 696 mercados (5 940 V1, 3 756 V2) y tarda 39 s; con ≥ 1 000 USD, 39 082 y 151 s; sin
  filtro, varios minutos.
- **Deporte domina.** En la primera recolección (mercados cerrados con volumen ≥ 1000 USD),
  más de tres cuartos de los mercados no recurrentes son deportes y esports. Comparar entre
  categorías, no sobre el total.

## 8. Consultas útiles

```sql
-- mercados resueltos por mes y categoría, sin series recurrentes
SELECT date_trunc('month', closed_time) AS mes, category, count(*)
FROM markets WHERE resolved AND recurring_kind IS NULL GROUP BY ALL ORDER BY 1, 3 DESC;

-- precio 24 h antes del cierre contra el resultado (calibración)
SELECT m.category, o.winner, p.price
FROM markets m JOIN outcomes o ON o.condition_id = m.condition_id AND o.outcome_index = 0
JOIN prices p ON p.token_id = o.token_id AND p.bucket_seconds > 0
WHERE m.recurring_kind IS NULL
  AND p.ts = (SELECT max(ts) FROM prices q WHERE q.token_id = o.token_id AND q.bucket_seconds > 0
              AND q.ts <= m.closed_time - INTERVAL 24 HOUR);
```
