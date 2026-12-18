# Oráculos de política de EE. UU.

Dos oráculos medidos y una fuente investigada. Todos leen datos públicos, de solo lectura, sin
claves ni órdenes. Lo que el explorador ya midió se da por sabido: los precios de Polymarket en
política de EE. UU. están calibrados a 3–5 puntos, así que cualquier ventaja tiene que venir de
datos de fuera.

| Oráculo | Módulo | Idea |
| --- | --- | --- |
| `politica.kalshi` | `pmidas/oracles/politica_kalshi.py` | el precio medio de Kalshi del mismo suceso, con las mismas reglas |
| `politica.calificaciones` | `pmidas/oracles/politica_calificaciones.py` | Cook, Inside Elections y Sabato para las elecciones del 3-nov-2026 |

Ayudantes: `politica_data.py` (descargas y cachés), `politica_match.py` (lectura de preguntas y
comparación de reglas), `politica_run.py` (línea de órdenes). Pruebas sin red en
`tests/test_oracle_politica.py` con datos pequeños en `tests/fixtures/oracles/politica/`.

```
uv run --frozen python -m pmidas.oracles.politica_run datos           # universo, Kalshi, reglas, velas
uv run --frozen python -m pmidas.oracles.politica_run precios         # historias de Polymarket que falten
uv run --frozen python -m pmidas.oracles.politica_run backtest        # politica.kalshi: marco, puntaje, reportes
uv run --frozen python -m pmidas.oracles.politica_run calificaciones  # politica.calificaciones
uv run --frozen pmidas oracle backtest politica.kalshi                # la vía común del CLI
```

Salidas en `reports/oraculos/`: `politica_kalshi_frame.parquet`, `politica_kalshi_resultados.json`
y `.md`; lo mismo con `politica_calificaciones_*`. Cachés en `data/oracles/politica/` (reanudables:
nada que ya esté en disco se vuelve a pedir).

## Datos

- **Polymarket**: el universo sale del almacén del explorador (instantánea de solo lectura):
  13.357 mercados binarios de política de EE. UU. desde el 1-oct-2025 cuya pregunta cae en el
  filtro de texto (tasas de la Fed, Senado, gobernador, escaño de la Cámara, control, alcaldía,
  candidato, primaria, elección). **Sin filtro de volumen**: el volumen final se conoce después de
  t. Precios: 7.820 con historia en el explorador (4,26 M de puntos) y las 10 que faltaban bajadas
  con `PriceCache` (seguridad 0,05). Precio en t: `history.prices_at`, la única regla de punto en
  el tiempo del proyecto. Reglas de resolución: descripción del mercado o del evento en Gamma.
- **Kalshi**: API pública `trade-api/v2`. Mercados de la serie (`/markets`) más el archivo histórico
  (`/historical/markets`, lo liquidado antes del 13-oct-2026). Velas horarias por mercado; las del
  archivo usan `close` y las vivas `close_dollars`. Ritmo: 20 peticiones cada 10 s como mucho,
  agente de usuario descriptivo sin datos personales, todo en caché.
- **Wikipedia**: API de MediaWiki, la revisión vigente en t (`rvdir=older&rvstart=t&rvlimit=1`).
  Ritmo bajado a 10 peticiones cada 10 s tras un 429.
- **XTracker** (`xtracker.polymarket.com/api`): solo investigado, ver al final.

## politica.kalshi

### Emparejamiento

Una pregunta de Polymarket se lee con expresiones regulares (`parse_question`) y se busca el evento
de Kalshi que le toca:

| Tipo | Polymarket | Kalshi |
| --- | --- | --- |
| Fed | "Fed decreases interest rates by 25 bps after December 2025 meeting?" | `KXFEDDECISION-25DEC`, pata por subtítulo (C25, C26, H0, H25, H26) |
| Control | "Will the Republican Party control the House after the 2026 Midterm elections?" | `CONTROLH-2026-R` / `CONTROLS-2026-*` |
| Senado | "Will the Democrats win the Texas Senate race in 2026?" | `SENATETX-26-D` |
| Gobernador | "Will the Republicans win the Ohio governor race in 2026?" | `GOVPARTYOH-26-R` |
| Cámara | "Will the Democratic Party win the NC-03 House seat?" | `KXHOUSERACE-NC03-26-D` |
| Candidato | NJ/VA 2025, alcaldía de NYC 2025 | `GOVPARTYNJ-25`, `KXMAYORNYCPARTY-25`, pata cuyo subtítulo es el mismo nombre |

Reglas comparadas antes de aceptar un par (si una falla, el par se rechaza y queda en
`data/oracles/politica/rechazados.csv` con el motivo):

