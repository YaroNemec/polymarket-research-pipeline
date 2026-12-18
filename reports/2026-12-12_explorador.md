# Informe del explorador — 2026-12-12

- Datos: copia de lectura del 2026-12-12 03:02 UTC; generado el 2026-12-12 03:08 UTC.
- Cobertura: 68,000 mercados con historial de precios (25,778 eventos) de 237,184 posibles (binarios resueltos, no recurrentes, volumen ≥ 5 000 USD); fin programado de 2026-01-01 a 2029-01-04. Mientras la recolección no termine, la muestra pesa más los mercados grandes: los primeros 68 147 se bajaron por volumen y el resto llega al azar dentro de cada categoría.
- Fichas de backtest leídas: demo_near_certainty_2026-12-12_013404.json, demo_near_certainty_2026-12-12_013458.json, favorite_hold_2026-12-12_014217.json, favorite_hold_2026-12-12_014655.json.

## Cómo leer este informe

- **Ficha**: una regla concreta de compra, medida con datos históricos. Nada aquí es un consejo: son mediciones para que decidas tú.
- **Ventaja por dólar**: lo que habría ganado (o perdido) cada dólar apostado, ya descontados el spread supuesto y la comisión. +2 % = 2 centavos por dólar.
- **IC 95 %** (intervalo de confianza): el rango donde probablemente está la ventaja real. Si el número de la izquierda es positivo, la ganancia no se explica por suerte con un 95 % de confianza. Si el rango cruza el cero, puede ser suerte.
- **Eventos**: cuántos sucesos independientes hay detrás (un partido o una elección cuentan una vez aunque tengan muchos mercados). Con menos de ~50, desconfía.
- **Anualizado simple**: la ventaja por operación repetida durante un año según el tiempo que el dinero queda inmovilizado, sin interés compuesto. Es un techo teórico: supone que siempre aparece otra operación igual.
- **Días de bloqueo**: mediana de días desde la compra hasta el cierre del mercado; el cobro puede tardar algo más.
- **Drawdown**: la peor caída de una cartera simulada de 1 000 USD que sigue la regla (hasta 5 % por evento).
- **Capacidad USD/día**: cuánto dinero podría usar la regla por día sin mover mucho los precios. Es una aproximación gruesa.
- **Veredictos**: *prometedora* = superó el filtro de pruebas múltiples en el período de descubrimiento Y se confirmó con datos posteriores que no se usaron para encontrarla; *dudosa* = positiva fuera de muestra pero sin certeza; *descartada* = no gana.
- **Requieren velocidad**: estrategias que solo funcionan llegando antes que otros bots; van aparte.
- **Tablas**: precios, frecuencias y ventajas van como fracción (0.25 = 25 %, -0.02 = pierde 2 centavos por dólar); `_ic_bajo` y `_ic_alto` son los extremos del IC 95 %; `desc` = período de descubrimiento, `conf` = confirmación posterior; «sin filtro» = mostrado solo como referencia, sin corrección por pruebas múltiples.

## Ranking

| # | Veredicto | Estrategia | Lente | Ventaja por dólar (IC 95 %) | Anualizado simple (IC 95 %) | Eventos | Días de bloqueo | Drawdown | Capacidad USD/día |
|---|---|---|---|---|---|---|---|---|---|
| 1 | dudosa | Escalera de umbrales que rompe la monotonía | estructurales | +0.17 % (+0.07 % a +1.88 %) | +2 % (+1 % a +9 %) | 11 | 20.13 | – | 1,292 |
| 2 | dudosa | Set completo de un evento negRisk (comprar todos los SÍ o todos los NO) | estructurales | +0.55 % (+0.16 % a +2.46 %) | +1 % (+0 % a +3 %) | 6 | 385.1 | – | 328.6 |
| 3 | dudosa | Generalista sin un patrón dominante | ganadores | +0.77 % (-1.63 % a +3.44 %) | -91 % (-192 % a -46 %) | 174,483 | 4.083 | – | 2,496 |
| 4 | dudosa | Especialista en una categoría | ganadores | +6.84 % (-0.20 % a +14.48 %) | -154 % (-284 % a -64 %) | 139,907 | 11.24 | – | 404.6 |
| 5 | dudosa | Compra sorpresas baratas (precio medio <= 0.30) | ganadores | +11.43 % (-7.12 % a +37.24 %) | -229 % (-620 % a -120 %) | 29,545 | 5.294 | – | 19.23 |
| 6 | dudosa | Comprar SÍ cuando el Sí cotiza 5–10¢ a 7 días del final (deportes) | calibracion | +24.73 % (-35.27 % a +91.43 %) | +1273 % (-1815 % a +4705 %) | 111 | 7.093 | +87.9 % | 3,482 |

## Requieren velocidad

| # | Veredicto | Estrategia | Lente | Ventaja por dólar (IC 95 %) | Anualizado simple (IC 95 %) | Eventos | Días de bloqueo | Drawdown | Capacidad USD/día |
|---|---|---|---|---|---|---|---|---|---|
| 1 | dudosa | Premios de liquidez en mercados con poca competencia | recompensas | +6.45 % (+5.22 % a +16.89 %) | +2354 % (+1905 % a +6163 %) | 20 | 1 | – | 378.4 |
| 2 | dudosa | Creador de mercado: órdenes en reposo, cobra el spread | ganadores | +9.43 % (-1.68 % a +12.08 %) | +0 % (-18 % a +37 %) | 55,982 | 0.06751 | – | 1,791 |
| 3 | dudosa | Apuestas en vivo durante los partidos | ganadores | +0.36 % (-1.25 % a +2.53 %) | -433 % (-879 % a -183 %) | 156,161 | 0.1302 | – | 1,462 |
| 4 | descartada | Seguir al 10 % de wallets con más PnL en el periodo anterior | consistencia | -2.89 % (-5.41 % a -0.37 %) | – | 263,673 | – | – | – |

## Detalle de las fichas vivas

### Escalera de umbrales que rompe la monotonía

- Regla: Hoja posible: en un evento con umbrales de la misma pregunta («arriba de 100k», «arriba de 110k»), si SÍ(umbral bajo) + NO(umbral alto) cuesta menos de 1 con comisiones, comprar ambos; paga al menos 1 en todo caso. Verificar a mano que las dos preguntas resuelven con la misma fuente y fecha.
- Peor caso: sin riesgo de precio si el set es de verdad exhaustivo y las reglas coinciden; el riesgo es de ejecución (llenar unas patas y no otras) y de reglas (una pata resuelve distinto)
- Período: 2026-12-12 a 2026-12-12; 12 operaciones en 11 eventos.
- Identificador: `estructurales.ladder` (lente estructurales).
- Ojo: 17 % de las oportunidades duraron una sola ronda (~3 min).
- Ojo: Ganancia visible por ronda (ventaja x tamaño del mejor nivel): 1.74 USD de media.
- Ojo: Tamaño del mejor nivel solamente; los niveles siguientes suelen no tener ventaja.
- Ojo: El rango de la ventaja es el p10-p90 entre oportunidades, no un intervalo de confianza.
- Ojo: capacity_usd_per_day = costo de todos los sets distintos vistos (al mejor nivel) dividido por los días de escaneo, con un mínimo de un día: supone que no se renuevan dentro del día.
- Ojo: 1 de 12 ya pasaron su fecha de cierre y esperan resolución (o no tienen fecha): sin plazo conocido, sin anualizar.
- Ojo: Ventaja anualizada sobre los días hasta la resolución de la última pata: un set a 2 años con 2 centavos rinde ~1 % al año.

