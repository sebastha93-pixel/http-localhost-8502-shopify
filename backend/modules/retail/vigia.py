"""El vigía del POS: cada mañana, un correo con lo que no cuadra.

POR QUÉ EXISTE. Dos cosas pasaron sin que nadie se enterara a tiempo:

* **Noviembre de 2026, POS × Siigo.** Notas crédito hechas a mano en Siigo
  sobre facturas de tienda (el POS no las conocía), una prenda acreditada DOS
  veces (ARRT-576: NC-1-7766 a mano + NC-1-7797 del POS) y facturas de tienda
  que no salieron del POS. Se descubrió a fin de mes, cuadrando a mano.
* **Los lanzamientos del 23-nov no salían en la caja.** 17 referencias se
  crearon en Siigo con existencia SÓLO en la bodega MELONN. El POS muestra lo
  que la bodega DE LA TIENDA tiene en Siigo; sin el traslado allá, la prenda
  está colgada en la tienda y la cajera no la encuentra.

Las dos se ven desde los datos el mismo día. Esto las mira cada mañana y, si
hay algo, escribe; si no hay nada, no manda correo.

    python -m backend.modules.retail.vigia            # sólo mirar, no envía

LO QUE REVISA
  Catálogo (lista de productos de Siigo):
    1. Referencias nuevas con existencia fuera de las tiendas y en CERO en
       todas las bodegas de tienda → falta el traslado en Siigo.
    2. Referencias nuevas sin precio en Siigo (la caja toma el de la tienda en
       línea, pero la ficha de Siigo está incompleta).
    3. Lo que la última sincronización dejó FUERA del POS teniendo existencia.
    4. La sincronización con Siigo que falló o dejó de correr.
  POS × Siigo (documentos creados AYER en Siigo):
    5. Notas crédito sobre facturas de tienda que el POS no hizo.
    6. Facturas de tienda que el POS no hizo.
    7. Facturas con más unidades acreditadas que vendidas (doble crédito),
       contando TODAS sus notas, no sólo las de ayer.
    8. Ventas del POS de hace más de un día que siguen sin factura aceptada.

Lo puro (1, 2, 5, 6, 7) no toca red ni base, para probarlo sin ellas.
"""
from __future__ import annotations

import html as _html
import logging
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, Optional

from sqlalchemy import create_engine, text

from backend.modules.retail.catalogo_desde_siigo import (
    _nombre_limpio,
    _precio_propio,
    precios_por_referencia,
    ref_talla,
)
from backend.modules.retail.infrastructure.persistencia.unidad_de_trabajo import (
    normalizar_url,
)
from backend.modules.retail.infrastructure.siigo.acreditado_en_siigo import (
    acreditado_por_codigo,
    es_del_pos,
    nombres,
)

log = logging.getLogger("retail.vigia")

__all__ = ["lanzamientos_sin_tiendas", "nuevas_sin_precio", "documentos_fuera_del_pos",
           "acreditadas_de_mas", "revisar", "armar_correo", "enviar_la_de_ayer",
           "destinatarios", "TIPO", "HORA_DE_ENVIO", "DIAS_NUEVA"]

TIPO = "vigia_pos"
HORA_DE_ENVIO = int(os.environ.get("RETAIL_VIGIA_HORA", 7))
#  «Nueva» = creada en Siigo en los últimos 45 días. Una referencia vieja que
#  sólo queda en Melonn es una decisión (la tienda ya no la lleva), no un olvido.
DIAS_NUEVA = 45
#  Cuánto hacia atrás se juntan las notas crédito para sumar lo acreditado de
#  una factura. Un cambio se acepta hasta 30 días; 90 deja margen.
DIAS_NOTAS = 90
_BOGOTA = timezone(timedelta(hours=-5))


def destinatarios() -> List[str]:
    """`RETAIL_VIGIA_PARA`; si no está, los mismos del aviso de inventario."""
    crudo = (os.environ.get("RETAIL_VIGIA_PARA")
             or os.environ.get("RETAIL_ALERTA_INVENTARIO_PARA") or "")
    return [c.strip() for c in crudo.split(",") if "@" in c]


