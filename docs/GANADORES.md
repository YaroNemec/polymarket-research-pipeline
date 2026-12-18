# Ganadores consistentes en Polymarket: qué dicen los datos

Este documento mide una tesis, no la defiende ni la ataca. La tesis: «hay miles de cuentas
ganando dinero de forma consistente en Polymarket, y con poco capital alcanza para crecer».
También busca qué hacen los que ganan de verdad y lo convierte en fichas de estrategia
(`StrategyCard`) para el reporte del explorador.

Todo es **solo lectura**: datos públicos de Gamma, CLOB y la Data API. Nada aquí firma ni crea
órdenes. Las direcciones de wallet son datos públicos de la cadena; el análisis mira
comportamientos, no personas.

## 1. Piezas

| Archivo | Qué hace |
|---|---|
| `pmidas/explorer/sample.py` | Muestra aleatoria de wallets, elegida **sin mirar su PnL**. Reanudable. `pmidas explore sample recolectar` / `estado`. |
| `pmidas/explorer/lenses/consistency.py` | Lente `consistencia`: definiciones prerregistradas, modelo nulo (cero habilidad), persistencia fuera de muestra, tamaño de la población y capital. |
| `pmidas/explorer/lenses/winners.py` | Lente `ganadores`: rasgos de cada wallet, arquetipos y una ficha por arquetipo. |
| `pmidas/explorer/scan.py` | Escaneo en vivo de sets negRisk y escaleras de umbrales mal valuados. `python -m pmidas.explorer.scan --rounds 12 --every-minutes 3`. |
| `pmidas/explorer/lenses/structural.py` | Lente `estructurales`: fichas a partir de los escaneos guardados en `reports/scans/`. |
| `pmidas/explorer/lenses/rewards.py` | Lente `recompensas`: premios de liquidez y de tenencia. `python -m pmidas.explorer.lenses.rewards` toma una foto. |

Datos: `data/explorer_sample.duckdb` (la muestra; su copia de lectura es
`data/explorer_sample_snapshot.duckdb`) y la foto del almacén principal
(`data/explorer_snapshot.duckdb`, vía `snapshot.open_for_reading()`) para los metadatos de
mercado (categoría, comisiones, fechas).

## 2. Método

### 2.1 La muestra: por qué no sirve el ranking

Los rankings de Polymarket muestran a los que ya ganaron. Contar ganadores ahí es sesgo de
supervivencia: sin saber cuántos lo intentaron, no se puede separar habilidad de suerte. Por eso
la muestra se arma al revés, sin mirar el PnL:

1. **Marco de mercados.** Todos los mercados resueltos, no recurrentes, que cerraron entre el
   1-jul-2026 y el 1-dic-2026 (352 230 mercados en la foto del almacén principal).
2. **Mercados por estratos.** Estrato = categoría × mes de cierre. Se reparten 600 mercados con
   asignación proporcional a la raíz del tamaño del estrato (mínimo 2 por estrato): 604 mercados
   en 59 estratos.
3. **Participantes de cada mercado.** Unión de los tenedores de posiciones (cerradas y abiertas)
   y de quienes aparecen en el feed de trades (hasta 5 páginas de 1000). Las posiciones solas
   pierden ~25 % de los que operaron.
4. **Pozo de wallets y orden de sorteo.** El pozo (43 218 wallets) se baraja una vez con una
   semilla fija. Cualquier prefijo del orden es una muestra aleatoria simple del pozo: por eso
   la recolección se puede cortar y reanudar sin sesgo.
5. **Historial de cada wallet.** PnL diario acumulado, hasta 2000 posiciones cerradas, 500
   abiertas y 1000 trades (todos y solo taker). Las «abiertas» incluyen las posiciones ya
   resueltas que nadie cobró (`REDEEMABLE`), casi todas perdedoras. Si una de las dos listas
   llega a su tope, los meses anteriores a su fila más vieja se descartan: de lo contrario
   esos meses guardarían las ganancias y perderían las pérdidas.