### Set completo de un evento negRisk (comprar todos los SÍ o todos los NO)

- Regla: Hoja posible: en eventos negRisk exhaustivos (sin «Other» ni marcadores), sumar el mejor ask de SÍ de cada resultado más la comisión taker; si es menor que 1, comprar un set por resultado al ask (igual con NO: paga n-1). Mantener hasta resolver o convertir. Tamaño = el menor tamaño del mejor nivel entre las patas.
- Peor caso: sin riesgo de precio si el set es de verdad exhaustivo y las reglas coinciden; el riesgo es de ejecución (llenar unas patas y no otras) y de reglas (una pata resuelve distinto)
- Período: 2026-12-12 a 2026-12-12; 8 operaciones en 6 eventos.
- Identificador: `estructurales.negrisk` (lente estructurales).
- Ojo: 12 % de las oportunidades duraron una sola ronda (~3 min).
- Ojo: Ganancia visible por ronda (ventaja x tamaño del mejor nivel): 4.87 USD de media.
- Ojo: Tamaño del mejor nivel solamente; los niveles siguientes suelen no tener ventaja.
- Ojo: El rango de la ventaja es el p10-p90 entre oportunidades, no un intervalo de confianza.
- Ojo: capacity_usd_per_day = costo de todos los sets distintos vistos (al mejor nivel) dividido por los días de escaneo, con un mínimo de un día: supone que no se renuevan dentro del día.
- Ojo: 2 de 8 ya pasaron su fecha de cierre y esperan resolución (o no tienen fecha): sin plazo conocido, sin anualizar.
- Ojo: Ventaja anualizada sobre los días hasta la resolución de la última pata: un set a 2 años con 2 centavos rinde ~1 % al año.

### Generalista sin un patrón dominante

- Regla: Parámetros de los ganadores de este grupo (medianas): precio de entrada 0.65, 141 posiciones al mes, apuesta 95 USD, tenencia 4.1 días, entrada 122.0 h antes del cierre; categorías: sin categoría, sports, geopolitics. Sin patrón claro: no se puede programar como regla.
- Peor caso: peor mes de un wallet mediano del grupo: -48 % del costo del mes
- Período: 2021-04 a 2026-11; 545,797 operaciones en 174,483 eventos.
- Identificador: `ganadores.generalista` (lente ganadores).
- Ojo: Ventaja de TODOS los wallets de la muestra con este patrón (987), ponderada; la de los 16 ganadores (+5.3 %) está seleccionada por resultado.
- Ojo: Intervalo entre wallets.
- Ojo: Concentración: el wallet más grande pesa 14 % del costo ponderado; el wallet mediano del grupo gana -11.9 % por dólar y 25 % de los wallets ganan.
- Ojo: El costo es precio medio x acciones compradas; sin premios de liquidez.
- Ojo: Retorno anual = mediana entre wallets de 12 x PnL mensual medio / capital pico simultáneo; no supone que el capital rota todo el año.

### Especialista en una categoría

- Regla: Parámetros de los ganadores de este grupo (medianas): precio de entrada 0.65, 16 posiciones al mes, apuesta 10 USD, tenencia 11.2 días, entrada 301.4 h antes del cierre; categorías: sin categoría, sports, geopolitics. Hoja programable solo con un modelo de la categoría (el conocimiento es la ventaja).
- Peor caso: peor mes de un wallet mediano del grupo: -45 % del costo del mes
- Período: 2021-04 a 2026-11; 325,704 operaciones en 139,907 eventos.
- Identificador: `ganadores.especialista` (lente ganadores).
- Ojo: Ventaja de TODOS los wallets de la muestra con este patrón (510), ponderada; la de los 5 ganadores (+18.1 %) está seleccionada por resultado.
- Ojo: Intervalo entre wallets.
- Ojo: Concentración: el wallet más grande pesa 24 % del costo ponderado; el wallet mediano del grupo gana -6.6 % por dólar y 30 % de los wallets ganan.
- Ojo: El costo es precio medio x acciones compradas; sin premios de liquidez.
- Ojo: Retorno anual = mediana entre wallets de 12 x PnL mensual medio / capital pico simultáneo; no supone que el capital rota todo el año.

### Compra sorpresas baratas (precio medio <= 0.30)

- Regla: Parámetros de los ganadores de este grupo (medianas): precio de entrada 0.14, 163 posiciones al mes, apuesta 2 USD, tenencia 5.3 días, entrada 26.1 h antes del cierre; categorías: politics, sin categoría. Hoja programable solo con un valor justo propio: comprar resultados <= 0.30 cuando el modelo los vea baratos. La regla sin modelo no tiene ventaja esperada.
- Peor caso: peor mes de un wallet mediano del grupo: -100 % del costo del mes
- Período: 2021-04 a 2026-11; 61,450 operaciones en 29,545 eventos.
- Identificador: `ganadores.longshots` (lente ganadores).
- Ojo: Ventaja de TODOS los wallets de la muestra con este patrón (116), ponderada; la de los 2 ganadores (+29.2 %) está seleccionada por resultado.
- Ojo: Intervalo entre wallets.
- Ojo: Concentración: el wallet más grande pesa 15 % del costo ponderado; el wallet mediano del grupo gana -43.1 % por dólar y 11 % de los wallets ganan.
- Ojo: El costo es precio medio x acciones compradas; sin premios de liquidez.
- Ojo: Retorno anual = mediana entre wallets de 12 x PnL mensual medio / capital pico simultáneo; no supone que el capital rota todo el año.

### Comprar SÍ cuando el Sí cotiza 5–10¢ a 7 días del final (deportes)

- Regla: 7 días antes de la fecha de fin programada de un mercado binario no recurrente de la categoría deportes que siga abierto, si el último precio conocido del primer resultado («Sí») está entre 5 y 10¢ (conocido hace ≤ 24 h), comprar SÍ como taker al ask (precio + 1¢ de medio spread, redondeado al tick) pagando la comisión del mercado, y mantener hasta la resolución. Precio medio del Sí en la confirmación: 7.5¢.
- Peor caso: Peor operación: -100% de lo apostado («Wimbledon ATP: Daniel Merida Aguilar vs Daniil Medvedev», 2026-07-01). Peor mes: -100.0% por dólar (2026-07).
- Período: 2026-07-01 a 2026-12-11; 117 operaciones en 111 eventos.
- Identificador: `calibracion.h7d.p05_10.sports.si` (lente calibracion).
- Con otro medio spread: 0.5c: +37.78 % (-28.55 % a +110.54 %); 1c: +24.73 % (-35.27 % a +91.43 %); 2c: +11.50 % (-42.13 % a +70.18 %).
- Ojo: Cifras de la ficha: período de confirmación (decisiones desde 2026-07-01, que el descubrimiento no vio), con 1¢ de medio spread y la comisión taker de cada mercado.
- Ojo: Capacidad aproximada: 5% del volumen diario medio de cada mercado (volumen final / días de vida), por día del período.
- Ojo: El capital queda inmovilizado hasta el cierre; el cobro puede tardar más (resolución de UMA o disputa).
- Ojo: Cartera simulada: 1,000 USD, hasta 5% por evento, en orden cronológico.

## Lo que respondió cada lente

### ¿Aciertan los precios de Polymarket? ¿Dónde se equivocan de forma sistemática y aprovechable?

