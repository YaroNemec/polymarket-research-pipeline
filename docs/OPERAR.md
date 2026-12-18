# Operar Midas para Polymarket

Guía para instalar, configurar, correr y vigilar `pmidas`. Si algo de aquí choca con el código,
manda el código: avísame y corrijo la guía.

## Los tres modos

| Modo | Comando | Qué hace | Toca dinero |
|---|---|---|---|
| dry (por defecto) | `pmidas run` | Lee datos públicos, imprime el plan EXACTO sobre una cuenta virtual. No envía nada. | No |
| paper | `pmidas run --paper` | Igual, pero ejecuta contra una cuenta de papel (`state/paper.json`) con llenados simulados contra los libros reales. | No |
| live | `pmidas run --live` | Envía órdenes reales con tu cuenta. Exige `PMIDAS_LIVE=1` en el entorno del proceso **y** `--live`. | **Sí** |

Variantes que nunca envían nada: `pmidas run --paper --dry` (lo que haría la cuenta de papel) y
`pmidas run --live --dry` (lee tu cuenta real e imprime el plan exacto).

En Windows, `pmidas` es `.venv\Scripts\python.exe -m pmidas`; en Linux, `.venv/bin/python -m pmidas`.
Las opciones globales van antes del comando: `pmidas --log-file logs\run.log -v run --paper`.

Código de salida de cada corrida (el programador de tareas lo muestra):

| Código | Significa |
|---|---|
| 0 | todo bien |
| 1 | algo falló, los datos eran dudosos o una guarda detuvo la corrida (HALT, drawdown, pérdida del día) |
| 2 | configuración inválida (topes, `pmidas.toml`, claves) o `--live` sin armar |
| 3 | otra corrida estaba en marcha: esta no hizo nada |

