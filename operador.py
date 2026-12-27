"""Abre en BingX (demo o real) las operaciones que detecta el bot.

- Con OPERAR=no (por defecto) este módulo no se usa.
- La orden de entrada lleva ya su stop y su objetivo. Después se comprueba que el stop
  está puesto; si no lo está, se cierra la posición y el bot se pone en pausa.
- Una orden nunca se reenvía: si no se sabe si llegó, se le pregunta a BingX.
"""
import asyncio
import hashlib
import hmac
import html
import json
import logging
import math
import time
from urllib.parse import quote

import aiohttp
from yarl import URL

log = logging.getLogger("operador")

URLS = {"demo": "https://open-api-vst.bingx.com", "real": "https://open-api.bingx.com"}
MONEDA = {"demo": "VST", "real": "USDT"}

# errores que no se arreglan solos: se deja de operar
PAUSAN = {
    100001: "firma no válida: revisa BINGX_SECRET_KEY",
    100004: "la clave no tiene permiso de futuros",
    100401: "la cuenta no está disponible",
    100413: "BINGX_API_KEY no es válida o ha caducado",
    100419: "la IP del servidor no está en la lista blanca de la clave",
    100441: "BingX pide verificar la identidad o revisar la cuenta",
    101210: "BingX dice que tu cuenta no puede operar (región o estado)",
    101483: "falta la verificación de identidad avanzada",
    101484: "BingX dice que tu región está restringida o falta verificación",
    101487: "falta aceptar el contrato de futuros en la app",
}
DUDOSOS = {100500, 106500, 109500, 109702}  # fallos internos: la orden pudo entrar o no


class ErrorBingX(Exception):
    def __init__(self, codigo, mensaje):
        super().__init__(f"{codigo}: {mensaje}")
        self.codigo = codigo


class Desconocido(Exception):
    """No hay respuesta fiable: no se sabe si BingX recibió la petición."""


def numero(x, decimales):
    """Texto sin notación científica."""
    t = f"{x:.{decimales}f}"
    return t.rstrip("0").rstrip(".") if "." in t else t


def hacia_abajo(x, decimales):
    f = 10 ** decimales
    return math.floor(x * f + 1e-9) / f


