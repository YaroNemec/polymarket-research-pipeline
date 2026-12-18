# Backtest: la misma hoja sobre la historia

El backtest repite una estrategia (una hoja de `pmidas/stratia/leaves` más el tronco) sobre la
historia del explorador, paso a paso, con **el mismo código que corre en vivo**: la hoja y el
tronco no saben si están en un backtest. Lo que gana o pierde aquí es lo que esa misma clase
habría hecho con lo que se sabía en cada momento.

Código: `pmidas/explorer/backtest/` y `pmidas/explorer/backtest_cli.py`. Pruebas:
`tests/test_explorer_backtest*.py`. Solo lectura: no firma, no opera, no usa la red.

## 1. Cómo funciona

```
almacén (copia de lectura) ──► load_data: mercados del periodo + caminos de precio (una vez)
                                   │
   cada paso (3 h por defecto)     ▼
   reloj simulado t ─► HistoricalMarketData.markets()   mercados abiertos en t, sin datos del futuro
                    ─► hoja.select(universo, t)          (la clase real)
                    ─► libros sintéticos de lo elegido   precio conocido en t ± medio spread
                    ─► Snapshot(t, mercados, libros, cartera, historia recortada en t)
                    ─► hoja.signals ─► tronco.targets    (las clases reales, vía stratia.registry)
                    ─► core.planner.build_plan           (el mismo planner: órdenes post-only)
                    ─► core.risk.evaluate                (las mismas guardas)
                    ─► core.executor.execute(broker)     (el mismo ejecutor)
                    ─► BacktestBroker sobre venue.ledger.Ledger (el libro de cuentas de paper)
   llenados, cobros al resolverse, equity marcado ─► métricas ─► ficha + JSON
```

### Qué ve la estrategia en el instante t (y qué no)

| Dato | En el backtest |
|---|---|
| Mercado visible | solo si `start_time ≤ t < closed_time`. Un mercado «¿pasará X antes de tal fecha?» que cerró 10 días antes porque X pasó desaparece en su cierre real, sin avisar por qué. |
| `closed_time`, ganador, pago, `resolution_status` | vacíos mientras el mercado opera. |
| `volume_usd` | un valor fijo igual para todos (`--volumen-supuesto`, 10 000): el almacén solo tiene el volumen FINAL, que es información del futuro. Así el filtro de volumen de una hoja actúa como el filtro del universo en vivo sin filtrar con el futuro. |
| `liquidity_usd` | `None` (la hoja de demostración lo ignora, como cuando el adaptador no la informa). |
| `tick_size` | 0.01 en la vista del mercado; los libros usan el tick dinámico real (0.001 más allá de 4 ¢ / 96 ¢). El tick guardado (0.001 casi siempre) es el del final. |
| Precios | un punto de historia se conoce al **final** de su bucket: `available_at = ts + ancho`, con ancho = max(bucket_seconds, min(hueco con el punto anterior, 12 h)). La historia anterior a julio de 2026 viene cada 12 h aunque diga 3 h: su precio se conoce 12 h después, no 3 h. Regla única en `pmidas/explorer/history.py` (`tradable_points_sql`), compartida con las lentes. |
| Puntos de liquidación (`bucket_seconds = 0`) y puntos después del cierre | nunca: ni en libros, ni en la historia que ve la hoja, ni para llenar órdenes. |
| Historia (`snap.history`) | `PathHistory`: el mismo contrato que `StoreHistory`, recortado en t. Pedir precios «hasta 2030» devuelve solo lo conocido en t. |
| Lado No | 1 − Sí (solo se recolecta la historia del Sí). |

### Libros sintéticos

Una historia de precios no es un precio operable. En cada paso, cada token con un precio
conocido de hace menos de `--edad-max-precio` (2 días) recibe un libro:

- ask = precio + medio spread, redondeado **hacia arriba** al tick (máximo 0.999);
- bid = precio − medio spread, redondeado **hacia abajo**;
- `--niveles` niveles por lado de `--profundidad` acciones cada uno.