**Pesos.** Un wallet entra al pozo si opera en alguno de los mercados sorteados. Su probabilidad
de entrar es π = 1 − Π_s (1 − f_s)^{k_s}, con f_s la fracción de mercados sorteados en el estrato s
y k_s los mercados del wallet en ese estrato. Los wallets que operan mucho entran más fácil; el
peso 1/π lo corrige (Horvitz-Thompson). La segunda etapa (cuántos del pozo se recolectaron) se
suma al peso. Para los meses de la ventana que el historial truncado no deja ver, se extrapola
con el promedio de log(1 − π) de los meses visibles.

### 2.2 Definiciones prerregistradas

Se fijaron **antes** de ver resultados (están en el docstring de `consistency.py`):

- **Unidad:** posición resuelta. PnL = `total_pnl` de la Data API; costo = precio medio ×
  acciones; mes = mes de cierre del mercado.
- **Mes activo:** al menos 5 posiciones resueltas en el mes.
- **Ganador consistente:** al menos 6 meses activos, al menos 75 % de meses positivos, PnL total
  > 0 y t ≥ 2 (t de la media mensual).
- **Modelo nulo (cero habilidad):** cada posición se sostiene hasta resolver y gana con
  probabilidad igual a su precio de entrada; paga la comisión taker una vez. 400 repeticiones.
  Variantes: sin comisión, y con ventaja real de +1 y +2 centavos por acción.
- **Habilidad por wallet:** p-valor del PnL frente a sus propias repeticiones nulas, y
  Benjamini-Hochberg al 10 % entre wallets con al menos 3 meses activos.
- **Persistencia:** periodo A hasta 2026-06, periodo B de 2026-07 a 2026-11. Con al menos 20
  posiciones en A y 10 en B, se ordena por PnL total en A y se compara el PnL por dólar en B
  del decil superior contra el resto (bootstrap).
- **Sensibilidad:** 8 variantes de la regla (3 o 10 posiciones por mes, 4 o 9 meses, 60 % o 90 %
  positivos, t ≥ 0 o t ≥ 3).

### 2.3 Cambios después del piloto (declarados)

El piloto de 200 wallets mostró dos fallas del nulo prerregistrado, y una revisión de los datos
a mitad de la recolección mostró un sesgo (punto 3). Se agregaron cosas, sin quitar nada; la
regla principal sigue igual:

1. **Nulo mixto (secundario).** El nulo principal trata como «sostenida hasta resolver» a una
   posición vendida antes. Un scalper que gana 1 centavo sobre una entrada a 0.50 parece una
   moneda al aire sobre todo su tamaño, y su p-valor sale grande. En el nulo mixto, las
   posiciones vendidas antes (precio de salida implícito estrictamente entre 0.02 y 0.98)
   conservan el tamaño de su movimiento con signo al azar.
2. **P-valor más fino.** 400 repeticiones no bajan de p = 1/401, y Benjamini-Hochberg con miles
   de wallets necesita p < 1e-4. El p-valor por wallet pasa a ser
   min(1, 3 × min(p de repeticiones del total, cota de Bernstein del total, p de repeticiones
   de la t mensual)), con 5000 repeticiones más para los candidatos cerca del piso. La
   corrección de Bonferroni (×3) mantiene el test válido. La t mensual atrapa al que gana mes
   tras mes con poca varianza, que el total solo no distingue. Comprobado en datos sintéticos
   sin habilidad: no marca a casi nadie.
3. **Tope de la lista de abiertas.** Con 2423 wallets, el 10 % tenía la lista de abiertas
   llena (500): les faltaban las perdedoras sin cobrar de los meses viejos y parecían mejores
   de lo que eran. Con esa lista sin corregir, 83 wallets salían «con habilidad»; con la
   corrección del punto 5 de §2.1, 32 (en una muestra mayor). Los números de §3 ya la incluyen.

## 3. Resultados

Muestra final: **3454 wallets** del pozo de 43 218 (los primeros 3454 del orden de sorteo).
Recolección cerrada el 12-dic-2026 a las 02:40 UTC; metadatos de mercado de la foto del almacén
principal del 12-dic-2026 02:33 UTC. Las posiciones cuentan si su mercado resolvió hasta
nov-2026. Intervalos al 95 %, remuestreando wallets.

### 3.1 ¿Hay miles de cuentas que ganan de forma consistente?

