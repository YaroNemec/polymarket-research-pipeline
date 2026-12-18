# Arquitectura de Midas para Polymarket

## En una figura

```
                 ┌──────────── explorer: investiga, nunca opera ─────────────┐
 APIs públicas ─►│ collect ─► store (DuckDB) ─► lenses ─► backtest ─► report │
                 └──────────────────────────────┬─────────────────────────────┘
                                                │ la MISMA hoja (leaf) que ganó en el backtest
                 ┌──────────── sistema: opera con guardas ▼──────────────────────────────┐
 Polymarket ────►│ MarketData ─► leaves (valor justo) ─► trunk (tamaño, presupuestos)     │
 (Gamma, CLOB,   │   ─► planner (puro) ─► risk (guardas) ─► executor (dry / paper / live) │
  Data API v2)   │   ─► journal (SQLite) + reconciler + logs/last_run.json                │
                 └───────────────────────────────────────────────────────────────────────┘
```

El explorador busca **dónde hay ventaja** con datos históricos. Lo que pasa sus filtros se
convierte en una hoja de `stratia`, y esa misma hoja corre después en el sistema: no hay una
versión «de backtest» y otra «de verdad».

## Cómo se corresponde con Midas de Binance

| Midas Binance | Midas Polymarket | Para qué |
|---|---|---|
| `stratia/leaves` | `pmidas/stratia/leaves` | ideas: cada hoja da el valor justo de algunos tokens |
| `stratia/trunks` | `pmidas/stratia/trunks` | reparto: tamaño, presupuesto por estrategia, topes, salidas |
| `Backtester/bt` | `pmidas/explorer/backtest.py` | la misma hoja sobre historia, con comisiones y llenados |
| `core/binance_client_manager.py` | `pmidas/venue/` | acceso al mercado (lectura) y a la cuenta (órdenes) |
| `scripts/rebalance_plan.py` + `core/trade_manager.py` | `core/planner.py` + `core/executor.py` | plan puro, ejecución con fallas aisladas |
| `core/risk_manager.py` (KILL, HALT, drawdown) | `core/risk.py` | guardas antes de mandar nada |
| `core/reconciler.py` | `core/reconciler.py` | estado real de la cuenta contra lo esperado |
| `scripts/rp_hmm.py` | `core/runner.py` + `cli.py` | una corrida completa |
| `deploy/systemd` | `deploy/systemd` + `deploy/windows` | piloto automático en Linux y en Windows |
| `logs/last_run.json` | `logs/last_run.json` | qué pasó en la última corrida, legible por máquina |

Lo que **no** se copia: la maraña de procesos y colas de `core/orchestrator.py`. Aquí una corrida
es una función que se llama cada N minutos (programador del sistema o `pmidas loop`).

## Una corrida, paso a paso

1. Lee la configuración: `.env` (claves, modo, topes `SAFETY_*`) y `config/pmidas.toml` (hojas
   activas, parámetros, presupuestos).
2. Si existe `state/KILL` o `state/HALT`, no opera.
3. `MarketData.markets()` trae el universo operable.
4. Cada hoja elige sus mercados con `select()` (solo metadatos, barato).
5. `MarketData.books()` trae los libros de esos mercados. `Broker.portfolio()` trae la cartera.
6. Con todo eso se arma un `Snapshot`: lo único que ven las hojas.
7. Cada hoja emite `Signal`s: valor justo, confianza, ventaja mínima y cuándo resuelve.
8. El tronco convierte las señales en `Target`s: cuántas acciones tener de cada token.
9. El planner (puro) decide por token: `HOLD`, `BUY`, `SELL` o `SKIP`, siempre con el motivo.
   También decide qué órdenes abiertas cancelar y qué órdenes limitadas poner.
10. Risk (puro) deja pasar, recorta o bloquea, y puede detener la corrida entera.
11. El executor manda cada orden por separado: si una falla, las demás siguen.
12. Todo queda en `state/journal.sqlite` y en `logs/last_run.json`. Si algo falló, el proceso
    sale con código 1 y el programador del sistema lo marca como fallido.

## Modos

