"""Cambiar una prenda comprada ANTES del POS, con su factura de Siigo POS.

Las tiendas facturaron con Siigo POS hasta el 2026-10-08. Esas ventas no están
en el POS y sus clientas van a volver. La factura se busca en Siigo, se trae
como registro —sin mover inventario ni caja— y se le hace el cambio.

La factura de la prueba tiene la FORMA REAL de `GET /invoices` (medida contra
la cuenta el 2026-10-10 con TARR-11451).
"""
from __future__ import annotations

import os

import pytest
import pytest_asyncio

pytest.importorskip("sqlalchemy")
pytest.importorskip("fastapi")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402

URL = os.environ.get("RETAIL_TEST_DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(not URL, reason="Sin RETAIL_TEST_DATABASE_URL")

SESION = "01JQ8X4T5N6P0F1R8S9V0W1X2Y"

FACTURA = {
    "id": "aaaa1111-2222-3333-4444-555566667777",
    "document": {"id": 29192}, "name": "FV-6-11451", "prefix": "TARR",
    "number": 11451, "date": "2026-10-07", "cost_center": 677, "seller": 842,
    "customer": {"id": "c-1", "identification": "1037000111",
                 "name": ["Laura", "Gómez Ríos"], "branch_office": 0},
    "total": 285820.0, "balance": 0.0,
    "items": [
        # Un jean que el POS conoce, con 10 % de descuento.
        {"id": "i1", "code": "26602-1T6", "description": "JEAN FLARE GRIS HUMO",
         "quantity": 1.0, "price": 125966.39,
         "discount": {"percentage": 10.0, "value": 12596.64},
         "taxes": [{"id": 6352, "name": "IVA 19%", "percentage": 19.0,
                    "value": 21540.25}],
         "warehouse": {"id": 37, "name": "Arrayanes"}, "total": 134910.0},
        # Dos de otro, sin descuento.
        {"id": "i2", "code": "95613-1T12", "description": "JEAN WIDE LEG OSCURO",
         "quantity": 2.0, "price": 62983.19,
         "taxes": [{"id": 6352, "value": 23932.62}],
         "warehouse": {"id": 37, "name": "Arrayanes"}, "total": 149900.0},
        # El «genérico» de precio libre: el POS no lo tiene en catálogo.
        {"id": "i3", "code": "101", "description": "GENERICO-", "quantity": 1.0,
         "price": 848.74, "taxes": [{"id": 6352, "value": 161.26}],
         "warehouse": {"id": 37, "name": "Arrayanes"}, "total": 1010.0},
    ],
    "payments": [{"id": 8987, "name": "Datafono Arrayanes", "value": 285820.0}],
    "stamp": {"status": "Accepted", "cufe": "f" * 96},
}
EN_LINEA = {**FACTURA, "id": "bbbb1111-2222-3333-4444-555566667777",
            "document": {"id": 11810}, "name": "FV-1-67700", "prefix": "FE",
            "number": 67700}
# Portal Mayoristas, 2026-10-19: Irma Elena (43083295) fue a cambiar a la
# tienda y la cédula no traía nada. Su factura es FV-3 (prefijo CEFE), con el
# 25 % mayorista en cada línea.
MAYORISTA = {**FACTURA, "id": "cccc1111-2222-3333-4444-555566667777",
             "document": {"id": 27152}, "name": "FV-3-2502", "prefix": "CEFE",
             "number": 2502}


def _p(code, arrayanes=0, florida=0, precio=149900):
    return {"code": code, "name": f"{code} JEAN", "stock_control": True,
            "tax_included": True, "account_group": {"name": "SKINNY"},
            "prices": [{"price_list": [{"value": precio}]}],
            "warehouses": [{"id": 37, "name": "Arrayanes", "quantity": arrayanes},
                           {"id": 48, "name": "Florida", "quantity": florida}],
            "additional_fields": {"barcode": code}}


@pytest_asyncio.fixture()
async def tienda(monkeypatch):
    from backend.core.security import CurrentUser, get_current_user
    from backend.modules.retail.infrastructure.siigo import (
        clientes_siigo, facturas_tienda,
    )
    from backend.modules.retail.interfaces.http import dependencias
    from backend.modules.retail.interfaces.http.router import router
    from backend.modules.retail.migraciones.runner import aplicar, revertir
    from backend.modules.retail.sembrar_tiendas import sembrar
    from backend.modules.retail.sincronizar_inventario import sincronizar

    revertir(URL)
    aplicar(URL)
    sembrar(URL, aplicar=True)
    sincronizar(URL, aplicar=True, precios_de_lista=lambda c: {}, productos=[
        _p("26602-1T6", arrayanes=2, florida=4, precio=129900), _p("95613-1T12", arrayanes=8)])
    os.environ["RETAIL_DATABASE_URL"] = URL
    dependencias.reiniciar()
    monkeypatch.setenv("RETAIL_FISCAL_MODO", "apagado")

    # ── Siigo de mentira ──
    pedidas = []

    def buscar(q, **kw):
        pedidas.append(q)
        if q.replace(".", "") in ("1037000111",):
            return [FACTURA]
        return [FACTURA] if "FV-6-11451" in facturas_tienda.nombres_a_buscar(q) else []
    monkeypatch.setattr(facturas_tienda, "buscar", buscar)
    monkeypatch.setattr(facturas_tienda, "leer", lambda sid: {
        FACTURA["id"]: FACTURA, EN_LINEA["id"]: EN_LINEA,
        MAYORISTA["id"]: MAYORISTA}[sid])
    # Las notas crédito que la CAJA ve en Siigo antes de devolver. Cada prueba
    # puede sembrar las que alguien hizo a mano.
    from backend.modules.retail.infrastructure.siigo import acreditado_en_siigo
    notas_siigo: list = []
    monkeypatch.setattr(acreditado_en_siigo, "notas_de_factura",
                        lambda fid, desde, **kw: [
                            n for n in notas_siigo
                            if (n.get("invoice") or {}).get("id") == fid])
    monkeypatch.setattr(clientes_siigo, "buscar_por_documento", lambda d: {
        "siigo_customer_id": "c-1", "tipo_documento": "CC",
        "numero_documento": d, "dv": None, "nombre": "Laura",
        "apellido": "Gómez Ríos", "telefono": "3001112233",
        "correo": "laura@correo.com", "direccion": "", "ciudad": "",
        "activo_en_siigo": True})

    motor = create_engine(URL, future=True)
    with motor.begin() as c:
        c.execute(text(
            "INSERT INTO retail.permisos_pos (usuario_id,nombre,tiendas) "
            "VALUES ('maria','María R.','{arrayanes,florida}')"))

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        id="maria", email="m@male.com", nombre="María R.", rol="user",
        permisos={"retail": ["ver", "modificar"]})
    with TestClient(app) as c:
        # Turno abierto en ARRAYANES con $200.000 de base.
        r = c.post("/api/retail/caja/turno", json={
            "sesion_id": SESION, "tienda_id": "arrayanes",
            "caja_id": "arrayanes_caja1"})
        assert r.status_code == 200, r.text
        yield {"c": c, "motor": motor, "pedidas": pedidas, "turno": r.json(),
               "notas_siigo": notas_siigo}
    motor.dispose()
    dependencias.reiniciar()
    revertir(URL)


def _uno(t, sql, **p):
    with t["motor"].connect() as c:
        return c.execute(text(sql), p).scalar()


def _todas(t, sql, **p):
    with t["motor"].connect() as c:
        return [tuple(f) for f in c.execute(text(sql), p)]


def _buscar(t, q):
    r = t["c"].get("/api/retail/devoluciones/buscar", params={"q": q})
    assert r.status_code == 200, r.text
    return r.json()


def _traer(t, siigo_id=FACTURA["id"], caja=None):
    return t["c"].post("/api/retail/devoluciones/traer-de-siigo",
                       json={"siigo_id": siigo_id, "caja_id": caja})


# ── Encontrarla ─────────────────────────────────────────────────────────────

def test_el_numero_impreso_se_traduce_al_codigo_que_siigo_entiende():
    from backend.modules.retail.infrastructure.siigo.facturas_tienda import (
        nombres_a_buscar as n,
    )
    assert n("TARR-11451") == n("tarr 11451") == n("TARR11451") == ["FV-6-11451"]
    assert n("FL-2077") == ["FV-11-2077"] and n("FP-685") == ["FV-12-685"]
    assert n("FV-6-11451") == n("fv 6 11451") == ["FV-6-11451"]
    # Sólo el número: puede ser de cualquiera de los comprobantes…
    assert n("11451") == ["FV-6-11451", "FV-11-11451", "FV-12-11451",
                          "FV-1-11451"]
    # …pero se busca sólo en la tienda que pregunta: tres peticiones a Siigo
    # tardaron un minuto en vivo.
    # tardaron un minuto en vivo. La tienda en línea va siempre, de última.
    assert n("11451", "arrayanes") == ["FV-6-11451", "FV-1-11451"]
    assert n("2077", "florida") == ["FV-11-2077", "FV-12-2077", "FV-1-2077"]
    assert n("TARR-11451", "florida") == ["FV-6-11451"]   # con prefijo, donde sea
    # La tienda en línea, por su prefijo.
    assert n("FE-67700") == n("fe 67700") == n("FV-1-67700") == ["FV-1-67700"]
    # Mayoristas, por su prefijo o su código…
    assert n("CEFE-2502") == n("cefe 2502") == n("FV-3-2502") == ["FV-3-2502"]
    # …pero NO con el número suelto: sería otra petición a Siigo en cada
    # búsqueda de tienda, y la mayorista llega con su cédula.
    assert "FV-3-11451" not in n("11451") + n("11451", "arrayanes")
    # Lo que no es de tienda, de la página ni de mayoristas no se busca aquí.
    assert n("ARRT-5") == [] and n("FV-2-10") == []


def test_una_factura_de_antes_del_pos_APARECE_al_buscarla(tienda):
    for como in ("TARR-11451", "11451", "FV-6-11451", "1.037.000.111"):
        [v] = _buscar(tienda, como)
        assert v["siigo_id"] == FACTURA["id"], como
        assert (v["factura"], v["tienda"], v["total_centavos"]) == (
            "TARR-11451", "Arrayanes", 28_582_000)
        assert v["cliente"] == "Laura Gómez Ríos"
        assert v["fecha"] == "2026-10-07"


# ── Traerla ─────────────────────────────────────────────────────────────────

def test_traerla_NO_mueve_inventario_ni_caja(tienda):
    """La plata entró y la prenda salió hace semanas, en otro sistema. Lo que
    entra al POS es el registro."""
    antes = _todas(tienda, "SELECT ubicacion_id, sum(cantidad) FROM "
                           "retail.stock_ubicacion GROUP BY 1 ORDER BY 1")
    r = _traer(tienda)
    assert r.status_code == 200, r.text
    assert r.json()["numero"] == "TARR-11451"

    assert _todas(tienda, "SELECT ubicacion_id, sum(cantidad) FROM "
                          "retail.stock_ubicacion GROUP BY 1 ORDER BY 1") == antes
    assert _uno(tienda, "SELECT count(*) FROM retail.movimientos_inventario "
                        "WHERE motivo = 'venta'") == 0
    assert _uno(tienda, "SELECT count(*) FROM retail.outbox") == 0

    # No es del turno abierto: cuelga de uno histórico, cerrado y en cero.
    [(origen, estado, fiscal, total, sesion)] = _todas(
        tienda, "SELECT origen, estado, estado_fiscal, total, sesion_id "
                "FROM retail.ventas")
    assert (origen, estado, fiscal, total) == ("siigo_pos", "cerrada", "emitido",
                                              28_582_000)
    assert sesion != SESION
    assert _todas(tienda, "SELECT estado, numero_turno, base_inicial FROM "
                          "retail.sesiones_caja WHERE id = :s", s=sesion) == [
        ("cerrada", 0, 0)]


def test_cada_linea_entra_por_lo_que_la_clienta_PAGO(tienda):
    _traer(tienda)
    lineas = _todas(tienda, """
        SELECT sku, cantidad, precio_unitario, descuento_monto, total_linea,
               iva_monto, base_gravable
          FROM retail.venta_lineas ORDER BY orden""")
    assert lineas == [
        ("26602-1T6", 1, 14_990_000, 1_499_000, 13_491_000, 2_154_025, 11_336_975),
        ("95613-1T12", 2, 7_495_000, 0, 14_990_000, 2_393_262, 12_596_738),
        ("101", 1, 101_000, 0, 101_000, 16_126, 84_874)]
    # precio × cantidad − descuento = total, en todas.
    assert all(p * c - d == t for _, c, p, d, t, _, _ in lineas)


