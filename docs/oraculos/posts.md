# Oráculo `posts.conteo`

Probabilidad de los mercados de rango de conteo de publicaciones de Polymarket («Will Elon Musk
post 400-419 tweets from December 5 to December 12, 2026?», «Will Donald Trump post 120-139 Truth
Social posts ...?», los del mes y los de 48 h), a partir del conteo parcial que ya lleva el
rastreador que resuelve (XTracker) y de una binomial negativa para lo que falta de la ventana.
Código: `pmidas/oracles/posts*.py`. Pruebas: `tests/test_oracle_posts.py`. Solo lectura: baja datos
públicos sin claves (XTracker, Gamma, historias de precio del CLOB), no firma ni opera.

**Veredicto corto: descartada.** El oráculo no le gana al mercado; con Elon empata y con las demás
cuentas pierde. Ver §7.

## 1. Datos

| Fuente | Qué da | Dónde queda |
|---|---|---|
| XTracker `/api/users` | cuentas seguidas, fecha en que el rastreador empezó a seguirlas (`createdAt`), última sincronización | `data/oracles/posts/xtracker/users.json` |
| XTracker `/api/users/{h}/posts` | todas las publicaciones con `createdAt` (en X) e `importedAt` (cuándo las vio el rastreador) | `xtracker/posts_<cuenta>.json` |
| XTracker `/api/trackings` | solo las ventanas **activas** (9 hoy); no hay parámetro para las viejas | `xtracker/trackings.json` |
| Gamma `/events?slug=` | reglas de cada evento y **todas** sus patas | `data/oracles/posts/gamma/` (755 eventos) |
| Copia del explorador (solo lectura) | universo de mercados resueltos y sus historias | `universe.parquet`, `explorer_prices.parquet` |
| CLOB `prices-history` | historias de las patas que faltan en el explorador | `prices.duckdb` (reanudable) |

Las descargas van por el `Fetcher` de `politica_data` (caché en disco, ≤ 1 petición/s a XTracker,
User-Agent sin datos personales). `python -m pmidas.oracles.posts_run datos` baja o refresca lo de
XTracker y Gamma; `precios` baja las historias que faltan (se puede cortar y reanudar);
`reglas` hace la verificación del §2; `backtest` mide y escribe el informe.

Publicaciones en caché (12-dic-2026), desde que el rastreador sigue la cuenta + 7 días:

| Cuenta | Publicaciones | Por día | Retraso de importación p50 / p90 / p99 | > 1 h | > 1 día | Reposts |
|---|---:|---:|---|---:|---:|---:|
| elonmusk (X) | 15 399 | 40,4 | 2,6 min / 4,7 min / 10,6 h | 2,0 % | 0,46 % | 42 % |
| realDonaldTrump (Truth Social) | 6 922 | 21,9 | 3,0 min / 12 h / 5,5 días | 13,0 % | 8,5 % | — |
| WhiteHouse | 7 487 | 28,5 | 2,5 min / 4,8 min / 71 h | 5,1 % | 2,8 % | 30 % |
| tedcruz | 4 342 | 17,4 | 2,6 min / 4,7 min / 42 h | 4,1 % | 2,1 % | 32 % |
| ZelenskyyUa | 2 918 | 11,9 | 2,5 min / 4,8 min / 22 h | 2,8 % | 0,9 % | 0 % |
| NYCMayor | 1 284 | 5,2 | 2,4 min / 4,6 min / 19 h | 2,1 % | 0,7 % | 2 % |
| cz_binance | 924 | 3,8 | 2,4 min / 4,8 min / 29 h | 3,1 % | 1,3 % | 24 % |
| khamenei_ir | 162 | 0,7 | 2,7 min / 4,5 min / 5 min | 0 % | 0 % | 68 % |
| Cobratate | 541 | 2,7 | 2,8 min / 4,9 min / 69 h | 4,8 % | 4,4 % | 41 % |