| Medida | Valor (IC 95 %) |
|---|---|
| Cuentas activas en mercados que cerraron jul–nov 2026 | ~530 000 [470 000, 596 000] |
| Por mes | ~190 000–250 000 |
| Ganan en el total de sus meses cubiertos | 21,2 % [17,8, 25,2] |
| Ganadores consistentes (regla principal) | 1,09 % [0,38, 2,32] ≈ 5 800 cuentas [2 000, 11 600] |
| Esperado solo por suerte (nulo principal) | 0,82 % (banda 0,34–1,27 %) ≈ 4 400 cuentas |
| Exceso sobre la suerte | +0,27 puntos ≈ 1 400 cuentas, **dentro de la banda de la suerte** |
| Con una ventaja real de +1 c / +2 c por acción, la misma actividad daría | 1,55 % / 1,80 % |
| Habilidad por wallet (BH 10 %, nulo principal) | 1,18 % [0,38, 2,38] ≈ 6 200 cuentas [2 100, 12 600]; 32 wallets |
| Habilidad por wallet (BH 10 %, nulo mixto) | 1,12 % [0,37, 2,35] ≈ 6 000 cuentas; 44 wallets |

Lectura:

- **Contar «consistentes» no separa habilidad de suerte.** Con 530 000 cuentas, el azar solo ya
  fabrica unas 4 400 que ganan 6 meses de 8 con t ≥ 2. Lo observado (5 800) queda dentro de la
  banda de la suerte. En las 8 variantes de la regla pasa lo mismo, salvo las más exigentes:
  con ≥ 9 meses activos se observan 0,25 % contra 0,06 % de suerte (banda alta 0,12 %), y con
  ≥ 10 posiciones al mes, 0,40 % contra 0,20 % (banda alta 0,29 %).
- **La prueba por wallet sí encuentra habilidad.** Del orden de 6000 cuentas (1,2 %, con un
  intervalo ancho: 2000 a 12 600) tienen un PnL que el azar no explica, con a lo sumo 10 % de
  falsos positivos. «Miles» se sostiene; «muchos miles» no se puede afirmar.
- **El 79 % de las cuentas pierde** en el total de sus meses cubiertos.

### 3.2 ¿Los que ganaron antes siguen ganando?

No. De 1331 wallets con actividad en ambos periodos, el decil con más PnL hasta jun-2026 ganó
**−2,9 % por dólar** después [−5,4, −0,4], contra −0,7 % del resto. Diferencia −2,2 puntos
[−5,2, +1,0]. Correlación de rangos del PnL por dólar entre periodos: 0,17. Copiar al que más
ganó (ficha `consistencia.copiar_decil_superior`) queda **descartada**.

### 3.3 ¿Alcanza con poco capital?

| Grupo | Wallets | Capital pico mediano | p25–p75 | Con < 1000 USD | PnL mensual mediano | Esos < 1000 USD ganan al mes | Retorno anual sobre el pico (mediana) |
|---|---|---|---|---|---|---|---|
| Ganadores consistentes | 59 | 8 600 USD | 200–76 000 | 37 % | 332 USD | 0,41 USD | 18 % |
| Con habilidad (BH) | 49 | 2 400 USD | 150–63 000 | 33 % | 55 USD | 0,56 USD | 10 % |
| Todos | 3325 | 590 USD | 83–3 600 | 56 % | −5,6 USD | −3,6 USD | −34 % |

Capital pico = lo máximo que el wallet tuvo en juego a la vez (suma del costo de las posiciones
abiertas simultáneamente). Lectura: un tercio de los que ganan opera con menos de 1000 USD, pero
esos ganan centavos al mes. Los que ganan dinero que importa tienen miles o decenas de miles en
juego, y su retorno mediano sobre ese capital es de 10–18 % al año, no de varias veces el
capital. La tesis «con poco capital alcanza para crecer» no aparece en los datos.

### 3.4 Qué hacen los que ganan

86 ganadores (consistentes o con habilidad por cualquiera de los dos nulos) contra el resto
(medianas por wallet):