def test_guarda_el_numero_el_cufe_y_el_id_de_siigo(tienda):
    """Es lo que después le dice a Postventa qué factura acreditar."""
    _traer(tienda)
    assert _todas(tienda, "SELECT tipo, estado, numero, cufe, documento_externo_id "
                          "FROM retail.documentos_fiscales") == [
        ("factura_electronica", "emitido", "TARR-11451", "f" * 96, FACTURA["id"])]
    assert _uno(tienda, "SELECT c.numero_documento FROM retail.ventas v "
                        "JOIN retail.clientes c ON c.id = v.cliente_id") == "1037000111"


def test_la_prenda_que_el_pos_no_tiene_se_crea_APAGADA(tienda):
    """El genérico entra para poder recibirlo, y no aparece para venderse."""
    _traer(tienda)
    assert _todas(tienda, "SELECT sku, activa FROM retail.variantes "
                          "WHERE sku = '101'") == [("101", False)]
    refs = tienda["c"].get("/api/retail/catalogo/referencias", params={
        "ubicacion_id": "tienda:arrayanes", "q": "101"}).json()["referencias"]
    assert all(r["referencia"] != "101" for r in refs)


def test_buscarla_dos_veces_no_la_duplica(tienda):
    a, b = _traer(tienda).json(), _traer(tienda).json()
    assert a["venta_id"] == b["venta_id"]
    assert _uno(tienda, "SELECT count(*) FROM retail.ventas") == 1
    # Y una vez traída, la búsqueda la devuelve como venta del POS.
    [v] = _buscar(tienda, "TARR-11451")
    assert v["venta_id"] == a["venta_id"] and not v.get("siigo_id")


def test_la_compra_de_la_tienda_en_linea_se_trae_a_la_caja_QUE_ATIENDE(tienda):
    """No es de ninguna caja: queda en la tienda donde la clienta la cambia."""
    r = _traer(tienda, EN_LINEA["id"], caja="florida_caja1")
    assert r.status_code == 200, r.text
    assert r.json()["numero"] == "FE-67700"
    assert r.json()["tienda"] == "Tienda en línea"
    assert _todas(tienda, "SELECT numero, tienda_id, caja_id, origen "
                          "FROM retail.ventas") == [
        ("FE-67700", "florida", "florida_caja1", "siigo_pos")]


def test_sin_decir_la_caja_la_de_la_tienda_en_linea_NO_se_trae(tienda):
    r = _traer(tienda, EN_LINEA["id"])
    assert r.status_code == 400
    assert _uno(tienda, "SELECT count(*) FROM retail.ventas") == 0


def test_la_compra_en_linea_NO_devuelve_efectivo_del_cajon(tienda):
    venta_id = _traer(tienda, EN_LINEA["id"], caja="arrayanes_caja1"
                      ).json()["venta_id"]
    d = tienda["c"].get("/api/retail/devoluciones/ticket/FE-67700",
                        params={"caja_id": "arrayanes_caja1"}).json()
    assert d["puede_efectivo"] is False
    assert "tienda en línea" in d["sin_efectivo_porque"]

    def devolver(reembolso, did):
        return tienda["c"].post("/api/retail/devoluciones", json={
            "devolucion_id": did, "venta_id": venta_id,
            "seleccion": {"26602-1T6": 1}, "motivo": "talla",
            "reembolso": reembolso, "caja_id": "arrayanes_caja1"})

    r = devolver("efectivo", "01JQ8X4T5NDV0F1R8S9V0W1X2Y")
    assert r.status_code == 400 and "tienda en línea" in r.json()["detail"]["mensaje"]
    assert _stock(tienda, "26602-1T6", "tienda:arrayanes") == 2

    # Con crédito sí: y la prenda entra a la tienda que atiende.
    r = devolver("credito_tienda", "01JQ8X4T5NDV0F1R8S9V0W1X2Z")
    assert r.status_code == 200, r.text
    assert _stock(tienda, "26602-1T6", "tienda:arrayanes") == 3
    assert _uno(tienda, "SELECT count(*) FROM retail.movimientos_caja "
                        "WHERE tipo LIKE 'devolucion%'") == 0


def test_la_prenda_que_esta_tienda_NUNCA_tuvo_tambien_entra(tienda):
    """Florida, 2026-10-10 (FE-67444): comprada por la página, de una
    referencia sin saldo en la tienda. El cambio reventaba con «no hay saldo
    registrado»."""
    venta_id = _traer(tienda, EN_LINEA["id"], caja="florida_caja1"
                      ).json()["venta_id"]
    r = tienda["c"].post("/api/retail/devoluciones", json={
        "devolucion_id": "01JQ8X4T5NDV0F1R8S9V0W1X2Y", "venta_id": venta_id,
        "seleccion": {"95613-1T12": 1, "101": 1}, "motivo": "talla",
        "reembolso": "credito_tienda", "caja_id": "florida_caja1"})
    assert r.status_code == 200, r.text
    assert _stock(tienda, "95613-1T12", "tienda:florida") == 1   # no había fila
    assert _stock(tienda, "101", "tienda:florida") == 1          # ni variante


# ── Hacerle el cambio ───────────────────────────────────────────────────────

def _devolver(t, seleccion, reembolso="efectivo", caja="arrayanes_caja1",
              devolucion="01JQ8X4T5NDV0F1R8S9V0W1X2Y"):
    venta_id = _traer(t).json()["venta_id"]
    return t["c"].post("/api/retail/devoluciones", json={
        "devolucion_id": devolucion, "venta_id": venta_id,
        "seleccion": seleccion, "motivo": "talla", "reembolso": reembolso,
        "caja_id": caja})


def _stock(t, sku, ubicacion):
    return _uno(t, """SELECT s.cantidad FROM retail.stock_ubicacion s
                        JOIN retail.variantes v ON v.id = s.variante_id
                       WHERE v.sku = :s AND s.ubicacion_id = :u""",
                s=sku, u=ubicacion)