El rastreador empezó a seguir a Elon el 18-nov-2025, a Trump el 21-ene-2026, a la Casa Blanca el
15-ene, a Cruz y Jamenei el 12-mar, a Zelenski, el alcalde de Nueva York y CZ el 16-mar y a Tate el
4-feb. Lo anterior a esas fechas fue cargado de golpe después (relleno): su `importedAt` no dice
cuándo se pudo ver. Por eso solo se miden ventanas que empiezan al menos 7 días después de que el
rastreador siguiera la cuenta. Las cuentas distintas de Elon y Trump dejaron de sincronizarse el
24-nov-2026 y sus mercados terminan ahí (Tate dejó de sincronizarse el 28-ago; sus mercados
acabaron en marzo).

**Caídas del rastreador.** Los retrasos no son parejos: hay meses con importaciones de horas o días
de atraso (Elon, ago–oct 2026: p99 de 15–38 h; Trump, mayo, julio y agosto de 2026: p90 de
65–83 h). Durante una caída no se importa nada de ninguna cuenta de la misma red (así se ve en los
datos). El modelo lo
detecta (§4) en lugar de suponer que la cuenta dejó de publicar.

## 2. Cómo se resuelven, y verificación

Las reglas de los 755 eventos bajados de Gamma dicen lo mismo: cuenta el «Post Counter» de
XTracker; cuentan publicaciones, citas y reposts, **no** las respuestas (salvo que aparezcan en la
línea de tiempo principal); una publicación borrada cuenta si el rastreador alcanzó a verla (unos
5 minutos); la ventana es de 12:00 ET a 12:00 ET (semana y 48 h) o de 00:00 ET a 00:00 ET (mes).
Y una cláusula que importa: si el rastreador no se actualiza bien, se puede resolver con la red
misma («Truth Social itself may be used as a secondary resolution source»; X para las otras
cuentas). Está en los 755 eventos.

`python -m pmidas.oracles.posts_run reglas` comprueba tres cosas:

1. **La ventana leída de la pregunta es la de las reglas**: 750 de 750 eventos con ventana en el
   texto (tres redacciones: «between/from ... 12:00 PM ET and/to ...», la misma cruzando de año, y
   «during the month of ...»). Las ventanas activas de `/api/trackings` también coinciden (prueba
   `test_parse_question_windows_match_xtracker_trackings`).
2. **Los rangos cubren la recta sin huecos ni solapes**: con las patas de Gamma, 750 de 750 eventos
   y sus 10 645 patas. Con las patas de la copia del explorador solo 300 de 758 «cubrían»: la copia
   guarda solo patas con al menos ~1 000 USD de volumen, y en estos eventos eso deja fuera 2 709
   de 10 724 patas cerradas (volumen mediano 504 USD; solo 27 de ellas, el 1 %, ganaron). No es un
   problema de las reglas sino de la copia.
3. **El conteo de la API cae en el rango que pagó** (conteo por `createdAt` dentro de la ventana,
   con todo lo importado hasta hoy):

| Cuenta | Ventanas con ganador conocido | Coinciden |
|---|---:|---:|
| elonmusk | 249 | 249 |
| WhiteHouse | 69 | 69 |
| khamenei_ir | 68 | 68 |
| cz_binance | 63 | 63 |
| NYCMayor | 63 | 63 |
| tedcruz | 58 | 58 |
| Cobratate | 4 | 4 |
| ZelenskyyUa | 68 | 65 |
| realDonaldTrump | 80 | 62 |

Los 18 de Trump fallan siempre **por abajo**: la API cuenta menos de lo que pagó. Son diferencias
de 1 a 4 en muchas semanas normales (publicaciones borradas que el rastreador vio pero hoy no
devuelve, sospecho) y diferencias grandes en las caídas del rastreador, donde se resolvió con la
fuente secundaria (Truth Social): mayo de 2026 (la semana del 19 al 26 de
mayo da 0 publicaciones en la API; otras −100 y −132) y agosto de 2026 (−55, −59, −13, −12, −7).
Los 3 de Zelenski son de octubre de 2026 (−29, −39, −65). Hay además 29 ventanas sin ganador en la
copia (patas que faltan o aún abiertas) y 3 con dos ganadores (eventos superpuestos). Detalle por
ventana en `data/oracles/posts/reglas_ventanas.csv`.

