# Oráculos de deportes de EE. UU.: `deportes.kalshi` y `deportes.cuotas`

Precio de los mercados de ganador de partido de Polymarket («Nuggets vs. Pelicans», slug
`nba-den-nop-2026-11-14`) en la NBA, la NFL, la MLB, la NHL, la WNBA, el fútbol universitario
(FBS y FCS) y el básquet universitario masculino (División I), a partir de dos fuentes de afuera:

- `deportes.kalshi`: el libro de Kalshi para el mismo partido (punto medio entre la mejor compra
  y la mejor venta).
- `deportes.cuotas`: la línea de apertura de DraftKings (vía ESPN) sin el margen de la casa.

Código: `pmidas/oracles/deportes_*.py`. Pruebas: `tests/test_oracle_deportes.py`. Solo lectura:
baja datos públicos, no firma ni opera. Medido el 12-dic-2026 sobre partidos del 1-nov-2025 al
11-dic-2026; corte entre descubrimiento y confirmación: 1-jul-2026.

## Resumen

- **Ninguno de los dos queda listo para operar.** `deportes.kalshi` sale **dudosa** (pasa el
  filtro del descubrimiento, pero la confirmación no lo sostiene con confianza); `deportes.cuotas`
  sale **descartada** o sin operaciones.
- `deportes.kalshi`, leído a la misma hora que el precio de Polymarket, empata con el mercado en
  todas las ligas grandes (NBA, NFL, MLB, NHL, WNBA, fútbol universitario): mismo Brier hasta el
  cuarto decimal, distancia mediana de 0,5 puntos. La única diferencia está en el **básquet
  universitario de la temporada 2025-26**, donde Polymarket iba atrasado y caro en los
  batacazos; en la temporada 2026-27 (la confirmación) esa diferencia ya no está en el Brier y las
  operaciones dan +15,9 % por dólar con un intervalo que incluye el 0 (54 operaciones).
- `deportes.cuotas`: la apertura de DraftKings es **peor** que el precio de Polymarket
  (ganancia por fila −0,0024 [−0,0038; −0,0009]; en la confirmación, −0,0023 [−0,0038; −0,0007]), sobre todo en la NFL, donde la apertura es de la semana anterior.
- Leer la fuente de afuera **en t** contra un precio de Polymarket que se refiere a horas antes
  fabrica una ventaja que no existe: Kalshi leído en t sale «prometedora» (+21,7 % en la
  confirmación) y Kalshi leído a la hora del precio, no. Ver la sección 3: afecta a cualquier
  oráculo.
- En el cierre (diagnóstico aparte, no operable), la línea de cierre de DraftKings, Kalshi al
  inicio y el último precio de Polymarket de 3 h o menos empatan (4 583 partidos: Brier 0,2055 la línea de cierre y 0,2057 Polymarket; en los 4 423 con Kalshi, 0,2067, 0,2068 y 0,2067).

## 1. Datos

**Polymarket.** Los mercados salen de la copia de lectura del explorador (`open_for_reading`): los
de slug `liga-equipo-equipo-fecha` sin sufijo (los de spread y total llevan sufijo y quedan fuera),
con `game_start_time` desde el 25-oct-2025: 15 182 partidos (NBA 1 588, NFL 418, MLB 2 490,
NHL 1 682, WNBA 362, fútbol universitario 1 776, básquet universitario 6 866). Se guardan en
`data/oracles/deportes/polymarket_games.parquet`. El token de cada fila es el del resultado 0, el
primer equipo nombrado, que es el visitante.

Precios: la regla única del explorador (`history.prices_at`) sobre su copia para las historias
que tiene (10 799 partidos) y sobre `data/oracles/deportes/prices.duckdb` (`PriceCache`, al 5 %
del límite, ~1 por segundo) para las 4 383 que no tiene. Se bajaron **todas** las que faltaban, sin
filtrar por volumen: el explorador solo junta historias de mercados con volumen mínimo, y el
volumen final no puede elegir qué se mide. Quedan sin historia unos 70 tokens (cerca del 1 %).

Comisiones: las de cada mercado como en `history.universe` (`fee_type` vacío = sin comisión hasta
febrero de 2026; luego 1,75 %, 3 % y 5 % × p(1 − p) por acción).

**Kalshi** (`api.elections.kalshi.com`, público, sin clave). Un mercado binario por equipo y
partido (`KXNBAGAME-26DEC11SASBOS-SAS`). Series: `KXNBAGAME`, `KXNFLGAME`, `KXMLBGAME`,
`KXNHLGAME`, `KXWNBAGAME`, `KXNCAAFGAME`, `KXNCAAMBGAME`. Las velas horarias traen el cierre de
la mejor compra y la mejor venta de cada hora: es un registro punto en el tiempo del libro.
Kalshi parte sus datos: lo liquidado antes de su corte histórico (`GET /historical/cutoff`:
13-oct-2026) solo aparece en `/historical/markets` y sus velas en
`/historical/markets/{ticker}/candlesticks` (una llamada por mercado; las recientes admiten
lotes de hasta 10 000 velas). De los partidos viejos se bajó un solo mercado por partido (el del
rival es su espejo). Descarga completa.

**ESPN** (público, sin clave). El marcador (`site.api.espn.com/.../scoreboard?dates=AAAAMMDD`, con
`groups=80,81` en fútbol universitario y `groups=50` en básquet universitario, `limit=300`: con
más, ESPN vuelve a 25) da los partidos con id, equipos, local y hora. El endpoint de cuotas
(`sports.core.api.espn.com/.../events/{id}/competitions/{id}/odds`) da, para cada partido ya
jugado, la línea de **apertura** y la de **cierre** de DraftKings (proveedor 100; antes de fines
de 2025, ESPN BET, proveedor 58) del moneyline, el spread y el total, **sin horas**. Cuotas:
completas en todas las ligas salvo el básquet universitario, cortado por tiempo en 4 242
partidos pedidos de 6 765 (3 882 con apertura); el orden de descarga es un hash del id de ESPN,
así que lo bajado es una muestra al azar, y la descarga sigue donde quedó. Con apertura: NBA
1 563, NFL 418, MLB 2 464, NHL 1 620, WNBA 359, fútbol universitario 1 642. Hasta fines de 2025
la línea es de ESPN BET (entre 7 y 475 partidos por liga); 13 partidos traen solo la línea «Live
Odds» del mismo proveedor.

Todo se guarda al bajarlo, una vez, en `data/oracles/deportes/*.jsonl` (una línea por respuesta;
la última de cada clave manda): una descarga cortada sigue donde quedó y nada guardado se vuelve a
pedir. Ritmo: dos pedidos por segundo por sitio como máximo, uno a la vez.

## 2. Emparejamiento

ESPN es el centro: conoce a cada equipo por varios nombres (nombre completo, corto, ciudad,
apodo, sigla), sabe quién es local y a qué hora empieza. Un partido de Polymarket se empareja con
el de ESPN de la misma liga si la fecha del slug está a un día o menos de la del marcador, la hora
de inicio difiere en 6 horas o menos, y **los dos equipos** se parecen (cada uno ≥ 0,72 y el par
≥ 0,82; nombres normalizados: «SE Louisiana» = «Southeastern Louisiana», «St.» = «Saint»,
«App State» = «Appalachian State»). Si dos partidos de ESPN encajan (dobles jornadas de la MLB),
decide la hora: el más cercano si está a 1 h o menos y el otro a 2 h más; si no, queda «ambiguo».
Un partido de Kalshi se empareja con el de ESPN de la misma liga con la misma regla, usando el
nombre del mercado («San Antonio») y la sigla del ticker («SAS»), con preferencia por el mismo
día; cada mercado de Kalshi queda con el equipo de ESPN al que más se parece. Así, el equipo 0 de
Polymarket queda unido a su mercado de Kalshi y a su lado (local o visitante) de las cuotas.