Con 53,890 mercados (21,310 eventos independientes, fin programado entre 2026-01-01 y 2027-01-02) con precio conocido antes del final. A 7 días del final, la diferencia media entre precio y frecuencia real es 1.6 puntos. Favorito–lejano a 1 día: el lado barato de 2–5¢ gana 3.6 % (paga 3.2 %), 5–10¢ gana 9.3 % (paga 7.2 %), 10–20¢ gana 18.9 % (paga 14.8 %), 20–30¢ gana 28.0 % (paga 25.1 %). Favorito–lejano a 7 días: el lado barato de 2–5¢ gana 2.5 % (paga 3.3 %), 5–10¢ gana 8.1 % (paga 7.2 %), 10–20¢ gana 17.7 % (paga 14.8 %), 20–30¢ gana 28.2 % (paga 24.8 %). Se probaron 306 celdas (horizonte × tramo × categoría con ≥ 30 eventos en el descubrimiento, antes de 2026-07-01); 3 sobreviven a Benjamini-Hochberg (q = 0.1) con 1¢ de medio spread y comisión. De las 208 celdas con ventaja neta positiva en el descubrimiento y datos posteriores, 92 siguen positivas fuera de muestra (sin filtro de pruebas múltiples: solo orientativo). Fuera de muestra: 0 prometedoras y 1 dudosas. La mejor: «Comprar SÍ cuando el Sí cotiza 5–10¢ a 7 días del final (deportes)», +24.7% por dólar (IC 95 % -35.3% a +91.4%, 111 eventos).

**Tabla `cobertura`**

| mercados_universo | filas_con_precio | filas_sin_precio_fresco | mercados_con_precio | eventos_con_precio | fin_programado_desde | fin_programado_hasta |
|---|---|---|---|---|---|---|
| 56,038 | 132,487 | 6,161 | 53,890 | 21,310 | 2026-01-01 | 2027-01-02 |

**Tabla `calibracion`**

(710 filas: están en el .json)

**Tabla `favorito_lejano`**

| horizonte | tramo_lejano_centavos | mercados | eventos | precio_medio | frecuencia | frecuencia_ic_bajo | frecuencia_ic_alto | frecuencia_sobre_precio |
|---|---|---|---|---|---|---|---|---|
| 1d | 00-02 | 14,198 | 4,320 | 0.0053 | 0.004015 | 0.002859 | 0.005353 | 0.7575 |
| 1d | 02-05 | 3,691 | 2,628 | 0.032 | 0.03617 | 0.02988 | 0.0433 | 1.13 |
| 1d | 05-10 | 2,921 | 2,217 | 0.07214 | 0.09346 | 0.083 | 0.1044 | 1.296 |
| 1d | 10-20 | 4,332 | 3,246 | 0.1484 | 0.1893 | 0.1775 | 0.2014 | 1.276 |
| 1d | 20-30 | 4,486 | 3,491 | 0.2512 | 0.28 | 0.2659 | 0.2937 | 1.115 |
| 1d | 30-40 | 5,413 | 4,072 | 0.3505 | 0.3655 | 0.3528 | 0.3784 | 1.043 |
| 1d | 40-50 | 9,167 | 6,124 | 0.4602 | 0.4696 | 0.4591 | 0.4796 | 1.02 |
| 30d | 00-02 | 3,544 | 1,143 | 0.00653 | 0.007619 | 0.004653 | 0.01098 | 1.167 |
| 30d | 02-05 | 2,151 | 1,356 | 0.03344 | 0.02139 | 0.01534 | 0.0276 | 0.6395 |
| 30d | 05-10 | 1,822 | 1,291 | 0.07101 | 0.09824 | 0.08431 | 0.1129 | 1.383 |
| 30d | 10-20 | 2,647 | 1,739 | 0.1472 | 0.1609 | 0.1465 | 0.1734 | 1.093 |
| 30d | 20-30 | 2,132 | 1,493 | 0.2469 | 0.2763 | 0.2573 | 0.2956 | 1.119 |
| 30d | 30-40 | 1,620 | 1,192 | 0.3454 | 0.3389 | 0.3159 | 0.3629 | 0.9811 |
| 30d | 40-50 | 1,914 | 1,177 | 0.4565 | 0.4156 | 0.391 | 0.4401 | 0.9105 |
| 3d | 00-02 | 11,653 | 3,604 | 0.006383 | 0.008581 | 0.006443 | 0.01087 | 1.344 |
| 3d | 02-05 | 4,546 | 2,980 | 0.03198 | 0.03388 | 0.02865 | 0.03954 | 1.059 |
| 3d | 05-10 | 3,420 | 2,549 | 0.072 | 0.09225 | 0.08234 | 0.1024 | 1.281 |
| 3d | 10-20 | 4,657 | 3,317 | 0.1472 | 0.177 | 0.1664 | 0.1885 | 1.203 |
| 3d | 20-30 | 4,492 | 3,426 | 0.2494 | 0.2764 | 0.2647 | 0.2891 | 1.108 |
| 3d | 30-40 | 4,464 | 3,526 | 0.3489 | 0.3588 | 0.3442 | 0.3735 | 1.028 |
| 3d | 40-50 | 6,867 | 4,890 | 0.458 | 0.469 | 0.4575 | 0.4815 | 1.024 |
| 7d | 00-02 | 7,494 | 2,269 | 0.006125 | 0.00467 | 0.003153 | 0.006339 | 0.7626 |
| 7d | 02-05 | 3,186 | 2,017 | 0.03297 | 0.02542 | 0.01959 | 0.03159 | 0.7711 |
| 7d | 05-10 | 2,575 | 1,818 | 0.07232 | 0.08097 | 0.07067 | 0.09238 | 1.12 |
| 7d | 10-20 | 3,773 | 2,621 | 0.1484 | 0.1768 | 0.1642 | 0.1892 | 1.191 |
| 7d | 20-30 | 3,812 | 3,090 | 0.2485 | 0.2817 | 0.2675 | 0.2969 | 1.134 |
| 7d | 30-40 | 4,422 | 3,803 | 0.35 | 0.3781 | 0.3605 | 0.3949 | 1.08 |
| 7d | 40-50 | 7,088 | 5,978 | 0.4562 | 0.4728 | 0.4607 | 0.4842 | 1.036 |

**Tabla `celdas_probadas`**

(306 filas: están en el .json)

Advertencias:

- Universo: mercados binarios resueltos, no recurrentes, con volumen final ≥ 5 000 USD y con su historial ya bajado (la recolección sigue). Los mercados chicos y las series recurrentes no están.
- Un precio del historial no es un precio operable: el ask se modela como precio + medio spread (0,5, 1 y 2¢), redondeado hacia arriba al tick (0,01; 0,001 fuera de 4–96¢), más la comisión taker del mercado (en 2025 no había comisión). Sin profundidad: no se sabe cuánto se llena a ese precio.
- Cada precio se toma como conocido al final de su bucket; antes de julio de 2026 los puntos vienen cada 12 h, así que el precio usado puede tener casi un día.
- Las decisiones se anclan en la fecha de fin PROGRAMADA y solo cuentan mercados todavía abiertos; los que cerraron antes porque el hecho ocurrió no aparecen a esos horizontes (y eso es correcto).
- Intervalos de confianza al 95 % remuestreando eventos enteros (un evento y su conjunto negRisk cuentan una vez).
- El resultado 0 es «Sí» en casi todo, pero en deportes suele ser un equipo.

### ¿Comprar lo casi seguro (90–99¢) poco antes del final deja ganancia neta, y cuánto cuesta la cola?

