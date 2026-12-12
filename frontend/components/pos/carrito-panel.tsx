"use client";

import { BuscadorCliente } from "@/components/pos/buscador-cliente";
import { formatear } from "@/lib/pos/dinero";
import { claveDe, type LineaCarrito } from "@/lib/pos/carrito";
import { descuentoDeLinea } from "@/lib/pos/promo";
import type { Cliente } from "@/lib/pos/api";

/**
 * Carrito — 360px fijos, con la estructura del handoff:
 * cabecera + clienta + líneas + totales + botón sólido de cobro.
 *
 * El botón primario es el ÚNICO objeto sólido de la pantalla. Todo lo demás
 * son bordes finos. Si aparece un segundo relleno de acento, el sistema se
 * rompió.
 */
export function CarritoPanel({
  lineas,
  totales,
  aviso,
  onCantidad,
  onDescuento,
  onCobrar,
  cliente,
  onAsignarCliente,
  onQuitarCliente,
  onCrearCliente,
  colores = [],
  onColor,
}: {
  lineas: LineaCarrito[];
  totales: { base: number; iva: number; descuento: number; total: number };
  aviso: string | null;
  onCantidad: (sku: string, cantidad: number) => void;
  onDescuento: (sku: string) => void;
  onCobrar: () => void;
  cliente: Cliente | null;
  onAsignarCliente: (c: Cliente) => void;
  onQuitarCliente: () => void;
  onCrearCliente: (documento: string) => void;
  /** El Bazar: precio por el color de la etiqueta. Vacío en las otras tiendas. */
  colores?: { nombre: string; precio: number }[];
  onColor?: (sku: string, color: string) => void;
}) {
  const articulos = lineas.reduce((n, l) => n + l.cantidad, 0);

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex items-center justify-between">
        <h2 className="titular text-[16px]">Venta actual</h2>
        <span
          className="kicker rounded-[var(--pos-r-sm)] px-2 py-1"
          style={{ background: "var(--pos-200)", color: "var(--pos-700)" }}
        >
          {articulos} art.
        </span>
      </div>

      {/* LA CLIENTA SE BUSCA AQUÍ, no detrás de un botón. Un botón se salta;
          un campo con el cursor puesto es parte del flujo — y sin documento no
          hay factura electrónica a nombre de nadie. */}
      <BuscadorCliente
        cliente={cliente}
        onAsignar={onAsignarCliente}
        onQuitar={onQuitarCliente}
        onCrear={onCrearCliente}
      />

      <div className="my-3 min-h-0 flex-1 overflow-y-auto">
        {lineas.length === 0 ? (
          <p
            className="mt-10 px-4 text-center text-[13px] leading-relaxed"
            style={{ color: "var(--pos-muted)" }}
          >
            Toca una talla para agregar artículos a la venta.
          </p>
        ) : (
          lineas.map((l) => (
            <div
              key={claveDe(l)}
              className="border-b py-2.5"
              style={{ borderColor: "var(--pos-divider)" }}
            >
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <p className="truncate text-[13px]">{l.descripcion}</p>
                  <p className="text-[12px]" style={{ color: "var(--pos-600)" }}>
                    Talla {l.talla} · {formatear(conIvaUnidad(l))}
                  </p>
                </div>
                <span className="tabular shrink-0 text-[13px]">
                  {formatear(totalLinea(l))}
                </span>
              </div>

              <div className="mt-2 flex items-center gap-1.5">
                <Paso onClick={() => onCantidad(claveDe(l), l.cantidad - 1)} etiqueta={`Quitar una unidad de ${l.sku}`}>−</Paso>
                <span className="tabular w-6 text-center text-[13px]">{l.cantidad}</span>
                <Paso onClick={() => onCantidad(claveDe(l), l.cantidad + 1)} etiqueta={`Agregar una unidad de ${l.sku}`}>+</Paso>
                <button
                  onClick={() => onDescuento(claveDe(l))}
                  aria-label={`Aplicar descuento a ${l.sku}`}
                  className="ml-1 h-11 min-w-11 rounded-[var(--pos-r-sm)] border px-2 text-[13px] transition-colors duration-[var(--pos-transicion)] hover:bg-[var(--pos-100)]"
                  style={{ borderColor: "var(--pos-divider)", color: "var(--pos-700)" }}
                >
                  %
                </button>
              </div>

              {colores.length > 0 && !l.descuentoPct && (
                // EL COLOR DE LA ETIQUETA. Sin color la prenda va a su precio
                // normal: se avisa para que no se cobre de más por olvido.
                <div className="mt-2">
                  <div className="flex gap-1.5" role="group" aria-label={`Color de la etiqueta de ${l.sku}`}>
                    {colores.map((c) => {
                      const puesto = l.color === c.nombre;
                      return (
                        <button
                          key={c.nombre}
                          onClick={() => onColor?.(claveDe(l), c.nombre)}
                          aria-pressed={puesto}
                          className="flex h-11 flex-1 items-center justify-center gap-1.5 rounded-[var(--pos-r-sm)] border px-1 text-[12px] transition-colors duration-[var(--pos-transicion)]"
                          style={{
                            borderColor: puesto ? COLOR_ETIQUETA[c.nombre.toUpperCase()] ?? "var(--pos-700)" : "var(--pos-divider)",
                            borderWidth: puesto ? 2 : 1,
                            background: puesto ? "var(--pos-100)" : undefined,
                            fontWeight: puesto ? 600 : 400,
                          }}
                        >
                          <span
                            aria-hidden
                            className="inline-block h-3 w-3 shrink-0 rounded-full"
                            style={{ background: COLOR_ETIQUETA[c.nombre.toUpperCase()] ?? "var(--pos-600)" }}
                          />
                          <span className="truncate">{formatear(c.precio)}</span>
                        </button>
                      );
                    })}
                  </div>
                  {!l.color && (
                    <p className="mt-1 text-[12px]" style={{ color: "var(--pos-700)" }}>
                      Escoge el color de la etiqueta. Sin color va a su precio normal.
                    </p>
                  )}
                </div>
              )}

              {l.descuentoPct ? (
                <p className="mt-1.5 text-[12px]" style={{ color: "var(--pos-700)" }}>
                  −{l.descuentoPct}% · {l.descuentoMotivo}
                  {l.autorizadoPor && ` · firmó ${l.autorizadoPor}`}
                </p>
              ) : l.descuentoValor ? (
                <p className="mt-1.5 text-[12px] font-medium" style={{ color: "var(--pos-accent)" }}>
                  {l.descuentoMotivo} · −{formatear(l.descuentoValor)}
                </p>
              ) : l.promocionId && l.promocionId.startsWith("segunda") ? (
                <p className="mt-1.5 text-[12px]" style={{ color: "var(--pos-700)" }}>
                  En la promoción: agrega otra prenda del listado y la más
                  barata queda en $1.000.
                </p>
              ) : null}

              {l.disponible <= 0 && (
                <p className="mt-1.5 text-[12px]" style={{ color: "var(--pos-700)" }}>
                  El sistema la tiene en cero en esta tienda. Se vende igual
                  y contabilidad recibe el aviso.
                </p>
              )}
            </div>
          ))
        )}
      </div>

      {aviso && (
        <div
          className="mb-3 rounded-[var(--pos-r-sm)] border p-2.5 text-[12px] leading-snug"
          style={{ borderColor: "var(--pos-700)", color: "var(--pos-900)", background: "var(--pos-100)" }}
        >
          {aviso}
        </div>
      )}

      <div style={{ borderTop: "1px solid var(--pos-divider)" }} className="pt-3">
        {/* Subtotal = suma de las ETIQUETAS, antes de descuento. El IVA va
            debajo como línea informativa, no como algo que se suma: ya está
            dentro. Mostrar aquí la base sin IVA se lee como si el impuesto se
            estuviera agregando, que es justo lo contrario. */}
        <Fila etiqueta="Subtotal" valor={totales.total + totales.descuento} />
        {totales.descuento > 0 && (
          <Fila etiqueta="Descuento" valor={-totales.descuento} />
        )}
        <Fila etiqueta="IVA incluido (19%)" valor={totales.iva} tenue />

        <div className="mt-2 flex items-baseline justify-between">
          <span className="titular text-[16px]">Total</span>
          <b className="titular tabular text-[26px]" style={{ fontWeight: 700 }}>
            {formatear(totales.total)}
          </b>
        </div>
      </div>

      {/* EL BOTÓN QUE REMATA LA VENTA. 56px y 17px — el control más grande de
          la pantalla, porque es el último paso y el que no se puede fallar.

          Ya no lleva `blueprint` ni marcas de esquina: era una tarjeta usada
          como botón, herencia de la v1. Y deja de gritar en versalitas
          («COBRAR $559.700»): el handoff lo escribe en caja normal, que a
          17px y en negro sólido ya destaca sin necesidad de gritar.

          El deshabilitado tampoco se pinta de gris: lo atenúa la regla del
          sistema. Pintarlo de `--pos-300` lo dejaba con el mismo aspecto que
          un botón secundario ACTIVO. */}
      <button
        onClick={onCobrar}
        disabled={!lineas.length}
        className="pos-btn pos-btn-primario mt-3 h-14 w-full text-[17px]"
      >
        Cobrar {formatear(totales.total)}
      </button>
    </div>
  );
}