## 1. Instalar

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\install.ps1     # Windows
```
```bash
bash deploy/install.sh                                                       # Linux (Arch: pacman -S uv)
```

Instala uv, Python 3.13, el entorno `.venv` y corre las pruebas. Nunca opera ni toca `.env`.

## 2. Configurar

### `.env`: topes de seguridad y claves

Copia `.env_example` a `.env` y complétalo. `.env` no se sube a git y `pmidas` nunca imprime sus valores.

Los ocho topes `SAFETY_*` son **obligatorios en todos los modos**, también en dry-run (el plan
depende de ellos). Si falta uno o es absurdo, `pmidas` no opera y dice qué corregir.

| Variable | Qué limita | Ejemplo |
|---|---|---|
| `SAFETY_MAX_ORDER_USD` | dólares por orden; las compras grandes se trocean en órdenes parejas | 10 |
| `SAFETY_MAX_MARKET_USD` | exposición en un mercado (posición a precio de mercado + compras abiertas) | 25 |
| `SAFETY_MAX_EVENT_USD` | exposición en un evento (todos sus mercados) | 50 |
| `SAFETY_MAX_TOTAL_USD` | exposición total | 200 |
| `SAFETY_MAX_DAILY_LOSS_USD` | si el equity cae esto desde la primera corrida del día UTC, no se opera hasta el día siguiente | 20 |
| `SAFETY_MAX_DRAWDOWN_PCT` | si el equity cae este % desde su pico, se escribe `state/HALT` | 20 |
| `SAFETY_MAX_ORDERS_PER_RUN` | órdenes nuevas por corrida | 20 |
| `SAFETY_MIN_EDGE` | ventaja mínima por acción después de comisiones, en dólares (0.02 = 2 centavos); piso para toda estrategia | 0.02 |

Reglas que se validan: orden ≤ mercado ≤ evento ≤ total; pérdida diaria ≤ total; drawdown entre 0 y 100;
órdenes por corrida entero de 1 a 500; ventaja entre 0 y 0.5; nada infinito ni negativo.
Una variable del entorno del proceso gana sobre la de `.env`.

`PMIDAS_MODE=dry|paper` elige qué hace `pmidas run` sin banderas. `live` no se admite ahí.

Las claves `POLYMARKET_*` solo hacen falta para live (ver §6). **`PMIDAS_LIVE` nunca va en `.env`**:
si lo pones, se ignora y `pmidas status` avisa.

### `config/pmidas.toml`: estrategias y parámetros

Sin secretos. Secciones (cada opción está comentada en el archivo):

- `[risk]`: edad máxima de un libro, minutos mínimos antes del cierre para comprar, desfase de reloj tolerado.
- `[planner]`: precio de las órdenes (`improve` = un tick mejor que la mejor oferta; `join` = en ella),
  tolerancia para conservar órdenes abiertas, vencimiento (GTC o GTD), post-only (déjalo en `true`).
- `[paper]`: capital inicial de la cuenta de papel y de la cuenta virtual del dry-run.
- `[data]`: filtros del universo de mercados (sin piso, listar los ~80.000 mercados tarda minutos).
- `[loop]`: intervalo de `pmidas loop`.
- `[reconcile]`: `cancel_orphans = false` (las órdenes que pmidas no colocó solo se informan).
- `[trunk]`: el tronco Kelly fraccionado (`kelly_fraction`, `fees`, `exit_edge`).
- `[leaves.<nombre>]`: una tabla por hoja: `enabled`, `budget_usd` y sus parámetros.

La única hoja incluida, `demo_near_certainty`, **es una demostración NO VALIDADA**: su valor justo es una
suposición escrita en la config. Sirve para probar el circuito en dry y paper; en live el sistema la rechaza solo.

## 3. Correr

```powershell
.venv\Scripts\python.exe -m pmidas run                 # dry: el plan exacto, sin enviar nada
.venv\Scripts\python.exe -m pmidas run --paper         # papel
.venv\Scripts\python.exe -m pmidas loop --every 15m --paper   # en bucle, Ctrl+C para salir
.venv\Scripts\python.exe -m pmidas status              # cartera, órdenes, última corrida
```

Así se lee una corrida (dry):

```
=== pmidas · 20261211T120000Z-dry-acb23b · DRY-RUN, no se opera · cuenta virtual (sin claves) ===
  datos: 812 mercados operables · 14 elegidos por las hojas · 28/28 libros · reloj del venue ...
  cuenta: efectivo $1000.00 (libre $1000.00) · 0 posición(es) · 0 orden(es) abierta(s) · equity $1000.00
  señales: 3 · objetivos: 3
  --- plan (DRY-RUN, no se opera) ---
    Will X happen? [Yes]
      actual 0.00 -> objetivo 10.52 acc  COMPRAR 10.52 acc (~$9.68) en 1 orden(es)  · Δ +10.52 acc -> 1 orden(es) a 0.92
      por qué: demo_near_certainty: justo 0.970, compra hasta 0.95 (ventaja >= 0.02); limita Kelly 5.0% de $200; objetivo $10.00
        BUY 10.52 @ 0.92 ($9.68) post-only GTC
  --- guardas ---
    equity $1000.00 · pico $1000.00 · drawdown 0.0% · resultado del día $+0.00
    permitidas 1 · bloqueadas 0
  resultado: OK (código 0) · last_dry_run.json
```

Cada token tiene una acción (COMPRAR, VENDER, MANTENER, SALTAR) con su motivo en palabras, las órdenes
exactas (precio en el tick, tamaño, post-only, GTC/GTD) y las cancelaciones. Después, las guardas dicen
qué dejan pasar, qué recortan y qué bloquean, con el tope que manda.

Cómo decide, en una línea por paso:

1. Las hojas eligen mercados y opinan un valor justo por token (señales).
2. El tronco Kelly convierte señales en objetivos: compra solo por debajo del precio que deja la ventaja
   mínima después de comisiones; el tamaño es Kelly fraccionado por la confianza, cortado por los topes.
   Vende solo si el bid supera al valor justo; nunca recorta posiciones para "rebalancear".
3. El planificador arma órdenes post-only en el tick, troceadas por el tope por orden, sin cruzar el libro,
   respetando el efectivo libre; conserva las órdenes abiertas que siguen sirviendo y cancela las que no.
4. Las guardas revisan cada orden (topes, efectivo, datos viejos, mercados que cierran pronto, ventaja).
5. Se envía: cancelaciones primero, después ventas y compras, cada una aislada: si una falla, las demás siguen.

### Cuenta de papel

Los llenados son conservadores a propósito: una orden que descansa en el libro solo se llena si el mercado
la **atraviesa** (para una compra a 0.92, alguien debe ofrecer por debajo de 0.92), al precio de la orden y
solo por lo que cruzó; tocar el precio no basta (en la realidad estarías detrás en la fila). Se mira el libro
en cada corrida, así que lo que cruza y vuelve entre corridas se pierde: menos llenados, nunca más.
Al resolverse un mercado se cobra lo que paga cada acción (1/0, 50-50 o el último precio justo).

Para empezar de cero: borra `state/paper.json` y `state/risk_state.paper.json`. Si `paper.json` está
ilegible, pmidas se niega a seguir en vez de reiniciarlo en silencio.

### Órdenes y posiciones ajenas

Pmidas solo toca sus órdenes (las que su journal registró). Si en un token hay órdenes que no colocó
(manuales u otra instancia), ese token se SALTA y se avisa. Las posiciones en tokens que nunca operó se
cuentan para el equity y los topes, pero ninguna estrategia las administra.

## 4. Piloto automático

### Windows (Programador de tareas)

Lo registras tú, desde la carpeta del proyecto:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\register-task.ps1 -Mode paper -EveryMinutes 15
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\register-task.ps1 -Unregister   # quitarla
```