Con 59,762 mercados (23,877 eventos, fin programado entre 2026-01-01 y 2027-01-02). Fuera de muestra, con 1¢ de medio spread y comisión, la mejor variante general es «Comprar lo que cotiza ≥ 99¢ a 6 horas del final (todas)»: -0.07% por dólar (IC 95 % -0.38% a +0.02%), pierde el 0.2% de las veces con -100% en promedio; la peor, «Comprar lo que cotiza ≥ 90¢ a 3 días del final (todas)»: -1.47%. Fichas: 0 prometedoras, 0 dudosas y 16 descartadas. Hoja demo con sus valores por defecto (assumed_fair 0.97, min_edge 0.02, es decir ask + comisión ≤ 0.95): 1,706 compras en 1,177 eventos; gana el 88.1% (el justo medido, no 0.97) y rinde -3.88% por dólar (IC 95 % -6.28% a -2.30%). Para ventaja neta, assumed_fair debería ser el justo medido de su tramo de ask (tabla hoja_demo) y la ventaja pedida, mayor que el spread. Ningún tramo de ask entre 90 y 98¢ muestra ventaja con IC por encima de 0: no hay min_price/max_price que la vuelvan rentable con estos datos. Plazos («¿X antes de <fecha>?», 2,471 mercados): comprar NO tarde rinde fuera de muestra entre -15.6% y +4.3% por dólar según horizonte y precio (celdas generales con ≥ 30 eventos); la mejor, a 7 días con el Sí a 20-35¢, tiene IC -10.5% a +14.0%. 0 fichas de plazo pasan el filtro.

**Tabla `cobertura`**

| mercados_con_precio | eventos | mercados_con_plazo | fin_programado_desde | fin_programado_hasta |
|---|---|---|---|---|
| 59,762 | 23,877 | 2,471 | 2026-01-01 | 2027-01-02 |

**Tabla `variantes`**

(208 filas: están en el .json)

**Tabla `acierto_por_precio`**

| horizonte | tramo_centavos | mercados | eventos | precio_medio | acierto_eventos | acierto_ic_bajo | acierto_ic_alto | ventaja_0.5c | ventaja_1c | ventaja_2c |
|---|---|---|---|---|---|---|---|---|---|---|
| 1d | 90-93 | 1,634 | 1,357 | 0.9159 | 0.874 | 0.8553 | 0.8906 | -0.03723 | -0.04298 | -0.05298 |
| 1d | 93-95 | 1,253 | 1,065 | 0.9402 | 0.9136 | 0.8952 | 0.929 | -0.0253 | -0.03133 | -0.03896 |
| 1d | 95-97 | 2,026 | 1,639 | 0.9606 | 0.942 | 0.9297 | 0.9524 | -0.01716 | -0.02164 | -0.03146 |
| 1d | 97-98 | 1,663 | 1,362 | 0.9751 | 0.9714 | 0.9611 | 0.979 | -0.004219 | -0.009201 | -0.01894 |
| 1d | 98-99 | 3,026 | 2,168 | 0.9853 | 0.9843 | 0.9782 | 0.9888 | -0.001979 | -0.00684 | -0.01026 |
| 1d | 99-100 | 11,275 | 3,414 | 0.9971 | 0.993 | 0.9896 | 0.9953 | -0.001236 | -0.001498 | -0.001498 |
| 3d | 90-93 | 1,969 | 1,622 | 0.9157 | 0.8773 | 0.8604 | 0.8924 | -0.03349 | -0.03868 | -0.04876 |
| 3d | 93-95 | 1,422 | 1,219 | 0.9404 | 0.9106 | 0.8932 | 0.9253 | -0.03143 | -0.03687 | -0.04462 |
| 3d | 95-97 | 2,523 | 1,968 | 0.9606 | 0.9456 | 0.9347 | 0.9548 | -0.01042 | -0.01491 | -0.02481 |
| 3d | 97-98 | 2,048 | 1,601 | 0.9751 | 0.9719 | 0.9626 | 0.9789 | -0.003592 | -0.008584 | -0.01836 |
| 3d | 98-99 | 3,234 | 2,098 | 0.9852 | 0.9728 | 0.965 | 0.979 | -0.01112 | -0.01595 | -0.01944 |
| 3d | 99-100 | 8,543 | 2,640 | 0.9966 | 0.9879 | 0.9829 | 0.9914 | -0.003135 | -0.003466 | -0.003466 |
| 6h | 90-93 | 1,483 | 1,250 | 0.9159 | 0.8664 | 0.8464 | 0.8841 | -0.04323 | -0.04921 | -0.05913 |
| 6h | 93-95 | 1,138 | 974 | 0.9402 | 0.9045 | 0.8844 | 0.9214 | -0.03313 | -0.03934 | -0.04695 |
| 6h | 95-97 | 1,688 | 1,364 | 0.9604 | 0.9421 | 0.9284 | 0.9533 | -0.01696 | -0.02148 | -0.0313 |
| 6h | 97-98 | 1,382 | 1,112 | 0.9753 | 0.9703 | 0.9586 | 0.9788 | -0.005541 | -0.01052 | -0.02024 |
| 6h | 98-99 | 2,561 | 1,857 | 0.9852 | 0.9876 | 0.9815 | 0.9917 | 1.378e-05 | -0.00486 | -0.008393 |
| 6h | 99-100 | 12,586 | 3,642 | 0.9975 | 0.9945 | 0.9915 | 0.9964 | -0.0005456 | -0.0007618 | -0.0007618 |
| 7d | 90-93 | 1,505 | 1,182 | 0.9157 | 0.8773 | 0.8574 | 0.8948 | -0.02998 | -0.03555 | -0.04564 |
| 7d | 93-95 | 1,032 | 854 | 0.9403 | 0.9262 | 0.9067 | 0.9419 | -0.01215 | -0.01796 | -0.02582 |
| 7d | 95-97 | 1,935 | 1,416 | 0.9602 | 0.9597 | 0.9482 | 0.9688 | 0.002103 | -0.002394 | -0.01243 |
| 7d | 97-98 | 1,296 | 1,028 | 0.975 | 0.9786 | 0.9678 | 0.9858 | 0.002562 | -0.002459 | -0.01228 |
| 7d | 98-99 | 1,906 | 1,252 | 0.9852 | 0.9864 | 0.9784 | 0.9915 | -0.001092 | -0.005973 | -0.009516 |
| 7d | 99-100 | 5,662 | 1,675 | 0.9966 | 0.9904 | 0.9845 | 0.9941 | -0.001535 | -0.001842 | -0.001842 |

**Tabla `hoja_demo`**

| tramo_ask_centavos | operaciones | eventos | ask_medio | justo_medido | ventaja | ventaja_ic_bajo | ventaja_ic_alto |
|---|---|---|---|---|---|---|---|
| 90-92 | 770 | 586 | 0.905 | 0.8751 | -0.04339 | -0.07584 | -0.01347 |
| 92-94 | 835 | 613 | 0.9253 | 0.8862 | -0.0395 | -0.07031 | -0.0158 |
| 94-96 | 1,086 | 725 | 0.9451 | 0.9144 | -0.02938 | -0.05427 | -0.01126 |
| 96-98 | 2,651 | 1,185 | 0.9691 | 0.9395 | -0.01953 | -0.04342 | -0.009006 |

**Tabla `plazo_fijo`**

(143 filas: están en el .json)

Advertencias:

- Universo: mercados binarios resueltos, no recurrentes, con volumen final ≥ 5 000 USD y con su historial ya bajado (la recolección sigue). Los mercados chicos y las series recurrentes no están.
- Un precio del historial no es un precio operable: el ask se modela como precio + medio spread (0,5, 1 y 2¢), redondeado hacia arriba al tick (0,01; 0,001 fuera de 4–96¢), más la comisión taker del mercado (en 2025 no había comisión). Sin profundidad: no se sabe cuánto se llena a ese precio.
- Cada precio se toma como conocido al final de su bucket; antes de julio de 2026 los puntos vienen cada 12 h, así que el precio usado puede tener casi un día.
- Las decisiones se anclan en la fecha de fin PROGRAMADA y solo cuentan mercados todavía abiertos; los que cerraron antes porque el hecho ocurrió no aparecen a esos horizontes (y eso es correcto).
- Intervalos de confianza al 95 % remuestreando eventos enteros (un evento y su conjunto negRisk cuentan una vez).
- El resultado 0 es «Sí» en casi todo, pero en deportes suele ser un equipo.
- El capital queda inmovilizado desde la compra hasta el cierre del mercado; el cobro puede tardar más: cada ficha trae el anualizado con 2 días extra.
- Las variantes se solapan (≥ 90¢ incluye ≥ 95¢): no son estrategias independientes.
- Plazos: la pregunta se reconoce con una expresión regular («by <fecha>», «before <año>»...); revisada a mano sobre una muestra, puede fallar en casos raros.

### ¿Cuántas cuentas ganan de forma consistente en Polymarket, cuántas lo harían solo por suerte, y los que ganaron antes siguen ganando?

Muestra aleatoria de 3454 wallets activos en mercados que cerraron entre 2026-07-01 y 2026-12-01; representan unas 530,148 cuentas [469,598, 595,748]. Ganan en el total de sus meses cubiertos el 21.23 % [17.83, 25.20]. Ganadores consistentes (regla principal): 1.09 % [0.38, 2.32] = unas 5,793 cuentas [1,970, 11,629]. Solo por suerte se esperarían 0.82 % (banda 0.34-1.25 %; sin comisiones 0.84 %), unas 4,374 cuentas: el exceso sobre la suerte es +0.27 puntos. Con una ventaja real de +1c o +2c por acción, la misma actividad daría 1.5 % y 1.8 %. Wallets cuyo PnL no se explica por suerte, por el total o por su regularidad mes a mes (Benjamini-Hochberg al 10 %):1.19 % [0.39, 2.40] = unas 6,314 cuentas; con el nulo mixto (secundario: signo al azar para lo vendido antes de resolver), 1.14 % [0.38, 2.36] = unas 6,032 cuentas, y la suerte daría 0.90 % de consistentes. Persistencia: de 1331 wallets con actividad en ambos periodos, el decil con más PnL hasta 2026-06 ganó -2.9 % por dólar después [-5.4, -0.4], contra -0.7 % del resto (diferencia -0.022 [-0.052, +0.010]). Capital: los ganadores consistentes tienen un capital pico mediano de 8,587 USD (p25 203, p75 75,992); 37 % operan con menos de 1 000 USD a la vez, y esos ganan una mediana de 0 USD al mes. Ganancia anual mediana sobre el capital pico: 18 %.

**Tabla `resumen`**

| cuentas_poblacion | cuentas_poblacion_ic | pct_rentables | pct_consistentes | pct_consistentes_ic | cuentas_consistentes | cuentas_consistentes_ic | pct_suerte | pct_suerte_banda | pct_suerte_sin_comision | pct_ventaja_1c | pct_ventaja_2c | pct_habilidad_bh | cuentas_habilidad_bh | cuentas_habilidad_bh_ic | wallets_muestra | wallets_consistentes_muestra | wallets_habilidad_muestra | wallets_testeables | pct_suerte_nulo_mixto | pct_habilidad_bh_mixto | cuentas_habilidad_bh_mixto | cuentas_habilidad_bh_mixto_ic | wallets_habilidad_mixto_muestra | wallets_sin_posiciones_cubiertas |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 530,148 | [469598.4175638628, 595747.608345755] | 21.23 | 1.093 | [0.38270655733656894, 2.32027209008294] | 5,793 | [1970.370874947186, 11628.541632067388] | 0.825 | [0.34023520702255755, 1.2509152268146129] | 0.8406 | 1.521 | 1.815 | 1.191 | 6,314 | [2128.644246090921, 12558.507683260412] | 3,454 | 59 | 34 | 2,088 | 0.8997 | 1.138 | 6,032 | [1983.7241698968387, 11910.982321019192] | 47 | 337 |

**Tabla `sensibilidad`**

| regla | observado_pct | ic_bajo_pct | ic_alto_pct | suerte_pct | suerte_banda_alta_pct | wallets_en_muestra | estimado_cuentas |
|---|---|---|---|---|---|---|---|
| >=5 pos/mes, >=6 meses, >=75% positivos, t>=2 | 1.093 | 0.3827 | 2.32 | 0.825 | 1.251 | 59 | 5,793 |
| >=3 pos/mes, >=6 meses, >=75% positivos, t>=2 | 1.342 | 0.5875 | 2.593 | 1.016 | 1.482 | 67 | 7,117 |
| >=10 pos/mes, >=6 meses, >=75% positivos, t>=2 | 0.3975 | 0.1896 | 0.7444 | 0.2018 | 0.2997 | 47 | 2,107 |
| >=5 pos/mes, >=4 meses, >=75% positivos, t>=2 | 1.634 | 0.76 | 2.905 | 1.218 | 1.738 | 89 | 8,665 |
| >=5 pos/mes, >=9 meses, >=75% positivos, t>=2 | 0.2507 | 0.06852 | 0.5829 | 0.06552 | 0.1373 | 22 | 1,329 |
| >=5 pos/mes, >=6 meses, >=60% positivos, t>=2 | 1.106 | 0.3946 | 2.334 | 0.863 | 1.298 | 63 | 5,863 |
| >=5 pos/mes, >=6 meses, >=90% positivos, t>=2 | 0.8596 | 0.2447 | 2.008 | 0.6459 | 1.006 | 42 | 4,557 |
| >=5 pos/mes, >=6 meses, >=75% positivos, t>=0 | 1.977 | 1.092 | 3.236 | 1.834 | 2.309 | 149 | 10,479 |
| >=5 pos/mes, >=6 meses, >=75% positivos, t>=3 | 0.3831 | 0.1477 | 0.7415 | 0.2278 | 0.3902 | 32 | 2,031 |

**Tabla `persistencia`**

| eligible | top_n | diff | spearman_roi | grupo | roi_b | pct_rentables_b |
|---|---|---|---|---|---|---|
| 1,331 | 134 | -0.0217 [-0.0520, +0.0096] (n=1331) | 0.1724 | – | – | – |
| – | – | – | – | top | -0.0289 [-0.0541, -0.0037] (n=134) | 41.79 |
| – | – | – | – | rest | -0.0071 [-0.0220, +0.0088] (n=1197) | 25.65 |

**Tabla `capital`**

| grupo | wallets | posicion_mediana_usd | costo_mensual_mediano_usd | capital_pico_mediano_usd | capital_pico_p25_usd | capital_pico_p75_usd | pct_pico_menor_1000 | pnl_mensual_mediano_usd | pnl_mensual_mediano_pico_menor_1000_usd | retorno_anual_sobre_pico_mediano |
|---|---|---|---|---|---|---|---|---|---|---|
| ganadores consistentes | 59 | 79.8 | 4,231 | 8,587 | 203.3 | 75,992 | 37.29 | 331.9 | 0.4128 | 0.1794 |
| con habilidad (BH 10 %) | 54 | 18.35 | 1,421 | 2,647 | 155.1 | 71,444 | 33.33 | 161.2 | 0.5643 | 0.1042 |
| todos | 3,325 | 9.998 | 464.5 | 594.1 | 82.64 | 3,622 | 56.33 | -5.557 | -3.598 | -0.3359 |