- Fed: la fecha de la reunión de las reglas de Polymarket ("meeting scheduled for December 9 - 10,
  2025") debe ser el día del anuncio de las reglas de Kalshi ("on December 10, 2025"); Polymarket
  debe medir el techo del rango; "subida de 25+ pb" de Polymarket = H25 + H26 de Kalshi (se suman
  los medios). Una reunión cancelada da "sin cambio" en ambas.
- Partido: la pata de Kalshi termina en `-D`/`-R` y sus reglas nombran el partido; Senado y
  gobernador: las reglas nombran el estado; Cámara: nombran el distrito ("CA-37" o "8th District
  of Wisconsin"); elección especial solo con especial; control: "control of the House/Senate in
  2026".
- Plazo: solo en la Fed (cierre de Kalshi a ≤ 1 día del fin de Polymarket). En las elecciones el
  ciclo lo fijan el ticker del evento y las reglas; el `close_time` de Kalshi se reescribe cuando
  se canta la carrera (más tarde en las reñidas) o se retira el mercado, así que compararlo
  elegiría pares con lo que pasó después de t. Una primera versión lo hacía y rechazaba
  precisamente las carreras reñidas; se quitó.

Kalshi lista la mayoría de los escaños de 2026 en `KXHOUSERACE`, pero los competitivos en una
serie propia por distrito (`HOUSEAZ1`, `HOUSENJ9`…, 85 series): se buscan ahí si el evento no está
en la primera (126 pares salen de ahí).

Diferencias de reglas que quedan y se aceptan: Kalshi resuelve por el que jura el cargo
(Senado/Cámara: "sworn in … for the term beginning in 2027") y Polymarket por la llamada de AP,
Fox y NBC o la certificación. Solo difieren si el ganador no jura (muerte, renuncia, cambio de
partido antes de enero): no pasó en los pares medidos, pero es un riesgo real de la pata.

### Pares y rechazos

**1.027 pares aceptados** (498 eventos): Cámara 842 (421 escaños), Senado 60 (30), gobernador 64
(32), control 4 (2), Fed 48 (10 reuniones, oct-2025 a dic-2026), candidatos 9 (NJ, VA y NYC 2025).
**50 rechazados**, con motivo en `rechazados.csv`:

- 32 "Kalshi no tiene el evento": 22 escaños de la Cámara sin serie en Kalshi, Senado de Florida
  (especial), Kentucky y Ohio, gobernación de Kansas y New Hampshire (Kalshi los tiene con otro
  nombre de serie o no los tiene; no se adivinó).
- 2 Senado de Luisiana: **las reglas de Kalshi dicen "Senator of Kentucky"** (error en Kalshi). Se
  rechaza: el texto que resuelve es el de las reglas.
- 16 candidatos de NJ/NYC 2025 (Andrew Yang, Brad Lander, Steve Sweeney…) que no fueron
  candidatos en la general: Kalshi solo tiene patas para los de la general.
- 0 rechazos de la Fed: las 48 patas coinciden en fecha y en medida.

### Decisiones

- t = fin del mercado de Polymarket − 30 d, 7 d, 1 d (y 6 h en la Fed), con inicio < t < cierre de
  Polymarket y t < cierre de Kalshi.
- 3.056 decisiones; 415 sin cotización de Kalshi válida en t (diferencia > 6 ¢, sin un lado o
  vela de más de 3 h); 3 sin precio de Polymarket. **2.638 filas, 490 eventos**; 90 con cotización
  de cola.
- Por tipo: Cámara 2.106 filas / 413 eventos; Senado 159 / 30; gobernador 176 / 32; control 12 / 2;
  Fed 158 / 10; candidatos 27 / 3.
- **Descubrimiento (antes del 1-jul-2026): solo 118 filas en 9 eventos** (Fed 91, candidatos 27).
  Todo lo electoral de 2026 cae en confirmación. Es poco para elegir nada.

### Resultados (medio spread 1 ¢; con 2 ¢ el Brier es el mismo)

| Corte | Filas / eventos | Brier Kalshi | Brier Polymarket | Ganancia [IC 95 %] |
| --- | --- | --- | --- | --- |
| Todas | 2.638 / 490 | 0,0443 | 0,0441 | −0,0002 [−0,0006, +0,0002] |
| Confirmación | 2.520 / 481 | 0,0461 | 0,0459 | −0,0002 [−0,0006, +0,0002] |
| Cámara | 2.106 / 413 | 0,0434 | 0,0434 | +0,0000 [−0,0004, +0,0004] |
| Senado | 159 / 30 | 0,0901 | 0,0900 | −0,0000 [−0,0018, +0,0021] |
| Gobernador | 176 / 32 | 0,0393 | 0,0369 | −0,0025 [−0,0046, −0,0006] |
| Fed | 158 / 10 | 0,0207 | 0,0212 | +0,0005 [−0,0002, +0,0012] |
| Candidatos 2025 | 27 / 3 | 0,0112 | 0,0071 | −0,0042 [−0,0096, −0,0013] |
| 30 d | 784 / 438 | 0,0602 | 0,0600 | −0,0002 [−0,0009, +0,0005] |
| 7 d | 825 / 449 | 0,0449 | 0,0437 | −0,0012 [−0,0018, −0,0006] |
| 1 d | 991 / 488 | 0,0328 | 0,0333 | +0,0006 [−0,0001, +0,0013] |
| 6 h (Fed) | 38 / 9 | 0,0034 | 0,0037 | +0,0003 [−0,0002, +0,0009] |

- **Peso de confianza** en el descubrimiento: −1,46 [−3,14, +1,41] (9 eventos; con la ventana del
  CLI, desde nov-2025: +1,09 [−2,38, +2,86], 8 eventos). Sin información: el intervalo cubre de −3
  a +3. En todas las filas (descriptivo): −0,27 [−1,70, +1,02].
- **Descubrimiento y confirmación** (protocolo de `evaluate`): con el peso ajustado (recortado a
  0) no hay operaciones y no hay veredicto. Con el oráculo solo (w = 1, la elección natural fijada
  de antemano): en el descubrimiento, 4 operaciones en 2 eventos con umbral 2 ¢, todas perdidas;
  nada sobrevive. Confirmación con el umbral 2 ¢: 29 operaciones en 22 eventos, ventaja −24,5 %
  [−75,8 %, +48,9 %], acierto 31 %; **veredicto: descartada**. Con 2 ¢ de medio spread: 8
  operaciones en 5 eventos, −57,1 % [−100 %, +14,5 %]; descartada.
- **Brechas**: |Kalshi − Polymarket| > 3 puntos en 69 filas (2,6 %; 43 eventos); el resultado cayó
  del lado de Polymarket 48 veces y del de Kalshi 21. > 5 puntos en 7 filas (0,3 %; 4 eventos):
  Polymarket 5, Kalshi 2. Por tipo (> 3 puntos): gobernador 12 filas, las 12 a favor de
  Polymarket; Senado 4/4 Polymarket; candidatos 7/7 Polymarket; control 3/3 Polymarket; Cámara
  40 filas, 22 Polymarket y 18 Kalshi; Fed 3 filas, las 3 a favor de Kalshi (2 reuniones).

**Veredicto: no sirve para operar en Polymarket.** Los dos libros son el mismo precio a menos de
un punto en el 97 % de las filas, y cuando se separan más de 3 puntos acierta Polymarket dos de
cada tres veces. La Fed es lo único donde Kalshi va un poco por delante (+0,0005 de Brier, 3 de 3
brechas), pero con 10 reuniones el intervalo cruza cero y no hay operaciones que medir. Sirve como
control de coherencia en vivo (ver abajo), no como fuente de ventaja.

Qué haría falta para operarlo: (1) arbitraje entre plataformas en vez de oráculo, comprando el
lado barato en cada una; exige cuenta en Kalshi (solo residentes de EE. UU., con verificación),
capital inmovilizado en las dos hasta la resolución, y su comisión (~0,07·p·(1−p) por contrato);
con brechas > 3 puntos en el 2,6 % de las filas no parece rendir, pero eso es decisión del
usuario. (2) Para la Fed, más reuniones: a 8 por año, harían falta años para un intervalo útil.

### En vivo

`forecast` funciona con mercados abiertos: probado el 12-dic-2026 con la reunión de enero de 2027
(5 mercados; 4,2 s en frío, 0,9 s con la caché): Kalshi 0,725 / 0,255 / 0,025 / 0,005 / 0,005
frente a Polymarket 0,745 / 0,225 / 0,0125 / 0,0075 / 0,009 (subida 25, sin cambio, subida 50+,
bajada 25, bajada 50+). Caché: mercados 6 h, velas 30 min, serie 24 h.

## politica.calificaciones

### Método

- Calificaciones de Cook, Inside Elections y Sabato tal como Wikipedia las tabulaba en t (la
  revisión vigente en t de "2026 United States House of Representatives election ratings",
  "2026 United States Senate elections" y "2026 United States gubernatorial elections"). Cada
  calificación es una cifra: Solid/Safe 3, Likely 2, Lean 1, Tilt 0,5, Tossup 0, positiva para los
  republicanos; la de la carrera es la media de las tres casas presentes.
- Mapa a probabilidad: P(gana el republicano) = 1 / (1 + e^(−b·cifra)), un solo parámetro, sin
  intercepto (una calificación es simétrica entre partidos y un intercepto aprendería el ánimo
  nacional de un ciclo). **b se ajusta solo con ciclos pasados**: las últimas calificaciones antes
  de cada elección de 2018, 2020, 2022 y 2024 contra el ganador que Wikipedia lista siete meses
  después. Nunca con resultados de 2026.
- Ciclos pasados usados: 530 carreras (Cámara 2020/2022/2024: 110/143/71; Senado 2020/2022/2024:
  35/35/32; gobernador 2018/2020/2022/2024: 36/11/36/11). La Cámara y el Senado de 2018 no se
  pudieron leer (la tabla de esa página no trae la fecha de cada casa en el formato que el lector
  espera); se dejaron fuera en vez de forzar el lector.
- b = 2,30. Calibración en los ciclos pasados (el favorito ganó / el modelo dice): cifra 0–0,75:
  66 % / 70 %; 0,75–1,5: 94 % / 91 %; 1,5–2,25: 98,6 % / 98,8 %; 2,25–3: 99,6 % / 99,9 %. Bien
  calibrado en muestra.
- Se comparan los mercados de partido de Polymarket (Cámara, Senado, gobernador) a 30 d, 7 d y 1 d
  antes del fin del mercado (4-nov-2026 04:59 UTC). Escaños de la Cámara fuera de la tabla de
  "competitivos" (Safe para todos) y carreras donde una casa nombra a un independiente quedan
  fuera. Grupo = la carrera.
- **Todas las decisiones de 2026 son posteriores al corte (1-jul-2026)**: es una prueba fuera de
  muestra pura. El descubrimiento está vacío, así que `evaluate` no puede elegir umbral ni peso y
  no da veredicto; los números de operaciones de abajo son descriptivos (todas las filas, w = 1,
  toda la grilla, nada elegido).

### Resultados (1.274 filas, 217 carreras)

| Corte | Filas / carreras | Brier oráculo | Brier mercado | Ganancia [IC 95 %] |
| --- | --- | --- | --- | --- |
| Todas | 1.274 / 217 | 0,1473 | 0,0911 | −0,056 [−0,076, −0,038] |
| Cámara | 866 / 149 | 0,1784 | 0,1054 | −0,073 [−0,100, −0,048] |
| Senado | 204 / 34 | 0,0999 | 0,0740 | −0,026 [−0,052, −0,006] |
| Gobernador | 204 / 34 | 0,0631 | 0,0474 | −0,016 [−0,046, +0,005] |
| 30 d | 424 / 212 | 0,1837 | 0,1096 | −0,074 [−0,095, −0,054] |
| 7 d | 424 / 212 | 0,1434 | 0,0861 | −0,057 [−0,079, −0,037] |
| 1 d | 426 / 213 | 0,1151 | 0,0776 | −0,038 [−0,056, −0,019] |

- Peso de confianza (todas las filas, descriptivo): **−0,81 [−1,17, −0,46]**. Negativo: alejarse
  del mercado hacia las calificaciones empeoraba la predicción.
- Brechas: |oráculo − mercado| > 3 puntos en el 75 % de las filas (960; 196 carreras), > 5 puntos
  en el 59 % (755; 160 carreras). En las de > 5 puntos el resultado cayó del lado del oráculo 428
  veces y del lado del mercado 327, pero las del oráculo son ganancias pequeñas (Safe a 0,999
  frente a 0,97) y las del mercado, pérdidas enormes (Likely R a 0,99 que ganó el demócrata).
- Operaciones del oráculo solo (w = 1, descriptivo): con medio spread 1 ¢, umbral 2 %: 370
  operaciones en 193 carreras, retorno medio −33 % [−42 %, −26 %]; umbral 5 %: 268, −45 %
  [−55 %, −35 %]; umbral 10 %: 206, −55 % [−66 %, −44 %]. Con 2 ¢, peor.
- Por qué: 2026 fue un año de ola demócrata respecto de las calificaciones. Ganaron los
  republicanos el 44 % de las carreras calificadas con una cifra media de +0,63 (favorable a R).
  A 1 d, los favoritos "Likely" (cifra 1,5–2,25) ganaron el 74 % (el mercado les daba 83 %, el
  mapa 99 %); los "Lean" (0,75–1,5), el 79 % (mercado 79 %, mapa 91–97 %). El mercado incorporó la
  ola; las casas de calificación, no.

**Veredicto: no sirve.** Las calificaciones pierden contra el precio de Polymarket en todos los
cortes y horizontes, con intervalos lejos de cero, y el peso de confianza es negativo. Cautela
honesta: todo es un solo ciclo, y la ola nacional mueve a la vez todas las carreras; los grupos
por carrera tratan como independientes cosas que no lo son, así que los intervalos son demasiado
estrechos. Pero el signo no deja duda y no hay una forma limpia de rescatarlo: ajustar un
intercepto o una pendiente con 2026 sería mirar el resultado.

## Conteo de publicaciones (Elon Musk, Trump)

Solo investigado, sin modelo.

- **La fuente existe y es la de resolución.** Los mercados de rangos ("Elon Musk # tweets …",
  "Donald Trump # Truth Social posts …") resuelven por el "Post Counter" de XTracker. Su API
  pública devuelve cada publicación con `createdAt` (cuándo se publicó) e `importedAt` (cuándo el
  rastreador la vio): `GET /api/users/elonmusk/posts` trae toda la historia de una vez (16.160
  publicaciones del 31-oct-2025 al 12-dic-2026, 6,5 MB), con filtro `startDate`/`endDate`.
  `/api/trackings` da las ventanas exactas de cada mercado (p. ej. 15-dic 17:00 UTC a 22-dic
  16:59:59 UTC). Usuarios: elonmusk (X), realDonaldTrump (Truth Social, 7.180 publicaciones desde
  el 21-ene-2026), WhiteHouse, tedcruz, ZelenskyyUa, NYCMayor, cz_binance, khamenei_ir, Cobratate.
- **Comprobado contra un mercado resuelto**: septiembre de 2026, 866 publicaciones de Elon con
  `createdAt` en el mes (hora del Este); ganó el rango 840–879. Coincide.
- **Punto en el tiempo**: hay que contar por `importedAt`, no por `createdAt`. El retraso de
  importación es de 2,7 min en la mediana y 5 min en el p90, pero el p99 es de ~18 días: hay
  cargas tardías. Con `importedAt ≤ t` el conteo parcial en t es exactamente lo que el rastreador
  mostraba entonces.
- Qué faltaría para un oráculo: un modelo de la tasa de publicación (Poisson con dispersión por
  hora del día y día de la semana, ajustado con semanas anteriores a t) que dé la probabilidad de
  cada rango dado el conteo parcial en t, y los precios de los rangos (mercados neg-risk de 10–30
  patas). Es el candidato con datos más limpios de los tres; no se construyó por el límite de
  tiempo. Caché del sondeo en `data/oracles/politica/xtracker/`.

## Supuestos y límites

- Kalshi y Polymarket comparten muchos operadores; un medio de Kalshi no es una opinión
  independiente, es otro libro del mismo público. Que ganen o no a Polymarket depende de quién
  incorpora antes la información.
- El medio de Kalshi exige compra y venta con diferencia ≤ 6 ¢ en la última vela cerrada ≤ t
  (no más vieja de 3 h). Excepción documentada: las colas (compra 0 y venta ≤ 2 ¢, o venta 1 y
  compra ≥ 98 ¢) se toman como medio y se marcan `kalshi_tail`; la suma de dos colas da ~1 ¢
  donde Polymarket marca ~0,05 ¢: no opera tras costos y apenas toca el Brier.
- `as_of` es el fin de la vela de Kalshi (o la marca de la revisión de Wikipedia), siempre ≤ t;
  `t` < cierre de Polymarket y < cierre de Kalshi.
- Los intervalos remuestrean eventos (reunión de la Fed, carrera), no mercados. En 2026 la ola
  nacional mueve todas las carreras a la vez: los intervalos por carrera son demasiado estrechos
  en los dos oráculos.
- No hecho por tiempo: emparejar el resto de la política (cierres de gobierno, umbrales de
  aprobación, nominaciones, acciones de Trump, menciones, disidencias en la Fed, primarias). Kalshi
  tiene series para casi todo (`KXFEDDISSENT`, `KXSENATE{ST}{D,R}`, `KXGOVNJNOMD`…), pero cada una
  pide leer y comparar sus reglas a mano; con el resultado de arriba (los dos libros son el mismo
  precio) no es la prioridad.
- La Cámara y el Senado de 2018 faltan en el ajuste del mapa de calificaciones; con 530 carreras
  de los otros ciclos, b apenas cambiaría.

## Cambios que harían falta en archivos compartidos

Ninguno.
