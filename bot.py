"""Escáner de futuros perpetuos de BingX con avisos a Telegram. No abre operaciones."""
import asyncio
import html
import logging
import os
import statistics
import time

import aiohttp

from backtest import resumen, simular
from estrategia import Config, analizar_retoque, analizar_trampa

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

MINUTOS = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240}


def env(nombre, defecto, tipo=float):
    valor = os.getenv(nombre, "").strip()
    return tipo(valor) if valor else defecto


def si(nombre, defecto="true"):
    return env(nombre, defecto, str).lower() == "true"


TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
BASE_URL = env("BINGX_URL", "https://open-api.bingx.com", str)
TF = env("TIMEFRAME", "5m", str)
RPS = env("PETICIONES_POR_SEGUNDO", 5.0)
MIN_VOL_24H = env("MIN_VOLUMEN_24H_USDT", 0.0)
MAX_SENALES = env("MAX_SENALES_POR_CICLO", 15, int)
SOLO_CRIPTO = si("SOLO_CRIPTO")

ESTRATEGIA = env("ESTRATEGIA", "retoque", str).lower()  # retoque | trampa | ambas
MODO = env("MODO", "toque", str).lower()                # toque | confirmado
EN_VIVO = ESTRATEGIA != "trampa" and MODO == "toque"

BACKTEST = si("BACKTEST")
BACKTEST_MONEDAS = env("BACKTEST_MONEDAS", 40, int)
BACKTEST_PAGINAS = env("BACKTEST_PAGINAS", 3, int)
COMISION = env("COMISION_PCT", 0.05)

MARGEN = env("MARGEN_USDT", 20.0)                  # lo que metes en cada operación
APALANCAMIENTO = env("APALANCAMIENTO", 2.0)
MMR = env("MARGEN_MANTENIMIENTO_PCT", 1.0) / 100   # para estimar la liquidación

CFG = Config(
    ema_len=env("EMA_LEN", 55, int),
    multiplicador=env("MULTIPLICADOR_BANDA", 4.0),
    min_rb=env("MIN_RB", 1.0),
    confirmar=MODO == "confirmado",
    velas_confirmacion=env("VELAS_CONFIRMACION", 5, int),
    max_velas_patron=env("MAX_VELAS_PATRON", 150, int),
    stop_atr_retoque=env("STOP_ATR_RETOQUE", 1.0),
    vol_pico=env("VOLUMEN_PICO", 2.0),
    calidad_min=env("CALIDAD_MIN", 0, int),
    desviacion_min=env("DESVIACION_MIN", 4.0),
    ventana_trampa=env("VENTANA_TRAMPA", 10, int),
    separacion=env("SEPARACION_SENALES", 10, int),
    rsi_long=env("RSI_LONG", 30.0),
    rsi_short=env("RSI_SHORT", 70.0),
    stop_atr=env("STOP_ATR", 0.5),
    vol_min=env("VOLUMEN_MIN_X", 0.0),
)


class Limitador:
    def __init__(self, por_segundo):
        self.paso = 1 / por_segundo
        self.siguiente = 0.0
        self.lock = asyncio.Lock()

    async def esperar(self):
        async with self.lock:
            ahora = time.monotonic()
            turno = max(ahora, self.siguiente)
            self.siguiente = turno + self.paso
        await asyncio.sleep(turno - ahora)


limite = Limitador(RPS)


async def pedir(s, ruta, params=None):
    error = None
    for intento in range(3):
        await limite.esperar()
        try:
            async with s.get(BASE_URL + ruta, params=params) as resp:
                datos = await resp.json(content_type=None)
            if resp.status == 200 and datos.get("code") == 0:
                return datos["data"]
            error = f"HTTP {resp.status}, code {datos.get('code')}: {datos.get('msg')}"
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            error = repr(e)
        await asyncio.sleep(2 ** intento)
    raise RuntimeError(f"{ruta}: {error}")


async def simbolos(s):
    contratos = await pedir(s, "/openApi/swap/v2/quote/contracts")
    lista = [x["symbol"] for x in contratos
             if str(x.get("status")) == "1" and x["symbol"].endswith(("-USDT", "-USDC"))]
    if SOLO_CRIPTO:  # los contratos NC* son acciones, índices, divisas y materias primas
        lista = [x for x in lista if not x.startswith("NC")]
    if MIN_VOL_24H > 0:
        tickers = await pedir(s, "/openApi/swap/v2/quote/ticker")
        liquidos = {t["symbol"] for t in tickers if float(t.get("quoteVolume") or 0) >= MIN_VOL_24H}
        lista = [x for x in lista if x in liquidos]
    return lista


async def velas(s, simbolo, cuantas=500, hasta=None):
    """Velas ordenadas, antiguas primero. La última puede estar aún en formación."""
    params = {"symbol": simbolo, "interval": TF, "limit": cuantas}
    if hasta:
        params["endTime"] = hasta
    datos = await pedir(s, "/openApi/swap/v3/quote/klines", params)
    out = [{"time": int(k["time"]), **{c: float(k[c]) for c in ("open", "high", "low", "close", "volume")}}
           for k in datos or []]
    out.sort(key=lambda k: k["time"])
    return out