## 3. Mercados emparejados

Del explorador salen 9 553 mercados de conteo candidatos (filtro por texto). El analizador
(`posts_data.parse_question`) lee 9 383, en 829 ventanas de 9 cuentas. No empareja 170
(`data/oracles/posts/sin_emparejar.csv`):

| Motivo | Mercados | Volumen |
|---|---:|---:|
| cuenta que XTracker no sigue (p. ej. Bill Ackman) | 80 | 1,9 M USD |
| mención de una palabra, no un conteo («Will Elon post "Tesla"...») | 38 | 0,11 M USD |
| otro formato («Elon Musk tweets 25+ times Thursday?») | 18 | 0,72 M USD |
| ventana diaria de 2025 («... tweets on September 6, 2025?») | 34 | 0,12 M USD |

Medibles (el rastreador seguía la cuenta ≥ 7 días antes de que empiece la ventana): 7 963 patas en
754 ventanas; sin las 5 ventanas que seguían abiertas al tomar la copia (54 patas), **7 909 patas
en 749 ventanas** (Elon 4 706 en 257; Trump 799 en 83). Quedan fuera 1 420 patas en 75 ventanas anteriores
al rastreador (62 de Elon antes del 25-nov-2025, que son las de más volumen: 404 M USD; 6 de Trump; 3 de Tate; la primera
semana de cuatro cuentas de marzo de 2026).

| Cuenta | Patas medibles | Ventanas | Volumen | Con comisión |
|---|---:|---:|---:|---:|
| elonmusk | 4 749 | 261 | 1 315 M USD | 68 % |
| realDonaldTrump | 810 | 84 | 15,6 M USD | 81 % |
| WhiteHouse | 476 | 69 | 4,7 M USD | 94 % |
| ZelenskyyUa | 415 | 68 | 1,3 M USD | 92 % |
| khamenei_ir | 446 | 69 | 1,2 M USD | 90 % |
| tedcruz | 378 | 67 | 1,2 M USD | 87 % |
| cz_binance | 319 | 65 | 1,4 M USD | 90 % |
| NYCMayor | 279 | 66 | 0,9 M USD | 90 % |
| Cobratate | 91 | 5 | 1,4 M USD | 0 % |

Comisión: los tipos `culture_fees`, `politics_fees` y `mentions_fees` cobran al tomador
0,01 × p × (1 − p) por acción (exponente 1); los mercados sin `fee_type` no cobran.

## 4. Modelo

Para una ventana [inicio, fin) de una cuenta y un instante t:

* **Conteo parcial** = publicaciones con `createdAt` en la ventana e `importedAt ≤ t`. Es lo que
  cualquiera veía en XTracker en t.
* **Frontera**: la última importación de *cualquier* cuenta de la misma red antes de t. Si el
  rastreador está caído, lo publicado después de la frontera aún no se ve, así que se trata como
  «por venir». `dark_h` = t − frontera.
* **Lo que falta**: R ~ binomial negativa con media μ = tasa × (fin − frontera) y varianza
  μ + α μ². La tasa es la de los últimos 14 días antes de la frontera, mezclada 75/25 con la de los
  últimos 2 días (rachas y silencios). α depende del horizonte: α(τ) = exp(c0 + c1·log(τ/24 h)).
* **Ajuste de α** (por cuenta, rodante): máxima verosimilitud en una grilla (c0: 34 valores entre
  0,001 y 2 en escala log; c1: 9 valores entre −1 y 1) sobre ventanas sintéticas de 2 y 7 días que
  empiezan cada mediodía ET y sobre los meses calendario, con decisiones en los mismos puntos que
  los mercados. Una ventana sintética entra al ajuste 48 h después de cerrar, y la log-verosimilitud de cada
  muestra tiene un piso de −20 (una ventana sobre una caída, con μ ≈ 0 y luego una carga en
  bloque, no puede decidir sola el α de toda la cuenta). Con menos de 40
  muestras se usa α = 0,05 fijo. c1 sale cerca de −0,5; para Elon α ≈ 0,1 a 3 días
  y ≈ 0,2 a 24 h; para Trump ≈ 0,7 a 3 días (mucho más ruidoso).