Control: el ganador según ESPN y según la liquidación de Kalshi coincide con el pago de
Polymarket en el 99,97 % al 100 % de los partidos emparejados (última columna).

<!-- T:COBERTURA -->
| Liga | Partidos | Con ESPN | Con Kalshi | Sin emparejar (motivo) | Acuerdo de resultados ESPN / Kalshi |
|---|---:|---:|---:|---|---|
| Básquet univ. | 6866 | 6765 (98,5 %) | 6102 (88,9 %) | sin_hora 3, equipos 98; sin Kalshi 663 | 99,97 % / 99,97 % |
| Fútbol univ. | 1776 | 1768 (99,5 %) | 1761 (99,2 %) | equipos 8; sin Kalshi 7 | 100,00 % / 100,00 % |
| MLB | 2490 | 2475 (99,4 %) | 2422 (97,3 %) | sin_hora 13, equipos 2; sin Kalshi 53 | 100,00 % / 100,00 % |
| NBA | 1588 | 1568 (98,7 %) | 1560 (98,2 %) | sin_espn 2, sin_hora 4, equipos 13, ambiguo 1; sin Kalshi 8 | 100,00 % / 100,00 % |
| NFL | 418 | 418 (100,0 %) | 416 (99,5 %) | —; sin Kalshi 2 | 100,00 % / 100,00 % |
| NHL | 1682 | 1679 (99,8 %) | 1677 (99,7 %) | ambiguo 3; sin Kalshi 2 | 100,00 % / 100,00 % |
| WNBA | 362 | 359 (99,2 %) | 359 (99,2 %) | sin_hora 3; sin Kalshi 0 | 100,00 % / 100,00 % |
<!-- /T:COBERTURA -->

Motivos sin emparejar: `equipos` (los nombres no alcanzan el umbral: en básquet universitario, 86
de 98 son partidos que el marcador de ESPN con `groups=50` no trae, contra equipos fuera de la
División I; en la NBA, 13 son partidos de playoffs «si hace falta» que no se jugaron), `sin_hora`
(el partido se postergó y ESPN lo tiene a otra hora), `sin_espn` (ese día ESPN no tiene partido de
esos equipos) y `ambiguo`. «Sin Kalshi»: Kalshi no listó el partido (en básquet universitario,
663 partidos chicos).

## 3. Cuándo se conoce cada número (lo más importante)

**El precio de Polymarket es el del inicio de su bucket.** La regla del explorador da por
conocido un punto de historia al final de su bucket (`available_at`), lo que es seguro para no
mirar el futuro. Pero comparado con el libro de Kalshi hora por hora, el precio de un punto se
parece más a Kalshi **al inicio** del bucket que al final (diagnóstico `sincronia`, distancia
media en puntos entre el precio del punto y Kalshi X horas antes de `available_at`):

| Período | 0 h | 1 h | 2 h | 3 h | 6 h | 9 h | 12 h |
|---|---:|---:|---:|---:|---:|---:|---:|
| antes del 1-jul (buckets de 12 h) | 2,75 | 2,71 | 2,66 | 2,60 | 2,50 | 2,25 | **2,07** |
| desde el 1-jul (buckets de 3 h) | 1,00 | 0,89 | 0,81 | **0,74** | 0,99 | 1,19 | 1,31 |

El mínimo cae justo en el inicio del bucket (12 h antes antes de julio, 3 h antes después). Así,
el precio que la regla deja usar en t cuenta lo que se sabía en `price_ts` (el `ts` del punto),
que antes de julio está a una mediana de 38 h del inicio en las decisiones de 24 h, y a 24 h y 23 h
en las de 6 h y 2 h; desde julio, a 28,5 h, 10,5 h y 6 h. Esto choca con lo que dice
`docs/DATOS.md` §7 («resume lo operado hasta su final»); leer la fuente de afuera en `price_ts` es
seguro con cualquiera de las dos lecturas.

**Consecuencia: un oráculo leído en t le gana a un precio viejo sin saber nada.** Si se lee Kalshi
en t y se lo compara con un precio de Polymarket de varias horas antes, Kalshi parece mejor solo
porque vio las noticias de esas horas (lesiones, alineaciones). Por eso `deportes.kalshi` lee
Kalshi en `price_ts`. La lectura en t queda en la columna `p_kalshi_t` y se mide aparte
(diagnóstico `frescura`, sección 7): da una ventaja falsa del tamaño de un oráculo «prometedor».
Esto vale para **cualquier** oráculo que compare un dato de afuera leído en t con el precio de la
regla del explorador (sección 8).

**La línea de apertura de DraftKings no tiene hora.** Para saber desde cuándo es pública se la
compara con el libro de Kalshi a distintas horas antes del partido (`apertura_vs_kalshi`,
distancia media en puntos, apertura / cierre): la hora en que más se parecen dice, más o menos,
cuándo se fijó.

<!-- T:APERTURA -->
| Liga | 72 h | 48 h | 24 h | 18 h | 12 h | 6 h | 1 h |
|---|---|---|---|---|---|---|---|
| Básquet univ. | 2,7 / 2,9 | 3,4 / 3,8 | 2,5 / 3,3 | 2,0 / 2,8 | 1,9 / 2,6 | 2,2 / 2,1 | 2,6 / 1,4 |
| Fútbol univ. | 3,4 / 2,8 | 3,2 / 2,6 | 3,2 / 2,2 | 3,2 / 2,1 | 3,3 / 2,1 | 3,4 / 1,9 | 3,7 / 1,5 |
| MLB | 2,9 / 3,4 | 2,3 / 3,0 | 1,2 / 2,2 | 0,9 / 1,9 | 1,0 / 1,7 | 1,4 / 1,3 | 1,9 / 0,9 |
| NBA | 4,8 / 6,2 | 4,5 / 5,6 | 2,9 / 3,8 | 2,5 / 3,1 | 2,6 / 3,0 | 3,2 / 2,4 | 3,9 / 1,5 |
| NFL | 6,7 / 2,8 | 7,2 / 2,4 | 7,2 / 2,1 | 7,2 / 2,0 | 7,3 / 1,9 | 7,2 / 1,8 | 7,3 / 1,5 |
| NHL | 1,8 / 2,6 | 2,2 / 2,8 | 1,4 / 2,0 | 1,5 / 1,8 | 1,7 / 1,7 | 2,2 / 1,2 | 2,4 / 1,0 |
| WNBA | 2,9 / 3,6 | 4,1 / 5,8 | 3,0 / 3,1 | 3,3 / 2,5 | 3,4 / 2,4 | 3,9 / 1,7 | 4,2 / 1,2 |
<!-- /T:APERTURA -->

Las ligas diarias (NBA, NHL, MLB, WNBA, básquet universitario) fijan la apertura la víspera: se
parece más a Kalshi entre 12 y 24 h antes que en la última hora. La NFL la fija la semana
anterior: ya a 72 h se parece más a Kalshi que después. El fútbol universitario queda parejo entre
48 y 18 h. La de cierre se parece más a Kalshi en la última hora, como debe. Regla de
`deportes.cuotas` (`OPEN_LEAD_H`): la apertura se da por pública **12 h antes del inicio** en las
ligas diarias, **48 h** en el fútbol universitario y **72 h** en la NFL; `as_of` = inicio − esas
horas. Es un supuesto: ESPN no publica la hora.

