# Oráculos: ganar por saber más, no por llegar antes

En Polymarket el precio es la opinión de la multitud con dinero encima. No le podemos ganar en
velocidad: el market making y las estrategias de reacción rápida las ganan quienes tienen
servidores al lado del motor y bots optimizados. Lo que sí está a nuestro alcance es **saber algo
que el precio todavía no refleja**. Un oráculo es eso: un modelo que lee datos de afuera y dice
qué tan probable es cada resultado. Por ejemplo, corridas de modelos meteorológicos, volatilidad de
opciones, cuotas de casas de apuestas profesionales, calendarios institucionales, estadísticas
oficiales o noticias. También puede ser el juicio informado de una persona.

Un oráculo gana plata solo si pasa cuatro pruebas, en este orden:

1. **Sabe más que el precio.** Sobre las mismas decisiones, su puntaje de Brier es mejor que el del
   precio del mercado en ese momento.
2. **Le gana después de costos.** Comprar donde discrepa, pagando el spread y la comisión, deja
   ganancia.
3. **Aguanta datos que no vio.** El umbral y el peso se eligen con el período de descubrimiento
   (antes del 1-jul-2026). El veredicto sale de lo que pasó después.
4. **Aguanta hacia adelante.** Sus pronósticos en vivo quedan escritos en el diario *antes* de
   saber el resultado, y también ganan ahí. Esta es la única prueba que no admite trampas
   involuntarias.

## 1. Lo que verificamos con datos (12-dic-2026)

### Tu ejemplo: Rodrigo Paz

Polymarket tuvo cuatro mercados «Rodrigo Paz out as President of Bolivia by…», y los cuatro se
resolvieron en NO.

| Mercado (fecha límite) | Abrió | SÍ al abrir | Recorrido del SÍ | Volumen total |
|---|---|---:|---|---:|
| 31-may-2026 | 20-may | 10,5¢ | → 0 | 28 001 USD |
| 30-jun-2026 | 20-may | 23,5¢ | 17¢ (3-jun) → 2¢ (17-jun) → 0 | 23 511 USD |
| 31-jul-2026 | 27-jun | 39,5¢ | 1,5¢ (11-jul) → 0 | 5 307 USD |
| 31-oct-2026 | 30-jul | 39,5¢ | 19¢ (13-ago), 39¢ (10-sep), 32¢ (8-oct), 5¢ (22-oct) → 0 | **1 084 USD** |

Tu lectura fue correcta. En el de octubre, comprar el NO cuando el SÍ estaba entre 30 y 40¢ habría
dado entre +43 % y +65 % en menos de tres meses. Hay dos matices:

- **La capacidad era mínima.** El mercado de octubre movió 1 084 USD en toda su vida, así que no
  admitía más que unos cientos de dólares sin mover el precio. Los mercados chicos son los más mal
  calibrados y también los que menos plata aceptan.
- **«Era obvio» se dice después.** Cada mercado nuevo de Paz nació con el SÍ alto, en plena crisis,
  y después decayó. La pregunta útil es si eso pasa en general o solo lo recordamos cuando salió
  bien.

### Todos los mercados de «X fuera antes de tal fecha»

Revisé 286 mercados resueltos de política y geopolítica, sobre 103 personas o lugares, de
noviembre de 2025 a diciembre de 2026. El 23 % terminó en SÍ. Varios eran salidas programadas,
como el fin del mandato de Powell en la Fed, el de Petro en Colombia o las elecciones en Marruecos.

Un día después de abrir el mercado, esto fue lo que pasó según el precio del SÍ:

| Precio del SÍ | Mercados | Personas | Precio medio | Terminó en SÍ |
|---|---:|---:|---:|---:|
| 5–10¢ | 27 | 24 | 7 % | 15 % |
| 10–20¢ | 42 | 34 | 14 % | 7 % |
| 20–30¢ | 29 | 23 | 24 % | 7 % |
| 30–50¢ | 51 | 34 | 41 % | 31 % |
| 50–80¢ | 36 | 21 | 59 % | 61 % |