Sin precio reciente no hay libro: no se opera ese token (menos operaciones, nunca más).

### Llenados

- **maker** (el camino real; por defecto): el planner pone órdenes post-only, como en vivo. Una
  compra a L se llena solo cuando un precio que se conoció **después** de ponerla, de un bucket
  que **empezó** después de ponerla, queda en L − 1 tick o menos (atravesar, no tocar: tocar L
  nos dejaría detrás de la fila). Nunca en el mismo paso en que se pone. Se llena a L, sin
  comisión (los makers no pagan hoy), hasta `--profundidad` acciones por token y paso.
  Consecuencia realista: solo se compra cuando el precio baja (selección adversa). Como solo se
  ve un precio por bucket (3 o 12 h), las bajadas breves que vuelven no llenan: el resultado
  maker tiende a ser pesimista.
- **taker** (solo investigación: el planner real nunca cruza): cada objetivo de compra se vuelve
  una orden FAK al precio máximo del tronco, que barre el ask sintético y paga la comisión
  `acciones × tasa × (p(1−p))^exponente` del mercado (`taker_fee_rate`, `fee_exponent`;
  `fee_type` vacío = sin comisión, como en 2025). El tronco pasa a calcular con comisión taker.

### Resolución y cobro

Al llegar `closed_time` se cancelan las órdenes abiertas del mercado. Las tenencias se cobran a
su pago (1/0, o 0.5/0.5 en las resoluciones partidas) en `closed_time + --demora-resolucion`
(6 h): hasta entonces el capital queda inmovilizado. Lo que sigue abierto al final del periodo
se valora al último precio conocido y se marca como «abierta al final».

### Dependencia entre mercados

Los resultados se agrupan por **evento**: mercados del mismo `event_id` y hermanos negRisk
(`neg_risk_id`) forman un solo grupo (`history.cluster_ids`). La ventaja por dólar se estima con
`stats.ratio_estimate` remuestreando grupos enteros: diez mercados de un mismo partido son una
apuesta, no diez.

## 2. Diferencias con la corrida en vivo

| En vivo (`core/runner.run_once`) | En el backtest |
|---|---|
| Universo de Polymarket filtrado por volumen y liquidez actuales (`[data]`) | Universo del almacén: mercados resueltos, binarios, no recurrentes, con volumen FINAL ≥ `--volumen-minimo` (5000) y con historia. Es una selección con información futura que el motor no puede quitar (no se sabe qué volumen tenían en t). |
| `Outcome.price` en todo el universo | `None` en el universo (llenar 30 000 precios por paso dominaría el tiempo); los mercados del snapshot sí lo traen. Las hojas deben leer precios de los libros, como hacen las actuales. |
| Libros reales | Libros sintéticos (arriba). |
| PaperBroker: llena contra los libros de cada corrida | BacktestBroker: misma `Ledger`, llenados por precios que atraviesan el límite (más conservador con un medio spread > 0). |
| Topes `SAFETY_*` de `.env` | Opciones `--tope-*` (10 / 25 / 50 USD, total = capital); el backtest nunca lee `.env`. |
| Pérdida diaria y drawdown: detienen y escriben `state/HALT` | Apagados por defecto (un HALT espera a una persona); `--perdida-diaria` y `--max-drawdown` los encienden: tras un drawdown no se compra más hasta el final. |
| Journal, `last_run.json`, KILL/HALT, reconciliación, guarda de reloj y de universo vacío | No existen en el backtest. |
| Hojas con `VALIDATED = False` rechazadas en live | Se pueden probar (para eso existe el backtest); la ficha lo recuerda. |