Y como el precio de Polymarket con el que se compara se refiere a `price_ts` (arriba), una fila
solo se usa si **la apertura no es más nueva que la información del precio** (`as_of` ≤
`price_ts`). Si no, la apertura podría saber noticias que el precio no sabe, y ganaría sin mérito.
Consecuencia: en 2025-26 (historias cada 12 h) quedan pocas filas en las ligas diarias; desde
julio de 2026 (cada 3 h) quedan las decisiones de 6 h y de 2 h antes; en la NFL y el fútbol
universitario quedan casi todas. Sensibilidad (sección 6): sin este control (`as_of` = t, cota
optimista), con la apertura pública 24 h antes en todas las ligas, y con la apertura pública
solo 6 h antes.

**La línea de cierre es el precio al inicio del partido.** Nunca se puede operar en t: solo se usa
en el diagnóstico «cierre» (sección 7), separado del veredicto.

## 4. Modelos

**`deportes.kalshi`.** En cada decisión, la última vela horaria de cada uno de los dos mercados
del partido que terminó en `price_ts` o antes (y hace 2 h o menos). Solo cuenta si el libro tiene
los dos lados (compra > 0 y venta < 1) y un spread de 6¢ o menos. Probabilidad del equipo 0 =
promedio de su punto medio y de 1 − el punto medio del rival (o el que esté). Sin libro válido no
hay pronóstico.

**`deportes.cuotas`.** Probabilidades implícitas del moneyline de apertura (con margen), sin
margen por uno de tres métodos: multiplicativo (dividir por la suma), potencia (elevar a la k que
hace sumar 1) o Shin (modelo de apostadores con información; los dos últimos bajan más al
batacazo). El método se elige **solo con partidos jugados antes del 1-jul-2026**, por pérdida
logarítmica (`data/oracles/deportes/modelo.json`):

<!-- T:METODO -->
| Método | Pérdida logarítmica | Partidos |
|---|---:|---:|
| multiplicativo | 0,59877 | 7279 |
| potencia (elegido) | 0,59835 | 7279 |
| shin | 0,59841 | 7279 |
<!-- /T:METODO -->

Las diferencias son de la cuarta cifra: el método casi no importa. Filas: las que cumplen la regla
de hora de la sección 3.

Decisiones: 24 h, 6 h y 2 h antes de `game_start_time` (columna `h`), si el mercado ya existía y
seguía abierto (`start_time` < t < `closed_time`) y había precio de Polymarket con 1 día o menos
de antigüedad. Un partido es un cluster. Se mide con `scoring.evaluate` (corte 1-jul-2026, medio
spread de 1¢ y 2¢, 1 000 remuestreos por partido).

## 5. Resultados: `deportes.kalshi`

Medio spread de 1¢ (umbral y peso elegidos en el descubrimiento; «descubrimiento» y
«confirmación» = ventaja por dólar del tomador, con IC 95 % por partido):

<!-- T:KALSHI -->
| Ámbito | Filas | Partidos | Brier oráculo / mercado | Ganancia por fila [IC 95 %] | Peso [IC] | Descubrimiento | Confirmación | Veredicto |
|---|---:|---:|---|---|---|---|---|---|
| todas las ligas | 32308 | 12032 | 0,2021 / 0,2042 | +0,0021 [+0,0016; +0,0025] | 1,05 [0,97; 1,13] | 10¢: 332 ops, +54,7 % [+47,8 %; +60,9 %] | 54 ops, +15,9 % [-3,9 %; +34,1 %] | dudosa |
| h=24h | 8940 | 8940 | 0,2036 / 0,2068 | +0,0032 [+0,0025; +0,0039] | 1,07 [0,98; 1,15] | 10¢: 209 ops, +52,9 % [+44,5 %; +60,1 %] | 51 ops, +15,6 % [-3,9 %; +34,9 %] | dudosa |
| h=6h | 11568 | 11568 | 0,2016 / 0,2033 | +0,0017 [+0,0012; +0,0022] | 1,03 [0,92; 1,14] | 10¢: 172 ops, +60,2 % [+50,2 %; +70,1 %] | 6 ops, +8,6 % [-48,2 %; +65,3 %] | dudosa |
| h=2h | 11800 | 11800 | 0,2016 / 0,2032 | +0,0015 [+0,0010; +0,0020] | 1,03 [0,89; 1,15] | 10¢: 152 ops, +62,5 % [+51,7 %; +74,0 %] | 7 ops, +11,6 % [-37,4 %; +57,9 %] | dudosa |
| NBA | 4067 | 1419 | 0,2112 / 0,2111 | -0,0000 [-0,0004; +0,0003] | -0,00 [-1,92; 2,01] | sin operaciones | — | — |
| NFL | 1185 | 395 | 0,2186 / 0,2189 | +0,0002 [-0,0002; +0,0007] | 5,83 [-2,83; 15,63] | sin operaciones | — | — |
| MLB | 6604 | 2261 | 0,2432 / 0,2433 | +0,0001 [-0,0002; +0,0004] | 0,95 [-0,69; 2,65] | 5¢: 5 ops, +34,5 % [-100,0 %; +143,3 %] | — | — |
| NHL | 4293 | 1527 | 0,2384 / 0,2384 | +0,0000 [-0,0003; +0,0003] | 1,20 [-1,15; 3,90] | 2¢: 22 ops, -27,3 % [-69,2 %; +14,5 %] | — | — |
| WNBA | 999 | 357 | 0,1983 / 0,1991 | +0,0007 [-0,0005; +0,0024] | 1,42 [-4,15; 3,68] | sin operaciones | — | — |
| Fútbol univ. | 4734 | 1614 | 0,1796 / 0,1798 | +0,0002 [-0,0002; +0,0006] | -0,49 [-4,95; 4,02] | sin operaciones | — | — |
| Básquet univ. | 10426 | 4459 | 0,1664 / 0,1726 | +0,0061 [+0,0048; +0,0074] | 1,05 [0,97; 1,13] | 10¢: 330 ops, +54,9 % [+47,7 %; +61,7 %] | 46 ops, +13,8 % [-6,9 %; +35,3 %] | dudosa |
<!-- /T:KALSHI -->

Con 2¢:

<!-- T:KALSHI2 -->
| Ámbito | Filas | Partidos | Brier oráculo / mercado | Ganancia por fila [IC 95 %] | Peso [IC] | Descubrimiento | Confirmación | Veredicto |
|---|---:|---:|---|---|---|---|---|---|
| todas las ligas | 32308 | 12032 | 0,2021 / 0,2042 | +0,0021 [+0,0016; +0,0025] | 1,05 [0,97; 1,13] | 10¢: 321 ops, +53,3 % [+46,5 %; +60,0 %] | 35 ops, +16,2 % [-9,8 %; +41,2 %] | dudosa |
| h=24h | 8940 | 8940 | 0,2036 / 0,2068 | +0,0032 [+0,0025; +0,0039] | 1,07 [0,98; 1,15] | 10¢: 205 ops, +51,2 % [+43,3 %; +57,7 %] | 32 ops, +15,9 % [-11,5 %; +41,7 %] | dudosa |
| h=6h | 11568 | 11568 | 0,2016 / 0,2033 | +0,0017 [+0,0012; +0,0022] | 1,03 [0,92; 1,14] | 10¢: 164 ops, +59,0 % [+48,8 %; +68,3 %] | 6 ops, +6,6 % [-49,2 %; +62,3 %] | dudosa |
| h=2h | 11800 | 11800 | 0,2016 / 0,2032 | +0,0015 [+0,0010; +0,0020] | 1,03 [0,89; 1,15] | 10¢: 146 ops, +59,6 % [+48,8 %; +70,0 %] | 7 ops, +9,6 % [-38,6 %; +55,2 %] | dudosa |
<!-- /T:KALSHI2 -->