* **Probabilidad de la pata [a, b]** = P(a ≤ parcial + R ≤ b).

**Elección de la regla de tasa** (solo descubrimiento): log-verosimilitud fuera de muestra de las
ventanas sintéticas anteriores al 1-jul-2026, por muestra con piso en −20, sumada sobre las 9
cuentas. Se probaron k = 3, 7, 14 y 28 días, perfil plano, por hora del día y por hora de la
semana, y la mezcla con la tasa de 2 o 3 días (peso 0,25 o 0,5); gana la más simple a menos de
0,005 nats de la mejor. Resultado: **k = 14 días, plano, + 25 % de la tasa de 2 días**
(−3,618 nats por muestra; 14 días plano −3,646; 14 días por hora del día −3,643; 7 días plano
−3,700; 3 días plano −3,862; los perfiles horarios casi no ayudan). Nota honesta: la mezcla con la tasa
corta la agregué después de ver la primera confirmación con 14 días plano (perdía); la elección se hizo igual solo con datos del
descubrimiento, pero es un grado de libertad que usé.

**Puntos de decisión**: 25 %, 50 % y 75 % de la ventana transcurrida y 24 h antes del fin; en las
mensuales, también 7 y 3 días antes del fin. Nada a menos de 2 h del fin (juego de latencia). Solo
si el mercado está abierto en t (t antes de su cierre, algo que en t ya se ve); nunca se usa el
resultado para elegir filas, ni el cierre de una pata para decidir qué ventanas entran. Se
quitan las patas ya decididas en t (parcial > techo). cluster = la ventana (evento).

**Precio**: el último punto de la historia (`FetchedHistory` / `tradable_points`) en t o antes, y
`as_of` = la hora de ese punto (como en `cripto.umbral`): el conteo se toma en el instante del
precio, no en t, para no comparar un conteo nuevo contra un precio viejo. Filtro de calidad de
`cripto.quality_flags` (precio estable y patas coherentes, tipo «range»). Comprobé la regla
moviendo el conteo respecto del precio: la distancia media |oráculo − mercado| es mínima con
desfase 0 (0,0421; +1,5 h: 0,0425; −1,5 h: 0,0443; +12 h: 0,0557), o sea que el punto de precio sí
refleja el mercado de ese instante.

## 5. Supuestos

* El conteo de la API hoy es el que se veía en t si se filtra por `importedAt ≤ t`. Las
  publicaciones borradas después ya no están, así que el parcial en t puede quedar 1–4 por debajo
  del real (sobre todo Trump). El efecto es pequeño frente a los anchos de rango (10–40).
* La frontera por red es una aproximación de «el rastreador está vivo»: si una sola cuenta deja de
  importarse y las demás siguen, no se detecta.
* El precio del explorador / CLOB es el punto medio del libro; el costo del tomador se modela con
  medio spread de 1¢ o 2¢ más la comisión.

## 6. Cómo correrlo

```
uv run --frozen python -m pmidas.oracles.posts_run datos      # XTracker y Gamma (caché)
uv run --frozen python -m pmidas.oracles.posts_run precios    # historias que faltan (reanudable)
uv run --frozen python -m pmidas.oracles.posts_run reglas     # verificación del §2
uv run --frozen python -m pmidas.oracles.posts_run backtest   # elige la regla, mide, escribe el informe
uv run --frozen pmidas oracle backtest posts.conteo           # la medición común de todos los oráculos
```