Corre mientras tu sesión está abierta (no guarda contraseñas). `-S4U`, desde un PowerShell de
administrador, la hace correr también con la sesión cerrada. Si una corrida sigue cuando toca la
siguiente, la nueva se salta. `-Mode live` además exige `-ConfirmLive`.

Una corrida suelta, a mano: `powershell -NoProfile -ExecutionPolicy Bypass -File deploy\run.ps1 -Mode paper`.

### Linux (systemd de usuario)

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/pmidas.service deploy/systemd/pmidas.timer ~/.config/systemd/user/
# si el proyecto no está en ~/Cynvest/03_Projects/17_Polymarket-Midas, ajusta la ruta en pmidas.service
systemctl --user daemon-reload
systemctl --user enable --now pmidas.timer
loginctl enable-linger "$USER"        # para que corra sin sesión iniciada
systemctl --user list-timers pmidas.timer
```

Una corrida suelta: `bash deploy/run.sh paper`. El servicio viene en `paper`; para live se cambia la
palabra en `ExecStart` (ver §6).

## 5. Vigilar

- `pmidas status`: topes, KILL/HALT, última corrida real y último dry-run, cartera de papel y las
  últimas corridas del journal. No usa la red. `pmidas status --live` lee además tu cuenta real
  (solo lectura; exige `PMIDAS_LIVE=1`).
- `logs/last_run.json` (corridas paper y live) y `logs/last_dry_run.json`: se escriben de forma atómica.
  Campos útiles: `ok`, `exit_code`, `errors` (algo falló), `warnings` (avisos estructurales: tokens
  inoperables con los topes, órdenes ajenas), `halt`, `plan`, `risk` (permitidas, bloqueadas y por qué),
  `execution` (cada orden con su resultado).
- `logs/run-AAAAMMDD.log`: la salida de cada corrida de los envoltorios `run.ps1`/`run.sh`, en UTF-8.
- `state/journal.sqlite`: todo lo de cada corrida (señales, objetivos, plan, veredicto, resultados,
  cartera antes y después). Se abre con cualquier visor de SQLite o con DuckDB.

Qué mirar cada día: que `last_run.json` tenga `ok: true` y una fecha reciente; que no haya `errors`;
el equity y el drawdown en la sección de guardas.

## 6. Parada de emergencia

```powershell
.venv\Scripts\python.exe -m pmidas kill --motivo "lo que pasó"
```

Escribe `state/KILL`. Desde la próxima corrida no se coloca nada y se **cancelan todas las órdenes
abiertas de la cuenta** (también las manuales), en cada corrida mientras siga el KILL. Las posiciones no
se venden solas: ciérralas a mano en polymarket.com si hace falta. Para que la cancelación sea inmediata,
corre `pmidas run --paper` (o `--live` con `PMIDAS_LIVE=1`) después del `kill`.

Sin pmidas: borra la tarea (`register-task.ps1 -Unregister` o `systemctl --user disable --now pmidas.timer`)
y cancela las órdenes en polymarket.com.

`state/HALT` es la pausa suave: la escribe sola una caída por drawdown, o tú a mano. Con HALT no se
coloca nada y se cancelan solo las compras propias (las ventas de salida quedan). La pérdida diaria
detiene el resto del día UTC sin escribir archivo. `pmidas unkill` quita KILL y HALT.

## 7. Dinero real (lo haces tú)

Nada de esto lo hace un agente. Orden sugerido:

1. **Semanas en paper** con la estrategia que quieras usar, ya validada en el explorador. La hoja de
   demostración no sirve para live (el sistema la rechaza).
2. **Cuenta**: lo más seguro es una Session Key de tu Deposit Wallet (`docs/polymarket-api/pages/trading__session-keys.md`):
   puede operar pero no retirar fondos. En `.env`: `POLYMARKET_PRIVATE_KEY` (la clave de la Session Key) y
   `POLYMARKET_WALLET_ADDRESS` (la dirección que muestra el menú de perfil en polymarket.com).
   La Relayer API key es opcional (operaciones sin gas, como redimir).
3. **Saldo pequeño** en pUSD y topes chicos (por ejemplo orden $5, mercado $10, total $20).
   Pmidas no hace aprobaciones: haz antes una compra mínima a mano en polymarket.com para confirmar que
   la cuenta opera. Los mercados neg-risk de CTF necesitan aprobaciones extra; la hoja de demo los excluye.
4. **Leer la cuenta** sin enviar nada:
   ```powershell
   $env:PMIDAS_LIVE = "1"; .venv\Scripts\python.exe -m pmidas status --live
   $env:PMIDAS_LIVE = "1"; .venv\Scripts\python.exe -m pmidas run --live --dry
   ```
   `$env:` dura lo que dure esa ventana de PowerShell; ciérrala al terminar.
5. **Validar con una orden mínima** que no se llena: una compra post-only de 5 acciones a 0.05 en un
   mercado que cotiza mucho más arriba. Comprueba la firma, el envío, el listado y la cancelación con
   riesgo casi nulo. Toma un `token_id` y su `condition_id` de `logs/last_dry_run.json` (sección `plan`)
   y en PowerShell:
   ```powershell
   $env:PMIDAS_LIVE = "1"
   @'
   from pmidas.config import load_settings
   from pmidas.models import PlannedOrder
   from pmidas.venue.live import LiveBroker, LiveCredentials
   TOKEN = "PEGA_AQUI_EL_TOKEN_ID"
   CID = "PEGA_AQUI_EL_CONDITION_ID"
   b = LiveBroker(LiveCredentials.from_secrets(load_settings().secrets))
   r = b.place(PlannedOrder(TOKEN, CID, "BUY", 0.05, 5, post_only=True, strategy="manual"))
   print(r)
   print([o for o in b.portfolio().open_orders if o.token_id == TOKEN])
   if r.ok:
       print("cancelada:", b.cancel(r.order_id))
   '@ | .venv\Scripts\python.exe -
   ```
   (en Linux: `PMIDAS_LIVE=1 .venv/bin/python - <<'EOF'` ... `EOF`). Debe imprimir `ok=True`, la orden en
   la lista y `cancelada: True`; verifica en polymarket.com que no quedó nada. Si algo falla, el error
   dice el código del venue (por ejemplo `post_only_would_cross`, `not_enough_balance`, `restarting`).
6. **Primera corrida real a mano**: `$env:PMIDAS_LIVE = "1"; .venv\Scripts\python.exe -m pmidas run --live`,
   y revisa `last_run.json` y polymarket.com.
7. **Piloto automático en live**: `register-task.ps1 -Mode live -ConfirmLive` en Windows; en Linux, cambia
   `paper` por `live` en `ExecStart` de `pmidas.service`. Los envoltorios ponen `PMIDAS_LIVE=1` solo para
   su proceso.

Cosas que pmidas no hace en live: no redime posiciones ganadoras (hazlo en polymarket.com), no da
aprobaciones, no envía heartbeats de órdenes (activarían una cancelación total sin forma de desarmarla) y
no vende posiciones que no administra. Tampoco comprueba si tu país puede operar en Polymarket.
