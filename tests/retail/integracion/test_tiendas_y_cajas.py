"""Dos tiendas en la misma base: Florida y Arrayanes.

Hasta ahora el POS tenía UNA caja, cableada en variables del frontend, y todo
lo demás se apoyaba en eso: el efectivo era «el» efectivo, y la tienda, la
caja y la ubicación que mandaba el dispositivo se creían sin mirar. Con dos
tiendas eso se vuelve un error silencioso: la plata de Arrayanes en la cuenta
de Florida, o una venta de Arrayanes descontando el stock de Florida.

Lo que se prueba aquí: que la siembra crea las tiendas reales sin pisar lo
corregido a mano, que cada tienda ve SU efectivo, y que el servidor rechaza
una petición que mezcla tiendas.
"""
from __future__ import annotations

import asyncio
import os

import pytest
import pytest_asyncio

pytest.importorskip("sqlalchemy")
pytest.importorskip("fastapi")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

URL = os.environ.get("RETAIL_TEST_DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(not URL, reason="Sin RETAIL_TEST_DATABASE_URL")

SESION = "01JQ8X4T5N6P003R8S9V0W1X2Y"
VENTA = "01JQ8X4T5N7V003R8S9V0W1X2Y"
VARIANTE = "01JQ8X4T5N6P7R8S9V0W1X2Y44"
PRECIO = 10_000_000
STOCK = 5


def _leer(motor, sql, params=None):
    async def ir():
        async with motor.connect() as cn:
            return (await cn.execute(text(sql), params or {})).all()
    return asyncio.get_event_loop().run_until_complete(ir())


@pytest.fixture()
def base_vacia():
    """Sin asyncio a propósito: la siembra es síncrona, y estas pruebas no
    tienen un bucle de eventos al que colgarse."""
    from sqlalchemy import create_engine
    from backend.modules.retail.migraciones.runner import aplicar, revertir

    revertir(URL)
    aplicar(URL)
    motor = create_engine(URL, future=True)
    yield motor
    motor.dispose()
    revertir(URL)


def _leer_sync(motor, sql, params=None):
    with motor.connect() as cn:
        return cn.execute(text(sql), params or {}).all()


@pytest_asyncio.fixture()
async def entorno():
    from backend.core.security import CurrentUser, get_current_user
    from backend.modules.retail.interfaces.http import dependencias
    from backend.modules.retail.interfaces.http.router import router
    from backend.modules.retail.migraciones.runner import aplicar, revertir
    from backend.modules.retail.sembrar_tiendas import sembrar

    revertir(URL)
    aplicar(URL)
    sembrar(URL, aplicar=True)
    os.environ["RETAIL_DATABASE_URL"] = URL
    dependencias.reiniciar()

    motor = create_async_engine(URL)
    async with motor.begin() as c:
        await c.execute(text(
            "INSERT INTO retail.variantes "
            "(id,sku,referencia,talla,nombre,precio_con_iva) "
            "VALUES (:v,'92611-1T10','92611-1','10','Jean',:p)"),
            {"v": VARIANTE, "p": PRECIO})
        for ubi in ("tienda:florida", "tienda:arrayanes"):
            await c.execute(text(
                "INSERT INTO retail.stock_ubicacion "
                "(ubicacion_id,variante_id,cantidad) VALUES (:u,:v,:c)"),
                {"u": ubi, "v": VARIANTE, "c": STOCK})
        await c.execute(text(
            "INSERT INTO retail.permisos_pos (usuario_id,nombre,tiendas) "
            "VALUES ('maria','María R.','{florida,arrayanes}')"))

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        id="maria", email="maria@male.com", nombre="María R.", rol="user",
        permisos={"retail": ["ver", "modificar"]})

    with TestClient(app) as c:
        yield c, motor

    await motor.dispose()
    dependencias.reiniciar()
    revertir(URL)