El informe queda en `reports/oraculos/posts_resultados.md` y `.json`; el marco de filas en
`reports/oraculos/posts_frame.parquet`. La regla de tasa elegida se guarda en
`data/oracles/posts/modelo.json` y la usan el pronóstico en vivo y `backtest_frame`.

## 7. Resultados

Corrida del 12-dic-2026 con todas las historias bajadas (7 768 de 7 909 patas medibles tienen
historia). Corte 2026-07-01: descubrimiento = ventanas cerradas antes; confirmación = decisiones
desde esa fecha. `scoring.evaluate`, medio spread 1¢ y 2¢ más la comisión de cada mercado, IC del
95 % por bootstrap de eventos (cluster = ventana). Detalle en `reports/oraculos/posts_resultados.md`.

**Marco**: 24 597 decisiones; 22 673 con precio; se quitan 335 patas ya decididas, 833 con precio
inestable y 1 556 incoherentes: **20 071 filas en 732 ventanas**. En las filas del descubrimiento
el Brier es 0,0590 con la regla elegida, 0,0605 con la más simple (7 días plana) y 0,0570 el del
mercado: la regla más compleja mejora, pero no alcanza al mercado.

### 7.1 Calidad de la probabilidad (Brier, menor es mejor)

| Grupo | Filas | Ventanas | Oráculo / mercado | Ganancia del oráculo [IC] | Confirmación: oráculo / mercado | Ganancia en confirmación [IC] | Peso de confianza [IC] |
|---|---:|---:|---|---|---|---|---|
| Todas | 20 071 | 732 | 0,0635 / 0,0605 | −0,0030 [−0,0045; −0,0016] | 0,0668 / 0,0627 | −0,0041 [−0,0061; −0,0023] | 0,32 [0,13; 0,52] |
| Elon | 12 422 | 255 | 0,0470 / 0,0466 | −0,0004 [−0,0012; +0,0004] | 0,0472 / 0,0460 | −0,0011 [−0,0025; +0,0002] | 0,60 [0,28; 0,94] |
| Trump | 1 636 | 81 | 0,1012 / 0,0928 | −0,0084 [−0,0135; −0,0029] | 0,1030 / 0,0964 | −0,0066 [−0,0123; −0,0005] | 0,13 [−0,22; 0,48] |
| Otras 7 cuentas | 6 013 | 396 | 0,0873 / 0,0803 | −0,0070 [−0,0113; −0,0029] | 0,0887 / 0,0804 | −0,0083 [−0,0128; −0,0037] | 0,29 [0,03; 0,57] |

Por cuenta (todo el período, oráculo / mercado): Casa Blanca 0,118 / 0,086; Zelenski 0,124 /
0,115; Cruz 0,144 / 0,142; CZ 0,102 / 0,106; alcalde de Nueva York 0,042 / 0,043; Jamenei 0,034 /
0,036; Tate 0,043 / 0,020 (5 ventanas). Por tipo de ventana: semana 0,0645 / 0,0609; 48 h 0,0670 /
0,0653; mes 0,0327 / 0,0337 (11 ventanas, todas de Elon). Por momento: a 25 % de la ventana la
ganancia es −0,0008 [−0,0024; +0,0007]; a 50 %, −0,0026; a 75 %, −0,0031; a 24 h del fin,
−0,0078 [−0,0110; −0,0046]: cuanto más avanzada la ventana, peor le va frente al mercado. Con el
rastreador caído (> 2 h sin importar) 0,0632 / 0,0597, igual que sin caída.

**Mezcla**: el peso de confianza dice cuánto mover el precio hacia el oráculo. Medido en el
descubrimiento (0,32 conjunto; 0,60 Elon) y aplicado a la confirmación, la mezcla da 0,06250 contra
0,06268 del mercado: ganancia +0,0002 [−0,0004; +0,0007]. Elon −0,0003 [−0,0011; +0,0005]; Trump
+0,0006 [−0,0002; +0,0015]; otras +0,0004 [−0,0009; +0,0016]. Nada distinguible de cero.

### 7.2 Operando (ventaja por dólar, primera entrada por pata, peso del descubrimiento)

