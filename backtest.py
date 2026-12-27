"""Prueba la señal de retoque con velas pasadas (misma lógica que los avisos)."""
from estrategia import beneficio_riesgo, retoques


def simular(velas, cfg, comision_pct=0.05):
    """Operaciones cerradas: entra en cada señal y sale en el stop o en el objetivo."""
    ops = []
    for x in retoques(velas, cfg):
        d = 1 if x["lado"] == "LONG" else -1
        entrada, stop, objetivo = x["entrada"], x["stop"], x["objetivo"]
        rb = beneficio_riesgo(x, entrada)
        if rb is None or rb < cfg.min_rb:
            continue
        # al toque, el stop puede saltar en la misma vela; con confirmación se entra al cierre
        for j in range(x["i"] + 1 if cfg.confirmar else x["i"], len(velas)):
            k = velas[j]
            if d * (k["low" if d == 1 else "high"] - stop) <= 0:
                # si la vela ya abre más allá del stop, se sale peor
                salida = d * min(d * k["open"], d * stop) if j > x["i"] else stop
                break
            # en la vela del toque no se sabe el orden, así que no se da el objetivo
            if j > x["i"] and d * (k["high" if d == 1 else "low"] - objetivo) >= 0:
                salida = objetivo
                break
        else:
            continue  # sigue abierta: no se cuenta
        coste = (entrada + salida) * comision_pct / 100
        r = (d * (salida - entrada) - coste) / (d * (entrada - stop))
        ops.append(dict(lado=x["lado"], calidad=x["calidad"], r=r, time=x["time"]))
    return ops


def _linea(ops):
    n = len(ops)
    aciertos = sum(o["r"] > 0 for o in ops)
    return f"{n} op · {100 * aciertos / n:.0f}% aciertos · media {sum(o['r'] for o in ops) / n:+.2f} R"


def resumen(ops, monedas, dias, tf, comision_pct, vuelta_min=1.0, antes=()):
    if not ops:
        return "📊 Prueba histórica: no hubo operaciones cerradas."
    texto = [f"📊 <b>Prueba histórica del 2º toque</b> · {tf}",
             f"{monedas} monedas · ~{dias:.0f} días · comisión {comision_pct}% por lado", "",
             f"Total (vuelta {vuelta_min:.0%}): {_linea(ops)}"]
    ganan = [o["r"] for o in ops if o["r"] > 0]
    pierden = [-o["r"] for o in ops if o["r"] <= 0]
    if ganan and pierden:
        g, p = sum(ganan) / len(ganan), sum(pierden) / len(pierden)
        texto.append(f"Para no perder hacía falta un {100 * p / (g + p):.0f}% de aciertos")
    for lado in ("LONG", "SHORT"):
        sub = [o for o in ops if o["lado"] == lado]
        if sub:
            texto.append(f"{lado}: {_linea(sub)}")
    for n in range(4):
        sub = [o for o in ops if o["calidad"] == n]
        if sub:
            texto.append(f"{'★' * n}{'☆' * (3 - n)}: {_linea(sub)}")
    if antes:
        texto += ["", f"Para comparar (vuelta 100%): {_linea(antes)}"]
    texto += ["", "1 R = lo que arriesgas en cada operación. Si la media no es claramente mayor "
                  "que 0, no uses dinero real. El pasado no garantiza nada."]
    return "\n".join(texto)