def _creado(doc: dict) -> str:
    """`AAAA-MM-DD` de creación en Siigo (viene en hora de Colombia)."""
    return str((doc.get("metadata") or {}).get("created") or "")[:10]


# ── 1 y 2. Catálogo ─────────────────────────────────────────────────────────

def _por_referencia(productos: Iterable[dict]) -> Dict[str, List[dict]]:
    refs: Dict[str, List[dict]] = {}
    for p in productos:
        if not p.get("stock_control"):
            continue
        ref, talla = ref_talla((p.get("code") or "").strip())
        if ref and talla:
            refs.setdefault(ref, []).append(p)
    return refs


def lanzamientos_sin_tiendas(productos: List[dict], bodegas_tienda: Iterable[int],
                             *, desde: str) -> List[dict]:
    """Referencias creadas desde `desde` con existencia en alguna bodega que no
    es de tienda y en CERO en todas las de tienda.

    La fecha de la referencia es la de su talla MÁS VIEJA: una talla nueva de
    una referencia de siempre no la vuelve lanzamiento.
    """
    tiendas = {int(b) for b in bodegas_tienda}
    salida = []
    for ref, ps in _por_referencia(productos).items():
        creada = min((_creado(p) for p in ps), default="")
        if not creada or creada < desde:
            continue
        en_tiendas, fuera = 0.0, {}
        for p in ps:
            for w in p.get("warehouses") or []:
                q = float(w.get("quantity") or 0)
                if q <= 0:
                    continue
                if w.get("id") in tiendas:
                    en_tiendas += q
                else:
                    nombre = str(w.get("name") or w.get("id"))
                    fuera[nombre] = fuera.get(nombre, 0) + int(q)
        if en_tiendas == 0 and fuera:
            p0 = ps[0]
            salida.append({
                "referencia": ref, "creada": creada,
                "prenda": _nombre_limpio(p0, p0.get("code") or ""),
                "unidades": sum(fuera.values()), "bodegas": fuera})
    return sorted(salida, key=lambda d: (d["creada"], d["referencia"]))


def nuevas_sin_precio(productos: List[dict], *, desde: str) -> List[dict]:
    """Referencias creadas desde `desde`, con existencia en algún lado, a las
    que NINGUNA talla les da un precio útil en Siigo."""
    con_precio = precios_por_referencia(productos)
    salida = []
    for ref, ps in _por_referencia(productos).items():
        creada = min((_creado(p) for p in ps), default="")
        if not creada or creada < desde or ref in con_precio:
            continue
        if any(_precio_propio(p) for p in ps):
            continue     # dos precios distintos entre tallas: no es «sin precio»
        unidades = sum(int(float(w.get("quantity") or 0)) for p in ps
                       for w in (p.get("warehouses") or [])
                       if float(w.get("quantity") or 0) > 0)
        if unidades <= 0:
            continue
        p0 = ps[0]
        salida.append({"referencia": ref, "creada": creada, "unidades": unidades,
                       "prenda": _nombre_limpio(p0, p0.get("code") or "")})
    return sorted(salida, key=lambda d: (d["creada"], d["referencia"]))


# ── 5, 6 y 7. Documentos de Siigo ───────────────────────────────────────────

def _comprobante(factura: Optional[dict]) -> Optional[int]:
    try:
        return int(((factura or {}).get("document") or {}).get("id"))
    except (TypeError, ValueError):
        return None


def _factura_id(nota: dict) -> Optional[str]:
    f = nota.get("invoice")
    return str(f.get("id")) if isinstance(f, dict) and f.get("id") else None


def _nombre_factura(f: Optional[dict], respaldo: str = "") -> str:
    if f and f.get("prefix") and f.get("number") is not None:
        return f"{f['prefix']}-{f['number']}"
    return str((f or {}).get("name") or respaldo)


