"""El vigía: lo puro, sin base y sin red.

Los casos salieron de producción: los lanzamientos del 23-nov-2026 que sólo
tenían existencia en MELONN, y la factura ARRT-576 acreditada dos veces.
"""
from __future__ import annotations

from backend.modules.retail.vigia import (
    acreditadas_de_mas,
    documentos_fuera_del_pos,
    lanzamientos_sin_tiendas,
    nuevas_sin_precio,
)

TIENDAS = {37, 48, 4091}


def _p(code, creada="2026-11-23", precio=149900, **bodegas):
    nombres = {"melonn": (32, "MELONN"), "arrayanes": (37, "Arrayanes"),
               "florida": (48, "Florida"), "feria": (4091, "Feria")}
    return {"code": code, "name": f"{code} JEAN WIDE LEG", "stock_control": True,
            "tax_included": True, "metadata": {"created": f"{creada}T10:00:00.0"},
            "prices": [{"price_list": [{"value": precio}]}],
            "warehouses": [{"id": nombres[b][0], "name": nombres[b][1], "quantity": q}
                           for b, q in bodegas.items()]}


# ── Lanzamientos que no llegaron a las tiendas ──────────────────────────────

def test_el_lanzamiento_solo_en_melonn_se_avisa():
    """16626-1: 221 unidades en MELONN, cero en tiendas, y la caja no lo veía."""
    r = lanzamientos_sin_tiendas(
        [_p("16626-1T6", melonn=30), _p("16626-1T8", melonn=40)],
        TIENDAS, desde="2026-10-15")
    assert [(d["referencia"], d["unidades"], d["bodegas"]) for d in r] == [
        ("16626-1", 70, {"MELONN": 70})]


def test_con_UNA_talla_en_una_tienda_ya_no_es_caso():
    r = lanzamientos_sin_tiendas(
        [_p("26630-1T6", melonn=30), _p("26630-1T8", melonn=10, florida=2)],
        TIENDAS, desde="2026-10-15")
    assert r == []


def test_una_referencia_VIEJA_que_solo_queda_en_melonn_no_es_lanzamiento():
    """La tienda dejó de llevarla: decisión, no olvido."""
    r = lanzamientos_sin_tiendas([_p("12345-1T6", creada="2026-03-01", melonn=5)],
                                 TIENDAS, desde="2026-10-15")
    assert r == []


def test_una_talla_nueva_de_una_referencia_vieja_no_la_vuelve_lanzamiento():
    r = lanzamientos_sin_tiendas(
        [_p("12345-1T6", creada="2026-03-01"), _p("12345-1T16", melonn=5)],
        TIENDAS, desde="2026-10-15")
    assert r == []


def test_sin_existencia_en_ningun_lado_no_se_avisa():
    assert lanzamientos_sin_tiendas([_p("16626-1T6")], TIENDAS, desde="2026-10-15") == []


def test_lo_que_no_controla_inventario_no_cuenta():
    p = _p("16626-1T6", melonn=30)
    p["stock_control"] = False
    assert lanzamientos_sin_tiendas([p], TIENDAS, desde="2026-10-15") == []


# ── Sin precio en Siigo ─────────────────────────────────────────────────────

def test_referencia_nueva_en_cero_pesos_se_avisa():
    """16627-1: todas las tallas en $0 en Siigo."""
    r = nuevas_sin_precio([_p("16627-1T6", precio=0, melonn=3),
                           _p("16627-1T8", precio=0, melonn=2)], desde="2026-10-15")
    assert [(d["referencia"], d["unidades"]) for d in r] == [("16627-1", 5)]


def test_si_otra_talla_tiene_precio_no_es_caso():
    """La caja ya toma el de la otra talla: la referencia tiene precio."""
    r = nuevas_sin_precio([_p("16627-1T6", precio=0, melonn=3),
                           _p("16627-1T8", melonn=2)], desde="2026-10-15")
    assert r == []


def test_precio_marcado_sin_iva_cuenta_como_sin_precio():
    p = _p("16627-1T6", melonn=3)
    p["tax_included"] = False
    assert [d["referencia"] for d in nuevas_sin_precio([p], desde="2026-10-15")] == ["16627-1"]


# ── Documentos hechos fuera del POS ─────────────────────────────────────────

COMPROBANTES = {80107: "Arrayanes", 80108: "Florida"}
ARRT_576 = {"id": "f-576", "document": {"id": 80107}, "prefix": "ARRT", "number": 576,
            "date": "2026-11-20", "total": 149900,
            "items": [{"code": "15615-1T10", "quantity": 1}]}