Lo que es idéntico: la clase de la hoja, el tronco (construido por `stratia.registry.build_trunk`),
`core.planner.build_plan`, `core.risk.evaluate`, `core.executor.execute`, `venue.ledger.Ledger`,
`core.exposure` (marcas, exposición por mercado/evento/total) y `core.fees`. Los parámetros de
la hoja, del tronco, de `[planner]` y `min_minutes_to_close` de `[risk]` salen de
`config/pmidas.toml` (salvo `--sin-config`); `--param` y `--tronco` los cambian.

## 3. Cómo se corre

```powershell
# una corrida
uv run python -m pmidas.explorer.backtest_cli demo_near_certainty --desde 2026-01-01 --hasta 2026-12-01
# lo mismo cruzando el spread (investigación)
uv run python -m pmidas.explorer.backtest_cli demo_near_certainty --desde 2026-01-01 --hasta 2026-12-01 --ejecucion taker
# walk-forward: elige en el entrenamiento, prueba después del corte
uv run python -m pmidas.explorer.backtest_cli favorite_hold --desde 2026-01-01 --hasta 2026-12-01 `
    --corte 2026-08-01 --medir-prima --grid min_price=0.85,0.90,0.95 --ejecucion taker
```

Opciones útiles: `--paso 3h|12h|1d`, `--medio-spread 0.005`, `--capital 1000`, `--presupuesto`,
`--param clave=valor` (JSON o texto; listas en JSON: `--param 'exclude_categories=["sports"]'`),
`--tronco kelly_fraction=0.1`, `--volumen-minimo`, `--no-guardar`, `--salida`.

Mientras la recolección corre, el backtest lee la **copia de lectura** (`data/explorer_snapshot.duckdb`,
renovada cada 30 minutos) y dice de qué hora es. Abre, carga en bloque y cierra enseguida.

## 4. Cómo leer el resultado

- **PnL y retorno sobre capital**: lo que ganó la cuenta simulada (capital inicial `--capital`).
- **Ventaja por dólar [IC 95 %]**: PnL / costo de todas las posiciones, con intervalo por
  remuestreo de eventos. Si el intervalo incluye 0, no hay evidencia de ventaja.
- **Eventos**: grupos independientes detrás del número. Con menos de 30, el veredicto nunca pasa de «dudosa».
- **Acierto**: fracción de posiciones cobradas que pagaron 1.
- **Max drawdown**: peor caída del equity marcado paso a paso.
- **Rotación**: dólares comprados / capital. **Capital usado**: fracción del equity en posiciones y órdenes.
- **Exposición máxima por evento** y **peores pérdidas**: el riesgo de cola, con la pregunta.
- **Veredicto** de la ficha: «prometedora» solo fuera de muestra, con ≥ 30 eventos y el IC por
  encima de 0; «descartada» si el IC está entero bajo 0; si no, «dudosa». Un resultado de
  entrenamiento (parámetros elegidos con esos datos) nunca pasa de «dudosa».

El JSON (`reports/backtests/<hoja>_<fecha>.json`) tiene el formato que lee el reporte:
`snapshot_time`, `generated_at`, `source = "backtest"`, `params`, `cards` (fichas
`StrategyCard`) y `metrics` (todo lo anterior, más PnL mensual, por categoría y contadores de
órdenes y bloqueos).

## 5. Resultados obtenidos (copia de lectura del 2026-12-12 01:32 UTC)

**Datos.** La recolección de precios iba por 15 800 de 237 184 tokens: el universo del backtest
tenía 16 951 mercados con historia y 3,18 millones de puntos (2026-01-01 a 2026-12-11). La
recolección trae los precios **por volumen final descendente dentro de cada categoría**, así que
esta muestra es la parte de más volumen final de cada categoría. Eso es una selección con
información futura que puede ir **en contra** de los favoritos: en esta misma muestra, el quintil
de más volumen final tuvo más sorpresas (los favoritos ganaron un 90,9 % a precio medio 0,948)
que los quintiles del medio (94,5 % a 0,952). Todo lo de abajo hay que repetirlo cuando
termine la recolección.

### La hoja de demostración (`demo_near_certainty`, parámetros de `config/pmidas.toml`)

Compra lo que cotiza entre 0,90 y 0,98 en las 72 h antes del fin, suponiendo que gana el 97 %
(`assumed_fair`, un número escrito a mano). Capital 1000 USD, paso 3 h, topes 10/25/50 USD.

| Corrida | PnL | Ventaja por dólar [IC 95 %] | Eventos | Posiciones | Acierto | Veredicto |
|---|---|---|---|---|---|---|
| maker (camino real), ene–dic | −993 USD | −13,8 % [−19,2 %, −8,9 %] | 254 | 329 | 77,1 % | descartada |
| taker (investigación), ene–dic | −997 USD | −6,3 % [−9,2 %, −3,4 %] | 469 | 678 | 86,3 % | descartada |
| taker, ene–jun (puntos de 12 h) | −425 USD | −7,8 % [−13,5 %, −2,3 %] | 169 | 225 | 84,9 % | |
| taker, jul–dic (puntos de 3 h) | −806 USD | −5,6 % [−8,6 %, −2,5 %] | 383 | 609 | 86,9 % | |
| maker, ene–jun | −349 USD | −22,3 % [−35,5 %, −10,5 %] | 60 | 67 | 70,1 % | |
| maker, jul–dic | −879 USD | −12,0 % [−17,3 %, −7,3 %] | 229 | 321 | 79,2 % | |

Lectura: la hoja pierde casi todo el capital en el año porque rota el dinero muchas veces
(7–16 veces) con ventaja negativa. Sus compras a ~0,92 ganan el 85–87 %, no el 97 % supuesto. En
maker pierde más: una orden pasiva solo se llena cuando el precio **baja** a través de ella, y
un favorito que baja es, más a menudo, uno que va a perder (selección adversa). El resultado se
repite con los puntos viejos de 12 h y con los nuevos de 3 h, así que no lo explica la historia
gruesa.

Comprobaciones hechas: los pagos de las 678 posiciones taker coinciden con los del almacén;
el lado Sí (87,6 % de acierto) y el No (85,0 %) se comportan parecido; solo 12 posiciones
fueron en mercados que cerraron más de un día antes de su fecha.

### Calibración independiente (sin el motor)

Con `history.horizon_prices` (precio conocido 6, 24 y 48 h antes del fin, la misma regla de
disponibilidad), el lado favorito, mercados que empezaron en 2026:

| Precio del favorito | ene–jun: acierto (precio medio) | jul–dic: acierto (precio medio) |
|---|---|---|
| 0,88–0,92 | 88,3 % (0,901) | 83,5 % (0,902) |
| 0,92–0,95 | 91,6 % (0,936) | 91,0 % (0,936) |
| 0,95–0,98 | 95,5 % (0,968) | 96,3 % (0,968) |

Los favoritos ganan, como mucho, lo que cuestan; entre 0,88 y 0,95, algo menos. No aparece la
prima de «casi seguro» que la idea necesita.

### La hoja `favorite_hold` con walk-forward

`favorite_hold` (nueva, `VALIDATED = False`) compra el favorito entre `min_price` y `max_price` en
las últimas `max_hours_to_end` horas, con valor justo = medio + `premium`, donde la prima se
**mide** en el entrenamiento (pago − precio medio de los favoritos que la hoja habría mirado,
solo de mercados ya cobrados antes del corte). Corte 2026-09-01: entrenamiento ene–ago, prueba
sep–dic. Rejilla `min_price` ∈ {0,85; 0,90; 0,95} × `max_hours_to_end` ∈ {24; 48}.

| Banda (h hasta el fin) | Prima medida ene–ago [IC 95 %] | Eventos | Prima sep–dic (fuera de muestra) [IC 95 %] | Eventos |
|---|---|---|---|---|
| ≥ 0,85 (24 h) | −3,6 [−5,6, −1,5] puntos | 616 | −2,2 [−5,0, +0,3] | 308 |
| ≥ 0,85 (48 h) | −3,3 [−5,4, −1,4] | 723 | −2,6 [−5,3, −0,4] | 363 |
| ≥ 0,90 (24 h) | −2,0 [−3,9, −0,3] | 527 | −0,6 [−3,1, +1,5] | 259 |
| ≥ 0,90 (48 h) | −1,9 [−3,6, −0,4] | 626 | −1,6 [−3,9, +0,6] | 308 |
| ≥ 0,95 (24 h) | −0,5 [−2,2, +1,1] | 358 | −1,0 [−3,8, +1,3] | 204 |
| ≥ 0,95 (48 h) | −0,6 [−2,2, +0,7] | 466 | −1,8 [−4,6, +0,4] | 253 |

Con primas negativas o nulas, ningún precio deja ventaja tras el spread y la comisión: la hoja
**no compró nada** ni en entrenamiento ni en prueba, en taker. En maker (el camino real) la hoja sí opera, porque pone
bids por debajo del medio, pero se llena cuando el favorito cae: en entrenamiento todas las
combinaciones perdieron (de −17 % a −27 % por dólar). La elegida (`min_price` 0,95, 48 h, prima
−0,6 puntos) dio en entrenamiento −272 USD, −17,0 % [−29,2 %, −5,5 %], con 59 eventos y un
acierto del 76,7 %, y en **prueba fuera de muestra −318 USD, −19,2 % [−30,1 %, −8,7 %], con 59
eventos y un acierto del 76,1 %**. Veredicto: descartada. Las peores pérdidas son mercados de
precio de cripto («¿Bitcoin por encima de X el día D?»): el favorito cae cuando el precio se
acerca al umbral, y ahí es justo cuando se llena el bid.

Ojo con la lectura maker: el motor solo ve un precio por bucket (3 o 12 h), así que llena los
bids cuando el precio se queda abajo, no cuando solo baja un momento y vuelve. Las bajadas
breves (ruido, más favorables) no se ven, y por eso el resultado maker probablemente es
**pesimista**. Para la pregunta «¿hay prima?», la medida más limpia es la taker y la prima
medida; para saber cuánto cuesta de verdad la selección adversa hacen falta libros reales
(paper).

### Conclusión con esta muestra

No hay evidencia de que comprar favoritos «casi seguros» y esperar a la resolución gane dinero
en Polymarket en 2026: los favoritos están, como mucho, bien pagados, y la paciencia como maker
empeora el resultado por la selección adversa. Esto es lo que se ve en la parte de más volumen
de cada categoría. Para que valga para todo el mercado hay que repetirlo con la recolección
completa (los mercados pequeños podrían comportarse distinto) y, para una conclusión de
ejecución, con libros reales en paper. La decisión de seguir con la idea es tuya; esta es la
evidencia.

Archivos: `reports/backtests/demo_near_certainty_2026-12-12_013404.json` (maker),
`..._013458.json` (taker), `reports/backtests/favorite_hold_2026-12-12_014217.json` (walk-forward
taker) y `..._014655.json` (walk-forward maker).

## 6. Pendiente

- Repetir las corridas cuando termine la recolección: hoy la muestra es la parte de más
  volumen final de cada categoría.
- Con el universo completo (unos 237 000 mercados) la carga ocupa unos 24 bytes por punto
  (más durante la carga): conviene correr por periodos (`--desde`/`--hasta`) o pasar los
  arreglos a int32/float32.
- La selección adversa del maker se mide bien solo con libros reales: el paso siguiente
  para una idea que pase el backtest es paper, no live.
- Hoy el backtest repite a mano el orden de `core/runner.run_once` (leaf → trunk → planner →
  risk → executor). Si ese orden se extrae a una función pura compartida, el backtest y el
  vivo no podrían separarse sin que fallen las pruebas.
