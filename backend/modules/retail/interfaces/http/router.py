"""API HTTP del módulo retail.

FORMA DE LA API. Una venta llega **completa** en una sola petición, no
construida línea por línea desde el servidor. No es una simplificación: es lo
que exige el diseño offline-first (ADR-005). El carrito vive en el
dispositivo, en IndexedDB, y sobrevive a que se caiga internet a mitad de la
venta. Un carrito que viviera en el servidor obligaría a estar conectado para
poder vender, que es justo lo que este POS no puede permitirse.

De ahí sale la otra propiedad: el `venta_id` lo genera el dispositivo, así que
esta petición es idempotente. Reintentarla veinte veces produce una venta.
"""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy.exc import IntegrityError
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.core.security import CurrentUser, require_permission
from backend.modules.retail.application.comandos.cerrar_venta import (
    CerrarVenta,
    RelojDelSistema,
)
from backend.modules.retail.application.comandos.clientes import (
    BuscarClientes,
    CrearCliente,
)
from backend.modules.retail.application.consultas.buscar_producto import BuscarProducto
from backend.modules.retail.application.consultas.listar_referencias import (
    ListarReferencias,
)
from backend.modules.retail.domain.shared.dinero import Dinero
from backend.modules.retail.domain.shared.sku import Sku
from backend.modules.retail.domain.venta.descuento import Descuento
from backend.modules.retail.domain.venta.errores import (
    ReglaDeNegocio,
    RequiereAutorizacion,
)
from backend.modules.retail.domain.venta.venta import Venta
from backend.modules.retail.interfaces.http.dependencias import (
    unidad_de_trabajo,
    sesion_lectura,
)

router = APIRouter(prefix="/api/retail", tags=["retail"])


# ── Contratos ───────────────────────────────────────────────────────────────

class LineaEntrada(BaseModel):
    sku: str
    cantidad: int = Field(gt=0)
    precio_unitario_centavos: int = Field(ge=0)
    tasa_iva: str = "19"
    descripcion: str = ""
    descuento_porcentaje: Optional[str] = None
    descuento_valor_centavos: Optional[int] = None
    descuento_motivo: Optional[str] = None
    obsequio: bool = False
    #  La caja marca las líneas que entran a la promoción vigente. El
    #  descuento NO viaja: lo vuelve a calcular el servidor.
    promocion_id: Optional[str] = None
    #  El color de la etiqueta, en una promoción de precio por color (el
    #  Bazar). Lo escoge la cajera; el precio de ese color lo pone el servidor.
    color: Optional[str] = Field(default=None, max_length=40)


class PagoEntrada(BaseModel):
    medio_pago_id: str
    monto_centavos: int = Field(gt=0)
    es_efectivo: bool = False
    referencia: Optional[str] = None


class EntregaEntrada(BaseModel):
    """A dónde va una venta con envío. Lo justo para entregarla."""

    destinatario: str = Field(min_length=3, max_length=120)
    telefono: str = Field(min_length=7, max_length=20)
    direccion: str = Field(min_length=5, max_length=200)
    complemento: str = Field("", max_length=120)
    ciudad: str = Field(min_length=2, max_length=80)
    departamento: str = Field(min_length=2, max_length=80)


class VentaEntrada(BaseModel):
    """La venta completa, tal como la armó el dispositivo."""

    venta_id: str = Field(description="ULID generado en el dispositivo")
    numero: str
    tienda_id: str
    caja_id: str
    sesion_id: str
    ubicacion_id: str
    cliente_id: Optional[str] = None
    dispositivo_id: Optional[str] = None
    moneda: str = "COP"
    # `fuera_de_linea` cuando la venta se cobró sin red y llegó por la cola.
    # Lo dice el dispositivo porque es el único que lo sabe: al servidor le
    # llega igual en los dos casos, y sin esto TODAS las ventas parecen hechas
    # con conexión — incluidas las que se cobraron sin poder ver el stock.
    origen: str = "en_linea"
    # `envio`: la prenda no está en la tienda; sale de la bodega de la tienda
    # en línea y se le manda a la clienta. Exige `entrega`. Ver `envio.py`.
    canal: str = "mostrador"
    entrega: Optional[EntregaEntrada] = None
    lineas: List[LineaEntrada]
    pagos: List[PagoEntrada]


class TicketSalida(BaseModel):
    venta_id: str
    numero: str
    total_centavos: int
    pagado_centavos: int
    vuelto_centavos: int
    iva_centavos: int
    descuento_centavos: int
    estado_fiscal: str
    duplicada: bool = False


class ResultadoBusqueda(BaseModel):
    variante_id: str
    sku: str
    referencia: str
    talla: str
    color: str
    nombre: str
    precio_con_iva_centavos: int
    disponible: int
    es_escaneo: bool


# ── Catálogo ────────────────────────────────────────────────────────────────