| Modo | Cómo se pide | Qué hace |
|---|---|---|
| `dry` (por defecto) | `pmidas run` | lee datos reales y públicos, imprime el plan exacto, no manda nada |
| `paper` | `pmidas run --paper` | simula llenados contra los libros reales; cartera en `state/paper.json` |
| `live` | `PMIDAS_LIVE=1` **y** `pmidas run --live` | dinero real, con claves y topes `SAFETY_*` |

## Seguros

- Topes por orden, por mercado, por evento y total; pérdida máxima diaria; drawdown máximo; archivos `KILL` y `HALT`.
- Por defecto, **órdenes limitadas post-only** (maker). Los makers no pagan comisión y no corren
  carreras de latencia: se espera a que un apurado llegue a nuestro precio.
- Nunca se paga más que `Target.max_buy_price` ni se vende por debajo de `Target.min_sell_price`.
- Comisión taker = `acciones × tasa × p × (1 − p)`; la tasa depende de la categoría del mercado.
  La ventaja que pide cada hoja se mide **después** de comisiones.

## El explorador

`collect` baja datos públicos a `data/explorer.duckdb`: mercados, resoluciones, precios
históricos, trades, ranking de traders y PnL por wallet. Una recolección completa tarda horas;
mientras escribe, el resto lee la copia `data/explorer_snapshot.duckdb` que publica cada 30
minutos (`snapshot.open_for_reading()` elige solo). Cada **lente** responde una pregunta con
datos y devuelve una ficha: ventaja estimada con intervalo de confianza, número de eventos
independientes, retorno anualizado considerando el capital inmovilizado, peor caso, capacidad
(cuánto dinero aguanta) y si depende de velocidad. `report` ordena las fichas.

Las piezas del explorador:

| Pieza | Archivo | Qué hace |
|---|---|---|
| Disponibilidad | `explorer/history.py` | Fija cuándo se conocía cada precio. Es la única regla contra mirar el futuro, y la usan las lentes y el backtest. |
| Evaluación | `explorer/evaluation.py` | Calcula lo que habría costado comprar a ese precio (ask, tick, comisión) y cómo le fue a un conjunto de operaciones. |
| Lentes | `explorer/lenses/*.py` | Cada archivo con `LENS` se descubre solo. Están `calibracion`, `casi_seguros`, `consistencia`, `eeuu`, `ganadores`, `estructurales` y `recompensas`. `explorer/us_markets.py` clasifica deportes y política de EE. UU. por lo que dice cada mercado (nunca por su volumen ni su resultado). |
| Estadística | `explorer/stats.py` | Intervalos por bootstrap agrupado por evento, Wilson, Benjamini-Hochberg y drawdown. |
| Backtest | `explorer/backtest/` | Corre la hoja, el tronco, el planificador, las guardas y el ejecutor reales sobre libros sintéticos armados con la historia. |
| Muestra | `explorer/sample.py` | Toma wallets al azar en su propio almacén (`data/explorer_sample.duckdb`), porque el ranking solo muestra a los que ganaron. |
| Escaneo | `explorer/scan.py` | Lee en vivo los sets negRisk y las escaleras de umbrales y los guarda en `reports/scans/`. |
| Informe | `explorer/report.py` | Pone todas las fichas en la misma escala y escribe `reports/AAAA-MM-DD_explorador.md`. |

Las preguntas que ya tienen respuesta, con sus resultados:

1. ¿Cuántas cuentas ganan **de forma consistente** y qué hacen distinto? Ver [GANADORES.md](GANADORES.md).
2. ¿Los precios están bien calibrados? Por ejemplo, ¿lo que cotiza a 90¢ gana el 90 % de las veces?
   Ver [ESTRATEGIAS.md](ESTRATEGIAS.md).
3. ¿Cuánto rinde, y con qué riesgo de cola, comprar lo casi seguro cerca del cierre? Ver
   ESTRATEGIAS.md y [BACKTEST.md](BACKTEST.md).
4. ¿Cuánto rinden las inconsistencias entre mercados relacionados? Por ejemplo, sumas de un
   conjunto `negRisk` distintas de 1. Ver GANADORES.md §3.5.

