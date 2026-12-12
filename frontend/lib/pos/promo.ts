/**
 * La promoción «la segunda prenda a $1.000», en la caja.
 *
 * Es la MISMA regla que `backend/modules/retail/domain/venta/promocion.py`:
 * de las prendas del listado se ordenan de mayor a menor precio y, por cada
 * par, la más barata queda en el precio de la promoción. Se cuenta por unidad.
 *
 * La caja la calcula para mostrarla y cobrar el total correcto; al cerrar, el
 * servidor la vuelve a calcular y es la suya la que vale. Por eso NO entra a
 * una línea que ya tiene un descuento a mano: serían dos descuentos encima.
 */
import type { LineaCarrito } from "./carrito";
import { formatear } from "./dinero";

export interface Promocion {
  id: string;
  nombre: string;
  /** `segunda_a_precio` (la segunda a $1.000), `porcentaje` (10 % en todo)
   *  `regalo_por_monto` (la pañoleta desde $149.900) o
   *  `porcentaje_por_referencia` (cada referencia con su %, la Black Week). */
  tipo: string;
  precio_centavos: number;
  porcentaje?: number | null;
  /** Para el regalo: desde cuánto en prendas, ya con sus descuentos. */
  minimo_centavos?: number | null;
  referencias: string[];
  /** Las que NO llevan el porcentaje: las rebajadas. */
  excluidas?: string[];
  /** `porcentaje_por_referencia` (la Black Week): `{"93634-1": 70}`. Lo
   *  que no está en la lista no lleva descuento. */
  porcentajes?: Record<string, number>;
  /** `precio_por_color` (el Bazar de Marcas): `{"Rojo": 3990000, ...}` en
   *  centavos. La cajera escoge el color de la etiqueta en cada prenda; sin
   *  color, la prenda va a su precio de siempre. */
  precios?: Record<string, number>;
  hasta: string;
}

/** `93634-1T12` → `93634-1`. */
export function referenciaDe(sku: string): string {
  const s = (sku || "").trim().toUpperCase();
  const i = s.lastIndexOf("T");
  return i > 0 ? s.slice(0, i) : s;
}

/** Las líneas con su descuento de promoción ya puesto (`descuentoValor`).
 *
 * DOS A LA VEZ (2026-10-15): la segunda a $1.000 para las del listado y un
 * porcentaje para todo lo demás, en la misma compra. Una prenda está en UNA
 * sola. Lo que ya tiene un descuento a mano no entra a ninguna. */
