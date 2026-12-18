# Oráculo `cripto.umbral`

Probabilidad de los mercados de umbral de precio cripto de Polymarket («Will the price of Bitcoin
be above $X on <fecha>?», rangos de precio y «Will Bitcoin reach / dip to $X ...»), a partir del
spot de Binance y de la volatilidad (Deribit DVOL para BTC y ETH, realizada para las demás), con
una ley de colas gruesas ajustada con datos anteriores al corte. Código:
`pmidas/oracles/cripto*.py`. Pruebas: `tests/test_oracle_cripto.py`. Solo lectura: baja datos
públicos sin claves, no firma ni opera.

**Veredicto corto: no le gana al mercado.** Ver §7.

## 1. Mercados cubiertos

En el explorador (copia del 12-dic-2026) hay 22 639 mercados resueltos de este tipo con volumen
≥ 5 000 USD, en 3 070 eventos, con fin entre diciembre de 2025 y enero de 2027:

| Tipo | Ventana | Mercados |
|---|---|---|
| «above $X» (conjuntos de umbrales) | 12:00 ET de un día | 9 319 |
| rangos «between $A and $B», con colas «less than» / «greater than» | 12:00 ET de un día | 5 652 + 562 + 433 |
| «reach $X» (toca hacia arriba) | día / semana / mes / «by <fecha>» | 1 822 / 965 / 696 / 83 |
| «dip to $X» (toca hacia abajo) | día / semana / mes / «by <fecha>» | 1 876 / 945 / 627 / 92 |

(Los 433 «greater than» se cuentan con los «above», 9 319 en total.) Por moneda: BTC 9 649,
ETH 6 958, SOL 2 974, XRP 2 803, HYPE 100, BNB 63, DOGE 46, LINK 30, ZEC 15, AVAX 1.

Quedan fuera: los «Up or Down» (juego de latencia), «hit $X or $Y first», Sui (se resuelve en
Bybit), capitalizaciones (FDV), acciones («Airbnb») y cualquier pregunta cuya fecha no coincide
con su `end_time`. El analizador (`cripto_specs.parse_question`) aceptó 22 640 de 22 776
candidatos; los 136 restantes son de esas formas (y uno de Sui, quitado después).

Ninguna decisión se toma a menos de 6 h del fin (`MIN_LEFT`): eso sería competir en latencia.

## 2. Cómo se resuelven

Leí las reglas de Gamma de ~90 eventos (`data/oracles/cripto/gamma_events/`; recortes en
`tests/fixtures/oracles/cripto/gamma_rules.json`):

| Tipo | Regla |
|---|---|
| above / rangos | vela de 1 minuto de Binance COIN/USDT de las 12:00 ET de esa fecha, su «Close»; «above» es estrictamente mayor; un valor justo en el borde de dos rangos va al de arriba |
| toca, día | cualquier vela de 1 minuto entre 00:00 y 23:59 ET con High ≥ X (reach) o Low ≤ X (dip); se resuelve en cuanto ocurre |
| toca, semana / mes | lo mismo, de 00:00 ET del primer día a 23:59 ET del último |
| toca, «by <fecha>» / «before <año>» | desde la creación del mercado; lo anterior no cuenta |
| HYPE | Binance futuros (HYPEUSDT perpetuo); el resto, Binance spot |

**Un detalle que cambia mucho los «toca» de semana y mes:** Polymarket agrega umbrales a un
conjunto ya abierto (1 048 de los 1 323 de mes y 399 de los 1 910 de semana se crearon más de una
hora después del inicio del período). Sus reglas dicen «from the creation of this market» y «Price
action before this market's creation will not be considered», y los pagos lo cumplen incluso en
mercados creados horas después del inicio cuyo texto dice «during the month». Así que la ventana
de un «toca» empieza en lo último entre el inicio del período y la creación del mercado.