Todo viene del básquet universitario de 2025-26. Por período:

<!-- T:KALSHI_ERAS -->
| Liga | Período | Filas | Brier Kalshi / mercado | Distancia media (pts) |
|---|---|---:|---|---:|
| Básquet univ. | antes del 1-jul | 6603 | 0,1589 / 0,1685 | 3,8 |
| Básquet univ. | desde el 1-jul | 3823 | 0,1794 / 0,1796 | 1,4 |
| Fútbol univ. | antes del 1-jul | 926 | 0,1787 / 0,1785 | 0,7 |
| Fútbol univ. | desde el 1-jul | 3808 | 0,1799 / 0,1801 | 0,5 |
| MLB | antes del 1-jul | 3166 | 0,2469 / 0,2470 | 0,8 |
| MLB | desde el 1-jul | 3438 | 0,2398 / 0,2398 | 0,5 |
| NBA | antes del 1-jul | 2805 | 0,2090 / 0,2089 | 0,8 |
| NBA | desde el 1-jul | 1262 | 0,2159 / 0,2161 | 0,5 |
| NFL | antes del 1-jul | 477 | 0,2178 / 0,2183 | 0,5 |
| NFL | desde el 1-jul | 708 | 0,2192 / 0,2193 | 0,3 |
| NHL | antes del 1-jul | 2615 | 0,2441 / 0,2442 | 0,7 |
| NHL | desde el 1-jul | 1678 | 0,2295 / 0,2293 | 0,5 |
| WNBA | antes del 1-jul | 375 | 0,2129 / 0,2142 | 1,1 |
| WNBA | desde el 1-jul | 624 | 0,1896 / 0,1900 | 0,6 |
<!-- /T:KALSHI_ERAS -->

En el básquet universitario de 2025-26 Polymarket tenía mercados flacos: precios que casi no se
habían movido desde la apertura (muchos clavados en 0,50) y batacazos caros (con todas las ligas
juntas, en las filas donde Kalshi daba menos de 5 %, Polymarket daba 7,2 % y pasó el 1,4 %).
Cuantos menos cambios de precio, más gana Kalshi (cambios contados hasta `price_ts`, se conocen en t):

<!-- T:KALSHI_MOVES -->
| Período | Cambios previos del precio | Filas | Brier Kalshi / mercado | Distancia media (pts) |
|---|---|---:|---|---:|
| antes del 1-jul | 0 | 40 | 0,0901 / 0,1992 | 16,6 |
| antes del 1-jul | 1-2 | 198 | 0,1479 / 0,1804 | 9,0 |
| antes del 1-jul | 3-5 | 2024 | 0,1621 / 0,1727 | 4,1 |
| antes del 1-jul | 6-10 | 4284 | 0,1588 / 0,1659 | 3,3 |
| antes del 1-jul | >10 | 57 | 0,1420 / 0,1498 | 6,4 |
| desde el 1-jul | 1-2 | 20 | 0,1568 / 0,1571 | 0,5 |
| desde el 1-jul | 3-5 | 80 | 0,2249 / 0,2206 | 2,2 |
| desde el 1-jul | 6-10 | 196 | 0,1965 / 0,2021 | 4,8 |
| desde el 1-jul | >10 | 3527 | 0,1775 / 0,1775 | 1,2 |
<!-- /T:KALSHI_MOVES -->

Desde julio, con más de 10 cambios en casi todas las filas, la diferencia desaparece. Por hora de
decisión en el básquet universitario:

<!-- T:KALSHI_CBB -->
| Ámbito | Filas | Partidos | Brier oráculo / mercado | Ganancia por fila [IC 95 %] | Peso [IC] | Descubrimiento | Confirmación | Veredicto |
|---|---:|---:|---|---|---|---|---|---|
| Básquet univ. h=24h | 1987 | 1987 | 0,1489 / 0,1629 | +0,0140 [+0,0111; +0,0172] | 1,08 [0,99; 1,16] | 10¢: 208 ops, +53,6 % [+45,0 %; +60,6 %] | 43 ops, +13,2 % [-9,1 %; +35,6 %] | dudosa |
| Básquet univ. h=6h | 4106 | 4106 | 0,1691 / 0,1737 | +0,0047 [+0,0034; +0,0059] | 1,04 [0,93; 1,15] | 10¢: 171 ops, +59,7 % [+49,9 %; +69,2 %] | 5 ops, -8,0 % [-57,8 %; +53,3 %] | descartada |
| Básquet univ. h=2h | 4333 | 4333 | 0,1719 / 0,1759 | +0,0039 [+0,0028; +0,0053] | 1,03 [0,90; 1,15] | 10¢: 151 ops, +62,0 % [+50,4 %; +72,1 %] | 5 ops, -7,1 % [-54,7 %; +55,4 %] | descartada |
<!-- /T:KALSHI_CBB -->

Lectura: el descubrimiento encuentra ventaja grande (umbral 10¢, +55 % por dólar, cientos de
operaciones) porque supone que en 2025-26 se podía comprar al precio del punto más 1¢. En
mercados que casi no operaban eso no es creíble. Lo más probable es que el precio de la historia
de un mercado flaco sea lo último operado y no lo que ofrecía el libro: hoy el punto medio del
libro de básquet universitario de Polymarket sigue a Kalshi a 0,6 puntos de media, con un spread
mediano de 5¢ (sección 7). No se puede comprobar hacia atrás: no hay historia de libros.

Sensibilidad en el básquet universitario (1¢ salvo que se diga; 500 remuestreos): con medio
spread de 2,5¢ (la mitad del spread mediano de hoy), la confirmación da 26 operaciones, +12,1 %
[−14,3 %; +42,0 %]; con 3¢, 20 operaciones, +0,5 % [−36,9 %; +36,2 %]. Quitar los mercados con
menos de 3 o de 6 cambios de precio no cambia el descubrimiento (+52 % y +54 %) ni la
confirmación (46 operaciones, +13,8 %).

La confirmación (temporada 2026-27) da +15,9 % [−3,9 %; +34,1 %] en 54 operaciones con 1¢ (casi
todas de básquet universitario, decisión de 24 h) y no llega a probar nada; la ganancia por fila
en la confirmación es +0,0001 [−0,0002; +0,0004]. Veredicto: **dudosa**.

## 6. Resultados: `deportes.cuotas`

Regla de hora de la sección 3, medio spread de 1¢:

<!-- T:CUOTAS -->
| Ámbito | Filas | Partidos | Brier oráculo / mercado | Ganancia por fila [IC 95 %] | Peso [IC] | Descubrimiento | Confirmación | Veredicto |
|---|---:|---:|---|---|---|---|---|---|
| todas las ligas | 12074 | 5067 | 0,2059 / 0,2034 | -0,0024 [-0,0038; -0,0009] | -0,15 [-0,79; 0,59] | sin operaciones | — | — |
| h=24h | 1943 | 1943 | 0,1951 / 0,1918 | -0,0033 [-0,0060; -0,0005] | -0,16 [-0,84; 0,61] | sin operaciones | — | — |
| h=6h | 5064 | 5064 | 0,2079 / 0,2058 | -0,0021 [-0,0034; -0,0009] | -0,12 [-0,75; 0,69] | sin operaciones | — | — |
| h=2h | 5067 | 5067 | 0,2079 / 0,2055 | -0,0025 [-0,0037; -0,0011] | -0,16 [-0,80; 0,62] | sin operaciones | — | — |
| NBA | 838 | 419 | 0,2172 / 0,2154 | -0,0017 [-0,0077; +0,0030] | — | sin operaciones | — | — |
| NFL | 1212 | 404 | 0,2256 / 0,2191 | -0,0065 [-0,0166; +0,0032] | 0,18 [-0,80; 1,36] | 2¢: 4 ops, -100,0 % [-100,0 %; -100,0 %] | 20 ops, -3,6 % [-66,4 %; +70,6 %] | descartada |
| MLB | 2207 | 1105 | 0,2391 / 0,2389 | -0,0002 [-0,0013; +0,0009] | -16,47 [-24,69; 1333,42] | sin operaciones | — | — |
| NHL | 1018 | 509 | 0,2315 / 0,2294 | -0,0022 [-0,0043; -0,0001] | — | sin operaciones | — | — |
| WNBA | 398 | 199 | 0,1880 / 0,1864 | -0,0017 [-0,0065; +0,0034] | — | sin operaciones | — | — |
| Fútbol univ. | 4709 | 1585 | 0,1876 / 0,1850 | -0,0027 [-0,0047; -0,0003] | -0,48 [-1,26; 0,48] | sin operaciones | — | — |
| Básquet univ. | 1692 | 846 | 0,1823 / 0,1798 | -0,0025 [-0,0050; -0,0003] | — | sin operaciones | — | — |
<!-- /T:CUOTAS -->

Con 2¢:

<!-- T:CUOTAS2 -->
| Ámbito | Filas | Partidos | Brier oráculo / mercado | Ganancia por fila [IC 95 %] | Peso [IC] | Descubrimiento | Confirmación | Veredicto |
|---|---:|---:|---|---|---|---|---|---|
| todas las ligas | 12074 | 5067 | 0,2059 / 0,2034 | -0,0024 [-0,0038; -0,0009] | -0,15 [-0,79; 0,59] | sin operaciones | — | — |
| h=24h | 1943 | 1943 | 0,1951 / 0,1918 | -0,0033 [-0,0060; -0,0005] | -0,16 [-0,84; 0,61] | sin operaciones | — | — |
| h=6h | 5064 | 5064 | 0,2079 / 0,2058 | -0,0021 [-0,0034; -0,0009] | -0,12 [-0,75; 0,69] | sin operaciones | — | — |
| h=2h | 5067 | 5067 | 0,2079 / 0,2055 | -0,0025 [-0,0037; -0,0011] | -0,16 [-0,80; 0,62] | sin operaciones | — | — |
<!-- /T:CUOTAS2 -->

NFL por hora (la apertura es de la semana anterior y el mercado ya sabe más):

<!-- T:CUOTAS_NFL -->
| Ámbito | Filas | Partidos | Brier oráculo / mercado | Ganancia por fila [IC 95 %] | Peso [IC] | Descubrimiento | Confirmación | Veredicto |
|---|---:|---:|---|---|---|---|---|---|
| NFL h=24h | 404 | 404 | 0,2256 / 0,2192 | -0,0064 [-0,0165; +0,0035] | 0,24 [-0,81; 1,49] | 2¢: 6 ops, -100,0 % [-100,0 %; -100,0 %] | 35 ops, -5,6 % [-50,0 %; +48,2 %] | descartada |
| NFL h=6h | 404 | 404 | 0,2256 / 0,2190 | -0,0065 [-0,0168; +0,0031] | 0,15 [-0,81; 1,31] | 2¢: 2 ops, -100,0 % [-100,0 %; -100,0 %] | 10 ops, +16,2 % [-72,7 %; +121,9 %] | dudosa |
| NFL h=2h | 404 | 404 | 0,2256 / 0,2191 | -0,0065 [-0,0167; +0,0032] | 0,16 [-0,81; 1,31] | 2¢: 2 ops, -100,0 % [-100,0 %; -100,0 %] | 15 ops, +28,4 % [-51,4 %; +114,1 %] | dudosa |
<!-- /T:CUOTAS_NFL -->

La apertura pierde contra el precio de Polymarket en todas las ligas y horas: la ganancia por fila es negativa, con el
intervalo debajo de 0 en el total, la NHL, el fútbol y el básquet universitario; la MLB empata (−0,0002 [−0,0013;
+0,0009]). El peso de confianza medido en el descubrimiento es −0,15 [−0,79; 0,59] (492 partidos): se recorta a 0 y no
hay operaciones ni ficha. Con peso 1 fijo sale **descartada** (confirmación con umbral 2¢: 1 052 operaciones, −2,8 %
[−10,5 %; +4,2 %]). En la NFL, la única liga con descubrimiento propio, las 4 operaciones del descubrimiento se pierden
y la confirmación da 20 operaciones, −3,6 % [−66,4 %; +70,6 %]: **descartada**.

**Sensibilidad a la hora de la apertura** (1¢; el peso y el umbral se eligen en el
descubrimiento):

<!-- T:VARIANTES -->
| Regla | Ámbito | Filas | Brier apertura / mercado | Ganancia [IC] | Peso [IC] | Descubrimiento | Confirmación | Veredicto |
|---|---|---:|---|---|---|---|---|---|
| sin_control_optimista | todas | 33831 | 0,2085 / 0,2122 | +0,0038 [+0,0027; +0,0048] | 0,94 [0,87; 1,02] | 10¢: 1191 ops, +44,0 % [+38,7 %; +49,9 %] | 176 ops, +7,1 % [-9,8 %; +25,4 %] | dudosa |
| sin_control_optimista | h=24h | 11187 | 0,2085 / 0,2158 | +0,0073 [+0,0058; +0,0087] | 0,95 [0,89; 1,02] | 10¢: 1130 ops, +43,1 % [+38,0 %; +48,9 %] | 151 ops, +13,2 % [-5,9 %; +32,0 %] | dudosa |
| sin_control_optimista | h=6h | 11314 | 0,2085 / 0,2110 | +0,0025 [+0,0015; +0,0034] | 0,96 [0,85; 1,05] | 10¢: 474 ops, +48,4 % [+40,4 %; +56,0 %] | 107 ops, +7,9 % [-17,0 %; +36,8 %] | dudosa |
| sin_control_optimista | h=2h | 11330 | 0,2085 / 0,2100 | +0,0016 [+0,0007; +0,0025] | 0,91 [0,80; 1,01] | 10¢: 377 ops, +48,5 % [+40,1 %; +57,4 %] | 105 ops, +1,5 % [-24,5 %; +25,7 %] | dudosa |
| apertura_24h | todas | 18327 | 0,2093 / 0,2101 | +0,0009 [-0,0002; +0,0019] | 0,88 [0,73; 1,02] | 10¢: 287 ops, +44,3 % [+34,9 %; +55,2 %] | 101 ops, +5,4 % [-22,9 %; +35,7 %] | dudosa |
| apertura_24h | h=6h | 8481 | 0,2094 / 0,2103 | +0,0009 [-0,0002; +0,0019] | 0,90 [0,74; 1,04] | 10¢: 256 ops, +43,4 % [+32,3 %; +54,5 %] | 100 ops, +8,6 % [-20,6 %; +37,8 %] | dudosa |
| apertura_24h | h=2h | 9846 | 0,2092 / 0,2100 | +0,0008 [-0,0002; +0,0019] | 0,86 [0,72; 1,00] | 10¢: 286 ops, +44,4 % [+34,1 %; +55,3 %] | 97 ops, +5,6 % [-20,9 %; +33,7 %] | dudosa |
| estricto_6h | todas | 2804 | 0,2069 / 0,2042 | -0,0027 [-0,0043; -0,0011] | — | sin operaciones | — | — |
| estricto_6h | h=2h | 2804 | 0,2069 / 0,2042 | -0,0027 [-0,0043; -0,0011] | — | sin operaciones | — | — |
<!-- /T:VARIANTES -->