La regla «comprar el NO un día después de que abre el mercado, si el SÍ está entre 10 y 50¢» rinde
lo siguiente. Los intervalos son de 95 % y agrupan por persona.

- Todo el período, con 1¢ de medio spread: **+13,7 % por dólar** [+1,4 %, +25,6 %], 122 mercados
  sobre 65 personas.
- Con 3¢ de medio spread, más realista en mercados chicos: +10,5 % [−1,3 %, +22,1 %].
- Antes de julio pierde, −2,3 % [−24,6 %, +21,1 %]. Después de julio gana, +14,7 % [−7,1 %, +33,3 %].

**Veredicto: dudosa.** Hay una pista de que el SÍ nace caro en los mercados de crisis, pero la
muestra es chica, los intervalos tocan el cero y la regla perdió en la primera mitad. Apostar
contra el drama por regla, sin saber más, no está probado. La ventaja real está en distinguir
cuándo la crisis es de verdad. Eso pide la «vista de adentro»: noticias, reglas institucionales
(qué exige la constitución para destituir a alguien) y calendarios. Por eso existe el oráculo
humano con su vista de afuera (sección 3).

Lo reproduce `pmidas oracle juicio <mercado> <prob> --no-registrar`, que muestra la tasa base de la
clase.

**La otra cara: lo que el calendario vuelve seguro.** El mandato de Gustavo Petro terminaba el
7-ago-2026 por la constitución de Colombia. El mercado «Gustavo Petro out as leader of Colombia by
August 7?» cotizaba el SÍ a 40¢ catorce días antes y a 70¢ siete días antes. Terminó en SÍ. Pero
movió 1 302 USD en toda su vida: es el mismo problema de capacidad que el caso Paz. Un oráculo de
calendario institucional (fin de mandatos, fechas de asunción, plazos legales) sería barato de
construir, pero hay pocos mercados así.

### Dónde hay datos para construir oráculos

Mercados resueltos, binarios, con al menos 5 000 USD de volumen, de noviembre de 2025 a
diciembre de 2026. El conteo se hizo con patrones de palabras, así que es aproximado.

| Clase | Mercados | Por mes | Fuente de datos externa (gratis, pública, accesible desde tu red) |
|---|---:|---:|---|
| Temperatura diaria por ciudad | 51 452 | ~4 000 | Open-Meteo (corridas pasadas de modelos), NOAA, Iowa Mesonet |
| Fútbol (ganador o empate) | 38 531 | ~3 000 | football-data.co.uk (cuotas de Pinnacle antes del partido y al cierre) |
| Cripto: precio sobre o bajo un umbral | 16 098 | ~640 | Binance (velas), Deribit (volatilidad implícita DVOL) |
| Elecciones | 6 356 | ~180 | Encuestas en Wikipedia (con historial de revisiones = punto en el tiempo) |
| Cultura y premios | 3 288 | ~170 | Taquilla, premios previos (gremios) |
| Menciones («¿dirá X?») | 2 313 | ~190 | Transcripciones |
| Empresas | 2 249 | ~90 | Resultados trimestrales, FRED |
| Guerra / alto el fuego | 1 042 | ~40 | GDELT (noticias) |
| Fed y tasas | 597 | ~17 | Kalshi (otra multitud), FRED |
| Datos económicos (IPC, empleo, PIB) | 574 | ~48 | FRED/ALFRED (con versiones), nowcast de la Fed de Cleveland |
| Líder o cargo fuera | 331 | ~17 | Wikipedia, GDELT, calendarios electorales |

Los «Up or Down» de cripto (188 606 mercados) quedan fuera: se deciden en minutos y son un
juego de velocidad.

Las tres clases con más mercados y con datos históricos punto en el tiempo son clima, fútbol y
cripto. Esos tres oráculos se empezaron a medir primero y quedaron en pausa el 12-dic, cuando el
foco pasó a deportes y política de EE. UU.

### Deportes y política de EE. UU. (el foco desde el 12-dic)

Mercados binarios resueltos desde noviembre de 2025, sin filtro de volumen:

| Grupo | Mercados | Volumen | Dónde está el volumen |
|---|---:|---:|---|
| Deportes de EE. UU. | 120 070 | 13 600 M USD | Ganador del partido: NBA 3 661 M (1 535 partidos, mediana de 1,9 M por partido), MLB 1 432 M, NFL 1 138 M (mediana de 2,0 M), NHL 957 M, fútbol universitario 507 M, básquet universitario 361 M. Spreads y totales son muchos mercados, pero con medianas de 3 000 a 17 000 USD. |
| Política de EE. UU. | 19 992 | 6 000 M USD | Fed y tasas 3 219 M (753 mercados), conteos de posts 910 M (2 267, mediana de 194 000), elecciones 901 M (8 996, mediana de 5 500), Congreso y gobierno 280 M, acciones de Trump 121 M, menciones 77 M. |

Para comparar: en el mismo almacén, el fútbol (con el Mundial) movió 21 000 M USD y cripto 18 000 M.

Dos datos cambian el plan:

1. **La comisión en deportes.** Hasta febrero de 2026 no había. Después fue de 1,75 %, de 3 %
   (de abril a julio) y de 5 % desde julio (3 % en la NFL y en los torneos universitarios desde
   octubre). Se cobra tasa × p × (1 − p) por acción: a 50¢, el 5 % cuesta 1,25¢ por acción, que es
   el 2,5 % de lo apostado. Comprar al precio de venta exige una ventaja mayor que eso. Las órdenes
   límite (maker) no pagan comisión.
2. **Los precios solos no alcanzan.** Probé 284 combinaciones: liga × tipo × tramo de precio a 24,
   6 y 2 horas del partido, y tipo de mercado político × tramo a 30, 7 y 1 días del final. El
   descubrimiento fue antes de julio, con Benjamini-Hochberg. Solo 2 pasan ese filtro, las dos del
   básquet universitario 24 horas antes, y las dos pierden en la confirmación. Comprar al favorito
   cuando el otro equipo cotiza entre 30 y 40¢ dio +10 % antes de julio y −17 % [−31, −4] después.
   El ganador del partido está calibrado dentro de 2 a 4 puntos en la NBA, la NFL, la MLB y la NHL.
   La lente `pmidas explore lens eeuu` repite esta medición.

Por eso los oráculos de EE. UU. se comparan con datos de afuera medidos en el mismo momento:

- **Kalshi**: otra multitud, con precio por hora que incluye compra y venta. Cubre deportes y política.
- **Cuotas de DraftKings** vía ESPN: apertura y cierre de cada partido.
- **Calificaciones electorales** de Cook, Sabato e Inside Elections, leídas en la revisión de
  Wikipedia de cada fecha.
- **XTracker**: el conteo de posts con el que se resuelven los mercados de conteo, con la hora en
  que se registró cada post.

Resultado al 12-dic: ninguno le gana al precio de Polymarket. Kalshi da el mismo precio en
deportes y en política. La apertura de DraftKings, las calificaciones electorales y el modelo de
conteo de posts pierden. Los números están en la sección 4.

## 2. La estrategia

```
datos de afuera ──► oráculo ──► probabilidad p ──► diario (con el precio de ese momento)
                                                     │
              pmidas run: hoja oracle_edge ◄──────────┘  (solo oráculos de confianza)
                 justo = precio + peso × (p − precio)
                 comprar si justo − costo ≥ ventaja mínima
              tronco Kelly (¼) ──► topes SAFETY_* ──► planner ──► órdenes
```

- **No creerle ciegamente al oráculo.** El precio justo mezcla oráculo y mercado con un **peso**
  que mide el backtest (`pmidas oracle backtest`). Peso 0 significa que el oráculo no agrega nada;
  peso 1, que el precio no agrega nada. El precio de la multitud también sabe cosas, y mezclar
  rinde más que reemplazar.
- **Ventaja mínima después de costos.** Se compra el lado barato solo si el precio justo supera el
  costo total (ask, más comisión) en al menos `min_edge`.
- **Tamaño con Kelly fraccionado.** El tronco usa ¼ de Kelly y la confianza de la hoja. Los topes
  por mercado, por evento y total (`SAFETY_*`) cortan todo lo demás.
