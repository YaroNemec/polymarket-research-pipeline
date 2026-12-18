# Midas para Polymarket

Tres piezas en un mismo proyecto. Todas corren igual en Windows y en Linux.

1. **El sistema de trading** (`pmidas run`). Tiene la arquitectura de Midas de Binance llevada a
   Polymarket: cada estrategia (hoja) propone; el tronco reparte el dinero; el planificador arma
   las órdenes; las guardas las revisan; y solo entonces se envían. Por defecto **no opera**.
2. **El explorador** (`pmidas explore`). Baja datos públicos de Polymarket y mide con historia
   real, sin mirar el futuro, tres cosas: qué formas de ganar lento pero seguro existen, cuántas
   cuentas ganan de verdad y si una estrategia habría ganado.
3. **Los oráculos** (`pmidas oracle`). Modelos que leen datos de afuera (pronósticos del tiempo,
   volatilidad de opciones, cuotas de casas de apuestas, tu propio juicio) y dicen qué tan probable
   es cada resultado. Se miden contra el precio del mercado, después de costos, en backtests punto
   en el tiempo y en un diario hacia adelante, antes de poder operar.

## Instalar

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\install.ps1
```

```bash
bash deploy/install.sh
```

Instala `uv`, Python 3.13 y el entorno `.venv`, y corre las pruebas. No opera ni toca `.env`.

`pmidas` significa `.venv\Scripts\python.exe -m pmidas` en Windows y `.venv/bin/python -m pmidas`
en Linux.

## El sistema de trading

| Comando | Qué hace | Toca dinero |
|---|---|---|
| `pmidas run` | Lee el mercado e imprime el plan exacto. No envía nada. | No |
| `pmidas run --paper` | Opera una cuenta de papel con llenados simulados contra los libros reales. | No |
| `pmidas run --live` | Envía órdenes reales. Exige `PMIDAS_LIVE=1` y los topes `SAFETY_*` en `.env`. | **Sí** |

Modos, topes, interruptores KILL/HALT, tareas programadas y diario: [docs/OPERAR.md](docs/OPERAR.md).
Cómo agregar una estrategia: [docs/ARQUITECTURA.md](docs/ARQUITECTURA.md).

## El explorador

| Comando | Qué hace |
|---|---|
| `pmidas explore collect all` | Baja mercados, precios, rankings y wallets a `data/explorer.duckdb`. Se puede cortar y reanudar; la primera vez tarda horas. |
| `pmidas explore status` | Muestra qué hay en el almacén y cómo va la recolección. |
| `pmidas explore lens [nombre]` | Corre una lente: `calibracion`, `casi_seguros`, `consistencia`, `eeuu`, `ganadores`, `estructurales` o `recompensas`. |
| `pmidas explore report` | Junta las fichas de todas las lentes y backtests en `reports/AAAA-MM-DD_explorador.md`. |
| `pmidas explore backtest <hoja>` | Reproduce una hoja sobre la historia con el mismo código que corre en real. |
| `pmidas explore sample` | Toma una muestra al azar de wallets para medir cuántas ganan de forma consistente. |
| `pmidas explore scan` | Busca en vivo sets negRisk y escaleras mal cotizadas, solo leyendo. |

Cada comando tiene su `--help`. Mientras corre una recolección, las lentes y el backtest leen una
copia (`data/explorer_snapshot.duckdb`) que se renueva cada 30 minutos; el almacén no se toca.

Nada del explorador firma ni opera. Las fichas son mediciones; qué hacer con ellas lo decides tú.

## Los oráculos

| Comando | Qué hace |
|---|---|
| `pmidas oracle lista` | Muestra los oráculos y cuántos pronósticos tiene cada uno en el diario. |
| `pmidas oracle backtest <nombre>` | Lo mide punto en el tiempo contra el precio del mercado: Brier, peso de confianza y ganancia después de costos. |
| `pmidas oracle pronosticar` | Pronostica los mercados abiertos y escribe cada pronóstico en el diario con el precio de ese momento. |
| `pmidas oracle juicio <mercado> <prob>` | Registra tu probabilidad, después de mostrarte cómo terminaron los mercados parecidos. |
| `pmidas oracle resolver` / `puntaje` | Trae los resultados y mide el diario contra el mercado. |

La hoja `oracle_edge` opera con los oráculos que pongas en `config/pmidas.toml`. Viene apagada y
sin ninguno: ver [docs/ORACULOS.md](docs/ORACULOS.md).

## Lo que encontró hasta ahora

Datos parciales del 12-dic-2026: 68 000 de los 237 000 mercados con historia de precios. La recolección
sigue. Hay que repetir `pmidas explore report` cuando termine.

- **Comprar lo casi seguro** (90–99¢ poco antes del final) pierde en las 16 variantes medidas.
  Los favoritos ganan menos de lo que cuestan: a 90–93¢ ganan el 87 % de las veces. El
  backtest de la hoja de demostración también pierde. Comprando al ask pierde de 4 a 6
  centavos por dólar según el período, y con órdenes en reposo pierde más, porque se llenan justo cuando el
  favorito cae.
- **Calibración:** se probaron 306 celdas (horizonte, tramo de precio y categoría). Tres pasan
  el filtro de pruebas múltiples con los datos anteriores a julio, pero ninguna se confirma
  después. La mejor después de julio (deportes, comprar el SÍ a 5–10¢ a 7 días del final) da
  +25 % por dólar, pero su intervalo va de −35 % a +91 %. La pista de fondo es que el lado
  barato (5–20¢) gana algo más de lo que cuesta, sobre todo a un día del final.
- **Cuentas ganadoras.** Sobre una muestra al azar de 3 454 cuentas activas en mercados que
  cerraron entre julio y noviembre de 2026 (unas 530 000 en total):
  - Contar a los que ganan casi todos los meses no prueba nada: la suerte sola fabrica unas
    4 400 cuentas así, y se observan unas 5 800.
  - La prueba cuenta por cuenta sí encuentra habilidad. Unas 6 000 cuentas (entre 2 000 y
    12 600) ganan más de lo que explica el azar: «miles» se sostiene.
  - Copiar al 10 % que más ganó antes no sirve: después perdió 2,9 centavos por dólar.
  - Los que ganan con habilidad tienen una mediana de 2 400 a 8 600 USD en juego y rinden 10–18 %
    al año sobre eso. Los que operan con menos de 1 000 USD ganan centavos al mes.
  - Los ganadores compran sobre todo favoritos (precio medio 0,92), pero comprar favoritos como
    regla no gana: la ventaja está en elegir cuáles.
- **Sets negRisk y escaleras de umbrales mal cotizados:** existen y duran, pero son chicos.
  Rinden 0,2–0,6 % por set, 1–2 % al año hasta resolver, y dejan unos 5–7 USD por ronda en todo
  el mercado.
- **Deportes y política de EE. UU.** Es donde más volumen hay: 13 600 y 6 000 M USD desde
  noviembre de 2025. Ni el precio solo ni los datos de afuera le ganan al mercado:
  - El ganador del partido está calibrado dentro de 2 a 4 puntos. De 284 combinaciones, las 2 que
    pasaron el filtro se dieron vuelta después de julio.
  - Kalshi da el mismo precio. La apertura de DraftKings, las calificaciones electorales y el
    modelo de conteo de posts pierden.

  Detalle en [docs/ORACULOS.md](docs/ORACULOS.md).
- **Premios de Polymarket:** dos programas, sin medir todavía.
  - El premio por tenencia paga un 5 % anual documentado sobre el valor de las posiciones en
    mercados elegibles. No se verificó si un set completo (SÍ + NO, sin riesgo de precio) cuenta.
  - Los premios de liquidez parecen generosos en mercados con poca competencia, pero exigen
    cotizar como market maker. Sin llenados medidos, no se sabe cuánto se los come la selección
    adversa.

Detalle y método: [docs/ESTRATEGIAS.md](docs/ESTRATEGIAS.md), [docs/GANADORES.md](docs/GANADORES.md)
y [docs/BACKTEST.md](docs/BACKTEST.md).

## Documentos

| Documento | De qué trata |
|---|---|
| [ARQUITECTURA](docs/ARQUITECTURA.md) | Las piezas, cómo se corresponden con Midas de Binance y cómo agregar una estrategia. |
| [OPERAR](docs/OPERAR.md) | Instalar, configurar, correr y vigilar el sistema de trading. |
| [DATOS](docs/DATOS.md) | Qué baja el explorador, de dónde, a qué ritmo y qué trampas tienen los datos. |
| [ESTRATEGIAS](docs/ESTRATEGIAS.md) | Las lentes de calibración y casi seguros: método y resultados. |
| [GANADORES](docs/GANADORES.md) | La tesis de los ganadores consistentes: muestra, nulos y resultados. |
| [BACKTEST](docs/BACKTEST.md) | El motor de backtest, en qué difiere de real y qué dio. |
| [ORACULOS](docs/ORACULOS.md) | Oráculos con datos de afuera, tu juicio, cómo se validan y qué dieron (detalle por oráculo en `docs/oraculos/`). |
| [CONVENCIONES](docs/CONVENCIONES.md) | Cómo se escribe el código del proyecto. |

## Principios

- **Por defecto no opera.** Para operar en real hacen falta `PMIDAS_LIVE=1`, `--live` y topes
  `SAFETY_*` válidos en `.env`.
- **La misma estrategia corre igual en el backtest y en real** (contrato `stratia`).
- **Las decisiones son funciones puras:** estrategias, tamaño, plan y guardas. La red y el dinero
  viven en capas aparte.
- **Una estrategia nueva entra con `VALIDATED = False`.** El sistema no la deja operar en real
  hasta que tú la valides.