export function conPromocion(
  lineas: LineaCarrito[],
  promos: Promocion[] | Promocion | null | undefined,
): LineaCarrito[] {
  const ahora = Date.now();
  const vigentes = (Array.isArray(promos) ? promos : promos ? [promos] : [])
    .filter((p) => new Date(p.hasta).getTime() > ahora);
  const segunda = vigentes.find((p) => p.tipo === "segunda_a_precio");
  const pct = vigentes.find((p) => p.tipo === "porcentaje" && p.porcentaje);
  const regalo = vigentes.find((p) => p.tipo === "regalo_por_monto" && p.minimo_centavos);
  const porRef = vigentes.find((p) => p.tipo === "porcentaje_por_referencia" && p.porcentajes);
  const pctDe = new Map(Object.entries(porRef?.porcentajes ?? {})
    .map(([r, v]) => [r.toUpperCase(), Number(v)] as const)
    .filter(([, v]) => v > 0 && v < 100));
  const fijo = promoDeColores(vigentes);
  const precioDe = new Map(coloresDe(fijo).map((c) => [c.nombre.toUpperCase(), c] as const));
  const limpias = lineas.map((l) => ({ ...l, descuentoValor: undefined, promocionId: undefined }));
  if (!segunda && !pct && !regalo && !porRef && !fijo) return limpias;
  const refsRegalo = new Set((regalo?.referencias ?? []).map((r) => r.toUpperCase()));
  const esRegalo = (l: LineaCarrito) => refsRegalo.has(referenciaDe(l.sku));

  const refs = new Set((segunda?.referencias ?? []).map((r) => r.toUpperCase()));
  const excluidas = new Set((pct?.excluidas ?? []).map((r) => r.toUpperCase()));
  const enSegunda = (l: LineaCarrito) =>
    Boolean(segunda) && !l.descuentoPct && refs.has(referenciaDe(l.sku));

  const unidades: { precio: number; orden: number; sku: string }[] = [];
  limpias.forEach((l, orden) => {
    if (!enSegunda(l)) return;
    for (let k = 0; k < l.cantidad; k++) {
      unidades.push({ precio: l.precioConIva, orden, sku: l.sku });
    }
  });
  unidades.sort((a, b) => b.precio - a.precio || a.orden - b.orden);
  const desc = new Map<string, number>();
  for (let i = 1; i < unidades.length; i += 2) {
    const u = unidades[i];
    const rebaja = Math.max(u.precio - (segunda?.precio_centavos ?? 0), 0);
    if (rebaja) desc.set(u.sku, (desc.get(u.sku) ?? 0) + rebaja);
  }

  const conLasOtras = limpias.map((l) => {
    if (enSegunda(l)) {
      const d = desc.get(l.sku);
      return { ...l, promocionId: segunda!.id, descuentoValor: d || undefined,
               descuentoMotivo: d ? segunda!.nombre : l.descuentoMotivo };
    }
    const ref = referenciaDe(l.sku);
    // El precio por color del Bazar, como en el servidor: nunca sube un precio.
    const color = l.color ? precioDe.get(l.color.toUpperCase()) : undefined;
    if (fijo && color && !l.descuentoPct) {
      const d = Math.max(l.precioConIva - color.precio, 0) * l.cantidad;
      return { ...l, promocionId: fijo.id, descuentoValor: d || undefined,
               descuentoMotivo: d ? `${color.nombre} ${formatear(color.precio)}` : l.descuentoMotivo };
    }
    // La Black Week antes que el porcentaje general, como en el servidor.
    const suyo = pctDe.get(ref);
    if (porRef && suyo && !l.descuentoPct && !refs.has(ref) && !(regalo && esRegalo(l))) {
      const d = Math.round((l.precioConIva * l.cantidad * suyo) / 100);
      return { ...l, promocionId: porRef.id, descuentoValor: d || undefined,
               descuentoMotivo: `${porRef.nombre} ${suyo} %` };
    }
    if (pct && !l.descuentoPct && !refs.has(ref) && !excluidas.has(ref) && !suyo
        && !(regalo && esRegalo(l))) {
      const d = Math.round((l.precioConIva * l.cantidad * (pct.porcentaje ?? 0)) / 100);
      return { ...l, promocionId: pct.id, descuentoValor: d || undefined,
               descuentoMotivo: pct.nombre };
    }
    return l;
  });

  // El regalo, como en el servidor: UNA unidad en $0 si lo demás —ya con sus
  // descuentos, sin contar lo que se regala— llega al mínimo.
  if (!regalo || !llegaAlRegalo(conLasOtras, regalo)) return conLasOtras;
  const i = conLasOtras.findIndex((l) => esRegalo(l) && !l.descuentoPct);
  if (i < 0) return conLasOtras;
  return conLasOtras.map((l, k) => k !== i ? l : {
    ...l, promocionId: regalo.id, descuentoValor: l.precioConIva,
    descuentoMotivo: regalo.nombre });
}

/** La promoción de precio por color vigente (el Bazar), si la hay. */
export function promoDeColores(promos: Promocion[] | null | undefined): Promocion | undefined {
  return (promos ?? []).find((p) => p.tipo === "precio_por_color" && p.precios
    && new Date(p.hasta).getTime() > Date.now());
}

/** Los colores de esa promoción, del más barato al más caro. */
export function coloresDe(p: Promocion | undefined): { nombre: string; precio: number }[] {
  return Object.entries(p?.precios ?? {})
    .map(([nombre, v]) => ({ nombre, precio: Number(v) }))
    .filter((c) => c.precio > 0)
    .sort((a, b) => a.precio - b.precio);
}

/** Lo que se paga por las prendas, sin contar lo que se regala. */
function baseDelRegalo(lineas: LineaCarrito[], regalo: Promocion): number {
  const refs = new Set(regalo.referencias.map((r) => r.toUpperCase()));
  return lineas
    .filter((l) => !refs.has(referenciaDe(l.sku)))
    .reduce((s, l) => s + l.precioConIva * l.cantidad - descuentoDeLinea(l), 0);
}

function llegaAlRegalo(lineas: LineaCarrito[], regalo: Promocion): boolean {
  return baseDelRegalo(lineas, regalo) >= (regalo.minimo_centavos ?? Infinity);
}

/** El aviso para la caja: la compra ya llegó y falta escanear el regalo. */
export function regaloPendiente(
  lineas: LineaCarrito[],
  promos: Promocion[] | null | undefined,
): Promocion | null {
  const regalo = (promos ?? []).find((p) => p.tipo === "regalo_por_monto"
    && p.minimo_centavos && new Date(p.hasta).getTime() > Date.now());
  if (!regalo || !llegaAlRegalo(lineas, regalo)) return null;
  const refs = new Set(regalo.referencias.map((r) => r.toUpperCase()));
  return lineas.some((l) => refs.has(referenciaDe(l.sku))) ? null : regalo;
}

/** El descuento total de una línea, sea a mano (%) o de la promoción. */
export function descuentoDeLinea(l: LineaCarrito): number {
  const sub = l.precioConIva * l.cantidad;
  if (l.descuentoPct) return Math.round((sub * l.descuentoPct) / 100);
  return Math.min(l.descuentoValor ?? 0, sub);
}