**Tabla `wallets`**

(3454 filas: están en el .json)

**Tabla `poblacion_por_mes`**

| mes | wallets_muestra | cuentas_estimadas | ic |
|---|---|---|---|
| 2026-07 | 2,107 | 249,886 | [223441.42585400076, 281749.033453209] |
| 2026-08 | 2,448 | 202,899 | [186460.6161474741, 220598.59419071578] |
| 2026-09 | 2,148 | 193,262 | [173648.63017543964, 213639.49589194456] |
| 2026-10 | 2,215 | 240,472 | [205170.3497756074, 288801.60625078867] |
| 2026-11 | 2,109 | 197,265 | [178538.71136985894, 216290.00383523788] |

Advertencias:

- La población es la de wallets que operaron mercados no recurrentes resueltos en la ventana; quien solo opera series up/down de cripto queda fuera.
- Los pesos corrigen que los activos entran más fácil a la muestra; son aproximados para wallets con historia cortada por el tope de posiciones.
- El intervalo de los conteos remuestrea wallets, no mercados: subestima algo la incertidumbre.
- El nulo reparte cada posición a su precio de entrada hasta la resolución: para quien sale antes es más volátil que la realidad, o sea generoso con la suerte.
- PnL por posición de la API (neto de comisiones); no incluye premios de liquidez ni rebates.

### ¿Hay sets negRisk o escaleras mal valuadas que paguen más de lo que cuestan, y cuánto duran?

11 rondas de escaneo entre 2026-12-12 y 2026-12-12. negrisk: 8 oportunidades exhaustivas con ventaja tras comisión, mediana 0.55 % por dólar (1 % anual hasta resolver), 4.87 USD visibles por ronda; 12 % duraron una sola ronda. ladder: 12 oportunidades exhaustivas con ventaja tras comisión, mediana 0.17 % por dólar (2 % anual hasta resolver), 1.74 USD visibles por ronda; 17 % duraron una sola ronda. Aparte, 100 con ventaja en eventos aumentados (no exhaustivos: son apuestas, no arbitraje).

**Tabla `familias`**

| familia | oportunidades | ventaja_mediana | anual_mediana | usd_por_ronda | una_ronda | minutos_mediana |
|---|---|---|---|---|---|---|
| negrisk | 8 | 0.005507 | 0.01273 | 4.867 | 0.125 | 37.36 |
| ladder | 12 | 0.001745 | 0.01725 | 1.744 | 0.1667 | 37.36 |

**Tabla `aumentados`**

| title | kind | max_edge | max_size_sets |
|---|---|---|---|
| Abbotsford-Mission By-Election Winner | negrisk_yes | 0.9161 | 8.24 |
| Liga MX: 2026-27 Top Goalscorer | negrisk_yes | 0.8219 | 11.8 |
| Who Will Dricus Du Plessis Fight Next? | negrisk_yes | 0.8189 | 64.1 |
| UFC: Who Will Mike Malott Fight Next? | negrisk_yes | 0.7115 | 20 |
| TIME CEO of the Year 2026 | negrisk_yes | 0.6991 | 6.6 |
| 2027 Mississippi Governor Democratic Nominee | negrisk_yes | 0.6263 | 11.1 |
| #1 Searched Actor on Google 2026? | negrisk_yes | 0.6224 | 5 |
| UFC: Who Will Salahdine Parnasse Fight Next? | negrisk_yes | 0.616 | 30 |
| Guinea-Bissau Presidential Election | negrisk_yes | 0.6139 | 5.04 |
| VALORANT Offseason: Marved Next Team | negrisk_yes | 0.6 | 13.06 |
| Next England National Team Head Coach | negrisk_yes | 0.5966 | 5 |
| Balkan Elections Combo: Serbia and Bulgaria | negrisk_yes | 0.5866 | 109.5 |
| B.C. Conservative Party Leadership Election Winner | negrisk_yes | 0.5229 | 6.4 |
| Grammys 2027: Best Traditional R&B Performance Winner | negrisk_yes | 0.4863 | 194 |
| NCAA Football: 2026 D1 Rushing Yards Leader | negrisk_yes | 0.4843 | 10 |
| VALORANT Offseason: Demon1 Next Team | negrisk_yes | 0.4809 | 5 |
| What will Pep Guardiola's next job be? | negrisk_yes | 0.436 | 6.4 |
| Next Chairman of the Council of Ministers of Bosnia and Herzegovina? | negrisk_yes | 0.4247 | 11 |
| Grammys 2027: Best Musica Urbana Album Winner | negrisk_yes | 0.4053 | 10 |
| Kanagawa Gubernatorial Election Winner | negrisk_yes | 0.3867 | 26.5 |

Advertencias:

- La ventaja es la de los mejores asks en el instante del escaneo, no un llenado real.

### ¿Qué hacen distinto los que ganan de forma consistente, y ese comportamiento rinde por sí mismo?

88 ganadores (consistentes o con habilidad estadística) entre 3454 wallets de la muestra. Frente al resto: precio de entrada mediano 0.92 contra 0.60, 34 contra 45 posiciones al mes, acierto 78 % contra 50 %, parte maker 17 % contra 0 %. Categorías de los ganadores: {'sin categoría': 36, 'crypto': 17, 'sports': 12, 'geopolitics': 9, 'esports': 5}. Arquetipo con mejor PnL por dólar entre TODOS sus wallets: longshots (+11.4 %).

**Tabla `comparacion`**

| rasgo | ganadores_mediana | resto_mediana | n_ganadores | n_resto |
|---|---|---|---|---|
| avg_entry | 0.9235 | 0.5951 | 88 | 3,360 |
| fav_share | 0.8779 | 0.1184 | 88 | 3,360 |
| long_share | 0.00537 | 0.02006 | 88 | 3,360 |
| hold_days | 1.001 | 0.433 | 88 | 3,366 |
| positions_per_month | 34.14 | 44.52 | 88 | 3,366 |
| median_stake | 19.5 | 9.99 | 88 | 3,366 |
| win_rate | 0.7836 | 0.5026 | 88 | 3,366 |
| top5_gain_share | 0.2741 | 0.2879 | 88 | 3,294 |
| maker_share | 0.1747 | 0 | 88 | 3,361 |
| live_share | 0.05157 | 0.114 | 87 | 3,355 |
| fast_share | 0 | 0 | 87 | 3,355 |
| mins_before_close | 2,225 | 717 | 87 | 3,345 |
| top_category_share | 0.5656 | 0.6234 | 88 | 3,360 |
| markets | 346.5 | 247 | 88 | 3,366 |
| roi | 0.01093 | -0.01941 | 88 | 3,360 |

**Tabla `arquetipos`**

| arquetipo | wallets | ganadores | pct_ganadores | roi_todos | roi_todos_ic | roi_wallet_mediano | pct_wallets_rentables | peso_wallet_mayor | roi_ganadores |
|---|---|---|---|---|---|---|---|---|---|
| maker | 413 | 11 | 2.663 | 0.09433 | [-0.016769114423776786, 0.12081690190582173] | 0.0006744 | 53.43 | 0.7162 | 0.02994 |
| en_vivo | 885 | 9 | 1.017 | 0.003639 | [-0.01250998661132578, 0.025289279537564106] | -0.1534 | 16.71 | 0.06523 | 0.09864 |
| rapido | 0 | 0 | 0 | – | – | – | – | – | – |
| favoritos | 543 | 45 | 8.287 | -0.0009771 | [-0.005351102375410219, 0.0040321261541346395] | -0.001195 | 34.54 | 0.115 | 0.01966 |
| longshots | 116 | 2 | 1.724 | 0.1143 | [-0.07120839776754694, 0.3723709563629237] | -0.4307 | 10.77 | 0.15 | 0.2916 |
| especialista | 510 | 5 | 0.9804 | 0.06844 | [-0.0019953777365719592, 0.1447584623456312] | -0.06624 | 30 | 0.2441 | 0.1815 |
| generalista | 987 | 16 | 1.621 | 0.007729 | [-0.016293517183099494, 0.03443037788197938] | -0.1191 | 25.35 | 0.1378 | 0.05311 |