def test_el_ticket_se_abre_con_lo_que_se_puede_devolver(tienda):
    _traer(tienda)
    r = tienda["c"].get("/api/retail/devoluciones/ticket/TARR-11451",
                        params={"caja_id": "arrayanes_caja1"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["total_centavos"] == 28_582_000 and d["puede_efectivo"] is True
    assert [(l["sku"], l["cantidad_devolvible"],
             l["precio_unitario_con_iva_centavos"]) for l in d["lineas"]] == [
        ("26602-1T6", 1, 13_491_000), ("95613-1T12", 2, 7_495_000),
        ("101", 1, 101_000)]


def test_la_prenda_devuelta_ENTRA_a_la_tienda_que_hace_el_cambio(tienda):
    """Vendida en Arrayanes y devuelta en Arrayanes, en la misma caja. La
    venta traída no tiene asiento de inventario, y la prenda se quedaba sin
    entrar a ninguna parte."""
    r = _devolver(tienda, {"26602-1T6": 1})
    assert r.status_code == 200, r.text
    d = r.json()
    # Se devuelve lo PAGADO ($134.910, con su descuento), no el precio de lista.
    assert d["total_centavos"] == 13_491_000 and d["salio_del_cajon"] is True
    assert _stock(tienda, "26602-1T6", "tienda:arrayanes") == 3     # tenía 2
    assert _stock(tienda, "26602-1T6", "tienda:florida") == 4       # intacta


def test_si_el_cambio_se_hace_en_la_OTRA_tienda_entra_a_esa(tienda):
    """Comprada en Arrayanes, devuelta en Florida: la prenda queda en Florida,
    que es donde está físicamente."""
    r = _devolver(tienda, {"26602-1T6": 1}, reembolso="credito_tienda",
                  caja="florida_caja1")
    assert r.status_code == 200, r.text
    assert _stock(tienda, "26602-1T6", "tienda:florida") == 5       # tenía 4
    assert _stock(tienda, "26602-1T6", "tienda:arrayanes") == 2     # intacta
    assert _uno(tienda, "SELECT tienda_id FROM retail.devoluciones") == "florida"


def test_la_plata_sale_del_cajon_que_atiende_y_el_arqueo_lo_sabe(tienda):
    _devolver(tienda, {"95613-1T12": 2})                # 2 × $74.950
    movimientos = _todas(tienda, "SELECT tipo, monto FROM retail.movimientos_caja "
                                 "WHERE sesion_id = :s AND tipo = 'devolucion'",
                         s=SESION)
    assert movimientos == [("devolucion", -14_990_000)]


def test_no_se_devuelve_mas_de_lo_que_se_compro(tienda):
    assert _devolver(tienda, {"26602-1T6": 1}).status_code == 200
    r = _devolver(tienda, {"26602-1T6": 1},
                  devolucion="01JQ8X4T5NDW0F1R8S9V0W1X2Y")
    assert r.status_code == 400


def test_el_caso_de_postventa_lleva_la_factura_de_siigo(tienda):
    """La nota crédito la hace Postventa, y necesita saber contra qué."""
    _devolver(tienda, {"26602-1T6": 1})
    [(tipo, payload)] = _todas(tienda, "SELECT tipo, payload FROM retail.outbox")
    assert tipo == "abrir_caso_postventa"
    assert payload["numero_venta"] == "TARR-11451"
    assert payload["tienda_id"] == "arrayanes"


# ── El saldo a favor ────────────────────────────────────────────────────────

def _con_credito(t, seleccion):
    r = _devolver(t, seleccion, reembolso="credito_tienda")
    assert r.status_code == 200, r.text
    return r.json()


def _comprar(t, pagos, *, cliente=True, venta="01JQ8X4T5NVE0F1R8S9V0W1X2Y",
             n=0):
    """Una prenda de $149.900 en Arrayanes."""
    consecutivo = t["turno"]["consecutivo_siguiente"] + n
    prefijo = _uno(t, "SELECT prefijo_factura FROM retail.cajas "
                      "WHERE id = 'arrayanes_caja1'")
    return t["c"].post("/api/retail/ventas/cerrar", json={
        "venta_id": venta, "numero": f"{prefijo}-{consecutivo}",
        "tienda_id": "arrayanes", "caja_id": "arrayanes_caja1",
        "sesion_id": SESION, "ubicacion_id": "tienda:arrayanes",
        "cliente_id": _uno(t, "SELECT id FROM retail.clientes LIMIT 1")
                      if cliente else None,
        "lineas": [{"sku": "95613-1T12", "cantidad": 1,
                    "precio_unitario_centavos": 14_990_000,
                    "descripcion": "Jean · 12"}],
        "pagos": pagos})


def test_el_cambio_con_credito_deja_un_saldo_a_favor_con_su_codigo(tienda):
    d = _con_credito(tienda, {"26602-1T6": 1})            # $134.910
    assert d["saldo_codigo"] == "SF-00001"
    [s] = tienda["c"].get("/api/retail/saldos", params={"q": "SF-00001"}).json()
    assert (s["monto_centavos"], s["disponible_centavos"], s["origen"]) == (
        13_491_000, 13_491_000, "TARR-11451")
    assert s["cliente"] == "Laura Gómez Ríos"
    # La que perdió el papel lo encuentra con la cédula.
    assert [x["codigo"] for x in tienda["c"].get(
        "/api/retail/saldos", params={"q": "1037000111"}).json()] == ["SF-00001"]
    # En efectivo no queda saldo.
    r = _devolver(tienda, {"95613-1T12": 1},
                  devolucion="01JQ8X4T5NDV0F1R8S9V0W1X2Z")
    assert r.json()["saldo_codigo"] is None


def test_la_prenda_nueva_se_paga_con_el_saldo_y_el_resto_con_otro_medio(tienda):
    _con_credito(tienda, {"26602-1T6": 1})                # $134.910 de saldo
    r = _comprar(tienda, [
        {"medio_pago_id": "saldo_a_favor", "monto_centavos": 13_491_000,
         "referencia": "sf-00001"},
        {"medio_pago_id": "efectivo_arrayanes", "monto_centavos": 1_499_000,
         "es_efectivo": True}])
    assert r.status_code == 200, r.text
    assert _uno(tienda, "SELECT usado FROM retail.saldos_a_favor") == 13_491_000
    [s] = tienda["c"].get("/api/retail/saldos", params={"q": "SF-00001"}).json()
    assert s["disponible_centavos"] == 0
    # Al cajón sólo entra el efectivo: el saldo no es plata.
    assert _todas(tienda, """SELECT medio_pago_id, monto
        FROM retail.movimientos_caja WHERE tipo = 'venta' ORDER BY 1""") == [
        ("efectivo_arrayanes", 1_499_000), ("saldo_a_favor", 13_491_000)]


def test_si_la_prenda_vale_MENOS_el_resto_del_saldo_le_queda(tienda):
    _con_credito(tienda, {"95613-1T12": 2, "26602-1T6": 1})   # $284.810
    r = _comprar(tienda, [{"medio_pago_id": "saldo_a_favor",
                           "monto_centavos": 14_990_000,
                           "referencia": "SF-00001"}])
    assert r.status_code == 200, r.text
    [s] = tienda["c"].get("/api/retail/saldos", params={"q": "00001"}).json()
    assert s["disponible_centavos"] == 28_481_000 - 14_990_000


def test_no_se_gasta_mas_saldo_del_que_hay_ni_un_codigo_inventado(tienda):
    _con_credito(tienda, {"26602-1T6": 1})                # $134.910
    r = _comprar(tienda, [{"medio_pago_id": "saldo_a_favor",
                           "monto_centavos": 14_990_000,
                           "referencia": "SF-00001"}])
    assert r.status_code == 400 and "le quedan" in r.text
    r = _comprar(tienda, [{"medio_pago_id": "saldo_a_favor",
                           "monto_centavos": 14_990_000,
                           "referencia": "SF-99999"}])
    assert r.status_code == 400 and "No existe" in r.text
    assert _uno(tienda, "SELECT usado FROM retail.saldos_a_favor") == 0
    assert _uno(tienda, "SELECT count(*) FROM retail.ventas "
                        "WHERE origen <> 'siigo_pos'") == 0


def test_el_saldo_se_cruza_SOLO_en_una_venta_a_nombre_de_su_duena(tienda):
    _con_credito(tienda, {"95613-1T12": 2})               # $149.900
    r = _comprar(tienda, [{"medio_pago_id": "saldo_a_favor",
                           "monto_centavos": 14_990_000,
                           "referencia": "SF-00001"}], cliente=False)
    assert r.status_code == 400 and "a su nombre" in r.text


def test_anular_la_venta_le_DEVUELVE_el_saldo(tienda):
    _con_credito(tienda, {"95613-1T12": 2})               # $149.900
    venta = "01JQ8X4T5NVE0F1R8S9V0W1X2Y"
    assert _comprar(tienda, [{"medio_pago_id": "saldo_a_favor",
                              "monto_centavos": 14_990_000,
                              "referencia": "SF-00001"}]).status_code == 200
    with tienda["motor"].begin() as c:
        c.execute(text("UPDATE retail.permisos_pos SET puede_anular_venta = true"))
    r = tienda["c"].post(f"/api/retail/ventas/{venta}/anular",
                         json={"motivo": "se cobró por error"})
    assert r.status_code == 200, r.text
    assert _uno(tienda, "SELECT usado FROM retail.saldos_a_favor") == 0
    assert _uno(tienda, "SELECT count(*) FROM retail.saldo_usos") == 0


def test_al_cobrar_salen_SOLOS_los_saldos_de_la_clienta_y_solo_con_plata(tienda):
    """No se le vuelve a pedir la cédula: ya está puesta en la venta."""
    _con_credito(tienda, {"95613-1T12": 2})               # $149.900
    laura = _uno(tienda, "SELECT id FROM retail.clientes LIMIT 1")
    ver = lambda c: [(x["codigo"], x["disponible_centavos"]) for x in tienda["c"].get(
        "/api/retail/saldos", params={"cliente_id": c}).json()]
    assert ver(laura) == [("SF-00001", 14_990_000)]
    # A otra clienta no le sale el saldo de Laura.
    assert ver("01JQ8X4T5NCL0F1R8S9V0W1X2Y") == []
    # Gastado entero, deja de ofrecerse.
    assert _comprar(tienda, [{"medio_pago_id": "saldo_a_favor",
                              "monto_centavos": 14_990_000,
                              "referencia": "SF-00001"}]).status_code == 200
    assert ver(laura) == []
    # Y sin decir quién ni qué, no sale nada.
    assert tienda["c"].get("/api/retail/saldos").json() == []


def test_el_ajuste_de_la_impresora_se_guarda_EN_LA_CAJA(tienda):
    """Vivía en el navegador: quien lo movía desde su computador no cambiaba
    lo que imprimía la caja de la tienda."""
    c = tienda["c"]
    leer = lambda caja: c.get("/api/retail/caja/impresion",
                              params={"caja_id": caja}).json()["impresion"]
    assert leer("florida_caja1") is None
    cfg = {"hojaMm": 80, "anchoMm": 66, "letraPct": 115, "margenMm": 1.5}
    r = c.post("/api/retail/caja/impresion",
               json={"caja_id": "florida_caja1", **cfg})
    assert r.status_code == 200, r.text
    assert leer("florida_caja1") == cfg
    assert leer("arrayanes_caja1") is None            # es de ESA caja
    assert c.post("/api/retail/caja/impresion",
                  json={"caja_id": "no_existe", **cfg}).status_code == 404


# ── La prenda devuelta y el inventario de Siigo ─────────────────────────────

def _sincronizar(productos):
    from backend.modules.retail.sincronizar_inventario import sincronizar
    return sincronizar(URL, aplicar=True, precios_de_lista=lambda c: {},
                       productos=productos)


def test_la_sincronizacion_NO_esconde_la_prenda_recien_devuelta(tienda):
    """Florida, 2026-10-10 (12612-1T12): Siigo no sabe de la prenda hasta la
    nota crédito, y la sincronización la volvía a poner en cero."""
    from backend.modules.retail.infrastructure.postventa import (
        devoluciones_acreditadas,
    )
    # Comprada en línea, devuelta en Florida: de `95613-1T12` Florida no
    # tenía ni fila de saldo.
    venta_id = _traer(tienda, EN_LINEA["id"], caja="florida_caja1"
                      ).json()["venta_id"]
    r = tienda["c"].post("/api/retail/devoluciones", json={
        "devolucion_id": "01JQ8X4T5NDV0F1R8S9V0W1X2Y", "venta_id": venta_id,
        "seleccion": {"95613-1T12": 1, "26602-1T6": 1}, "motivo": "talla",
        "reembolso": "credito_tienda", "caja_id": "florida_caja1"})
    assert r.status_code == 200, r.text

    siigo = [_p("26602-1T6", arrayanes=2, florida=4),
             _p("95613-1T12", arrayanes=8)]              # Florida: 0 en Siigo
    d = _sincronizar(siigo)["tiendas"]["florida"]
    assert d["devueltas_sumadas"] == 2
    assert _stock(tienda, "95613-1T12", "tienda:florida") == 1    # sigue ahí
    assert _stock(tienda, "26602-1T6", "tienda:florida") == 5     # 4 + la devuelta
    assert _stock(tienda, "95613-1T12", "tienda:arrayanes") == 8  # no se riega
    # Y se ve en la rejilla de Florida para venderla.
    refs = tienda["c"].get("/api/retail/catalogo/referencias", params={
        "ubicacion_id": "tienda:florida"}).json()["referencias"]
    assert any(t["sku"] == "95613-1T12" and t["disponible"] == 1
               for ref in refs for t in ref["tallas"])

    # Salió la nota crédito: Siigo ya la cuenta, y no se suma dos veces.
    with tienda["motor"].begin() as c:
        c.execute(text("UPDATE retail.devoluciones SET caso_postventa = 'PV-1'"))
    assert devoluciones_acreditadas.marcar(
        URL, consultar=lambda numeros: {n: True for n in numeros}) == 1
    siigo = [_p("26602-1T6", arrayanes=2, florida=5),
             _p("95613-1T12", arrayanes=8, florida=1)]
    assert _sincronizar(siigo)["tiendas"]["florida"]["devueltas_sumadas"] == 0
    assert _stock(tienda, "95613-1T12", "tienda:florida") == 1
    assert _stock(tienda, "26602-1T6", "tienda:florida") == 5


# ── La compra en línea que no se facturó a la cédula ────────────────────────

def test_que_se_le_pregunta_a_shopify_y_que_no():
    from backend.modules.retail.infrastructure.pedidos_web import parece_pedido as p
    assert p("#64429") == p("pedido 64429") == p("Pedido #64429") == "name:#64429"
    assert p("Yenny Ruiz") == "Yenny Ruiz"
    # Una cédula o una factura se buscan en Siigo, no en Shopify.
    assert p("43180115") is None and p("FE-67600") is None
    assert p("ARRT 5") is None and p("ana") is None


def test_el_pedido_web_se_encuentra_por_su_numero_y_se_trae_SU_factura(
        tienda, monkeypatch):
    """Arrayanes, 2026-10-10: la clienta compró por la página y la factura
    quedó a «Cliente Mostrador». Por cédula no aparecía."""
    from backend.modules.retail.infrastructure import pedidos_web
    monkeypatch.setattr(pedidos_web, "buscar", lambda q: [{
        "pedido": "64429", "fecha": "2026-10-05", "total": 285820.0,
        "cliente": "Yenny Ruiz", "prendas": ["26602-1T6"]}])
    pedidas = []

    def factura_de(pedido, fecha):
        pedidas.append((pedido, fecha))
        return EN_LINEA if pedido == "64429" else None
    monkeypatch.setattr(pedidos_web, "factura_de", factura_de)

    [v] = [x for x in _buscar(tienda, "#64429") if x.get("pedido_web")]
    assert (v["numero"], v["tienda"], v["fecha"]) == (
        "Pedido #64429", "Tienda en línea", "2026-10-05")
    assert pedidas == []                     # al listar NO se recorre Siigo

    r = tienda["c"].post("/api/retail/devoluciones/traer-de-siigo", json={
        "pedido_web": "64429", "fecha": "2026-10-05",
        "caja_id": "arrayanes_caja1"})
    assert r.status_code == 200, r.text
    assert r.json()["numero"] == "FE-67700" and pedidas == [("64429", "2026-10-05")]

    # El que todavía no tiene factura lo dice, no revienta.
    r = tienda["c"].post("/api/retail/devoluciones/traer-de-siigo", json={
        "pedido_web": "99999", "fecha": "2026-10-05",
        "caja_id": "arrayanes_caja1"})
    assert r.status_code == 404


def test_los_saldos_de_CLIENTE_MOSTRADOR_no_se_le_ofrecen_solos_a_nadie(tienda):
    """Esa «clienta» son todas las que no dieron cédula: ofrecer sus saldos
    al cobrar sería darle a una el saldo de otra. Sólo con el código."""
    _con_credito(tienda, {"95613-1T12": 2})
    with tienda["motor"].begin() as c:
        c.execute(text("UPDATE retail.clientes SET numero_documento = '222222222'"))
    mostrador = _uno(tienda, "SELECT id FROM retail.clientes LIMIT 1")
    assert tienda["c"].get("/api/retail/saldos",
                           params={"cliente_id": mostrador}).json() == []
    assert len(tienda["c"].get("/api/retail/saldos",
                               params={"q": "SF-00001"}).json()) == 1


def test_DOS_pagos_por_el_mismo_medio_en_una_venta(tienda):
    """Arrayanes, 2026-10-12: dos cobros por datáfono en la misma venta
    reventaban con «duplicate key» en movimientos_caja."""
    r = _comprar(tienda, [
        {"medio_pago_id": "datafono_arrayanes", "monto_centavos": 10_000_000,
         "referencia": "111111"},
        {"medio_pago_id": "datafono_arrayanes", "monto_centavos": 4_990_000,
         "referencia": "222222"}])
    assert r.status_code == 200, r.text
    assert _todas(tienda, """SELECT medio_pago_id, monto FROM retail.movimientos_caja
        WHERE tipo = 'venta' ORDER BY monto""") == [
        ("datafono_arrayanes", 4_990_000), ("datafono_arrayanes", 10_000_000)]


# ── Tarjeta regalo ──────────────────────────────────────────────────────────

def test_la_tarjeta_regalo_se_cobra_con_su_codigo_y_se_ve_lo_ya_usado(
        tienda, monkeypatch):
    from backend.modules.retail.infrastructure import tarjetas_regalo
    monkeypatch.setattr(tarjetas_regalo, "consultar", lambda c: {
        "verificada": True, "motivo": None, "tarjetas": [{
            "ultimos": c[-4:], "activa": True, "vence": None, "saldo": 200000.0,
            "inicial": 200000.0, "creada": "2026-09-30"}]})
    ver = lambda cod: tienda["c"].get("/api/retail/tarjetas-regalo",
                                      params={"codigo": cod}).json()
    d = ver("kfm0 ifgy3")
    assert d["codigo"] == "KFM0IFGY3" and d["verificada"] is True
    assert d["tarjetas"][0]["saldo"] == 200000.0 and d["usos"] == []

    # Sin código no se cobra con ella.
    r = _comprar(tienda, [{"medio_pago_id": "tarjeta_regalo",
                           "monto_centavos": 14_990_000}])
    assert r.status_code == 400
    r = _comprar(tienda, [{"medio_pago_id": "tarjeta_regalo",
                           "monto_centavos": 14_990_000,
                           "referencia": "KFM0-IFGY3"}])
    assert r.status_code == 200, r.text
    # No es plata del cajón, y queda dicho cuánto se le cobró a ese código.
    d = ver("KFM0IFGY3")
    assert d["usado_en_cajas_centavos"] == 14_990_000 and len(d["usos"]) == 1


def test_si_shopify_no_deja_verificar_la_tarjeta_SE_DICE(tienda, monkeypatch):
    from backend.modules.retail.infrastructure import tarjetas_regalo
    monkeypatch.setattr(tarjetas_regalo, "consultar", lambda c: {
        "verificada": False, "tarjetas": [],
        "motivo": "La app de Shopify no tiene permiso para ver tarjetas regalo."})
    d = tienda["c"].get("/api/retail/tarjetas-regalo",
                        params={"codigo": "KFM0IFGY3"}).json()
    assert d["verificada"] is False and "permiso" in d["motivo"]


# ── La nota crédito del cambio la emite el POS ──────────────────────────────

class _SiigoDeMentira:
    consultas_inmediatas = 1
    pausa = 0

    def __init__(self, factura=FACTURA, dian="Accepted"):
        self.factura, self.dian = factura, dian
        self.notas_previas, self.borradas, self.reemitidas = [], set(), {}
        self.ciego_por_marca = False
        self.enviadas, self.en_siigo = [], []
        self.al_crear = "ok"
        self.asientos, self.asientos_enviados, self.al_cruzar = [], [], "ok"
        # La factura de la prenda NUEVA, pagada con el saldo.
        self.nueva = {
            "id": "fac-nueva", "name": "FV-13-50", "date": "2026-10-13",
            "total": 149900.0, "balance": 134910.0,
            "customer": {"identification": "1037000111", "branch_office": 0},
            "payments": [
                {"id": 8316, "name": "ANTICIPO CLIENTES", "value": 134910.0,
                 "due_date": "2026-10-13"},
                {"id": 8282, "name": "Caja general Arrayanes", "value": 14990.0}]}

    #  `notas_previas`: las que YA estaban en Siigo sobre la factura (a mano).
    #  `borradas`: ids que alguien borró allá. `reemitidas`: lo que contesta
    #  «la factura del pedido N».

    async def leer_factura(self, siigo_id):
        if siigo_id in self.borradas:
            raise RuntimeError(f"siigo_get /invoices/{siigo_id} HTTP 404: "
                               '{"Status":404,"Errors":[{"Code":"not_found"}]}')
        if siigo_id == "fac-nueva":
            return self.nueva
        for fs in self.reemitidas.values():
            for f in fs:
                if f["id"] == siigo_id:
                    return f
        assert siigo_id == self.factura["id"]
        return self.factura

    async def notas_de_factura(self, factura_id, *, desde):
        return [n for n in list(self.notas_previas) + self.en_siigo
                if (n.get("invoice") or {}).get("id") == factura_id]

    async def facturas_de_pedido(self, pedido, fecha):
        return list(self.reemitidas.get(pedido, []))

    async def crear_nota_credito(self, cuerpo):
        from backend.modules.retail.infrastructure.siigo.emisor_factura import (
            RechazoDeSiigo,
        )
        self.enviadas.append(cuerpo)
        if self.al_crear == "rechazo":
            raise RechazoDeSiigo('HTTP 400: {"Code":"invalid_total_payments"}')
        if self.al_crear == "sin_respuesta":
            raise RuntimeError("timeout")
        nc = {"id": f"nc-{len(self.enviadas)}", "name": f"NC-1-{7600 + len(self.enviadas)}",
              "observations": cuerpo["observations"], "date": cuerpo["date"],
              "invoice": {"id": cuerpo["invoice"]}, "items": cuerpo["items"],
              "customer": cuerpo["customer"],
              "payments": [{**p, "name": "ANTICIPO CLIENTES"}
                           for p in cuerpo["payments"]],
              "stamp": {"status": self.dian, "cude": "d" * 96}}
        self.en_siigo.append(nc)
        if self.al_crear == "crea_y_muere":
            raise RuntimeError("se cayó la conexión después de crear")
        return nc

    async def leer_nota_credito(self, siigo_id):
        nc = dict(next(x for x in self.en_siigo if x["id"] == siigo_id))
        nc["stamp"] = {"status": self.dian, "cude": "d" * 96}
        return nc

    async def buscar_nc_por_marca(self, *, desde, marca):
        # `ciego_por_marca`: la búsqueda real mira 20 páginas y puede no verla.
        if self.ciego_por_marca:
            return None
        return next((n for n in self.en_siigo if marca in n["observations"]), None)

    # ── el cruce ──
    asientos: list
    nueva: dict

    async def leer_factura_nueva(self):
        return self.nueva

    async def crear_asiento(self, cuerpo):
        self.asientos_enviados.append(cuerpo)
        if self.al_cruzar == "sin_respuesta":
            raise RuntimeError("timeout")
        a = {"id": f"cc-{len(self.asientos_enviados)}",
             "name": f"CC-1-{5700 + len(self.asientos_enviados)}",
             "observations": cuerpo["observations"]}
        self.asientos.append(a)
        if self.al_cruzar == "crea_y_muere":
            raise RuntimeError("se cayó la conexión después de crear")
        return a

    async def buscar_asiento_por_marca(self, *, marca, dias=10):
        return next((a for a in self.asientos if marca in a["observations"]), None)


def _drenar_nc(siigo, monkeypatch, *, dentro_de=1):
    import asyncio
    from datetime import datetime, timedelta, timezone
    from backend.modules.retail.application.comandos.drenar_outbox import DrenarOutbox
    from backend.modules.retail.infrastructure.persistencia.unidad_de_trabajo import (
        UnidadDeTrabajoSQL, crear_fabrica, crear_motor,
    )
    from backend.modules.retail.infrastructure.siigo.emisor_nota_credito_cambio import (
        crear_manejador,
    )
    from backend.modules.retail.infrastructure.siigo.cruce_anticipo import (
        crear_manejador as manejador_cruce,
    )
    monkeypatch.setenv("RETAIL_FISCAL_MODO", "produccion")

    async def ir():
        m = crear_motor(URL)
        try:
            return await DrenarOutbox(
                UnidadDeTrabajoSQL(crear_fabrica(m)),
                {"emitir_nota_credito_cambio": crear_manejador(siigo),
                 "cruzar_anticipo": manejador_cruce(siigo)},
            ).ejecutar(ahora=datetime.now(timezone.utc)
                       + timedelta(minutes=dentro_de), limite=20)
        finally:
            await m.dispose()
    return asyncio.new_event_loop().run_until_complete(ir())


def test_el_cambio_emite_SU_nota_credito_con_anticipo_y_a_la_bodega_que_recibe(
        tienda, monkeypatch):
    """Tres días, nueve cambios y ninguna nota crédito: dependían de que
    alguien aprobara un caso en Postventa (2026-10-13)."""
    # Comprada en Arrayanes, devuelta en FLORIDA: una de dos del segundo jean
    # y el primero, que tenía 10 % de descuento.
    r = _devolver(tienda, {"26602-1T6": 1, "95613-1T12": 1},
                  reembolso="credito_tienda", caja="florida_caja1")
    assert r.status_code == 200, r.text
    # Ya no abre caso en Postventa: la nota crédito sale de aquí.
    assert _todas(tienda, "SELECT tipo FROM retail.outbox "
                          "WHERE agregado_tipo = 'devolucion'") == [
        ("emitir_nota_credito_cambio",)]

    siigo = _SiigoDeMentira()
    assert _drenar_nc(siigo, monkeypatch).procesados == 1
    [nc] = siigo.enviadas
    assert nc["invoice"] == FACTURA["id"] and nc["reason"] == 1
    assert nc["customer"] == {"identification": "1037000111", "branch_office": 0}
    assert [(i["code"], i["quantity"], i["price"], i.get("discount"),
             i["warehouse"]) for i in nc["items"]] == [
        ("26602-1T6", 1, 125966.39, 10, 48),          # 48 = bodega de Florida
        ("95613-1T12", 1, 62983.19, None, 48)]
    # El anticipo: $134.910 (el total de esa línea) + UNA de dos de $74.950.
    [pago] = nc["payments"]
    assert pago["id"] == 8316 and pago["value"] == 134910.0 + 74950.0
    assert pago["value"] == r.json()["total_centavos"] / 100
    assert nc["cost_center"] == 677 and nc["stamp"] == {"send": True}

    assert _todas(tienda, "SELECT nota_credito_numero, entro_a_siigo_en IS NOT NULL "
                          "FROM retail.devoluciones") == [("NC-1-7601", True)]
    assert _todas(tienda, "SELECT estado, numero FROM retail.documentos_fiscales "
                          "WHERE tipo = 'nota_credito'") == [("emitido", "NC-1-7601")]
    # Volver a drenar no manda otra.
    assert _drenar_nc(siigo, monkeypatch).procesados == 0
    assert len(siigo.enviadas) == 1


def test_si_el_envio_se_corta_la_nota_credito_NO_se_duplica(tienda, monkeypatch):
    _con_credito(tienda, {"26602-1T6": 1})
    siigo = _SiigoDeMentira()
    siigo.al_crear = "crea_y_muere"
    _drenar_nc(siigo, monkeypatch)
    assert len(siigo.en_siigo) == 1
    siigo.al_crear = "ok"
    _drenar_nc(siigo, monkeypatch, dentro_de=600)
    assert len(siigo.enviadas) == 1                   # se adoptó, no se reenvió
    assert _uno(tienda, "SELECT nota_credito_numero FROM retail.devoluciones"
                ) == "NC-1-7601"


def test_si_siigo_la_rechaza_QUEDA_A_LA_VISTA_y_la_prenda_sigue_contando(
        tienda, monkeypatch):
    _con_credito(tienda, {"26602-1T6": 1})
    siigo = _SiigoDeMentira()
    siigo.al_crear = "rechazo"
    _drenar_nc(siigo, monkeypatch)
    assert _todas(tienda, "SELECT estado FROM retail.documentos_fiscales "
                          "WHERE tipo = 'nota_credito'") == [("rechazado",)]
    assert _todas(tienda, "SELECT nota_credito_numero, entro_a_siigo_en "
                          "FROM retail.devoluciones") == [(None, None)]
    assert _uno(tienda, "SELECT estado FROM retail.outbox "
                        "WHERE tipo = 'emitir_nota_credito_cambio'") == "fallido"


def test_no_se_acredita_lo_que_la_factura_no_trae():
    from backend.modules.retail.infrastructure.siigo.factura_venta import (
        FacturaInvalida,
    )
    from backend.modules.retail.infrastructure.siigo.nota_credito_cambio import (
        construir_nota_credito_cambio as c,
    )
    args = dict(factura=FACTURA, documento_id=11817, fecha="2026-10-13",
                marca="POS CAMBIO X · Y", bodega_id=37)
    with pytest.raises(FacturaInvalida):
        c(devueltas={"OTRA-1T6": 1}, **args)
    with pytest.raises(FacturaInvalida):
        c(devueltas={"95613-1T12": 3}, **args)        # compró dos
    with pytest.raises(FacturaInvalida):              # la DIAN aún no la valida
        c(devueltas={"26602-1T6": 1},
          **{**args, "factura": {**FACTURA, "stamp": {"status": "Draft"}}})
    # La factura completa da exactamente su total.
    todo = c(devueltas={"26602-1T6": 1, "95613-1T12": 2, "101": 1}, **args)
    assert todo["payments"][0]["value"] == FACTURA["total"]


# Dos rechazos reales de Siigo (FE-65713, FE-67957, FE-67975; 14 y 18-oct).
PAGINA = {
    "id": "dddd1111-2222-3333-4444-555566667777", "name": "FV-1-67957",
    "stamp": {"status": "Accepted"}, "customer": {"identification": "1"},
    "items": [
        # El flete es un SERVICIO: la factura no le pone bodega.
        {"code": "13", "description": "ENVÍO PRODUCTO A LUGAR DESTINO",
         "quantity": 1.0, "price": 12605.04, "discount": None,
         "taxes": [{"id": 6352, "percentage": 19.0}], "total": 15000.0},
        # La segunda prenda a $1.000 de la página: Siigo guardó el porcentaje
        # REDONDEADO (99) y el valor exacto (99,33 %).
        {"code": "21603-1T8", "description": "Jean flare", "quantity": 1.0,
         "price": 125966.39, "discount": {"percentage": 99.0, "value": 125126.05},
         "warehouse": {"id": 32, "name": "MELONN"},
         "taxes": [{"id": 6352, "percentage": 19.0}], "total": 1000.0},
    ],
}


def test_el_FLETE_no_lleva_bodega_en_la_nota_credito():
    """«The warehouse cannot be used»: un servicio no entra a ninguna bodega."""
    from backend.modules.retail.infrastructure.siigo.nota_credito_cambio import (
        construir_nota_credito_cambio as c,
    )
    nc = c(factura=PAGINA, devueltas={"13": 1}, documento_id=11817,
           fecha="2026-10-20", marca="M", bodega_id=48)
    assert "warehouse" not in nc["items"][0]
    assert nc["payments"][0]["value"] == 15000.0
    # La prenda sí entra a la tienda que la recibe.
    nc = c(factura=PAGINA, devueltas={"21603-1T8": 1}, documento_id=11817,
           fecha="2026-10-20", marca="M", bodega_id=48)
    assert nc["items"][0]["warehouse"] == 48


def test_un_descuento_que_NO_es_porcentaje_entero_va_como_precio_rebajado():
    """«The total credit note calculated is 1499»: con el 99 % redondeado la
    línea valía $1.499 y el anticipo $1.000. Se manda el precio ya rebajado,
    sin descuento, y Siigo calcula exactamente lo que se cobró."""
    from decimal import Decimal
    from backend.modules.retail.infrastructure.siigo.nota_credito_cambio import (
        construir_nota_credito_cambio as c,
    )
    nc = c(factura=PAGINA, devueltas={"21603-1T8": 1}, documento_id=11817,
           fecha="2026-10-20", marca="M", bodega_id=48)
    [l] = nc["items"]
    assert "discount" not in l
    assert l["price"] == 840.34
    # Lo que Siigo va a calcular: base × 1,19 redondeado al centavo.
    assert (Decimal("840.34") * Decimal("1.19")).quantize(Decimal("0.01")) \
        == Decimal("1000.00") == Decimal(str(nc["payments"][0]["value"]))


# ── El cruce del anticipo con la factura que lo gastó ───────────────────────

def _compra_facturada(t, monto=13_491_000):
    """La prenda nueva pagada con el saldo ($134.910) y el resto en efectivo,
    con su factura ya emitida en Siigo."""
    venta = "01JQ8X4T5NVE0F1R8S9V0W1X2Y"
    r = _comprar(t, [
        {"medio_pago_id": "saldo_a_favor", "monto_centavos": monto,
         "referencia": "SF-00001"},
        {"medio_pago_id": "efectivo_arrayanes",
         "monto_centavos": 14_990_000 - monto, "es_efectivo": True}])
    assert r.status_code == 200, r.text
    with t["motor"].begin() as c:
        c.execute(text("""
            INSERT INTO retail.documentos_fiscales
                (id, venta_id, tipo, estado, numero, documento_externo_id,
                 payload_snapshot)
            VALUES (:i, :v, 'factura_electronica', 'emitido', 'ARRT-50',
                    'fac-nueva', '{}')
            ON CONFLICT (id) DO UPDATE
               SET estado = 'emitido', numero = 'ARRT-50',
                   documento_externo_id = 'fac-nueva'
        """), {"i": venta[:23] + "FAC", "v": venta})
    return venta


def test_el_anticipo_se_CRUZA_con_la_factura_que_lo_gasto(tienda, monkeypatch):
    """Siigo no lo hace solo: TFL-15 seguía con $149.900 pendientes después de
    emitida su nota crédito (2026-10-13). El asiento es el de CC-1-5600."""
    _con_credito(tienda, {"26602-1T6": 1})                 # saldo $134.910
    _compra_facturada(tienda)                              # y lo gasta ya
    siigo = _SiigoDeMentira()
    # La nota crédito sale DESPUÉS de la compra: al salir, encola el cruce.
    _drenar_nc(siigo, monkeypatch)
    _drenar_nc(siigo, monkeypatch, dentro_de=5)
    [a] = siigo.asientos_enviados
    assert a["document"] == {"id": 11831}
    assert a["observations"] == "POS CRUCE SF-00001 · NC-1-7601 con ARRT-50"
    tercero = {"identification": "1037000111", "branch_office": 0}
    assert [(i["account"], i["customer"], i["due"]["prefix"],
             i["due"]["consecutive"], i["value"]) for i in a["items"]] == [
        ({"code": "28050501", "movement": "Debit"}, tercero, "NC-1", 7601, 134910.0),
        ({"code": "28050501", "movement": "Credit"}, tercero, "FV-13", 50, 134910.0)]
    assert _todas(tienda, "SELECT cruce_estado, cruce_numero FROM retail.saldo_usos"
                  ) == [("cruzado", "CC-1-5701")]
    # Una sola vez, por más que se drene.
    _drenar_nc(siigo, monkeypatch, dentro_de=60)
    assert len(siigo.asientos_enviados) == 1


def test_sin_nota_credito_todavia_NO_se_cruza_nada(tienda, monkeypatch):
    _con_credito(tienda, {"26602-1T6": 1})
    venta = _compra_facturada(tienda)
    with tienda["motor"].begin() as c:
        # Sólo el cruce en la cola: la nota crédito aún no ha salido.
        c.execute(text("DELETE FROM retail.outbox"))
        c.execute(text("""INSERT INTO retail.outbox
            (tipo, agregado_tipo, agregado_id, payload)
            VALUES ('cruzar_anticipo', 'saldo_uso', 'x', CAST(:p AS jsonb))"""),
            {"p": '{"saldo_id": "01JQ8X4T5NDV0F1R8S9V0W1X2Y", "venta_id": "%s"}' % venta})
    siigo = _SiigoDeMentira()
    assert _drenar_nc(siigo, monkeypatch).procesados == 1
    assert siigo.asientos_enviados == []
    assert _todas(tienda, "SELECT cruce_estado, cruce_numero FROM retail.saldo_usos"
                  ) == [(None, None)]


def test_si_el_envio_del_cruce_se_corta_NO_se_cruza_dos_veces(tienda, monkeypatch):
    _con_credito(tienda, {"26602-1T6": 1})
    _compra_facturada(tienda)
    siigo = _SiigoDeMentira()
    siigo.al_cruzar = "crea_y_muere"
    _drenar_nc(siigo, monkeypatch)
    _drenar_nc(siigo, monkeypatch, dentro_de=5)
    assert len(siigo.asientos) == 1
    siigo.al_cruzar = "ok"
    _drenar_nc(siigo, monkeypatch, dentro_de=600)
    assert len(siigo.asientos_enviados) == 1               # se adoptó
    assert _uno(tienda, "SELECT cruce_numero FROM retail.saldo_usos") == "CC-1-5701"


def _drenar_con_reloj(siigo, monkeypatch, *, dentro_de):
    """Como `_drenar_nc`, pero el reloj de «cuánto hace que se envió» corre
    con el del drenaje: si la prueba dice «30 minutos después», para el
    emisor también pasaron."""
    from datetime import datetime, timedelta, timezone
    from backend.modules.retail.infrastructure.siigo import emisor_factura
    monkeypatch.setattr(emisor_factura, "_ahora",
                        lambda: datetime.now(timezone.utc) + timedelta(minutes=dentro_de))
    return _drenar_nc(siigo, monkeypatch, dentro_de=dentro_de)


def test_la_nota_credito_del_cambio_NO_se_reenvia_antes_de_tiempo(tienda, monkeypatch):
    """Auditoría dic-2026, T4. Se reenviaba al minuto si Siigo todavía no la
    mostraba: el mecanismo que dejó 41 facturas repetidas."""
    _con_credito(tienda, {"26602-1T6": 1})
    siigo = _SiigoDeMentira()
    siigo.al_crear = "sin_respuesta"
    _drenar_con_reloj(siigo, monkeypatch, dentro_de=1)
    assert len(siigo.enviadas) == 1 and siigo.en_siigo == []
    siigo.al_crear = "ok"
    for minutos in (10, 30):
        _drenar_con_reloj(siigo, monkeypatch, dentro_de=minutos)
        assert len(siigo.enviadas) == 1, f"reenvió a los {minutos} min"
    # Pasado el plazo sin aparecer, sí se reenvía: no se queda sin nota.
    _drenar_con_reloj(siigo, monkeypatch, dentro_de=50)
    assert len(siigo.enviadas) == 2 and len(siigo.en_siigo) == 1


def test_el_cruce_sin_respuesta_NO_se_reenvia_antes_de_tiempo(tienda, monkeypatch):
    """T4 en el cruce: un asiento repetido cruza dos veces y deja la factura
    con saldo a favor."""
    _con_credito(tienda, {"26602-1T6": 1})
    _compra_facturada(tienda)
    siigo = _SiigoDeMentira()
    siigo.al_cruzar = "sin_respuesta"
    _drenar_con_reloj(siigo, monkeypatch, dentro_de=1)      # sale la nota
    _drenar_con_reloj(siigo, monkeypatch, dentro_de=5)      # primer envío
    assert len(siigo.asientos_enviados) == 1 and siigo.asientos == []
    siigo.al_cruzar = "ok"
    for minutos in (10, 30):
        _drenar_con_reloj(siigo, monkeypatch, dentro_de=minutos)
        assert len(siigo.asientos_enviados) == 1, f"reenvió a los {minutos} min"
    _drenar_con_reloj(siigo, monkeypatch, dentro_de=55)
    assert len(siigo.asientos_enviados) == 2 and len(siigo.asientos) == 1
    assert _uno(tienda, "SELECT cruce_estado FROM retail.saldo_usos") == "cruzado"


def test_una_factura_que_ya_cruzaron_a_mano_NO_se_vuelve_a_cruzar(tienda, monkeypatch):
    _con_credito(tienda, {"26602-1T6": 1})
    _compra_facturada(tienda)
    siigo = _SiigoDeMentira()
    siigo.nueva = {**siigo.nueva, "balance": 0.0}
    _drenar_nc(siigo, monkeypatch)
    _drenar_nc(siigo, monkeypatch, dentro_de=5)
    assert siigo.asientos_enviados == []
    assert _uno(tienda, "SELECT cruce_estado FROM retail.saldo_usos") == "ya_cruzada"


def test_el_anticipo_de_una_persona_no_se_cruza_con_la_factura_de_otra():
    from backend.modules.retail.infrastructure.siigo.cruce_anticipo import (
        construir_asiento,
    )
    pago = [{"id": 8316, "value": 100000.0, "due_date": "2026-10-13"}]
    f = {"name": "FV-14-15", "customer": {"identification": "1"}, "payments": pago}
    n = {"name": "NC-1-7517", "customer": {"identification": "2"}, "payments": pago}
    with pytest.raises(ValueError):
        construir_asiento(factura=f, nota_credito=n, valor_centavos=10_000_000,
                          fecha="2026-10-13", marca="x")
    # Ni por más de lo que la nota crédito dejó.
    n["customer"] = {"identification": "1"}
    with pytest.raises(ValueError):
        construir_asiento(factura=f, nota_credito=n, valor_centavos=10_000_100,
                          fecha="2026-10-13", marca="x")


# ── La segunda prenda a $1.000 ──────────────────────────────────────────────

def _promo(t, *, refs=("95613-1", "26602-1"), vigente=True):
    with t["motor"].begin() as c:
        c.execute(text("""
            INSERT INTO retail.promociones
                (id, nombre, precio_centavos, desde, hasta, referencias)
            VALUES ('segunda_1000', '2da prenda x $1.000', 100000,
                    now() - interval '1 day',
                    now() + (CASE WHEN :v THEN interval '1 day'
                                  ELSE interval '-1 hour' END),
                    :r)
        """), {"v": vigente, "r": list(refs)})


def _vender_lineas(t, lineas, pagos=None, venta="01JQ8X4T5NVE0F1R8S9V0W1X3A"):
    prefijo = _uno(t, "SELECT prefijo_factura FROM retail.cajas "
                      "WHERE id = 'arrayanes_caja1'")
    total = sum(l["cantidad"] * l["precio_unitario_centavos"] for l in lineas)
    return t["c"].post("/api/retail/ventas/cerrar", json={
        "venta_id": venta,
        "numero": f"{prefijo}-{t['turno']['consecutivo_siguiente']}",
        "tienda_id": "arrayanes", "caja_id": "arrayanes_caja1",
        "sesion_id": SESION, "ubicacion_id": "tienda:arrayanes",
        "lineas": lineas,
        "pagos": pagos or [{"medio_pago_id": "efectivo_arrayanes",
                            "monto_centavos": total, "es_efectivo": True}]})


def test_la_regla_de_la_segunda_prenda():
    from backend.modules.retail.domain.venta.promocion import (
        descuentos_segunda_a_precio as d, referencia_de,
    )
    assert referencia_de("93634-1T12") == "93634-1" and referencia_de("5353") == "5353"
    # Dos: la más barata a $1.000.
    assert d([("A", 1, 18990000), ("B", 1, 14990000)], 100000) == {"B": 14890000}
    # Dos del mismo jean son un par.
    assert d([("A", 2, 14990000)], 100000) == {"A": 14890000}
    # Tres: una sola; cuatro (189, 159, 149, 149): la 2.ª y la 4.ª.
    assert d([("A", 1, 18990000), ("B", 1, 15990000), ("C", 1, 14990000)],
             100000) == {"B": 15890000}
    assert d([("A", 1, 18990000), ("B", 1, 15990000), ("C", 2, 14990000)],
             100000) == {"B": 15890000, "C": 14890000}
    assert d([("A", 1, 18990000)], 100000) == {}


def test_la_caja_cobra_la_segunda_a_1000_aunque_la_asesora_tenga_tope(tienda):
    _promo(tienda)
    r = _vender_lineas(tienda, [
        {"sku": "95613-1T12", "cantidad": 1, "precio_unitario_centavos": 14_990_000,
         "promocion_id": "segunda_1000"},
        {"sku": "26602-1T6", "cantidad": 1, "precio_unitario_centavos": 12_990_000,
         "promocion_id": "segunda_1000"}],
        pagos=[{"medio_pago_id": "efectivo_arrayanes",
                "monto_centavos": 14_990_000 + 100_000, "es_efectivo": True}])
    assert r.status_code == 200, r.text
    assert r.json()["total_centavos"] == 15_090_000
    assert _todas(tienda, """SELECT sku, descuento_monto, total_linea, descuento_motivo
        FROM retail.venta_lineas ORDER BY orden""") == [
        ("95613-1T12", 0, 14_990_000, None),
        ("26602-1T6", 12_890_000, 100_000, "2da prenda x $1.000")]


def test_lo_que_no_esta_en_el_listado_o_una_promo_vencida_NO_pasa(tienda):
    _promo(tienda, refs=("95613-1",))
    lineas = [
        {"sku": "95613-1T12", "cantidad": 1, "precio_unitario_centavos": 14_990_000,
         "promocion_id": "segunda_1000"},
        {"sku": "26602-1T6", "cantidad": 1, "precio_unitario_centavos": 12_990_000,
         "promocion_id": "segunda_1000"}]
    r = _vender_lineas(tienda, lineas)
    assert r.status_code == 400 and "No están en la promoción" in r.text
    with tienda["motor"].begin() as c:
        c.execute(text("UPDATE retail.promociones SET hasta = now() - interval '1 minute', "
                       "desde = now() - interval '2 days'"))
    r = _vender_lineas(tienda, lineas)
    assert r.status_code == 400 and "ya no está vigente" in r.text


def test_la_promo_viaja_en_el_contexto_de_la_caja(tienda):
    _promo(tienda)
    d = tienda["c"].get("/api/retail/caja/contexto",
                        params={"caja_id": "arrayanes_caja1"}).json()
    assert d["promocion"]["id"] == "segunda_1000"
    assert d["promocion"]["precio_centavos"] == 100_000
    assert sorted(d["promocion"]["referencias"]) == ["26602-1", "95613-1"]



# ── 10 % en todo, junto a la segunda prenda ─────────────────────────────────

def _diez(t, excluidas=()):
    with t["motor"].begin() as c:
        c.execute(text("""
            INSERT INTO retail.promociones
                (id, nombre, tipo, porcentaje, desde, hasta, excluidas)
            VALUES ('diez_todo', '10% en todo', 'porcentaje', 10,
                    now() - interval '1 day', now() + interval '1 day', :e)
        """), {"e": list(excluidas)})


def test_par_del_listado_mas_una_de_afuera_es_1000_mas_10(tienda):
    """Como en la página: el par del listado deja la más barata en $1.000 y la
    de afuera lleva 10 %. Una prenda está en UNA sola promoción."""
    _promo(tienda, refs=("95613-1",))
    _diez(tienda)
    r = _vender_lineas(tienda, [
        {"sku": "95613-1T12", "cantidad": 2, "precio_unitario_centavos": 14_990_000,
         "promocion_id": "segunda_1000"},
        {"sku": "26602-1T6", "cantidad": 1, "precio_unitario_centavos": 12_990_000,
         "promocion_id": "diez_todo"}],
        pagos=[{"medio_pago_id": "efectivo_arrayanes",
                "monto_centavos": 14_990_000 + 100_000 + 11_691_000,
                "es_efectivo": True}])
    assert r.status_code == 200, r.text
    assert r.json()["total_centavos"] == 14_990_000 + 100_000 + 11_691_000
    assert _todas(tienda, """SELECT sku, descuento_monto, descuento_motivo, autorizado_por
        FROM retail.venta_lineas ORDER BY orden""") == [
        ("95613-1T12", 14_890_000, "2da prenda x $1.000", "promocion:segunda_1000"),
        ("26602-1T6", 1_299_000, "10% en todo", "promocion:diez_todo")]


def test_el_10_no_va_a_las_del_listado_ni_a_las_rebajadas(tienda):
    _promo(tienda, refs=("95613-1",))
    _diez(tienda, excluidas=("26602-1",))
    r = _vender_lineas(tienda, [
        {"sku": "95613-1T12", "cantidad": 1, "precio_unitario_centavos": 14_990_000,
         "promocion_id": "diez_todo"}])
    assert r.status_code == 400 and "segunda prenda" in r.text
    r = _vender_lineas(tienda, [
        {"sku": "26602-1T6", "cantidad": 1, "precio_unitario_centavos": 12_990_000,
         "promocion_id": "diez_todo"}])
    assert r.status_code == 400 and "rebajada" in r.text


def test_las_dos_promociones_viajan_en_el_contexto(tienda):
    _promo(tienda)
    _diez(tienda, excluidas=("12345-1",))
    d = tienda["c"].get("/api/retail/caja/contexto",
                        params={"caja_id": "arrayanes_caja1"}).json()
    assert sorted(p["id"] for p in d["promociones"]) == ["diez_todo", "segunda_1000"]
    assert d["promocion"]["id"] == "segunda_1000"
    diez = next(p for p in d["promociones"] if p["id"] == "diez_todo")
    assert (diez["porcentaje"], diez["excluidas"]) == (10.0, ["12345-1"])


# ── Porcentaje POR REFERENCIA: la Black Week (2026-11-20) ───────────────────
# Cada referencia con su descuento y cada tienda con su lista: en Florida la
# 95613-1 va al 70 % y en Arrayanes puede ir al 50 %.

def _black(t, porcentajes, tiendas=("arrayanes",), id_="black_arr"):
    import json as _json
    with t["motor"].begin() as c:
        c.execute(text("""
            INSERT INTO retail.promociones
                (id, nombre, tipo, porcentajes, tiendas, desde, hasta)
            VALUES (:id, 'Black Week', 'porcentaje_por_referencia',
                    CAST(:p AS jsonb), :t,
                    now() - interval '1 day', now() + interval '1 day')
        """), {"id": id_, "p": _json.dumps(porcentajes), "t": list(tiendas)})


def test_black_week_cada_referencia_con_su_porcentaje(tienda):
    """El 70 % pasa aunque la asesora tenga tope de 10 %: es de la tienda."""
    _black(tienda, {"95613-1": 70, "26602-1": 30})
    r = _vender_lineas(tienda, [
        {"sku": "95613-1T12", "cantidad": 1, "precio_unitario_centavos": 14_990_000,
         "promocion_id": "black_arr"},
        {"sku": "26602-1T6", "cantidad": 2, "precio_unitario_centavos": 12_990_000,
         "promocion_id": "black_arr"}],
        pagos=[{"medio_pago_id": "efectivo_arrayanes",
                "monto_centavos": 4_497_000 + 18_186_000, "es_efectivo": True}])
    assert r.status_code == 200, r.text
    assert r.json()["total_centavos"] == 4_497_000 + 18_186_000
    assert _todas(tienda, """SELECT sku, descuento_monto, descuento_motivo, autorizado_por
        FROM retail.venta_lineas ORDER BY orden""") == [
        ("95613-1T12", 10_493_000, "Black Week 70 %", "promocion:black_arr"),
        ("26602-1T6", 7_794_000, "Black Week 30 %", "promocion:black_arr")]


def test_black_week_lo_que_no_esta_en_la_lista_no_lleva_descuento(tienda):
    _black(tienda, {"95613-1": 70})
    r = _vender_lineas(tienda, [
        {"sku": "26602-1T6", "cantidad": 1, "precio_unitario_centavos": 12_990_000,
         "promocion_id": "black_arr"}])
    assert r.status_code == 400 and "no tiene descuento en Black Week" in r.text


def test_black_week_es_de_su_tienda(tienda):
    """La lista de Florida no aplica en Arrayanes."""
    _black(tienda, {"95613-1": 70}, tiendas=("florida",), id_="black_flo")
    r = _vender_lineas(tienda, [
        {"sku": "95613-1T12", "cantidad": 1, "precio_unitario_centavos": 14_990_000,
         "promocion_id": "black_flo"}])
    assert r.status_code == 400 and "ya no está vigente" in r.text


def test_black_week_viaja_en_el_contexto_con_sus_porcentajes(tienda):
    _black(tienda, {"95613-1": 70, "26602-1": 10})
    d = tienda["c"].get("/api/retail/caja/contexto",
                        params={"caja_id": "arrayanes_caja1"}).json()
    [p] = d["promociones"]
    assert (p["tipo"], p["porcentajes"]) == (
        "porcentaje_por_referencia", {"95613-1": 70.0, "26602-1": 10.0})


def test_con_black_week_y_porcentaje_general_cada_prenda_va_a_una(tienda):
    """La de la lista lleva su porcentaje; el general es para lo demás."""
    _black(tienda, {"95613-1": 70})
    _diez(tienda)
    r = _vender_lineas(tienda, [
        {"sku": "95613-1T12", "cantidad": 1, "precio_unitario_centavos": 14_990_000,
         "promocion_id": "diez_todo"}])
    assert r.status_code == 400 and "Black Week" in r.text
    r = _vender_lineas(tienda, [
        {"sku": "95613-1T12", "cantidad": 1, "precio_unitario_centavos": 14_990_000,
         "promocion_id": "black_arr"},
        {"sku": "26602-1T6", "cantidad": 1, "precio_unitario_centavos": 12_990_000,
         "promocion_id": "diez_todo"}],
        pagos=[{"medio_pago_id": "efectivo_arrayanes",
                "monto_centavos": 4_497_000 + 11_691_000, "es_efectivo": True}])
    assert r.status_code == 200, r.text


# ── Precio por color: el Bazar de Marcas ───────────────────────────────────
# Cada prenda lleva una etiqueta de color; la cajera escoge el color y el
# precio de ese color lo pone la promoción.

_COLORES = {"Rojo": 3_990_000, "Amarillo": 5_990_000, "Verde": 7_990_000}


def _colores(t, tiendas=("arrayanes",), id_="bazar_colores"):
    import json as _json
    with t["motor"].begin() as c:
        c.execute(text("""
            INSERT INTO retail.promociones
                (id, nombre, tipo, precios, tiendas, desde, hasta)
            VALUES (:id, 'Bazar', 'precio_por_color',
                    CAST(:p AS jsonb), :t,
                    now() - interval '1 day', now() + interval '1 day')
        """), {"id": id_, "p": _json.dumps(_COLORES), "t": list(tiendas)})


def test_bazar_cada_prenda_queda_en_el_precio_de_su_color(tienda):
    """Rojo $39.900 y amarillo $59.900. Pasa aunque la asesora tenga tope de
    10 %: es un precio de la tienda, no un descuento de quien cobra."""
    _colores(tienda)
    r = _vender_lineas(tienda, [
        {"sku": "95613-1T12", "cantidad": 1, "precio_unitario_centavos": 14_990_000,
         "promocion_id": "bazar_colores", "color": "Rojo"},
        {"sku": "26602-1T6", "cantidad": 2, "precio_unitario_centavos": 12_990_000,
         "promocion_id": "bazar_colores", "color": "amarillo"}],
        pagos=[{"medio_pago_id": "efectivo_arrayanes",
                "monto_centavos": 3_990_000 + 2 * 5_990_000, "es_efectivo": True}])
    assert r.status_code == 200, r.text
    assert r.json()["total_centavos"] == 3_990_000 + 2 * 5_990_000
    assert _todas(tienda, """SELECT sku, descuento_monto, descuento_motivo, autorizado_por
        FROM retail.venta_lineas ORDER BY orden""") == [
        ("95613-1T12", 11_000_000, "Rojo $39.900", "promocion:bazar_colores"),
        ("26602-1T6", 14_000_000, "Amarillo $59.900", "promocion:bazar_colores")]


def test_bazar_el_mismo_fit_en_dos_colores_va_en_la_misma_venta(tienda):
    """Una SEGUNDA SKINNY roja y otra verde: el mismo código dos veces, cada
    línea con su color y su precio (Sebastián, 2026-12-11)."""
    _colores(tienda)
    r = _vender_lineas(tienda, [
        {"sku": "95613-1T12", "cantidad": 1, "precio_unitario_centavos": 14_990_000,
         "promocion_id": "bazar_colores", "color": "Rojo"},
        {"sku": "95613-1T12", "cantidad": 1, "precio_unitario_centavos": 14_990_000,
         "promocion_id": "bazar_colores", "color": "Verde"}],
        pagos=[{"medio_pago_id": "efectivo_arrayanes",
                "monto_centavos": 3_990_000 + 7_990_000, "es_efectivo": True}])
    assert r.status_code == 200, r.text
    assert r.json()["total_centavos"] == 3_990_000 + 7_990_000
    assert _todas(tienda, """SELECT sku, descuento_monto, descuento_motivo
        FROM retail.venta_lineas ORDER BY orden""") == [
        ("95613-1T12", 11_000_000, "Rojo $39.900"),
        ("95613-1T12", 7_000_000, "Verde $79.900")]


def test_bazar_el_color_nunca_sube_un_precio(tienda):
    """Una prenda que ya vale menos que su color se vende a lo que vale."""
    _colores(tienda)
    with tienda["motor"].begin() as c:
        c.execute(text("UPDATE retail.variantes SET precio_con_iva = 3000000 "
                       "WHERE sku = '26602-1T6'"))
    r = _vender_lineas(tienda, [
        {"sku": "26602-1T6", "cantidad": 1, "precio_unitario_centavos": 3_000_000,
         "promocion_id": "bazar_colores", "color": "Amarillo"}])
    assert r.status_code == 200, r.text
    assert r.json()["total_centavos"] == 3_000_000


def test_bazar_sin_color_la_prenda_va_a_su_precio_normal(tienda):
    """La caja no la marca: no lleva promoción ni color."""
    _colores(tienda)
    r = _vender_lineas(tienda, [
        {"sku": "26602-1T6", "cantidad": 1, "precio_unitario_centavos": 12_990_000}])
    assert r.status_code == 200, r.text
    assert r.json()["total_centavos"] == 12_990_000


def test_bazar_sin_color_o_con_un_color_que_no_existe_no_cobra(tienda):
    _colores(tienda)
    for color in (None, "Azul"):
        linea = {"sku": "26602-1T6", "cantidad": 1,
                 "precio_unitario_centavos": 12_990_000,
                 "promocion_id": "bazar_colores"}
        if color:
            linea["color"] = color
        r = _vender_lineas(tienda, [linea])
        assert r.status_code == 400 and "escoge el color" in r.text


def test_bazar_los_colores_son_solo_del_bazar(tienda):
    """Los colores no aplican en las otras tiendas."""
    _colores(tienda, tiendas=("bazar",))
    r = _vender_lineas(tienda, [
        {"sku": "95613-1T12", "cantidad": 1, "precio_unitario_centavos": 14_990_000,
         "promocion_id": "bazar_colores", "color": "Rojo"}])
    assert r.status_code == 400 and "ya no está vigente" in r.text


def test_la_caja_recibe_los_precios_por_color(tienda):
    _colores(tienda)
    d = tienda["c"].get("/api/retail/caja/contexto",
                        params={"caja_id": "arrayanes_caja1"}).json()
    [p] = d["promociones"]
    assert (p["tipo"], p["precios"]) == ("precio_por_color", _COLORES)


# ── El regalo por monto: la pañoleta desde $149.900 ─────────────────────────
# En el fixture no hay P004: hace de pañoleta la 26602-1 ($129.900).

def _regalo(t, minimo=14_990_000):
    with t["motor"].begin() as c:
        c.execute(text("""
            INSERT INTO retail.promociones
                (id, nombre, tipo, minimo_centavos, desde, hasta, referencias)
            VALUES ('panoleta', 'Pañoleta de regalo', 'regalo_por_monto', :m,
                    now() - interval '1 day', now() + interval '1 day',
                    ARRAY['26602-1'])
        """), {"m": minimo})


def test_desde_el_minimo_UNA_panoleta_sale_en_cero(tienda):
    """Como en la página: una por compra. Si lleva dos, la otra se cobra."""
    _regalo(tienda)
    r = _vender_lineas(tienda, [
        {"sku": "95613-1T12", "cantidad": 1, "precio_unitario_centavos": 14_990_000},
        {"sku": "26602-1T6", "cantidad": 2, "precio_unitario_centavos": 12_990_000,
         "promocion_id": "panoleta"}],
        pagos=[{"medio_pago_id": "efectivo_arrayanes",
                "monto_centavos": 14_990_000 + 12_990_000, "es_efectivo": True}])
    assert r.status_code == 200, r.text
    assert r.json()["total_centavos"] == 14_990_000 + 12_990_000
    assert _todas(tienda, """SELECT sku, descuento_monto, descuento_motivo, autorizado_por
        FROM retail.venta_lineas ORDER BY orden""") == [
        ("95613-1T12", 0, None, None),
        ("26602-1T6", 12_990_000, "Pañoleta de regalo", "promocion:panoleta")]


def test_por_debajo_del_minimo_la_panoleta_NO_sale_gratis(tienda):
    """La pañoleta no cuenta para llegar, y lo que se mide es lo que se paga:
    una prenda de $149.900 con descuento a mano ya no llega."""
    _regalo(tienda)
    panoleta = {"sku": "26602-1T6", "cantidad": 1,
                "precio_unitario_centavos": 12_990_000, "promocion_id": "panoleta"}
    r = _vender_lineas(tienda, [panoleta])
    assert r.status_code == 400 and "el mínimo es" in r.text
    with tienda["motor"].begin() as c:
        c.execute(text("UPDATE retail.permisos_pos SET tope_descuento_pct = 60"))
    r = _vender_lineas(tienda, [
        {"sku": "95613-1T12", "cantidad": 1, "precio_unitario_centavos": 14_990_000,
         "descuento_porcentaje": "10", "descuento_motivo": "cliente frecuente"},
        panoleta])
    assert r.status_code == 400 and "el mínimo es" in r.text


def test_solo_lo_del_listado_es_regalo(tienda):
    _regalo(tienda)
    r = _vender_lineas(tienda, [
        {"sku": "95613-1T12", "cantidad": 2, "precio_unitario_centavos": 14_990_000,
         "promocion_id": "panoleta"}])
    assert r.status_code == 400 and "No es el regalo" in r.text


def test_el_regalo_viaja_en_el_contexto(tienda):
    _regalo(tienda)
    d = tienda["c"].get("/api/retail/caja/contexto",
                        params={"caja_id": "arrayanes_caja1"}).json()
    [p] = d["promociones"]
    assert (p["tipo"], p["minimo_centavos"], p["referencias"]) == (
        "regalo_por_monto", 14_990_000, ["26602-1"])


# ── La compra del Portal Mayoristas ─────────────────────────────────────────

def test_la_compra_de_MAYORISTAS_se_cambia_en_la_caja_que_atiende(tienda):
    """Como la de la página: no es de ninguna caja, se pagó por otro canal y
    sólo se devuelve como saldo a favor —por lo que pagó, a precio mayorista—."""
    from backend.modules.retail.infrastructure.siigo import facturas_tienda
    assert facturas_tienda.es_de_tienda(MAYORISTA) is not None

    r = _traer(tienda, MAYORISTA["id"], caja="arrayanes_caja1")
    assert r.status_code == 200, r.text
    assert r.json()["numero"] == "CEFE-2502"
    assert r.json()["tienda"] == "Portal mayoristas"
    venta_id = r.json()["venta_id"]

    d = tienda["c"].get("/api/retail/devoluciones/ticket/CEFE-2502",
                        params={"caja_id": "arrayanes_caja1"}).json()
    assert d["puede_efectivo"] is False
    assert "mayoristas" in d["sin_efectivo_porque"]

    def devolver(reembolso, did):
        return tienda["c"].post("/api/retail/devoluciones", json={
            "devolucion_id": did, "venta_id": venta_id,
            "seleccion": {"26602-1T6": 1}, "motivo": "talla",
            "reembolso": reembolso, "caja_id": "arrayanes_caja1"})

    r = devolver("efectivo", "01JQ8X4T5NDV0F1R8S9V0W1X3A")
    assert r.status_code == 400 and "mayoristas" in r.json()["detail"]["mensaje"]

    r = devolver("credito_tienda", "01JQ8X4T5NDV0F1R8S9V0W1X3B")
    assert r.status_code == 200, r.text
    assert _stock(tienda, "26602-1T6", "tienda:arrayanes") == 3
    [s] = tienda["c"].get("/api/retail/saldos",
                          params={"q": r.json()["saldo_codigo"]}).json()
    # Lo que pagó, no el precio de vitrina.
    assert (s["monto_centavos"], s["origen"]) == (13_491_000, "CEFE-2502")
    assert _uno(tienda, "SELECT count(*) FROM retail.movimientos_caja "
                        "WHERE tipo LIKE 'devolucion%'") == 0


# ── Una prenda, una nota crédito (auditoría POS × Siigo, 1-dic-2026) ────────
#
# ARRT-576 vendió UNA 15615-1T10. El 23-nov se acreditó a mano en Siigo
# (NC-1-7766, como anticipo); el 26-nov el POS, que no la conocía, le dio a la
# clienta otro saldo por la misma prenda (NC-1-7797) y ella lo gastó.

MANUAL = {"id": "nc-manual", "name": "NC-1-7766", "observations": "",
          "invoice": {"id": FACTURA["id"]},
          "items": [{"code": "26602-1T6", "quantity": 1.0}]}


def test_la_caja_NO_devuelve_lo_que_ya_se_acredito_a_mano_en_siigo(tienda):
    tienda["notas_siigo"].append(MANUAL)
    r = _devolver(tienda, {"26602-1T6": 1}, reembolso="credito_tienda")
    assert r.status_code == 400, r.text
    mensaje = r.json()["detail"]["mensaje"]
    assert "NC-1-7766" in mensaje and "por fuera del POS" in mensaje
    # Nada quedó: ni devolución ni saldo que la clienta pueda gastar.
    assert _uno(tienda, "SELECT count(*) FROM retail.devoluciones") == 0
    assert _uno(tienda, "SELECT count(*) FROM retail.saldos_a_favor") == 0
    # Lo que esa nota NO acreditó sí se puede devolver.
    r = _devolver(tienda, {"95613-1T12": 1}, reembolso="credito_tienda",
                  devolucion="01JQ8X4T5NDW0F1R8S9V0W1X2Y")
    assert r.status_code == 200, r.text


def test_la_nota_de_POSTVENTA_de_una_devolucion_del_POS_no_se_cuenta_dos_veces(tienda):
    """Una devolución en EFECTIVO sale con nota de Postventa, que NO lleva la
    marca «POS». Ya está en `retail.devoluciones`: si además se sumara la nota,
    la segunda de dos prendas iguales quedaría bloqueada sin razón."""
    assert _devolver(tienda, {"95613-1T12": 1}).status_code == 200      # efectivo
    tienda["notas_siigo"].append({
        "id": "nc-postventa", "name": "NC-1-7601", "invoice": {"id": FACTURA["id"]},
        "observations": "Postventa — anula ítems de TARR-11451",
        "items": [{"code": "95613-1T12", "quantity": 1.0}]})
    r = _devolver(tienda, {"95613-1T12": 1}, reembolso="credito_tienda",
                  devolucion="01JQ8X4T5NDW0F1R8S9V0W1X2Y")
    assert r.status_code == 200, r.text


def test_si_siigo_NO_contesta_la_caja_no_entrega_el_saldo(tienda, monkeypatch):
    """«Lo no verificado no autoriza»: sin poder mirar Siigo no se sabe si la
    prenda ya se acreditó. Un cambio espera un minuto; un doble crédito no se
    recupera."""
    from backend.modules.retail.infrastructure.siigo import acreditado_en_siigo

    def caido(*a, **kw):
        raise RuntimeError("Siigo HTTP 503")
    monkeypatch.setattr(acreditado_en_siigo, "notas_de_factura", caido)
    r = _devolver(tienda, {"26602-1T6": 1}, reembolso="credito_tienda")
    assert r.status_code == 503, r.text
    assert "Intenta de nuevo" in r.json()["detail"]["mensaje"]
    assert _uno(tienda, "SELECT count(*) FROM retail.devoluciones") == 0
    assert _uno(tienda, "SELECT count(*) FROM retail.saldos_a_favor") == 0


def test_el_EMISOR_no_acredita_dos_veces_aunque_la_caja_no_lo_haya_visto(
        tienda, monkeypatch):
    """Siigo no contestó en la caja (la devolución pasó); el emisor vuelve a
    mirar antes de enviar y ahí para."""
    _con_credito(tienda, {"26602-1T6": 1})
    siigo = _SiigoDeMentira()
    siigo.notas_previas = [MANUAL]
    _drenar_nc(siigo, monkeypatch)
    assert siigo.enviadas == []
    [(estado, error)] = _todas(tienda, "SELECT estado, ultimo_error FROM retail.outbox "
                                       "WHERE tipo = 'emitir_nota_credito_cambio'")
    assert estado == "fallido"
    assert "NC-1-7766" in error and "dos veces" in error


def test_el_emisor_acredita_LO_QUE_QUEDA_de_una_linea_con_dos(tienda, monkeypatch):
    """La factura trae dos 95613-1T12; a mano se acreditó una. La otra sí."""
    _con_credito(tienda, {"95613-1T12": 1})
    siigo = _SiigoDeMentira()
    siigo.notas_previas = [{**MANUAL, "items": [{"code": "95613-1T12",
                                                 "quantity": 1.0}]}]
    assert _drenar_nc(siigo, monkeypatch).procesados == 1
    [nc] = siigo.enviadas
    assert [(i["code"], i["quantity"]) for i in nc["items"]] == [("95613-1T12", 1)]


def test_la_construccion_descuenta_lo_ya_acreditado():
    from backend.modules.retail.infrastructure.siigo.factura_venta import (
        FacturaInvalida,
    )
    from backend.modules.retail.infrastructure.siigo.nota_credito_cambio import (
        construir_nota_credito_cambio as c,
    )
    args = dict(factura=FACTURA, documento_id=11817, fecha="2026-10-13",
                marca="POS CAMBIO X · Y", bodega_id=37)
    with pytest.raises(FacturaInvalida, match="NC-1-7766"):
        c(devueltas={"26602-1T6": 1}, ya_acreditadas={"26602-1t6": 1},
          notas_previas=["NC-1-7766"], **args)
    with pytest.raises(FacturaInvalida, match="dos veces"):
        c(devueltas={"95613-1T12": 2}, ya_acreditadas={"95613-1T12": 1}, **args)
    una = c(devueltas={"95613-1T12": 1}, ya_acreditadas={"95613-1T12": 1}, **args)
    assert una["items"][0]["quantity"] == 1
    # Sin nada previo, igual que siempre.
    assert c(devueltas={"26602-1T6": 1}, **args)["items"][0]["quantity"] == 1


def test_lo_acreditado_se_cuenta_por_factura_y_sin_las_del_pos():
    from backend.modules.retail.infrastructure.siigo.acreditado_en_siigo import (
        acreditado_por_codigo as a, nombres,
    )
    notas = [MANUAL,
             {"name": "NC-1-1", "invoice": {"id": "OTRA"},
              "items": [{"code": "26602-1T6", "quantity": 1.0}]},
             {"name": "NC-1-2", "invoice": FACTURA["id"], "observations": "POS CAMBIO …",
              "items": [{"code": "95613-1t12", "quantity": 2.0}]}]
    assert a(notas, factura_id=FACTURA["id"]) == {"26602-1T6": 1, "95613-1T12": 2}
    assert a(notas, factura_id=FACTURA["id"], solo_ajenas=True) == {"26602-1T6": 1}
    assert nombres(notas, factura_id=FACTURA["id"], solo_ajenas=True) == ["NC-1-7766"]


# ── La factura de la página que se BORRÓ en Siigo (FE-70572, 30-nov-2026) ───

def _con_pedido(monkeypatch):
    from backend.modules.retail.infrastructure.siigo import facturas_tienda
    con_pedido = {**FACTURA, "observations": "Orden Nº: 64429 - Medio de Pago: BANCOLOMBIA"}
    monkeypatch.setattr(facturas_tienda, "leer", lambda sid: con_pedido)
    return con_pedido


def test_si_la_factura_se_BORRO_se_usa_la_reemitida_del_mismo_pedido(tienda, monkeypatch):
    con_pedido = _con_pedido(monkeypatch)
    _con_credito(tienda, {"26602-1T6": 1})
    siigo = _SiigoDeMentira()
    siigo.borradas = {FACTURA["id"]}
    siigo.reemitidas = {"64429": [{**con_pedido, "id": "reemitida-1",
                                   "number": 11999, "name": "FV-6-11999"}]}
    assert _drenar_nc(siigo, monkeypatch).procesados == 1
    [nc] = siigo.enviadas
    assert nc["invoice"] == "reemitida-1"
    # El POS queda apuntando a la que existe, para la próxima vez.
    assert _todas(tienda, "SELECT numero, documento_externo_id FROM "
                          "retail.documentos_fiscales WHERE tipo = 'factura_electronica'"
                  ) == [("TARR-11999", "reemitida-1")]


def test_si_la_reemitida_vale_DISTINTO_no_se_adivina(tienda, monkeypatch):
    con_pedido = _con_pedido(monkeypatch)
    _con_credito(tienda, {"26602-1T6": 1})
    siigo = _SiigoDeMentira()
    siigo.borradas = {FACTURA["id"]}
    siigo.reemitidas = {"64429": [{**con_pedido, "id": "reemitida-1", "total": 999.0}]}
    _drenar_nc(siigo, monkeypatch)
    assert siigo.enviadas == []
    [(estado, error)] = _todas(tienda, "SELECT estado, ultimo_error FROM retail.outbox "
                                       "WHERE tipo = 'emitir_nota_credito_cambio'")
    assert estado == "fallido" and "vale distinto" in error
    assert _uno(tienda, "SELECT documento_externo_id FROM retail.documentos_fiscales "
                        "WHERE tipo = 'factura_electronica'") == FACTURA["id"]


def test_si_la_borrada_no_tiene_pedido_lo_DICE_en_vez_de_reintentar(tienda, monkeypatch):
    _con_credito(tienda, {"26602-1T6": 1})
    siigo = _SiigoDeMentira()
    siigo.borradas = {FACTURA["id"]}
    _drenar_nc(siigo, monkeypatch)
    assert siigo.enviadas == []
    [(estado, intentos, error)] = _todas(
        tienda, "SELECT estado, intentos, ultimo_error FROM retail.outbox "
                "WHERE tipo = 'emitir_nota_credito_cambio'")
    assert estado == "fallido" and intentos == 1 and "la borraron" in error


def test_un_envio_sin_respuesta_que_la_busqueda_por_marca_NO_ve_se_ADOPTA(
        tienda, monkeypatch):
    """La búsqueda por marca mira 20 páginas; la de notas de la factura, 40.
    Si la nota propia aparece sólo en la segunda, es ESTA nota: se adopta, no
    se toma por «otra» ni se reenvía."""
    _con_credito(tienda, {"26602-1T6": 1})
    siigo = _SiigoDeMentira()
    siigo.al_crear = "crea_y_muere"
    _drenar_con_reloj(siigo, monkeypatch, dentro_de=1)
    assert len(siigo.en_siigo) == 1
    siigo.al_crear, siigo.ciego_por_marca = "ok", True
    _drenar_con_reloj(siigo, monkeypatch, dentro_de=50)
    assert len(siigo.enviadas) == 1                   # no se reenvió
    assert _uno(tienda, "SELECT nota_credito_numero FROM retail.devoluciones"
                ) == "NC-1-7601"


def _reemitir(tienda, monkeypatch, **cambios):
    con_pedido = _con_pedido(monkeypatch)
    _con_credito(tienda, {"26602-1T6": 1})
    siigo = _SiigoDeMentira()
    siigo.borradas = {FACTURA["id"]}
    nueva = {**con_pedido, "id": "reemitida-1", "number": 11999, **cambios}
    siigo.reemitidas = {"64429": [nueva]}
    return siigo, nueva


def _fallo_del_cambio(tienda):
    [(estado, error)] = _todas(tienda, "SELECT estado, ultimo_error FROM retail.outbox "
                                       "WHERE tipo = 'emitir_nota_credito_cambio'")
    assert estado == "fallido"
    assert _uno(tienda, "SELECT documento_externo_id FROM retail.documentos_fiscales "
                        "WHERE tipo = 'factura_electronica'") == FACTURA["id"]
    return error


def test_la_reemitida_a_nombre_de_OTRA_persona_no_se_adopta(tienda, monkeypatch):
    siigo, _ = _reemitir(tienda, monkeypatch, customer={
        "identification": "999", "branch_office": 0})
    _drenar_nc(siigo, monkeypatch)
    assert siigo.enviadas == []
    assert "otra persona" in _fallo_del_cambio(tienda)


def test_la_reemitida_que_la_DIAN_no_ha_validado_no_se_adopta(tienda, monkeypatch):
    siigo, _ = _reemitir(tienda, monkeypatch, stamp={"status": "Draft"})
    _drenar_nc(siigo, monkeypatch)
    assert siigo.enviadas == []
    assert "DIAN" in _fallo_del_cambio(tienda)


def test_si_el_pedido_tiene_DOS_facturas_no_se_escoge_una(tienda, monkeypatch):
    siigo, nueva = _reemitir(tienda, monkeypatch)
    siigo.reemitidas["64429"].append({**nueva, "id": "reemitida-2"})
    _drenar_nc(siigo, monkeypatch)
    assert siigo.enviadas == []
    assert "2 veces" in _fallo_del_cambio(tienda)


def test_la_reemitida_con_OTRAS_prendas_no_se_adopta(tienda, monkeypatch):
    siigo, _ = _reemitir(tienda, monkeypatch,
                         items=[{**FACTURA["items"][0], "code": "OTRA-1T6"}])
    _drenar_nc(siigo, monkeypatch)
    assert siigo.enviadas == []
    assert "mismas prendas" in _fallo_del_cambio(tienda)