def documentos_fuera_del_pos(*, facturas_del_dia: List[dict], notas_del_dia: List[dict],
                             facturas_por_id: Dict[str, dict],
                             comprobantes_tienda: Dict[int, str],
                             externos_pos: Iterable[str],
                             notas_pos: Iterable[str]) -> Dict[str, List[dict]]:
    """Lo que se hizo en Siigo, en comprobantes de tienda, sin pasar por el POS.

    `externos_pos`: ids de Siigo de los documentos que emitió el POS.
    `notas_pos`: números de nota crédito que el POS conoce («NC-1-7797»).
    """
    externos, conocidas = set(externos_pos), {str(n) for n in notas_pos if n}
    facturas = [{
        "factura": _nombre_factura(f), "tienda": comprobantes_tienda[_comprobante(f)],
        "fecha": str(f.get("date") or ""), "total": float(f.get("total") or 0),
        "estado_dian": str((f.get("stamp") or {}).get("status") or "")}
        for f in facturas_del_dia
        if _comprobante(f) in comprobantes_tienda and str(f.get("id")) not in externos]
    notas = []
    for n in notas_del_dia:
        if es_del_pos(n) or str(n.get("name") or "") in conocidas \
                or str(n.get("id") or "") in externos:
            continue
        f = facturas_por_id.get(_factura_id(n) or "")
        if _comprobante(f) not in comprobantes_tienda:
            continue     # notas sobre facturas web o de mayoristas: no son de la caja
        obs = str(n.get("observations") or "")
        notas.append({
            "nota": str(n.get("name") or n.get("id")),
            "factura": _nombre_factura(f, (n.get("invoice") or {}).get("name", "")),
            "tienda": comprobantes_tienda[_comprobante(f)],
            "total": float(n.get("total") or 0),
            "origen": "Postventa" if obs.lower().startswith("postventa") else "a mano en Siigo"})
    return {"facturas": facturas, "notas": notas}


def acreditadas_de_mas(*, notas: List[dict], facturas_por_id: Dict[str, dict],
                       tocadas: Iterable[str]) -> List[dict]:
    """Facturas con algún código acreditado más veces de las que se vendió.

    `notas`: TODAS las notas de la ventana, no sólo las del día: el doble
    crédito de ARRT-576 eran una nota del 23 y otra del 26.
    """
    salida = []
    for fid in sorted(set(tocadas)):
        f = facturas_por_id.get(fid)
        if not f:
            continue
        vendidas: Dict[str, int] = {}
        for it in f.get("items") or []:
            codigo = str(it.get("code") or "").strip().upper()
            vendidas[codigo] = vendidas.get(codigo, 0) + int(round(float(it.get("quantity") or 0)))
        acreditadas = acreditado_por_codigo(notas, factura_id=fid)
        de_mas = {c: (vendidas.get(c, 0), n) for c, n in acreditadas.items()
                  if n > vendidas.get(c, 0)}
        if de_mas:
            salida.append({"factura": _nombre_factura(f),
                           "codigos": de_mas,
                           "notas": nombres(notas, factura_id=fid)})
    return salida


# ── Lo que lee de afuera ────────────────────────────────────────────────────

def _todas(ruta: str, desde: str, max_paginas: int = 60) -> List[dict]:
    """Paginado COMPLETO o nada: decir «no hubo» sin haber mirado todo es
    justo lo que el vigía tiene que evitar."""
    from backend.services.siigo import siigo_get

    filas: List[dict] = []
    for pagina in range(1, max_paginas + 1):
        if pagina > 1:
            time.sleep(0.4)
        r = siigo_get(ruta, {"created_start": desde, "page": pagina, "page_size": 100})
        lote = (r.get("results") or []) if isinstance(r, dict) else []
        filas += lote
        if len(lote) < 100:
            return filas
    raise RuntimeError(f"{ruta}: más de {max_paginas} páginas desde {desde}")