- **Muchos eventos chicos e independientes.** La ventaja de un oráculo es estadística. Cien
  apuestas de 5 USD en cien ciudades y partidos distintos aguantan errores; una apuesta grande no.
  Además, los mercados mal calibrados suelen ser chicos (Paz: 1 084 USD).
- **Discrepancias enormes = probable error.** Si oráculo y mercado difieren en más de 35 puntos,
  lo más probable es que el oráculo haya leído mal la pregunta o los datos. La hoja no opera.
- **Nada en las últimas 2 horas.** Ahí manda la velocidad.

### La escalera de validación (nada se saltea)

| Paso | Comando | Qué tiene que mostrar para subir |
|---|---|---|
| 1. Backtest punto en el tiempo | `pmidas oracle backtest NOMBRE` | Veredicto «prometedora» y peso con intervalo sobre 0 |
| 2. Diario en vivo (sin plata) | `pmidas oracle pronosticar` (programado), `resolver`, `puntaje` | ≥ 30 eventos resueltos; Brier mejor que el mercado y retorno positivo después de costos |
| 3. Papel | `pmidas run --paper` con `oracle_edge` encendida y el oráculo en `oracles` | Varias semanas sin sorpresas de ejecución |
| 4. Real, chico | `pmidas run --live` (`PMIDAS_LIVE=1`) | Decisión tuya, con topes bajos |

La hoja `oracle_edge` tiene `VALIDATED = False`. El sistema la rechaza en modo real hasta que
cambies eso en su código, después del paso 3.

**Programar el paso 2** (lo registras tú; la tarea no opera, solo escribe en el diario):

- Windows: `powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\register-oracles-task.ps1`
  (cada 6 horas; `-EveryHours 3` para otro intervalo, `-Unregister` para quitarla).
- Linux: `deploy/systemd/pmidas-oraculos.service` y `.timer` (las instrucciones están en el archivo).
- A mano: `deploy\oracles.ps1` o `deploy/oracles.sh`. El registro queda en `logs/oraculos-AAAAMMDD.log`.

**Límite conocido del paso 1.** `pmidas oracle backtest` compra al ask modelado (precio más medio
spread más comisión) y mantiene hasta la resolución. No pasa por el tronco, el planificador ni las
guardas. El motor de `pmidas explore backtest` sí pasa por todo eso, pero todavía no recibe
pronósticos, y los mercados diarios (clima, umbrales de cripto) no están en su universo de precios.
Si un oráculo sale «prometedora», conectarlo al motor va antes del papel.

## 3. Tu juicio como oráculo

```
pmidas oracle juicio <enlace, slug o condition id> <tu probabilidad del SÍ> --nota "por qué"
```

1. Muestra el mercado y su precio actual.
2. Muestra la **vista de afuera**: cómo terminaron los mercados parecidos ya resueltos, a la misma
   distancia del final y al mismo precio. Por ejemplo, para «Xi Jinping out before 2027?», a 20
   días del final: de 169 mercados de la clase, terminó en SÍ el 9 %; de los que cotizaban
   0–5¢, el 1 %.
3. Muestra cuánto valdría comprar cada lado si tu número fuera el correcto.
4. Lo escribe en el diario con el precio de ese momento.

Cuando los mercados terminan, `pmidas oracle resolver` y `pmidas oracle puntaje --modo humano`
miden tus juicios igual que a cualquier oráculo. Si después de 30 o más eventos tu Brier le gana
al mercado y el retorno después de costos es positivo, puedes agregar `"humano"` a `oracles` en
`config/pmidas.toml`. La hoja usará tus juicios vigentes con el peso que elijas. Con menos eventos,
el puntaje es anecdótico y el comando lo dice.

## 4. Oráculos construidos

Resultados del backtest punto en el tiempo, con corte el 1-jul-2026, 1¢ de medio spread y la
comisión de cada mercado. Cada oráculo tiene su documento en `docs/oraculos/`.

