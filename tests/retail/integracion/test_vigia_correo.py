"""El correo del vigía, contra la base: cuándo sale, a quién y una sola vez."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine, text  # noqa: E402

URL = os.environ.get("RETAIL_TEST_DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(not URL, reason="Sin RETAIL_TEST_DATABASE_URL")
BOGOTA = timezone(timedelta(hours=-5))
SIIGO_VACIO = {"notas": [], "notas_del_dia": [], "facturas_del_dia": [], "facturas_por_id": {}}


@pytest.fixture()
def base(monkeypatch):
    from backend.modules.retail.migraciones.runner import aplicar, revertir
    from backend.modules.retail.sembrar_tiendas import sembrar
    revertir(URL)
    aplicar(URL)
    sembrar(URL, aplicar=True)
    monkeypatch.setenv("RETAIL_ALERTA_INVENTARIO_PARA", "contabilidad@male.test")
    monkeypatch.delenv("RETAIL_VIGIA_PARA", raising=False)
    yield URL


def _hoy_a_las(hora):
    return datetime.now(BOGOTA).replace(hour=hora, minute=5, second=0, microsecond=0)


def _lanzamiento(creada):
    return {"code": "16626-1T6", "name": "16626-1T6 JEAN WIDE LEG AZUL",
            "stock_control": True, "tax_included": True,
            "metadata": {"created": f"{creada}T10:00:00"},
            "prices": [{"price_list": [{"value": 149900}]}],
            "warehouses": [{"id": 32, "name": "MELONN", "quantity": 221}]}


def _correr(ahora, enviados, productos, siigo=SIIGO_VACIO, ok=True):
    from backend.modules.retail.vigia import enviar_la_de_ayer

    def enviar(**kw):
        enviados.append(kw)
        return {"ok": ok, "error": "" if ok else "resend_caido"}
    return enviar_la_de_ayer(URL, ahora=ahora, enviar=enviar, productos=productos,
                             leer=lambda dia: siigo)


def test_el_lanzamiento_solo_en_melonn_llega_al_correo_y_dice_que_hacer(base):
    ayer = (_hoy_a_las(7) - timedelta(days=1)).date().isoformat()
    enviados = []
    r = _correr(_hoy_a_las(7), enviados, [_lanzamiento(ayer)])
    assert r["enviado"] is True and r["casos"] == 1
    [correo] = enviados
    assert correo["para"] == "contabilidad@male.test"
    assert "1 cosa por revisar" in correo["asunto"]
    assert "16626-1" in correo["html"] and "MELONN 221" in correo["html"]
    assert "traslado" in correo["html"]


def test_sale_UNA_vez_por_dia_y_la_segunda_no_le_pide_nada_a_siigo(base):
    ayer = (_hoy_a_las(7) - timedelta(days=1)).date().isoformat()
    enviados, lecturas = [], []
    from backend.modules.retail.vigia import enviar_la_de_ayer

    def leer(dia):
        lecturas.append(dia)
        return SIIGO_VACIO
    kw = dict(enviar=lambda **k: enviados.append(k) or {"ok": True},
              productos=[_lanzamiento(ayer)], leer=leer)
    assert enviar_la_de_ayer(URL, ahora=_hoy_a_las(7), **kw)["enviado"] is True
    assert enviar_la_de_ayer(URL, ahora=_hoy_a_las(9), **kw) == {
        "enviado": False, "motivo": "ya se había enviado"}
    assert len(enviados) == 1 and len(lecturas) == 1


def test_sin_nada_que_revisar_no_manda_correo(base):
    enviados = []
    assert _correr(_hoy_a_las(7), enviados, [])["motivo"] == "sin casos"
    assert enviados == []


def test_antes_de_la_hora_no_sale(base):
    enviados = []
    assert _correr(_hoy_a_las(5), enviados, [])["motivo"] == "todavía no es la hora"


def test_si_el_correo_no_sale_se_reintenta(base):
    ayer = (_hoy_a_las(7) - timedelta(days=1)).date().isoformat()
    enviados = []
    with pytest.raises(RuntimeError, match="no salió"):
        _correr(_hoy_a_las(7), enviados, [_lanzamiento(ayer)], ok=False)
    assert _correr(_hoy_a_las(8), enviados, [_lanzamiento(ayer)])["enviado"] is True


def test_la_nota_a_mano_sobre_factura_de_tienda_llega_al_correo(base):
    """El comprobante de la tienda sale de `retail.cajas`, no de una lista fija."""
    motor = create_engine(URL, future=True)
    with motor.begin() as c:
        doc, tienda = c.execute(text(
            "SELECT c.siigo_documento_id, t.nombre FROM retail.cajas c "
            "JOIN retail.tiendas t ON t.id = c.tienda_id "
            "WHERE c.siigo_documento_id IS NOT NULL LIMIT 1")).one()
    motor.dispose()
    factura = {"id": "f-576", "document": {"id": doc}, "prefix": "ARRT", "number": 576,
               "items": [{"code": "15615-1T10", "quantity": 1}]}
    nota = {"id": "n1", "name": "NC-1-7766", "observations": "Anticipo", "total": 449700,
            "invoice": {"id": "f-576"}, "items": [{"code": "15615-1T10", "quantity": 1}]}
    siigo = {"notas": [nota], "notas_del_dia": [nota], "facturas_del_dia": [],
             "facturas_por_id": {"f-576": factura}}
    enviados = []
    assert _correr(_hoy_a_las(7), enviados, [], siigo=siigo)["enviado"] is True
    assert "NC-1-7766" in enviados[0]["html"] and tienda in enviados[0]["html"]
    assert "FUERA del POS" in enviados[0]["html"]