def leer_siigo(dia: date) -> dict:
    """Facturas y notas creadas `dia`, las notas de la ventana y el detalle de
    cada factura que esas notas tocan."""
    from backend.services.siigo import siigo_get

    notas = _todas("/credit-notes", (dia - timedelta(days=DIAS_NOTAS)).isoformat())
    facturas_del_dia = [f for f in _todas("/invoices", dia.isoformat())
                        if _creado(f) == dia.isoformat()]
    notas_del_dia = [n for n in notas if _creado(n) == dia.isoformat()]
    por_id = {str(f["id"]): f for f in facturas_del_dia if f.get("id")}
    for fid in {_factura_id(n) for n in notas_del_dia} - set(por_id) - {None}:
        time.sleep(0.4)
        por_id[fid] = siigo_get(f"/invoices/{fid}", {})
    return {"notas": notas, "notas_del_dia": notas_del_dia,
            "facturas_del_dia": facturas_del_dia, "facturas_por_id": por_id}


def _ventas_sin_factura(c, antes_de: datetime) -> List[dict]:
    return [dict(r) for r in c.execute(text("""
        SELECT v.numero AS venta, t.nombre AS tienda, v.estado_fiscal AS estado,
               to_char(v.cerrada_en AT TIME ZONE 'America/Bogota', 'YYYY-MM-DD HH24:MI') AS cerrada,
               v.total / 100 AS total
          FROM retail.ventas v
          LEFT JOIN retail.tiendas t ON t.id = v.tienda_id
         WHERE v.estado = 'cerrada' AND v.origen <> 'siigo_pos'
           AND v.estado_fiscal IN ('pendiente','enviando','rechazado','fallido','discrepante')
           AND v.cerrada_en < :antes
         ORDER BY v.cerrada_en
         LIMIT 50
    """), {"antes": antes_de}).mappings()]


def revisar(c, dia: date, *, productos: List[dict], siigo: dict,
            sincronizacion: Optional[dict] = None,
            ahora: Optional[datetime] = None) -> dict:
    """Todas las revisiones. `c`: conexión a la base del POS."""
    ahora = ahora or datetime.now(timezone.utc)
    bodegas = {int(r[0]): r[1] for r in c.execute(text("""
        SELECT siigo_bodega_id, tienda_id FROM retail.ubicaciones
         WHERE tipo = 'tienda' AND siigo_bodega_id IS NOT NULL""")).all()}
    comprobantes = {int(r[0]): r[1] for r in c.execute(text("""
        SELECT DISTINCT c.siigo_documento_id, t.nombre FROM retail.cajas c
          JOIN retail.tiendas t ON t.id = c.tienda_id
         WHERE c.siigo_documento_id IS NOT NULL""")).all()}
    externos = {r[0] for r in c.execute(text("""
        SELECT documento_externo_id FROM retail.documentos_fiscales
         WHERE documento_externo_id IS NOT NULL""")).all()}
    notas_pos = {r[0] for r in c.execute(text("""
        SELECT numero FROM retail.documentos_fiscales WHERE numero IS NOT NULL
        UNION SELECT nota_credito_numero FROM retail.devoluciones
         WHERE nota_credito_numero IS NOT NULL""")).all()}

    desde = (dia - timedelta(days=DIAS_NUEVA)).isoformat()
    fuera_pos = documentos_fuera_del_pos(
        facturas_del_dia=siigo["facturas_del_dia"], notas_del_dia=siigo["notas_del_dia"],
        facturas_por_id=siigo["facturas_por_id"], comprobantes_tienda=comprobantes,
        externos_pos=externos, notas_pos=notas_pos)
    sinc = sincronizacion or {}
    falla_sinc = None
    if sinc:
        corrio = sinc.get("corrio_en_dt")
        if sinc.get("ok") is False:
            falla_sinc = f"La última sincronización falló: {sinc.get('error')}"
        elif corrio and ahora - corrio > timedelta(hours=1):
            falla_sinc = f"La sincronización no corre desde {corrio.astimezone(_BOGOTA):%d/%m %H:%M}"
    return {
        "dia": dia,
        "lanzamientos": lanzamientos_sin_tiendas(productos, bodegas, desde=desde),
        "sin_precio": nuevas_sin_precio(productos, desde=desde),
        "fuera_del_pos": {t: p for t, p in (sinc.get("fuera") or {}).items() if p},
        "sincronizacion": falla_sinc,
        "notas_a_mano": fuera_pos["notas"],
        "facturas_a_mano": fuera_pos["facturas"],
        "de_mas": acreditadas_de_mas(
            notas=siigo["notas"], facturas_por_id=siigo["facturas_por_id"],
            tocadas={_factura_id(n) for n in siigo["notas_del_dia"]} - {None}),
        "sin_factura": _ventas_sin_factura(c, ahora - timedelta(days=1)),
    }