**Verificación contra lo que pagaron** (`python -m pmidas.oracles.cripto_run verdad`): reconstruí
el resultado de los 22 639 mercados con las velas horarias de Binance (precio de las 12:00 ET =
apertura de la vela horaria de las 12:00; extremos de la ventana = máximos y mínimos horarios, que
son exactamente los de 1 minuto salvo la primera hora parcial de una ventana que empieza en la
creación). Coincide en el **99,89 %**: día 99,89 % (4 dudosos de primera hora parcial), semana,
mes y «by» 100 %, 12:00 ET 99,87 % (20 casos, 17 a menos de 0,2 % del umbral, donde un minuto
cambia el resultado; los otros 3 son el mismo evento de ETH del 21 de enero). Antes de usar la
ventana desde la creación, semana y mes coincidían solo en el 96 % y el 94 %: todos los
desacuerdos eran umbrales agregados tarde. Además, con `reglas --por-serie 2` (2 eventos por
serie, 3 mercados por evento) las reglas coinciden con el analizador en 150 de 150; en el primer
intento fueron 141, y las 9 restantes eran Sui (Bybit) y textos que nombran «High» y «Low» juntos.

## 3. Datos y por qué son punto en el tiempo

- **Binance**: velas de 1 h (`api.binance.com/api/v3/klines`, futuros `fapi.binance.com` para
  HYPE) desde enero de 2024, en `data/oracles/cripto/klines/`. Una vela abierta a las h se
  conoce a las h+1 (`known_at`); el spot en un instante es el cierre de la última vela cerrada.
- **Deribit DVOL** (`public/get_volatility_index_data`), horario, BTC y ETH (no hay para el
  resto), en `data/oracles/cripto/dvol/`. Cada valor se conoce al cerrar su hora.
- **Volatilidad realizada**: raíz de (½ varianza de 7 días + ½ de 30 días) de los retornos
  horarios, conocida al cerrar la última vela que entra.
- **Precios de Polymarket**: los del explorador (solo a través de
  `pmidas.explorer.snapshot.open_for_reading()`, una copia de solo lectura que se cierra enseguida)
  más los que faltaban, bajados con `PriceCache` a `data/oracles/cripto/prices.duckdb` a un
  pedido por segundo. El explorador casi no tiene precios antes de julio de 2026, así que bajé
  las historias de una muestra de eventos elegida por un hash del id (todo «toca»; la mitad de
  los «above» y de los rangos, por presupuesto de descarga), nunca por precio ni resultado.
- **Qué precio se conocía en t**: siempre `history.prices_at` (la regla de disponibilidad de todo
  el proyecto: un punto de historia en ts se conoce en ts + su ancho).

**La fecha del pronóstico es la del precio, no la de la decisión.** Medí el desfase entre las
historias de Polymarket y el spot: la correlación de los cambios de precio del mercado con los
del modelo es máxima con el spot del mismo instante del punto (BTC: 0,67 con desfase 0 contra
0,43 y 0,39 con ±1 h), o sea que el punto en ts refleja el mercado en ts. Como `prices_at`
devuelve en t un precio de 4 a 29 h antes, comparar ese precio viejo con el spot de t le regala
al oráculo todo lo que el precio se movió entre medio: en el diagnóstico «spot en t» (§7) eso
fabrica una ventaja de +1,1 por dólar en 1 000 operaciones. Por eso `as_of` = la hora del punto
de precio, y el oráculo usa el spot y la volatilidad conocidos entonces. Así se compara lo que
sabían los dos en el mismo instante; el precio sigue siendo el que se podía usar en t.

**Precios fantasma.** Las historias son el punto medio del libro. Cuando un lado del libro de un
mercado poco líquido queda vacío, el medio salta a ~0,50 (p. ej. «SOL between $60–70 on July 11»
alterna 0,02 ↔ 0,50 cada pocas horas). Esos precios no se pueden operar y en una primera corrida
eran casi toda la «ventaja» del oráculo. Se descartan, sin mirar al oráculo, los precios:

- **inestables**: a más de 0,20 del punto anterior del mismo mercado (de ≤ 1 día antes), o con
  saltos de más de 0,20 hacia arriba y hacia abajo en las 24 h previas, o dentro de la banda
  0,40–0,60 tras haber saltado a ella en las 24 h previas;
- **incoherentes** con su evento en ese mismo instante: rangos cuya suma pasa de 1,10, o umbrales
  «above»/«reach» que suben con el umbral (o «dip» que baja) en más de 0,03.