| Oráculo | Mercados | Datos | Veredicto | Documento |
|---|---|---|---|---|
| `deportes.kalshi` | Ganador del partido: NBA, NFL, MLB, NHL, WNBA y universitarios | Libro de Kalshi, leído a la hora a la que corresponde el precio de Polymarket | **No sirve para operar.** En las ligas profesionales y el fútbol universitario es el mismo precio: el Brier coincide hasta la cuarta cifra. Solo el básquet universitario 2025-26 favorece a Kalshi (0,1589 contra 0,1685), probablemente porque el precio guardado de esos mercados flacos no se podía operar. Desde julio, 0,1794 contra 0,1796. En la confirmación, +15,9 % [−3,9; +34,1] en 54 operaciones con 1¢ de medio spread: dudosa, y hoy el spread real del básquet universitario es de 5¢ | [deportes_eeuu.md](oraculos/deportes_eeuu.md) |
| `deportes.cuotas` | Ganador del partido: NBA, NFL, MLB, NHL, WNBA y universitarios | DraftKings vía ESPN (apertura; el cierre, solo como diagnóstico) | **No sirve.** La apertura pierde contra el precio: Brier 0,2059 contra 0,2034 en 12 074 decisiones de 5 067 partidos, y pierde en la confirmación con cualquier supuesto de hora (entre −0,0014 y −0,0027 por decisión). Con un precio de Polymarket de 3 h o menos, el cierre de DraftKings, Polymarket y Kalshi empatan | [deportes_eeuu.md](oraculos/deportes_eeuu.md) |
| `politica.kalshi` | Fed, control del Congreso, Senado, gobernaciones, Cámara y candidatos de 2025, con reglas iguales en Kalshi | Precio de Kalshi a esa hora | **No sirve como oráculo.** Es el mismo precio: Brier 0,0443 contra 0,0441 de Polymarket en 2 638 decisiones y 490 eventos. Las brechas de más de 3 puntos (2,6 %) las ganó más veces Polymarket (48 contra 21). Solo serviría para arbitraje entre las dos plataformas. Kalshi se leyó en t, con información más nueva que el precio de Polymarket, y aun así no ganó: leerlo a la hora del precio solo puede empeorarlo | [politica_eeuu.md](oraculos/politica_eeuu.md) |
| `politica.calificaciones` | Carreras de las elecciones de medio término de 2026 | Cook, Sabato e Inside Elections (Wikipedia, por revisión), mapa ajustado con 2018–2024 | **No sirve.** Pierde contra el precio: Brier 0,147 contra 0,091 en 217 carreras. Las calificaciones no vieron la ola demócrata y el mercado sí. Es un solo ciclo | [politica_eeuu.md](oraculos/politica_eeuu.md) |
| `posts.conteo` | Rangos de conteo de posts: Elon Musk en X, Trump en Truth Social y otras 7 cuentas | XTracker, la fuente con la que se resuelven, contando por hora de registro; binomial negativa para lo que falta | **No sirve.** Pierde contra el precio: Brier 0,0635 contra 0,0605 en 20 071 decisiones de 732 ventanas. Con Musk casi empata (0,0470 contra 0,0466); con Trump y las otras cuentas pierde. Ninguna regla pasa la confirmación: como tomador con 1¢, −7,3 % [−24,8; +12,7] en 335 operaciones. Al modelo le sobra dispersión | [posts.md](oraculos/posts.md) |
| `clima.temperatura` | Temperatura máxima diaria por ciudad | Open-Meteo (corridas previas), NOAA/IEM | En pausa, sin terminar | — |
| `cripto.umbral` | Precio de BTC/ETH/SOL/XRP sobre o bajo un umbral, toques | Binance, Deribit DVOL | En pausa. Provisional: no le gana al mercado. Si se retoma, leer el precio de Binance en `price_ts` | — |
| `futbol.cuotas` | Ganador o empate de partidos | football-data.co.uk (Pinnacle) | En pausa, sin terminar | — |
| `humano` | Cualquiera | Tu juicio, con la vista de afuera | Se mide en el diario | sección 3 |

## 5. Cómo agregar un oráculo