def casos(r: dict) -> int:
    return (len(r["lanzamientos"]) + len(r["sin_precio"]) + len(r["fuera_del_pos"])
            + (1 if r["sincronizacion"] else 0) + len(r["notas_a_mano"])
            + len(r["facturas_a_mano"]) + len(r["de_mas"]) + len(r["sin_factura"]))


# ── El correo ───────────────────────────────────────────────────────────────

def _pesos(v) -> str:
    return "$" + f"{float(v):,.0f}".replace(",", ".")


def _tabla(cabeza: List[str], filas: List[List]) -> str:
    e = _html.escape
    th = "".join(f'<th style="padding:5px 9px;text-align:left;border-bottom:2px solid #222">{e(t)}</th>'
                 for t in cabeza)
    tr = "".join("<tr>" + "".join(
        f'<td style="padding:5px 9px;border-bottom:1px solid #eee">{e(str(v))}</td>' for v in f)
        + "</tr>" for f in filas)
    return f'<table style="border-collapse:collapse;font-size:13px"><thead><tr>{th}</tr></thead><tbody>{tr}</tbody></table>'


def armar_correo(r: dict) -> tuple:
    """(asunto, html, texto)."""
    fecha = f"{r['dia']:%d/%m/%Y}"
    n = casos(r)
    asunto = f"POS · vigía del {fecha}: {n} cosa{'s' if n != 1 else ''} por revisar"
    secciones: List[tuple] = []    # (título, explicación, tabla html, líneas de texto)

    if r["lanzamientos"]:
        secciones.append((
            "Lanzamientos que NO salen en la caja de ninguna tienda",
            "Cada caja muestra lo que SU bodega tiene en Siigo (Arrayanes, Florida, "
            "Feria). Estas referencias están en cero en las tres: aunque la prenda "
            "esté colgada en la tienda, la caja no la encuentra. Hay que cargarlas "
            "en Siigo a la bodega de cada tienda (traslado o entrada); salen en la "
            "caja a los 10 minutos.",
            _tabla(["Referencia", "Prenda", "Creada en Siigo", "Unidades",
                    "Única bodega de Siigo donde están"],
                   [[d["referencia"], d["prenda"], d["creada"], d["unidades"],
                     ", ".join(f"{b} {q}" for b, q in d["bodegas"].items())]
                    for d in r["lanzamientos"]]),
            [f"- {d['referencia']} {d['prenda']} · {d['unidades']} und en Siigo, ninguna en la bodega de una tienda"
             for d in r["lanzamientos"]]))
    if r["sin_precio"]:
        secciones.append((
            "Referencias nuevas sin precio en Siigo",
            "La caja usa el precio de la tienda en línea, pero la ficha de Siigo "
            "está en $0: hay que ponerle el precio allá.",
            _tabla(["Referencia", "Prenda", "Creada", "Unidades"],
                   [[d["referencia"], d["prenda"], d["creada"], d["unidades"]]
                    for d in r["sin_precio"]]),
            [f"- {d['referencia']} {d['prenda']} sin precio" for d in r["sin_precio"]]))
    if r["fuera_del_pos"]:
        filas = [[t, p] for t, ps in r["fuera_del_pos"].items() for p in ps]
        secciones.append((
            "Prendas con existencia en la tienda que no entraron a la caja",
            "Siigo las tiene en la bodega de la tienda pero les falta algo (precio, "
            "código de talla) para poder venderlas.",
            _tabla(["Tienda", "Problema"], filas), [f"- {t}: {p}" for t, p in filas]))
    if r["sincronizacion"]:
        secciones.append(("La caja no se está actualizando con Siigo",
                          r["sincronizacion"] + ". Lo que entre a Siigo no llega a la caja.",
                          "", [f"- {r['sincronizacion']}"]))
    if r["notas_a_mano"]:
        secciones.append((
            "Notas crédito sobre facturas de tienda hechas FUERA del POS",
            "Las devoluciones de tienda se hacen sólo en el POS. Una nota hecha en "
            "Siigo no la ve la caja: la venta neta no cuadra y la misma prenda se "
            "puede acreditar dos veces.",
            _tabla(["Nota", "Factura", "Tienda", "Valor", "Hecha en"],
                   [[d["nota"], d["factura"], d["tienda"], _pesos(d["total"]), d["origen"]]
                    for d in r["notas_a_mano"]]),
            [f"- {d['nota']} sobre {d['factura']} ({d['tienda']}) {_pesos(d['total'])} · {d['origen']}"
             for d in r["notas_a_mano"]]))
    if r["facturas_a_mano"]:
        secciones.append((
            "Facturas de tienda hechas FUERA del POS",
            "Salieron con el comprobante de una tienda pero el POS no las emitió: "
            "no están en el panel ni en el cierre de caja.",
            _tabla(["Factura", "Tienda", "Fecha", "Valor", "Estado DIAN"],
                   [[d["factura"], d["tienda"], d["fecha"], _pesos(d["total"]), d["estado_dian"]]
                    for d in r["facturas_a_mano"]]),
            [f"- {d['factura']} ({d['tienda']}) {_pesos(d['total'])} · {d['estado_dian']}"
             for d in r["facturas_a_mano"]]))
    if r["de_mas"]:
        filas = [[d["factura"], cod, vend, acr, ", ".join(d["notas"])]
                 for d in r["de_mas"] for cod, (vend, acr) in d["codigos"].items()]
        secciones.append((
            "Facturas con prendas acreditadas DE MÁS (doble crédito)",
            "Se devolvió en notas crédito más de lo que se vendió. Contabilidad "
            "debe reversar la nota que sobra y revisar si el saldo ya se gastó.",
            _tabla(["Factura", "Código", "Vendidas", "Acreditadas", "Notas"], filas),
            [f"- {f[0]} · {f[1]}: vendidas {f[2]}, acreditadas {f[3]} ({f[4]})" for f in filas]))
    if r["sin_factura"]:
        secciones.append((
            "Ventas del POS de hace más de un día sin factura aceptada",
            "Están cobradas pero Siigo no las tiene: no suman en Siigo hasta que salgan.",
            _tabla(["Venta", "Tienda", "Estado", "Cobrada", "Valor"],
                   [[d["venta"], d["tienda"] or "", d["estado"], d["cerrada"], _pesos(d["total"])]
                    for d in r["sin_factura"]]),
            [f"- {d['venta']} ({d['tienda']}) {d['estado']} · {d['cerrada']}"
             for d in r["sin_factura"]]))

    e = _html.escape
    cuerpo = "".join(
        f'<h3 style="margin:22px 0 6px">{e(t)}</h3><p style="margin:0 0 8px;color:#444">{e(x)}</p>{tb}'
        for t, x, tb, _ in secciones)
    html = f"""<div style="font-family:system-ui,Arial,sans-serif;font-size:14px;color:#222">
  <p>Revisión automática del POS contra Siigo. Documentos de Siigo del {fecha};
  catálogo y ventas pendientes, al momento de enviar.</p>{cuerpo}
  <p style="color:#666;font-size:12px;margin-top:24px">Aviso automático del POS de
  MALE DENIM. Sale cada mañana sólo si hay algo que revisar.</p></div>"""
    texto = "\n".join([asunto, ""] + [ln for t, _, _, lns in secciones for ln in [t] + lns + [""]])
    return asunto, html, texto