def _abrir_arrayanes(c, tienda="arrayanes"):
    return c.post("/api/retail/caja/turno", json={
        "sesion_id": SESION, "tienda_id": tienda,
        "caja_id": "arrayanes_caja1"})


def _vender(c, turno, *, ubicacion):
    return c.post("/api/retail/ventas/cerrar", json={
        "venta_id": VENTA,
        "numero": f"{turno['prefijo']}-{turno['consecutivo_siguiente']}",
        "tienda_id": "arrayanes", "caja_id": "arrayanes_caja1",
        "sesion_id": SESION, "ubicacion_id": ubicacion,
        "lineas": [{"sku": "92611-1T10", "cantidad": 1,
                    "precio_unitario_centavos": PRECIO,
                    "descripcion": "Jean · 10"}],
        "pagos": [{"medio_pago_id": "efectivo_arrayanes",
                   "monto_centavos": PRECIO, "es_efectivo": True}]})


def _stock(motor, ubicacion):
    return _leer(motor, "SELECT cantidad FROM retail.stock_ubicacion "
                        "WHERE ubicacion_id=:u AND variante_id=:v",
                 {"u": ubicacion, "v": VARIANTE})[0][0]


# ── La siembra ──────────────────────────────────────────────────────────────

def test_el_ensayo_corre_todo_y_no_deja_nada(base_vacia):
    """El ensayo ejecuta los INSERT de verdad y los revierte: un error de
    columnas tiene que salir aquí, no a mitad de la aplicación en producción."""
    from backend.modules.retail.sembrar_tiendas import sembrar

    r = sembrar(URL)
    assert r["aplicado"] is False
    assert sorted(r["tiendas"]) == ["arrayanes", "bazar", "feria", "florida"]
    assert len(r["cajas"]) == 5 and len(r["ubicaciones"]) == 4
    assert _leer_sync(base_vacia, "SELECT count(*) FROM retail.tiendas")[0][0] == 0


def test_el_bazar_entra_APAGADO_y_sin_bodega_hasta_que_siigo_la_tenga(base_vacia):
    """Bodega, centro de costos y vendedor los crea contabilidad en Siigo. Con
    un id adivinado la factura saldría de otra bodega; mientras no estén, la
    caja no vende y la sincronización no toca la tienda."""
    from backend.modules.retail.sembrar_tiendas import sembrar

    sembrar(URL, aplicar=True)
    assert _leer_sync(base_vacia, "SELECT activa, siigo_documento_id, prefijo_factura "
                                  "FROM retail.cajas WHERE id = 'bazar_caja1'") == [
        (False, 27153, "BAZPOS")]
    assert _leer_sync(base_vacia, "SELECT siigo_bodega_id, siigo_vendedor_id, "
                                  "vende_con_envio FROM retail.tiendas WHERE id = 'bazar'") == [
        (None, None, False)]
    assert _leer_sync(base_vacia, "SELECT siigo_bodega_id FROM retail.ubicaciones "
                                  "WHERE id = 'tienda:bazar'") == [(None,)]
    assert sorted(r[0] for r in _leer_sync(
        base_vacia, "SELECT siigo_forma_pago_id FROM retail.medios_pago "
                    "WHERE tienda_id = 'bazar'")) == [8844, 44998]


def test_volver_a_sembrar_no_pisa_lo_corregido_a_mano(base_vacia):
    """Subir el consecutivo antes de una jornada es una corrección a mano, y
    es justo la que no se puede perder por volver a correr la siembra."""
    from backend.modules.retail.sembrar_tiendas import sembrar

    sembrar(URL, aplicar=True)

    with base_vacia.begin() as c:
        c.execute(text("UPDATE retail.tiendas SET consecutivo_externo = 1600 "
                       "WHERE id = 'florida'"))

    otra = sembrar(URL, aplicar=True)
    assert otra["tiendas"] == [] and otra["cajas"] == []
    assert _leer_sync(base_vacia, "SELECT consecutivo_externo FROM retail.tiendas "
                             "WHERE id='florida'")[0][0] == 1600