Los umbrales salen de cómo se comportan las historias de punto medio, no de los resultados del
oráculo. Aun así se definieron después de ver la primera corrida, y quedan fantasmas (§8).

## 4. El modelo

`cripto_model.py`. Con S₀ el spot, σ la volatilidad anual, τ el tiempo que falta (años de 365 días)
y f el factor estacional de la ventana:

    z = log(S_T / S₀) / (σ √(τ f)),   z ~ k · t_ν / √(ν / (ν − 2))

una t de Student de varianza 1 estirada por k, sin deriva. k absorbe la diferencia entre la
volatilidad usada y la que hubo; ν las colas. Se ajustan por máxima verosimilitud con ventanas de
Binance (cada 6 h, 11 monedas) que **terminan antes del 1-jul-2026**, por fuente de volatilidad
(rv, dvol) y horizonte (6 h a 30 días), e interpolan en log τ. Probabilidades: «above» P(S_T > X),
«less than» P(S_T < X), rango P(A ≤ S_T < B).

**Toca**: por el principio de reflexión, P(máx ≥ X) = 2 · P(X_τ ≥ b) con su propio (k, ν), ajustado
sobre los extremos de máximos y mínimos horarios (así los saltos y el monitoreo minuto a minuto
quedan en el ajuste). Sube y baja se ajustan juntos (sin deriva no hay lado favorito); los ajustes
separados quedan como diagnóstico: antes de julio de 2026 las caídas eran más anchas que las
subidas, que es más bien la tendencia de esa época. Una ventana ya decidida (el extremo corrido
ya tocó X) no se pronostica.

**Estacionalidad semanal.** La varianza no se reparte igual en la semana: medida con Binance antes
del corte, el sábado tiene 0,61 de la media, el domingo 0,91 y las 9–11 ET de un día hábil
1,8–2,3 (apertura de EE. UU.). f es la media de ese perfil de 168 horas sobre la ventana (1 si la
ventana es de semanas enteras). Se probó solo con Binance: perfil y (k, ν) ajustados antes de
julio de 2025 y evaluados de julio de 2025 a junio de 2026, la log-verosimilitud por ventana
mejora +0,030 (dvol) y +0,016 (rv) a 12 h, +0,018 / +0,010 a 24 h y +0,008 / +0,004 a 48 h.

Ajuste (k, ν) con estacionalidad, término (`params.json`):

| Horizonte | rv k | rv ν | dvol k | dvol ν |
|---|---|---|---|---|
| 12 h | 1,04 | 3,9 | 0,96 | 3,9 |
| 24 h | 1,05 | 4,3 | 0,96 | 4,4 |
| 72 h | 1,09 | 4,3 | 1,00 | 4,9 |
| 7 d | 1,13 | 4,2 | 1,04 | 4,6 |
| 30 d | 1,44 | 2,9 | 1,13 | 5,7 |

DVOL está bien calibrado de escala hasta una semana; la realizada se queda corta en horizontes
largos. Las colas gruesas importan (ν ≈ 3–5). Para los «toca», k es 1,02–1,17 (dvol) y
1,11–1,55 (rv).

**Fuente por moneda**: para BTC y ETH se elige dvol o rv por el Brier del período de
descubrimiento (antes del corte); las demás solo tienen rv. Probabilidades recortadas a
[0,0005, 0,9995].

## 5. Decisiones y puntuación

- Horizontes antes del fin: 21 d, 7 d, 3 d, 1 d y 12 h (columna `h`), solo si el mercado ya
  existía y seguía abierto en t y había un precio estable y coherente.
- `cluster` = evento (`history.cluster_ids`): los umbrales de un mismo evento no son
  independientes. Robustez: cluster por **fecha de resolución** juntando monedas (BTC, ETH, SOL y
  XRP se mueven juntas).
- `pmidas.oracles.scoring.evaluate` con corte 2026-07-01, medio spread 0,01 y 0,02, en todo y
  por horizonte, por familia (above, rangos, toca) y por moneda (BTC+ETH, libros profundos,
  contra el resto; corte fijado de antemano).