| Rasgo | Ganadores | Resto |
|---|---|---|
| Precio medio de entrada | 0,92 | 0,60 |
| Parte del costo en favoritos (≥ 0,85) | 88 % | 12 % |
| Acierto | 78 % | 50 % |
| Parte de trades como maker | 17 % | 0 % |
| Posiciones al mes | 34 | 45 |
| Apuesta mediana | 19 USD | 10 USD |
| Entrada antes del cierre | 37 h | 12 h |
| Parte de lo operado con el partido ya empezado | 5 % | 11 % |

Arquetipos (cada wallet en uno, por prioridad). La ventaja de la ficha es la de **todos** los
wallets con ese comportamiento, ponderada; la de los ganadores está seleccionada por resultado y
se muestra aparte:

| Arquetipo | Wallets | Ganadores | PnL por dólar, todos (IC 95 %) | Wallet mediano | Wallets que ganan | Ganadores | Veredicto |
|---|---|---|---|---|---|---|---|
| Maker (≥ 60 % maker) | 413 | 11 | +9,4 % [−1,7, +12,1] | +0,1 % | 53 % | +3,0 % | dudosa: un wallet pesa 72 % |
| En vivo (≥ 40 % en partido) | 885 | 9 | +0,4 % [−1,3, +2,5] | −15,3 % | 17 % | +9,9 % | dudosa, no programable |
| Favoritos (entrada ≥ 0,80) | 543 | 43 | −0,1 % [−0,5, +0,4] | −0,1 % | 35 % | +1,9 % | descartada |
| Longshots (entrada ≤ 0,30) | 116 | 2 | +11,4 % [−7,1, +37,2] | −43,1 % | 11 % | +29,2 % | dudosa |
| Especialista (≥ 70 % en una categoría) | 510 | 5 | +6,8 % [−0,2, +14,5] | −6,6 % | 30 % | +18,1 % | dudosa |
| Generalista | 987 | 16 | +0,8 % [−1,6, +3,4] | −11,9 % | 25 % | +5,3 % | dudosa |

Lectura:

- **Ningún comportamiento rinde por sí mismo.** Todos los intervalos cruzan el cero. Los
  ganadores rinden más que su grupo en todos los casos: eso es selección, no una regla copiable.
- **Comprar favoritos no es una ventaja**: −0,1 % por dólar entre 543 wallets. Los ganadores
  compran favoritos porque esa forma de operar da muchos meses positivos (y la regla de
  consistencia los premia); el nulo ya lo tiene en cuenta.
- **El maker es el único con mayoría de wallets ganadores** (53 %), con un PnL por dólar
  mediano casi nulo (+0,1 %) y sin contar premios de liquidez. Exige cotizar sin pausa.
- El retorno anual de las fichas de arquetipo es la mediana entre wallets de 12 × PnL mensual
  medio / capital pico; es negativo en todos salvo el maker (+0,3 % [−17, +37]).

### 3.5 Escaneo estructural (en vivo, solo lectura)

11 rondas cada ~3,5 min, del 12-dic-2026 01:55 a 02:33 UTC, sobre 3076 grupos (2731 eventos
negRisk y 345 escaleras de umbrales) de los 6000 primeros eventos con liquidez ≥ 1000 USD.

| Familia | Oportunidades exhaustivas con ventaja tras comisión | Ventaja mediana por dólar | Anual hasta resolver (mediana) | USD visibles por ronda | Duraron una sola ronda | Duración mediana |
|---|---|---|---|---|---|---|
| Set negRisk completo | 8 | 0,55 % | 1,3 % | 4,9 | 12 % | 37 min (todo el escaneo) |
| Escalera de umbrales | 12 | 0,17 % | 1,7 % | 1,7 | 17 % | 37 min |

- Las incoherencias **existen y duran**, pero son chicas: unos 5–7 USD de ganancia visible por
  ronda en todo el mercado, al tamaño del mejor nivel. La mayor fue un set de 4 resultados a
  2,5 centavos por set con 178 sets, que resuelve en ~700 días (1,3 % al año).
- Varias tienen menos de 5 acciones en el mejor nivel: por debajo del mínimo de orden.
- Aparte hubo 100 «oportunidades» en eventos **aumentados** (con «Other» o marcadores). No son
  arbitraje: el set no cubre todos los resultados.