def test_florida_queda_con_los_datos_de_su_tirilla(base_vacia):
    """Las migraciones 0016 y 0018 traían estos datos como UPDATE, y sobre la
    base de producción —nueva— no tocaron ninguna fila."""
    from backend.modules.retail.sembrar_tiendas import sembrar

    sembrar(URL, aplicar=True)
    nit, techo, piso = _leer_sync(base_vacia, """
        SELECT nit, autorizacion_hasta, consecutivo_externo
          FROM retail.tiendas WHERE id = 'florida'""")[0]
    assert (nit, techo, piso) == ("901680460-1", 10000, 1536)
    prefijos = _leer_sync(base_vacia, "SELECT DISTINCT prefijo_factura "
                                 "FROM retail.cajas WHERE tienda_id='florida'")
    assert prefijos == [("FLPOS",)]      # un prefijo por tienda, las dos cajas


def test_la_feria_factura_con_lo_que_monto_contabilidad_en_siigo(base_vacia):
    """«Plaza de Wein» en Siigo: comprobante 4 (TPFE), bodega 4091, centro
    de costos 67648 y vendedor 903. Sin bodega, Siigo descontaría de
    cualquiera; con el vendedor de Florida, la factura parece de Florida."""
    from backend.modules.retail.sembrar_tiendas import sembrar

    sembrar(URL, aplicar=True)
    assert _leer_sync(base_vacia, """
        SELECT c.activa, c.siigo_documento_id, c.autorizacion_prefijo,
               t.siigo_bodega_id, u.siigo_bodega_id, t.siigo_centro_costo_id,
               t.siigo_vendedor_id
          FROM retail.cajas c
          JOIN retail.tiendas t ON t.id = c.tienda_id
          JOIN retail.ubicaciones u ON u.tienda_id = t.id
         WHERE c.id = 'feria_caja1'""")[0] == (
        True, 27153, "TPFE", 4091, 4091, 67648, 903)


def test_la_caja_de_la_feria_trae_su_resolucion(base_vacia):
    """Sin resolución la tirilla no es factura ni lleva QR: el POS sólo la
    presenta como fiscal si hay una autorización que ampare ese número. La de
    TPFE va del 1477 al 5000 (XML de la DIAN de TPFE-1479)."""
    from datetime import date

    from backend.modules.retail.sembrar_tiendas import sembrar

    sembrar(URL, aplicar=True)
    assert _leer_sync(base_vacia, """
        SELECT autorizacion_numero, autorizacion_prefijo, autorizacion_desde,
               autorizacion_hasta, autorizacion_aprobada, autorizacion_meses
          FROM retail.cajas WHERE id = 'feria_caja1'""")[0] == (
        "18764118209870", "TPFE", 1477, 5000, date(2026, 11, 5), 24)


# ── Qué ve cada tienda ──────────────────────────────────────────────────────

def test_la_lista_trae_las_cajas_activas(entorno):
    c, motor = entorno
    # `maria` está asignada a las dos tiendas (ver la siembra del entorno).
    ids = [x["caja_id"] for x in c.get("/api/retail/cajas").json()]
    assert ids == ["arrayanes_caja1", "florida_caja1", "florida_caja2"]

    async def dar_de_baja():
        async with motor.begin() as cn:
            await cn.execute(text("UPDATE retail.cajas SET activa = false "
                                  "WHERE id = 'florida_caja2'"))
    asyncio.get_event_loop().run_until_complete(dar_de_baja())
    ids = [x["caja_id"] for x in c.get("/api/retail/cajas").json()]
    assert "florida_caja2" not in ids


