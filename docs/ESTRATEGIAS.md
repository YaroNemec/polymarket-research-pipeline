# Estrategias: qué mide el explorador y qué encontró

Este documento explica cómo las lentes del explorador buscan **dónde se equivocan los precios de
Polymarket de forma sistemática y aprovechable** por alguien paciente (sin velocidad y sin hacer
de market maker), cómo leer sus fichas y qué encontraron con los datos de hoy. Nada de esto es un
consejo de inversión: son mediciones con su incertidumbre, para que decidas tú.

La arquitectura está en [ARQUITECTURA.md](ARQUITECTURA.md); los datos y sus trampas, en
[DATOS.md](DATOS.md).

## 1. Cómo correrlo

```powershell
uv run python -m pmidas.explorer.cli lens calibracion            # una lente
uv run python -m pmidas.explorer.cli lens all                    # todas
uv run python -m pmidas.explorer.cli lens casi_seguros --param half_spread=0.005 --param cutoff=2026-04-01
uv run python -m pmidas.explorer.cli report                      # corre todas y escribe el informe
uv run python -m pmidas.explorer.cli report --guardadas          # informe con los últimos resultados guardados
```

- Mientras corre una recolección, todo se lee de la copia `data/explorer_snapshot.duckdb` (se
  renueva cada 30 minutos). Cada comando dice de qué hora son los datos.
- Cada lente guarda su resultado en `reports/lentes/<nombre>_<fecha>.json`; el informe va a
  `reports/AAAA-MM-DD_explorador.md` (y `.json`). El informe también lee las fichas de
  backtest de `reports/backtests/*.json`.
- Con `all` o `report`, los parámetros llevan el nombre de la lente: `--param calibracion.q=0.05`.

## 2. Método común

### 2.1 Qué mercados entran

Binarios, resueltos, que no son series recurrentes (los sube/baja de cripto de 5 minutos y
similares), con volumen final de al menos 5 000 USD y con su historial de precios ya bajado. Es un
universo sesgado hacia los mercados populares: los chicos no están. Además el volumen final solo
se conoce al final: se usa para elegir qué historiales bajar, nunca como señal.

### 2.2 El momento de decidir (sin mirar el futuro)

Cada regla decide a un **horizonte antes de la fecha de fin programada** (`end_time`, conocida de
antemano): 6 h, 1, 3, 7 o 30 días. Un mercado solo cuenta si **seguía abierto** en ese momento.
No se usa `closed_time − h`: 83 754 de 748 230 mercados resueltos (11 %) cerraron más de un día antes de lo programado porque
el hecho ocurrió («¿pasará X antes del 31?» cierra cuando pasa X), y anclar en el cierre real
convertiría esos mercados en apuestas ganadoras falsas.

El precio que se usa es el **último conocido** en ese momento (`pmidas/explorer/history.py`):

- Un punto del historial es un bucket: su precio se conoce al **final** del bucket. Antes de julio
  de 2026 los puntos llegan cada 12 h aunque digan 3 h, así que el ancho efectivo es el mayor entre
  la etiqueta y el salto desde el punto anterior (máximo 12 h; el primer punto usa el salto al
  siguiente). Con el ancho de la etiqueta, un mercado de la Fed habría podido «saber» la decisión
  hasta 9 horas antes.
- Los puntos de liquidación (`bucket_seconds = 0`), los posteriores al cierre (el historial sigue
  un día a 0,0005) y los que solo se conocen después del cierre no se usan nunca.
- Si el último precio tiene más de 24 h, el mercado no cuenta en ese horizonte.

Hay pruebas que fallarían si alguna de estas trampas volviera (`tests/test_explorer_history.py`,
`tests/test_lens_*.py`).

### 2.3 Lo que cuesta comprar

Un precio del historial no es un precio al que se pueda comprar. Se modela el **ask** como precio +
medio spread, redondeado **hacia arriba** al tick (0,01; 0,001 por debajo de 4¢ o por encima de
96¢) y con tope de 99,9¢, más la **comisión taker** de cada mercado
(`acciones × tasa × (p·(1−p))^exponente`; los mercados de 2025 no cobraban). Se informa con
0,5¢, 1¢ y 2¢ de medio spread; los veredictos usan **1¢**. Con 0,5¢ el modelo equivale a comprar
justo en el mejor ask de un libro de un tick de ancho: es el caso optimista. El modelo está en
`pmidas/explorer/evaluation.py`, junto con la evaluación de las operaciones.

### 2.4 Eventos, no mercados