Sin control de hora la apertura parece ganarle al mercado en el descubrimiento (+0,0038 por
fila), pero es el mismo espejismo de la sección 3: un precio de Polymarket de 12-38 h antes contra
una línea fijada después. Con la apertura pública 24 h antes entran las filas del básquet
universitario de 2025-26 y reaparece la ventaja del descubrimiento de `deportes.kalshi` (mercados
flacos de Polymarket). En la **confirmación**, con cualquier regla, la apertura pierde contra el
mercado: ganancia por fila entre −0,0014 y −0,0027, siempre con el intervalo debajo de 0, y las
operaciones no se separan del 0.

**Regla fija en la confirmación.** Como la regla de hora deja casi sin filas el descubrimiento de
las ligas diarias, también se prueba una regla fija (peso 1, cada umbral) solo en la
confirmación:

<!-- T:FIJA -->
| Ámbito | Medio spread | Umbral | Operaciones | Tomador [IC] | Creador, cota [IC] |
|---|---|---|---:|---|---|
| todas | 1¢ | 2¢ | 1052 | -2,8 % [-10,5 %; +4,2 %] | -1,2 % [-6,2 %; +4,0 %] |
| todas | 1¢ | 5¢ | 413 | -5,5 % [-16,3 %; +7,3 %] | +5,3 % [-5,0 %; +17,1 %] |
| todas | 1¢ | 10¢ | 143 | +1,1 % [-20,5 %; +22,5 %] | +8,2 % [-10,4 %; +27,5 %] |
| todas | 2¢ | 2¢ | 753 | -4,6 % [-13,6 %; +4,0 %] | -1,2 % [-6,2 %; +4,0 %] |
| todas | 2¢ | 5¢ | 319 | -5,9 % [-18,8 %; +8,5 %] | +5,3 % [-5,0 %; +17,1 %] |
| todas | 2¢ | 10¢ | 118 | -2,4 % [-24,8 %; +23,6 %] | +8,2 % [-10,4 %; +27,5 %] |
| h=24h | 1¢ | 2¢ | 508 | -0,5 % [-11,5 %; +11,5 %] | +1,2 % [-6,8 %; +10,9 %] |
| h=24h | 1¢ | 5¢ | 245 | +1,7 % [-15,7 %; +19,9 %] | +9,5 % [-7,4 %; +26,9 %] |
| h=24h | 1¢ | 10¢ | 101 | +9,1 % [-16,3 %; +36,2 %] | +14,1 % [-9,7 %; +40,7 %] |
| h=24h | 2¢ | 2¢ | 371 | -2,0 % [-15,7 %; +12,9 %] | +1,2 % [-6,8 %; +10,9 %] |
| h=24h | 2¢ | 5¢ | 200 | +2,6 % [-16,5 %; +21,8 %] | +9,5 % [-7,4 %; +26,9 %] |
| h=24h | 2¢ | 10¢ | 89 | -1,9 % [-26,8 %; +25,7 %] | +14,1 % [-9,7 %; +40,7 %] |
| h=6h | 1¢ | 2¢ | 812 | -0,8 % [-9,2 %; +8,7 %] | -0,0 % [-6,1 %; +6,2 %] |
| h=6h | 1¢ | 5¢ | 340 | -1,1 % [-14,8 %; +14,2 %] | +9,5 % [-3,8 %; +22,6 %] |
| h=6h | 1¢ | 10¢ | 116 | +2,0 % [-21,7 %; +27,9 %] | +13,2 % [-7,9 %; +36,8 %] |
| h=6h | 2¢ | 2¢ | 574 | -1,2 % [-11,5 %; +8,9 %] | -0,0 % [-6,1 %; +6,2 %] |
| h=6h | 2¢ | 5¢ | 265 | -2,5 % [-17,3 %; +14,1 %] | +9,5 % [-3,8 %; +22,6 %] |
| h=6h | 2¢ | 10¢ | 101 | +4,4 % [-21,4 %; +29,3 %] | +13,2 % [-7,9 %; +36,8 %] |
| h=2h | 1¢ | 2¢ | 916 | -5,5 % [-12,7 %; +1,9 %] | -1,6 % [-7,5 %; +4,5 %] |
| h=2h | 1¢ | 5¢ | 370 | -3,1 % [-16,4 %; +9,8 %] | +3,9 % [-7,7 %; +15,9 %] |
| h=2h | 1¢ | 10¢ | 131 | +2,4 % [-20,1 %; +26,7 %] | +11,1 % [-10,3 %; +32,5 %] |
| h=2h | 2¢ | 2¢ | 656 | -5,7 % [-15,3 %; +4,2 %] | -1,6 % [-7,5 %; +4,5 %] |
| h=2h | 2¢ | 5¢ | 286 | -5,8 % [-20,9 %; +9,2 %] | +3,9 % [-7,7 %; +15,9 %] |
| h=2h | 2¢ | 10¢ | 107 | -2,1 % [-30,0 %; +23,5 %] | +11,1 % [-10,3 %; +32,5 %] |
<!-- /T:FIJA -->

Ningún umbral da un intervalo por encima de 0.

## 7. Diagnósticos

**Frescura (`deportes.kalshi` leído en t, no operable).** Mismas filas: Brier del mercado 0,2050,
Kalshi a la hora del precio 0,2031, Kalshi en t 0,2023. Desde julio: 0,2042, 0,2041 y 0,2037.
Puntuado como oráculo, Kalshi en t sale **prometedora** (ganancia en la confirmación +0,0005
[+0,0001; +0,0008]; 79 operaciones, +21,7 % [+2,6 %; +39,7 %]). Es ventaja de mirar el futuro: el
precio de Polymarket con el que se compara se refiere a horas antes.

**Cierre (no operable).** Línea de cierre de DraftKings sin margen, Kalshi 1 minuto antes del
inicio y el último precio de Polymarket antes del inicio (regla de `price_ts`):

<!-- T:CIERRE -->
| Ámbito | Partidos | Brier cierre DK | Brier Polymarket | Antigüedad mediana del precio de Polymarket | Con Kalshi: partidos, Brier DK / Polymarket / Kalshi |
|---|---:|---:|---:|---:|---|
| todas | 11628 | 0,2070 | 0,2087 | 10,7 h | 11083: 0,2085 / 0,2096 / 0,2085 |
| precio de Polymarket de 3 h o menos | 4583 | 0,2055 | 0,2057 | 2,0 h | 4423: 0,2067 / 0,2068 / 0,2067 |
| Básquet univ. | 3820 | 0,1804 | 0,1841 | 12,0 h | 3447: 0,1825 / 0,1843 / 0,1827 |
| Fútbol univ. | 1586 | 0,1847 | 0,1846 | 2,0 h | 1482: 0,1845 / 0,1844 / 0,1843 |
| MLB | 2415 | 0,2432 | 0,2435 | 8,2 h | 2372: 0,2429 / 0,2433 / 0,2431 |
| NBA | 1486 | 0,2057 | 0,2081 | 12,0 h | 1478: 0,2058 / 0,2081 / 0,2057 |
| NFL | 401 | 0,2199 | 0,2201 | 3,0 h | 392: 0,2197 / 0,2199 / 0,2203 |
| NHL | 1562 | 0,2381 | 0,2389 | 12,0 h | 1555: 0,2381 / 0,2389 / 0,2376 |
| WNBA | 358 | 0,1996 | 0,2007 | 3,0 h | 357: 0,2000 / 0,2011 / 0,2011 |
<!-- /T:CIERRE -->