1. `pmidas/oracles/<nombre>.py` con un objeto `ORACLE` que cumpla `oracles/base.py::Oracle`
   (`name`, `version`, `description`, `applies`, `forecast`, `backtest_frame`). Descargas y caché
   van en `<nombre>_data.py`. `pmidas oracle lista` lo encuentra solo.
2. Los precios de Polymarket se toman de `oracles/prices.py`. `PriceCache` baja historias de
   mercados recurrentes que el explorador no junta. `FetchedHistory` aplica **la misma** regla de
   disponibilidad que el explorador (`history.prices_at`). `prices_at` devuelve también
   `price_ts`, la hora a la que corresponde el precio: los datos de afuera se leen a esa hora,
   nunca en t.
3. `backtest_frame` devuelve el marco `FRAME_COLUMNS`. `check_frame` rechaza pronósticos
   posteriores a la decisión, decisiones con el mercado cerrado y filas sin evento.
4. Pruebas sin red (`tests/test_oracle_<nombre>.py`) y un documento en `docs/oraculos/`.

### Trampas de punto en el tiempo que ya vimos

- **Pronósticos «históricos» cosidos.** El Historical Forecast API de Open-Meteo pega las primeras
  horas de cada corrida, y eso es casi una observación. Hay que usar el Previous Runs API.
- **Datos revisados.** Las series de FRED se revisan. Para saber qué se sabía en una fecha hay que
  usar ALFRED (versiones).
- **Modelos de lenguaje.** Un LLM conoce los resultados anteriores a su fecha de corte. Un oráculo
  con LLM se mide **solo hacia adelante**, en el diario.
- **Supervivencia y selección.** Solo existen los mercados que alguien creó: los de crisis nacen en
  plena crisis. El volumen final se conoce al final, así que nunca sirve para elegir.
- **Elegir por el volumen final, en la práctica.** Mi primera prueba de spreads y totales de EE. UU.
  mostraba que el favorito ganaba 20 puntos menos de lo que cotizaba. Era falso. Las líneas
  alternativas que entran en juego durante el partido, por una paliza o un final cerrado, juntan
  volumen en ese momento. Filtrar por volumen final elegía justo las que el lado barato terminó
  ganando. Sin ese filtro, y tomando la línea principal según el precio de ese momento, el efecto
  desaparece. El análisis de «X fuera antes de…» también filtró por volumen final (≥ 5 000 USD).
  Ese filtro deja más mercados donde pasó algo, así que, si sesga, juega en contra del NO.
- **Dato fresco contra precio viejo.** El precio guardado de un punto es el del **inicio** de su
  bucket, aunque se conozca al final (`docs/DATOS.md` §7). Antes de julio los buckets eran de 12 h,
  así que el precio que se usa en t suele tener muchas horas. Si el dato de afuera se lee en t,
  sabe cosas que ese precio no sabe, y eso fabrica ventaja. Kalshi en deportes daba +21,7 %
  [+2,6; +39,7] en la confirmación, y el conteo de posts +21 % [+5; +39]. Leídos a la hora del
  precio (`price_ts`), los dos se quedan en nada.
- **Ventanas abiertas en la copia.** De una ventana que seguía abierta cuando se copió el almacén,
  solo estaban los rangos ya resueltos, los que el conteo ya había pasado. Usarlas elegía filas por
  su resultado. Ahora se excluyen.
- **Mismo evento, muchas filas.** Los rangos de una misma ciudad y fecha, o el ganador y el empate
  de un mismo partido, cuentan como un solo evento.

## 6. Próximos oráculos posibles

| Oráculo | Datos | Cómo se valida |
|---|---|---|
| Datos económicos (IPC, empleo) | ALFRED (versiones) y nowcast de la Fed de Cleveland | Backtest con versiones |
| Elecciones | Encuestas de Wikipedia leídas en la revisión de cada fecha | Backtest con el historial de revisiones |
| Noticias y política | GDELT más un LLM (requiere clave de API y presupuesto: decisión tuya) | Solo diario hacia adelante |
| Calendario institucional | Fin de mandatos, asunciones y plazos legales (Wikipedia) | Backtest sobre los mercados «X fuera antes de…» |