def test_arrayanes_ve_su_efectivo_y_no_el_de_florida(entorno):
    c, _ = entorno
    d = c.get("/api/retail/caja/contexto",
              params={"caja_id": "arrayanes_caja1"}).json()
    medios = {m["id"] for m in d["medios_pago"]}
    # Los suyos, más los que sirven en todas (Addi, Sumas, QR). Transferencia
    # no: las tiendas no la reciben.
    assert {"efectivo_arrayanes", "datafono_arrayanes", "addi"} <= medios
    assert "transferencia" not in medios
    assert not medios & {"efectivo_florida", "datafono_florida"}
    assert d["ubicacion_id"] == "tienda:arrayanes"
    assert d["tienda_id"] == "arrayanes"


def test_la_base_de_cada_tienda_entra_a_SU_efectivo(entorno):
    """Si la base se anotara contra el efectivo de la otra tienda, el arqueo
    saldría corto por la base todos los días, sin un error.

    Florida es el caso que discrimina: la consulta vieja —el primer efectivo,
    por orden e id— devolvía `efectivo_arrayanes` para las dos."""
    c, motor = entorno
    florida = "01JQ8X4T5N6P004R8S9V0W1X2Y"
    r = c.post("/api/retail/caja/turno", json={
        "sesion_id": florida, "tienda_id": "florida",
        "caja_id": "florida_caja1"})
    assert r.status_code == 200, r.text
    assert (r.json()["prefijo"], r.json()["consecutivo_siguiente"]) == ("FLPOS", 1537)

    r = _abrir_arrayanes(c)
    assert r.status_code == 200, r.text
    # ARRPOS y no TARR: durante el piloto, Siigo POS sigue facturando en
    # Arrayanes y dos papeles con el mismo número no se pueden distinguir.
    assert r.json()["prefijo"] == "ARRPOS"
    assert r.json()["consecutivo_siguiente"] == 11390   # sobre el piso

    base = dict(_leer(motor, "SELECT sesion_id, medio_pago_id "
                             "FROM retail.movimientos_caja "
                             "WHERE tipo='base_inicial'"))
    assert base == {florida: "efectivo_florida", SESION: "efectivo_arrayanes"}


# ── Lo que el servidor ya no se cree ────────────────────────────────────────

def test_no_se_abre_turno_con_la_tienda_de_otra_caja(entorno):
    c, motor = entorno
    r = _abrir_arrayanes(c, tienda="florida")
    assert r.status_code == 400, r.text
    assert "arrayanes" in r.json()["detail"]["mensaje"]
    assert _leer(motor, "SELECT count(*) FROM retail.sesiones_caja")[0][0] == 0


def test_no_se_vende_contra_el_inventario_de_otra_tienda(entorno):
    """Una tableta de Arrayanes con un dato viejo no puede descontar el stock
    de Florida. Y con la ubicación correcta, la misma venta sí entra."""
    c, motor = entorno
    turno = _abrir_arrayanes(c).json()

    r = _vender(c, turno, ubicacion="tienda:florida")
    assert r.status_code == 400, r.text
    assert _stock(motor, "tienda:florida") == STOCK

    r = _vender(c, turno, ubicacion="tienda:arrayanes")
    assert r.status_code == 200, r.text
    assert _stock(motor, "tienda:arrayanes") == STOCK - 1
    assert _stock(motor, "tienda:florida") == STOCK


# ── Comprar en una tienda, devolver en la otra ──────────────────────────────

