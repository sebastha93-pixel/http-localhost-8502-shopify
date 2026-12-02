"""Panel de ventas del día — vista 8.

La prueba que justifica este archivo es la de la zona horaria. Colombia está en
UTC−5: una venta de las 7 p.m. es todavía «hoy» en Medellín pero ya es mañana
en UTC. Si el corte se hace mal, el panel se vacía a media tarde y deja de
cuadrar con el arqueo del cierre — dos números distintos para la misma
pregunta, y ninguna forma de saber cuál está mal mirando la pantalla.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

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

SESION = "01JQ8X4T5N6P7R8S9V0W1X2Y3Z"
UBICACION = "tienda:florida"
BOGOTA = timezone(timedelta(hours=-5))


def _var(n: int) -> str:
    return "01JQ8X4T5N6P%03dR8S9V0W1X2Y" % n


def _venta_id(n: int) -> str:
    return "01JQ8X4T5N7P%03dR8S9V0W1X2Y" % n


@pytest_asyncio.fixture()
async def cliente():
    from backend.core.security import CurrentUser, get_current_user
    from backend.modules.retail.interfaces.http import dependencias
    from backend.modules.retail.interfaces.http.router import router
    from backend.modules.retail.migraciones.runner import aplicar, revertir

    revertir(URL)
    aplicar(URL)
    os.environ["RETAIL_DATABASE_URL"] = URL
    dependencias.reiniciar()

    motor = create_async_engine(URL)
    semillas = [
        ("INSERT INTO retail.tiendas (id,nombre,zona_horaria) "
         "VALUES ('florida','Florida','America/Bogota')", {}),
        ("INSERT INTO retail.cajas (id,tienda_id,nombre,prefijo_factura) "
         "VALUES ('florida_caja1','florida','Caja 1','FV-20')", {}),
        # Bloque de consecutivos: en produccion lo arrienda la apertura de
        # turno. Sin el, ninguna venta pasa la validacion de numeracion.
        ("INSERT INTO retail.bloques_consecutivo "
         "(caja_id,prefijo,desde,hasta,siguiente) "
         "VALUES ('florida_caja1','FV-20',1,99999,1)", {}),
        ("INSERT INTO retail.ubicaciones (id,tipo,nombre,tienda_id) "
         "VALUES (:u,'tienda','Florida','florida')", {"u": UBICACION}),
        ("INSERT INTO retail.sesiones_caja "
         "(id,tienda_id,caja_id,numero_turno,base_inicial,abierta_por) "
         "VALUES (:s,'florida','florida_caja1',1,20000000,'maria')",
         {"s": SESION}),
        ("INSERT INTO retail.variantes "
         "(id,sku,referencia,talla,nombre,color,precio_con_iva) "
         "VALUES (:v,'92611-1T10','92611-1','10','Jean Skinny','Azul',16990000)",
         {"v": _var(1)}),
        ("INSERT INTO retail.variantes "
         "(id,sku,referencia,talla,nombre,color,precio_con_iva) "
         "VALUES (:v,'93100-2T4','93100-2','4','Falda Midi','Negro',13990000)",
         {"v": _var(2)}),
    ]
    async with motor.begin() as c:
        for sql, p in semillas:
            await c.execute(text(sql), p)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        id="maria", email="m@male.com", nombre="María", rol="user",
        permisos={"retail": ["ver", "modificar"]})

    with TestClient(app) as c:
        yield c, motor

    await motor.dispose()
    dependencias.reiniciar()
    revertir(URL)


async def _vender(motor, n: int, *, cuando: datetime, variante: str,
                  cantidad: int, precio: int, estado: str = "cerrada"):
    """Escribe la venta directamente: aquí se prueba la LECTURA, y el momento
    exacto del cierre es el dato bajo prueba — tiene que poder fijarse."""
    total = precio * cantidad
    # Anular EXIGE motivo: lo impone el esquema, y con razón — una venta que
    # desaparece sin explicación es indistinguible de un robo.
    motivo = "prueba" if estado == "anulada" else None
    async with motor.begin() as c:
        await c.execute(text("""
            INSERT INTO retail.ventas
                (id,numero,prefijo,consecutivo,tienda_id,caja_id,sesion_id,
                 cajera_id,estado,moneda,subtotal,descuento_total,total,pagado,
                 cerrada_en,motivo_anulacion)
            VALUES (:i,:num,'FV-20',:c,'florida','florida_caja1',:s,'maria',
                    :e,'COP',:t,0,:t,:t,:ts,:mot)
        """), {"i": _venta_id(n), "num": f"FV-20-{1400 + n}", "c": 1400 + n,
               "s": SESION, "e": estado, "t": total, "ts": cuando,
               "mot": motivo})
        await c.execute(text("""
            INSERT INTO retail.venta_lineas
                (id,venta_id,orden,variante_id,sku,descripcion,cantidad,
                 precio_unitario,descuento_monto,tasa_iva,base_gravable,
                 iva_monto,total_linea)
            VALUES (:i,:v,1,:var,'X','X',:cant,:p,0,19,:t,0,:t)
        """), {"i": _venta_id(n)[:22] + "0001", "v": _venta_id(n),
               "var": variante, "cant": cantidad, "p": precio, "t": total})


def _panel(c):
    r = c.get("/api/retail/panel", params={"tienda_id": "florida"})
    assert r.status_code == 200, r.text
    return r.json()


def _ahora_bogota() -> datetime:
    return datetime.now(BOGOTA)


# ── LA PRUEBA QUE IMPORTA ───────────────────────────────────────────────────

def test_una_venta_de_las_siete_de_la_noche_sigue_siendo_de_hoy(cliente):
    """Colombia es UTC−5. A las 19:00 de Medellín ya son las 00:00 en UTC.

    Con `date_trunc('day', now())` sin zona horaria, esa venta se contaría en
    el día siguiente: el panel se vaciaría cada tarde y no cuadraría con el
    arqueo del cierre, que sí se hace sobre el turno real.
    """
    c, motor = cliente
    import asyncio

    hoy = _ahora_bogota().date()
    siete_pm = datetime(hoy.year, hoy.month, hoy.day, 19, 30, tzinfo=BOGOTA)
    if siete_pm > _ahora_bogota():
        # Si la prueba corre antes de las 19:30, se usa la de ayer a esa hora
        # y se verifica lo contrario: que NO cuente. Ambas ramas dicen lo
        # mismo —el corte es el de la tienda— y la prueba no depende del reloj.
        anoche = siete_pm - timedelta(days=1)
        asyncio.get_event_loop().run_until_complete(
            _vender(motor, 1, cuando=anoche, variante=_var(1), cantidad=1,
                    precio=16990000))
        assert _panel(c)["transacciones"] == 0, (
            "está contando ventas de ayer como de hoy"
        )
        return

    asyncio.get_event_loop().run_until_complete(
        _vender(motor, 1, cuando=siete_pm, variante=_var(1), cantidad=1,
                precio=16990000))
    d = _panel(c)
    assert d["transacciones"] == 1, "perdió la venta de la tarde por la zona horaria"
    assert d["fecha"] == hoy.isoformat()


def test_lo_de_ayer_no_entra(cliente):
    c, motor = cliente
    import asyncio
    ayer = _ahora_bogota() - timedelta(days=1)
    asyncio.get_event_loop().run_until_complete(
        _vender(motor, 2, cuando=ayer, variante=_var(1), cantidad=3,
                precio=16990000))
    d = _panel(c)
    assert d["transacciones"] == 0
    assert d["ventas_centavos"] == 0
    assert d["unidades"] == 0


def test_la_fecha_que_devuelve_es_la_de_la_tienda(cliente):
    c, _ = cliente
    assert _panel(c)["fecha"] == _ahora_bogota().date().isoformat()


# ── Las cifras ──────────────────────────────────────────────────────────────

def test_las_cuatro_tarjetas(cliente):
    c, motor = cliente
    import asyncio
    ahora = _ahora_bogota()

    async def sembrar():
        await _vender(motor, 10, cuando=ahora, variante=_var(1), cantidad=2,
                      precio=16990000)                       # $339.800
        await _vender(motor, 11, cuando=ahora, variante=_var(2), cantidad=1,
                      precio=13990000)                       # $139.900
        await _vender(motor, 12, cuando=ahora, variante=_var(1), cantidad=1,
                      precio=16990000, estado="anulada")     # no cuenta

    asyncio.get_event_loop().run_until_complete(sembrar())
    d = _panel(c)

    assert d["transacciones"] == 2
    assert d["ventas_centavos"] == 33980000 + 13990000
    assert d["unidades"] == 3, "las unidades salen de las líneas, no de las ventas"
    # La anulada se cuenta aparte, no se resta en silencio de las ventas.
    assert d["anuladas"] == 1
    assert d["monto_anulado_centavos"] == 16990000


def test_el_ticket_promedio(cliente):
    c, motor = cliente
    import asyncio
    ahora = _ahora_bogota()

    async def sembrar():
        await _vender(motor, 20, cuando=ahora, variante=_var(1), cantidad=1,
                      precio=16990000)
        await _vender(motor, 21, cuando=ahora, variante=_var(2), cantidad=1,
                      precio=13990000)

    asyncio.get_event_loop().run_until_complete(sembrar())
    assert _panel(c)["ticket_promedio_centavos"] == round((16990000 + 13990000) / 2)


def test_sin_ventas_el_panel_no_se_rompe(cliente):
    """El primer minuto del día. Dividir por cero aquí dejaría la pantalla en
    blanco justo cuando la administradora abre la tienda."""
    c, _ = cliente
    d = _panel(c)
    assert d["transacciones"] == 0
    assert d["ticket_promedio_centavos"] == 0
    assert d["mas_vendidos"] == []
    # El gráfico existe igual: un día sin ventas es una respuesta, no un vacío.
    assert len(d["horas"]) >= 11


# ── El gráfico por hora ─────────────────────────────────────────────────────

def test_el_grafico_trae_el_horario_habitual_aunque_no_haya_ventas(cliente):
    c, _ = cliente
    horas = [h["hora"] for h in _panel(c)["horas"]]
    assert horas == sorted(horas)
    assert set(range(10, 21)) <= set(horas)


def test_una_venta_fuera_del_horario_NO_desaparece(cliente):
    """El prototipo dibuja 10h–20h fijas. Una venta a las 21:05 de un día de
    diciembre se perdería sin dejar rastro — y justo esas son las que hay que
    poder ver."""
    c, motor = cliente
    import asyncio
    hoy = _ahora_bogota()
    tarde = hoy.replace(hour=21, minute=5, second=0, microsecond=0)
    if tarde > hoy:                       # todavía no son las 21:05
        tarde = hoy.replace(hour=min(hoy.hour, 9), minute=0, second=0,
                            microsecond=0)
    asyncio.get_event_loop().run_until_complete(
        _vender(motor, 30, cuando=tarde, variante=_var(1), cantidad=1,
                precio=16990000))

    d = _panel(c)
    barras = {h["hora"]: h for h in d["horas"]}
    assert tarde.hour in barras, f"la venta de las {tarde.hour}h no aparece"
    assert barras[tarde.hour]["ventas_centavos"] == 16990000
    assert [h["hora"] for h in d["horas"]] == sorted(barras)


def test_las_horas_sin_venta_van_en_cero_no_ausentes(cliente):
    """Un hueco en el gráfico se lee como «no hay dato», no como «no se vendió».
    Son cosas distintas y la segunda es la que importa."""
    c, motor = cliente
    import asyncio
    ahora = _ahora_bogota()
    asyncio.get_event_loop().run_until_complete(
        _vender(motor, 40, cuando=ahora, variante=_var(1), cantidad=1,
                precio=16990000))

    d = _panel(c)
    vacias = [h for h in d["horas"] if h["ventas_centavos"] == 0]
    assert vacias, "no hay barras en cero: el gráfico está omitiendo horas"
    assert all("etiqueta" in h for h in d["horas"])


# ── Más vendidos ────────────────────────────────────────────────────────────

def test_los_mas_vendidos_van_por_UNIDADES(cliente):
    """La pregunta es «qué se está llevando la gente», que es lo que hay que
    reponer. La referencia que más factura es otra pregunta."""
    c, motor = cliente
    import asyncio
    ahora = _ahora_bogota()

    async def sembrar():
        # La falda: 5 unidades a $139.900 = $699.500
        await _vender(motor, 50, cuando=ahora, variante=_var(2), cantidad=5,
                      precio=13990000)
        # El jean: 2 unidades a $169.900 = $339.800 — factura menos.
        await _vender(motor, 51, cuando=ahora, variante=_var(1), cantidad=2,
                      precio=16990000)

    asyncio.get_event_loop().run_until_complete(sembrar())
    top = _panel(c)["mas_vendidos"]

    assert [t["referencia"] for t in top] == ["93100-2", "92611-1"]
    assert top[0]["posicion"] == 1
    assert top[0]["unidades"] == 5
    assert top[0]["nombre"] == "Falda Midi"
    assert top[0]["color"] == "Negro"
    assert top[1]["posicion"] == 2


def test_una_venta_anulada_no_aparece_entre_los_mas_vendidos(cliente):
    """Anular y volver a vender inflaría el ranking al doble."""
    c, motor = cliente
    import asyncio
    ahora = _ahora_bogota()
    asyncio.get_event_loop().run_until_complete(
        _vender(motor, 60, cuando=ahora, variante=_var(1), cantidad=9,
                precio=16990000, estado="anulada"))
    assert _panel(c)["mas_vendidos"] == []


def test_las_tallas_de_una_misma_referencia_se_suman(cliente):
    """La administradora repone por REFERENCIA. Ver el mismo jean tres veces,
    una por talla, oculta que es el más vendido del día."""
    c, motor = cliente
    import asyncio

    async def sembrar():
        async with motor.begin() as cn:
            await cn.execute(text("""
                INSERT INTO retail.variantes
                    (id,sku,referencia,talla,nombre,color,precio_con_iva)
                VALUES (:v,'92611-1T4','92611-1','4','Jean Skinny','Azul',16990000)
            """), {"v": _var(3)})
        ahora = _ahora_bogota()
        await _vender(motor, 70, cuando=ahora, variante=_var(1), cantidad=2,
                      precio=16990000)
        await _vender(motor, 71, cuando=ahora, variante=_var(3), cantidad=3,
                      precio=16990000)

    asyncio.get_event_loop().run_until_complete(sembrar())
    top = _panel(c)["mas_vendidos"]
    assert len(top) == 1
    assert top[0]["referencia"] == "92611-1"
    assert top[0]["unidades"] == 5


def test_una_tienda_que_no_existe_lo_dice(cliente):
    c, _ = cliente
    r = c.get("/api/retail/panel", params={"tienda_id": "no_existe"})
    assert r.status_code == 400
    assert "no_existe" in r.json()["detail"]["mensaje"]


# ── Las ventas de hoy, para quien supervisa ────────────────────────────────

def _ventas_de_hoy(c, tienda="florida"):
    return c.get("/api/retail/panel/ventas", params={"tienda_id": tienda})


def test_el_panel_lista_las_ventas_de_hoy_y_NO_las_de_ayer(cliente):
    c, motor = cliente
    import asyncio
    ahora = _ahora_bogota()
    corre = asyncio.get_event_loop().run_until_complete
    corre(_vender(motor, 1, cuando=ahora - timedelta(minutes=1),
                  variante=_var(1), cantidad=2, precio=10000000))
    corre(_vender(motor, 2, cuando=ahora - timedelta(days=1),
                  variante=_var(1), cantidad=1, precio=10000000))
    r = _ventas_de_hoy(c)
    assert r.status_code == 200, r.text
    d = r.json()
    assert [(v["venta_id"], v["unidades"]) for v in d["ventas"]] == [
        (_venta_id(1), 2)]
    # María no está inscrita con permiso de anular: ve, pero no anula.
    assert d["puede_anular"] is False
    assert d["ventas"][0]["factura"] is None


def test_quien_tiene_el_permiso_en_ESA_tienda_puede_anular_desde_el_panel(cliente):
    c, motor = cliente
    import asyncio

    async def inscribir(tiendas):
        async with motor.begin() as x:
            await x.execute(text("DELETE FROM retail.permisos_pos"))
            await x.execute(text(
                "INSERT INTO retail.permisos_pos (usuario_id,nombre,tiendas,"
                "puede_anular_venta) VALUES ('maria','María',:t,true)"),
                {"t": tiendas})
    corre = asyncio.get_event_loop().run_until_complete
    corre(inscribir(["florida"]))
    assert _ventas_de_hoy(c).json()["puede_anular"] is True
    # Con el permiso, pero en OTRA tienda: esta ni la ve.
    corre(inscribir(["arrayanes"]))
    assert _ventas_de_hoy(c).status_code == 403


# ── Filtros: fechas, horas y fit ────────────────────────────────────────────

def _con_fits(motor):
    import asyncio

    async def ir():
        async with motor.begin() as c:
            await c.execute(text("UPDATE retail.variantes SET categoria = 'SKINNY' "
                                 "WHERE id = :v"), {"v": _var(1)})
            await c.execute(text("UPDATE retail.variantes SET categoria = 'WIDE LEG' "
                                 "WHERE id = :v"), {"v": _var(2)})
    asyncio.get_event_loop().run_until_complete(ir())


def _panel_con(c, **filtros):
    r = c.get("/api/retail/panel", params={"tienda_id": "florida", **filtros})
    assert r.status_code == 200, r.text
    return r.json()


def test_el_panel_se_puede_pedir_por_un_RANGO_de_fechas(cliente):
    c, motor = cliente
    import asyncio
    corre = asyncio.get_event_loop().run_until_complete
    hoy = _ahora_bogota().replace(hour=11, minute=0, second=0, microsecond=0)
    corre(_vender(motor, 1, cuando=hoy, variante=_var(1), cantidad=1,
                  precio=10000000))
    corre(_vender(motor, 2, cuando=hoy - timedelta(days=1), variante=_var(1),
                  cantidad=2, precio=10000000))
    corre(_vender(motor, 3, cuando=hoy - timedelta(days=9), variante=_var(1),
                  cantidad=4, precio=10000000))
    ayer = (hoy - timedelta(days=1)).date().isoformat()

    assert _panel_con(c)["transacciones"] == 1                 # sin filtros: hoy
    d = _panel_con(c, desde=ayer, hasta=hoy.date().isoformat())
    assert (d["transacciones"], d["unidades"], d["ventas_centavos"]) == (
        2, 3, 30000000)
    assert (d["desde"], d["hasta"]) == (ayer, hoy.date().isoformat())
    # En un rango viene el día a día.
    assert [(x["fecha"], x["unidades"]) for x in d["por_dia"]] == [
        (ayer, 2), (hoy.date().isoformat(), 1)]
    # Un solo día del pasado.
    assert _panel_con(c, desde=ayer, hasta=ayer)["unidades"] == 2


def test_el_panel_se_puede_recortar_por_HORAS(cliente):
    c, motor = cliente
    import asyncio
    corre = asyncio.get_event_loop().run_until_complete
    ayer = (_ahora_bogota() - timedelta(days=1)).replace(
        minute=30, second=0, microsecond=0)
    corre(_vender(motor, 1, cuando=ayer.replace(hour=10), variante=_var(1),
                  cantidad=1, precio=10000000))
    corre(_vender(motor, 2, cuando=ayer.replace(hour=17), variante=_var(1),
                  cantidad=3, precio=10000000))
    dia = ayer.date().isoformat()
    d = _panel_con(c, desde=dia, hasta=dia, hora_desde=15, hora_hasta=19)
    assert (d["transacciones"], d["unidades"]) == (1, 3)
    assert [h["hora"] for h in d["horas"]] == [15, 16, 17, 18, 19]
    assert _panel_con(c, desde=dia, hasta=dia)["unidades"] == 4


def test_las_ventas_por_FIT_y_el_filtro_de_un_fit(cliente):
    c, motor = cliente
    import asyncio
    corre = asyncio.get_event_loop().run_until_complete
    _con_fits(motor)
    ahora = _ahora_bogota() - timedelta(minutes=2)
    corre(_vender(motor, 1, cuando=ahora, variante=_var(1), cantidad=3,
                  precio=10000000))                           # SKINNY
    corre(_vender(motor, 2, cuando=ahora, variante=_var(2), cantidad=1,
                  precio=20000000))                           # WIDE LEG
    d = _panel_con(c)
    assert [(f["categoria"], f["unidades"], f["valor_centavos"],
             f["participacion"]) for f in d["por_fit"]] == [
        ("SKINNY", 3, 30000000, 75), ("WIDE LEG", 1, 20000000, 25)]
    assert d["categorias"] == ["SKINNY", "WIDE LEG"]
    # Con un fit elegido, las cifras son las de ESAS prendas.
    s = _panel_con(c, categoria="WIDE LEG")
    assert (s["ventas_centavos"], s["unidades"], s["transacciones"]) == (
        20000000, 1, 1)
    assert [m["referencia"] for m in s["mas_vendidos"]] == ["93100-2"]
    # La tabla de fits sigue completa: es la que deja compararlos.
    assert len(s["por_fit"]) == 2


def test_una_factura_vieja_traida_para_un_cambio_NO_es_venta_del_panel(cliente):
    c, motor = cliente
    import asyncio
    corre = asyncio.get_event_loop().run_until_complete
    ahora = _ahora_bogota() - timedelta(minutes=2)
    corre(_vender(motor, 1, cuando=ahora, variante=_var(1), cantidad=1,
                  precio=10000000))

    async def marcar():
        async with motor.begin() as x:
            await x.execute(text("UPDATE retail.ventas SET origen = 'siigo_pos'"))
    corre(marcar())
    assert _panel_con(c)["transacciones"] == 0


# ── Venta neta: ventas − devoluciones (auditoría nov-2026) ──────────────────
#
# El panel sumaba las ventas cerradas y NO restaba las devoluciones. En un
# cambio, la prenda nueva contaba como venta y la devuelta nunca se descontaba:
# en noviembre el panel quedó $3,1 M por encima de Siigo en Arrayanes y $3,6 M
# en Florida, justo el valor de los cambios.

async def _devolver(motor, n: int, *, venta: int, cuando: datetime,
                    variante: str, cantidad: int, precio: int,
                    tienda: str = "florida"):
    total = precio * cantidad
    dev = "01JQ8X4T5N8D%03dR8S9V0W1X2Y" % n
    async with motor.begin() as c:
        await c.execute(text("""
            INSERT INTO retail.devoluciones
                (id, venta_id, numero_venta, tienda_id, usuario_id, motivo,
                 reembolso, total, unidades, creada_en)
            VALUES (:d, :v, :num, :t, 'maria', 'talla', 'credito_tienda',
                    :tot, :u, :ts)
        """), {"d": dev, "v": _venta_id(venta), "num": f"FV-20-{1400 + venta}",
               "t": tienda, "tot": total, "u": cantidad, "ts": cuando})
        await c.execute(text("""
            INSERT INTO retail.devolucion_lineas
                (devolucion_id, sku, variante_id, cantidad, precio_unitario_con_iva)
            VALUES (:d, 'X', :var, :cant, :p)
        """), {"d": dev, "var": variante, "cant": cantidad, "p": precio})


def test_la_venta_neta_RESTA_las_devoluciones_del_periodo(cliente):
    c, motor = cliente
    import asyncio
    corre = asyncio.get_event_loop().run_until_complete
    ahora = _ahora_bogota() - timedelta(minutes=5)
    corre(_vender(motor, 1, cuando=ahora, variante=_var(1), cantidad=2,
                  precio=10000000))                          # $200.000
    corre(_vender(motor, 2, cuando=ahora, variante=_var(2), cantidad=1,
                  precio=5000000))                           # $50.000
    corre(_devolver(motor, 1, venta=1, cuando=ahora, variante=_var(1),
                    cantidad=1, precio=10000000))            # devuelve $100.000
    d = _panel(c)
    assert d["ventas_centavos"] == 25000000                  # la bruta, igual
    assert (d["devoluciones"], d["monto_devuelto_centavos"]) == (1, 10000000)
    assert d["venta_neta_centavos"] == 15000000


def test_se_resta_el_dia_de_la_DEVOLUCION_no_el_de_la_venta(cliente):
    """Como la nota crédito en Siigo: lleva la fecha de cuando se hizo."""
    c, motor = cliente
    import asyncio
    corre = asyncio.get_event_loop().run_until_complete
    hoy = _ahora_bogota() - timedelta(minutes=5)
    corre(_vender(motor, 1, cuando=hoy - timedelta(days=3), variante=_var(1),
                  cantidad=1, precio=10000000))
    corre(_devolver(motor, 1, venta=1, cuando=hoy, variante=_var(1),
                    cantidad=1, precio=10000000))
    d = _panel(c)
    assert d["ventas_centavos"] == 0 and d["monto_devuelto_centavos"] == 10000000
    assert d["venta_neta_centavos"] == -10000000


def test_el_cambio_de_una_compra_de_la_PAGINA_no_resta_de_la_tienda(cliente):
    """La factura vieja traída para un cambio no es venta de la tienda, y su
    nota crédito va contra la factura de la página: no se resta aquí. La prenda
    nueva sí es venta de la tienda."""
    c, motor = cliente
    import asyncio
    corre = asyncio.get_event_loop().run_until_complete
    ahora = _ahora_bogota() - timedelta(minutes=5)
    corre(_vender(motor, 1, cuando=ahora, variante=_var(1), cantidad=1,
                  precio=10000000))

    async def marcar():
        async with motor.begin() as x:
            await x.execute(text("UPDATE retail.ventas SET origen = 'siigo_pos'"))
    corre(marcar())
    corre(_devolver(motor, 1, venta=1, cuando=ahora, variante=_var(1),
                    cantidad=1, precio=10000000))
    d = _panel(c)
    assert d["devoluciones"] == 0 and d["venta_neta_centavos"] == 0


def test_con_un_fit_elegido_solo_resta_las_prendas_de_ese_fit(cliente):
    c, motor = cliente
    import asyncio
    corre = asyncio.get_event_loop().run_until_complete
    _con_fits(motor)
    ahora = _ahora_bogota() - timedelta(minutes=5)
    corre(_vender(motor, 1, cuando=ahora, variante=_var(1), cantidad=2,
                  precio=10000000))                           # SKINNY
    corre(_vender(motor, 2, cuando=ahora, variante=_var(2), cantidad=1,
                  precio=20000000))                           # WIDE LEG
    corre(_devolver(motor, 1, venta=1, cuando=ahora, variante=_var(1),
                    cantidad=1, precio=10000000))
    s = _panel_con(c, categoria="WIDE LEG")
    assert s["monto_devuelto_centavos"] == 0 and s["venta_neta_centavos"] == 20000000
    k = _panel_con(c, categoria="SKINNY")
    assert k["monto_devuelto_centavos"] == 10000000
    assert k["venta_neta_centavos"] == 10000000