WEB = {"id": "f-web", "document": {"id": 11810}, "prefix": "FE", "number": 70572,
       "items": [{"code": "26630-1T8", "quantity": 1}]}


def _nc(nombre, factura, obs="", codigo="15615-1T10", cantidad=1, total=149900,
        creada="2026-11-23"):
    return {"id": f"id-{nombre}", "name": nombre, "observations": obs,
            "invoice": {"id": factura["id"], "name": "FV-13-576"}, "total": total,
            "metadata": {"created": f"{creada}T09:00:00"},
            "items": [{"code": codigo, "quantity": cantidad}]}


def _fuera(facturas=(), notas=(), externos=(), notas_pos=()):
    return documentos_fuera_del_pos(
        facturas_del_dia=list(facturas), notas_del_dia=list(notas),
        facturas_por_id={"f-576": ARRT_576, "f-web": WEB},
        comprobantes_tienda=COMPROBANTES, externos_pos=externos, notas_pos=notas_pos)


def test_la_nota_a_mano_sobre_una_factura_de_tienda_se_avisa():
    """NC-1-7766: hecha en Siigo sobre ARRT-576, sin pasar por la caja."""
    r = _fuera(notas=[_nc("NC-1-7766", ARRT_576, obs="Anticipo")])
    assert r["notas"] == [{"nota": "NC-1-7766", "factura": "ARRT-576", "tienda": "Arrayanes",
                           "total": 149900.0, "origen": "a mano en Siigo"}]


def test_la_nota_del_POS_no_se_avisa_ni_por_marca_ni_por_numero():
    r = _fuera(notas=[_nc("NC-1-7797", ARRT_576, obs="POS CAMBIO FLPOS-1"),
                      _nc("NC-1-7798", ARRT_576)], notas_pos={"NC-1-7798"})
    assert r["notas"] == []


def test_las_notas_sobre_facturas_WEB_no_son_de_la_caja():
    """Postventa y contabilidad hacen notas sobre facturas FE: es lo normal."""
    assert _fuera(notas=[_nc("NC-1-9000", WEB, codigo="26630-1T8")])["notas"] == []


def test_la_de_postventa_sobre_factura_de_tienda_dice_de_donde_vino():
    r = _fuera(notas=[_nc("NC-1-9001", ARRT_576, obs="Postventa — anula ítems de ARRT-576")])
    assert r["notas"][0]["origen"] == "Postventa"


def test_la_factura_de_tienda_que_el_POS_no_emitio_se_avisa():
    """ARRT-722: hecha a mano con el comprobante de Arrayanes."""
    a_mano = {**ARRT_576, "id": "f-722", "number": 722, "total": 262350,
              "stamp": {"status": "Draft"}}
    r = _fuera(facturas=[ARRT_576, a_mano, WEB], externos={"f-576"})
    assert [(d["factura"], d["estado_dian"]) for d in r["facturas"]] == [("ARRT-722", "Draft")]


# ── Doble crédito ───────────────────────────────────────────────────────────

def test_ARRT_576_acreditada_dos_veces_se_avisa_aunque_las_notas_sean_de_dias_distintos():
    notas = [_nc("NC-1-7766", ARRT_576, creada="2026-11-23"),
             _nc("NC-1-7797", ARRT_576, obs="POS CAMBIO", creada="2026-11-26")]
    r = acreditadas_de_mas(notas=notas, facturas_por_id={"f-576": ARRT_576},
                           tocadas={"f-576"})
    assert r == [{"factura": "ARRT-576", "codigos": {"15615-1T10": (1, 2)},
                  "notas": ["NC-1-7766", "NC-1-7797"]}]


def test_acreditar_lo_vendido_no_es_caso():
    r = acreditadas_de_mas(notas=[_nc("NC-1-7797", ARRT_576)],
                           facturas_por_id={"f-576": ARRT_576}, tocadas={"f-576"})
    assert r == []


def test_acreditar_un_codigo_que_la_factura_no_vendio_es_caso():
    r = acreditadas_de_mas(notas=[_nc("NC-1-1", ARRT_576, codigo="99999-1T6")],
                           facturas_por_id={"f-576": ARRT_576}, tocadas={"f-576"})
    assert r[0]["codigos"] == {"99999-1T6": (0, 1)}