/** Ya es el precio de la etiqueta: no hay nada que sumar. */
const conIvaUnidad = (l: LineaCarrito) => l.precioConIva;

function totalLinea(l: LineaCarrito) {
  return l.precioConIva * l.cantidad - descuentoDeLinea(l);
}

function Fila({ etiqueta, valor, tenue }: { etiqueta: string; valor: number; tenue?: boolean }) {
  return (
    <div
      className="tabular flex justify-between py-0.5 text-[13px]"
      style={{ color: tenue ? "var(--pos-muted)" : "var(--pos-700)" }}
    >
      <span>{etiqueta}</span>
      <span>{formatear(valor)}</span>
    </div>
  );
}

/** El color que se pinta en el botón, por el nombre del color de la etiqueta. */
const COLOR_ETIQUETA: Record<string, string> = {
  ROJO: "#D92D20",
  AMARILLO: "#EAB308",
  VERDE: "#16A34A",
};

function Paso({ onClick, children, etiqueta }: { onClick: () => void; children: React.ReactNode; etiqueta: string }) {
  return (
    <button
      onClick={onClick}
      aria-label={etiqueta}
      className="h-11 w-11 rounded-[var(--pos-r-sm)] border text-[15px] transition-colors duration-[var(--pos-transicion)] hover:bg-[var(--pos-100)]"
      style={{ borderColor: "var(--pos-divider)", color: "var(--pos-800)" }}
    >
      {children}
    </button>
  );
}