Con un precio de Polymarket reciente (3 h o menos), los tres empatan en la cuarta cifra. Cuando
el de Polymarket es viejo (mediana de 12 h en NBA, NHL y básquet universitario, por los buckets),
pierde solo porque es viejo.

**Distancias.** `deportes.kalshi`: la distancia supera 3 puntos en el 6,0 % de las filas y 5
puntos en el 3,7 % (mediana 0,5 puntos); en el básquet universitario, 16,2 % y 11,1 %; en las
demás ligas, 1,7 % o menos y 0,3 % o menos; en la NFL, nunca. `deportes.cuotas`: la distancia supera 3 puntos en el 34,0 % de las filas y 5 puntos en el 16,6 % (mediana 2,0 puntos); en la NFL, 66,0 % y 48,8 % (mediana 4,9 puntos); en la MLB, la más cercana, 10,9 % y 2,0 %.

**A qué lado van las distancias** (filas con distancia > 3 puntos, operando hacia el oráculo,
retorno por dólar sin costos, IC por partido):

<!-- T:LADOS -->
| El oráculo prefiere al... | `deportes.kalshi`: parte, retorno [IC] | `deportes.cuotas`: parte, retorno [IC] |
|---|---|---|
| favorito | 75 %, +23,6 % [+17,2 %; +27,7 %] (n = 1455) | 45 %, -1,9 % [-6,6 %; +2,6 %] (n = 1860) |
| no favorito | 25 %, +13,5 % [-1,7 %; +28,0 %] (n = 498) | 55 %, +2,7 % [-7,6 %; +13,7 %] (n = 2250) |
| local | 73 %, +27,2 % [+19,2 %; +31,9 %] (n = 1434) | 53 %, -0,4 % [-8,4 %; +8,2 %] (n = 2181) |
| visitante | 27 %, +4,0 % [-7,4 %; +15,8 %] (n = 519) | 47 %, +1,8 % [-7,6 %; +12,4 %] (n = 1929) |
| equipo popular (5 de más volumen por liga) | 5 %, +19,8 % [+0,3 %; +35,8 %] (n = 98) | 6 %, +32,2 % [+10,8 %; +55,1 %] (n = 239) |
| otro equipo | 95 %, +21,1 % [+14,2 %; +25,9 %] (n = 1855) | 94 %, -1,4 % [-7,8 %; +5,4 %] (n = 3871) |

Filas con distancia > 3 puntos: 1953 (Kalshi) y 4110 (cuotas).
<!-- /T:LADOS -->

Kalshi se aparta sobre todo hacia el **local favorito** (casi todo básquet universitario de 2025-26: Polymarket
lo tenía barato). La apertura no favorece a ningún lado; solo los equipos populares dan +32 % [+11 %; +55 %]
(239 filas, el 6 % de los casos), un subgrupo mirado entre seis y sin costos: hipótesis para seguir, no
resultado. El grupo «popular» se arma con el volumen del descubrimiento; solo describe, no elige filas.

**Tomador frente a creador.** «Creador, cota» = comprar al precio del punto sin spread ni
comisión: es un techo, no se sabe si la orden se llenaba. Opera más filas que el tomador (el
umbral se mide sin spread), por eso su retorno medio puede salir menor.

<!-- T:MAKER_K -->
| Ámbito | Medio spread | Período | Umbral, peso | Tomador [IC] | Creador, cota [IC] |
|---|---|---|---|---|---|
| todas | 1¢ | descubrimiento | 10¢, 1.00 | +54,7 % [+47,8 %; +60,9 %] (332 ops) | +56,2 % [+48,6 %; +63,1 %] |
| todas | 1¢ | confirmacion | 10¢, 1.00 | +15,9 % [-3,9 %; +34,1 %] (54 ops) | +11,2 % [+1,2 %; +20,7 %] |
| todas | 2¢ | descubrimiento | 10¢, 1.00 | +53,3 % [+46,5 %; +60,0 %] (321 ops) | +56,2 % [+48,6 %; +63,1 %] |
| todas | 2¢ | confirmacion | 10¢, 1.00 | +16,2 % [-9,8 %; +41,2 %] (35 ops) | +11,2 % [+1,2 %; +20,7 %] |
| h=24h | 1¢ | descubrimiento | 10¢, 1.00 | +52,9 % [+44,5 %; +60,1 %] (209 ops) | +55,1 % [+47,1 %; +62,3 %] |
| h=24h | 1¢ | confirmacion | 10¢, 1.00 | +15,6 % [-3,9 %; +34,9 %] (51 ops) | +10,8 % [+0,2 %; +20,9 %] |
| h=24h | 2¢ | descubrimiento | 10¢, 1.00 | +51,2 % [+43,3 %; +57,7 %] (205 ops) | +55,1 % [+47,1 %; +62,3 %] |
| h=24h | 2¢ | confirmacion | 10¢, 1.00 | +15,9 % [-11,5 %; +41,7 %] (32 ops) | +10,8 % [+0,2 %; +20,9 %] |
| h=6h | 1¢ | descubrimiento | 10¢, 1.00 | +60,2 % [+50,2 %; +70,1 %] (172 ops) | +61,1 % [+51,0 %; +71,4 %] |
| h=6h | 1¢ | confirmacion | 10¢, 1.00 | +8,6 % [-48,2 %; +65,3 %] (6 ops) | +13,3 % [-46,0 %; +72,6 %] |
| h=6h | 2¢ | descubrimiento | 10¢, 1.00 | +59,0 % [+48,8 %; +68,3 %] (164 ops) | +61,1 % [+51,0 %; +71,4 %] |
| h=6h | 2¢ | confirmacion | 10¢, 1.00 | +6,6 % [-49,2 %; +62,3 %] (6 ops) | +13,3 % [-46,0 %; +72,6 %] |
| h=2h | 1¢ | descubrimiento | 10¢, 1.00 | +62,5 % [+51,7 %; +74,0 %] (152 ops) | +64,3 % [+51,7 %; +75,2 %] |
| h=2h | 1¢ | confirmacion | 10¢, 1.00 | +11,6 % [-37,4 %; +57,9 %] (7 ops) | +16,1 % [-35,9 %; +64,7 %] |
| h=2h | 2¢ | descubrimiento | 10¢, 1.00 | +59,6 % [+48,8 %; +70,0 %] (146 ops) | +64,3 % [+51,7 %; +75,2 %] |
| h=2h | 2¢ | confirmacion | 10¢, 1.00 | +9,6 % [-38,6 %; +55,2 %] (7 ops) | +16,1 % [-35,9 %; +64,7 %] |
| todas peso=1 | 1¢ | descubrimiento | 10¢, 1.00 | +54,7 % [+47,8 %; +60,9 %] (332 ops) | +56,2 % [+48,6 %; +63,1 %] |
| todas peso=1 | 1¢ | confirmacion | 10¢, 1.00 | +15,9 % [-3,9 %; +34,1 %] (54 ops) | +11,2 % [+1,2 %; +20,7 %] |
| h=24h peso=1 | 1¢ | descubrimiento | 10¢, 1.00 | +52,9 % [+44,5 %; +60,1 %] (209 ops) | +55,1 % [+47,1 %; +62,3 %] |
| h=24h peso=1 | 1¢ | confirmacion | 10¢, 1.00 | +15,6 % [-3,9 %; +34,9 %] (51 ops) | +10,8 % [+0,2 %; +20,9 %] |
| h=6h peso=1 | 1¢ | descubrimiento | 10¢, 1.00 | +60,2 % [+50,2 %; +70,1 %] (172 ops) | +61,1 % [+51,0 %; +71,4 %] |
| h=6h peso=1 | 1¢ | confirmacion | 10¢, 1.00 | +8,6 % [-48,2 %; +65,3 %] (6 ops) | +13,3 % [-46,0 %; +72,6 %] |
| h=2h peso=1 | 1¢ | descubrimiento | 10¢, 1.00 | +62,5 % [+51,7 %; +74,0 %] (152 ops) | +64,3 % [+51,7 %; +75,2 %] |
| h=2h peso=1 | 1¢ | confirmacion | 10¢, 1.00 | +11,6 % [-37,4 %; +57,9 %] (7 ops) | +16,1 % [-35,9 %; +64,7 %] |
<!-- /T:MAKER_K -->