# ── Enviar ──────────────────────────────────────────────────────────────────

def enviar_la_de_ayer(url: str, *, ahora: Optional[datetime] = None,
                      enviar: Optional[Callable] = None,
                      productos: Optional[List[dict]] = None,
                      leer: Callable[[date], dict] = leer_siigo,
                      sincronizacion: Optional[dict] = None) -> dict:
    """Manda el vigía de ayer si toca. Una vez por día (candado en
    `retail.alertas_enviadas`); si el correo no sale, se reintenta."""
    ahora_bog = (ahora or datetime.now(timezone.utc)).astimezone(_BOGOTA)
    if ahora_bog.hour < HORA_DE_ENVIO:
        return {"enviado": False, "motivo": "todavía no es la hora"}
    para = destinatarios()
    if not para:
        return {"enviado": False, "motivo": "sin destinatarios configurados"}
    dia = ahora_bog.date() - timedelta(days=1)

    motor = create_engine(normalizar_url(url), future=True)
    try:
        with motor.connect() as c:
            # Mirar antes de leer Siigo: ya enviado = cero peticiones.
            if c.execute(text("SELECT 1 FROM retail.alertas_enviadas WHERE tipo = :t AND fecha = :f"),
                         {"t": TIPO, "f": dia}).first():
                return {"enviado": False, "motivo": "ya se había enviado"}
            if productos is None:
                from backend.modules.retail.catalogo_desde_siigo import _traer_productos
                productos = _traer_productos()
            r = revisar(c, dia, productos=productos, siigo=leer(dia),
                        sincronizacion=sincronizacion, ahora=ahora_bog)
        with motor.begin() as c:
            mio = c.execute(text("""
                INSERT INTO retail.alertas_enviadas (tipo, fecha, destinatarios)
                VALUES (:t, :f, :d) ON CONFLICT DO NOTHING RETURNING 1
            """), {"t": TIPO, "f": dia, "d": ", ".join(para)}).first()
            if mio is None:
                return {"enviado": False, "motivo": "ya se había enviado"}
            n = casos(r)
            if not n:
                c.execute(text("UPDATE retail.alertas_enviadas SET resultado = 'sin casos' "
                               "WHERE tipo = :t AND fecha = :f"), {"t": TIPO, "f": dia})
                return {"enviado": False, "motivo": "sin casos", "dia": str(dia)}
            if enviar is None:
                from backend.services import correo
                enviar = lambda **kw: correo.enviar(**kw)       # noqa: E731
            asunto, html, texto = armar_correo(r)
            resultados = [enviar(para=p, asunto=asunto, html=html, texto=texto) for p in para]
            bien = [x for x in resultados if x.get("ok")]
            if not bien:
                raise RuntimeError(f"el correo no salió: {resultados[0].get('error')}")
            c.execute(text("""
                UPDATE retail.alertas_enviadas SET casos = :n, resultado = :r
                 WHERE tipo = :t AND fecha = :f
            """), {"t": TIPO, "f": dia, "n": n, "r": f"enviado a {len(bien)} de {len(para)}"})
            log.info("[retail-vigia] %s: %d casos a %d destinatarios", dia, n, len(bien))
            return {"enviado": True, "dia": str(dia), "casos": n, "destinatarios": len(bien)}
    finally:
        motor.dispose()


def main(argv: List[str]) -> int:
    url = os.environ.get("RETAIL_DATABASE_URL", "").strip()
    if not url:
        print("Falta RETAIL_DATABASE_URL.", file=sys.stderr)
        return 2
    dia = datetime.strptime(argv[0], "%Y-%m-%d").date() if argv else (
        datetime.now(_BOGOTA).date() - timedelta(days=1))
    from backend.modules.retail.catalogo_desde_siigo import _traer_productos
    motor = create_engine(normalizar_url(url), future=True)
    try:
        with motor.connect() as c:
            r = revisar(c, dia, productos=_traer_productos(), siigo=leer_siigo(dia))
    finally:
        motor.dispose()
    print("\n" + armar_correo(r)[2] + "\n  (No se envía nada desde aquí.)\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