def cerradas(k):
    dur = MINUTOS[TF] * 60_000
    ahora = time.time() * 1000
    return [x for x in k if x["time"] + dur <= ahora]


async def historial(s, simbolo):
    todas, hasta = {}, None
    for _ in range(BACKTEST_PAGINAS):
        nuevas = {k["time"]: k for k in await velas(s, simbolo, 1440, hasta) if k["time"] not in todas}
        if not nuevas:
            break
        todas.update(nuevas)
        hasta = min(todas) - 1
    return cerradas([todas[t] for t in sorted(todas)])


async def telegram(s, texto):
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    cuerpo = {"chat_id": CHAT_ID, "text": texto, "parse_mode": "HTML", "disable_web_page_preview": True}
    for _ in range(3):
        try:
            async with s.post(url, json=cuerpo) as resp:
                datos = await resp.json(content_type=None)
            if datos.get("ok"):
                return True
            log.error("Telegram: %s", datos.get("description"))
            await asyncio.sleep(datos.get("parameters", {}).get("retry_after", 3))
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            log.error("Telegram: %s", type(e).__name__)  # sin URL: contiene el token
            await asyncio.sleep(3)
    return False


def precio(x):
    return f"{x:.10f}".rstrip("0").rstrip(".") if x < 1 else f"{x:.6g}" if x < 1000 else f"{x:.2f}"


def cuentas(x):
    """USDT que ganas o pierdes con margen aislado, comisiones incluidas."""
    d = 1 if x["lado"] == "LONG" else -1
    entrada, stop, f = x["entrada"], x["stop"], COMISION / 100
    posicion = MARGEN * APALANCAMIENTO

    def neto(salida):
        return posicion * (d * (salida - entrada) / entrada - f * (1 + salida / entrada))

    # fórmula de liquidación de BingX para margen aislado
    liq = entrada * (1 - d / APALANCAMIENTO) / (1 - d * (MMR + f))
    lineas = [f"💰 Con {MARGEN:g} USDT a {APALANCAMIENTO:g}x (posición {posicion:g} USDT, margen aislado)"]
    if d * (liq - stop) >= 0:
        lineas.append(f"⚠️ Te liquidan antes del stop: perderías los {MARGEN:g} USDT. "
                      "Baja el apalancamiento.")
    else:
        lineas.append(f"Si salta el stop: {neto(stop):+.2f} USDT")
    lineas.append(f"Si llega al objetivo: {neto(x['objetivo']):+.2f} USDT")
    distancia = d * (entrada - liq) / entrada
    if liq > 0 and distancia > 0:
        lineas.append(f"Liquidación aprox.: <code>{precio(liq)}</code> ({distancia:.1%} en contra)")
    return "\n".join(lineas)


def mensaje_retoque(simbolo, x):
    icono = "🟢 LONG" if x["lado"] == "LONG" else "🔴 SHORT"
    linea = "verde (abajo)" if x["lado"] == "LONG" else "roja (arriba)"
    extra = " + vela de confirmación" if x["confirmada"] else ""

    def marca(ok):
        return "✅" if ok else "❌"

    return (f"{icono} <b>{html.escape(simbolo)}</b> · {TF}\n"
            f"2º toque de la línea {linea}{extra}\n\n"
            f"Precio: <code>{precio(x['entrada'])}</code>\n"
            f"Línea tocada: <code>{precio(x['banda'])}</code>\n"
            f"Stop: <code>{precio(x['stop'])}</code>\n"
            f"Objetivo (línea media): <code>{precio(x['objetivo'])}</code>\n"
            f"Beneficio/riesgo sin comisiones: {x['rb']:.1f}\n\n"
            f"{cuentas(x)}\n\n"
            f"Calidad {'★' * x['calidad']}{'☆' * (3 - x['calidad'])}\n"
            f"{marca(x['divergencia'])} Divergencia RSI ({x['rsi1']:.0f} → {x['rsi2']:.0f})\n"
            f"{marca(x['media_favor'])} Línea media sin tendencia en contra\n"
            f"{marca(x['pico'])} Pico de volumen ({x['vol_x']:.1f}x)")


def mensaje_trampa(simbolo, x):
    icono = "🟢 LONG" if x["lado"] == "LONG" else "🔴 SHORT"
    return (f"{icono} <b>{html.escape(simbolo)}</b> · {TF}\n"
            f"Reversión desde desviación extrema\n\n"
            f"Entrada: <code>{precio(x['entrada'])}</code>\n"
            f"Stop: <code>{precio(x['stop'])}</code>\n"
            f"Objetivo (base): <code>{precio(x['objetivo'])}</code>\n\n"
            f"Desviación: {x['desviacion']:.1f} ATR · RSI: {x['rsi']:.0f}\n"
            f"Volumen: {x['vol_x']:.1f}x · B/R: {x['rb']:.1f}\n\n"
            f"{cuentas(x)}")