Los mercados de un mismo evento no son independientes (gana un solo candidato; las líneas de un
partido se mueven juntas). Los mercados que comparten evento o conjunto negRisk forman un grupo, y
los intervalos se calculan **remuestreando grupos enteros** (bootstrap por grupos).

### 2.5 La cola

Comprar a 97¢ gana casi siempre y pierde todo de vez en cuando. Si en la muestra no hubo ninguna
pérdida, el bootstrap cree que el riesgo es cero. Por eso la ventaja usa una estimación «consciente
de la cola» (`stats.tail_aware_estimate`): el extremo bajo del intervalo considera la tasa de
pérdidas más alta compatible con lo observado (Wilson), y el valor p no puede ser menor que la
probabilidad binomial de ver tan pocas pérdidas si la ventaja real fuera cero.

### 2.6 Muchas pruebas a la vez

Cada lente prueba cientos de celdas; con 100 celdas sin ventaja, unas 5 parecen buenas por suerte.
Dos defensas:

1. **Separación en el tiempo**: se descubre con mercados que **cerraron antes de 2026-07-01** y se
   confirma con decisiones tomadas **desde esa fecha**, que el descubrimiento no vio.
2. **Benjamini-Hochberg** (tasa de falsos descubrimientos del 10 %) sobre los valores p de una cola
   («la ventaja es positiva») del descubrimiento.

### 2.7 Veredictos

- **prometedora**: sobrevivió a Benjamini-Hochberg en el descubrimiento **y** su intervalo fuera de
  muestra (con 1¢ de medio spread y comisión) queda por encima de cero.
- **dudosa**: positiva fuera de muestra, pero sin certeza (el intervalo cruza el cero o no pasó el
  filtro).
- **descartada**: no gana fuera de muestra.

Ninguna hoja se valida desde aquí: `VALIDATED = False` hasta que lo decidas tú, después de un
backtest con la misma clase y una temporada en `paper`.

## 3. Cómo leer una ficha

| Campo | Qué es |
|---|---|
| `title`, `description` | La regla, con todo lo necesario para programarla como hoja. |
| `edge_per_dollar` | Ganancia neta por dólar apostado **fuera de muestra**, después de spread y comisión, con su IC 95 %. +0,02 = 2 centavos por dólar. |
| `events`, `trades` | Eventos independientes y operaciones detrás del número. Con menos de ~50 eventos, desconfía. |
| `hold_days_median` | Días que el dinero queda inmovilizado (de la compra al cierre del mercado; el cobro puede tardar algo más). |
| `annualized_return` | La ventaja repetida durante un año según ese bloqueo, **sin** interés compuesto. Es un techo: supone que siempre hay otra operación igual esperando. Los detalles traen la versión con 2 días extra de cobro. |
| `worst_case` | Peor operación, frecuencia y tamaño de las pérdidas, peor mes. |
| `max_drawdown` | Peor caída de una cartera simulada de 1 000 USD que sigue la regla en orden cronológico, con hasta 5 % por evento. |
| `capacity_usd_per_day` | Aproximación gruesa: 5 % del volumen diario medio de cada mercado (volumen final / días de vida), por día del período. |
| `speed_dependence` | `ninguna` o `baja` para estas lentes; las que dependen de velocidad van aparte en el informe. |
| `details` | Números del descubrimiento, sensibilidad a 0,5/1/2¢, cartera simulada y peores operaciones. |

**IC 95 %** (intervalo de confianza): el rango donde probablemente está la ventaja real. Si su
extremo bajo es positivo, la ganancia difícilmente es suerte; si cruza el cero, puede serlo.

## 4. Resultados

Datos: **copia de lectura del 2026-12-12 02:03 UTC**, con la recolección a medio camino (unos
29 500 de 237 000 tokens con historial, empezando por los de más volumen). Informe completo:
`reports/2026-12-12_explorador.md` (y `.json`); resultados por lente en `reports/lentes/`.

### 4.1 Calibración (`calibracion`)

27 551 mercados (9 702 eventos), con fin programado entre 2026-01-01 y 2027-01-02.

- **En conjunto, los precios aciertan**: a 7 días del final, la diferencia media entre el precio y
  la frecuencia real es de 1,2 puntos.
