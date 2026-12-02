"""El reloj que mantiene el inventario del POS igual al de Siigo.

Mismo molde que `planificador_outbox`: un hilo demonio en el proceso líder,
que publica su estado para que un hilo caído no pase por «todo normal».

CADA HORA. El inventario de una tienda cambia cuando llega mercancía o se hace
un traslado, que es un par de veces al día; con una hora, lo que entra por la
mañana se puede vender antes del almuerzo. Más seguido no gana nada y son 52
peticiones a Siigo cada vez.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Optional

log = logging.getLogger("retail.inventario")

__all__ = ["start", "stop", "ultimo", "correr_ahora", "INTERVALO_SEGUNDOS"]

# CADA 10 MINUTOS (era cada hora). Lo que el POS mueve —ventas, cambios,
# anulaciones— se ve al instante; esto es para lo que pasa FUERA de él:
# mercancía que llega, traslados, precios. Leer el catálogo de Siigo son unas
# decenas de peticiones; más seguido le quitaría cupo a la facturación.
INTERVALO_SEGUNDOS = int(os.environ.get("RETAIL_INVENTARIO_SEC", 600))
#  Tres minutos después de arrancar: el proceso primero atiende lo urgente.
RETRASO_INICIAL = 180

_hilo: Optional[threading.Thread] = None
_parar = threading.Event()
#  Una sola sincronización a la vez: la del reloj y la que pide una persona
#  no se pisan.
_candado = threading.Lock()

ultimo: dict = {"corrio_en": None, "ok": None, "tiendas": None, "error": None}
#  La última lista completa de productos de Siigo y cuándo se leyó.
_lectura: dict = {"productos": None, "en": None}


def correr_ahora() -> dict:
    """Una pasada. La usa el reloj y el botón del panel."""
    from backend.modules.retail.sincronizar_inventario import sincronizar

    url = os.environ.get("RETAIL_DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("Falta RETAIL_DATABASE_URL.")
    if not _candado.acquire(blocking=False):
        raise RuntimeError("Ya hay una sincronización en curso.")
    try:
        try:
            from backend.modules.retail.infrastructure.postventa import (
                devoluciones_acreditadas,
            )
            devoluciones_acreditadas.marcar(url)
        except Exception as e:  # noqa: BLE001 — no frena el inventario
            log.warning("[retail-inventario] no se pudo revisar las notas "
                        "crédito de las devoluciones: %s", e)
        try:
            # Lo que contabilidad corrige en Siigo —un correo, un nombre— no
            # tenía cómo llegar al POS: la caja no edita clientas.
            from backend.modules.retail.infrastructure.siigo import (
                clientes_corregidos,
            )
            ultimo["clientes_corregidos"] = clientes_corregidos.traer(url)
        except Exception as e:  # noqa: BLE001 — no frena el inventario
            log.warning("[retail-inventario] no se pudo traer las clientas "
                        "corregidas en Siigo: %s", e)
        # La lista de productos se trae AQUÍ y no dentro de `sincronizar`: el
        # vigía de la mañana la reusa en vez de pedirle 50 páginas más a Siigo.
        from backend.modules.retail.catalogo_desde_siigo import _traer_productos
        productos = _traer_productos()
        r = sincronizar(url, productos=productos, aplicar=True)
        _lectura.update({"productos": productos, "en": time.monotonic()})
        ultimo.update({
            "corrio_en": datetime.now(timezone.utc).isoformat(), "ok": True,
            "error": None,
            "tiendas": {t: {k: v for k, v in d.items() if k != "problemas"}
                        for t, d in r["tiendas"].items()},
            "fuera": {t: list(d.get("problemas") or [])
                      for t, d in r["tiendas"].items()}})
        for tienda, d in r["tiendas"].items():
            if d["nuevos"] or d["saldos_cambiados"] or d["puestos_en_cero"]:
                log.info("[retail-inventario] %s: %d nuevas, %d saldos, %d en "
                         "cero", tienda, d["nuevos"], d["saldos_cambiados"],
                         d["puestos_en_cero"])
        return r
    except Exception as e:  # noqa: BLE001
        ultimo.update({
            "corrio_en": datetime.now(timezone.utc).isoformat(), "ok": False,
            "error": f"{type(e).__name__}: {e}"[:300]})
        raise
    finally:
        _candado.release()


def _alerta_diaria() -> None:
    """El correo a contabilidad con lo vendido ayer sin existencia. Se intenta
    en cada pasada; `enviar_la_de_ayer` sabe si toca y si ya salió."""
    from backend.modules.retail import alerta_inventario
    url = os.environ.get("RETAIL_DATABASE_URL", "").strip()
    if not url:
        return
    r = alerta_inventario.enviar_la_de_ayer(url)
    ultimo["alerta"] = r


def _vigia_diario() -> None:
    """El vigía de la mañana (`retail/vigia.py`). Igual que la alerta: se
    intenta en cada pasada y él sabe si toca y si ya salió."""
    from backend.core.fechas import parse_iso_utc
    from backend.modules.retail import vigia
    url = os.environ.get("RETAIL_DATABASE_URL", "").strip()
    if not url:
        return
    fresca = (_lectura["productos"] is not None and _lectura["en"] is not None
              and time.monotonic() - _lectura["en"] < 30 * 60)
    sinc = {"ok": ultimo.get("ok"), "error": ultimo.get("error"),
            "fuera": ultimo.get("fuera") or {},
            "corrio_en_dt": (parse_iso_utc(ultimo["corrio_en"])
                             if ultimo.get("corrio_en") else None)}
    ultimo["vigia"] = vigia.enviar_la_de_ayer(
        url, productos=_lectura["productos"] if fresca else None,
        sincronizacion=sinc)


def _bucle() -> None:
    if _parar.wait(RETRASO_INICIAL):
        return
    while not _parar.is_set():
        try:
            correr_ahora()
        except Exception as e:  # noqa: BLE001 — el hilo no muere por una pasada
            log.error("[retail-inventario] pasada fallida: %s", e)
        try:
            _alerta_diaria()
        except Exception as e:  # noqa: BLE001
            log.error("[retail-inventario] alerta diaria fallida: %s", e)
        try:
            _vigia_diario()
        except Exception as e:  # noqa: BLE001
            log.error("[retail-vigia] vigía fallido: %s", e)
        _parar.wait(INTERVALO_SEGUNDOS)


def start() -> bool:
    global _hilo
    from backend.modules.retail.interfaces.http import dependencias
    if not dependencias.configurado():
        return False
    if _hilo is not None and _hilo.is_alive():
        return True
    _parar.clear()
    _hilo = threading.Thread(target=_bucle, daemon=True,
                             name="retail-inventario")
    _hilo.start()
    return True


def stop() -> None:
    _parar.set()
