"""Lo que Siigo YA acreditó de una factura: las notas crédito que existen allá.

POR QUÉ EXISTE (auditoría POS × Siigo de noviembre, 1-dic-2026): la factura
ARRT-576 vendió UNA 15615-1T10 y quedó acreditada DOS veces. El 23-nov alguien
hizo a mano en Siigo la NC-1-7766 (tres prendas, $449.700, como anticipo); el
26-nov la clienta llevó esa misma prenda a Florida y el POS —que sólo conoce sus
propias devoluciones— le dio otros $149.900 de saldo, que gastó ahí mismo
(NC-1-7797). Siigo aceptó las dos.

Dos sitios lo miran:
  · LA CAJA, antes de registrar la devolución: es donde se entrega el saldo, y
    un saldo entregado ya no se recupera. Ahí cuentan sólo las notas que el POS
    NO hizo (las suyas ya las sabe por `retail.devoluciones`).
  · EL EMISOR de la nota crédito, justo antes de enviarla: cuenta TODAS las que
    tiene la factura. Es la última puerta antes de la DIAN.

Lo puro (`acreditado_por_codigo`, `es_del_pos`) va aparte de la consulta a
Siigo (`notas_de_factura`) para poder probarlo sin red.
"""
from __future__ import annotations

import time
from typing import Dict, Iterable, List, Optional

__all__ = ["acreditado_por_codigo", "es_del_pos", "notas_de_factura",
           "nombres", "PAGINAS_MAXIMAS"]

#  /credit-notes no filtra por factura: hay que recorrer desde la fecha de la
#  factura. La cuenta crea ~250 al mes (nov-2026): 40 páginas de 100 cubren
#  más de un año, que es más de lo que se acepta un cambio.
PAGINAS_MAXIMAS = 40


def es_del_pos(nota: dict) -> bool:
    """Las del POS llevan su marca en `observations` («POS CAMBIO…», «POS
    ANULA…», «POS REPETIDA…»). Lo demás lo hizo una persona en Siigo, o
    Postventa."""
    return str(nota.get("observations") or "").startswith("POS ")


def _factura_de(nota: dict) -> Optional[str]:
    f = nota.get("invoice")
    if isinstance(f, dict):
        return str(f.get("id") or "") or None
    return str(f) if f else None


def acreditado_por_codigo(notas: Iterable[dict], *, factura_id: str,
                          solo_ajenas: bool = False) -> Dict[str, int]:
    """`{CÓDIGO: unidades}` que esas notas acreditan sobre `factura_id`.

    Los códigos van en MAYÚSCULA, como los compara el armado de la nota.
    `solo_ajenas`: ignora las que hizo el POS.
    """
    total: Dict[str, int] = {}
    for n in notas:
        if _factura_de(n) != factura_id:
            continue
        if solo_ajenas and es_del_pos(n):
            continue
        for it in n.get("items") or []:
            codigo = str(it.get("code") or "").strip().upper()
            cantidad = int(round(float(it.get("quantity") or 0)))
            if codigo and cantidad > 0:
                total[codigo] = total.get(codigo, 0) + cantidad
    return total


def nombres(notas: Iterable[dict], *, factura_id: str,
            solo_ajenas: bool = False) -> List[str]:
    """Los números de esas notas, para decirle a la persona cuáles son."""
    return [str(n.get("name") or n.get("id")) for n in notas
            if _factura_de(n) == factura_id
            and not (solo_ajenas and es_del_pos(n))]


def notas_de_factura(factura_id: str, *, desde: str,
                     paginas: int = PAGINAS_MAXIMAS,
                     hasta: Optional[float] = None) -> List[dict]:
    """Las notas crédito de Siigo que apuntan a `factura_id`, creadas desde
    `desde` (`AAAA-MM-DD`; la fecha de la factura: ninguna nota es anterior).

    En `/credit-notes` sólo filtra `created_start` (`date_start` se ignora:
    medido el 18-nov-2026). Si se acaban las páginas sin llegar al final,
    revienta: decir «no hay» sin haber mirado todo autorizaría un doble crédito.

    `hasta`: límite en `time.monotonic()`. Pasado, revienta con TimeoutError en
    vez de seguir paginando en segundo plano y gastando el cupo de ~1
    petición por segundo que también usa la cola.
    """
    from backend.services.siigo import siigo_get

    halladas: List[dict] = []
    for pagina in range(1, paginas + 1):
        if hasta is not None and time.monotonic() > hasta:
            raise TimeoutError("Siigo tardó demasiado en listar las notas crédito")
        if pagina > 1:
            time.sleep(0.4)        # la cuenta aguanta ~1 petición por segundo
        r = siigo_get("/credit-notes", {"created_start": desde,
                                        "page": pagina, "page_size": 100})
        filas = (r.get("results") or []) if isinstance(r, dict) else []
        halladas += [n for n in filas if _factura_de(n) == factura_id]
        if len(filas) < 100:
            return halladas
    raise RuntimeError(f"más de {paginas} páginas de notas crédito desde "
                       f"{desde}: no se pudo revisar toda la factura")