@router.get("/catalogo/buscar", response_model=List[ResultadoBusqueda])
async def buscar(
    q: str = Query(min_length=1),
    ubicacion_id: str = Query(),
    limite: int = Query(default=24, le=60),
    sesion=Depends(sesion_lectura),
    _: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Respaldo del buscador. En operación normal esto no se llama: el
    dispositivo busca en su copia local y no viaja a la red (ADR-009)."""
    resultados = await BuscarProducto(sesion).ejecutar(
        q, ubicacion_id=ubicacion_id, limite=limite)
    return [
        ResultadoBusqueda(
            **{k: v for k, v in r.__dict__.items()
               if k not in ("tasa_iva", "codigo_barras")},
        )
        for r in resultados
    ]


# El catálogo YA guarda el precio de vitrina: no hay nada que convertir. Antes
# aquí se sumaba el IVA a una base, y ese viaje no siempre regresaba — de ahí
# salían los «$139.900,01» de la rejilla.


# ── Ventas ──────────────────────────────────────────────────────────────────

@router.post("/ventas/cerrar", response_model=TicketSalida)
async def cerrar_venta(
    entrada: VentaEntrada,
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Cierra una venta completa. Idempotente por `venta_id`.

    Devuelve el ticket de inmediato: el documento fiscal queda encolado y lo
    emite el worker (ADR-002). Esperar a Siigo aquí convertiría 800 ms en lo
    que Siigo quiera ese día.
    """
    # Idempotencia: si esta venta ya se cerró, se devuelve su ticket en vez de
    # un error. El dispositivo reintenta por diseño y no puede distinguir
    # «no llegó» de «llegó y se perdió la respuesta».
    async with uow as t:
        ya = await t.ventas.obtener(entrada.venta_id)
    if ya is not None and ya.estado.value != "borrador":
        return TicketSalida(
            venta_id=ya.id, numero=ya.numero,
            total_centavos=ya.total().centavos,
            pagado_centavos=ya.pagado().centavos,
            vuelto_centavos=ya.vuelto().centavos,
            iva_centavos=ya.iva_total().centavos,
            descuento_centavos=ya.descuento_total().centavos,
            estado_fiscal=ya.estado_fiscal.value, duplicada=True,
        )

    try:
        async with uow as t:
            await _exigir_misma_tienda(
                t, tienda_id=entrada.tienda_id, caja_id=entrada.caja_id,
                ubicacion_id=entrada.ubicacion_id)
            # De dónde sale la prenda: del estante de la tienda, o —si es
            # una venta con envío— de la bodega de la tienda en línea.
            ubicacion_salida, entrega = await _resolver_envio(t, entrada, usuario)
        venta, variante_por_sku = await _armar(entrada, uow, usuario.id)
        await _exigir_numero_arrendado(uow, venta)
        resultado = await CerrarVenta(uow, reloj=RelojDelSistema()).ejecutar(
            venta, variante_por_sku=variante_por_sku,
            ubicacion_id=ubicacion_salida, usuario_id=usuario.id,
            entrega=entrega)
    except RequiereAutorizacion as e:
        # Ya no hay diálogo de PIN que abrir: la vía es que entre alguien con
        # un tope mayor. La bandera se conserva para que la pantalla lo diga
        # así en vez de pintar un error rojo sin salida.
        raise HTTPException(403, {"error": "sobre_el_tope",
                                  "mensaje": str(e),
                                  "accion_sugerida": "entrar_con_otro_usuario"})
    except ReglaDeNegocio as e:
        raise HTTPException(400, {"error": "regla_de_negocio",
                                  "mensaje": str(e)})
    except IntegrityError as e:
        # El índice único del número es la última red, y saltaba como un 500
        # sin explicación. Que llegue aquí significa que dos ventas DISTINTAS
        # traen el mismo número: un dispositivo con el bloque desincronizado.
        if "ux_venta_numero" not in str(e):
            raise
        raise HTTPException(409, {
            "error": "numero_repetido",
            "mensaje": f"El número {entrada.numero} ya está usado por otra "
                       f"venta. Vuelve a abrir el turno para pedir numeración "
                       f"nueva; la venta no se registró.",
            "accion_sugerida": "reabrir_turno"})

    # La factura no espera al reloj de dos minutos: la clienta está ahí. No
    # bloquea la respuesta —el ticket sale ya— y si falla, el reloj la recoge.
    try:
        from backend.modules.retail.infrastructure import planificador_outbox
        planificador_outbox.empujar()
    except Exception:  # noqa: BLE001 — la venta ya quedó; esto es cortesía
        pass

    return TicketSalida(
        venta_id=resultado.venta_id, numero=resultado.numero,
        total_centavos=resultado.total_centavos,
        pagado_centavos=venta.pagado().centavos,
        vuelto_centavos=resultado.vuelto_centavos,
        iva_centavos=venta.iva_total().centavos,
        descuento_centavos=venta.descuento_total().centavos,
        estado_fiscal=resultado.estado_fiscal,
    )


async def _exigir_numero_arrendado(uow, venta) -> None:
    """El número llega en la petición; hay que comprobar de dónde salió.

    El dispositivo numera sin red dentro del bloque que arrendó — ese es todo
    el punto del diseño offline. Pero aceptar cualquier número deja que un
    cliente con un error (o modificado) numere encima de la otra caja o fuera
    de todo rango, y eso no se descubre hasta que alguien cuadra la numeración
    meses después.

    NO se exige que sea el bloque VIGENTE: una venta hecha sin red puede llegar
    cuando la caja ya renovó, y rechazarla ahí sería perder justo la venta que
    todo esto existe para no perder.
    """
    async with uow as t:
        ok = await t.consecutivos.pertenece_a_un_bloque(
            caja_id=venta.caja_id, prefijo=venta.prefijo,
            consecutivo=venta.consecutivo)
    if not ok:
        raise ReglaDeNegocio(
            f"El número {venta.numero} no sale de ningún bloque arrendado por "
            f"esta caja. Vuelve a abrir el turno para pedir uno."
        )


async def _armar(entrada: VentaEntrada, uow, usuario_id: str) -> tuple:
    """Reconstruye el agregado desde el cuerpo de la petición.

    Los precios los manda el dispositivo porque los congeló al agregar la
    prenda al carrito. Cambiar el precio del catálogo a mitad de una venta no
    puede cambiar lo que la cajera ya le dijo a la clienta.
    """
    venta = Venta.abrir(
        id=entrada.venta_id, numero=entrada.numero, tienda_id=entrada.tienda_id,
        caja_id=entrada.caja_id, sesion_id=entrada.sesion_id,
        cajera_id=usuario_id, moneda=entrada.moneda,
        dispositivo_id=entrada.dispositivo_id,
        origen=("fuera_de_linea" if entrada.origen == "fuera_de_linea"
                else "en_linea"))
    if entrada.cliente_id:
        venta.asignar_cliente(entrada.cliente_id)

    skus = [l.sku for l in entrada.lineas]
    # UNA VENTA CON ENVÍO SE COMPRUEBA CONTRA LA TIENDA EN LÍNEA, AHORA: que
    # la prenda exista allá, que haya existencia y a cuánto está hoy. Lo que
    # vio la vendedora al buscar pudo cambiar mientras la clienta decidía.
    en_linea = (await _comprobar_en_linea(entrada.lineas)
                if entrada.canal == "envio" else None)
    async with uow as t:
        from sqlalchemy import text as _t
        if en_linea is not None:
            await _asegurar_variantes(t, en_linea)
        filas = (await t.sesion.execute(_t("""
            SELECT id, sku, precio_con_iva, tasa_iva
              FROM retail.variantes WHERE sku = ANY(:skus)
        """), {"skus": skus})).mappings().all()
        # EL TOPE SE LEE AQUÍ, no llega en el cuerpo. Antes viajaba como
        # `tope_descuento` desde el navegador: un cliente modificado que
        # mandara "100" aprobaba cualquier descuento solo. Con el PIN eso
        # quedaba tapado —hacía falta la firma igual—; sin PIN, el tope es EL
        # control, y un control que el cliente se autoasigna no es un control.
        tope = Decimal(str((await t.sesion.execute(_t("""
            SELECT coalesce(tope_descuento_pct, 0) FROM retail.permisos_pos
             WHERE usuario_id = :u AND activo
        """), {"u": usuario_id})).scalar() or 0))
        # LAS PROMOCIONES DE LA TIENDA NO VIAJAN CON EL ENVÍO (Sebastián,
        # 2026-11-17): lo que se manda a domicilio lleva el precio de la web
        # de ese día y nada más. Sin promociones vigentes, una línea que
        # llegue marcada con una se rechaza más abajo.
        promos = ([] if en_linea is not None
                  else await _promociones_vigentes(t.sesion, entrada.tienda_id))
    # Se indexa por el SKU NORMALIZADO (Sku.parsear → strip+upper), el mismo que
    # usa CerrarVenta para el lookup (linea.sku.codigo). Antes se indexaba por el
    # SKU crudo de la BD y el guardián comparaba crudo: si un SKU guardado tenía
    # minúsculas/espacios el guardián pasaba, pero el lookup normalizado reventaba
    # con KeyError (500). Ahora guardián y lookup usan la misma llave.
    variante_por_sku = {Sku.parsear(f["sku"]).codigo: f["id"] for f in filas}
    catalogo = {Sku.parsear(f["sku"]).codigo: (int(f["precio_con_iva"]), str(f["tasa_iva"]))
                for f in filas}

    faltan = [el.sku for el in entrada.lineas
              if Sku.parsear(el.sku).codigo not in variante_por_sku]
    if faltan:
        raise ReglaDeNegocio(
            f"Estas referencias no están en el catálogo: {', '.join(faltan)}")

    if en_linea is not None:
        # EL PRECIO DE REFERENCIA ES EL DE LA WEB DE HOY, no el del catálogo
        # de la tienda: es el que la clienta vería comprando ella misma, con
        # la promoción de la web si la hay. Por eso NO cuenta como descuento
        # de quien cobra. Lo que la vendedora baje POR DEBAJO de ahí sí: pasa
        # por la misma regla de siempre, unas líneas más abajo.
        if any(el.promocion_id for el in entrada.lineas):
            raise ReglaDeNegocio(
                "Las promociones de la tienda no aplican a una venta con "
                "envío: lleva el precio de la tienda en línea. Quita la "
                "promoción y vuelve a cobrar.")
        for el in entrada.lineas:
            codigo = Sku.parsear(el.sku).codigo
            precio_web = en_linea[codigo]["precio_centavos"]
            if el.precio_unitario_centavos > precio_web:
                raise ReglaDeNegocio(
                    f"{el.sku}: el precio cambió en la tienda en línea, ahora "
                    f"está en ${precio_web // 100:,}. Quítala del carrito y "
                    f"vuelve a agregarla.".replace(",", "."))
            catalogo[codigo] = (precio_web, catalogo[codigo][1])

    # EL PRECIO Y EL IVA LOS RESPALDA EL CATÁLOGO (auditoría nov-2026). Antes se
    # cobraba el `precio_unitario_centavos` que mandaba el dispositivo sin
    # compararlo con nada: un jean de $189.900 salía facturado a $1.000 y el
    # tope de descuento no se enteraba, porque técnicamente no había descuento.
    #
    # Se sigue respetando el precio CONGELADO de la caja (ver la nota de
    # `_armar`): si es igual o mayor al del catálogo, va tal cual. Si es MENOR,
    # la diferencia es un descuento disfrazado y se trata como tal: se cobra el
    # precio del catálogo y la rebaja entra como descuento de quien cobra,
    # dentro de su tope y con su nombre en la auditoría. Una línea con rebaja
    # no puede llevar además otro descuento, obsequio ni promoción.
    rebajas: Dict[int, int] = {}
    for i, el in enumerate(entrada.lineas):
        precio_catalogo, tasa = catalogo[Sku.parsear(el.sku).codigo]
        el.tasa_iva = tasa                       # el IVA no lo decide la caja
        if precio_catalogo > 0 and el.precio_unitario_centavos < precio_catalogo:
            if (el.obsequio or el.descuento_porcentaje or el.descuento_valor_centavos
                    or el.promocion_id):
                raise ReglaDeNegocio(
                    f"{el.sku}: el precio no coincide con el catálogo. Actualiza "
                    f"la pantalla y vuelve a cobrar.")
            rebajas[i] = precio_catalogo - el.precio_unitario_centavos
            el.precio_unitario_centavos = precio_catalogo

    # LAS PROMOCIONES LAS CALCULA EL SERVIDOR. De la caja sólo se toma qué
    # líneas entran —las que marcó—; cuánto se descuenta sale de la regla, sin
    # pasar por el tope de quien cobra: es una promoción de la tienda, no un
    # descuento de la asesora.
    #
    # Dos a la vez y en la misma compra (2026-10-15): la segunda a $1.000 para
    # las del listado y un porcentaje para todo lo demás. Una prenda está en
    # UNA sola: la del listado nunca lleva además el porcentaje.
    from backend.modules.retail.domain.venta.promocion import (
        descuentos_segunda_a_precio, referencia_de,
    )
    por_id = {p["id"]: p for p in promos}
    segunda = next((p for p in promos if p["tipo"] == "segunda_a_precio"), None)
    refs_segunda = {r.upper() for r in (segunda or {}).get("referencias") or []}
    marcadas = [l for l in entrada.lineas if l.promocion_id]
    if any(l.promocion_id not in por_id for l in marcadas):
        raise ReglaDeNegocio(
            "La promoción ya no está vigente. Actualiza la pantalla y "
            "vuelve a cobrar.")
    a_mano = lambda l: bool(l.obsequio or l.descuento_porcentaje  # noqa: E731
                            or l.descuento_valor_centavos)
    promo_desc: dict = {}
    if segunda:
        suyas = [l for l in marcadas if l.promocion_id == segunda["id"]]
        fuera = [l.sku for l in suyas if referencia_de(l.sku) not in refs_segunda]
        if fuera:
            raise ReglaDeNegocio(
                f"No están en la promoción: {', '.join(fuera)}.")
        promo_desc = descuentos_segunda_a_precio(
            [(l.sku, l.cantidad, l.precio_unitario_centavos) for l in suyas
             if not a_mano(l)],
            int(segunda["precio_centavos"]))
    # Porcentaje POR REFERENCIA (la Black Week, 2026-11-20): cada referencia
    # con su descuento. Va antes que el porcentaje general: una prenda de la
    # lista lleva SU porcentaje y el general es para lo demás.
    por_ref = next((p for p in promos if p["tipo"] == "porcentaje_por_referencia"), None)
    pct_por_ref = {str(k).upper(): Decimal(str(v))
                   for k, v in ((por_ref or {}).get("porcentajes") or {}).items()}
    # PRECIO POR COLOR (el Bazar de Marcas, 2026-12-11): la prenda queda en el
    # precio del color de su etiqueta, que escoge la cajera. El precio de cada
    # color lo pone la promoción, no la caja. Si la prenda ya vale menos, se
    # vende a lo que vale: el color nunca sube un precio.
    fijo = next((p for p in promos if p["tipo"] == "precio_por_color"), None)
    precio_color = {str(k).strip().upper(): (str(k), int(v))
                    for k, v in ((fijo or {}).get("precios") or {}).items()}
    # POR LÍNEA, no por código: una SEGUNDA SKINNY roja y otra verde son el
    # mismo código dos veces en la misma venta (Sebastián, 2026-12-11). Por
    # código, el segundo color pisaba al primero.
    promo_fijo: dict = {}
    promo_pct: dict = {}
    for l in marcadas:
        p = por_id[l.promocion_id]
        if p["tipo"] == "precio_por_color":
            if a_mano(l):
                raise ReglaDeNegocio(
                    f"{l.sku}: una prenda con color no lleva además otro "
                    f"descuento. Quita uno de los dos.")
            nombre, precio = precio_color.get((l.color or "").strip().upper(),
                                              (None, 0))
            if not nombre or precio <= 0:
                raise ReglaDeNegocio(
                    f"{l.sku}: escoge el color de la etiqueta "
                    f"({', '.join(n for n, _ in precio_color.values())}).")
            rebaja = max(int(l.precio_unitario_centavos) - precio, 0) * int(l.cantidad)
            if rebaja:
                promo_fijo[id(l)] = (p, rebaja, f"{nombre} "
                                     f"{Dinero(precio, entrada.moneda).formateado()}")
            continue
        if p["tipo"] not in ("porcentaje", "porcentaje_por_referencia") or a_mano(l):
            continue
        ref = referencia_de(l.sku)
        if ref in refs_segunda:
            raise ReglaDeNegocio(
                f"{l.sku} no lleva {p['nombre']}: está en la segunda prenda.")
        if p["tipo"] == "porcentaje_por_referencia":
            pct = pct_por_ref.get(ref)
            if not pct or not (Decimal(0) < pct < Decimal(100)):
                raise ReglaDeNegocio(
                    f"{l.sku} no tiene descuento en {p['nombre']}. Actualiza "
                    f"la pantalla y vuelve a cobrar.")
            promo_pct[l.sku] = (p, pct, f"{p['nombre']} {pct.normalize():f} %")
            continue
        excluidas = {r.upper() for r in p.get("excluidas") or []}
        if ref in excluidas:
            raise ReglaDeNegocio(
                f"{l.sku} no lleva {p['nombre']}: es una prenda rebajada.")
        if ref in pct_por_ref:
            raise ReglaDeNegocio(
                f"{l.sku} no lleva {p['nombre']}: tiene su descuento de "
                f"{por_ref['nombre']}. Actualiza la pantalla y vuelve a cobrar.")
        promo_pct[l.sku] = (p, Decimal(str(p["porcentaje"])), p["nombre"])

    # El regalo por monto (la pañoleta desde $149.900, 2026-10-22): UNA unidad
    # de lo que se regala queda en $0 si lo que se paga por lo demás llega al
    # mínimo. Se mide DESPUÉS de armar las otras líneas, con sus descuentos.
    regalo = next((p for p in promos if p["tipo"] == "regalo_por_monto"), None)
    refs_regalo = {r.upper() for r in (regalo or {}).get("referencias") or []}
    if regalo:
        fuera = [l.sku for l in marcadas if l.promocion_id == regalo["id"]
                 and referencia_de(l.sku) not in refs_regalo]
        if fuera:
            raise ReglaDeNegocio(f"No es el regalo de la promoción: {', '.join(fuera)}.")
    lineas_regalo: list = []

    for i, entrada_linea in enumerate(entrada.lineas):
        linea = venta.agregar_linea(
            sku=Sku.parsear(entrada_linea.sku),
            descripcion=entrada_linea.descripcion or entrada_linea.sku,
            cantidad=entrada_linea.cantidad,
            precio_unitario=Dinero(entrada_linea.precio_unitario_centavos,
                                   entrada.moneda),
            tasa_iva=Decimal(entrada_linea.tasa_iva),
        )
        if i in rebajas:
            venta.aplicar_descuento_linea(
                linea.numero,
                Descuento.valor(Dinero(rebajas[i] * entrada_linea.cantidad, entrada.moneda),
                                motivo="Precio de caja por debajo del catálogo"),
                tope_de_quien_aplica=tope, aplicado_por=usuario_id)
        elif entrada_linea.obsequio:
            # Regalar es un descuento del 100 %: solo lo firma quien tiene ese
            # tope. Antes se «autorizaba» con el id de la misma cajera y
            # siempre pasaba (auditoría nov-2026).
            if tope < Decimal(100):
                raise RequiereAutorizacion(
                    "Regalar una prenda necesita un usuario con tope de descuento "
                    "del 100 %.")
            venta.marcar_obsequio(linea.numero, autorizado_por=usuario_id)
        elif (regalo and entrada_linea.promocion_id == regalo["id"]
              and not a_mano(entrada_linea)):
            lineas_regalo.append(linea)
        elif entrada_linea.promocion_id and promo_desc.get(entrada_linea.sku):
            venta.aplicar_descuento_linea(
                linea.numero,
                Descuento.valor(Dinero(promo_desc.pop(entrada_linea.sku),
                                       entrada.moneda),
                                motivo=segunda["nombre"]),
                tope_de_quien_aplica=Decimal(100),
                aplicado_por=f"promocion:{segunda['id']}")
        elif entrada_linea.promocion_id and id(entrada_linea) in promo_fijo:
            p, rebaja, motivo = promo_fijo.pop(id(entrada_linea))
            venta.aplicar_descuento_linea(
                linea.numero,
                Descuento.valor(Dinero(rebaja, entrada.moneda), motivo=motivo),
                tope_de_quien_aplica=Decimal(100),
                aplicado_por=f"promocion:{p['id']}")
        elif entrada_linea.promocion_id and entrada_linea.sku in promo_pct:
            p, pct, motivo = promo_pct.pop(entrada_linea.sku)
            venta.aplicar_descuento_linea(
                linea.numero,
                Descuento.porcentaje(pct, motivo=motivo),
                tope_de_quien_aplica=Decimal(100),
                aplicado_por=f"promocion:{p['id']}")
        elif entrada_linea.descuento_porcentaje or entrada_linea.descuento_valor_centavos:
            venta.aplicar_descuento_linea(
                linea.numero, _descuento(entrada_linea, entrada.moneda),
                tope_de_quien_aplica=tope, aplicado_por=usuario_id)

    if lineas_regalo:
        # Lo que se regala no cuenta para llegar al mínimo, ni las otras
        # unidades del regalo que sí se cobran.
        base = sum(l.total().centavos for l in venta.lineas
                   if referencia_de(l.sku.codigo) not in refs_regalo)
        minimo = int(regalo["minimo_centavos"])
        if base < minimo:
            raise ReglaDeNegocio(
                f"{regalo['nombre']}: las prendas suman "
                f"{Dinero(base, entrada.moneda).formateado()} y el mínimo es "
                f"{Dinero(minimo, entrada.moneda).formateado()}. Actualiza la "
                f"pantalla y vuelve a cobrar.")
        # Una por compra, aunque marquen más.
        linea = lineas_regalo[0]
        venta.aplicar_descuento_linea(
            linea.numero,
            Descuento.valor(linea.precio_unitario, motivo=regalo["nombre"]),
            tope_de_quien_aplica=Decimal(100),
            aplicado_por=f"promocion:{regalo['id']}")

    for p in entrada.pagos:
        venta.registrar_pago(p.medio_pago_id,
                             Dinero(p.monto_centavos, entrada.moneda),
                             es_efectivo=p.es_efectivo, referencia=p.referencia)

    return venta, variante_por_sku


async def _comprobar_en_linea(lineas) -> dict:
    """`{SKU: variante de la tienda en línea}` para las líneas de una venta
    con envío, ya comprobado que existen y que hay existencia para todas.

    FALLA CERRADO: si la tienda en línea no contesta, no se vende. Cobrar sin
    haber comprobado es cobrar una prenda que quizá nadie puede despachar.
    """
    import asyncio

    from backend.modules.retail.infrastructure import tienda_en_linea

    pedido: Dict[str, int] = {}
    for el in lineas:
        codigo = Sku.parsear(el.sku).codigo
        pedido[codigo] = pedido.get(codigo, 0) + int(el.cantidad)
    try:
        hay = await asyncio.to_thread(tienda_en_linea.consultar, list(pedido))
    except tienda_en_linea.TiendaEnLineaNoDisponible:
        raise ReglaDeNegocio(
            "No se pudo consultar la tienda en línea, así que no se puede "
            "confirmar que la prenda esté disponible. Intenta de nuevo en un "
            "momento; la venta no se registró.")
    for codigo, cantidad in pedido.items():
        v = hay.get(codigo)
        if v is None or v["precio_centavos"] <= 0:
            raise ReglaDeNegocio(
                f"{codigo} no está en la tienda en línea: no se puede vender "
                f"con envío.")
        if v["disponible"] < cantidad:
            queda = (f"sólo queda{'n' if v['disponible'] != 1 else ''} "
                     f"{v['disponible']}" if v["disponible"] else "ya no queda")
            raise ReglaDeNegocio(
                f"{codigo}: {queda} en la tienda en línea. La venta no se "
                f"registró.")
    return hay


async def _asegurar_variantes(t, en_linea: dict) -> None:
    """Crea en el catálogo del POS lo que se va a vender con envío y todavía
    no está: el POS sólo carga lo que tiene existencia en una tienda.

    Entra APAGADA (`activa = false`), como las que llegan con una factura
    vieja de Siigo: existe para que la venta la nombre, pero no aparece en el
    buscador del mostrador ofreciendo una prenda que la tienda no tiene. Si un
    día llega a una tienda, la sincronización la enciende y la pone al día.
    """
    from sqlalchemy import text as _t

    from backend.modules.retail.cargar_catalogo import _id_de
    from backend.modules.retail.catalogo_desde_siigo import ref_talla

    ya = {Sku.parsear(f).codigo for f in (await t.sesion.execute(_t(
        "SELECT sku FROM retail.variantes WHERE upper(sku) = ANY(:s)"),
        {"s": list(en_linea)})).scalars()}
    nuevas = [v for codigo, v in en_linea.items() if codigo not in ya]
    for v in nuevas:
        ref, talla = ref_talla(v["sku"])
        await t.sesion.execute(_t("""
            INSERT INTO retail.variantes
                (id, sku, referencia, talla, color, nombre, precio_con_iva,
                 activa)
            VALUES (:id, :sku, :ref, :talla, '', :nom, :p, false)
            ON CONFLICT (sku) DO NOTHING
        """), {"id": _id_de(v["sku"]), "sku": v["sku"],
               "ref": ref or v["sku"], "talla": talla or v["talla"] or "U",
               "nom": (v["nombre"] or v["sku"]).upper(),
               "p": v["precio_lista_centavos"]})
    if nuevas:
        await t.commit()


async def _promociones_vigentes(sesion, tienda_id: str) -> list:
    """Las promociones activas en esta tienda AHORA: a lo sumo una de cada
    tipo, la más reciente."""
    from sqlalchemy import text as _t
    filas = (await sesion.execute(_t("""
        SELECT DISTINCT ON (tipo) id, nombre, tipo, precio_centavos, porcentaje,
               minimo_centavos, referencias, excluidas, porcentajes, precios,
               hasta
          FROM retail.promociones
         WHERE activa AND now() >= desde AND now() < hasta
           AND (cardinality(tiendas) = 0 OR :t = ANY(tiendas))
         ORDER BY tipo, desde DESC
    """), {"t": tienda_id})).mappings().all()
    return [dict(f) for f in filas]


def _descuento(l: LineaEntrada, moneda: str) -> Descuento:
    motivo = l.descuento_motivo or ""
    if l.descuento_porcentaje:
        return Descuento.porcentaje(Decimal(l.descuento_porcentaje), motivo=motivo)
    return Descuento.valor(Dinero(l.descuento_valor_centavos or 0, moneda),
                           motivo=motivo)


# ── Autorización ────────────────────────────────────────────────────────────

# ── Catálogo agrupado por referencia (la rejilla del diseño) ────────────────

class TallaSalida(BaseModel):
    variante_id: str
    sku: str
    #  El código impreso en la etiqueta cuando NO es el SKU. Es lo que la
    #  pistola escribe, y sin esto esas prendas no entran solas.
    codigo_barras: Optional[str] = None
    talla: str
    disponible: int
    #  El precio de ESTA talla: no todas las de una referencia valen lo mismo
    #  (la T16 de la 12608-1, $149.900 contra $139.900; 2026-11-23).
    precio_con_iva_centavos: Optional[int] = None
    tasa_iva: Optional[str] = None


class ReferenciaSalida(BaseModel):
    referencia: str
    nombre: str
    color: str
    categoria: str
    precio_con_iva_centavos: int
    tasa_iva: str
    tallas: List[TallaSalida]


class CatalogoSalida(BaseModel):
    categorias: List[str]
    referencias: List[ReferenciaSalida]


@router.get("/catalogo/referencias", response_model=CatalogoSalida)
async def listar_referencias(
    ubicacion_id: str = Query(),
    q: str = Query(default=""),
    categoria: str = Query(default=""),
    limite: int = Query(default=2000, le=5000),
    sesion=Depends(sesion_lectura),
    _: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Una fila por REFERENCIA con sus tallas — la forma que pide la rejilla.

    Las categorías se devuelven en la misma respuesta para que los chips no
    necesiten una segunda petición: la pantalla los pinta al arrancar.
    """
    consulta = ListarReferencias(sesion)
    refs = await consulta.ejecutar(
        ubicacion_id=ubicacion_id, texto=q, categoria=categoria, limite=limite)
    return CatalogoSalida(
        categorias=await consulta.categorias(),
        referencias=[
            ReferenciaSalida(
                referencia=r.referencia, nombre=r.nombre, color=r.color,
                categoria=r.categoria,
                precio_con_iva_centavos=r.precio_con_iva_centavos,
                tasa_iva=r.tasa_iva,
                tallas=[
                    TallaSalida(variante_id=t.variante_id, sku=t.sku,
                                codigo_barras=t.codigo_barras,
                                talla=t.talla, disponible=t.disponible,
                                precio_con_iva_centavos=t.precio_con_iva_centavos,
                                tasa_iva=t.tasa_iva)
                    for t in r.tallas
                ],
            )
            for r in refs
        ],
    )


# ── Clientas ────────────────────────────────────────────────────────────────

class ClienteSalida(BaseModel):
    id: str
    tipo_documento: str
    numero_documento: str
    nombre: str
    telefono: Optional[str] = None
    correo: Optional[str] = None
    compras: int


class ClienteNuevo(BaseModel):
    cliente_id: str = Field(description="ULID generado en el dispositivo")
    tipo_documento: str
    numero_documento: str
    nombre: str
    telefono: str
    correo: str
    # LA DIRECCIÓN LA IMPRIME LA FACTURA. La tirilla real de Siigo la trae
    # («CL 50 A 86-450 APTO 513…») y este alta no la pedía: la importación de
    # Siigo sí trae dirección, así que sin esto quedaba media base facturable y
    # media no — y el corte lo decidía quién creó a la clienta, no el negocio.
    #
    # Opcional a propósito: una clienta que no la quiere dar se registra igual.
    # Obligarla convertiría un dato en un obstáculo en pleno mostrador, y la
    # cajera acabaría escribiendo «no dio» en el campo.
    direccion: Optional[str] = None
    ciudad: Optional[str] = None


@router.get("/clientes/buscar", response_model=List[ClienteSalida])
async def buscar_clientes(
    documento: str = Query(min_length=3),
    sesion=Depends(sesion_lectura),
    _: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Sólo por número de identificación, por decisión del diseño — y es la
    correcta: buscar por nombre en un mostrador devuelve seis «María González»
    y la cajera tiene que adivinar.

    SI NO ESTÁ AQUÍ, SE LE PREGUNTA A SIIGO. MALE lleva años facturando: casi
    toda clienta que entra a la tienda ya existe allá con su correo y su
    dirección. Sin esto la cajera la vuelve a digitar entera. Lo que se
    encuentra se guarda, así que la segunda vez ya no hay viaje.
    """
    encontradas = await BuscarClientes(sesion).ejecutar(documento)
    if not encontradas and await _traer_clienta_de_siigo(documento):
        # Otra sesión: la de arriba es de lectura y abrió antes de que la
        # clienta existiera aquí.
        from backend.modules.retail.interfaces.http import dependencias
        async with await dependencias.unidad_de_trabajo() as t:
            encontradas = await BuscarClientes(t.sesion).ejecutar(documento)
    return [ClienteSalida(**c.__dict__) for c in encontradas]


#  Documentos que Siigo ya dijo que no conoce, y cuándo. La pantalla busca
#  mientras se teclea: sin esto, cada tecla de más sería otra petición a una
#  cuenta que aguanta una por segundo.
_NO_ESTA_EN_SIIGO: Dict[str, float] = {}
_OLVIDAR_TRAS = 120.0


async def _traer_clienta_de_siigo(documento: str) -> bool:
    """Busca la cédula en Siigo y, si está, la guarda. True si la trajo.

    NUNCA TUMBA LA BÚSQUEDA. Siigo lento, caído o sin configurar equivale a
    «no está»: la cajera la crea a mano, como antes. Y no espera más de cuatro
    segundos, que con la clienta enfrente ya son muchos.
    """
    import asyncio
    import re
    import time

    digitos = re.sub(r"\D", "", documento or "")
    # Siigo sólo encuentra el documento COMPLETO. Con menos de seis dígitos
    # todavía se está tecleando.
    if len(digitos) < 6:
        return False
    visto = _NO_ESTA_EN_SIIGO.get(digitos)
    if visto and time.monotonic() - visto < _OLVIDAR_TRAS:
        return False

    try:
        from backend.modules.retail.infrastructure.siigo import clientes_siigo
        clienta = await asyncio.wait_for(
            asyncio.to_thread(clientes_siigo.buscar_por_documento, digitos),
            timeout=4.0)
    except Exception:  # noqa: BLE001 — ver la cabecera
        return False
    if not clienta:
        _NO_ESTA_EN_SIIGO[digitos] = time.monotonic()
        if len(_NO_ESTA_EN_SIIGO) > 2000:
            _NO_ESTA_EN_SIIGO.clear()
        return False

    from backend.modules.retail.application.comandos.importar_clientes import (
        ImportarClientes,
    )
    from backend.modules.retail.interfaces.http import dependencias
    try:
        async with await dependencias.unidad_de_trabajo() as t:
            r = await ImportarClientes(t.sesion).ejecutar(
                [clienta], usuario_id="busqueda_en_caja", dry_run=False,
                nuevo_id=_nuevo_ulid)
            await t.commit()
    except Exception:  # noqa: BLE001
        return False
    return bool(r.creadas or r.enlazadas or r.completadas)


@router.post("/clientes", response_model=ClienteSalida)
async def crear_cliente(
    entrada: ClienteNuevo,
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Crea la clienta y la devuelve lista para asignar a la venta.

    NO toca Siigo: el registro fiscal se crea perezosamente al emitir su
    primer documento. Ir a Siigo aquí pondría a la clienta a esperar a un
    tercero en pleno mostrador.
    """
    from datetime import datetime, timezone

    async with uow as t:
        try:
            c = await CrearCliente(t.sesion).ejecutar(
                cliente_id=entrada.cliente_id,
                tipo_documento=entrada.tipo_documento,
                numero_documento=entrada.numero_documento,
                nombre=entrada.nombre, telefono=entrada.telefono,
                correo=entrada.correo, direccion=entrada.direccion,
                ciudad=entrada.ciudad, creado_por=usuario.id,
                ahora=datetime.now(timezone.utc))
        except ReglaDeNegocio as e:
            raise HTTPException(400, {"error": "regla_de_negocio",
                                      "mensaje": str(e)})
        await t.commit()

    return ClienteSalida(**c.__dict__)


# ── Turno de caja (vista 1 del handoff) ─────────────────────────────────────


class TurnoSalida(BaseModel):
    sesion_id: str
    numero_turno: int
    tienda_id: str
    caja_id: str
    cajera_id: str
    cajera_nombre: str
    tope_descuento_pct: str
    base_inicial_centavos: int
    reanudado: bool = False
    # EL BLOQUE DE CONSECUTIVOS. Es lo que permite numerar sin red: el
    # dispositivo asigna dentro de su rango sin volver a preguntar. Antes la
    # pantalla numeraba con `Date.now() % 100000`, que se repite cada 100 s y
    # choca contra `ux_venta_numero`.
    prefijo: str = ""
    consecutivo_desde: int = 0
    consecutivo_hasta: int = 0
    consecutivo_siguiente: int = 0
    # Otros equipos que vendieron como ESTA caja en este turno. Mayor que cero
    # casi siempre es un computador guardado con la caja equivocada: la
    # pantalla lo avisa y ofrece cambiarla.
    otros_equipos: int = 0


class AbrirTurnoEntrada(BaseModel):
    """Sin PIN: quién abre el turno sale del JWT, y ese JWT viene del login del
    ERP con correo y contraseña."""

    sesion_id: str = Field(description="ULID generado en el dispositivo")
    tienda_id: str
    caja_id: str
    # Quién es este equipo. No autentica nada —de eso se encarga el login del
    # ERP— pero sin él dos tabletas en la misma caja comparten bloque de
    # numeración y sacan tiquetes con el mismo número.
    dispositivo_id: Optional[str] = None
    dispositivo_nombre: Optional[str] = None
    # EL CAJÓN CONTADO. `{valor_centavos: cantidad}`. Opcional a propósito: una
    # tableta sin actualizar, o una apertura que quedó en la cola offline, no
    # puede quedarse sin poder abrir turno porque le falte un campo nuevo. Sin
    # conteo se abre como antes, con la base configurada, y se nota que nadie
    # miró —`base_esperada` queda nula, que no es lo mismo que «cuadró».
    conteo_apertura: Optional[Dict[int, int]] = None
    base_justificacion: Optional[str] = None


@router.get("/caja/turno-actual", response_model=Optional[TurnoSalida])
async def turno_actual(
    caja_id: str = Query(),
    dispositivo_id: Optional[str] = Query(None),
    dispositivo_nombre: Optional[str] = Query(None),
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Si la caja ya tiene turno abierto, se REANUDA. Recargar la pantalla a
    media mañana no puede costar volver a entrar."""
    from sqlalchemy import text as _t

    async with uow as t:
        abierta = await t.turnos.abierta_de(caja_id)
        if abierta is None:
            return None
        tope = (await t.sesion.execute(_t(
            "SELECT tope_descuento_pct FROM retail.permisos_pos WHERE usuario_id=:u"
        ), {"u": abierta["abierta_por"]})).scalar()
        # Reanudar NO arrienda: recargar la pantalla a media mañana dejaría un
        # hueco de 500 números cada vez.
        #
        # PERO EL EQUIPO SE IDENTIFICA IGUAL. Esta es la vía por la que entra
        # una SEGUNDA tableta —abre el POS y encuentra el turno ya abierto—, y
        # sin decir quién es se llevaría el bloque de la primera: las dos
        # numerando desde el mismo punto.
        prefijo = await _prefijo_de(t, caja_id)
        if dispositivo_id:
            await t.consecutivos.registrar_dispositivo(
                dispositivo_id=dispositivo_id, caja_id=caja_id,
                nombre=dispositivo_nombre or "Equipo sin nombre",
                usuario_id=usuario.id)
        bloque = await t.consecutivos.vigente_o_arrendar(
            caja_id=caja_id, prefijo=prefijo, dispositivo_id=dispositivo_id)
        otros = await t.consecutivos.otros_equipos(
            caja_id=caja_id, desde=abierta["abierta_en"],
            dispositivo_id=dispositivo_id)
        await t.commit()

    return TurnoSalida(
        sesion_id=abierta["id"], numero_turno=abierta["numero_turno"],
        tienda_id=abierta["tienda_id"], caja_id=caja_id,
        cajera_id=abierta["abierta_por"],
        cajera_nombre=abierta["cajera_nombre"],
        tope_descuento_pct=str(tope or 0),
        base_inicial_centavos=int(abierta["base_inicial"]), reanudado=True,
        prefijo=bloque["prefijo"], consecutivo_desde=bloque["desde"],
        consecutivo_hasta=bloque["hasta"],
        consecutivo_siguiente=bloque["siguiente"],
        otros_equipos=otros,
    )


@router.post("/caja/turno", response_model=TurnoSalida)
async def abrir_turno(
    entrada: AbrirTurnoEntrada,
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Abre el turno para el usuario AUTENTICADO.

    No pide PIN: quien está en la caja ya entró con su correo y contraseña por
    el login del ERP, y volver a pedirle una credencial para abrir su propio
    turno es un paso que no protege nada.

    La base tampoco se digita: sale de la configuración de la tienda, como
    decidió el diseño. Pedirla a diario es un paso que se responde en
    automático hasta que un día se responde mal.
    """
    from datetime import datetime, timezone
    from sqlalchemy import text as _t

    ahora = datetime.now(timezone.utc)

    async with uow as t:
        ya = await t.turnos.abierta_de(entrada.caja_id)
        if ya is not None:
            # También al REANUDAR: si no, la puerta se salta abriendo una caja
            # que ya tenía turno, que es el caso más fácil de encontrar.
            try:
                await _exigir_tienda_de_la_persona(t, usuario, ya["tienda_id"])
            except ReglaDeNegocio as e:
                raise HTTPException(400, {"error": "regla_de_negocio",
                                          "mensaje": str(e)})
            # Otra persona con el turno abierto NO se sobreescribe: el arqueo
            # es suyo y cerrarlo es su responsabilidad (o la de un supervisor).
            tope = (await t.sesion.execute(_t(
                "SELECT tope_descuento_pct FROM retail.permisos_pos WHERE usuario_id=:u"
            ), {"u": ya["abierta_por"]})).scalar()
            prefijo = await _prefijo_de(t, entrada.caja_id)
            await _anotar_equipo(t, entrada, usuario.id)
            bloque = await t.consecutivos.vigente_o_arrendar(
                caja_id=entrada.caja_id, prefijo=prefijo,
                dispositivo_id=entrada.dispositivo_id)
            otros = await t.consecutivos.otros_equipos(
                caja_id=entrada.caja_id, desde=ya["abierta_en"],
                dispositivo_id=entrada.dispositivo_id)
            await t.commit()
            return TurnoSalida(
                otros_equipos=otros,
                sesion_id=ya["id"], numero_turno=ya["numero_turno"],
                tienda_id=ya["tienda_id"], caja_id=entrada.caja_id,
                cajera_id=ya["abierta_por"], cajera_nombre=ya["cajera_nombre"],
                tope_descuento_pct=str(tope or 0),
                base_inicial_centavos=int(ya["base_inicial"]), reanudado=True,
                prefijo=bloque["prefijo"], consecutivo_desde=bloque["desde"],
                consecutivo_hasta=bloque["hasta"],
                consecutivo_siguiente=bloque["siguiente"],
            )

        try:
            await _exigir_misma_tienda(t, tienda_id=entrada.tienda_id,
                                       caja_id=entrada.caja_id)
            await _exigir_tienda_de_la_persona(t, usuario, entrada.tienda_id)
            configurada = await t.turnos.base_de_tienda(entrada.tienda_id)
            base, esperada, conteo, diferencia_base = configurada, None, None, None

            if entrada.conteo_apertura is not None:
                from backend.modules.retail.domain.caja.conteo_denominacion import (
                    ConteoDenominacion,
                )
                conteo = ConteoDenominacion(entrada.conteo_apertura, moneda="COP")
                conteo.solo_denominaciones(
                    d["valor_centavos"] for d in await t.turnos.denominaciones())
                # LO CONTADO MANDA. La base del turno es la plata que hay en el
                # cajón, no la que debería haber: si se abriera con la
                # configurada, el faltante de anoche reaparecería al cierre
                # como faltante de quien cerró hoy.
                base = conteo.total().centavos
                esperada = configurada
                # La regla es del DOMINIO y es la misma que aplica el agregado
                # al construirse. Aquí sólo se le pasan los datos.
                from backend.modules.retail.domain.caja.sesion_caja import (
                    exigir_explicacion_de_base,
                )
                from backend.modules.retail.domain.shared.dinero import Dinero as _D

                umbral = (await t.sesion.execute(_t(
                    "SELECT umbral_descuadre FROM retail.tiendas WHERE id=:t"
                ), {"t": entrada.tienda_id})).scalar() or 0
                diferencia_base = exigir_explicacion_de_base(
                    contada=_D(base, "COP"), esperada=_D(esperada, "COP"),
                    umbral=_D(int(umbral), "COP"),
                    justificacion=entrada.base_justificacion)

            turno = await t.turnos.abrir(
                sesion_id=entrada.sesion_id, tienda_id=entrada.tienda_id,
                caja_id=entrada.caja_id, usuario_id=usuario.id,
                base_inicial=base, ahora=ahora, base_esperada=esperada,
                base_justificacion=entrada.base_justificacion)
            await t.turnos.guardar_conteo(
                sesion_id=entrada.sesion_id, momento="apertura",
                conteo=conteo, usuario_id=usuario.id)
            # El bloque se arrienda EN LA MISMA TRANSACCIÓN que el turno: un
            # turno abierto sin bloque es una caja que no puede numerar, y una
            # caja que no puede numerar no puede vender.
            prefijo = await _prefijo_de(t, entrada.caja_id)
            await _anotar_equipo(t, entrada, usuario.id)
            bloque = await t.consecutivos.vigente_o_arrendar(
                caja_id=entrada.caja_id, prefijo=prefijo,
                dispositivo_id=entrada.dispositivo_id)
            # UN CAJÓN QUE AMANECIÓ CORTO ES UN HALLAZGO, no un dato de la
            # apertura. Tres niveles, igual que el cierre y por el mismo
            # motivo: marcar crítico cualquier diferencia —$200 en monedas—
            # llena el log de críticos todas las mañanas, y un log que siempre
            # tiene críticos no lo revisa nadie.
            severidad = "info"
            if diferencia_base is not None and not diferencia_base.es_cero():
                grande = abs(diferencia_base.centavos) > int(umbral)
                severidad = "critico" if grande else "aviso"

            await t.auditoria.registrar(
                evento="caja.abierta", ocurrido_en=ahora,
                severidad=severidad,
                tienda_id=entrada.tienda_id, caja_id=entrada.caja_id,
                sesion_id=entrada.sesion_id, usuario_id=usuario.id,
                agregado_tipo="sesion_caja", agregado_id=entrada.sesion_id,
                payload={"numero_turno": turno["numero_turno"],
                         "base_inicial": base,
                         "base_esperada": esperada,
                         "base_diferencia": (None if diferencia_base is None
                                             else diferencia_base.centavos),
                         "base_justificacion": entrada.base_justificacion,
                         "consecutivos": f"{bloque['desde']}-{bloque['hasta']}"})
            await t.commit()
        except ReglaDeNegocio as e:
            raise HTTPException(400, {"error": "regla_de_negocio",
                                      "mensaje": str(e)})

        tope = (await t.sesion.execute(_t(
            "SELECT coalesce(tope_descuento_pct, 0) FROM retail.permisos_pos "
            "WHERE usuario_id = :u"), {"u": usuario.id})).scalar()

    return TurnoSalida(
        sesion_id=entrada.sesion_id, numero_turno=turno["numero_turno"],
        tienda_id=entrada.tienda_id, caja_id=entrada.caja_id,
        cajera_id=usuario.id, cajera_nombre=usuario.nombre,
        tope_descuento_pct=str(tope or 0), base_inicial_centavos=base,
        prefijo=bloque["prefijo"], consecutivo_desde=bloque["desde"],
        consecutivo_hasta=bloque["hasta"],
        consecutivo_siguiente=bloque["siguiente"],
    )


class Denominacion(BaseModel):
    valor_centavos: int
    tipo: str


class MedioPago(BaseModel):
    """Un medio de pago, tal como lo tiene configurado la tienda.

    ESTO ANTES ESTABA QUEMADO EN LA PANTALLA, con dos entradas fijas y una de
    ellas apuntando a un id que no existe (`datafono_florida`): con tarjeta no
    se podía cobrar y nadie lo notó porque todas las pruebas fueron en
    efectivo. Ahora sale de la tabla, que es lo que permite dar de alta Addi o
    un QR sin tocar código.
    """
    id: str
    nombre: str
    tipo: str
    es_efectivo: bool
    permite_vuelto: bool
    # El único hilo que une una línea del POS con una del informe del
    # proveedor. Sin él, cuadrar el día es comparar dos totales y encogerse de
    # hombros cuando no dan.
    exige_referencia: bool
    # Si la factura electrónica de este medio puede salir. Un medio sin forma
    # de pago de Siigo COBRA igual —la caja no se bloquea por Siigo— y su
    # documento espera.
    factura_lista: bool


class ContextoCaja(BaseModel):
    tienda_id: str
    tienda_nombre: str
    caja_id: str
    caja_nombre: str
    base_caja_centavos: int
    ubicacion_id: Optional[str] = None
    # ¿Esta tienda puede vender con envío a domicilio? (migración 0042)
    vende_con_envio: bool = False
    # EL ENCABEZADO DE LA TIRILLA. Viaja aquí —y no sólo en el endpoint de la
    # tirilla— para que el dispositivo lo tenga guardado ANTES de quedarse sin
    # red. Sin esto, una venta offline se cierra pero no se puede imprimir: la
    # clienta se va sin papel justo cuando más falta hace un comprobante.
    razon_social: str = ""
    nit: str = ""
    direccion: str = ""
    telefono: str = ""
    mensaje_tirilla: Optional[str] = None
    # Si la tienda ya tiene resolución. Offline nunca se imprime como factura
    # —no hay documento emitido— pero el dato viaja para no tener que
    # adivinarlo al reconectar.
    tiene_resolucion: bool = False
    # LOS BILLETES Y MONEDAS QUE SE CUENTAN. Viajan aquí, con el resto del
    # contexto que el equipo guarda, porque contar el cajón es exactamente lo
    # que se hace cuando se acaba de encender la tableta y puede que todavía
    # no haya red.
    denominaciones: List[Denominacion] = []
    # Los medios que esta tienda cobra hoy. Viajan con el contexto —que el
    # equipo guarda— porque una venta con Addi o con QR hay que poder cobrarla
    # también cuando se cayó el internet de la tienda.
    medios_pago: List[MedioPago] = []
    #  Las promociones vigentes en esta tienda —«la segunda a $1.000», «10 %
    #  en todo»—, para que la caja las aplique solas, también sin red.
    #  `promocion` es la segunda prenda, para cajas con la pantalla anterior.
    promocion: Optional[dict] = None
    promociones: List[dict] = []


@router.get("/caja/contexto", response_model=ContextoCaja)
async def contexto_caja(
    caja_id: str = Query(),
    sesion=Depends(sesion_lectura),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Los nombres de la tienda y la caja, y la base configurada.

    La pantalla de apertura los necesita ANTES de que exista un turno. Mostrar
    `florida_caja1` en vez de «Caja 01» delata que nadie miró esa pantalla.

    LA BASE CONFIGURADA VIAJA, Y ESO ESTÁ BIEN. En el cierre lo esperado se
    esconde porque depende del día y nadie lo sabe de memoria. La base no: es
    la misma cifra cada mañana y la cajera se la sabe en la segunda semana.
    Ocultarla sería teatro. Lo que cambia con el conteo por denominación no es
    que el número esté oculto, es que para responder hay que tocar la plata.
    """
    from sqlalchemy import text as _t
    from backend.modules.retail.envio import puede_vender_con_envio
    fila = (await sesion.execute(_t("""
        SELECT c.id AS caja_id, c.nombre AS caja_nombre,
               t.id AS tienda_id, t.nombre AS tienda_nombre, t.base_caja,
               t.vende_con_envio,
               coalesce(t.razon_social, t.nombre) AS razon_social,
               coalesce(t.nit, '')        AS nit,
               coalesce(t.direccion, '')  AS direccion,
               coalesce(t.telefono, '')   AS telefono,
               t.mensaje_tirilla,
               (t.resolucion_dian IS NOT NULL) AS tiene_resolucion,
               (SELECT u.id FROM retail.ubicaciones u
                 WHERE u.tienda_id = t.id AND u.tipo = 'tienda' LIMIT 1) AS ubicacion
          FROM retail.cajas c JOIN retail.tiendas t ON t.id = c.tienda_id
         WHERE c.id = :c
    """), {"c": caja_id})).mappings().first()

    if fila is None:
        raise HTTPException(404, {"error": "caja_desconocida",
                                  "mensaje": f"No existe la caja {caja_id}."})

    vigentes = await _promociones_vigentes(sesion, fila["tienda_id"])
    return ContextoCaja(
        tienda_id=fila["tienda_id"], tienda_nombre=fila["tienda_nombre"],
        caja_id=fila["caja_id"], caja_nombre=fila["caja_nombre"],
        base_caja_centavos=int(fila["base_caja"]),
        ubicacion_id=fila["ubicacion"],
        vende_con_envio=puede_vender_con_envio(
            habilitada=bool(fila["vende_con_envio"]), tienda_id=fila["tienda_id"],
            rol=usuario.rol),
        razon_social=fila["razon_social"], nit=fila["nit"],
        direccion=fila["direccion"], telefono=fila["telefono"],
        mensaje_tirilla=fila["mensaje_tirilla"],
        tiene_resolucion=bool(fila["tiene_resolucion"]),
        denominaciones=[Denominacion(**d) for d in (await _denominaciones(sesion))],
        medios_pago=[MedioPago(**m) for m in
                     (await _medios_pago(sesion, fila["tienda_id"]))],
        promocion=next((_promo_para_caja(p) for p in vigentes
                        if p["tipo"] == "segunda_a_precio"), None),
        promociones=[_promo_para_caja(p) for p in vigentes],
    )


def _promo_para_caja(p: Optional[dict]) -> Optional[dict]:
    if not p:
        return None
    return {"id": p["id"], "nombre": p["nombre"], "tipo": p["tipo"],
            "precio_centavos": int(p["precio_centavos"] or 0),
            "porcentaje": float(p["porcentaje"]) if p.get("porcentaje") else None,
            "minimo_centavos": int(p["minimo_centavos"]) if p.get("minimo_centavos") else None,
            "referencias": list(p["referencias"] or []),
            "excluidas": list(p.get("excluidas") or []),
            "porcentajes": {str(k): float(v)
                            for k, v in (p.get("porcentajes") or {}).items()},
            "precios": {str(k): int(v)
                        for k, v in (p.get("precios") or {}).items()},
            "hasta": p["hasta"].isoformat()}


async def _medios_pago(sesion, tienda_id: str) -> list:
    """Los medios de ESTA tienda, más los que sirven en todas.

    El efectivo y el datáfono son de cada tienda: en Siigo, «Caja general
    Florida» (12243) y la caja de Arrayanes (8282) son cuentas distintas.
    Mostrarle a Arrayanes el efectivo de Florida manda su plata a la cuenta de
    la otra tienda — un error que no revienta, sale en el balance.
    """
    from sqlalchemy import text as _t
    filas = (await sesion.execute(_t("""
        SELECT id, nombre, tipo, permite_vuelto, exige_referencia,
               (siigo_forma_pago_id IS NOT NULL) AS factura_lista
          FROM retail.medios_pago
         WHERE activo AND (tienda_id IS NULL OR tienda_id = :t)
         ORDER BY orden, nombre
    """), {"t": tienda_id})).mappings().all()
    return [{**dict(f), "es_efectivo": f["tipo"] == "efectivo"} for f in filas]


class CajaDelPos(BaseModel):
    caja_id: str
    caja_nombre: str
    tienda_id: str
    tienda_nombre: str


@router.get("/cajas", response_model=List[CajaDelPos])
async def listar_cajas(
    sesion=Depends(sesion_lectura),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Las cajas que ESTA persona puede operar.

    LA TIENDA SALE DE QUIEN ENTRA, no del enlace. Un enlace se reenvía por
    WhatsApp y acaba abierto en la tableta de la otra tienda; una persona, no.
    Así que la lista se filtra por las tiendas de su fila (`permisos_pos`), y
    el equipo sólo decide CUÁL de las cajas de esa tienda es —que sí es una
    propiedad del mostrador, no de la persona.

    Un administrador las ve todas: es quien configura, y no tiene por qué
    estar asignado a ninguna tienda para poder mirar.

    Quien no tenga tiendas asignadas no ve ninguna, y la pantalla lo dice. Es
    preferible a enseñárselas todas: elegir mal es vender contra el inventario
    de otra tienda, y eso no se descubre hasta el conteo.

    Sólo cajas activas de tiendas activas: ofrecer una caja dada de baja es
    invitar a vender contra un inventario que ya nadie cuenta.
    """
    from sqlalchemy import text as _t
    filas = (await sesion.execute(_t("""
        SELECT c.id AS caja_id, c.nombre AS caja_nombre,
               t.id AS tienda_id, t.nombre AS tienda_nombre
          FROM retail.cajas c JOIN retail.tiendas t ON t.id = c.tienda_id
         WHERE c.activa AND t.activa
           AND (:todas OR t.id = ANY(coalesce((
                 SELECT p.tiendas FROM retail.permisos_pos p
                  WHERE p.usuario_id = :u AND p.activo), '{}')))
         ORDER BY t.nombre, c.nombre
    """), {"todas": usuario.rol == "admin", "u": usuario.id})).mappings().all()
    return [CajaDelPos(**f) for f in filas]


async def _exigir_tienda_de_la_persona(t, usuario: CurrentUser,
                                       tienda_id: str) -> None:
    """Esta persona trabaja en esta tienda — o no abre turno aquí.

    Es la puerta, y va en el TURNO a propósito: abrir turno es lo único que
    siempre ocurre con red y antes de cualquier venta. Ponerla también en cada
    venta rechazaría una cobrada sin conexión si a esa persona la reasignaron
    mientras tanto, y la venta ya pasó: lo que hay que impedir es empezar a
    vender en la tienda equivocada, no sincronizar lo que ya se cobró.
    """
    from sqlalchemy import text as _t
    if usuario.rol == "admin":
        return
    suyas = (await t.sesion.execute(_t("""
        SELECT coalesce(tiendas, '{}') FROM retail.permisos_pos
         WHERE usuario_id = :u AND activo
    """), {"u": usuario.id})).scalar()
    if suyas and tienda_id in list(suyas):
        return
    raise ReglaDeNegocio(
        "No estás asignada a esta tienda, así que no puedes abrir turno en "
        "ella. Pídele a un administrador que te asigne en Permisos del POS.")


async def _resolver_envio(t, entrada: "VentaEntrada", usuario: CurrentUser):
    """`(ubicación de salida, entrega)` de la venta.

    Una venta de mostrador devuelve lo de siempre: la ubicación que mandó el
    dispositivo y ninguna entrega. Una CON ENVÍO se valida aquí, en el
    servidor: que la tienda pueda vender así, que venga a dónde mandarla y que
    no sea una venta cobrada sin red (sin red no se puede saber si la prenda
    existe en la tienda en línea).
    """
    from sqlalchemy import text as _t
    from backend.modules.retail.envio import (
        CANAL_ENVIO, CANAL_MOSTRADOR, UBICACION_EN_LINEA, puede_vender_con_envio,
    )

    if entrada.canal == CANAL_MOSTRADOR:
        return entrada.ubicacion_id, None
    if entrada.canal != CANAL_ENVIO:
        raise ReglaDeNegocio(f"No conozco el canal de venta {entrada.canal!r}.")
    if entrada.origen != "en_linea":
        raise ReglaDeNegocio(
            "Una venta con envío no se puede cobrar sin conexión: no hay "
            "cómo saber si la prenda está disponible en la tienda en línea.")
    if entrada.entrega is None:
        raise ReglaDeNegocio(
            "Falta a dónde enviar el pedido: quién recibe, celular, "
            "dirección, ciudad y departamento.")
    fila = (await t.sesion.execute(_t("""
        SELECT ti.vende_con_envio,
               (SELECT u.activa FROM retail.ubicaciones u WHERE u.id = :u)
                   AS bodega_activa
          FROM retail.tiendas ti WHERE ti.id = :t
    """), {"t": entrada.tienda_id, "u": UBICACION_EN_LINEA})).mappings().first()
    if fila is None or not puede_vender_con_envio(
            habilitada=bool(fila["vende_con_envio"]),
            tienda_id=entrada.tienda_id, rol=usuario.rol):
        raise ReglaDeNegocio(
            "Esta tienda no tiene habilitada la venta con envío a domicilio.")
    if not fila["bodega_activa"]:
        raise ReglaDeNegocio(
            "No está configurada la bodega de la tienda en línea: la venta "
            "con envío no se puede registrar.")
    e = entrada.entrega
    limpio = {k: (getattr(e, k) or "").strip() for k in (
        "destinatario", "telefono", "direccion", "complemento", "ciudad",
        "departamento")}
    faltan = [k for k, v in limpio.items() if not v and k != "complemento"]
    if faltan:
        raise ReglaDeNegocio(
            "Faltan datos de la entrega: " + ", ".join(faltan) + ".")
    return UBICACION_EN_LINEA, limpio


async def _exigir_misma_tienda(t, *, tienda_id: str, caja_id: str,
                               ubicacion_id: Optional[str] = None) -> None:
    """La caja y la ubicación tienen que ser de la tienda que dice la petición.

    Las tres llegan del dispositivo. Con una sola tienda daba igual; con dos,
    una tableta de Arrayanes con un dato viejo descontaría el inventario de
    Florida y anotaría la venta en la tienda equivocada, sin un solo error.

    Una ubicación SIN tienda (una bodega) no se rechaza: no es de otra tienda.
    """
    from sqlalchemy import text as _t
    fila = (await t.sesion.execute(_t("""
        SELECT c.tienda_id AS de_la_caja,
               (SELECT u.tienda_id FROM retail.ubicaciones u
                 WHERE u.id = :u) AS de_la_ubicacion
          FROM retail.cajas c WHERE c.id = :c
    """), {"c": caja_id, "u": ubicacion_id})).mappings().first()
    if fila is None:
        raise ReglaDeNegocio(f"No existe la caja {caja_id}.")
    if fila["de_la_caja"] != tienda_id:
        raise ReglaDeNegocio(
            f"La caja {caja_id} es de la tienda {fila['de_la_caja']}, no de "
            f"{tienda_id}. Vuelve a abrir el POS desde el enlace de esta caja.")
    otra = fila["de_la_ubicacion"]
    if ubicacion_id is not None and otra is not None and otra != tienda_id:
        raise ReglaDeNegocio(
            f"El inventario {ubicacion_id} es de la tienda {otra}, no de "
            f"{tienda_id}. Vuelve a abrir el POS desde el enlace de esta caja.")


async def _denominaciones(sesion) -> list:
    from sqlalchemy import text as _t
    filas = (await sesion.execute(_t("""
        SELECT valor_centavos, tipo FROM retail.denominaciones
         WHERE activa ORDER BY valor_centavos DESC
    """))).mappings().all()
    return [{"valor_centavos": int(f["valor_centavos"]), "tipo": f["tipo"]}
            for f in filas]


# ── Cierre de caja (vista 7 del handoff) ────────────────────────────────────

class MedioResumen(BaseModel):
    medio_pago_id: str
    nombre: str
    tipo: str = "otro"
    es_efectivo: bool
    # Un medio que NO entra al arqueo (crédito a 30 días) igual hay que
    # declararlo, pero no se cuenta: no hay nada físico. La pantalla lo
    # prellena con el total del sistema y lo deja de sólo lectura.
    entra_al_arqueo: bool
    # `None` en cierre ciego, para los medios que SE CUENTAN. Este total
    # incluye la base: es, literalmente, lo que debería haber en el cajón.
    # Mandarlo equivale a mandar el esperado con otro nombre — que es lo que
    # pasaba: `esperado_por_medio` se ocultaba con cuidado y esta cifra, que es
    # la misma, salía en la respuesta y se pintaba encima del formulario.
    total_centavos: Optional[int] = None


class MovimientoManual(BaseModel):
    movimiento_id: str
    tipo: str
    monto_centavos: int
    motivo: str
    quien: str


class ResumenCierre(BaseModel):
    sesion_id: str
    numero_turno: int
    cajera_nombre: str
    abierta_en: str
    transacciones: int
    ventas_brutas_centavos: int
    descuentos_centavos: int
    anuladas: int
    monto_anulado_centavos: int
    medios: List[MedioResumen]
    base_inicial_centavos: int
    ventas_en_borrador: int
    documentos_pendientes: int
    cierre_ciego: bool
    umbral_descuadre_centavos: int
    # Retiros, gastos e ingresos. Van APARTE del desglose por medio de pago:
    # mezclarlos haría que ese desglose no cuadre con lo vendido, y es justo el
    # número que la administradora compara contra el informe del día.
    movimientos: List[MovimientoManual] = []
    puede_mover_caja: bool = False
    # Permiso DISTINTO al de mover caja: sacar plata del cajón y deshacer una
    # venta cobrada no son la misma operación ni las hace la misma persona.
    puede_anular_venta: bool = False
    # Sólo viene si NO es ciego o si quien mira tiene permiso de verlo.
    esperado_por_medio: Optional[dict] = None
    denominaciones: List[Denominacion] = []
    # Lo que se contó al ABRIR. Va aquí porque es el número contra el que se
    # está midiendo este cierre: si el cajón amaneció corto y se explicó, quien
    # cierra tiene derecho a verlo antes de firmar su propia diferencia.
    base_esperada_centavos: Optional[int] = None
    base_justificacion: Optional[str] = None


class ConteoEntrada(BaseModel):
    medio_pago_id: str
    # Uno de los dos. `piezas` para el efectivo: la cajera mete cantidades y el
    # total lo saca el sistema, así que deja de ser un número que se pueda
    # escribir de memoria. `contado_centavos` para los demás medios, que no
    # tienen denominaciones y cuya cifra se lee del cierre del datáfono.
    contado_centavos: Optional[int] = Field(default=None, ge=0)
    piezas: Optional[Dict[int, int]] = None


class CerrarCajaEntrada(BaseModel):
    sesion_id: str
    conteos: List[ConteoEntrada]
    justificacion: Optional[str] = None


class CierreSalida(BaseModel):
    sesion_id: str
    numero_turno: int
    diferencia_centavos: int
    cuadro: bool
    autorizado_por: Optional[str] = None
    # El id sirve para la auditoría; a la pantalla hay que darle el NOMBRE.
    # «autorizado por laura» delata que nadie miró esa frase.
    autorizado_por_nombre: Optional[str] = None


@router.get("/caja/cierre/resumen", response_model=ResumenCierre)
async def resumen_cierre(
    sesion_id: str = Query(),
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Lo que se ve antes de contar.

    EN CIERRE CIEGO NO VIENE EL ESPERADO. No es un olvido: si la cajera ve
    cuánto debería haber, escribe cuánto debería haber, y el arqueo deja de
    medir nada. Se revela al declarar el conteo, o antes si quien mira tiene
    permiso para verlo (un supervisor).
    """
    from sqlalchemy import text as _t

    async with uow as t:
        sesion = await t.turnos.cargar(sesion_id)
        datos = await t.turnos.resumen(sesion_id)
        borradores = await t.turnos.ventas_en_borrador(sesion_id)
        pendientes = await t.turnos.documentos_pendientes(sesion_id)
        movimientos = await t.turnos.movimientos_manuales(sesion_id)
        cab = (await t.sesion.execute(_t("""
            SELECT s.numero_turno, s.abierta_en, s.base_inicial,
                   coalesce(p.nombre, s.abierta_por) AS cajera,
                   coalesce(pp.puede_ver_esperado, false)  AS puede_ver,
                   coalesce(pp.puede_mover_caja, false)    AS puede_mover,
                   coalesce(pp.puede_anular_venta, false)  AS puede_anular
              FROM retail.sesiones_caja s
              LEFT JOIN retail.permisos_pos p ON p.usuario_id = s.abierta_por
              LEFT JOIN retail.permisos_pos pp ON pp.usuario_id = :quien
             WHERE s.id = :i
        """), {"i": sesion_id, "quien": usuario.id})).mappings().one()
        denominaciones = await _denominaciones(t.sesion)

    puede_ver = bool(cab["puede_ver"]) or not sesion.cierre_ciego
    esperado = None
    if puede_ver:
        esperado = {
            m: sesion.esperado_de(m, autorizado_a_ver=True).centavos
            for m in sesion.medios_movidos()
        }

    return ResumenCierre(
        sesion_id=sesion_id, numero_turno=cab["numero_turno"],
        cajera_nombre=cab["cajera"], abierta_en=cab["abierta_en"].isoformat(),
        transacciones=datos["transacciones"],
        ventas_brutas_centavos=datos["ventas_brutas"],
        descuentos_centavos=datos["descuentos"],
        anuladas=datos["anuladas"],
        monto_anulado_centavos=datos["monto_anulado"],
        medios=[MedioResumen(medio_pago_id=m["medio_pago_id"],
                             nombre=m["nombre"], tipo=m.get("tipo", "otro"),
                             es_efectivo=m["es_efectivo"],
                             entra_al_arqueo=m["entra_al_arqueo"],
                             # Lo que NO se cuenta (un crédito a 30 días) sí
                             # viaja: la pantalla lo necesita para declararlo
                             # y no hay nada que medir con él.
                             total_centavos=(int(m["total"])
                                             if puede_ver or not m["entra_al_arqueo"]
                                             else None))
                for m in datos["medios"]],
        base_inicial_centavos=int(cab["base_inicial"]),
        ventas_en_borrador=borradores,
        documentos_pendientes=pendientes,
        cierre_ciego=sesion.cierre_ciego,
        umbral_descuadre_centavos=sesion.umbral_descuadre.centavos,
        movimientos=[MovimientoManual(
            movimiento_id=m["id"], tipo=m["tipo"],
            monto_centavos=int(m["monto"]), motivo=m["motivo"],
            quien=m["quien"]) for m in movimientos],
        puede_mover_caja=bool(cab["puede_mover"]),
        puede_anular_venta=bool(cab["puede_anular"]),
        esperado_por_medio=esperado,
        denominaciones=[Denominacion(**d) for d in denominaciones],
        base_esperada_centavos=(None if sesion.base_esperada is None
                                else sesion.base_esperada.centavos),
        base_justificacion=sesion.base_justificacion,
    )


@router.post("/caja/cierre", response_model=CierreSalida)
async def cerrar_caja(
    entrada: CerrarCajaEntrada,
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Cierra el turno. Las reglas las pone el AGREGADO, no este endpoint.

    Si la diferencia supera el umbral exige justificación escrita y firma de
    un supervisor — un faltante sin explicación no se puede cerrar solo.
    """
    from datetime import datetime, timezone
    from sqlalchemy import text as _t
    from backend.modules.retail.domain.shared.dinero import Dinero

    ahora = datetime.now(timezone.utc)

    async with uow as t:
        sesion = await t.turnos.cargar(entrada.sesion_id)
        borradores = await t.turnos.ventas_en_borrador(entrada.sesion_id)
        pendientes = await t.turnos.documentos_pendientes(entrada.sesion_id)

        # El permiso lo trae quien tiene la sesión abierta. Ya no hay un PIN
        # que un tercero teclee: o este usuario puede cerrar con descuadre, o
        # tiene que entrar alguien que pueda, con su correo y contraseña.
        fila_permiso = (await t.sesion.execute(_t("""
            SELECT coalesce(puede_cerrar_con_descuadre, false) AS puede,
                   coalesce(nombre, usuario_id) AS nombre
              FROM retail.permisos_pos WHERE usuario_id = :u AND activo
        """), {"u": usuario.id})).mappings().first()
        puede_descuadre = bool(fila_permiso and fila_permiso["puede"])
        quien = fila_permiso["nombre"] if fila_permiso else usuario.nombre

        try:
            # `confirmado=True` porque la pantalla ya mostró los pendientes y
            # la cajera siguió: bloquear el cierre por una caída de Siigo
            # dejaría a la tienda sin poder cerrar.
            sesion.iniciar_arqueo(ventas_en_borrador=borradores,
                                  documentos_fiscales_pendientes=pendientes,
                                  confirmado=True)
            from backend.modules.retail.domain.caja.conteo_denominacion import (
                ConteoDenominacion,
            )
            activas = [d["valor_centavos"] for d in await t.turnos.denominaciones()]
            conteos, piezas_efectivo = {}, None

            for c in entrada.conteos:
                if c.piezas is not None:
                    if c.contado_centavos is not None:
                        # Dos representaciones del mismo dinero que no se
                        # obligan a coincidir es el origen exacto de un
                        # descuadre inexplicable. Se manda una.
                        raise HTTPException(400, {
                            "error": "conteo_ambiguo",
                            "mensaje": "Manda las piezas o el total, no ambos."})
                    if c.medio_pago_id != sesion.medio_efectivo_id:
                        # Un datáfono no tiene billetes. Aceptarlo y quedarse
                        # con el total descartaría el desglose en silencio: la
                        # pantalla creería haber guardado un conteo que no
                        # existe, y al recontar no habría nada que mirar.
                        raise HTTPException(400, {
                            "error": "denominaciones_en_medio_no_efectivo",
                            "mensaje": f"{c.medio_pago_id} no se cuenta por "
                                       f"billetes. Manda el total."})
                    contado = ConteoDenominacion(c.piezas, moneda=sesion.moneda)
                    contado.solo_denominaciones(activas)
                    monto = contado.total()
                    piezas_efectivo = contado
                elif c.contado_centavos is not None:
                    monto = Dinero(c.contado_centavos, sesion.moneda)
                else:
                    raise HTTPException(400, {
                        "error": "conteo_vacio",
                        "mensaje": f"Falta declarar {c.medio_pago_id}."})

                sesion.declarar_conteo(c.medio_pago_id, monto,
                                       usuario_id=usuario.id)
                conteos[c.medio_pago_id] = monto

            evento = sesion.cerrar(
                usuario_id=usuario.id, ahora=ahora,
                justificacion=entrada.justificacion,
                puede_cerrar_con_descuadre=puede_descuadre)
        except RequiereAutorizacion as e:
            raise HTTPException(403, {"error": "sin_permiso_descuadre",
                                      "mensaje": str(e),
                                      "accion_sugerida": "entrar_con_otro_usuario"})
        except ReglaDeNegocio as e:
            raise HTTPException(400, {"error": "regla_de_negocio",
                                      "mensaje": str(e)})

        await t.turnos.cerrar(
            sesion=sesion, conteos=conteos, usuario_id=usuario.id,
            justificacion=entrada.justificacion,
            autorizado_por=evento.autorizado_por, ahora=ahora)
        # Las piezas, no sólo el total. El error más común de un cierre es una
        # fila mal digitada, y con el total guardado solo es irreconstruible:
        # quien revisa ve «declaró 4 de $50.000» y va a mirar si había 5.
        await t.turnos.guardar_conteo(
            sesion_id=sesion.id, momento="cierre",
            conteo=piezas_efectivo, usuario_id=usuario.id)
        # Tres niveles, no dos. Marcar CRÍTICO cualquier diferencia —incluso
        # $100 de vuelto mal dado— llena el log de críticos todos los días, y
        # un log que siempre tiene críticos no lo revisa nadie: el descuadre
        # que sí importa se pierde entre el ruido. El umbral de la tienda ya
        # define cuál es «el que importa»; se usa ese mismo.
        if evento.cuadro:
            severidad = "info"
        elif abs(evento.diferencia.centavos) > sesion.umbral_descuadre.centavos:
            severidad = "critico"
        else:
            severidad = "aviso"

        await t.auditoria.registrar(
            evento="caja.cerrada", ocurrido_en=ahora,
            severidad=severidad,
            tienda_id=sesion.tienda_id, caja_id=sesion.caja_id,
            sesion_id=sesion.id, usuario_id=usuario.id,
            agregado_tipo="sesion_caja", agregado_id=sesion.id,
            payload={"numero_turno": sesion.numero_turno,
                     "diferencia": evento.diferencia.centavos,
                     "cuadro": evento.cuadro,
                     "justificacion": entrada.justificacion,
                     "cerrada_por": usuario.id})
        await t.commit()

    return CierreSalida(
        sesion_id=sesion.id, numero_turno=sesion.numero_turno,
        diferencia_centavos=evento.diferencia.centavos,
        cuadro=evento.cuadro, autorizado_por=evento.autorizado_por,
        autorizado_por_nombre=quien if evento.autorizado_por else None,
    )


# ── Inventario (vista 6 del handoff) ────────────────────────────────────────

class CeldaTallaSalida(BaseModel):
    talla: str
    disponible: int
    minimo: int
    es_bajo: bool


class FilaInventarioSalida(BaseModel):
    referencia: str
    nombre: str
    color: str
    categoria: str
    precio_con_iva_centavos: int
    tallas: List[CeldaTallaSalida]
    total: int
    en_otras_ubicaciones: int
    estado: str


class InventarioSalida(BaseModel):
    # Las columnas de talla VIENEN CON LOS DATOS. El handoff dibuja T24…T32
    # (tallaje americano); los SKU de MALE parsean a 4, 6, 8, 10, 12. Fijarlas
    # en la pantalla haría que una talla nueva no apareciera nunca.
    columnas_talla: List[str]
    filas: List[FilaInventarioSalida]
    umbral_tienda: int
    referencias: int
    con_stock_bajo: int
    categorias: List[str]


@router.get("/inventario", response_model=InventarioSalida)
async def consultar_inventario(
    ubicacion_id: str = Query(),
    tienda_id: str = Query(),
    q: str = Query("", max_length=120),
    categoria: str = Query(""),
    solo_bajos: bool = Query(False),
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Stock por referencia y talla en ESTA ubicación.

    Es una consulta, no un comando: no reserva ni mueve nada. El número que
    devuelve ya descuenta lo reservado por otras cajas.
    """
    from backend.modules.retail.application.consultas.consultar_inventario import (
        ConsultarInventario,
    )
    from backend.modules.retail.application.consultas.listar_referencias import (
        ListarReferencias,
    )

    async with uow as t:
        inv = await ConsultarInventario(t.sesion).ejecutar(
            ubicacion_id=ubicacion_id, tienda_id=tienda_id, texto=q,
            categoria=categoria, solo_bajos=solo_bajos)
        categorias = await ListarReferencias(t.sesion).categorias()

    return InventarioSalida(
        columnas_talla=inv.columnas_talla,
        filas=[FilaInventarioSalida(
            referencia=f.referencia, nombre=f.nombre, color=f.color,
            categoria=f.categoria,
            precio_con_iva_centavos=f.precio_con_iva_centavos,
            tallas=[CeldaTallaSalida(talla=c.talla, disponible=c.disponible,
                                     minimo=c.minimo, es_bajo=c.es_bajo)
                    for c in f.tallas],
            total=f.total, en_otras_ubicaciones=f.en_otras_ubicaciones,
            estado=f.estado,
        ) for f in inv.filas],
        umbral_tienda=inv.umbral_tienda,
        referencias=inv.referencias, con_stock_bajo=inv.con_stock_bajo,
        categorias=categorias,
    )


# ── Conteo de inventario cargado en el POS (29-oct-2026) ────────────────────
#  Cuando la página de Siigo no deja cargar el conteo de una tienda. Ver
#  `conteo_tienda.py`: la foto se carga aquí, la sincronización no toca la
#  tienda mientras esté pendiente, y el POS entrega lo que hay que poner en
#  Siigo cuando funcione.

class LineaConteo(BaseModel):
    codigo: str = Field(max_length=60)
    cantidad: int


class ConteoEntrada(BaseModel):
    tienda_id: str
    lineas: List[LineaConteo] = Field(min_length=1, max_length=5000)
    #  Lo que no aparece en el conteo queda en cero. Un conteo de verdad es
    #  completo; parcial sirve para corregir unas pocas referencias.
    completo: bool = True
    conteo_id: Optional[str] = Field(None, description="ULID del equipo; "
                                     "obligatorio para aplicar")


async def _exigir_permiso_inventario(t, usuario: CurrentUser) -> None:
    """El mismo permiso que sacar plata de la caja: el de la administradora.
    Poner una tienda en cero no lo puede hacer cualquier cajera."""
    from sqlalchemy import text as _t
    puede = bool((await t.sesion.execute(_t("""
        SELECT coalesce(puede_mover_caja, false) FROM retail.permisos_pos
         WHERE usuario_id = :u AND activo
    """), {"u": usuario.id})).scalar())
    if not puede:
        raise HTTPException(403, {
            "error": "sin_permiso_inventario",
            "mensaje": "Cargar un conteo es de la administradora. Pide que "
                       "entre alguien con ese permiso."})


def _conteo_http(e: Exception):
    from backend.modules.retail.conteo_tienda import ConteoInvalido
    if isinstance(e, ConteoInvalido):
        raise HTTPException(400, {"error": "conteo_invalido", "mensaje": str(e)})
    raise e


@router.post("/inventario/conteo/ensayo")
async def ensayar_conteo(
    entrada: ConteoEntrada,
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Lo que cambiaría el conteo, sin escribir nada."""
    from backend.modules.retail import conteo_tienda
    async with uow as t:
        await _exigir_permiso_inventario(t, usuario)
        try:
            p = await conteo_tienda.preparar(
                t.sesion, tienda_id=entrada.tienda_id,
                lineas=[l.model_dump() for l in entrada.lineas],
                completo=entrada.completo)
        except Exception as e:  # noqa: BLE001
            _conteo_http(e)
    return {k: v for k, v in p.items() if not k.startswith("_")}


@router.post("/inventario/conteo")
async def cargar_conteo(
    entrada: ConteoEntrada,
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Deja la tienda exactamente como se contó. CRÍTICO en la auditoría:
    un conteo puede poner media tienda en cero."""
    from datetime import datetime, timezone
    from backend.modules.retail import conteo_tienda
    if not entrada.conteo_id:
        raise HTTPException(400, {"error": "conteo_invalido",
                                  "mensaje": "Falta el identificador del conteo."})
    async with uow as t:
        await _exigir_permiso_inventario(t, usuario)
        try:
            r = await conteo_tienda.aplicar(
                t.sesion, conteo_id=entrada.conteo_id,
                tienda_id=entrada.tienda_id,
                lineas=[l.model_dump() for l in entrada.lineas],
                completo=entrada.completo, usuario_id=usuario.id)
        except Exception as e:  # noqa: BLE001
            _conteo_http(e)
        if not r["ya_estaba"]:
            await t.auditoria.registrar(
                evento="inventario.conteo", ocurrido_en=datetime.now(timezone.utc),
                severidad="critico", tienda_id=entrada.tienda_id,
                usuario_id=usuario.id, agregado_tipo="conteo_inventario",
                agregado_id=entrada.conteo_id,
                payload={"completo": entrada.completo,
                         "referencias": r["referencias_contadas"],
                         "unidades_antes": r["unidades_antes"],
                         "unidades_despues": r["unidades_despues"],
                         "cambios": len(r["cambios"]),
                         "a_cero": len(r["a_cero"]),
                         "desconocidos": r["desconocidos"][:50]})
        await t.commit()
    return r


@router.get("/inventario/conteos")
async def listar_conteos(
    tienda_id: str = Query(),
    sesion=Depends(sesion_lectura),
    _: CurrentUser = Depends(require_permission("retail", "ver")),
):
    from sqlalchemy import text as _t
    filas = (await sesion.execute(_t("""
        SELECT id, estado, completo, referencias, unidades, creado_por,
               creado_en, en_siigo_en
          FROM retail.conteos_inventario
         WHERE tienda_id = :t ORDER BY creado_en DESC LIMIT 20
    """), {"t": tienda_id})).mappings().all()
    return [{**dict(f), "creado_en": f["creado_en"].isoformat(),
             "en_siigo_en": f["en_siigo_en"].isoformat() if f["en_siigo_en"] else None}
            for f in filas]


@router.get("/inventario/conteos/{conteo_id}/para-siigo")
async def conteo_para_siigo(
    conteo_id: str,
    sesion=Depends(sesion_lectura),
    _: CurrentUser = Depends(require_permission("retail", "ver")),
):
    from backend.modules.retail import conteo_tienda
    try:
        return await conteo_tienda.para_siigo(sesion, conteo_id=conteo_id)
    except Exception as e:  # noqa: BLE001
        _conteo_http(e)


@router.post("/inventario/conteos/{conteo_id}/en-siigo")
async def conteo_en_siigo(
    conteo_id: str,
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Ya se cargó en Siigo: la sincronización vuelve a manejar la tienda."""
    from datetime import datetime, timezone
    from backend.modules.retail import conteo_tienda
    async with uow as t:
        await _exigir_permiso_inventario(t, usuario)
        try:
            await conteo_tienda.marcar_en_siigo(
                t.sesion, conteo_id=conteo_id, usuario_id=usuario.id)
        except Exception as e:  # noqa: BLE001
            _conteo_http(e)
        await t.auditoria.registrar(
            evento="inventario.conteo_en_siigo",
            ocurrido_en=datetime.now(timezone.utc), severidad="aviso",
            usuario_id=usuario.id, agregado_tipo="conteo_inventario",
            agregado_id=conteo_id, payload={"conteo_id": conteo_id})
        await t.commit()
    return {"conteo_id": conteo_id, "estado": "en_siigo"}


# ── Panel de ventas del día (vista 8 del handoff) ───────────────────────────

class BarraHoraSalida(BaseModel):
    hora: int
    etiqueta: str
    ventas_centavos: int
    transacciones: int


class MasVendidoSalida(BaseModel):
    posicion: int
    referencia: str
    nombre: str
    color: str
    unidades: int
    valor_centavos: int


class PanelSalida(BaseModel):
    # La fecha viaja porque es la de LA TIENDA, no la del navegador. Un panel
    # que no dice de qué día habla es una cifra sin contexto — y el corte del
    # día en UTC−5 no coincide con el del servidor.
    fecha: str
    tienda_nombre: str
    ventas_centavos: int
    transacciones: int
    ticket_promedio_centavos: int
    unidades: int
    anuladas: int
    monto_anulado_centavos: int
    descuentos_centavos: int
    #  Lo devuelto en el periodo y la venta neta (ventas − devoluciones): la
    #  cifra que cuadra con Siigo.
    devoluciones: int = 0
    monto_devuelto_centavos: int = 0
    venta_neta_centavos: int = 0
    horas: List[BarraHoraSalida]
    mas_vendidos: List[MasVendidoSalida]
    #  El periodo consultado y sus filtros.
    desde: str = ""
    hasta: str = ""
    hora_desde: int = 0
    hora_hasta: int = 23
    categoria: Optional[str] = None
    categorias: List[str] = []
    #  Ventas por FIT (la categoría de la prenda) y, en un rango, por día.
    por_fit: List[dict] = []
    por_dia: List[dict] = []


async def _exigir_tienda(t, usuario, tienda_id: str) -> None:
    """403 si esa tienda no es de quien pregunta. El administrador las ve
    todas; quien tiene el permiso del OS sin fila en el POS mira como antes."""
    if usuario.rol == "admin":
        return
    from sqlalchemy import text as _t
    suyas = (await t.sesion.execute(_t("""
        SELECT coalesce(tiendas, '{}') FROM retail.permisos_pos
         WHERE usuario_id = :u AND activo
    """), {"u": usuario.id})).scalar()
    if suyas is not None and tienda_id not in list(suyas):
        raise HTTPException(403, {
            "error": "tienda_ajena",
            "mensaje": "No estás asignada a esa tienda."})


@router.get("/panel", response_model=PanelSalida)
async def panel_del_dia(
    tienda_id: str = Query(),
    desde: Optional[str] = Query(None, max_length=10),
    hasta: Optional[str] = Query(None, max_length=10),
    hora_desde: Optional[int] = Query(None, ge=0, le=23),
    hora_hasta: Optional[int] = Query(None, ge=0, le=23),
    categoria: Optional[str] = Query(None, max_length=80),
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Cómo va el día en ESTA tienda."""
    from backend.modules.retail.application.consultas.panel_ventas import (
        PanelVentas,
    )

    try:
        async with uow as t:
            # El panel de una tienda lo ve quien trabaja en ella (o un
            # administrador). Desde que el panel deja cambiar de tienda, que
            # el parámetro viaje en la dirección ya no puede ser la única
            # barrera.
            await _exigir_tienda(t, usuario, tienda_id)
            p = await PanelVentas(t.sesion).ejecutar(
                tienda_id=tienda_id, desde=desde, hasta=hasta,
                hora_desde=hora_desde, hora_hasta=hora_hasta,
                categoria=categoria)
    except ReglaDeNegocio as e:
        raise HTTPException(400, {"error": "regla_de_negocio",
                                  "mensaje": str(e)})

    return PanelSalida(
        fecha=p.fecha, tienda_nombre=p.tienda_nombre,
        ventas_centavos=p.ventas_centavos, transacciones=p.transacciones,
        ticket_promedio_centavos=p.ticket_promedio_centavos,
        unidades=p.unidades, anuladas=p.anuladas,
        monto_anulado_centavos=p.monto_anulado_centavos,
        descuentos_centavos=p.descuentos_centavos,
        devoluciones=p.devoluciones,
        monto_devuelto_centavos=p.monto_devuelto_centavos,
        venta_neta_centavos=p.venta_neta_centavos,
        horas=[BarraHoraSalida(hora=h.hora, etiqueta=h.etiqueta,
                               ventas_centavos=h.ventas_centavos,
                               transacciones=h.transacciones) for h in p.horas],
        mas_vendidos=[MasVendidoSalida(
            posicion=m.posicion, referencia=m.referencia, nombre=m.nombre,
            color=m.color, unidades=m.unidades,
            valor_centavos=m.valor_centavos) for m in p.mas_vendidos],
        desde=p.desde, hasta=p.hasta, hora_desde=p.hora_desde,
        hora_hasta=p.hora_hasta, categoria=p.categoria,
        categorias=p.categorias,
        por_fit=[f.__dict__ for f in p.por_fit],
        por_dia=[d.__dict__ for d in p.por_dia],
    )


# ── Lo que se puede vender con envío ────────────────────────────────────────

@router.get("/catalogo/en-linea")
async def catalogo_en_linea(
    tienda_id: str = Query(),
    q: str = Query("", max_length=80),
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Lo que la tienda en línea tiene para vender AHORA: prenda, tallas,
    precio de hoy y cuántas hay en la bodega que despacha. Es de donde elige
    la vendedora cuando la venta es con envío a domicilio.
    """
    import asyncio

    from sqlalchemy import text as _t

    from backend.modules.retail.envio import puede_vender_con_envio
    from backend.modules.retail.infrastructure import tienda_en_linea

    async with uow as t:
        await _exigir_tienda(t, usuario, tienda_id)
        puede = (await t.sesion.execute(_t(
            "SELECT vende_con_envio FROM retail.tiendas WHERE id = :t"),
            {"t": tienda_id})).scalar()
    puede = puede_vender_con_envio(habilitada=bool(puede), tienda_id=tienda_id,
                                   rol=usuario.rol)
    if not puede:
        raise HTTPException(400, {
            "error": "sin_envio",
            "mensaje": "Esta tienda no tiene habilitada la venta con envío "
                       "a domicilio."})
    try:
        productos = await asyncio.to_thread(tienda_en_linea.buscar, q)
    except tienda_en_linea.TiendaEnLineaNoDisponible:
        raise HTTPException(503, {
            "error": "tienda_en_linea_no_disponible",
            "mensaje": "La tienda en línea no contestó. Intenta de nuevo en "
                       "un momento."})
    return {"productos": productos}


# ── El tablero de las tiendas ───────────────────────────────────────────────

class TiendaDelTableroSalida(BaseModel):
    id: str
    nombre: str
    ventas_centavos: int
    transacciones: int
    ticket_promedio_centavos: int
    unidades: int
    descuentos_centavos: int
    anuladas: int
    monto_anulado_centavos: int
    devoluciones: int
    monto_devuelto_centavos: int
    cambios: int = 0
    monto_cambios_centavos: int = 0
    reembolsos: int = 0
    monto_reembolsado_centavos: int = 0
    ventas_anterior_centavos: int
    transacciones_anterior: int
    ultima_venta: str = ""
    turnos_abiertos: List[dict] = []
    medios: List[dict] = []
    cajeras: List[dict] = []
    #  De lo vendido, cuánto fue con envío a domicilio (ya incluido arriba).
    con_envio: int = 0
    monto_con_envio_centavos: int = 0


class TableroSalida(BaseModel):
    hoy: str
    desde: str
    hasta: str
    anterior_desde: str
    anterior_hasta: str
    anterior_cortado: bool
    tiendas: List[TiendaDelTableroSalida]
    serie_por: str
    serie: List[dict] = []
    mas_vendidos: List[dict] = []
    detalle_devoluciones: List[dict] = []
    detalle_anuladas: List[dict] = []
    #  Pedidos con envío que necesitan a la oficina, de cualquier fecha.
    despachos_por_resolver: int = 0


@router.get("/tablero", response_model=TableroSalida)
async def tablero_de_las_tiendas(
    desde: Optional[str] = Query(None, max_length=10),
    hasta: Optional[str] = Query(None, max_length=10),
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Cómo van TODAS las tiendas, lado a lado. Sólo para administradores.

    El Panel es de una tienda y lo ve quien trabaja en ella. Esto cruza las
    tiendas —cuánto vendió cada una, con qué medio y quién—: es información
    de quien administra el negocio, no de una caja. Lo decide el servidor; la
    pantalla sólo esconde el enlace.
    """
    if usuario.rol != "admin":
        raise HTTPException(403, {
            "error": "solo_administrador",
            "mensaje": "El tablero de las tiendas es sólo para "
                       "administradores."})
    from backend.modules.retail.application.consultas.tablero_tiendas import (
        TableroTiendas,
    )

    try:
        async with uow as t:
            tb = await TableroTiendas(t.sesion).ejecutar(desde=desde, hasta=hasta)
    except ReglaDeNegocio as e:
        raise HTTPException(400, {"error": "regla_de_negocio",
                                  "mensaje": str(e)})

    return TableroSalida(
        hoy=tb.hoy, desde=tb.desde, hasta=tb.hasta,
        anterior_desde=tb.anterior_desde, anterior_hasta=tb.anterior_hasta,
        anterior_cortado=tb.anterior_cortado,
        tiendas=[TiendaDelTableroSalida(
            **{k: v for k, v in x.__dict__.items()},
            ticket_promedio_centavos=x.ticket_promedio_centavos)
            for x in tb.tiendas],
        serie_por=tb.serie_por, serie=tb.serie, mas_vendidos=tb.mas_vendidos,
        detalle_devoluciones=tb.detalle_devoluciones,
        detalle_anuladas=tb.detalle_anuladas,
        despachos_por_resolver=tb.despachos_por_resolver)


# ── La tirilla ──────────────────────────────────────────────────────────────

class LineaTirillaSalida(BaseModel):
    sku: str
    descripcion: str
    cantidad: int
    precio_unitario_centavos: int
    descuento_centavos: int
    descuento_motivo: Optional[str] = None
    total_centavos: int


class EntregaTirillaSalida(BaseModel):
    destinatario: str
    direccion: str
    complemento: str = ""
    ciudad: str
    departamento: str


class ImpuestoTirillaSalida(BaseModel):
    tasa: str
    base_centavos: int
    impuesto_centavos: int


class PagoTirillaSalida(BaseModel):
    nombre: str
    monto_centavos: int
    referencia: Optional[str] = None


class TirillaSalida(BaseModel):
    razon_social: str
    nit: str
    direccion: str
    telefono: str
    tienda_nombre: str
    resolucion_dian: Optional[str] = None
    mensaje: Optional[str] = None
    numero: str
    fecha: str
    caja_nombre: str
    cajera_nombre: str
    cliente_nombre: Optional[str] = None
    cliente_documento: Optional[str] = None
    #  Sólo en una venta con envío a domicilio.
    entrega: Optional[EntregaTirillaSalida] = None
    lineas: List[LineaTirillaSalida]
    pagos: List[PagoTirillaSalida]
    # Presentados como en la tirilla real de Siigo: «Subtotal» es la base
    # ANTES de IVA, no el total con IVA. Ver docs/retail-pos/tirilla-real-siigo.md
    subtotal_centavos: int
    descuento_centavos: int
    total_bruto_centavos: int = 0
    descuento_base_centavos: int = 0
    total_centavos: int
    base_gravable_centavos: int
    iva_centavos: int
    impuestos: List[ImpuestoTirillaSalida] = []
    pagado_centavos: int
    vuelto_centavos: int
    unidades: int
    estado_fiscal: str
    documento_fiscal: Optional[str] = None
    cufe: Optional[str] = None
    anulada: bool
    # El QR ya dibujado: `qr_ruta` es el atributo `d` de un <path> SVG. Se
    # genera en el servidor, junto a los datos fiscales — un QR mal codificado
    # en un papel fiscal es peor que no tenerlo, y nadie lo descubre hasta que
    # alguien lo escanea. Viene vacío mientras no haya documento emitido.
    qr_contenido: Optional[str] = None
    qr_ruta: Optional[str] = None
    qr_modulos: int = 0
    # Decide el encabezado del papel. Si es False, la tirilla se imprime como
    # COMPROBANTE INTERNO y lo dice: un papel con pinta de documento fiscal
    # que no lo es convierte un problema de software en uno con la DIAN.
    es_documento_fiscal: bool
    fecha_expedicion: Optional[str] = None
    regimen: Optional[str] = None
    # La factura viene en camino: la pantalla espera unos segundos antes de
    # imprimir para entregar la factura y no un comprobante.
    factura_en_camino: bool = False


@router.get("/ventas/{venta_id}/tirilla", response_model=TirillaSalida)
async def tirilla(
    venta_id: str,
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Lo que se imprime, LEÍDO DE LA BASE.

    No se arma desde el carrito que la pantalla todavía tiene en memoria: la
    tirilla es el comprobante de lo que quedó registrado. Si el servidor guardó
    algo distinto —un redondeo, una línea que no entró—, el papel tiene que
    decir lo que quedó, no lo que la pantalla creía.

    Es también lo que permite reimprimir tres días después, que es cuando la
    clienta vuelve a cambiar la prenda.
    """
    from backend.modules.retail.application.consultas.tirilla import ArmarTirilla

    try:
        async with uow as t:
            d = await ArmarTirilla(t.sesion).ejecutar(venta_id)
    except ReglaDeNegocio as e:
        raise HTTPException(404, {"error": "no_encontrada", "mensaje": str(e)})

    return TirillaSalida(
        razon_social=d.razon_social, nit=d.nit, direccion=d.direccion,
        telefono=d.telefono, tienda_nombre=d.tienda_nombre,
        resolucion_dian=d.resolucion_dian, mensaje=d.mensaje,
        numero=d.numero, fecha=d.fecha, caja_nombre=d.caja_nombre,
        cajera_nombre=d.cajera_nombre, cliente_nombre=d.cliente_nombre,
        cliente_documento=d.cliente_documento,
        entrega=EntregaTirillaSalida(**d.entrega) if d.entrega else None,
        lineas=[LineaTirillaSalida(
            sku=l.sku, descripcion=l.descripcion, cantidad=l.cantidad,
            precio_unitario_centavos=l.precio_unitario_centavos,
            descuento_centavos=l.descuento_centavos,
            descuento_motivo=l.descuento_motivo,
            total_centavos=l.total_centavos) for l in d.lineas],
        pagos=[PagoTirillaSalida(nombre=p.nombre, monto_centavos=p.monto_centavos,
                                 referencia=p.referencia) for p in d.pagos],
        subtotal_centavos=d.subtotal_centavos,
        total_bruto_centavos=d.total_bruto_centavos,
        descuento_base_centavos=d.descuento_base_centavos,
        impuestos=[ImpuestoTirillaSalida(**i) for i in d.impuestos],
        descuento_centavos=d.descuento_centavos,
        total_centavos=d.total_centavos,
        base_gravable_centavos=d.base_gravable_centavos,
        iva_centavos=d.iva_centavos, pagado_centavos=d.pagado_centavos,
        vuelto_centavos=d.vuelto_centavos, unidades=d.unidades,
        estado_fiscal=d.estado_fiscal, documento_fiscal=d.documento_fiscal,
        cufe=d.cufe, anulada=d.anulada,
        qr_contenido=d.qr_contenido, qr_ruta=d.qr_ruta,
        qr_modulos=d.qr_modulos,
        es_documento_fiscal=d.es_documento_fiscal,
        fecha_expedicion=d.fecha_expedicion, regimen=d.regimen,
        factura_en_camino=d.factura_en_camino,
    )


# ── Consecutivos ────────────────────────────────────────────────────────────

class BloqueSalida(BaseModel):
    prefijo: str
    desde: int
    hasta: int
    siguiente: int


@router.post("/caja/consecutivos", response_model=BloqueSalida)
async def arrendar_bloque(
    caja_id: str = Query(),
    dispositivo_id: Optional[str] = Query(None),
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Arrienda el bloque siguiente. Lo pide el dispositivo al 80 % consumido.

    Al 80 % y no al agotarse: si se espera al último número, la petición cae
    justo cuando ya no quedan, y si en ese momento no hay red la caja se queda
    sin poder vender.
    """
    async with uow as t:
        prefijo = await _prefijo_de(t, caja_id)
        try:
            bloque = await t.consecutivos.arrendar(
                caja_id=caja_id, prefijo=prefijo, dispositivo_id=dispositivo_id)
        except ReglaDeNegocio as e:
            # «La resolución se agotó» es una regla de negocio con una salida
            # concreta —pedirle a la DIAN una nueva—, no un fallo del servidor.
            # Sin esto salía como 500 y la pantalla mostraba un error genérico
            # justo en el momento en que hace falta saber QUÉ pasó.
            raise HTTPException(400, {"error": "regla_de_negocio",
                                      "mensaje": str(e)})
        await t.commit()

    return BloqueSalida(prefijo=bloque["prefijo"], desde=bloque["desde"],
                        hasta=bloque["hasta"], siguiente=bloque["siguiente"])


async def _anotar_equipo(t, entrada, usuario_id: str) -> None:
    """Deja constancia del equipo antes de arrendarle numeración.

    El bloque referencia al dispositivo, así que tiene que existir primero.
    Si la pantalla no manda id —un cliente viejo— se sigue igual: el bloque
    queda sin dueño y se comporta como antes.
    """
    if not entrada.dispositivo_id:
        return
    await t.consecutivos.registrar_dispositivo(
        dispositivo_id=entrada.dispositivo_id, caja_id=entrada.caja_id,
        nombre=entrada.dispositivo_nombre or "Equipo sin nombre",
        usuario_id=usuario_id)


async def _prefijo_de(t, caja_id: str) -> str:
    """El de Siigo si ya está confirmado; si no, uno local.

    `cajas.prefijo_factura` nace NULL a propósito: el sistema se niega a
    facturar con un prefijo adivinado. Pero el número del TIQUETE no es el
    fiscal —ese lo asigna Siigo al emitir— así que la caja puede numerar desde
    el primer día con un prefijo propio. El día que Siigo quede configurado, el
    prefijo cambia y la numeración simplemente arranca de nuevo bajo el nuevo:
    el índice único es por (caja, prefijo, consecutivo).
    """
    from sqlalchemy import text as _t
    return (await t.sesion.execute(_t("""
        SELECT coalesce(prefijo_factura, 'POS') FROM retail.cajas WHERE id = :c
    """), {"c": caja_id})).scalar() or "POS"


# ── Movimientos de caja: retiro, ingreso, gasto ─────────────────────────────

class MovimientoEntrada(BaseModel):
    movimiento_id: str = Field(description="ULID generado en el dispositivo")
    sesion_id: str
    tipo: str = Field(pattern="^(retiro|ingreso|gasto)$")
    monto_centavos: int = Field(gt=0, description="Siempre positivo; el signo "
                                                  "lo pone el tipo")
    motivo: str = Field(min_length=3, max_length=200)


class MovimientoSalida(BaseModel):
    movimiento_id: str
    tipo: str
    monto_centavos: int
    motivo: str
    efectivo_esperado_centavos: Optional[int] = None


@router.post("/caja/movimientos", response_model=MovimientoSalida)
async def registrar_movimiento(
    entrada: MovimientoEntrada,
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Plata que entra o sale del cajón sin ser una venta.

    SIN ESTO EL CIERRE SE ROMPE A DIARIO: sale plata para un domiciliario o
    para bolsas, no hay dónde anotarlo, y el arqueo lo lee como faltante. La
    cajera termina justificando y buscando un supervisor por algo rutinario, y
    un control que salta con lo normal deja de mirarse en una semana.

    El monto llega SIEMPRE POSITIVO y el signo lo pone el tipo. Dejar que el
    cliente mande negativos permite convertir un retiro en un ingreso con un
    guion de más.
    """
    from datetime import datetime, timezone
    from sqlalchemy import text as _t
    from backend.modules.retail.domain.shared.dinero import Dinero

    ahora = datetime.now(timezone.utc)

    async with uow as t:
        try:
            sesion = await t.turnos.cargar(entrada.sesion_id)
        except ReglaDeNegocio as e:
            raise HTTPException(404, {"error": "no_encontrada",
                                      "mensaje": str(e)})

        puede = bool((await t.sesion.execute(_t("""
            SELECT coalesce(puede_mover_caja, false) FROM retail.permisos_pos
             WHERE usuario_id = :u AND activo
        """), {"u": usuario.id})).scalar())

        monto = Dinero(entrada.monto_centavos, sesion.moneda)
        try:
            if entrada.tipo == "retiro":
                sesion.registrar_retiro(monto, motivo=entrada.motivo,
                                        usuario_id=usuario.id,
                                        puede_mover_caja=puede)
            elif entrada.tipo == "gasto":
                sesion.registrar_gasto(monto, motivo=entrada.motivo,
                                       usuario_id=usuario.id,
                                       puede_mover_caja=puede)
            else:
                sesion.registrar_ingreso(monto, motivo=entrada.motivo,
                                         usuario_id=usuario.id)
        except RequiereAutorizacion as e:
            raise HTTPException(403, {"error": "sin_permiso_caja",
                                      "mensaje": str(e),
                                      "accion_sugerida": "entrar_con_otro_usuario"})
        except ReglaDeNegocio as e:
            raise HTTPException(400, {"error": "regla_de_negocio",
                                      "mensaje": str(e)})

        anotado = sesion.movimientos[-1]
        await t.turnos.anotar_movimiento(
            movimiento_id=entrada.movimiento_id, sesion_id=sesion.id,
            tipo=entrada.tipo, monto=anotado.monto.centavos,
            motivo=entrada.motivo.strip(), usuario_id=usuario.id,
            medio_pago_id=sesion.medio_efectivo_id,
            autorizado_por=anotado.autorizado_por, ahora=ahora)

        # CRÍTICO en la auditoría cuando sale plata: es la operación que más se
        # parece a un robo cuando no queda rastro de por qué.
        await t.auditoria.registrar(
            evento=f"caja.{entrada.tipo}", ocurrido_en=ahora,
            severidad="critico" if entrada.tipo != "ingreso" else "aviso",
            tienda_id=sesion.tienda_id, caja_id=sesion.caja_id,
            sesion_id=sesion.id, usuario_id=usuario.id,
            agregado_tipo="sesion_caja", agregado_id=sesion.id,
            payload={"tipo": entrada.tipo, "monto": anotado.monto.centavos,
                     "motivo": entrada.motivo.strip()})
        await t.commit()

    return MovimientoSalida(
        movimiento_id=entrada.movimiento_id, tipo=entrada.tipo,
        monto_centavos=anotado.monto.centavos, motivo=entrada.motivo.strip(),
        # Lo que queda en el cajón sólo se devuelve a quien puede verlo: con
        # cierre ciego, decirlo aquí sería la puerta de atrás al arqueo.
        efectivo_esperado_centavos=None,
    )


# ── Ventas del turno y anulación ────────────────────────────────────────────

class VentaDelTurno(BaseModel):
    venta_id: str
    numero: str
    hora: str
    total_centavos: int
    unidades: int
    estado: str
    estado_fiscal: str
    cliente_nombre: Optional[str] = None
    motivo_anulacion: Optional[str] = None
    #  Sólo en la lista del panel: el número de la factura, la caja y si su
    #  turno sigue abierto (una venta de un turno cerrado no se anula).
    factura: Optional[str] = None
    caja: Optional[str] = None
    anulable: Optional[bool] = None
    #  `envio` = vendida con envío a domicilio desde la tienda en línea (en
    #  pantalla: «Shopify»), y cómo va su despacho.
    canal: str = "mostrador"
    despacho: Optional[str] = None


class VentasDelDia(BaseModel):
    puede_anular: bool
    ventas: List[VentaDelTurno]


@router.get("/panel/ventas", response_model=VentasDelDia)
async def ventas_del_dia(
    tienda_id: str = Query(),
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Las ventas de HOY de una tienda, para quien la supervisa.

    La lista para anular vivía sólo en el Cierre, que es de la caja del
    equipo: quien administra las dos tiendas desde su computador no tenía
    cómo llegar a una venta de la otra sin cambiar de caja (2026-10-10).
    """
    from sqlalchemy import text as _t

    async with uow as t:
        await _exigir_tienda(t, usuario, tienda_id)
        puede = (await t.sesion.execute(_t("""
            SELECT coalesce(puede_anular_venta, false)
                   AND :t = ANY(coalesce(tiendas, '{}'))
              FROM retail.permisos_pos WHERE usuario_id = :u AND activo
        """), {"u": usuario.id, "t": tienda_id})).scalar()
        filas = (await t.sesion.execute(_t("""
            SELECT v.id, v.numero, v.total, v.estado, v.estado_fiscal,
                   v.motivo_anulacion, ca.nombre AS caja, v.canal,
                   dp.estado AS despacho,
                   -- Lo que ya salió de la bodega tampoco se anula aquí:
                   -- es cambio o devolución.
                   s.estado = 'abierta'
                       AND coalesce(dp.estado, '') NOT IN ('despachado', 'entregado')
                       AS anulable,
                   to_char(v.cerrada_en AT TIME ZONE coalesce(ti.zona_horaria,
                           'America/Bogota'), 'HH24:MI') AS hora,
                   coalesce((SELECT sum(l.cantidad) FROM retail.venta_lineas l
                              WHERE l.venta_id = v.id), 0) AS unidades,
                   trim(concat_ws(' ', c.nombre, c.apellido)) AS cliente,
                   (SELECT d.numero FROM retail.documentos_fiscales d
                     WHERE d.venta_id = v.id AND d.tipo = 'factura_electronica'
                       AND d.numero IS NOT NULL
                     ORDER BY d.creado_en DESC LIMIT 1) AS factura
              FROM retail.ventas v
              JOIN retail.tiendas ti ON ti.id = v.tienda_id
              JOIN retail.sesiones_caja s ON s.id = v.sesion_id
              LEFT JOIN retail.cajas ca ON ca.id = v.caja_id
              LEFT JOIN retail.clientes c ON c.id = v.cliente_id
              LEFT JOIN retail.despachos dp ON dp.venta_id = v.id
             WHERE v.tienda_id = :t AND v.cerrada_en IS NOT NULL
               AND v.origen <> 'siigo_pos'
               AND (v.cerrada_en AT TIME ZONE coalesce(ti.zona_horaria,
                    'America/Bogota'))::date
                 = (now() AT TIME ZONE coalesce(ti.zona_horaria,
                    'America/Bogota'))::date
             ORDER BY v.cerrada_en DESC
        """), {"t": tienda_id})).mappings().all()

    return VentasDelDia(puede_anular=bool(puede), ventas=[VentaDelTurno(
        venta_id=f["id"], numero=f["numero"], hora=f["hora"] or "",
        total_centavos=int(f["total"]), unidades=int(f["unidades"]),
        estado=f["estado"], estado_fiscal=f["estado_fiscal"],
        cliente_nombre=f["cliente"] or None,
        motivo_anulacion=f["motivo_anulacion"], factura=f["factura"],
        caja=f["caja"], anulable=bool(f["anulable"]), canal=f["canal"],
        despacho=f["despacho"]) for f in filas])


@router.get("/caja/ventas", response_model=List[VentaDelTurno])
async def ventas_del_turno(
    sesion_id: str = Query(),
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Las ventas de ESTE turno, para reimprimir o anular.

    Hasta ahora la tirilla sólo se podía reimprimir mientras la pantalla del
    ticket siguiera abierta — ocho segundos. La clienta que vuelve media hora
    después con el papel borrado no tenía por dónde.
    """
    from sqlalchemy import text as _t

    async with uow as t:
        filas = (await t.sesion.execute(_t("""
            SELECT v.id, v.numero, v.total, v.estado, v.estado_fiscal,
                   v.motivo_anulacion, v.canal, dp.estado AS despacho,
                   to_char(v.cerrada_en AT TIME ZONE coalesce(ti.zona_horaria,
                           'America/Bogota'), 'HH24:MI') AS hora,
                   coalesce((SELECT sum(l.cantidad) FROM retail.venta_lineas l
                              WHERE l.venta_id = v.id), 0) AS unidades,
                   trim(concat_ws(' ', c.nombre, c.apellido)) AS cliente
              FROM retail.ventas v
              JOIN retail.tiendas ti ON ti.id = v.tienda_id
              LEFT JOIN retail.clientes c ON c.id = v.cliente_id
              LEFT JOIN retail.despachos dp ON dp.venta_id = v.id
             WHERE v.sesion_id = :s AND v.cerrada_en IS NOT NULL
             ORDER BY v.cerrada_en DESC
        """), {"s": sesion_id})).mappings().all()

    return [VentaDelTurno(
        venta_id=f["id"], numero=f["numero"], hora=f["hora"] or "",
        total_centavos=int(f["total"]), unidades=int(f["unidades"]),
        estado=f["estado"], estado_fiscal=f["estado_fiscal"],
        cliente_nombre=f["cliente"] or None,
        motivo_anulacion=f["motivo_anulacion"], canal=f["canal"],
        despacho=f["despacho"],
        # La caja tampoco anula lo que ya salió de la bodega.
        anulable=(None if f["despacho"] is None
                  else f["despacho"] not in ("despachado", "entregado")))
        for f in filas]


# ── Devoluciones y cambios (vista 5 del handoff) ────────────────────────────


class LineaDevolvible(BaseModel):
    sku: str
    nombre: str
    talla: Optional[str] = None
    cantidad_vendida: int
    #  Lo que YA se devolvió en visitas anteriores. Va a la pantalla para que
    #  el tope de cada casilla sea el saldo real y no la cantidad vendida —si
    #  no, la cajera marca 2, pulsa, y se lleva un error que podía haberse
    #  evitado antes de tocar nada.
    cantidad_devuelta: int
    cantidad_devolvible: int
    precio_unitario_con_iva_centavos: int


class TicketDevolucion(BaseModel):
    venta_id: str
    numero: str
    fecha: str
    cajera: str
    total_centavos: int
    anulada: bool
    #  `false` cuando la caja no tiene turno abierto. La pantalla usa esto para
    #  desactivar «Efectivo» ANTES de que la cajera lo elija, en vez de
    #  dejarla llegar hasta el final y fallar.
    puede_efectivo: bool
    #  Por qué no, para decírselo a la cajera en el botón apagado.
    sin_efectivo_porque: Optional[str] = None
    lineas: List[LineaDevolvible]


class DevolucionEntrada(BaseModel):
    #  Lo genera el dispositivo, igual que el `venta_id`: hace la petición
    #  idempotente, así que reintentarla en un mostrador con mala señal
    #  produce UNA devolución, no tres.
    devolucion_id: str
    venta_id: str
    #  {sku: cantidad}. Las que vengan en cero se ignoran (casillas sin marcar).
    seleccion: Dict[str, int]
    motivo: str
    reembolso: str
    #  La caja DONDE se devuelve, que puede no ser la que vendió: la clienta
    #  compra en Florida y devuelve en Arrayanes. Sin ella se usa la de la
    #  venta, que es lo único que existía con una sola tienda.
    caja_id: Optional[str] = None


class DevolucionSalida(BaseModel):
    devolucion_id: str
    numero_venta: str
    total_centavos: int
    unidades: int
    reembolso: str
    salio_del_cajon: bool
    sesion_id: Optional[str] = None
    saldo_codigo: Optional[str] = None


class SaldoAFavor(BaseModel):
    codigo: str
    monto_centavos: int
    usado_centavos: int
    disponible_centavos: int
    fecha: str
    #  La factura o el ticket del que salió.
    origen: str
    tienda: str
    cliente_id: Optional[str] = None
    cliente: Optional[str] = None
    documento: Optional[str] = None


@router.get("/saldos", response_model=List[SaldoAFavor])
async def buscar_saldos(
    q: str = Query("", max_length=40),
    cliente_id: Optional[str] = Query(None, max_length=40),
    s=Depends(sesion_lectura),
    _: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """El saldo a favor de una clienta: por el código del comprobante
    (`SF-00012`), por su cédula —la que perdió el papel— o, al cobrar, por la
    clienta que ya está puesta en la venta (`cliente_id`): ahí salen solos,
    sin volver a pedirle nada, y sólo los que todavía tienen plata."""
    from sqlalchemy import text as _t
    import re as _re

    if cliente_id:
        filas = (await s.execute(_t("""
            SELECT s.codigo, s.monto, s.usado, s.creado_en, s.numero_origen,
                   ti.nombre AS tienda, s.cliente_id, c.numero_documento,
                   trim(concat_ws(' ', c.nombre, c.apellido)) AS cliente
              FROM retail.saldos_a_favor s
              JOIN retail.tiendas ti ON ti.id = s.tienda_id
              JOIN retail.clientes c ON c.id = s.cliente_id
             WHERE s.cliente_id = :c AND s.monto > s.usado
               -- «Cliente Mostrador» (222222222) es de TODAS las que no
               -- dieron cédula: ofrecer sus saldos solos sería darle a una
               -- el saldo de otra. Esos sólo se usan con el código del papel.
               AND c.numero_documento !~ '^2+$'
             ORDER BY s.creado_en LIMIT 20
        """), {"c": cliente_id})).mappings().all()
        return [_saldo(f) for f in filas]

    if len((q or "").strip()) < 3:
        return []
    crudo = (q or "").strip().upper()
    digitos = _re.sub(r"\D", "", crudo)
    filas = (await s.execute(_t("""
        SELECT s.codigo, s.monto, s.usado, s.creado_en, s.numero_origen,
               ti.nombre AS tienda, s.cliente_id, c.numero_documento,
               trim(concat_ws(' ', c.nombre, c.apellido)) AS cliente
          FROM retail.saldos_a_favor s
          JOIN retail.tiendas ti ON ti.id = s.tienda_id
          LEFT JOIN retail.clientes c ON c.id = s.cliente_id
         WHERE s.codigo = :c
            OR (CAST(:solo AS boolean) AND s.codigo = 'SF-' || lpad(:d, 5, '0'))
            OR (CAST(:ced AS boolean)
                AND regexp_replace(c.numero_documento, '[^0-9]', '', 'g') = :d)
         ORDER BY s.creado_en DESC LIMIT 20
    """), {"c": crudo, "d": digitos or "x",
           "solo": bool(digitos) and digitos == crudo and len(digitos) <= 5,
           "ced": len(digitos) >= 6 and digitos == crudo})).mappings().all()
    return [_saldo(f) for f in filas]


def _saldo(f) -> "SaldoAFavor":
    return SaldoAFavor(
        codigo=f["codigo"], monto_centavos=int(f["monto"]),
        usado_centavos=int(f["usado"]),
        disponible_centavos=int(f["monto"]) - int(f["usado"]),
        fecha=f["creado_en"].isoformat(), origen=f["numero_origen"],
        tienda=f["tienda"], cliente_id=f["cliente_id"],
        cliente=f["cliente"] or None, documento=f["numero_documento"])


# ── Tarjeta regalo ──────────────────────────────────────────────────────────

class UsoDeTarjeta(BaseModel):
    venta: str
    fecha: str
    tienda: str
    monto_centavos: int


class TarjetaRegalo(BaseModel):
    codigo: str
    #  ¿Se pudo preguntar a Shopify? Si no, `motivo` dice por qué y la caja
    #  NO puede dar la tarjeta por buena sola.
    verificada: bool
    motivo: Optional[str] = None
    #  Las tarjetas de Shopify que terminan igual (sólo deja ver 4 caracteres).
    tarjetas: List[dict] = []
    #  Lo que YA se cobró en las cajas con ese mismo código.
    usos: List[UsoDeTarjeta] = []
    usado_en_cajas_centavos: int = 0


@router.get("/tarjetas-regalo", response_model=TarjetaRegalo)
async def verificar_tarjeta_regalo(
    codigo: str = Query(min_length=4, max_length=40),
    s=Depends(sesion_lectura),
    _: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """El saldo de la tarjeta en Shopify y lo ya cobrado con ella en las cajas.

    Cobrar en la caja no le descuenta a Shopify, así que el saldo de allá no
    basta: una tarjeta de $200.000 usada ayer en Florida sigue diciendo
    $200.000. Por eso van las dos cosas.
    """
    import asyncio
    from sqlalchemy import text as _t
    from backend.modules.retail.infrastructure import tarjetas_regalo

    limpio = tarjetas_regalo.limpiar(codigo)
    try:
        r = await asyncio.wait_for(
            asyncio.to_thread(tarjetas_regalo.consultar, limpio), timeout=8.0)
    except Exception:  # noqa: BLE001
        r = {"verificada": False, "tarjetas": [],
             "motivo": "Shopify no respondió."}
    filas = (await s.execute(_t("""
        SELECT v.numero, v.cerrada_en, ti.nombre AS tienda, p.monto
          FROM retail.venta_pagos p
          JOIN retail.ventas v ON v.id = p.venta_id
          JOIN retail.tiendas ti ON ti.id = v.tienda_id
         WHERE p.medio_pago_id = 'tarjeta_regalo' AND v.estado = 'cerrada'
           AND regexp_replace(upper(coalesce(p.referencia, '')),
                              '[^A-Z0-9]', '', 'g') = :c
         ORDER BY v.cerrada_en DESC LIMIT 20
    """), {"c": limpio})).mappings().all()
    return TarjetaRegalo(
        codigo=limpio, verificada=bool(r["verificada"]), motivo=r.get("motivo"),
        tarjetas=r["tarjetas"],
        usos=[UsoDeTarjeta(
            venta=f["numero"],
            fecha=f["cerrada_en"].isoformat() if f["cerrada_en"] else "",
            tienda=f["tienda"], monto_centavos=int(f["monto"])) for f in filas],
        usado_en_cajas_centavos=sum(int(f["monto"]) for f in filas))


# ── El ajuste de la impresora, por caja ─────────────────────────────────────

class ImpresionDeCaja(BaseModel):
    caja_id: str = Field(max_length=64)
    hojaMm: float = Field(ge=40, le=120)
    anchoMm: float = Field(ge=30, le=120)
    letraPct: float = Field(ge=50, le=300)
    margenMm: float = Field(ge=0, le=20)


@router.get("/caja/impresion")
async def leer_impresion(
    caja_id: str = Query(max_length=64),
    s=Depends(sesion_lectura),
    _: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Cómo imprime ESA caja. `null` si nadie lo ha ajustado."""
    from sqlalchemy import text as _t
    cfg = (await s.execute(_t(
        "SELECT impresion FROM retail.cajas WHERE id = :c"),
        {"c": caja_id})).scalar()
    return {"impresion": cfg or None}


@router.post("/caja/impresion")
async def guardar_impresion(
    entrada: ImpresionDeCaja,
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Guarda el ajuste EN LA CAJA, no en el navegador: quien lo mueve desde
    otro equipo lo deja puesto para la impresora de la tienda."""
    import json as _json
    from sqlalchemy import text as _t
    cfg = {"hojaMm": entrada.hojaMm, "anchoMm": entrada.anchoMm,
           "letraPct": entrada.letraPct, "margenMm": entrada.margenMm}
    async with uow as t:
        tienda = (await t.sesion.execute(_t(
            "SELECT tienda_id FROM retail.cajas WHERE id = :c"),
            {"c": entrada.caja_id})).scalar()
        if tienda is None:
            raise HTTPException(404, {"error": "no_existe",
                                      "mensaje": "Esa caja no existe."})
        await _exigir_tienda(t, usuario, tienda)
        await t.sesion.execute(_t(
            "UPDATE retail.cajas SET impresion = CAST(:j AS jsonb) "
            "WHERE id = :c"), {"j": _json.dumps(cfg), "c": entrada.caja_id})
        await t.commit()
    return {"impresion": cfg}


class VentaEncontrada(BaseModel):
    venta_id: str
    #  El del POS (`ARRPOS-11891`): con él se abre el ticket.
    numero: str
    #  El de la factura (`ARRT-5`), que es el que va grande en el papel.
    factura: Optional[str] = None
    fecha: str
    tienda: str
    total_centavos: int
    cliente: Optional[str] = None
    anulada: bool
    #  Con valor, la venta TODAVÍA NO ESTÁ EN EL POS: es una factura del
    #  sistema anterior encontrada en Siigo. Hay que traerla antes de abrirla.
    siigo_id: Optional[str] = None
    #  Con valor, es un PEDIDO de la tienda en línea hallado en Shopify: su
    #  factura de Siigo se busca al elegirlo.
    pedido_web: Optional[str] = None


@router.get("/devoluciones/buscar", response_model=List[VentaEncontrada])
async def buscar_ventas_para_cambio(
    q: str = Query(min_length=1),
    caja_id: Optional[str] = Query(None),
    s=Depends(sesion_lectura),
    _: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """La venta que la clienta viene a cambiar, por lo que ELLA trae.

    Trae el papel o trae la cédula; el número del POS no lo trae nadie. El
    papel dice grande «No. ARRT-5», que es el de la factura, y la búsqueda de
    antes sólo entendía el interno (`ARRPOS-11891`): la asesora tecleaba lo
    que veía y «no existía».

    Se acepta, en una sola caja de texto:
      · la CÉDULA de la clienta → sus compras, la más reciente primero;
      · el número de la FACTURA, como venga: `ARRT-5`, `arrt5`, sólo `5`, o
        con el código que le pone Siigo por delante (`FV-13-5`);
      · el número del ticket del POS;
      · el PEDIDO de la tienda en línea (`#64429`) o el NOMBRE de la clienta,
        para las compras de la página que no se facturaron a su cédula.

    Devuelve una LISTA: una cédula tiene varias compras, y un «5» suelto
    puede ser la factura 5 de cada caja. Con una sola, la pantalla la abre.
    """
    import re as _re
    from sqlalchemy import text as _t

    crudo = (q or "").strip().upper()
    # «FV-13-5» es como Siigo NOMBRA el documento por dentro; lo que quedó
    # guardado y lo que va impreso es el prefijo de la resolución y el número.
    sin_fv = _re.sub(r"^FV[\s-]*\d+[\s-]*", "", crudo)
    compacto = _re.sub(r"[^A-Z0-9]", "", sin_fv)
    digitos = _re.sub(r"\D", "", sin_fv)
    if not compacto:
        return []
    solo_numero = compacto.isdigit()

    filas = (await s.execute(_t("""
        SELECT v.id, v.numero, v.cerrada_en, v.total, v.estado,
               t.nombre AS tienda, d.numero AS factura,
               nullif(trim(concat_ws(' ', c.nombre, c.apellido)), '') AS cliente,
               -- Lo más probable arriba: la coincidencia exacta del número
               -- antes que «todas las compras de esa cédula».
               CASE WHEN regexp_replace(upper(coalesce(d.numero, '')),
                                        '[^A-Z0-9]', '', 'g') = :k THEN 0
                    WHEN regexp_replace(upper(v.numero),
                                        '[^A-Z0-9]', '', 'g') = :k THEN 0
                    ELSE 1 END AS orden
          FROM retail.ventas v
          JOIN retail.tiendas t ON t.id = v.tienda_id
          LEFT JOIN retail.clientes c ON c.id = v.cliente_id
          LEFT JOIN LATERAL (
                SELECT numero FROM retail.documentos_fiscales
                 WHERE venta_id = v.id AND tipo = 'factura_electronica'
                   AND estado = 'emitido'
                 ORDER BY emitido_en DESC LIMIT 1) d ON true
         WHERE v.estado <> 'borrador'
           AND (
                regexp_replace(upper(coalesce(d.numero, '')), '[^A-Z0-9]', '', 'g') = :k
             OR regexp_replace(upper(v.numero), '[^A-Z0-9]', '', 'g') = :k
             -- Sólo el consecutivo: «5» encuentra ARRT-5, TFL-5 y TFP-5.
             OR (CAST(:solo AS boolean) AND d.numero ~ ('-' || CAST(:dig AS text) || '$'))
             OR (CAST(:solo AS boolean) AND v.numero ~ ('-' || CAST(:dig AS text) || '$'))
             -- La cédula, completa: con menos de cinco dígitos sería medio
             -- padrón.
             OR (CAST(:solo AS boolean) AND length(CAST(:dig AS text)) >= 5
                 AND regexp_replace(c.numero_documento, '[^0-9]', '', 'g') = CAST(:dig AS text))
           )
         ORDER BY orden, v.cerrada_en DESC NULLS LAST
         LIMIT 25
    """), {"k": compacto, "solo": solo_numero, "dig": digitos or "x"}
    )).mappings().all()

    encontradas = [VentaEncontrada(
        venta_id=f["id"], numero=f["numero"], factura=f["factura"],
        fecha=f["cerrada_en"].isoformat() if f["cerrada_en"] else "",
        tienda=f["tienda"], total_centavos=int(f["total"]),
        cliente=f["cliente"], anulada=f["estado"] == "anulada",
    ) for f in filas]

    # LAS DEL SISTEMA ANTERIOR. Las tiendas facturaron con Siigo POS hasta el
    # 2026-10-08; esas ventas no están aquí y sus clientas van a volver a
    # cambiar. Se buscan en Siigo y se ofrecen junto a las del POS.
    tienda_que_pregunta = None
    if caja_id:
        tienda_que_pregunta = (await s.execute(_t(
            "SELECT tienda_id FROM retail.cajas WHERE id = :c"),
            {"c": caja_id})).scalar()
    for f in await _facturas_de_siigo_pos(q, tienda_que_pregunta):
        numero = f"{(f.get('prefix') or '').strip()}-{f.get('number')}"
        if any(v.numero == numero or v.factura == numero for v in encontradas):
            continue                       # ya se trajo antes
        cli = f.get("customer") or {}
        nombre = " ".join(cli.get("name") or []) if isinstance(
            cli.get("name"), list) else (cli.get("name") or "")
        encontradas.append(VentaEncontrada(
            venta_id="", numero=numero, factura=numero,
            fecha=str(f.get("date") or ""),
            tienda=_donde_se_compro(_facturas_tienda().es_de_tienda(f)),
            total_centavos=int(round(float(f.get("total") or 0) * 100)),
            cliente=nombre.strip() or None, anulada=False,
            siigo_id=str(f.get("id"))))

    # LOS PEDIDOS DE LA TIENDA EN LÍNEA, por su número o por el nombre: lo que
    # la clienta sabe cuando la factura no quedó a su cédula.
    for p in await _pedidos_web(q):
        encontradas.append(VentaEncontrada(
            venta_id="", numero=f"Pedido #{p['pedido']}", factura=None,
            fecha=p["fecha"], tienda="Tienda en línea",
            total_centavos=int(round(p["total"] * 100)),
            cliente=" · ".join(x for x in (
                p["cliente"], " + ".join(p["prendas"][:4])) if x) or None,
            anulada=False, pedido_web=p["pedido"]))
    return encontradas


async def _pedidos_web(q: str) -> list:
    """Nunca tumba la búsqueda: Shopify lento o caído es «no hay pedidos»."""
    import asyncio
    from backend.modules.retail.infrastructure import pedidos_web
    if not pedidos_web.parece_pedido(q):
        return []
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(pedidos_web.buscar, q), timeout=8.0)
    except Exception:  # noqa: BLE001
        return []


_TIENDA_DE = {"arrayanes": "Arrayanes", "florida": "Florida"}


def _donde_se_compro(comprobante: dict) -> str:
    """La tienda de la caja, o el canal si no es de ninguna (la página, el
    portal de mayoristas)."""
    return _TIENDA_DE.get(comprobante["tienda_id"]) or comprobante.get("canal", "")


def _facturas_tienda():
    from backend.modules.retail.infrastructure.siigo import facturas_tienda
    return facturas_tienda


async def _facturas_de_siigo_pos(q: str, tienda_id: Optional[str] = None) -> list:
    """Nunca tumba la búsqueda: Siigo lento, caído o sin configurar equivale a
    «no hay de las viejas», y las del POS salen igual."""
    import asyncio
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_facturas_tienda().buscar, q, tienda_id=tienda_id),
            timeout=12.0)
    except Exception:  # noqa: BLE001
        return []


class ImportarFacturaEntrada(BaseModel):
    siigo_id: Optional[str] = Field(default=None, max_length=64)
    #  En vez del id: el pedido de la tienda en línea y su fecha. La factura
    #  se busca en Siigo por «Orden Nº».
    pedido_web: Optional[str] = Field(default=None, max_length=12)
    fecha: Optional[str] = Field(default=None, max_length=10)
    #  La caja que atiende. Una factura de la tienda en línea no es de
    #  ninguna caja: queda en esta.
    caja_id: Optional[str] = Field(default=None, max_length=64)


@router.post("/devoluciones/traer-de-siigo", response_model=VentaEncontrada)
async def traer_factura_de_siigo(
    entrada: ImportarFacturaEntrada,
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Trae al POS una factura de Siigo POS para poder hacerle el cambio.

    No es una venta nueva: no mueve inventario ni entra a ningún arqueo. Ver
    `importar_factura_siigo.py`.
    """
    import asyncio
    from datetime import datetime, timezone
    from backend.modules.retail.application.comandos.importar_clientes import (
        ImportarClientes,
    )
    from backend.modules.retail.application.comandos.importar_factura_siigo import (
        ImportarFacturaSiigo,
    )
    from backend.modules.retail.infrastructure.siigo import clientes_siigo
    from sqlalchemy import text as _t

    ft = _facturas_tienda()
    siigo_id = (entrada.siigo_id or "").strip()
    if not siigo_id and entrada.pedido_web:
        import re as _re
        from backend.modules.retail.infrastructure import pedidos_web
        if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", entrada.fecha or ""):
            raise HTTPException(400, {"error": "regla_de_negocio",
                                      "mensaje": "Falta la fecha del pedido."})
        try:
            hallada = await asyncio.wait_for(asyncio.to_thread(
                pedidos_web.factura_de, entrada.pedido_web, entrada.fecha),
                timeout=30.0)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, {
                "error": "siigo_no_respondio",
                "mensaje": "Siigo no respondió al buscar la factura del "
                           f"pedido. Intenta de nuevo. ({str(e)[:80]})"})
        if hallada is None:
            raise HTTPException(404, {
                "error": "no_existe",
                "mensaje": f"El pedido #{entrada.pedido_web} todavía no tiene "
                           "factura en Siigo, o se facturó más de una semana "
                           "después. Búscala por el número de la factura."})
        siigo_id = str(hallada.get("id") or "")
    if len(siigo_id) < 8:
        raise HTTPException(400, {"error": "regla_de_negocio",
                                  "mensaje": "Falta la factura que se va a traer."})
    try:
        factura = await asyncio.wait_for(
            asyncio.to_thread(ft.leer, siigo_id), timeout=15.0)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, {
            "error": "siigo_no_respondio",
            "mensaje": "Siigo no respondió al traer la factura. Intenta de "
                       f"nuevo en un momento. ({str(e)[:80]})"})
    comprobante = ft.es_de_tienda(factura)
    if comprobante is None:
        raise HTTPException(400, {
            "error": "no_es_de_tienda",
            "mensaje": "Esa factura no es de una tienda ni de la tienda en "
                       "línea: su cambio se tramita por Postventa."})

    # La clienta, para que el caso de Postventa lleve sus datos.
    documento = str((factura.get("customer") or {}).get("identification") or "")
    clienta = None
    if documento and documento != "222222222222":
        try:
            clienta = await asyncio.wait_for(asyncio.to_thread(
                clientes_siigo.buscar_por_documento, documento), timeout=6.0)
        except Exception:  # noqa: BLE001 — sin clienta la factura entra igual
            clienta = None

    async with uow as t:
        tienda_que_atiende = None
        if entrada.caja_id:
            tienda_que_atiende = (await t.sesion.execute(_t(
                "SELECT tienda_id FROM retail.cajas WHERE id = :c"),
                {"c": entrada.caja_id})).scalar()
        tienda_id = comprobante["tienda_id"] or tienda_que_atiende
        caja_id = comprobante["caja_id"] or (
            entrada.caja_id if tienda_que_atiende else None)
        cliente_id = None
        if clienta:
            await ImportarClientes(t.sesion).ejecutar(
                [clienta], usuario_id="cambio_en_caja", dry_run=False,
                nuevo_id=_nuevo_ulid)
            cliente_id = (await t.sesion.execute(_t("""
                SELECT id FROM retail.clientes WHERE numero_documento = :d
                 ORDER BY creado_en LIMIT 1"""), {"d": documento})).scalar()
        try:
            r = await ImportarFacturaSiigo(t.sesion).ejecutar(
                factura, comprobante=comprobante, nuevo_id=_nuevo_ulid,
                cliente_id=cliente_id, caja_que_atiende=caja_id,
                tienda_que_atiende=tienda_id)
        except ReglaDeNegocio as e:
            raise HTTPException(400, {"error": "regla_de_negocio",
                                      "mensaje": str(e)})
        if not r.ya_estaba:
            await t.auditoria.registrar(
                evento="venta.traida_de_siigo",
                ocurrido_en=datetime.now(timezone.utc),
                tienda_id=tienda_id, caja_id=caja_id,
                usuario_id=usuario.id, agregado_tipo="venta",
                agregado_id=r.venta_id,
                payload={"factura": r.numero, "siigo_id": siigo_id,
                         "total": float(factura.get("total") or 0)})
        await t.commit()

    return VentaEncontrada(
        venta_id=r.venta_id, numero=r.numero, factura=r.numero,
        fecha=str(factura.get("date") or ""),
        tienda=_donde_se_compro(comprobante),
        total_centavos=int(round(float(factura.get("total") or 0) * 100)),
        cliente=None, anulada=False)


@router.get("/devoluciones/ticket/{numero}", response_model=TicketDevolucion)
async def buscar_ticket(
    numero: str,
    caja_id: Optional[str] = Query(None),
    s=Depends(sesion_lectura),
    _: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Busca la venta por el número impreso en la tirilla.

    POR NÚMERO Y NO POR ID: lo que la clienta trae en la mano es el papel, y
    ahí está `FL-1537`. Pedirle el ULID de 26 caracteres a alguien que tiene
    una fila esperando no es una opción.
    """
    from sqlalchemy import text as _t

    limpio = (numero or "").strip().upper()
    if not limpio:
        raise HTTPException(400, {"error": "regla_de_negocio",
                                  "mensaje": "Escribe el número del ticket."})

    cab = (await s.execute(_t("""
        SELECT v.id, v.numero, v.total, v.estado, v.cajera_id, v.caja_id,
               v.cerrada_en, v.prefijo, v.origen,
               -- El turno de la caja DONDE se devuelve: de ese cajón sale la
               -- plata, no del de la caja que vendió.
               EXISTS (SELECT 1 FROM retail.sesiones_caja sc
                        WHERE sc.caja_id = coalesce(:c, v.caja_id)
                          AND sc.estado = 'abierta')
                 AS hay_turno
          FROM retail.ventas v
         WHERE upper(v.numero) = :n AND v.estado <> 'borrador'
         ORDER BY v.cerrada_en DESC NULLS LAST
         LIMIT 1
    """), {"n": limpio, "c": caja_id})).mappings().first()

    if cab is None:
        raise HTTPException(404, {"error": "no_existe",
                                  "mensaje": f"No encontramos el ticket {limpio}."})

    filas = (await s.execute(_t("""
        SELECT vl.sku, vl.descripcion, vl.cantidad,
               CASE WHEN vl.cantidad > 0
                    THEN (vl.total_linea / vl.cantidad)::bigint
                    ELSE 0 END AS unitario,
               coalesce((
                   SELECT sum(dl.cantidad)
                     FROM retail.devolucion_lineas dl
                     JOIN retail.devoluciones d ON d.id = dl.devolucion_id
                    WHERE d.venta_id = vl.venta_id AND dl.sku = vl.sku
               ), 0) AS devuelta
          FROM retail.venta_lineas vl
         WHERE vl.venta_id = :v
         ORDER BY vl.orden
    """), {"v": cab["id"]})).mappings().all()

    def _talla(sku: str) -> Optional[str]:
        """La talla NO es una columna: vive dentro del SKU (`92611-1T10`).

        Se lee con el mismo value object que usa la venta, así que un formato
        raro no revienta la pantalla — devuelve `None` y la línea se muestra
        con su descripción, que ya la lleva.
        """
        try:
            return Sku.parsear(sku).talla or None
        except Exception:
            return None

    return TicketDevolucion(
        venta_id=cab["id"], numero=cab["numero"],
        fecha=cab["cerrada_en"].isoformat() if cab["cerrada_en"] else "",
        cajera=cab["cajera_id"] or "", total_centavos=int(cab["total"]),
        anulada=cab["estado"] == "anulada",
        puede_efectivo=bool(cab["hay_turno"]) and not _canal_sin_efectivo(cab),
        sin_efectivo_porque=(
            f"Compra de {_canal_sin_efectivo(cab).lower()}: se cambia por otra "
            "prenda o queda con crédito" if _canal_sin_efectivo(cab)
            else None if cab["hay_turno"]
            else "Necesita un turno abierto en esta caja"),
        lineas=[
            LineaDevolvible(
                sku=f["sku"], nombre=f["descripcion"], talla=_talla(f["sku"]),
                cantidad_vendida=int(f["cantidad"]),
                cantidad_devuelta=int(f["devuelta"]),
                cantidad_devolvible=max(0, int(f["cantidad"]) - int(f["devuelta"])),
                precio_unitario_con_iva_centavos=int(f["unitario"]),
            )
            for f in filas
        ],
    )


def _canal_sin_efectivo(venta) -> Optional[str]:
    """La compra de maledenim.com o del portal de mayoristas traída a la caja
    para cambiarla. Se pagó por otro canal: del cajón de la tienda no sale
    efectivo por ella."""
    if venta["origen"] != "siigo_pos":
        return None
    return _facturas_tienda().canal_sin_efectivo(venta["prefijo"])


#  Lo que la caja espera a Siigo antes de decir «intenta de nuevo».
SEGUNDOS_REVISION_SIIGO = 20.0


async def _acreditado_en_siigo(uow, venta_id: str):
    """Lo que Siigo ya acreditó de esta venta, con TODAS sus notas crédito.

    `({SKU: unidades}, [números de las notas que NO hizo el POS])`. Se cuentan
    todas —también las de Postventa, que no llevan la marca «POS» aunque nacen
    de una devolución del POS—, y el comando bloquea el MAYOR entre esto y lo
    que el POS ya devolvió: así nada se cuenta dos veces.

    SI SIIGO NO CONTESTA, LA DEVOLUCIÓN NO PASA. Es donde se entrega el saldo,
    y un saldo entregado sin verificar es justo lo que salió mal en ARRT-576
    («lo no verificado no autoriza»). La cajera ve «intenta de nuevo en un
    minuto»; un cambio puede esperar un minuto, un doble crédito no se recupera.
    """
    import asyncio
    import logging
    import time
    from sqlalchemy import text as _t
    from backend.modules.retail.infrastructure.siigo import acreditado_en_siigo as a
    log = logging.getLogger("retail.devoluciones")

    async with uow as t:
        f = (await t.sesion.execute(_t("""
            SELECT documento_externo_id,
                   coalesce(respuesta_cruda->>'date',
                            to_char(creado_en, 'YYYY-MM-DD')) AS fecha
              FROM retail.documentos_fiscales
             WHERE venta_id = :v AND tipo = 'factura_electronica'
               AND estado = 'emitido' AND documento_externo_id IS NOT NULL
             ORDER BY creado_en DESC LIMIT 1
        """), {"v": venta_id})).mappings().first()
    if not f:
        return {}, []
    factura_id = str(f["documento_externo_id"])
    hasta = time.monotonic() + SEGUNDOS_REVISION_SIIGO - 2
    try:
        notas = await asyncio.wait_for(asyncio.to_thread(
            a.notas_de_factura, factura_id, desde=str(f["fecha"])[:10],
            hasta=hasta), timeout=SEGUNDOS_REVISION_SIIGO)
    except Exception as e:  # noqa: BLE001
        log.warning("[retail-devolucion] no se pudo revisar en Siigo las notas "
                    "crédito de la venta %s: %s", venta_id, str(e)[:120])
        raise HTTPException(503, {
            "error": "siigo_no_respondio",
            "mensaje": "No se pudo confirmar en Siigo que esta prenda no se haya "
                       "devuelto ya. Intenta de nuevo en un minuto."})
    return (a.acreditado_por_codigo(notas, factura_id=factura_id),
            a.nombres(notas, factura_id=factura_id, solo_ajenas=True))


@router.post("/devoluciones", response_model=DevolucionSalida)
async def registrar_devolucion(
    entrada: DevolucionEntrada,
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Registra la devolución y encola el caso que emitirá la nota crédito.

    La nota crédito NO sale de aquí: la emite Postventa, que lleva meses en
    producción haciéndolo contra Siigo. Ver la cabecera del comando.
    """
    from datetime import datetime, timezone
    from backend.modules.retail.application.comandos.registrar_devolucion import (
        RegistrarDevolucion,
    )

    en_siigo, notas_fuera = await _acreditado_en_siigo(uow, entrada.venta_id)
    try:
        r = await RegistrarDevolucion(uow).ejecutar(
            devolucion_id=entrada.devolucion_id, venta_id=entrada.venta_id,
            seleccion=entrada.seleccion, motivo=entrada.motivo,
            reembolso=entrada.reembolso, usuario_id=usuario.id,
            ahora=datetime.now(timezone.utc), caja_id=entrada.caja_id,
            acreditado_en_siigo=en_siigo, notas_fuera=notas_fuera)
    except RequiereAutorizacion as e:
        raise HTTPException(403, {"error": "sin_permiso", "mensaje": str(e)})
    except ReglaDeNegocio as e:
        # 400 y no 500: son las guardas del agregado hablando —«de esa
        # referencia ya se devolvió todo», «hace falta turno abierto»—, y la
        # cajera puede resolverlas sin llamar a nadie.
        raise HTTPException(400, {"error": "regla_de_negocio",
                                  "mensaje": str(e)})
    except IntegrityError:
        # Mismo `devolucion_id` dos veces: el reintento de una pantalla con
        # mala señal. La primera ya quedó, así que esto no es un error.
        raise HTTPException(409, {"error": "ya_registrada",
                                  "mensaje": "Esa devolución ya estaba registrada."})

    return DevolucionSalida(
        devolucion_id=r.devolucion_id, numero_venta=r.numero_venta,
        total_centavos=r.total_centavos, unidades=r.unidades,
        reembolso=r.reembolso, salio_del_cajon=r.salio_del_cajon,
        sesion_id=r.sesion_id, saldo_codigo=r.saldo_codigo,
    )


class AnularEntrada(BaseModel):
    motivo: str = Field(min_length=5, max_length=200)


class AnulacionSalida(BaseModel):
    venta_id: str
    numero: str
    total_revertido_centavos: int
    unidades_devueltas: int
    # Si la factura ya salió, anular aquí no basta ante la DIAN: se encola
    # su nota crédito (`emisor_nota_credito`). Se dice en la respuesta para
    # que la pantalla lo muestre.
    exige_nota_credito: bool


@router.post("/ventas/{venta_id}/anular", response_model=AnulacionSalida)
async def anular_venta(
    venta_id: str,
    entrada: AnularEntrada,
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Deshace una venta cerrada del turno EN CURSO.

    Cuatro cosas a la vez y en una sola transacción: la venta se marca, la
    prenda vuelve al stock, la plata sale del arqueo y queda constancia. Si
    alguna se cayera sola el resultado sería peor que no anular.
    """
    from datetime import datetime, timezone
    from backend.modules.retail.application.comandos.anular_venta import AnularVenta

    try:
        # PRIMERO se comprueba que la anulación se puede hacer; sólo entonces,
        # si es con envío, se le pide a Melonn que no la despache. Al revés
        # quedaba el pedido cancelado y la venta cobrada.
        await AnularVenta(uow).comprobar(venta_id=venta_id, usuario_id=usuario.id)
        await _que_melonn_no_lo_despache(uow, venta_id, entrada.motivo)
        r = await AnularVenta(uow).ejecutar(
            venta_id=venta_id, motivo=entrada.motivo, usuario_id=usuario.id,
            ahora=datetime.now(timezone.utc))
    except RequiereAutorizacion as e:
        raise HTTPException(403, {"error": "sin_permiso_anular",
                                  "mensaje": str(e),
                                  "accion_sugerida": "entrar_con_otro_usuario"})
    except ReglaDeNegocio as e:
        raise HTTPException(400, {"error": "regla_de_negocio",
                                  "mensaje": str(e)})

    return AnulacionSalida(
        venta_id=r.venta_id, numero=r.numero,
        total_revertido_centavos=r.total_revertido_centavos,
        unidades_devueltas=r.unidades_devueltas,
        exige_nota_credito=r.exige_nota_credito,
    )


# ── Pedidos con envío a domicilio: la oficina ───────────────────────────────

async def _que_melonn_no_lo_despache(uow, venta_id: str, motivo: str) -> None:
    """ANTES de anular una venta con envío: pedirle a Melonn que no la
    despache. Si Melonn dice que ya salió, o no contesta, la venta NO se anula
    — devolver la plata y que además llegue el paquete es el peor resultado.

    Una venta de mostrador pasa de largo: no tiene despacho.
    """
    from sqlalchemy import text as _t
    from backend.modules.retail.infrastructure.melonn import despacho as _d

    async with uow as t:
        fila = (await t.sesion.execute(_t("""
            SELECT d.estado, v.numero
              FROM retail.despachos d JOIN retail.ventas v ON v.id = d.venta_id
             WHERE d.venta_id = :v
        """), {"v": venta_id})).mappings().first()
    if fila is None or fila["estado"] not in ("pendiente", "en_melonn", "no_creado"):
        return                      # el comando dice el resto (ya salió, etc.)
    try:
        await _d.cancelar_en_melonn(_d.io_por_defecto(), fila["numero"],
                                    f"Cancelada en el POS: {motivo}")
    except _d.YaSalio as e:
        raise HTTPException(409, {
            "error": "ya_salio",
            "mensaje": f"{e}. Ya no se puede cancelar: cuando la clienta lo "
                       "reciba se hace el cambio o la devolución."})
    except _d.RechazoDeMelonn as e:
        raise HTTPException(409, {
            "error": "melonn_no_deja_cancelar",
            "mensaje": f"Melonn no dejó cancelar el pedido: {str(e)[:200]}"})
    except Exception as e:  # noqa: BLE001 — sin cuota, caído, lento
        raise HTTPException(503, {
            "error": "melonn_no_responde",
            "mensaje": "No se pudo confirmar con Melonn que el pedido no va a "
                       "salir, así que no se canceló. Intenta de nuevo en unos "
                       f"minutos. ({type(e).__name__})"})


class CancelarDespachoEntrada(BaseModel):
    motivo: str = Field(min_length=5, max_length=200)
    #  Cómo se le devolvió (o se le va a devolver) la plata a la clienta, o
    #  por qué prenda se le cambió. Queda escrito: no pasa por la caja.
    resolucion: str = Field(min_length=5, max_length=500)


@router.post("/despachos/{venta_id}/cancelar", response_model=AnulacionSalida)
async def cancelar_pedido_con_envio(
    venta_id: str,
    entrada: CancelarDespachoEntrada,
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Cancela un pedido con envío desde la oficina, aunque su turno ya esté
    cerrado: Melonn no lo despacha, la venta se anula, la factura recibe su
    nota crédito contra la bodega de la tienda en línea y el arqueo de la caja
    no se toca. Sólo administradores."""
    from datetime import datetime, timezone
    from backend.modules.retail.application.comandos.anular_venta import AnularVenta

    if usuario.rol != "admin":
        raise HTTPException(403, {
            "error": "solo_administrador",
            "mensaje": "Cancelar un pedido con envío es cosa de la oficina."})
    try:
        await AnularVenta(uow).comprobar(venta_id=venta_id, usuario_id=usuario.id,
                                         desde_oficina=True)
        await _que_melonn_no_lo_despache(uow, venta_id, entrada.motivo)
        r = await AnularVenta(uow).ejecutar(
            venta_id=venta_id, motivo=entrada.motivo, usuario_id=usuario.id,
            ahora=datetime.now(timezone.utc), desde_oficina=True,
            resolucion=entrada.resolucion)
    except ReglaDeNegocio as e:
        raise HTTPException(400, {"error": "regla_de_negocio", "mensaje": str(e)})
    return AnulacionSalida(
        venta_id=r.venta_id, numero=r.numero,
        total_revertido_centavos=r.total_revertido_centavos,
        unidades_devueltas=r.unidades_devueltas,
        exige_nota_credito=r.exige_nota_credito)


class DespachoSalida(BaseModel):
    venta_id: str
    numero: str
    tienda_id: str
    vendida_en: str
    total_centavos: int
    estado: str
    #  Hay algo que alguien tiene que mirar: Melonn no lo recibió, lo canceló,
    #  no pudo entregar…
    requiere_atencion: bool
    destinatario: str
    telefono: str
    direccion: str
    complemento: str
    ciudad: str
    departamento: str
    prendas: List[str]
    melonn_numero: Optional[str] = None
    melonn_estado: Optional[str] = None
    seguimiento_url: Optional[str] = None
    ultimo_error: Optional[str] = None
    resolucion: Optional[str] = None
    estado_fiscal: str
    factura: Optional[str] = None


@router.get("/despachos", response_model=List[DespachoSalida])
async def despachos_de_las_tiendas(
    abiertos: bool = Query(False),
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Los pedidos con envío, para la oficina: primero los que necesitan que
    alguien haga algo. Trae a quién y a dónde va —hace falta para resolver—,
    así que es sólo para administradores."""
    from sqlalchemy import text as _t
    from backend.modules.retail.envio import (
        MINUTOS_PENDIENTE_SIN_SALIR, SQL_DESPACHO_REQUIERE_ATENCION,
    )

    if usuario.rol != "admin":
        raise HTTPException(403, {
            "error": "solo_administrador",
            "mensaje": "Los pedidos con envío los ve la oficina."})
    async with uow as t:
        filas = (await t.sesion.execute(_t(f"""
            SELECT d.venta_id, v.numero, v.tienda_id, v.total, v.estado_fiscal,
                   to_char(v.cerrada_en AT TIME ZONE coalesce(ti.zona_horaria, 'America/Bogota'),
                           'YYYY-MM-DD HH24:MI') AS vendida_en,
                   d.estado, d.destinatario, d.telefono, d.direccion,
                   d.complemento, d.ciudad, d.departamento, d.melonn_numero,
                   d.melonn_estado, d.seguimiento_url, d.resolucion,
                   -- LA RED DE SEGURIDAD. Pase lo que pase con el trabajo de
                   -- la cola, una venta cobrada cuyo pedido no ha salido se
                   -- muestra como problema: o lo dice el despacho, o el
                   -- trabajo se rindió, o lleva demasiado rato pendiente.
                   {SQL_DESPACHO_REQUIERE_ATENCION} AS atencion,
                   coalesce(
                       d.ultimo_error,
                       (SELECT 'El pedido a Melonn se rindió tras varios intentos: '
                               || left(coalesce(o.ultimo_error, ''), 200)
                          FROM retail.outbox o
                         WHERE o.agregado_id = d.venta_id AND o.estado = 'fallido'
                           AND o.tipo IN ('crear_despacho_melonn',
                                          'cancelar_despacho_melonn')
                         ORDER BY o.id DESC LIMIT 1),
                       CASE WHEN d.estado = 'pendiente'
                                 AND d.creado_en < now() - interval
                                     '{MINUTOS_PENDIENTE_SIN_SALIR} minutes'
                            THEN 'Lleva más de {MINUTOS_PENDIENTE_SIN_SALIR} '
                                 'minutos sin pedirse a Melonn'
                       END) AS ultimo_error,
                   (SELECT f.numero FROM retail.documentos_fiscales f
                     WHERE f.venta_id = v.id AND f.tipo = 'factura_electronica'
                       AND f.estado = 'emitido' LIMIT 1) AS factura,
                   ARRAY(SELECT l.sku || ' ×' || sum(l.cantidad)
                           FROM retail.venta_lineas l WHERE l.venta_id = v.id
                          GROUP BY l.sku ORDER BY l.sku) AS prendas
              FROM retail.despachos d
              JOIN retail.ventas v ON v.id = d.venta_id
              JOIN retail.tiendas ti ON ti.id = v.tienda_id
             ORDER BY v.cerrada_en DESC
             LIMIT 500
        """))).mappings().all()
    orden = {"pendiente": 0, "en_melonn": 1, "despachado": 2}
    filas = [dict(f) for f in filas]
    if abiertos:
        filas = [f for f in filas if f["atencion"] or f["estado"] in orden]
    # Estable: dentro de cada grupo queda lo más reciente primero.
    filas.sort(key=lambda f: (not f["atencion"], orden.get(f["estado"], 3)))
    return [DespachoSalida(
        venta_id=f["venta_id"], numero=f["numero"], tienda_id=f["tienda_id"],
        vendida_en=f["vendida_en"], total_centavos=int(f["total"]),
        estado=f["estado"], requiere_atencion=bool(f["atencion"]),
        destinatario=f["destinatario"], telefono=f["telefono"],
        direccion=f["direccion"], complemento=f["complemento"],
        ciudad=f["ciudad"], departamento=f["departamento"],
        prendas=list(f["prendas"] or []), melonn_numero=f["melonn_numero"],
        melonn_estado=f["melonn_estado"], seguimiento_url=f["seguimiento_url"],
        ultimo_error=f["ultimo_error"], resolucion=f["resolucion"],
        estado_fiscal=f["estado_fiscal"], factura=f["factura"]) for f in filas]


@router.post("/despachos/{venta_id}/reintentar")
async def reintentar_pedido_a_melonn(
    venta_id: str,
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Vuelve a poner en la cola el pedido a Melonn de una venta con envío que
    no salió —Melonn lo rechazó (ya hay existencia), o el trabajo se rindió—.

    No hay riesgo de pedir dos: el manejador siempre pregunta antes de crear y
    respeta el plazo tras un envío sin respuesta. Sólo administradores.
    """
    from datetime import datetime, timezone
    from sqlalchemy import text as _t

    if usuario.rol != "admin":
        raise HTTPException(403, {
            "error": "solo_administrador",
            "mensaje": "Reintentar un pedido con envío es cosa de la oficina."})
    async with uow as t:
        fila = (await t.sesion.execute(_t("""
            SELECT d.estado, v.estado AS venta, v.numero
              FROM retail.despachos d JOIN retail.ventas v ON v.id = d.venta_id
             WHERE d.venta_id = :v FOR UPDATE OF d
        """), {"v": venta_id})).mappings().first()
        if fila is None:
            raise HTTPException(404, {"error": "sin_despacho",
                                      "mensaje": "Esa venta no es con envío."})
        if fila["venta"] != "cerrada" or fila["estado"] not in ("pendiente", "no_creado"):
            raise HTTPException(400, {
                "error": "regla_de_negocio",
                "mensaje": f"El pedido está «{fila['estado']}»: no hay nada que "
                           "reintentar."})
        # `melonn_estado` y `actualizado_en` NO se tocan: si hubo un envío sin
        # respuesta hace poco, su plazo de espera sigue valiendo.
        await t.sesion.execute(_t("""
            UPDATE retail.despachos SET estado = 'pendiente', ultimo_error = NULL
             WHERE venta_id = :v
        """), {"v": venta_id})
        revivido = (await t.sesion.execute(_t("""
            UPDATE retail.outbox
               SET estado = 'pendiente', intentos = 0, proximo_intento_en = now(),
                   ultimo_error = 'reintentado desde la oficina'
             WHERE id = (SELECT id FROM retail.outbox
                          WHERE tipo = 'crear_despacho_melonn' AND agregado_id = :v
                            AND estado IN ('fallido', 'procesado', 'pendiente')
                          ORDER BY id DESC LIMIT 1)
        """), {"v": venta_id})).rowcount
        if not revivido:
            await t.outbox.encolar(
                tipo="crear_despacho_melonn", agregado_tipo="venta",
                agregado_id=venta_id, payload={"venta_id": venta_id})
        await t.auditoria.registrar(
            evento="despacho.reintentado", ocurrido_en=datetime.now(timezone.utc),
            usuario_id=usuario.id, agregado_tipo="venta", agregado_id=venta_id,
            payload={"numero": fila["numero"], "estaba": fila["estado"]})
        await t.commit()
    return {"ok": True, "numero": fila["numero"]}


# ── Auditoría ───────────────────────────────────────────────────────────────

class EventoAuditoria(BaseModel):
    # `bigserial`, no ULID: la auditoría es append-only y su orden ES el de
    # inserción. Un id secuencial hace que un hueco se vea a simple vista.
    id: int
    cuando: str
    evento: str
    severidad: str
    quien: str
    caja: Optional[str] = None
    resumen: str
    payload: dict


class PaginaAuditoria(BaseModel):
    eventos: List[EventoAuditoria]
    total: int
    # El veredicto de la cadena. Va JUNTO a los eventos y no en otra pantalla:
    # una lista de eventos sin decir si la cadena está íntegra invita a
    # creérselos, y son justo los que alguien querría alterar.
    integra: bool
    motivo_ruptura: Optional[str] = None
    evento_roto: Optional[str] = None
    eventos_verificados: int = 0
    #  CUÁNDO SE COMPROBÓ POR ÚLTIMA VEZ DE OFICIO. `integra` de arriba lo
    #  calcula esta misma petición, así que siempre dice «sí» mientras nadie
    #  mire — y ese es justo el problema que tenía la cadena: se verificaba
    #  sólo si alguien abría esta pantalla. Esto es el veredicto del job, que
    #  corre cada seis horas mire quien mire. Si `corrio_en` se queda atrás,
    #  el verificador está caído.
    verificacion_programada: Optional[dict] = None


@router.get("/auditoria", response_model=PaginaAuditoria)
async def leer_auditoria(
    tienda_id: str = Query(),
    severidad: str = Query("", pattern="^(info|aviso|critico)?$"),
    desde: Optional[str] = Query(None, description="ISO; por omisión, hoy"),
    limite: int = Query(100, ge=1, le=500),
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Lo que pasó en esta tienda, y si la cadena aguanta.

    La cadena de hash existe desde el primer día y NADIE PODÍA LEERLA: el
    verificador sólo lo llamaba una prueba. Un control que no se puede
    consultar no es un control, es un archivo.
    """
    from sqlalchemy import text as _t

    async with uow as t:
        puede = bool((await t.sesion.execute(_t("""
            SELECT coalesce(puede_ver_auditoria, false) FROM retail.permisos_pos
             WHERE usuario_id = :u AND activo
        """), {"u": usuario.id})).scalar())
        if not puede:
            raise HTTPException(403, {
                "error": "sin_permiso_auditoria",
                "mensaje": "Ver la auditoría necesita permiso: dice quién "
                           "descontó, quién anuló y quién sacó plata.",
                "accion_sugerida": "entrar_con_otro_usuario"})

        condiciones = ["a.tienda_id = :t"]
        params: dict = {"t": tienda_id, "n": limite}
        if severidad:
            condiciones.append("a.severidad = :sev")
            params["sev"] = severidad
        if desde:
            condiciones.append("a.ocurrido_en >= :desde")
            params["desde"] = desde

        filas = (await t.sesion.execute(_t(f"""
            SELECT a.id, a.evento, a.severidad, a.payload, a.ocurrido_en,
                   coalesce(p.nombre, a.usuario_id, 'sistema') AS quien,
                   coalesce(c.nombre, a.caja_id)               AS caja,
                   to_char(a.ocurrido_en AT TIME ZONE
                           coalesce(ti.zona_horaria, 'America/Bogota'),
                           'DD/MM HH24:MI') AS cuando
              FROM retail.auditoria a
              LEFT JOIN retail.tiendas ti ON ti.id = a.tienda_id
              LEFT JOIN retail.permisos_pos p ON p.usuario_id = a.usuario_id
              LEFT JOIN retail.cajas c ON c.id = a.caja_id
             WHERE {' AND '.join(condiciones)}
             ORDER BY a.ocurrido_en DESC, a.id DESC
             LIMIT :n
        """), params)).mappings().all()

        total = (await t.sesion.execute(_t(f"""
            SELECT count(*) FROM retail.auditoria a
             WHERE {' AND '.join(condiciones)}
        """), {k: v for k, v in params.items() if k != "n"})).scalar() or 0

        veredicto = await t.auditoria.verificar_cadena(tienda_id=tienda_id)

    from backend.modules.retail.infrastructure import verificador_auditoria

    return PaginaAuditoria(
        verificacion_programada=(
            verificador_auditoria.ultimo
            if verificador_auditoria.ultimo.get("corrio_en") else None),
        eventos=[EventoAuditoria(
            id=f["id"], cuando=f["cuando"], evento=f["evento"],
            severidad=f["severidad"], quien=f["quien"], caja=f["caja"],
            resumen=_resumir(f["evento"], f["payload"] or {}),
            payload=f["payload"] or {}) for f in filas],
        total=int(total),
        integra=bool(veredicto["integra"]),
        motivo_ruptura=veredicto.get("motivo"),
        evento_roto=veredicto.get("evento"),
        eventos_verificados=int(veredicto.get("eventos", 0)),
    )


# Los nombres cortos con los que viaja un permiso en la auditoría. El mapa
# existe porque los eventos ya escritos guardaron la fila cruda —nombres de
# columna y booleanos convertidos a 'True'— y la cadena de hash impide
# reescribirlos: se normalizan al LEER para que los renglones viejos también se
# entiendan.
_ALIAS_PERMISOS = {
    "puede_anular_venta": "anular",
    "puede_cerrar_con_descuadre": "descuadre",
    "puede_ver_esperado": "esperado",
    "puede_mover_caja": "caja",
    "puede_ver_auditoria": "auditoria",
    "tope_descuento_pct": "tope",
}


def _foto_permisos(fila) -> dict:
    foto = {}
    for k, v in dict(fila).items():
        clave = _ALIAS_PERMISOS.get(k, k)
        # `tiendas` SÍ entra: desde que la tienda decide desde qué inventario
        # vende esa persona —y qué caja ve al entrar—, cambiarla es conceder un
        # permiso, no editar una etiqueta.
        if clave in ("usuario_id", "nombre", "rol",
                     "intentos_fallidos", "creado_en", "actualizado_en"):
            continue
        if clave == "tiendas":
            foto[clave] = sorted(v or [])
            continue
        if v in ("True", "False"):          # eventos viejos, ya encadenados
            v = v == "True"
        # El tope llega como Decimal desde la fila y como str desde el cuerpo.
        # Se guarda str en los dos casos —Decimal no es serializable a JSON, y
        # el payload de la auditoría se firma tal cual se escribe.
        elif not isinstance(v, (bool, str)) and v is not None:
            v = str(v)
        foto[clave] = v
    return foto


def _resumir(evento: str, p: dict) -> str:
    """Una línea en español por evento.

    Se arma en el servidor y no en la pantalla porque el payload cambia con
    cada tipo: dejarlo al frontend obliga a un `switch` que se desincroniza
    del backend en cuanto alguien agrega un evento nuevo.
    """
    def pesos(c) -> str:
        try:
            c = int(c)
        except (TypeError, ValueError):
            return "—"
        return f"${c // 100:,}".replace(",", ".")

    if evento == "venta.cerrada":
        return f"{p.get('numero','')} · {pesos(p.get('total'))} · {p.get('unidades','?')} u"
    if evento == "venta.anulada":
        aviso = " · lleva nota crédito" if p.get("exige_nota_credito") else ""
        return f"{p.get('numero','')} · {pesos(p.get('total'))} · {p.get('motivo','')}{aviso}"
    if evento == "descuento.aplicado":
        return f"{p.get('numero','')} · −{pesos(p.get('monto'))} · {p.get('motivo','')}"
    if evento == "linea.obsequiada":
        return f"{p.get('numero','')} · obsequio {p.get('sku','')} · {p.get('motivo','')}"
    if evento in ("caja.retiro", "caja.gasto", "caja.ingreso"):
        return f"{pesos(abs(int(p.get('monto', 0))))} · {p.get('motivo','')}"
    if evento == "caja.abierta":
        linea = (f"turno #{p.get('numero_turno','?')} · "
                 f"base {pesos(p.get('base_inicial'))}")
        # Lo que hace útil este renglón un lunes: si el cajón amaneció corto,
        # se ve aquí y no hay que abrir el turno para descubrirlo.
        d = p.get("base_diferencia")
        if d:
            linea += (f" · {'faltaban' if d < 0 else 'sobraban'} {pesos(abs(d))} "
                      f"al abrir")
            if p.get("base_justificacion"):
                linea += f" ({p['base_justificacion']})"
        elif d == 0:
            linea += " · contada y cuadró"
        return linea
    if evento == "caja.cerrada":
        dif = int(p.get("diferencia", 0))
        if dif == 0:
            return f"turno #{p.get('numero_turno','?')} · cuadró"
        signo = "sobrante" if dif > 0 else "faltante"
        return (f"turno #{p.get('numero_turno','?')} · {signo} {pesos(abs(dif))}"
                f"{' · ' + p.get('justificacion') if p.get('justificacion') else ''}")
    if evento == "permisos.cambiados":
        # Sin este caso el evento caía al volcado de abajo y salía en pantalla
        # como `antes={'activo': 'True', 'puede_mover_...`. Y es un evento
        # CRÍTICO: conceder permisos habilita todo lo demás, así que es de los
        # que alguien va a leer de verdad.
        despues = _foto_permisos(p.get("despues") or {})
        sobre = p.get("sobre", "?")
        if p.get("antes") is None:
            dados = [k for k, v in despues.items() if v is True]
            return (f"alta de {sobre}"
                    + (f" · {', '.join(dados)}" if dados else " · sin permisos"))
        # Sólo lo que CAMBIÓ. Repetir los siete permisos en cada renglón
        # esconde el único que se movió, que es lo que se está buscando.
        antes = _foto_permisos(p["antes"])
        cambios = [f"{'+' if v else '−'}{k}" if isinstance(v, bool)
                   else f"{k} {antes.get(k)}→{v}"
                   for k, v in despues.items() if antes.get(k) != v]
        return f"{sobre} · {', '.join(cambios) if cambios else 'sin cambios'}"
    return ", ".join(f"{k}={v}" for k, v in list(p.items())[:3])


# ── Administración de permisos del POS ──────────────────────────────────────

class PermisosUsuario(BaseModel):
    usuario_id: str
    nombre: str
    rol: Optional[str] = None
    tiendas: List[str] = []
    tope_descuento_pct: str = "0"
    puede_anular_venta: bool = False
    puede_cerrar_con_descuadre: bool = False
    puede_ver_esperado: bool = False
    puede_mover_caja: bool = False
    puede_ver_auditoria: bool = False
    activo: bool = True


class GuardarPermisos(BaseModel):
    nombre: str = Field(min_length=2, max_length=80)
    rol: Optional[str] = Field(None, max_length=40)
    tiendas: List[str] = []
    tope_descuento_pct: str = "0"
    puede_anular_venta: bool = False
    puede_cerrar_con_descuadre: bool = False
    puede_ver_esperado: bool = False
    puede_mover_caja: bool = False
    puede_ver_auditoria: bool = False
    activo: bool = True


def _exigir_admin(usuario: CurrentUser) -> None:
    """Conceder permisos es un acto sobre PERSONAS, no una operación de tienda.

    No basta con `retail: modificar` —eso lo tiene toda cajera— ni con los
    permisos del POS: quien puede anular ventas no tiene por qué poder darse a
    sí mismo el permiso de ver la auditoría. Se exige el rol de administrador
    del ERP, que es donde vive la gestión de usuarios.
    """
    if usuario.rol != "admin":
        raise HTTPException(403, {
            "error": "solo_administrador",
            "mensaje": "Cambiar permisos del POS es cosa de un administrador "
                       "del sistema, no de la caja."})


class CandidataPos(BaseModel):
    usuario_id: str
    nombre: str
    email: str
    rol: str


@router.get("/admin/usuarios-candidatos", response_model=List[CandidataPos])
async def usuarios_candidatos(
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Quién del sistema puede entrar al POS y todavía no está dado de alta.

    SIN ESTO NO SE PODÍA DAR DE ALTA A NADIE desde la pantalla: sólo editar a
    quien ya estaba, y la primera fila de cada persona había que escribirla con
    `psql` — justo lo que esa pantalla existe para evitar. Se descubrió
    preparando el piloto, contando los pasos que quedaban para que una cajera
    pudiera cobrar.

    Y la fila no es un adorno: el NOMBRE de la tirilla sale de ahí. Sin ella,
    el papel de la clienta dice el identificador de la cajera.

    El import es LOCAL a propósito: `backend.services.usuarios` habla con
    Supabase al importarse y el módulo retail tiene que poder cargarse sin él
    (`requirements-retail.txt` no lo trae, y hay una guarda que lo comprueba).
    """
    from sqlalchemy import text as _t
    _exigir_admin(usuario)

    try:
        from backend.core.security import _check_permiso
        from backend.services import usuarios as _erp
        gente = _erp.listar()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, {
            "error": "sin_directorio",
            "mensaje": f"No se pudo leer los usuarios del sistema: {e}"})

    async with uow as t:
        ya = {f[0] for f in (await t.sesion.execute(_t(
            "SELECT usuario_id FROM retail.permisos_pos"))).all()}

    salida: List[CandidataPos] = []
    for u in gente:
        uid = str(u.get("id") or "")
        if not uid or uid in ya or not u.get("activo", True):
            continue
        # Quien no puede entrar al POS no es candidata: darla de alta aquí
        # prometería un acceso que el servidor le va a negar.
        ficha = CurrentUser(id=uid, email=u.get("email") or "",
                            nombre=u.get("nombre") or "", rol=u.get("rol") or "user",
                            permisos=u.get("permisos") or {})
        if not _check_permiso(ficha, "retail", "ver"):
            continue
        salida.append(CandidataPos(
            usuario_id=uid, nombre=u.get("nombre") or u.get("email") or uid,
            email=u.get("email") or "", rol=u.get("rol") or "user"))
    return salida


@router.get("/admin/permisos", response_model=List[PermisosUsuario])
async def listar_permisos(
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Quién puede hacer qué en el POS.

    Hasta ahora esto se editaba con `psql`. Dar de alta una cajera —o quitarle
    el permiso a alguien que se fue— dependía de que alguien con acceso a la
    base lo hiciera a mano, que es lo que no puede pasar en una tienda.
    """
    from sqlalchemy import text as _t
    _exigir_admin(usuario)

    async with uow as t:
        filas = (await t.sesion.execute(_t("""
            SELECT usuario_id, nombre, rol, tiendas, tope_descuento_pct,
                   puede_anular_venta, puede_cerrar_con_descuadre,
                   puede_ver_esperado, puede_mover_caja, puede_ver_auditoria,
                   activo
              FROM retail.permisos_pos ORDER BY nombre
        """))).mappings().all()

    return [PermisosUsuario(
        usuario_id=f["usuario_id"], nombre=f["nombre"], rol=f["rol"],
        tiendas=list(f["tiendas"] or []),
        tope_descuento_pct=str(f["tope_descuento_pct"] or 0),
        puede_anular_venta=f["puede_anular_venta"],
        puede_cerrar_con_descuadre=f["puede_cerrar_con_descuadre"],
        puede_ver_esperado=f["puede_ver_esperado"],
        puede_mover_caja=f["puede_mover_caja"],
        puede_ver_auditoria=f["puede_ver_auditoria"],
        activo=f["activo"]) for f in filas]


# PATCH y no PUT aunque el cuerpo sea COMPLETO: el cliente compartido del ERP
# —del que dependen todas sus pantallas— no expone `put`, y agregárselo por una
# pantalla del POS es tocar código del que cuelga el resto del sistema.
@router.patch("/admin/permisos/{usuario_id}", response_model=PermisosUsuario)
async def guardar_permisos(
    usuario_id: str,
    entrada: GuardarPermisos,
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Crea o actualiza los permisos de una persona en el POS.

    QUEDA EN LA AUDITORÍA como crítico, con el antes y el después. Conceder
    permisos es la operación que habilita todas las demás: sin rastro, alguien
    puede darse el permiso de anular, anular una venta y quitárselo.
    """
    from datetime import datetime, timezone
    from decimal import Decimal, InvalidOperation
    from sqlalchemy import text as _t

    _exigir_admin(usuario)

    try:
        # Se cuantiza a dos decimales, que es como lo guarda la columna
        # `numeric(5,2)`. Sin esto el PUT devuelve «15» y el GET siguiente
        # «15.00»: un cliente que los compare ve un cambio que no existe.
        tope = Decimal(entrada.tope_descuento_pct).quantize(Decimal("0.01"))
    except InvalidOperation:
        raise HTTPException(400, {"error": "regla_de_negocio",
                                  "mensaje": "El tope no es un número."})
    if not (0 <= tope <= 100):
        raise HTTPException(400, {
            "error": "regla_de_negocio",
            "mensaje": "El tope de descuento va entre 0 y 100."})

    ahora = datetime.now(timezone.utc)
    async with uow as t:
        antes = (await t.sesion.execute(_t("""
            SELECT tope_descuento_pct, puede_anular_venta,
                   puede_cerrar_con_descuadre, puede_ver_esperado,
                   puede_mover_caja, puede_ver_auditoria, activo, tiendas
              FROM retail.permisos_pos WHERE usuario_id = :u
        """), {"u": usuario_id})).mappings().first()

        await t.sesion.execute(_t("""
            INSERT INTO retail.permisos_pos
                (usuario_id, nombre, rol, tiendas, tope_descuento_pct,
                 puede_anular_venta, puede_cerrar_con_descuadre,
                 puede_ver_esperado, puede_mover_caja, puede_ver_auditoria,
                 activo, actualizado_en)
            VALUES (:u, :n, :r, :t, :tope, :anular, :descuadre, :esperado,
                    :caja, :auditoria, :activo, :ts)
            ON CONFLICT (usuario_id) DO UPDATE SET
                nombre = EXCLUDED.nombre, rol = EXCLUDED.rol,
                tiendas = EXCLUDED.tiendas,
                tope_descuento_pct = EXCLUDED.tope_descuento_pct,
                puede_anular_venta = EXCLUDED.puede_anular_venta,
                puede_cerrar_con_descuadre = EXCLUDED.puede_cerrar_con_descuadre,
                puede_ver_esperado = EXCLUDED.puede_ver_esperado,
                puede_mover_caja = EXCLUDED.puede_mover_caja,
                puede_ver_auditoria = EXCLUDED.puede_ver_auditoria,
                activo = EXCLUDED.activo, actualizado_en = EXCLUDED.actualizado_en
        """), {"u": usuario_id, "n": entrada.nombre, "r": entrada.rol,
               "t": entrada.tiendas, "tope": tope,
               "anular": entrada.puede_anular_venta,
               "descuadre": entrada.puede_cerrar_con_descuadre,
               "esperado": entrada.puede_ver_esperado,
               "caja": entrada.puede_mover_caja,
               "auditoria": entrada.puede_ver_auditoria,
               "activo": entrada.activo, "ts": ahora})

        await t.auditoria.registrar(
            evento="permisos.cambiados", ocurrido_en=ahora, severidad="critico",
            tienda_id=(entrada.tiendas[0] if entrada.tiendas else None),
            usuario_id=usuario.id,
            agregado_tipo="permisos_pos", agregado_id=usuario_id,
            payload={"sobre": usuario_id, "nombre": entrada.nombre,
                     # LA MISMA FORMA QUE `despues`, y no la fila cruda. Con
                     # nombres de columna de un lado y nombres cortos del otro
                     # —y 'True' contra True— no hay forma de restar los dos
                     # estados, que es justo para lo que existe este par.
                     "antes": _foto_permisos(antes) if antes else None,
                     "despues": {"tope": str(tope),
                                 "anular": entrada.puede_anular_venta,
                                 "descuadre": entrada.puede_cerrar_con_descuadre,
                                 "esperado": entrada.puede_ver_esperado,
                                 "caja": entrada.puede_mover_caja,
                                 "auditoria": entrada.puede_ver_auditoria,
                                 "activo": entrada.activo,
                                 # La tienda decide el inventario desde el que
                                 # vende: cambiarla es conceder, no etiquetar.
                                 "tiendas": sorted(entrada.tiendas)}})
        await t.commit()

    return PermisosUsuario(
        usuario_id=usuario_id, nombre=entrada.nombre, rol=entrada.rol,
        tiendas=entrada.tiendas, tope_descuento_pct=str(tope),
        puede_anular_venta=entrada.puede_anular_venta,
        puede_cerrar_con_descuadre=entrada.puede_cerrar_con_descuadre,
        puede_ver_esperado=entrada.puede_ver_esperado,
        puede_mover_caja=entrada.puede_mover_caja,
        puede_ver_auditoria=entrada.puede_ver_auditoria,
        activo=entrada.activo,
    )


# ── Traer la base de clientas que ya existe en Siigo ─────────────────────────
#
# No es comodidad: `siigo_customer_id` existe desde la migración 0001 y no lo
# escribía nadie. Sin ese vínculo, la primera factura que emitamos a una
# clienta que Siigo ya tiene o la DUPLICA en la contabilidad de MALE o se cae.


class ResumenImportacionSalida(BaseModel):
    leidas_de_siigo: int
    creadas: int
    enlazadas: int
    completadas: int
    sin_documento: int
    inactivas_omitidas: int
    ambiguas_para_revisar: int
    ensayo: bool
    ejemplos: List[str] = []


@router.get("/admin/clientes/muestra-siigo")
async def muestra_clientes_siigo(
    cuantas: int = Query(3, ge=1, le=20),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Unas pocas clientas REALES, crudas y mapeadas al lado.

    Se mira ANTES de importar. El mapeo de campos está escrito contra la
    documentación de Siigo, no contra la cuenta de MALE, y ya pasó una vez que
    la documentación y la cuenta no coincidían: la bodega «5» que no era 5.
    Comparar las dos columnas es lo que delata un campo leído del sitio
    equivocado — un correo mal mapeado deja a la clienta sin recibir su factura
    y nadie se entera.
    """
    _exigir_admin(usuario)
    from backend.modules.retail.infrastructure.siigo import clientes_siigo
    return clientes_siigo.muestra(cuantas)


@router.post("/admin/clientes/importar", response_model=ResumenImportacionSalida)
async def importar_clientes_siigo(
    dry_run: bool = Query(True, description="Por defecto ENSAYA. Sobre la base "
                                            "de clientas de un negocio no se "
                                            "prueba en vivo."),
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    _exigir_admin(usuario)
    from backend.modules.retail.application.comandos.importar_clientes import (
        ImportarClientes,
    )
    from backend.modules.retail.infrastructure.siigo import clientes_siigo

    async with uow as t:
        cmd = ImportarClientes(t.sesion)
        try:
            resumen = await cmd.ejecutar(
                (clientes_siigo.a_cliente(c) for c in clientes_siigo.paginar()),
                usuario_id=usuario.id, dry_run=dry_run, nuevo_id=_nuevo_ulid)
        except RuntimeError as e:
            # `paginar` lanza si no pudo leerlas TODAS. Se propaga con su
            # mensaje: una importación a medias que dice «listo» es peor que
            # una que falla, porque nadie vuelve a mirarla.
            raise HTTPException(502, {"error": "siigo_incompleto",
                                      "mensaje": str(e)})
        if not dry_run:
            await t.auditoria.registrar(
                evento="clientes.importados", ocurrido_en=_ahora_utc(),
                severidad="aviso", tienda_id=None, caja_id=None, sesion_id=None,
                usuario_id=usuario.id, agregado_tipo="clientes",
                agregado_id="siigo", payload=resumen.como_dict())
            await t.commit()
    return ResumenImportacionSalida(**resumen.como_dict())


def _nuevo_ulid() -> str:
    """ULID del servidor. El alfabeto excluye I, L, O y U."""
    import os as _os
    import time as _time
    alfabeto = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
    ms = int(_time.time() * 1000)
    cabeza = ""
    for _ in range(10):
        cabeza = alfabeto[ms % 32] + cabeza
        ms //= 32
    cola = "".join(alfabeto[b % 32] for b in _os.urandom(16))
    return (cabeza + cola)[:26]


def _ahora_utc():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


@router.get("/admin/siigo/comprobantes")
async def diagnostico_comprobantes_siigo(
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """¿Se puede emitir con los comprobantes de las tiendas? Sólo lectura.

    Es LA llamada que desbloquea la fase fiscal. Responde tres cosas de un
    golpe, y cada una bloquea algo distinto: si el prefijo aparece —o sea, si
    la API lo acepta—, en qué número va HOY (el del relevo), y quién pone el
    número. Además trae las formas de pago CON SU ID, que es lo que falta para
    Addi, Wompi y Sumas.
    """
    _exigir_admin(usuario)
    from backend.modules.retail.infrastructure.siigo import comprobantes_siigo
    return comprobantes_siigo.diagnostico_comprobantes()


# ── La cola hacia terceros ──────────────────────────────────────────────────
#
# Dos endpoints y no uno. El de DRENAR es el que hace el trabajo; el de MIRAR
# existe porque una cola que nadie puede ver es una cola que se para en
# silencio — y lo que se para en silencio aquí son facturas y notas crédito,
# que es de lo que se entera uno en la declaración.


class TrabajoEnCola(BaseModel):
    id: int
    tipo: str
    agregado_tipo: str
    agregado_id: str
    estado: str
    intentos: int
    max_intentos: int
    proximo_intento_en: str
    ultimo_error: Optional[str] = None
    creado_en: str


class EstadoCola(BaseModel):
    pendientes: int
    procesando: int
    fallidos: int
    procesados: int
    #  Los que esperan a que exista su manejador. Se cuentan APARTE de los
    #  fallidos: no están rotos, están esperando a que alguien escriba una
    #  función. Mezclarlos haría que el número de errores nunca baje de cero
    #  y que, cuando aparezca uno de verdad, no se note.
    sin_manejador: int
    #  El más viejo sin procesar. Es EL número que hay que vigilar: la cola
    #  puede tener mil trabajos y estar sana, o tener uno de hace tres días y
    #  estar rota.
    espera_maxima_minutos: Optional[float] = None
    tipos_sin_manejador: List[str] = []
    ultimos_fallidos: List[TrabajoEnCola] = []
    #  QUÉ HIZO EL HILO QUE DRENA, y cuándo. Es lo que convierte un hilo de
    #  fondo mudo —que se muere en silencio y deja la cola parada hasta el
    #  siguiente despliegue— en uno que se puede vigilar: si `corrio_en` se
    #  queda atrás, el hilo está caído aunque la cola se vea normal.
    #  `null` = el planificador no arrancó (sin RETAIL_DATABASE_URL, o este
    #  worker no es el líder).
    planificador: Optional[dict] = None


class ResumenDrenajeSalida(BaseModel):
    tomados: int
    procesados: int
    reintentos: int
    fallidos: int
    sin_manejador: int
    rescatados: int
    errores: List[str] = []


@router.get("/admin/outbox", response_model=EstadoCola)
async def ver_cola(
    s=Depends(sesion_lectura),
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Cómo va la cola. Sólo lectura."""
    _exigir_admin(usuario)
    from sqlalchemy import text as _t
    from backend.modules.retail.infrastructure.postventa import MANEJADORES

    conocidos = set(MANEJADORES)

    conteos = (await s.execute(_t("""
        SELECT estado, count(*) AS n FROM retail.outbox GROUP BY estado
    """))).mappings().all()
    por_estado = {c["estado"]: int(c["n"]) for c in conteos}

    tipos = [r[0] for r in (await s.execute(_t("""
        SELECT DISTINCT tipo FROM retail.outbox WHERE estado = 'pendiente'
    """))).all()]
    huerfanos = sorted(t for t in tipos if t not in conocidos)

    sin_manejador = 0
    if huerfanos:
        sin_manejador = int((await s.execute(_t("""
            SELECT count(*) FROM retail.outbox
             WHERE estado = 'pendiente' AND tipo = ANY(:t)
        """), {"t": huerfanos})).scalar() or 0)

    espera = (await s.execute(_t("""
        SELECT extract(epoch FROM (now() - min(creado_en))) / 60
          FROM retail.outbox WHERE estado IN ('pendiente','procesando')
    """))).scalar()

    fallidos = (await s.execute(_t("""
        SELECT id, tipo, agregado_tipo, agregado_id, estado, intentos,
               max_intentos, proximo_intento_en, ultimo_error, creado_en
          FROM retail.outbox WHERE estado = 'fallido'
         ORDER BY id DESC LIMIT 10
    """))).mappings().all()

    from backend.modules.retail.infrastructure import planificador_outbox

    return EstadoCola(
        planificador=(planificador_outbox.ultimo
                      if planificador_outbox.ultimo.get("corrio_en") else None),
        pendientes=por_estado.get("pendiente", 0),
        procesando=por_estado.get("procesando", 0),
        fallidos=por_estado.get("fallido", 0),
        procesados=por_estado.get("procesado", 0),
        sin_manejador=sin_manejador,
        espera_maxima_minutos=round(float(espera), 1) if espera is not None else None,
        tipos_sin_manejador=huerfanos,
        ultimos_fallidos=[
            TrabajoEnCola(
                id=f["id"], tipo=f["tipo"], agregado_tipo=f["agregado_tipo"],
                agregado_id=f["agregado_id"], estado=f["estado"],
                intentos=f["intentos"], max_intentos=f["max_intentos"],
                proximo_intento_en=f["proximo_intento_en"].isoformat(),
                ultimo_error=f["ultimo_error"],
                creado_en=f["creado_en"].isoformat(),
            )
            for f in fallidos
        ],
    )


@router.get("/admin/inventario")
async def estado_inventario(
    usuario: CurrentUser = Depends(require_permission("retail", "ver")),
):
    """Cuándo se trajo el inventario de Siigo por última vez, y qué cambió."""
    _exigir_admin(usuario)
    from backend.modules.retail.infrastructure import planificador_inventario
    return planificador_inventario.ultimo


@router.post("/admin/inventario/sincronizar")
async def sincronizar_inventario(
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Trae YA el inventario de Siigo, sin esperar a la hora. Tarda un minuto
    largo: lee el catálogo entero de Siigo."""
    _exigir_admin(usuario)
    import asyncio
    from backend.modules.retail.infrastructure import planificador_inventario
    try:
        r = await asyncio.to_thread(planificador_inventario.correr_ahora)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(409, {"error": "no_se_pudo_sincronizar",
                                  "mensaje": str(e)[:300]})
    return r


@router.post("/admin/outbox/drenar", response_model=ResumenDrenajeSalida)
async def drenar_cola(
    limite: int = Query(20, ge=1, le=200),
    uow=Depends(unidad_de_trabajo),
    usuario: CurrentUser = Depends(require_permission("retail", "modificar")),
):
    """Saca de la cola lo que ya toca intentar.

    Es un endpoint y no un bucle eterno dentro del backend a propósito: así lo
    dispara un cron —o una persona— y se puede ver qué hizo. Un hilo de fondo
    que se muere en silencio deja la cola parada sin que nadie se entere, que
    es exactamente el fallo del que este módulo se protege.
    """
    _exigir_admin(usuario)
    from backend.modules.retail.application.comandos.drenar_outbox import DrenarOutbox
    from backend.modules.retail.infrastructure.postventa import MANEJADORES

    r = await DrenarOutbox(uow, MANEJADORES).ejecutar(
        ahora=_ahora_utc(), limite=limite)

    return ResumenDrenajeSalida(
        tomados=r.tomados, procesados=r.procesados, reintentos=r.reintentos,
        fallidos=r.fallidos, sin_manejador=r.sin_manejador,
        rescatados=r.rescatados, errores=r.errores,
    )