| Grupo y costo | Descubrimiento (umbral: resultado) | Umbral elegido | Confirmación [IC] | Operaciones | Veredicto |
|---|---|---|---|---:|---|
| Todas, tomador 1¢ | 2¢: +22,6 %; 5¢: +48,0 % [+7,2; +95,0]; 10¢: +104,5 % (49 op.) | 5¢ (pasa el filtro) | −7,3 % [−24,8; +12,7] | 335 | descartada |
| Todas, tomador 2¢ | 5¢: +46,2 % [+4,8; +91,8] | 5¢ (pasa) | −2,3 % [−24,4; +20,7] | 251 | descartada |
| Todas, maker (cota) | 5¢: +52,1 % [+8,3; +102,3] | 5¢ (pasa) | −0,9 % [−19,4; +17,8] | 455 | descartada |
| Elon, tomador 1¢ | 2¢: +10,0 % [−12,6; +36,5] | 2¢ (no pasa) | −15,6 % [−30,6; +2,9] | 393 | descartada |
| Elon, tomador 2¢ | 2¢: +4,2 % | 2¢ (no pasa) | −16,5 % [−34,6; +1,6] | 281 | descartada |
| Elon, maker (cota) | 2¢: +35,6 % [+3,3; +72,1] | 2¢ (no pasa Bonferroni) | −2,6 % [−22,5; +20,9] | 560 | descartada |
| Trump, tomador 1¢ | 2¢: 22 op., +5,3 % | — | sin operaciones suficientes | — | — |
| Trump, tomador 2¢ | 2¢: 8 op. | 2¢ | +138,8 % [−78,4; +394,6], 9 ventanas | 12 | dudosa (ruido) |
| Otras, tomador 1¢ | 5¢: +66,9 % [+13,1; +125,4] | 5¢ (pasa) | −1,2 % [−25,9; +27,1] | 221 | descartada |
| Otras, tomador 2¢ | 5¢: +48,2 % | 5¢ | +6,4 % [−21,5; +38,6] | 168 | dudosa |
| Otras, maker (cota) | 5¢: +87,3 % [+23,2; +161,8] | 5¢ (pasa) | −2,3 % [−23,8; +22,2] | 288 | descartada |

«dudosa» en el código común quiere decir solo que el punto de la confirmación salió positivo; con
IC que cruzan el cero por decenas de puntos y 12 o 168 operaciones no es una señal. El patrón que
se repite es el peor: **el descubrimiento promete +48 % a +87 % y la confirmación da ≈ 0 o
negativo**. La cota de maker (llenarse al precio de la historia, sin comisión ni selección adversa)
tampoco sobrevive.

**Diagnóstico que no es operable**: si se usa el conteo en t contra el último precio de la
historia (que en t tiene en mediana 5 h, y en el cuartil alto 17 h), el oráculo «gana»: +21,1 %
[+5,1; +39,0] en la confirmación, que el código común etiqueta «prometedora». Es el artefacto del
precio viejo: en esas horas el mercado real ya vio las publicaciones nuevas. Por eso la regla
honesta toma el conteo a la hora del precio (§4), y con ella la ventaja desaparece.

**Variante exploratoria** (elegida viendo la confirmación, no cuenta como prueba): quitar las
patas del lado alto (hombro y cola alta, techo abierto). Confirmación −4,9 % [−18,2; +11,3]:
tampoco.

### 7.3 Dónde difieren el oráculo y el mercado

|oráculo − mercado| supera 3 puntos en el 32,5 % de las filas (gana el lado del oráculo 2 953 veces
y el del mercado 3 569), 5 puntos en el 23,0 % (2 093 contra 2 521) y 10 puntos en el 12,3 %
(1 107 contra 1 360). Con brecha de más de 5 puntos, por posición de la pata respecto de lo que
espera el oráculo (igual en descubrimiento y confirmación):

