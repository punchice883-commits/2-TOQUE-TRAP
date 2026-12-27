# Bot BingX → Telegram

Revisa los futuros perpetuos USDT/USDC de BingX y avisa por Telegram.
Por defecto solo envía señales. Con `OPERAR=demo` o `OPERAR=real` también abre las
operaciones (solo pares USDT).

## La señal: 2º toque de banda
Bandas: EMA 55 ± 4 ATR (las de "Reversal Trap Probability Bands").

- **LONG:** toca la línea verde de abajo → sube a la línea media → vuelve a tocar la verde.
- **SHORT:** toca la línea roja de arriba → baja a la media → vuelve a tocar la roja.
- Con `VUELTA_MINIMA` menor que 1 no hace falta llegar a la media: basta rebotar esa parte del camino.
- Se anula si llega a la banda contraria o pasan más de 150 velas entre toques.
- Stop: 1 ATR más allá de la banda. Objetivo: la línea media en el momento del aviso.
- Estrellas (0 a 3): divergencia RSI, línea media sin tendencia en contra, pico de volumen.

## Instalación (GitHub + Railway)
1. Telegram: crea el bot con @BotFather y copia el token. Escríbele un mensaje y abre
   `https://api.telegram.org/bot<TOKEN>/getUpdates` para ver tu `chat.id`.
2. GitHub: descomprime el zip y sube **los archivos** (no el zip) a un repositorio privado.
3. Railway: New Project → Deploy from GitHub repo.
4. En Variables añade `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID` (el resto, ver `.env.example`).
5. Railway sirve para los avisos. **Para operar, lee antes «Operar»**: las órdenes no deben salir de Railway.

Nunca subas el token a GitHub.

## Operar (demo o real)

### Antes de poner dinero
- **Situación legal (diciembre de 2026).** La CNMV mantiene desde 2023 una advertencia sobre
  bingx.com por no estar autorizada a prestar servicios de inversión en España. Desde julio de 2026
  BingX no admite altas nuevas desde la UE, y su filial europea (BingX EU) no ofrece futuros.
  Si tu cuenta aún puede abrir futuros, no tienes la protección de un intermediario autorizado y
  podrías perder el acceso. No dejes allí más dinero del que puedas permitirte perder.
- No uses VPN ni un servidor en otro país para saltarte un bloqueo.
- Mira la prueba histórica. Si la media en R no es claramente mayor que 0, no uses dinero real.

### 1. Preparar BingX
1. Comprueba que la app te deja abrir a mano una operación de futuros. Si no, el bot tampoco podrá.
2. Mejor una subcuenta solo para el bot. Pasa los USDT de «Fondos» a «Futuros perpetuos».
3. En Gestión de API crea una clave con permiso de **lectura** y **futuros perpetuos**.
   **Nunca actives el de retiro.** Si tu IP es fija, limita la clave a ella.

La clave y el secreto van solo en tu archivo `.env`: no los subas a GitHub ni se los des a nadie.

### 2. Ejecutarlo en tu ordenador
Railway solo tiene servidores en EE. UU., Países Bajos y Singapur, y BingX tiene los tres países
en su lista de restringidos. Desde tu ordenador sales con tu ubicación real.
1. Para el servicio de Railway (no puede haber dos bots con el mismo token de Telegram).
2. Instala Python 3.12 o posterior desde python.org.
3. Copia `.env.example` con el nombre `.env` y rellénalo, con los mismos ajustes que tenías en Railway.
4. Doble clic en `iniciar.bat` (en Mac o Linux: `pip install -r requirements.txt` y `python3 bot.py`).

El ordenador tiene que seguir encendido y sin suspenderse. Si se apaga, lo ya abierto conserva
su stop y su objetivo en BingX.

### 3. Demo primero
1. Pon `OPERAR=demo` (dinero virtual VST de BingX). Debe llegar «Operativa DEMO activada».
2. En la primera operación, abre BingX en modo demo y comprueba que tiene **stop y objetivo**.
3. Cuando lleves unas 30 operaciones cerradas sin errores y el resultado te convenza,
   cambia a `OPERAR=real` con `RIESGO_USDT=1`.

### Ajustes de la operativa
| Variable | Por defecto | Qué hace |
|---|---|---|
| `OPERAR` | `no` | `no`, `demo` o `real` |
| `RIESGO_USDT` | 1 | Lo que pierdes si salta el stop (con comisiones, sin deslizamiento) |
| `MAX_POSICIONES` | 3 | Posiciones abiertas a la vez |
| `PERDIDA_MAX_DIA_USDT` | 5 | No abre nada que pueda llevar la pérdida del día (UTC) por encima |
| `MAX_VALOR_USDT` | 100 | Tamaño máximo de cada posición |
| `APALANCAMIENTO` | 2 | Margen aislado. No cambia lo que pierdes en el stop |
| `MIN_VOLUMEN_OPERAR_USDT` | 1000000 | No opera pares con menos volumen en 24 h |

### Órdenes por Telegram
- `/estado`: saldo, resultado del día y posiciones abiertas.
- `/parar`: deja de abrir. Lo abierto sigue con su stop y objetivo.
- `/seguir`: vuelve a abrir. La pausa se borra al reiniciar; para parar del todo, `OPERAR=no`.

### Cómo opera
- Entra a mercado al detectar la señal, si el precio sigue entre el stop y el objetivo y el
  beneficio/riesgo llega a `MIN_RB`.
- La orden lleva el stop y el objetivo (se activan con el último precio). Después comprueba el
  stop; si falta, cierra la posición y se pausa.
- Una posición por par. Nunca reenvía una orden.
- No mueve el objetivo ni controla el deslizamiento o el funding: puedes perder más que `RIESGO_USDT`.

Las ganancias hay que declararlas: guarda el historial de BingX y consúltalo con un gestor.

## Prueba histórica
Al arrancar, el bot prueba la señal en las 40 monedas con más volumen (unos 17 días en 5m)
y manda el resultado a Telegram. Supone que entras en la banda (o al cierre de la vela de
confirmación), sales en el stop o el objetivo y pagas 0,05 % por lado. No incluye
deslizamiento ni funding, y en el modo toque el aviso real llega algo después del toque.
Si `VUELTA_MINIMA` es menor que 1, el informe añade el resultado con la vuelta completa para comparar.

## Ajustes
| Quiero | Variable |
|---|---|
| Menos avisos y más filtrados | `CALIDAD_MIN=2` |
| Que el 2º toque valga sin volver hasta la línea media | `VUELTA_MINIMA=0.4` (40 % del camino) |
| Esperar una vela a favor antes de avisar | `MODO=confirmado` |
| Que pesen menos las comisiones | `TIMEFRAME=15m` |
| Solo monedas con volumen | `MIN_VOLUMEN_24H_USDT=2000000` |
| Recuperar también la señal anterior | `ESTRATEGIA=ambas` |

En modo toque el bot escanea sin parar. Con todas las monedas una vuelta tarda unos 2 minutos,
así que el aviso puede llegar con ese retraso.

## Licencia
Estrategia adaptada de "Reversal Trap Probability Bands" © BigBeluga,
CC BY-NC-SA 4.0. Uso no comercial y misma licencia para las copias.