**Tabla `rasgos`**

(3454 filas: están en el .json)

Advertencias:

- Pocos ganadores: las medianas de los ganadores son ruidosas.
- La parte maker compara dos feeds con tope de 1000 trades; es aproximada para los muy activos.
- Los arquetipos son reglas simples, no agrupamiento estadístico; un wallet cae en el primero que cumple.

### ¿Cuánto podría ganar un participante pasivo con los premios de liquidez y de tenencia?

Foto del 2026-12-12: 8703 mercados con premio de liquidez activo; en 3008 ninguna orden calificaba en ese instante (pozo teórico de 18,575 USD/día, tratado aparte). Entre los 4231 con competencia, el premio estimado por dólar bloqueado y por día tiene mediana 0.06 %; en los 20 mejores, un maker con el tamaño mínimo cobraría 1.2 USD/día por mercado (mediana) sobre ~19 USD, antes de pérdidas por llenados adversos. Exige recotizar rápido: dependencia de velocidad alta. Premio por tenencia: 5 % anual documentado en 239 de 1000 mercados líquidos muestreados.

**Tabla `mejores`**

| condition_id | question | rate_per_day | mid | max_spread_c | min_size | competition_score | my_score | share | reward_day_usd | capital_usd | reward_per_dollar_day | apr_simple | fills_per_day_guess | breakeven_cents_per_fill | volume_24h | end_date |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 0x02825e49b68cc3c2be738d60da74808e32008000000000000000000000000500 | Will "All I Want For Christmas Is You - Mariah Carey" be the Billboard Hot 100 #1 song for the week of December 26? | 100 | 0.9285 | 6.5 | 20 | 33.11 | 5 | 0.1312 | 13.12 | 18.7 | 0.7016 | 256.1 | 3.31 | 396.4 | 366.9 | 2026-12-22 23:59:00+00 |
| 0x017134eacedd716b8e748ee78eb5e494e8000000000000000000000000000000 | Will Kai Cenat finish his Marvel movie marathon by December 11, 8:29 PM ET? | 500 | 0.9465 | 6.5 | 20 | 199.3 | 5 | 0.02447 | 12.24 | 18.7 | 0.6544 | 238.9 | 13.38 | 91.45 | 3,044 | 2026-12-18 04:59:00+00 |
| 0x026b4312676254fa74d0bb84a206f183ed000b00000000000000000000000500 | Will the highest temperature in Chongqing be 11°C on December 12? | 50 | 0.325 | 4.5 | 20 | 22.12 | 0.9877 | 0.04274 | 2.137 | 18.6 | 0.1149 | 41.94 | 273.7 | 0.7809 | 2,987 | 2026-12-12 12:00:00+00 |
| 0x99b62e00d33d6ab73a6424b596ab63d0bba1197e6e09f7a21f9d4b33657ec158 | Will Ant-Man die in Avengers: Doomsday? | 100 | 0.575 | 6.5 | 20 | 23.06 | 0.4734 | 0.02012 | 2.012 | 17.8 | 0.113 | 41.25 | 4.851 | 41.46 | 161 | 2026-12-19 04:59:00+00 |
| 0x026b4312676254fa74d0bb84a206f183ed000b00000000000000000000000400 | Will the highest temperature in Chongqing be 10°C on December 12? | 50 | 0.665 | 4.5 | 20 | 26.19 | 0.9877 | 0.03633 | 1.817 | 18.6 | 0.09767 | 35.65 | 195.8 | 0.9279 | 7,174 | 2026-12-12 12:00:00+00 |
| 0x5af1af9f565ff2a26db023daa8c1f5b12f5d451ff6ee4e7b3593ce8175db7b82 | Will Reed Richards die in Avengers: Doomsday? | 100 | 0.32 | 6.5 | 20 | 31.44 | 0.4734 | 0.01483 | 1.483 | 17.8 | 0.08332 | 30.41 | 0 | – | 0 | 2026-12-19 04:59:00+00 |
| 0x021d725d3104fc1699b463ce7ae8fbff4a008000000000000000000000000000 | Will the U.K.’s August 2026–October 2026 unemployment rate be ≤4.5%? | 61 | 0.305 | 4.5 | 20 | 43.56 | 0.9877 | 0.02217 | 1.353 | 18.6 | 0.07272 | 26.54 | 4.002 | 33.8 | 63.1 | 2026-12-15 00:00:00+00 |
| 0x06a315c63de3f5ea6a673d56f73f609e6dfe553f337e0e9bbea8dc578d6d0a79 | Will Gambit die in Avengers: Doomsday? | 100 | 0.28 | 6.5 | 20 | 36.21 | 0.4734 | 0.0129 | 1.29 | 17.8 | 0.0725 | 26.46 | 0 | – | 0 | 2026-12-19 04:59:00+00 |
| 0x025d4aaed59d3ab8858162d4c5fc69ede0008000000000000000000000000200 | Democratic 2028 presidential odds 66-68% on December 18? | 55 | 0.67 | 4.5 | 20 | 42.28 | 0.9877 | 0.02282 | 1.255 | 18.6 | 0.06749 | 24.63 | 68.64 | 1.829 | 1,798 | 2026-12-18 17:00:00+00 |
| 0x017e07c02015326861447277583b97ac5c000000000000000000000000000000 | Will GPT Astra 6.3+ debut with an HLE-Diamond score of 75% or higher? | 56 | 0.0665 | 6.5 | 20 | 226.5 | 5 | 0.0216 | 1.21 | 18.7 | 0.06469 | 23.61 | 22.73 | 5.323 | 4,545 | 2027-07-01 03:59:00+00 |
| 0x022e4f1921ce619016e7a186b337477e85008000000000000000000000000300 | Will "The Hunger Games: Sunrise on the Reaping" 4th Weekend Box Office be between 14m and 17m? | 32 | 0.09 | 6.5 | 30 | 125.5 | 7.5 | 0.05637 | 1.804 | 28.05 | 0.06431 | 23.47 | 358.6 | 0.5031 | 2,043 | 2026-12-13 12:00:00+00 |
| 0x02ccb07648990c6aaa69044afc2bd7c2b5008000000000000000000000000700 | Will Revolut have the second highest private market valuation at the end of December? | 17 | 0.0725 | 6.5 | 20 | 68.67 | 5 | 0.06787 | 1.154 | 18.7 | 0.0617 | 22.52 | 0 | – | 0 | 2027-01-01 04:59:00+00 |
| 0x019d7bad93c97b4f63eb66beb2259af8fd000000000000000000000000000000 | Will Dario Amodei say "China" during "60 Minutes" extended interview? | 100 | 0.855 | 6.5 | 20 | 43.51 | 0.4734 | 0.01076 | 1.076 | 17.8 | 0.06047 | 22.07 | 0.6075 | 177.2 | 66 | 2026-12-14 00:00:00+00 |
| 0x02a73fe9db1a122c338e2df2f4db5c9bdf008000000000000000000000000200 | Will UK annual inflation be between 3.7% and 3.8% in November? | 100 | 0.47 | 4.5 | 20 | 89.89 | 0.9877 | 0.01087 | 1.087 | 18.6 | 0.05843 | 21.33 | 2.741 | 39.65 | 177.8 | 2026-12-16 11:59:00+00 |
| 0x02f3498d651740e41ba460db7bf84d9c65008000000000000000000000000100 | Will Mexico’s November unemployment rate be between 2.9% and 3.0%? | 83 | 0.375 | 4.5 | 20 | 76.47 | 0.9877 | 0.01275 | 1.058 | 18.6 | 0.0569 | 20.77 | 9.619 | 11 | 473.3 | 2026-12-24 00:00:00+00 |
| 0x02f3498d651740e41ba460db7bf84d9c65008000000000000000000000000200 | Will Mexico’s November unemployment rate be between 3.1% and 3.2%? | 42 | 0.215 | 4.5 | 20 | 39.78 | 0.9877 | 0.02423 | 1.018 | 18.6 | 0.05471 | 19.97 | 6.031 | 16.87 | 63.27 | 2026-12-24 00:00:00+00 |
| 0x027c5f2c558e023193bfd758f5900098f3008000000000000000000000000a00 | Will Volodymyr Zelenskyy be the Financial Times Person of the Year for 2026? | 8 | 0.031 | 4.5 | 20 | 34.35 | 5 | 0.1271 | 1.016 | 19.1 | 0.05322 | 19.42 | 88.88 | 1.144 | 170 | 2027-02-01 04:59:00+00 |
| 0x02c55ac6e872649090c20df47fbcfedbd9000b00000000000000000000000600 | Will the highest temperature in Tokyo be 12°C on December 13? | 21 | 0.415 | 4.5 | 20 | 20.33 | 0.9877 | 0.04632 | 0.9728 | 18.6 | 0.0523 | 19.09 | 272.2 | 0.3573 | 2,364 | 2026-12-13 12:00:00+00 |
| 0xd4b1e3240778ae3c4370ee78876bedb6020e3349eccbcd39e0f9823af80dc54c | Will Captain America (Sam Wilson) die in Avengers: Doomsday? | 100 | 0.2 | 6.5 | 20 | 51.53 | 0.4734 | 0.009103 | 0.9103 | 17.8 | 0.05114 | 18.67 | 14.29 | 6.369 | 437.6 | 2026-12-19 04:59:00+00 |
| 0x02481fa73453fb8864e1e5a52130b3fce9000b00000000000000000000000600 | Will the highest temperature in Singapore be 33°C on December 12? | 24 | 0.605 | 4.5 | 20 | 24.16 | 0.9877 | 0.03928 | 0.9428 | 18.6 | 0.05069 | 18.5 | 65.54 | 1.438 | 1,047 | 2026-12-12 12:00:00+00 |