def test_lo_comprado_en_florida_se_devuelve_en_arrayanes(entorno):
    """La plata sale del cajón de ARRAYANES y la prenda entra a SU inventario.

    Hacerlo contra la venta descuadraría las dos tiendas a la vez: a Florida
    le faltaría plata que nunca entregó y le sobraría una prenda que no tiene.
    """
    c, motor = entorno
    florida = "01JQ8X4T5N6P005R8S9V0W1X2Y"
    t = c.post("/api/retail/caja/turno", json={
        "sesion_id": florida, "tienda_id": "florida",
        "caja_id": "florida_caja1"}).json()
    numero = f"{t['prefijo']}-{t['consecutivo_siguiente']}"
    r = c.post("/api/retail/ventas/cerrar", json={
        "venta_id": VENTA, "numero": numero,
        "tienda_id": "florida", "caja_id": "florida_caja1",
        "sesion_id": florida, "ubicacion_id": "tienda:florida",
        "lineas": [{"sku": "92611-1T10", "cantidad": 1,
                    "precio_unitario_centavos": PRECIO,
                    "descripcion": "Jean · 10"}],
        "pagos": [{"medio_pago_id": "efectivo_florida",
                   "monto_centavos": PRECIO, "es_efectivo": True}]})
    assert r.status_code == 200, r.text

    # En Arrayanes todavía no hay turno: el efectivo no se puede ofrecer,
    # aunque Florida —la que vendió— sí tenga el suyo abierto.
    ticket = c.get(f"/api/retail/devoluciones/ticket/{numero}",
                   params={"caja_id": "arrayanes_caja1"}).json()
    assert ticket["puede_efectivo"] is False

    assert _abrir_arrayanes(c).status_code == 200
    ticket = c.get(f"/api/retail/devoluciones/ticket/{numero}",
                   params={"caja_id": "arrayanes_caja1"}).json()
    assert ticket["puede_efectivo"] is True

    r = c.post("/api/retail/devoluciones", json={
        "devolucion_id": "01JQ8X4T5N7D005R8S9V0W1X2Y", "venta_id": VENTA,
        "seleccion": {"92611-1T10": 1}, "motivo": "talla",
        "reembolso": "efectivo", "caja_id": "arrayanes_caja1"})
    assert r.status_code == 200, r.text
    assert r.json()["sesion_id"] == SESION          # el turno de Arrayanes

    assert _stock(motor, "tienda:arrayanes") == STOCK + 1
    assert _stock(motor, "tienda:florida") == STOCK - 1   # la venta, intacta
    salida = _leer(motor, "SELECT sesion_id, medio_pago_id, monto "
                          "FROM retail.movimientos_caja WHERE tipo='devolucion'")
    assert salida == [(SESION, "efectivo_arrayanes", -PRECIO)]
    donde = _leer(motor, "SELECT tienda_id, caja_id FROM retail.devoluciones")
    assert donde == [("arrayanes", "arrayanes_caja1")]


# ── La tienda sale de QUIEN ENTRA ───────────────────────────────────────────

def _asignar(motor, tiendas, usuario="maria"):
    async def ir():
        async with motor.begin() as c:
            await c.execute(text(
                "UPDATE retail.permisos_pos SET tiendas = :t WHERE usuario_id = :u"),
                {"t": tiendas, "u": usuario})
    asyncio.get_event_loop().run_until_complete(ir())


def test_solo_se_ven_las_cajas_de_su_tienda(entorno):
    """Un enlace se reenvía por WhatsApp y acaba abierto en la tableta de la
    otra tienda. La persona no: por eso la lista se filtra por ella."""
    c, motor = entorno
    _asignar(motor, ["arrayanes"])
    ids = [x["caja_id"] for x in c.get("/api/retail/cajas").json()]
    assert ids == ["arrayanes_caja1"]


def test_sin_tienda_asignada_no_ve_ninguna(entorno):
    """Enseñárselas todas sería invitarla a elegir mal, y elegir mal es vender
    contra el inventario de otra tienda."""
    c, motor = entorno
    _asignar(motor, [])
    assert c.get("/api/retail/cajas").json() == []


def test_no_abre_turno_en_una_tienda_que_no_es_suya(entorno):
    """La puerta va en el TURNO: es lo único que siempre ocurre con red y
    antes de cualquier venta."""
    c, motor = entorno
    _asignar(motor, ["arrayanes"])

    r = c.post("/api/retail/caja/turno", json={
        "sesion_id": "01JQ8X4T5N6P006R8S9V0W1X2Y", "tienda_id": "florida",
        "caja_id": "florida_caja1"})
    assert r.status_code == 400, r.text
    assert "no estás asignada" in r.json()["detail"]["mensaje"].lower()

    assert _abrir_arrayanes(c).status_code == 200      # la suya, sí