- La primera versión agrupaba mal algunas escaleras (preguntas distintas en un mismo evento) y
  mostraba ventajas falsas de 40–75 centavos. Ahora una escalera exige la misma pregunta con
  distinto número.

### 3.6 Premios (foto del 12-dic-2026 01:35 UTC)

- **Liquidez:** 8703 mercados con premio activo. En 3008 ninguna orden calificaba en ese
  instante (pozo teórico de 18 575 USD/día; casi todos mercados de menciones o eventos que
  saltan de golpe). Entre los 4231 con competencia, el premio estimado tiene una mediana de
  0,06 % por dólar bloqueado y por día. En los 20 mejores, un maker con el tamaño mínimo
  (20 acciones por lado, ~19 USD) cobraría ~1,2 USD/día por mercado antes de pérdidas por
  llenados adversos. El punto de equilibrio mediano es de 6,4 centavos por acción llenada.
  Es una estimación (n = 0 llenados medidos), con dependencia de velocidad alta.
- **Tenencia:** 5 % anual documentado en 239 de 1000 mercados líquidos muestreados. Es la tasa
  del programa, no una ventaja medida: va en las tablas de la lente, no en las fichas.

### 3.7 Respuesta a la tesis

1. «Hay miles de cuentas ganando de forma consistente»: **sí, del orden de 6000** (1,2 % de
   ~530 000) con habilidad estadística. Pero contar las que «ganan casi todos los meses» no
   prueba nada: el azar fabrica casi tantas.
2. «Con poco capital alcanza para crecer»: **no aparece en los datos.** Los ganadores con menos
   de 1000 USD en juego ganan centavos al mes. Los que ganan cientos de dólares al mes tienen
   miles en juego y rinden 10–18 % al año sobre ese capital.
3. «Copiar lo que hacen»: los rasgos de los ganadores (favoritos, maker, entrar con tiempo) no
   rinden por sí mismos entre todos los que los comparten, y el que más ganó antes no siguió
   ganando después. Lo que distingue a los ganadores no está en estas variables: probablemente
   sea información o modelos propios por mercado, que no se ven desde fuera.

## 4. Límites

- **Ventana corta.** Los mercados del marco cerraron en cinco meses (jul–nov 2026). La historia
  de cada wallet llega más atrás, pero truncada en 2000 posiciones cerradas: los muy activos
  solo muestran sus últimos meses.
- **Posiciones sin metadatos.** ~30 % de las posiciones son de mercados que el almacén principal
  todavía no tiene (2025 y parte de 2026). En esas no se conoce la categoría ni la comisión: el
  nulo no les cobra comisión, lo que lo hace más generoso con la suerte (conservador).
- **PnL de la Data API.** Se usa tal cual. Las posiciones fusionadas, divididas o convertidas
  (negRisk) pueden mostrar PnL raros.
- **Participantes de mercados grandes.** De cada mercado sorteado se leen todas las posiciones
  (hasta 20 000 por estado) pero solo 5 páginas de trades. En mercados enormes, quien operó sin
  dejar posición puede no entrar al pozo aunque el peso suponga que sí: su peso queda algo bajo.
- **Escaneo parcial.** El escaneo lee los eventos abiertos con liquidez ≥ 1000 USD hasta un tope
  de páginas. La corrida medida leyó 6000 de 9242 eventos (3076 de 3364 grupos, ~91 %); el tope
  por defecto subió a 120 páginas.
- **Una cuenta no es una persona.** Una persona puede tener varias wallets y un bot puede ser
  muchas.
- **Pasado no es futuro.** En esta muestra, haber ganado mucho hasta jun-2026 no predijo ganar
  después (el decil superior rindió peor que el resto, sin diferencia significativa).
- **Sin premios en el PnL.** El PnL de la Data API no incluye premios de liquidez ni de
  tenencia: a los makers puede faltarles una parte de su ganancia.
- **Muestra parcial del pozo.** 3454 de 43 218 wallets: el orden de sorteo es aleatorio, así
  que la muestra es válida, pero los intervalos se achican si la recolección sigue
  (`pmidas explore sample recolectar --wallets 6000`).