async def informe(s):
    """Prueba la señal con el historial de las monedas con más volumen y lo manda a Telegram."""
    tickers = await pedir(s, "/openApi/swap/v2/quote/ticker")
    volumen = {t["symbol"]: float(t.get("quoteVolume") or 0) for t in tickers}
    lista = sorted(await simbolos(s), key=lambda x: volumen.get(x, 0), reverse=True)[:BACKTEST_MONEDAS]
    ops, dias = [], []
    for simbolo in lista:
        try:
            k = await historial(s, simbolo)
            if len(k) > 1:
                ops += simular(k, CFG, COMISION)
                dias.append((k[-1]["time"] - k[0]["time"]) / 86_400_000)
        except Exception as e:
            log.warning("Prueba histórica %s: %s", simbolo, e)
    if dias:
        texto = resumen(ops, len(dias), statistics.median(dias), TF, COMISION)
        log.info(texto)
        await telegram(s, texto)


async def ciclo(s, enviadas):
    inicio = time.time()
    lista = await simbolos(s)
    dur = MINUTOS[TF] * 60_000
    halladas, errores = [], []
    sem = asyncio.Semaphore(10)

    async def revisar(simbolo):
        async with sem:
            try:
                k = await velas(s, simbolo)
                # ignora monedas sin vela reciente (sin actividad o suspendidas)
                if not k or time.time() * 1000 - k[-1]["time"] > 3 * dur:
                    return
                senales = []
                if ESTRATEGIA != "trampa":
                    # al toque se mira la vela en formación y la anterior; si no, solo cerradas
                    x = analizar_retoque(cerradas(k), CFG) if CFG.confirmar else analizar_retoque(k, CFG, 2)
                    senales.append(("retoque", x))
                if ESTRATEGIA != "retoque":
                    senales.append(("trampa", analizar_trampa(cerradas(k), CFG)))
                for tipo, x in senales:
                    if x and enviadas.get((simbolo, tipo, x["lado"])) != x["time"]:
                        halladas.append((simbolo, tipo, x))
            except Exception as e:
                errores.append(f"{simbolo}: {e}")

    await asyncio.gather(*(revisar(x) for x in lista))
    # primero las de más estrellas y mejor beneficio/riesgo
    halladas.sort(key=lambda p: (p[2].get("calidad", 0), p[2]["rb"]), reverse=True)
    for simbolo, tipo, x in halladas[:MAX_SENALES]:
        texto = mensaje_retoque(simbolo, x) if tipo == "retoque" else mensaje_trampa(simbolo, x)
        if await telegram(s, texto):
            enviadas[(simbolo, tipo, x["lado"])] = x["time"]
        await asyncio.sleep(1.1)

    tardado = time.time() - inicio
    log.info("Revisadas %d monedas en %.0fs · señales %d · errores %d",
             len(lista), tardado, len(halladas), len(errores))
    if errores:
        log.warning("Ejemplo de error: %s", errores[0])
    if tardado > MINUTOS[TF] * 60:
        log.warning("El escaneo tarda más que una vela: sube TIMEFRAME o MIN_VOLUMEN_24H_USDT")


async def main():
    if not TOKEN or not CHAT_ID:
        raise SystemExit("Faltan TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID")
    if TF not in MINUTOS:
        raise SystemExit(f"TIMEFRAME no válido: {TF}. Opciones: {', '.join(MINUTOS)}")
    if ESTRATEGIA not in ("retoque", "trampa", "ambas"):
        raise SystemExit("ESTRATEGIA debe ser retoque, trampa o ambas")
    if MODO not in ("toque", "confirmado"):
        raise SystemExit("MODO debe ser toque o confirmado")
    if MARGEN <= 0 or APALANCAMIENTO < 1:
        raise SystemExit("MARGEN_USDT debe ser mayor que 0 y APALANCAMIENTO al menos 1")
    enviadas = {}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
        await telegram(s, f"🤖 Bot activo · {TF} · señal: {ESTRATEGIA} · modo: {MODO} · "
                          f"banda {CFG.multiplicador:g} ATR · {MARGEN:g} USDT a {APALANCAMIENTO:g}x")
        if BACKTEST and ESTRATEGIA != "trampa":
            try:
                await informe(s)
            except Exception:
                log.exception("Fallo en la prueba histórica")
        while True:
            inicio = time.time()
            try:
                await ciclo(s, enviadas)
            except Exception:
                log.exception("Fallo en el ciclo")
            if EN_VIVO:  # escaneo continuo para avisar cerca del momento del toque
                await asyncio.sleep(max(5, 30 - (time.time() - inicio)))
            else:
                dur = MINUTOS[TF] * 60
                await asyncio.sleep(dur - time.time() % dur + 3)  # 3 s tras el cierre de vela


if __name__ == "__main__":
    asyncio.run(main())