<!-- T:MAKER_C -->
| Ámbito | Medio spread | Período | Umbral, peso | Tomador [IC] | Creador, cota [IC] |
|---|---|---|---|---|---|
| todas peso=1 | 1¢ | descubrimiento | 2¢, 1.00 | +1,0 % [-13,9 %; +14,7 %] (202 ops) | -0,5 % [-12,5 %; +11,1 %] |
| todas peso=1 | 1¢ | confirmacion | 2¢, 1.00 | -2,8 % [-10,5 %; +4,2 %] (1052 ops) | -1,2 % [-6,2 %; +4,0 %] |
| h=24h peso=1 | 1¢ | descubrimiento | 5¢, 1.00 | -7,2 % [-38,3 %; +26,4 %] (56 ops) | -1,4 % [-25,8 %; +24,2 %] |
| h=24h peso=1 | 1¢ | confirmacion | 5¢, 1.00 | +1,7 % [-15,7 %; +19,9 %] (245 ops) | +9,5 % [-7,4 %; +26,9 %] |
| h=6h peso=1 | 1¢ | descubrimiento | 5¢, 1.00 | +6,8 % [-23,3 %; +38,5 %] (58 ops) | -0,4 % [-24,1 %; +26,8 %] |
| h=6h peso=1 | 1¢ | confirmacion | 5¢, 1.00 | -1,1 % [-14,8 %; +14,2 %] (340 ops) | +9,5 % [-3,8 %; +22,6 %] |
| h=2h peso=1 | 1¢ | descubrimiento | 5¢, 1.00 | +4,5 % [-25,9 %; +39,2 %] (59 ops) | -0,3 % [-26,6 %; +28,0 %] |
| h=2h peso=1 | 1¢ | confirmacion | 5¢, 1.00 | -3,1 % [-16,4 %; +9,8 %] (370 ops) | +3,9 % [-7,7 %; +15,9 %] |
<!-- /T:MAKER_C -->

**Libros en vivo** (lectura del 12-dic-2026, unas 28-37 h antes de los partidos del 13-dic, solo
lectura): básquet universitario (29 partidos), spread mediano de Polymarket 5¢, el 48 % más ancho
que 5¢, algunos sin compradores; distancia media entre el punto medio de Kalshi y el de
Polymarket 0,6 puntos. NBA (6 partidos): spread de 1-2¢, distancia 0,7 puntos. NHL: spread de
1-2¢, distancia 0,25 puntos. El modelo de costos de 1-2¢ de medio spread se queda corto en el
básquet universitario.

## 8. Qué haría falta para operar y problemas abiertos

- **Kalshi como oráculo no agrega nada en las ligas grandes**: los dos libros ya se siguen a
  menos de 1 punto. Lo único con forma de ventaja son los mercados flacos de básquet
  universitario, donde el costo real (spread de ~5¢) se come casi todo. Para saberlo haría falta
  medir con el libro real de Polymarket en t (no existe historia de libros; habría que juntarla
  hacia adelante) y una confirmación más larga (la temporada 2026-27 termina en abril).
- **Las cuotas de apertura no tienen hora.** Sin un registro propio de cuándo se publica cada
  línea, la regla de hora es un supuesto. Un colector de cuotas con hora (ESPN cada pocas horas)
  lo resolvería; es una decisión del usuario, no se registró ninguna tarea.
- **La semántica de la hora del precio** (sección 3) es un problema compartido: cualquier oráculo
  que lea su fuente en t contra el precio de la regla del explorador puede mostrar una ventaja
  falsa del tamaño de la que aparece aquí.
- Antes de julio, las decisiones «de 6 h» y «de 2 h» usan información de ~24 h antes (buckets de
  12 h): no hay forma de medir una decisión de verdad cercana al partido en 2025-26.
- No se hicieron las líneas de spread y total (opcional).
- Básquet universitario: cuotas parciales (muestra al azar), 98 partidos sin emparejar por
  falta de equipos de fuera de la División I en el marcador de ESPN.

Cambios sugeridos en archivos compartidos (no se tocaron):

- `docs/DATOS.md` §7 y `history.py`: decir que el precio de un punto se parece al libro del
  **inicio** de su bucket, y que `prices_at` devuelva también el `ts` del punto (aquí se
  reconstruye con un cruce en `deportes_frame._point_starts`).
- Volver a medir los oráculos que leen su fuente en t contra ese precio (`politica.kalshi`, que
  usa el fin de la vela de Kalshi como `as_of`; `cripto`, con el precio spot en `as_of`).
- `scoring`: un modo de regla fija solo en la confirmación (aquí `deportes_report._fixed_rule`) y
  un medio spread por fila o por liga, para que el básquet universitario pague su spread real.
- `docs/ORACULOS.md`: sumar `deportes.kalshi` y `deportes.cuotas` a la lista.

## 9. Cómo correrlo

```
uv run --frozen python -m pmidas.oracles.deportes_run kalshi    # mercados y velas de Kalshi
uv run --frozen python -m pmidas.oracles.deportes_run espn      # marcadores, emparejado y cuotas
uv run --frozen python -m pmidas.oracles.deportes_run precios   # historias de Polymarket que faltan
uv run --frozen python -m pmidas.oracles.deportes_run medir     # marcos, puntajes, diagnósticos
uv run --frozen pmidas oracle backtest deportes.kalshi          # también deportes.cuotas
```

`medir` escribe `reports/oraculos/deportes_kalshi_frame.parquet`, `deportes_cuotas_frame.parquet`,
`deportes_kalshi_resultados.json`, `deportes_cuotas_resultados.json` y `deportes_resultados.md`.
`backtest_frame` acepta `--param ligas=nba,nfl` y `--param horas=6h,2h`; `deportes.cuotas`, además,
`--param apertura_h=6` (horas antes del inicio en que la apertura es pública, para todas las ligas)
o `--param apertura_h=t` (sin control de hora: cota optimista).

En vivo (`pmidas oracle pronosticar`): `deportes.kalshi` lee el libro actual de la lista de
mercados abiertos de Kalshi (caché de 10 minutos) y empareja con el marcador de ESPN del día;
`deportes.cuotas` lee la línea de apertura de ESPN del partido (caché de 30 minutos), el mismo
número que midió el backtest. En vivo no hay retraso de bucket: Kalshi y Polymarket se leen a la
vez.