- **Sesgo favorito–lejano, a 1 día del final**: el lado barato gana más de lo que cuesta.

  | Lado barato | Gana | Paga |
  |---|---|---|
  | 2–5¢ | 3,8 % | 3,2 % |
  | 5–10¢ | 9,4 % | 7,2 % |
  | 10–20¢ | 19,7 % | 14,7 % |
  | 20–30¢ | 29,3 % | 25,0 % |

  A 7 días el efecto es menor (5–10¢ gana 7,8 % y paga 7,2 %). A 7 y 30 días, el tramo de 2–5¢
  gana **menos** de lo que cuesta (2,4 % contra 3,3 % a 7 días).
- **Ninguna regla pasa el filtro.** Se probaron 227 celdas (horizonte × tramo × categoría, con al
  menos 30 eventos en el descubrimiento) y ninguna sobrevive a Benjamini-Hochberg con 1¢ de medio
  spread y comisión. De las 160 que ganaban en el descubrimiento, 85 siguen ganando después:
  apenas más de la mitad, cerca de lo que daría el azar.
- Las celdas generales más fuertes fuera de muestra están todas en el sesgo de los lejanos, pero
  **sin filtro de pruebas múltiples** (son orientativas, no fichas):

  | Celda | Fuera de muestra (IC 95 %) | Descubrimiento |
  |---|---|---|
  | Comprar SÍ a 10–20¢ a 1 día | +24,0 % (+8,4 % a +39,6 %) | +9,2 %, p = 0,23 |
  | Comprar NO cuando el Sí está a 80–90¢ a 1 día (el mismo fenómeno) | +25,3 % (+5,7 % a +47,1 %) | +9,2 %, p = 0,39 |
  | Comprar SÍ a 5–10¢ a 3 días | +23,1 % (+1,1 % a +47,4 %) | +30,1 %, p = 0,03 |

### 4.2 Casi seguros (`casi_seguros`)

29 097 mercados (10 406 eventos).

- **Comprar lo que cotiza a 90–99¢ poco antes del final pierde dinero.** Las 16 variantes generales
  (umbral × horizonte) quedan descartadas fuera de muestra. La menos mala: ≥ 99¢ a 6 horas del
  final, −0,08 % por dólar (IC −0,57 % a +0,03 %). La peor: ≥ 90¢ a 3 días, −1,84 %. Ninguna celda
  por categoría pasa el filtro.
- **El motivo: los favoritos caros ganan menos de lo que cuestan.**

  | Precio | Gana | Precio medio |
  |---|---|---|
  | 90–93¢ | 87,2 % | 91,6 % |
  | 93–95¢ | 92,3 % | 94,0 % |
  | 95–97¢ | 94,4 % | 96,1 % |
  | 97–98¢ | 96,4 % | 97,5 % |
  | 98–99¢ | 98,7 % | 98,5 % |
  | 99–100¢ | 99,3 % | 99,7 % |

  Las cifras son a 1 día del final. Con 1¢ de medio spread, la ventaja neta es negativa en 23 de
  los 24 tramos (precio × horizonte). Es el reverso del sesgo favorito–lejano de 4.1. En la copia
  de las 01:32 se comprobó que no es un efecto del filtro de volumen: los favoritos ganan menos de
  lo que cuestan en todos los tramos de volumen, también por encima de 1 millón de USD.
- **La cola es real.** Una cartera simulada de 1 000 USD comprando ≥ 95¢ a 1 día (hasta 5 % por
  evento) termina en 189 USD en 163 días, con una caída máxima del 82 %. La de ≥ 99¢ a 6 horas
  termina en 858 USD, con una caída máxima del 15 %.
- **La hoja demo** (`assumed_fair` 0,97, `min_edge` 0,02, es decir, compra si ask + comisión ≤
  0,95) habría comprado 1 216 veces en 831 eventos. Gana el 87,5 % y rinde −4,6 % por dólar (IC
  −7,5 % a −2,6 %). Lo justo medido por tramo de ask es 0,872 (90–92¢), 0,880 (92–94¢), 0,910
  (94–96¢) y 0,932 (96–98¢): siempre por debajo del ask. **Ningún `assumed_fair`, `min_price` o
  `max_price` dentro de 90–98¢ la vuelve rentable con estos datos.** El backtest del agente de
  backtest coincide: −6,3 % fuera de muestra como taker (IC −9,2 % a −3,4 %, 469 eventos).
- **Plazos** («¿pasará X antes de <fecha>?», 2 145 mercados). Comprar el NO tarde rinde fuera de
  muestra entre −16,7 % y +3,8 % según horizonte y precio. La mejor celda (30 días, Sí a 10–20¢)
  tiene un IC de −3,5 % a +8,9 %. Ninguna ficha.

### 4.3 Deportes y política de EE. UU. (`eeuu`)