Para sumar una pregunta, crea `explorer/lenses/<nombre>.py` con una clase `Lens` y `LENS = ...`;
`pmidas explore lens <nombre>` y `report` la encuentran solas.

## Los oráculos

Un oráculo convierte datos de afuera en una probabilidad. Por ejemplo: corridas de modelos
meteorológicos, volatilidad de opciones, cuotas de casas de apuestas o tu propio juicio. Detalle y
resultados en [ORACULOS.md](ORACULOS.md).

| Pieza | Archivo | Qué hace |
|---|---|---|
| Contrato | `oracles/base.py` | `Oracle` (`applies`, `forecast`, `backtest_frame`), el marco `FRAME_COLUMNS` y `check_frame`, que rechaza lo que mira el futuro. `Forecast` vive en `models.py`. |
| Precios | `oracles/prices.py` | Baja historias de mercados recurrentes a una caché propia y les aplica la misma regla de disponibilidad del explorador. |
| Medición | `oracles/scoring.py`, `report.py` | Brier contra el mercado, peso de confianza, umbral elegido en el descubrimiento y veredicto en la confirmación, en la escala de las fichas del explorador. |
| Diario | `oracles/journal.py` | SQLite en `state/`. Guarda cada pronóstico en vivo y cada juicio tuyo con el precio de ese momento, más los resultados. |
| Vista de afuera | `oracles/base_rates.py` | Cómo terminaron los mercados parecidos, para `pmidas oracle juicio`. |
| Oráculos | `oracles/<nombre>.py` y `<nombre>_data.py` | Cada archivo con `ORACLE` se descubre solo. |
| Hoja | `stratia/leaves/oracle_edge.py` | Precio justo = mercado + peso × (oráculo − mercado). El corredor le pasa los pronósticos frescos del diario en `Snapshot.forecasts`. |

## Cómo agregar una estrategia

1. Un archivo en `pmidas/stratia/leaves/<nombre>.py` con una clase que tenga `name`, `select()` y `signals()`.
2. Registrarla en `config/pmidas.toml` con sus parámetros y su presupuesto.
3. Backtest en el explorador con la misma clase.
4. Una temporada en `paper`. Recién después, `live` con topes chicos.

## Polymarket en diciembre de 2026

- Los mercados nuevos se crean en el **Protocolo V2** desde nov-dic de 2026; los viejos siguen en
  CTF (V1). El adaptador maneja los dos (`Market.protocol_version`).
- El colateral es **pUSD** (ERC-20 en Polygon, respaldado por USDC).
- Se retiraron la Data API v1, el historial de precios del CLOB y `lb-api`: todo está en
  `data-api.polymarket.com/v2`. El historial completo existe en buckets de 3 h o 12 h; los más
  finos solo cubren los últimos 30 días.
- SDK oficial: `polymarket-client` (`PublicClient` para leer, `SecureClient` para operar).
- Copia local de la documentación: `docs/polymarket-api/` (índice en `llms.txt`).

## Carpetas

```
pmidas/
  models.py           tipos compartidos (contratos)
  paths.py            rutas del proyecto (Windows y Linux)
  config.py           .env + config/pmidas.toml
  cli.py              pmidas run | status | kill | explore ... | oracle ...
  venue/              base.py (contratos), polymarket.py, live.py, paper.py, fake.py
  stratia/            base.py (contratos), registry.py, leaves/, trunks/
  core/               fees, planner, risk, executor, journal, reconciler, runner
  explorer/           store, snapshot, collect, history, stats, lenses/, backtest/, sample, scan, report, cli
  oracles/            base, prices, scoring, report, journal, base_rates, live, cli y un módulo por oráculo
config/pmidas.toml    hojas activas, parámetros y presupuestos (sin secretos)
deploy/               install.ps1 / install.sh, run.*, oracles.*, windows/, systemd/
docs/                 ARQUITECTURA, CONVENCIONES, OPERAR, DATOS, ESTRATEGIAS, GANADORES, BACKTEST, ORACULOS, oraculos/
state/ logs/ data/ reports/   estado y datos locales (fuera de git)
```