## 6. Cómo correrlo

    uv run --frozen python -m pmidas.oracles.cripto_run datos      # mercados (copia del explorador), velas y DVOL
    uv run --frozen python -m pmidas.oracles.cripto_run precios    # historias de Polymarket que faltan (~1/s, tope --horas)
    uv run --frozen python -m pmidas.oracles.cripto_run reglas     # reglas de Gamma contra el analizador
    uv run --frozen python -m pmidas.oracles.cripto_run verdad     # resultados reconstruidos con Binance
    uv run --frozen python -m pmidas.oracles.cripto_run ajustar    # perfil semanal y (k, ν) antes del corte
    uv run --frozen python -m pmidas.oracles.cripto_run backtest   # marco, puntuación y reportes

Salidas: `reports/oraculos/cripto_frame.parquet` (filas del backtest, con `p_rv`, `p_dvol`,
`var_factor`, `spot`, `tau_h`, `price_age_h`...) y `reports/oraculos/cripto_resultados.json`.

## 7. Resultados

<!-- RESULTADOS -->

## 8. Advertencias

- **Las historias de precio son puntos medios, no precios operables.** Los filtros de §3 quitan
  los fantasmas que saltan, pero no un libro que queda de un solo lado durante días (el medio se
  queda quieto en ~0,48). Por eso las pocas «ventajas» grandes en confirmación salen casi todas
  de rangos de SOL y XRP con precio de mercado 0,45–0,52 y volumen apenas sobre 5 000 USD: son
  esos fantasmas. La lente honesta es la de BTC+ETH (libros profundos), fijada de antemano.
- **El conjunto de confirmación no está virgen.** Miré filas de confirmación en corridas
  intermedias: los filtros de calidad se definieron después de la primera corrida, y la
  estacionalidad se agregó después de ver que el oráculo perdía a 12 h y 1 d (eso ya se veía en
  el peso de confianza de descubrimiento, y la mejora se comprobó solo con Binance antes del
  corte, §4). Ninguna de las dos cosas se eligió por su resultado en confirmación, pero un
  holdout mirado vale menos que uno ciego.
- **Muestra.** Volumen ≥ 5 000 USD; ese volumen es el final, conocido después, así que la muestra
  favorece mercados que se movieron (el mismo criterio que el resto de los oráculos). El
  descubrimiento es más chico que la confirmación porque el explorador casi no tiene precios
  antes de julio de 2026; bajé las historias de todos los «toca» y de la mitad (por hash del
  evento) de los «above» y rangos que faltaban, con un tope de ~2,75 h de descarga.
- **Selección de los «toca».** Una decisión existe si el mercado seguía abierto en t, pero el
  pronóstico (y el precio comparado) son de as_of ≤ t: las filas están condicionadas a que no
  tocó entre as_of y t, cosa que ni el mercado ni el oráculo sabían. Afecta a los dos igual (la
  comparación vale), pero ambos sobrestiman un poco el Sí en esas filas.
- **Instantes aproximados.** El precio de las 12:00 ET se reconstruye con la apertura de la vela
  horaria (la regla usa el cierre del minuto de las 12:00); una ventana que abre a mitad de hora
  cuenta la hora entera (puede descartar una fila abierta, nunca al revés).
- **Precios viejos.** El punto de precio usado tiene en mediana 4 h en t (percentil 90: 16 h;
  las historias anteriores a julio de 2026 son de 12 h). Comparar en as_of lo corrige, pero un
  operador real en t vería un precio más fresco.
- **Lo que no modela**: deriva (tendencia), noticias programadas (datos de EE. UU., FOMC) más
  allá del perfil semanal promedio, financiamiento de perpetuos, flujo de órdenes. A 12 h el
  mercado sabe cosas que esto no.

## 9. Uso en vivo

`ORACLE.forecast(market, as_of)` baja la última vela cerrada de Binance (y DVOL), descarta
mercados a menos de 6 h del fin o ya decididos y devuelve Sí y No con validez de una hora.
Con lo medido, no hay razón para operarlo: sirve como referencia de precio justo y como control
de cordura de los precios de estos mercados.