Es la misma prueba que la calibración, con otras celdas. En deportes, liga × tipo × tramo de
precio a 24, 6 y 2 horas del inicio del partido. En política, tipo de mercado × tramo a 30, 7 y 1
días del final. Corrida del 12-dic (mercados resueltos desde noviembre de 2025):

- **Sin filtro de volumen.** Filtrar por el volumen final fabricó una ventaja falsa de unos 20
  puntos en las líneas alternativas de spread y total. Esas líneas juntan volumen durante el
  partido justo cuando el lado barato va ganando. La lente toma una línea por partido y horizonte,
  la más cercana a 50¢ en ese momento.
- **284 celdas probadas.** Dos pasan Benjamini-Hochberg en el descubrimiento, las dos del básquet
  universitario 24 horas antes, y las dos se dan vuelta en la confirmación. Comprar al favorito
  cuando el otro cotiza 30–40¢ dio +10,4 % antes de julio y −17,2 % [−30,7 %, −4,0 %] después.
- **El ganador del partido está calibrado.** El error medio es de 2 a 4 puntos en la NBA, la NFL,
  la MLB y la NHL, con un Brier de 0,21 a 0,24.
- **La comisión pesa.** En deportes no había hasta febrero de 2026; desde julio es del 5 %
  (tasa × p × (1 − p) por acción), lo que a 50¢ cuesta el 2,5 % de lo apostado.

Ninguna ficha. Los oráculos con datos de afuera (Kalshi, cuotas de DraftKings, calificaciones
electorales y conteo de posts) tampoco le ganan al precio: ver [ORACULOS.md](ORACULOS.md).

### 4.4 En resumen

Con los datos de hoy, ninguna de estas lentes deja una regla con ventaja confirmada después de
costos. La única pista con forma es la de **los lejanos de 5–30¢ a 1–3 días del final**: positivos
fuera de muestra, pero sin pasar el filtro y muy sensibles al spread real. Los «casi seguros» son
la otra cara del mismo sesgo y pierden dinero.

## 5. Preguntas abiertas

1. **Repetir con todos los datos.** Hoy los precios cubren una parte del universo y empiezan en
   enero de 2026: el período de descubrimiento (antes de julio de 2026) es chico y por eso casi
   nada puede pasar el filtro. Cuando la recolección baje 2025 y el resto de 2026, correr
   `report` de nuevo. La primera corrida bajó primero los mercados de más volumen (la muestra de hoy es la
   de los mercados grandes de cada categoría); desde el 11-dic a las 23:00 el resto llega al azar dentro de cada categoría.
2. **Lejanos de 5–30¢ a 1 día.** Ganan más de lo que cuestan en todo el período (por ejemplo, el
   lado barato de 5–10¢ gana un 9,4 % pagando un 7,2 %), y varias celdas dan positivo fuera de muestra
   con su intervalo por encima de cero, pero ninguna pasó el filtro en el descubrimiento. Es la
   pista más interesante y también la más frágil: depende mucho del spread real de esos precios
   (con el tick de 1¢, comprar a 7¢ cuesta 1–2¢ más, un 15–25 % del boleto).
3. **El reverso: favoritos de 90–97¢ caros.** Ganan 1–6 puntos menos de lo que cuestan; no es un
   efecto del filtro de volumen (se mantiene en mercados de más de 1 millón de USD). ¿Es lo mismo
   que (2) visto desde el otro lado (mercados negRisk de muchos tramos, como «¿cuántos tuits?»)?
   La lente 4 de ARQUITECTURA.md (sumas de conjuntos negRisk distintas de 1) lo respondería.
4. **Spread real.** No hay historial de libros: el spread es un supuesto (0,5/1/2¢). Para mercados
   finos, incluso 2¢ puede ser optimista. Una muestra de libros actuales por tramo de precio
   calibraría el supuesto.
5. **Cobro.** El capital se cuenta inmovilizado hasta `closed_time`; la resolución de UMA o una
   disputa pueden tardar más. Las fichas traen el anualizado con 2 días extra.
6. **Comisiones de hoy.** Los mercados de 2025 no cobraban comisión; una regla descubierta allí
   pagaría comisión ahora. La confirmación (desde julio de 2026) ya la paga.
7. **Volumen final.** El universo se elige por el volumen final (≥ 5 000 USD), que solo se conoce
   al final. Se comprobó que el resultado principal se mantiene por tramos de volumen, pero el
   sesgo no se puede quitar del todo sin el volumen a la fecha de cada decisión.