def test_tampoco_reanudando_el_turno_de_otra_tienda(entorno):
    """Sin esto la puerta se salta abriendo una caja que YA tenía turno, que es
    el caso más fácil de encontrar."""
    c, motor = entorno
    r = c.post("/api/retail/caja/turno", json={
        "sesion_id": "01JQ8X4T5N6P007R8S9V0W1X2Y", "tienda_id": "florida",
        "caja_id": "florida_caja1"})
    assert r.status_code == 200, r.text          # maria aún tiene las dos

    _asignar(motor, ["arrayanes"])
    r = c.post("/api/retail/caja/turno", json={
        "sesion_id": "01JQ8X4T5N6P008R8S9V0W1X2Y", "tienda_id": "florida",
        "caja_id": "florida_caja1"})
    assert r.status_code == 400, r.text


def test_un_administrador_las_ve_todas_sin_estar_asignado(entorno, monkeypatch):
    """Quien configura no tiene por qué estar asignado a una tienda."""
    from backend.core.security import CurrentUser, get_current_user
    c, motor = entorno
    _asignar(motor, [])
    c.app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        id="jefe", email="jefe@male.com", nombre="Jefe", rol="admin",
        permisos={})
    ids = [x["caja_id"] for x in c.get("/api/retail/cajas").json()]
    assert len(ids) == 4                 # Florida ×2, Arrayanes y la Feria


# ── El vuelto no es un faltante ─────────────────────────────────────────────

def test_una_venta_con_vuelto_CUADRA_con_el_cajon_contado(entorno):
    """LA PRUEBA QUE FALTABA, y que habría evitado el peor bug del módulo.

    Todas las ventas de prueba pagaban el valor exacto. En la tienda casi
    ninguna lo hace. La clienta entrega $120.000 por una prenda de $100.000,
    se lleva $20.000 de vuelto, y al cajón entran $100.000.

    El movimiento de caja se anotaba por lo ENTREGADO, así que el arqueo
    esperaba $320.000 donde había $300.000: con el cajón contado al peso, el
    cierre decía «faltan $20.000» — y se lo decía a la cajera, todos los días,
    por la suma de todos los vueltos del turno.
    """
    c, motor = entorno
    turno = _abrir_arrayanes(c).json()           # base $200.000
    r = c.post("/api/retail/ventas/cerrar", json={
        "venta_id": VENTA,
        "numero": f"{turno['prefijo']}-{turno['consecutivo_siguiente']}",
        "tienda_id": "arrayanes", "caja_id": "arrayanes_caja1",
        "sesion_id": SESION, "ubicacion_id": "tienda:arrayanes",
        "lineas": [{"sku": "92611-1T10", "cantidad": 1,
                    "precio_unitario_centavos": PRECIO,
                    "descripcion": "Jean · 10"}],
        "pagos": [{"medio_pago_id": "efectivo_arrayanes",
                   "monto_centavos": 12_000_000, "es_efectivo": True}]})
    assert r.status_code == 200, r.text
    assert r.json()["vuelto_centavos"] == 2_000_000

    # A la caja entró lo que QUEDA; la tirilla conserva lo entregado.
    assert _leer(motor, "SELECT monto FROM retail.movimientos_caja "
                        "WHERE tipo = 'venta'") == [(PRECIO,)]
    assert _leer(motor, "SELECT monto FROM retail.venta_pagos") == [(12_000_000,)]

    # El cajón de verdad: $200.000 de base + $100.000 = seis billetes de $50.000.
    cierre = c.post("/api/retail/caja/cierre", json={
        "sesion_id": SESION,
        "conteos": [{"medio_pago_id": "efectivo_arrayanes",
                     "piezas": {"5000000": 6}}]})
    assert cierre.status_code == 200, cierre.text
    assert cierre.json()["diferencia_centavos"] == 0
    assert cierre.json()["cuadro"] is True