| Posición | El oráculo da más | Acierta el lado del oráculo |
|---|---:|---:|
| centro (la más probable según el oráculo) | 32–36 % | 54 % |
| hombro alto (justo encima) | 61–68 % | 35–38 % |
| hombro bajo (justo debajo) | 57–58 % | 33–37 % |
| cola alta | 36–38 % | 62–64 % |
| cola baja | 25–54 % | 43–73 % |

Por papel: en la pata que contiene el conteo parcial acierta 44 % (260 de 597); en la modal del
mercado 41 % (503 de 1 227); en el techo abierto («N or more») 16 % (17 de 108). Lectura: el
oráculo reparte demasiado en los hombros, sobre todo hacia arriba; el mercado concentra más.

### 7.4 Capacidad

Elon: volumen mediano por pata 148 k USD y por ventana 2,26 M USD; las 393 operaciones de la
confirmación (tomador 1¢) caen en patas de 161 k USD de mediana (76,5 M USD en total). Trump:
10,7 k USD por pata y 88 k USD por ventana. Las otras 7 cuentas: 2,6 k USD por pata y 15 k USD por
ventana. Conjunto: 37,8 k USD por pata. La capacidad que imprime `scoring` para la ficha conjunta
es ≈ 350 USD por día.

### 7.5 Veredicto

**Descartada.** El oráculo no le gana al precio en ninguna cuenta: con Elon empata en el
descubrimiento y pierde un poco en la confirmación (−0,0011, IC hasta +0,0002); con Trump y las
otras cuentas pierde con claridad. Mezclado con el precio no agrega nada medible, y ninguna regla
de operación sobrevive a la confirmación, ni como tomador ni con la cota optimista de maker. El
mercado ya lee el contador de XTracker y modela lo que falta mejor que una binomial negativa con
la tasa reciente.

Dos cambios se hicieron después de ver una confirmación y se validaron solo con el
descubrimiento: la mezcla con la tasa de 2 días (§4) y el piso de −20 a la log-verosimilitud de
cada muestra al ajustar α (la Casa Blanca tenía ventanas con μ ≈ 0 y luego carga en bloque, que
llevaban α al borde de la grilla: α a 24 h pasó de 2,0 a 0,32 y la log-verosimilitud del
descubrimiento de −4,37 a −3,76 nats; las demás cuentas no cambian). Con ellos el conjunto pasa de
−0,0085 a −0,0041 en la confirmación: mejor, pero sigue perdiendo.

## 8. Problemas abiertos

* **Trump no cuadra con la API en 18 de 80 semanas** (§2): en las caídas largas del rastreador se
  resolvió con Truth Social. En esas semanas el conteo parcial de XTracker que usa el oráculo era
  peor de lo que parecía, y nada en la API lo dice en el momento.
* **El universo sale de la copia del explorador, que solo guarda patas con ≥ ~1 000 USD de
  volumen final**. Faltan 2 709 patas chicas (25 %), casi todas colas que perdieron, pero 27
  ganaron: en esas 27 ventanas la pata ganadora no está en el marco. El volumen final se sabe
  después, así que es una selección leve ligada al resultado; afecta igual al oráculo y al mercado,
  pero lo limpio sería armar el universo con las patas de Gamma (ya están en caché) y bajar sus
  historias (~2 700 más, ~50 min). Las historias del CLOB son puntos medios sin profundidad: no
  dicen cuánto se podía comprar.
* **Ventanas abiertas al tomar la copia**: de ellas la copia solo tiene las patas que se
  resolvieron antes (las que el conteo ya pasó), así que se excluyen las ventanas que terminan
  después de un día antes del cierre más nuevo de la copia (`posts_data.settled`).