**Tabla `vacios`**

(50 filas: están en el .json)

**Tabla `tenencia`**

| programa | tasa_anual_documentada | mercados_muestreados | mercados_elegibles | medido | nota |
|---|---|---|---|---|---|
| premio por tenencia | 0.05 | 1,000 | 239 | no | Mantener posiciones en mercados con holdingRewardsEnabled. Un set completo (SÍ + NO) vale ~1 USD pase lo que pase: si cuenta como valor de posiciones, rendiría la tasa sin riesgo de precio. Sin verificar: es una hipótesis por comprobar, no un hecho. Tasa variable y discrecional; sin datos públicos de pagos por wallet. |

Advertencias:

- Estimación de una foto; no es un backtest.
- Los llenados se adivinan con el volumen de 24 h.

## Descartadas

- Compra favoritos caros (precio medio >= 0.80) (ganadores): -0.10 % (-0.54 % a +0.40 %), 93,608 eventos.
- Comprar lo que cotiza ≥ 99¢ a 7 días del final (todas) (casi_seguros): -0.27 % (-0.84 % a -0.06 %), 774 eventos.
- Comprar lo que cotiza ≥ 97¢ a 7 días del final (todas) (casi_seguros): -0.41 % (-0.90 % a -0.09 %), 1,510 eventos.
- Comprar lo que cotiza ≥ 95¢ a 7 días del final (todas) (casi_seguros): -0.41 % (-0.99 % a -0.06 %), 1,974 eventos.
- Comprar lo que cotiza ≥ 90¢ a 7 días del final (todas) (casi_seguros): -0.76 % (-2.12 % a -0.33 %), 2,586 eventos.
- Comprar lo que cotiza ≥ 97¢ a 3 días del final (todas) (casi_seguros): -0.84 % (-1.35 % a -0.54 %), 2,608 eventos.
- Comprar lo que cotiza ≥ 99¢ a 3 días del final (todas) (casi_seguros): -0.53 % (-1.52 % a -0.26 %), 1,434 eventos.
- Comprar lo que cotiza ≥ 95¢ a 3 días del final (todas) (casi_seguros): -0.95 % (-1.56 % a -0.63 %), 3,189 eventos.
- Comprar lo que cotiza ≥ 99¢ a 1 día del final (todas) (casi_seguros): -0.20 % (-0.64 % a -0.04 %), 2,043 eventos.
- Comprar lo que cotiza ≥ 97¢ a 1 día del final (todas) (casi_seguros): -0.37 % (-0.86 % a -0.19 %), 3,122 eventos.
- Comprar lo que cotiza ≥ 90¢ a 3 días del final (todas) (casi_seguros): -1.47 % (-2.66 % a -1.10 %), 3,975 eventos.
- Comprar lo que cotiza ≥ 95¢ a 1 día del final (todas) (casi_seguros): -0.57 % (-1.30 % a -0.34 %), 3,624 eventos.
- Comprar lo que cotiza ≥ 99¢ a 6 horas del final (todas) (casi_seguros): -0.07 % (-0.38 % a +0.02 %), 2,273 eventos.
- Comprar lo que cotiza ≥ 97¢ a 6 horas del final (todas) (casi_seguros): -0.18 % (-0.55 % a -0.04 %), 3,201 eventos.
- Comprar lo que cotiza ≥ 90¢ a 1 día del final (todas) (casi_seguros): -0.97 % (-2.38 % a -0.68 %), 4,362 eventos.
- Comprar lo que cotiza ≥ 95¢ a 6 horas del final (todas) (casi_seguros): -0.34 % (-0.88 % a -0.16 %), 3,622 eventos.
- Backtest de demo_near_certainty (taker, 2026-01-01 a 2026-12-11) (backtest): -6.29 % (-9.20 % a -3.40 %), 469 eventos.
- Comprar lo que cotiza ≥ 90¢ a 6 horas del final (todas) (casi_seguros): -0.84 % (-2.16 % a -0.57 %), 4,394 eventos.
- Backtest de demo_near_certainty (maker, 2026-01-01 a 2026-12-11) (backtest): -13.77 % (-19.18 % a -8.87 %), 254 eventos.
- Backtest de favorite_hold (maker, 2026-01-01 a 2026-09-01) (backtest): -17.01 % (-29.20 % a -5.48 %), 59 eventos.
- Backtest de favorite_hold (maker, 2026-09-01 a 2026-12-11) (backtest): -19.17 % (-30.09 % a -8.71 %), 59 eventos.

## Sin datos

Fichas sin ventaja medida (no entran en el ranking, diga lo que diga su veredicto):

- Backtest de favorite_hold (taker, 2026-01-01 a 2026-09-01) (backtest): veredicto «dudosa», 0 operaciones.
- Backtest de favorite_hold (taker, 2026-09-01 a 2026-12-11) (backtest): veredicto «dudosa», 0 operaciones.