class Operador:
    def __init__(self, sesion, modo, clave, secreto, avisar, *, riesgo=1.0, apalancamiento=2,
                 max_posiciones=3, perdida_max_dia=5.0, max_valor=100.0, volumen_min=1_000_000,
                 min_rb=1.0, url=None, url_mercado=None):
        self.s, self.modo, self.clave, self.secreto, self.avisar = sesion, modo, clave, secreto, avisar
        self.url = url or URLS[modo]                    # donde se opera
        self.url_mercado = url_mercado or URLS["real"]  # el volumen se mira en el mercado real
        self.moneda = MONEDA[modo]
        self.nombre = "REAL" if modo == "real" else "DEMO"
        self.riesgo, self.apalancamiento = riesgo, apalancamiento
        self.max_posiciones, self.perdida_max_dia = max_posiciones, perdida_max_dia
        self.max_valor, self.volumen_min, self.min_rb = max_valor, volumen_min, min_rb
        self.pausado = False
        self.cobertura = True  # modo de posición de la cuenta (LONG y SHORT separados)
        self.contratos = {}
        self.vistas = set()
        self.lock = asyncio.Lock()
        self.plazo, self.espera = 10, 1.0
        self.desfase = 0  # diferencia con el reloj de BingX (ms)
        self.url_telegram = "https://api.telegram.org"

    # ───────── llamadas a BingX ─────────

    async def _enviar(self, metodo, url, **kw):
        try:
            async with self.s.request(metodo, url, allow_redirects=False,
                                      timeout=aiohttp.ClientTimeout(total=self.plazo), **kw) as r:
                datos, estado = json.loads(await r.text()), r.status
            codigo = int(datos["code"])
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError) as e:
            raise Desconocido(type(e).__name__) from None  # sin la URL: lleva la firma
        if codigo in DUDOSOS:
            raise Desconocido(f"error {codigo}")
        if codigo != 0:
            raise ErrorBingX(codigo, datos.get("msg", ""))
        if estado != 200:
            raise Desconocido(f"HTTP {estado}")
        return datos.get("data")

    async def _firmada(self, metodo, ruta, **params):
        params["timestamp"] = int(time.time() * 1000) + self.desfase
        params["recvWindow"] = 5000
        claves = sorted(params)
        cadena = "&".join(f"{k}={params[k]}" for k in claves)
        firma = hmac.new(self.secreto.encode(), cadena.encode(), hashlib.sha256).hexdigest()
        cabeceras = {"X-BX-APIKEY": self.clave}
        if metodo == "GET":
            consulta = "&".join(f"{k}={quote(str(params[k]), safe='')}" for k in claves)
            return await self._enviar("GET", URL(f"{self.url}{ruta}?{consulta}&signature={firma}", encoded=True),
                                      headers=cabeceras)
        cabeceras["Content-Type"] = "application/x-www-form-urlencoded"
        return await self._enviar(metodo, self.url + ruta, headers=cabeceras,
                                  data=f"{cadena}&signature={firma}".encode())

    async def _leer(self, ruta, **params):
        """Consulta con la clave. Las consultas sí se pueden repetir."""
        for intento in range(3):
            try:
                return await self._firmada("GET", ruta, **params)
            except Desconocido:
                if intento == 2:
                    raise
                await asyncio.sleep(self.espera)

    async def _publico(self, ruta, base=None, **params):
        return await self._enviar("GET", (base or self.url) + ruta, params=params)

    async def _saldo(self):
        datos = await self._leer("/openApi/swap/v3/user/balance")
        for x in datos if isinstance(datos, list) else [datos]:
            if x.get("asset") == self.moneda:
                return float(x.get("availableMargin") or 0)
        return 0.0

    async def _posiciones(self, simbolo=None):
        datos = await self._leer("/openApi/swap/v2/user/positions", **({"symbol": simbolo} if simbolo else {}))
        return [p for p in datos or [] if abs(float(p.get("positionAmt") or 0)) > 0]

    async def _resultado_hoy(self):
        """Ganancia o pérdida cerrada desde las 00:00 UTC, con comisiones y funding."""
        inicio = int(time.time() // 86400) * 86_400_000
        datos = await self._leer("/openApi/swap/v2/user/income", startTime=inicio, limit=1000)
        return sum(float(x["income"]) for x in datos or []
                   if x.get("asset") == self.moneda and x.get("incomeType") not in ("TRANSFER", "TRIAL_FUND"))

    async def _orden(self, simbolo, cid):
        try:
            datos = await self._leer("/openApi/swap/v2/trade/order", symbol=simbolo, clientOrderId=cid)
        except ErrorBingX as e:
            if e.codigo in PAUSAN:
                raise
            return None  # no existe
        orden = datos.get("order", datos) if isinstance(datos, dict) else None
        return orden if orden and orden.get("orderId") else None

    async def _hay_stop(self, simbolo, lado_pos):
        datos = await self._leer("/openApi/swap/v2/trade/openOrders", symbol=simbolo)
        ordenes = datos.get("orders", []) if isinstance(datos, dict) else datos or []
        return any(o.get("type") in ("STOP_MARKET", "STOP")
                   and (lado_pos == "BOTH" or o.get("positionSide") == lado_pos) for o in ordenes)

    # ───────── operar ─────────

    async def preparar(self):
        """Comprueba la clave y la cuenta. Devuelve el mensaje de arranque."""
        hora = await self._publico("/openApi/swap/v2/server/time")
        self.desfase = int(hora["serverTime"]) - int(time.time() * 1000)
        self.contratos = {c["symbol"]: c for c in await self._publico("/openApi/swap/v2/quote/contracts")}
        saldo = await self._saldo()
        modo = await self._leer("/openApi/swap/v1/positionSide/dual")
        self.cobertura = str(modo["dualSidePosition"]).lower() == "true"
        aviso = "" if saldo > 0 else "⚠️ No hay saldo en la cuenta de Futuros perpetuos\n"
        return (aviso + f"💰 Operativa <b>{self.nombre}</b> activada\n"
                f"Disponible: {saldo:.2f} {self.moneda}\n"
                f"Riesgo por operación {self.riesgo:g} · máx. {self.max_posiciones} posiciones · "
                f"pérdida máx. al día {self.perdida_max_dia:g} · {self.apalancamiento}x aislado\n"
                f"Órdenes: /estado /parar /seguir")

    async def pausar(self, motivo):
        self.pausado = True
        await self.avisar(f"⛔ Operativa en PAUSA: {motivo}\nNo abro nada más. Revisa BingX y escribe /seguir.")

    async def abrir(self, simbolo, x, velas):
        """Intenta abrir la operación de una señal. Devuelve una nota para el aviso."""
        async with self.lock:
            huella = (simbolo, x["lado"], x["time"])
            if not simbolo.endswith("-USDT") or huella in self.vistas:
                return None
            self.vistas.add(huella)
            if self.pausado:
                return "🤖 No abierta: operativa en pausa"
            try:
                return await self._abrir(simbolo, x, velas)
            except ErrorBingX as e:
                if e.codigo in PAUSAN:
                    await self.pausar(PAUSAN[e.codigo])
                else:
                    await self.avisar(f"⚠️ {html.escape(simbolo)}: BingX rechazó la operación "
                                      f"({html.escape(str(e))})")
                return "🤖 No abierta: BingX la rechazó"
            except Desconocido:  # aquí solo llegan fallos anteriores a enviar la orden
                return "🤖 No abierta: BingX no responde"
            except Exception as e:
                log.exception("Fallo al operar %s", simbolo)
                await self.pausar(f"error inesperado en {html.escape(simbolo)} ({type(e).__name__})")
                return "🤖 Error: revisa BingX"

    async def _abrir(self, simbolo, x, velas):
        contrato = self.contratos.get(simbolo)
        if (not contrato or str(contrato.get("status")) != "1"
                or str(contrato.get("apiStateOpen")).lower() == "false"):
            return "🤖 No abierta: este par no se puede operar por API"
        d = 1 if x["lado"] == "LONG" else -1
        stop, objetivo = x["stop"], x["objetivo"]

        posiciones = await self._posiciones()
        if any(p["symbol"] == simbolo for p in posiciones):
            return "🤖 No abierta: ya tienes una posición en este par"
        if len(posiciones) >= self.max_posiciones:
            return f"🤖 No abierta: ya hay {len(posiciones)} posiciones abiertas"
        # peor caso: las abiertas y esta saltan en el stop
        if -await self._resultado_hoy() + (len(posiciones) + 1) * self.riesgo > self.perdida_max_dia:
            return "🤖 No abierta: límite de pérdida diaria"

        ticker = await self._publico("/openApi/swap/v2/quote/ticker", self.url_mercado, symbol=simbolo)
        ticker = ticker[0] if isinstance(ticker, list) else ticker
        if float(ticker.get("quoteVolume") or 0) < self.volumen_min:
            return "🤖 No abierta: poco volumen en 24 h"

        dato = await self._publico("/openApi/swap/v1/ticker/price", symbol=simbolo)
        precio = float((dato[0] if isinstance(dato, list) else dato)["price"])
        if not d * stop < d * precio < d * objetivo:
            return "🤖 No abierta: el precio ya no está entre el stop y el objetivo"
        rb = (objetivo - precio) / (precio - stop)
        if rb < self.min_rb:
            return f"🤖 No abierta: beneficio/riesgo {rb:.1f} al precio actual"
        if "i" in x and any(d * (k["low" if d == 1 else "high"] - stop) <= 0 for k in velas[x["i"]:]):
            return "🤖 No abierta: el precio ya había llegado al stop"

        # identificador fijo por señal: así no se repite ni aunque el bot se reinicie
        cid = "t2" + hashlib.sha256(f"{simbolo}|{x['lado']}|{x['time']}".encode()).hexdigest()[:30]
        if await self._orden(simbolo, cid):
            return "🤖 No abierta: esta señal ya se operó"

        # tamaño: lo que se pierde en el stop (comisiones incluidas) = riesgo
        comision = float(contrato.get("takerFeeRate") or 0.0005)
        por_unidad = abs(precio - stop) + 2 * precio * comision
        distancia = abs(precio - stop) / precio
        maximo = int(contrato.get("maxLongLeverage" if d == 1 else "maxShortLeverage") or self.apalancamiento)
        palanca = max(1, min(self.apalancamiento, maximo, int(0.5 / distancia)))  # liquidación lejos del stop
        disponible = await self._saldo()
        dec_q, dec_p = int(contrato["quantityPrecision"]), int(contrato["pricePrecision"])
        cantidad = hacia_abajo(min(self.riesgo / por_unidad, self.max_valor / precio,
                                   disponible * 0.95 * palanca / precio), dec_q)
        if (cantidad <= 0 or cantidad < float(contrato.get("tradeMinQuantity") or 0)
                or cantidad * precio < float(contrato.get("tradeMinUSDT") or 0)):
            return "🤖 No abierta: no llega al mínimo del par (riesgo o saldo bajos)"

        margen = await self._leer("/openApi/swap/v2/trade/marginType", symbol=simbolo)
        if str(margen.get("marginType")).upper() != "ISOLATED":
            await self._firmada("POST", "/openApi/swap/v2/trade/marginType", symbol=simbolo, marginType="ISOLATED")
        lado_pos = x["lado"] if self.cobertura else "BOTH"
        await self._firmada("POST", "/openApi/swap/v2/trade/leverage",
                            symbol=simbolo, side=lado_pos, leverage=palanca)

        def proteccion(tipo, nivel):
            return f'{{"type":"{tipo}","stopPrice":{numero(nivel, dec_p)},"workingType":"CONTRACT_PRICE"}}'

        try:
            await self._firmada(
                "POST", "/openApi/swap/v2/trade/order", symbol=simbolo, type="MARKET",
                side="BUY" if d == 1 else "SELL", positionSide=lado_pos,
                quantity=numero(cantidad, dec_q), clientOrderId=cid,
                stopLoss=proteccion("STOP_MARKET", stop),
                takeProfit=proteccion("TAKE_PROFIT_MARKET", objetivo))
        except Desconocido:
            try:
                await asyncio.sleep(3 * self.espera)
                entro = await self._orden(simbolo, cid) or await self._posiciones(simbolo)
            except Exception:
                await self.pausar(f"no sé si se abrió {html.escape(simbolo)}. Comprueba que tenga stop")
                return "🤖 Sin confirmar: revisa BingX"
            if not entro:
                return "🤖 No abierta: BingX no respondió y no la tiene registrada"

        if not await self._comprobar(simbolo, cid, d, lado_pos, dec_q):
            return "🤖 Revisa BingX"

        pierde = cantidad * por_unidad
        gana = cantidad * (abs(objetivo - precio) - 2 * precio * comision)
        await self.avisar(
            f"✅ <b>{self.nombre}</b> · {x['lado']} {html.escape(simbolo)} abierta\n"
            f"Cantidad {numero(cantidad, dec_q)} (≈{cantidad * precio:.2f} {self.moneda}) · {palanca}x aislado\n"
            f"Entrada ≈ {numero(precio, dec_p)}\n"
            f"Stop {numero(stop, dec_p)} (≈ −{pierde:.2f}) · comprobado\n"
            f"Objetivo {numero(objetivo, dec_p)} (≈ +{gana:.2f})")
        return f"🤖 Abierta en {self.nombre}"

    async def _comprobar(self, simbolo, cid, d, lado_pos, dec_q):
        """True si la posición existe y tiene stop. Si no tiene stop, la cierra."""
        nombre = html.escape(simbolo)
        posiciones = []
        try:
            for _ in range(5):
                await asyncio.sleep(self.espera)
                posiciones = [p for p in await self._posiciones(simbolo)
                              if lado_pos == "BOTH" or p.get("positionSide") == lado_pos]
                if posiciones and await self._hay_stop(simbolo, lado_pos):
                    return True
            if not posiciones:
                orden = await self._orden(simbolo, cid)
                if orden and orden.get("status") == "FILLED":
                    await self.avisar(f"ℹ️ {nombre}: entró y ya se ha cerrado (stop u objetivo)")
                else:
                    await self.pausar(f"envié la orden de {nombre} pero no veo la posición")
                return False
        except Exception:
            await self.pausar(f"no he podido comprobar el stop de {nombre}. Míralo ahora en BingX")
            return False
        try:
            await self._firmada(
                "POST", "/openApi/swap/v2/trade/order", symbol=simbolo, type="MARKET",
                side="SELL" if d == 1 else "BUY", positionSide=lado_pos,
                quantity=numero(abs(float(posiciones[0]["positionAmt"])), dec_q),
                **({"reduceOnly": "true"} if lado_pos == "BOTH" else {}))
            await asyncio.sleep(self.espera)
            if any(lado_pos == "BOTH" or p.get("positionSide") == lado_pos
                   for p in await self._posiciones(simbolo)):
                raise RuntimeError("sigue abierta")
            await self.pausar(f"{nombre} se abrió sin stop y la he cerrado")
        except Exception:
            await self.pausar(f"{nombre} puede estar ABIERTA SIN STOP. Míralo en BingX y ciérrala a mano YA")
        return False

    # ───────── órdenes por Telegram ─────────

    async def estado(self):
        posiciones = await self._posiciones()
        lineas = [f"<b>{self.nombre}</b> · {'⏸ en pausa' if self.pausado else '▶️ activo'}",
                  f"Disponible: {await self._saldo():.2f} {self.moneda}",
                  f"Cerrado hoy (UTC): {await self._resultado_hoy():+.2f}"]
        lineas += [f"• {html.escape(p['symbol'])} {p.get('positionSide')} · "
                   f"{float(p.get('unrealizedProfit') or 0):+.2f}" for p in posiciones]
        return "\n".join(lineas if posiciones else lineas + ["Sin posiciones abiertas"])

    async def comando(self, texto):
        if texto == "/parar":
            self.pausado = True
            await self.avisar("⏸ En pausa: no abro más. Lo que ya está abierto sigue con su stop y objetivo.")
        elif texto == "/seguir":
            self.pausado = False
            await self.avisar("▶️ Vuelvo a abrir operaciones.")
        elif texto == "/estado":
            try:
                await self.avisar(await self.estado())
            except Exception as e:
                await self.avisar(f"⚠️ No puedo leer la cuenta ({type(e).__name__})")

    async def escuchar(self, token, chat_id):
        url = f"{self.url_telegram}/bot{token}/getUpdates"
        siguiente = -1  # al arrancar se ignoran las órdenes antiguas
        while True:
            try:
                params = {"offset": siguiente, "timeout": 0 if siguiente == -1 else 25}
                async with self.s.get(url, params=params, timeout=aiohttp.ClientTimeout(total=40)) as r:
                    datos = await r.json(content_type=None)
                if not datos.get("ok"):
                    log.warning("Órdenes de Telegram: %s", datos.get("description"))
                    await asyncio.sleep(10)
                    continue
                nuevos = datos["result"]
                if siguiente == -1:
                    siguiente = nuevos[-1]["update_id"] + 1 if nuevos else 0
                    continue
                for u in nuevos:
                    siguiente = u["update_id"] + 1
                    m = u.get("message") or {}
                    if str(m.get("chat", {}).get("id")) == chat_id:  # solo tu chat
                        await self.comando((m.get("text") or "").strip().lower().split("@")[0])
                await asyncio.sleep(1)
            except Exception as e:
                log.warning("Órdenes de Telegram: %s", type(e).__name__)
                await asyncio.sleep(10)