* **El oráculo reparte demasiado en los hombros** (§7.3): cuando difiere del mercado por más de 5
  puntos en las patas vecinas a la más probable, casi siempre da más probabilidad que el mercado y
  acierta el lado solo 33–38 % de las veces, igual en el descubrimiento que en la confirmación. Con
  Elon solo el lado alto (acierta 25–30 %); con Trump y las cuentas chicas, ambos. Es dispersión de
  más: α ronda 1 a 24 h para Trump (la desviación de lo que falta es casi tan grande como lo que
  falta) y no baja si se quitan las ventanas con caídas del rastreador (1,59 → 1,26 a 24 h). Probé
  en el descubrimiento multiplicar μ por 0,85–1,05: lo mejor es 1,0, no es la media. El mercado
  parece usar algo que la tasa reciente no tiene (el ritmo del día, noticias, verlo en vivo). No
  lo corregí: sería otro ajuste hecho después de ver la confirmación.
* **Trump pierde más cerca del final** (a 24 h del fin y a 75 % de la ventana), justo cuando lo
  que falta es poco y el ritmo de las próximas horas pesa más que la tasa de 14 días.
* **La frontera por red** no ve una caída que afecte a una sola cuenta.
* **Ventanas diarias de 2025** («... on September 6, 2025?», 34 mercados) no se leen; son anteriores
  al rastreador de todas formas.

## 9. Uso en vivo

`ORACLE.forecast(market, as_of)` hace una sola llamada a XTracker por cuenta y corrida (los
últimos 45 días de publicaciones, en caché 15 minutos, más `/api/users` en caché 1 hora), usa la
última sincronización del rastreador como frontera, ajusta α con las ventanas sintéticas ya
cerradas de esa cuenta y devuelve Sí y No con validez de una hora. No pronostica a menos de 2 h
del fin, ni si la cuenta lleva más de 24 h sin importarse ni sincronizarse (hoy: todas salvo Elon
y Trump). Ejemplo del 12-dic-2026 a las 13:00 UTC: Elon, semana del 8 al 15 de diciembre, 168
contadas, faltan ~164 (α 0,106, quedan 76 h); la pata 400–419 sale 5 %.

## 10. Qué haría falta para operarlo

Con lo medido, nada que operar como tomador. Para que valga la pena volver a mirarlo haría falta,
en este orden:

1. **Una fuente que el mercado no lea ya.** El conteo parcial es el mismo número que Polymarket
   muestra en la página del mercado (el contador de XTracker): no es información privada. Lo único
   que el mercado podría estar leyendo mal es lo que falta por publicar, y ahí la binomial negativa
   con la tasa de 14 días no le gana. Lo más prometedor que veo es la cláusula de la fuente
   secundaria: en las caídas del rastreador (Trump: 13 % de las publicaciones llegan con más de
   1 h de atraso y 8,5 % con más de un día) el conteo real está en Truth Social o X. Un lector
   directo de la cuenta daría el conteo que el rastreador todavía no muestra. No lo comprobé:
   Truth Social está hecho sobre Mastodon pero suele estar detrás de protección contra robots, y X
   cobra por su API; habría que ver si hay una vía pública y permitida. Luego medir cuántas filas
   caen en caídas y si ahí el mercado se equivoca.
2. **Corregir la cola alta** antes que nada en el modelo (§8): el oráculo pone demasiada
   probabilidad en «la racha sigue». Probar en el descubrimiento una dispersión distinta para el
   lado alto o una tasa que regrese a la media de más largo plazo después de una racha, y
   confirmarlo en ventanas nuevas (las de diciembre de 2026 en adelante), no en las ya vistas.
3. **Medir llenados reales antes de creer la cota de maker**: supone llenarse al precio de la
   historia, sin comisión y sin selección adversa (a un maker lo llenan justo cuando el precio se
   va en su contra). Haría falta registrar en vivo, en papel, el libro (mejor compra y venta y
   profundidad) junto al pronóstico durante varias semanas con el diario de `pmidas oracle`.
4. **Capacidad**: aunque apareciera una ventaja, las patas donde el oráculo opera tienen un volumen
   mediano de 161 k USD en Elon, pero de 2,6 k USD en las otras cuentas (15 k USD por ventana).
   Fuera de Elon es un mercado chico.

Los parámetros (umbral, medio spread, tamaño) son decisiones tuyas; esto no es una recomendación
de inversión.
