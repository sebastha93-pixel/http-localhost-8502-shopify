"use client";

/**
 * Panel de ventas del día — vista 8 del handoff.
 *
 * Lo mira la administradora entre clientas: cómo va el día, a qué horas se
 * vende y qué se está llevando la gente.
 *
 * SE REFRESCA SOLO, cada 60 segundos. Un panel que hay que recargar a mano
 * termina mostrando la cifra de hace dos horas mientras alguien la lee como si
 * fuera de ahora. El minuto no es capricho: es más rápido que el ritmo al que
 * cambia una tienda y más lento que el ritmo al que molesta.
 *
 * LA FECHA ESTÁ A LA VISTA a propósito. En UTC−5 el corte del día no coincide
 * con el del servidor, y ese es el error que este panel puede cometer sin que
 * se note. Ponerla arriba hace que un desfase se vea en vez de esconderse.
 */
import { useCallback, useEffect, useState } from "react";
import { useAuth } from "@/components/auth-provider";
import { Panel as Marco } from "@/components/pos/marco";
import { Auditoria } from "@/components/pos/auditoria";
import { Rail } from "@/components/pos/rail";
import { ConLaCaja } from "@/components/pos/elegir-caja";
import {
  cajaDeEsteEquipo,
  cajaRecordadaDeTienda,
  cambiarCajaDelEquipo,
  recordarCajaDeTienda,
} from "@/lib/pos/caja-del-equipo";
import { formatear } from "@/lib/pos/dinero";
import { DialogoAnular, VentasDelTurno } from "@/components/pos/ventas-del-turno";
import { TirillaImpresa } from "@/components/pos/tirilla";
import {
  anularVenta,
  listarCajas,
  panelDelDia,
  pedirTirilla,
  ventasDelDia,
  type CajaDelPos,
  type FiltrosPanel,
  type Panel as Datos,
  type VentaDelTurno,
} from "@/lib/pos/api";

const REFRESCO_MS = 60_000;

// El panel es de la tienda de la caja del equipo, no de una variable.
export default function PaginaPanel() {
  return <ConLaCaja>{(c) => <PantallaPanel TIENDA={c.tienda_id} />}</ConLaCaja>;
}

function PantallaPanel({ TIENDA: tiendaDelEquipo }: { TIENDA: string }) {
  const { user } = useAuth();
  const [datos, setDatos] = useState<Datos | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [actualizado, setActualizado] = useState<Date | null>(null);

  // QUIEN TIENE VARIAS TIENDAS LAS VE TODAS DESDE AQUÍ, sin cambiar la caja
  // del equipo. Cambiar de caja borra lo guardado de la anterior y es para
  // vender; mirar cómo va la otra tienda no puede costar eso. Las tiendas
  // salen de las cajas que el servidor le deja ver a esta persona: una
  // asesora tiene una y no ve el selector.
  const [tiendas, setTiendas] = useState<{ id: string; nombre: string }[]>([]);
  const [TIENDA, setTienda] = useState(tiendaDelEquipo);
  const [porTienda, setPorTienda] = useState<Record<string, Datos>>({});
  const [cajas, setCajas] = useState<CajaDelPos[]>([]);
  // La caja con la que quedó trabajando este equipo, para decirlo.
  const [cajaEquipo, setCajaEquipo] = useState("");
  useEffect(() => setCajaEquipo(cajaDeEsteEquipo()), []);

  // LA TIENDA ELEGIDA AQUÍ ES LA DE TODO EL POS. Antes sólo cambiaba este
  // panel, y Venta, Cambios, Stock y Cierre seguían en la otra: quien
  // administra las dos elegía Florida y el Stock le mostraba Arrayanes. Ahora
  // el equipo pasa a trabajar como una caja de la tienda elegida.
  const elegirTienda = useCallback(async (tiendaId: string) => {
    setDatos(null);
    setTienda(tiendaId);
    const actual = cajas.find((c) => c.caja_id === cajaDeEsteEquipo());
    if (actual?.tienda_id === tiendaId) return;
    // VOLVER DEJA LA CAJA QUE ERA. Caía siempre en la primera de la lista: el
    // computador de la Caja 2 que iba a mirar Arrayanes volvía a Florida como
    // Caja 1, y desde ahí cada venta entraba al arqueo de la otra.
    if (actual) recordarCajaDeTienda(actual.tienda_id, actual.caja_id);
    const deLaTienda = cajas
      .filter((c) => c.tienda_id === tiendaId)
      .sort((a, b) => a.caja_id.localeCompare(b.caja_id));
    const recordada = cajaRecordadaDeTienda(tiendaId);
    const destino = deLaTienda.find((c) => c.caja_id === recordada) ?? deLaTienda[0];
    if (!destino) return;
    await cambiarCajaDelEquipo(destino.caja_id);
    setCajaEquipo(destino.caja_id);
  }, [cajas]);

  // ── Filtros: fechas, horas y fit ──
  const [filtros, setFiltros] = useState<FiltrosPanel>({});
  const conFiltros = Boolean(
    filtros.desde || filtros.hasta || filtros.categoria
    || filtros.horaDesde !== undefined || filtros.horaHasta !== undefined);

  useEffect(() => {
    listarCajas()
      .then((cajas) => {
        setCajas(cajas);
        const vistas = new Map<string, string>();
        for (const c of cajas) vistas.set(c.tienda_id, c.tienda_nombre);
        setTiendas([...vistas].map(([id, nombre]) => ({ id, nombre })));
      })
      .catch(() => setTiendas([]));
  }, []);

  // LAS VENTAS DE HOY, CON ANULAR. La lista para anular vivía sólo en el
  // Cierre, que es de la caja del equipo: quien administra las dos tiendas
  // no llegaba a una venta de la otra sin cambiar de caja.
  const [ventas, setVentas] = useState<VentaDelTurno[]>([]);
  const [puedeAnular, setPuedeAnular] = useState(false);
  const [anulando, setAnulando] = useState<VentaDelTurno | null>(null);
  const [errorAnular, setErrorAnular] = useState<string | null>(null);
  const [enviandoAnulacion, setEnviandoAnulacion] = useState(false);
  const [tirilla, setTirilla] =
    useState<Awaited<ReturnType<typeof pedirTirilla>> | null>(null);

  const cargar = useCallback(async () => {
    try {
      const v = await ventasDelDia(TIENDA);
      setVentas(v.ventas);
      setPuedeAnular(v.puede_anular);
    } catch {
      setVentas([]);
      setPuedeAnular(false);
    }
    try {
      setDatos(await panelDelDia(TIENDA, filtros));
      setError(null);
      setActualizado(new Date());
    } catch (e) {
      setError(e instanceof Error ? e.message : "No se pudo cargar el panel.");
    }
    // El resumen de las demás, para los botones. Si una falla no tumba el
    // panel de la que se está mirando.
    if (tiendas.length > 1) {
      const pares = await Promise.all(
        tiendas.map(async (t) => {
          try {
            return [t.id, await panelDelDia(t.id)] as const;
          } catch {
            return null;
          }
        }),
      );
      setPorTienda(Object.fromEntries(pares.filter((x) => x !== null)));
    }
  }, [TIENDA, tiendas, filtros]);

  useEffect(() => {
    cargar();
    const t = setInterval(cargar, REFRESCO_MS);
    return () => clearInterval(t);
  }, [cargar]);

  async function reimprimir(ventaId: string) {
    try {
      setTirilla(await pedirTirilla(ventaId));
      // React tiene que pintar la tirilla antes de abrir el diálogo.
      await new Promise((r) => setTimeout(r, 60));
      window.print();
    } catch (e) {
      setError(e instanceof Error ? e.message : "No se pudo traer la tirilla.");
    }
  }

  async function confirmarAnulacion(motivo: string) {
    if (!anulando) return;
    setEnviandoAnulacion(true);
    setErrorAnular(null);
    try {
      await anularVenta(anulando.venta_id, motivo);
      setAnulando(null);
      await cargar();
    } catch (e) {
      setErrorAnular(
        e instanceof Error ? e.message : "No se pudo anular la venta.");
    } finally {
      setEnviandoAnulacion(false);
    }
  }

  const pico = Math.max(1, ...(datos?.horas ?? []).map((h) => h.ventas_centavos));

  return (
    <div className="pos-raiz flex h-screen overflow-hidden">
      <Rail cajera={user?.nombre || user?.email || ""} />

      <main className="flex min-w-0 flex-1 flex-col gap-4 overflow-y-auto p-6">
        <header className="flex flex-wrap items-baseline gap-3">
          <h1 className="titular text-[22px] font-semibold tracking-tight">
            Panel de ventas
          </h1>
          {/* Los permisos no van en el rail: no es pantalla de cajera. Pero
              tienen que ser alcanzables sin teclear la URL a mano. */}
          {/* SÓLO PARA EL ADMINISTRADOR. Dar permisos es un acto sobre
              personas y el servidor ya se lo niega a los demás; enseñarle a
              una asesora un botón que la lleva a un «no puedes» es ruido. */}
          {user?.rol === "admin" && (
            <a
              href="/pos/permisos"
              className="ml-auto border border-[var(--pos-divider)] px-2.5 py-1 text-[12px] text-[var(--pos-700)] hover:bg-[var(--pos-100)]"
            >
              Permisos
            </a>
          )}
          {datos && (
            <p className="tabular text-[12px] text-[var(--pos-600)]">
              {datos.tienda_nombre} · {fechaLarga(datos.fecha)}
              {actualizado && (
                <span className="ml-2 text-[var(--pos-muted)]">
                  actualizado{" "}
                  {actualizado.toLocaleTimeString("es-CO", {
                    hour: "2-digit",
                    minute: "2-digit",
                  })}
                </span>
              )}
            </p>
          )}
        </header>

        {tiendas.length > 1 && (
          <div className="flex shrink-0 flex-wrap items-stretch gap-2" role="tablist"
               aria-label="Tienda que se está mirando">
            {tiendas.map((t) => {
              const d = porTienda[t.id];
              const activa = t.id === TIENDA;
              return (
                <button
                  key={t.id}
                  role="tab"
                  aria-selected={activa}
                  onClick={() => { void elegirTienda(t.id); }}
                  className={`min-w-[150px] border px-4 py-2.5 text-left transition-colors duration-[var(--pos-transicion)] ${
                    activa
                      ? "border-[var(--pos-accent)] bg-[var(--pos-accent)]/10"
                      : "border-[var(--pos-divider)] bg-[var(--pos-surface)] hover:bg-[var(--pos-100)]"
                  }`}
                >
                  <span className="kicker block text-[var(--pos-700)]">{t.nombre}</span>
                  <span className="tabular block text-[17px] font-semibold tabular-nums">
                    {d ? formatear(d.venta_neta_centavos) : "—"}
                  </span>
                  <span className="tabular block text-[12px] text-[var(--pos-600)]">
                    {d ? `${d.transacciones} venta${d.transacciones === 1 ? "" : "s"} · ${d.unidades} und` : " "}
                  </span>
                </button>
              );
            })}
            {/* La suma, aparte y sin borde de botón: no es una tienda que se
                pueda abrir, es el total del día. */}
            <div className="ml-auto px-2 py-2.5 text-right">
              <span className="kicker block text-[var(--pos-700)]">Las tiendas hoy · neto</span>
              <span className="tabular block text-[17px] font-semibold tabular-nums">
                {formatear(Object.values(porTienda).reduce((s, d) => s + d.venta_neta_centavos, 0))}
              </span>
              <span className="tabular block text-[12px] text-[var(--pos-600)]">
                {Object.values(porTienda).reduce((s, d) => s + d.transacciones, 0)} ventas
              </span>
            </div>
          </div>
        )}

        {tiendas.length > 1 && cajaEquipo && (
          <p className="tabular -mt-2 text-[12px] text-[var(--pos-600)]">
            Este equipo trabaja como <b className="text-[var(--pos-text)]">{
              cajas.find((c) => c.caja_id === cajaEquipo)
                ? `${cajas.find((c) => c.caja_id === cajaEquipo)!.tienda_nombre} · ${cajas.find((c) => c.caja_id === cajaEquipo)!.caja_nombre}`
                : cajaEquipo}</b>:
            Venta, Cambios, Stock y Cierre son de esa tienda.
          </p>
        )}

        <FiltrosDelPanel
          hoy={datos?.fecha ?? ""}
          filtros={filtros}
          categorias={datos?.categorias ?? []}
          onCambiar={(f) => { setDatos(null); setFiltros(f); }}
        />

        {error && (
          <p className="max-w-[560px] border-l-2 border-[var(--pos-800)] rounded-[var(--pos-r-sm)] bg-[var(--pos-800)]/10 py-3 pl-4 text-[13px] text-[var(--pos-900)]">
            {error}
          </p>
        )}

        {!datos && !error && (
          <p className="text-[13px] text-[var(--pos-600)]">Cargando…</p>
        )}

        {datos && (
          <>
            <div className="grid shrink-0 grid-cols-2 gap-3 lg:grid-cols-5">
              {/* LA VENTA NETA es la cifra principal: ventas menos lo devuelto.
                  Es la que cuadra con Siigo (facturas − notas crédito). Antes
                  se mostraba sólo la bruta y en un mes de cambios quedaba
                  millones por encima (auditoría nov-2026). */}
              <Tarjeta
                titulo={conFiltros ? "Venta neta del periodo" : "Venta neta hoy"}
                valor={formatear(datos.venta_neta_centavos)}
                pie={
                  datos.monto_devuelto_centavos
                    ? `${formatear(datos.ventas_centavos)} vendido − ${formatear(datos.monto_devuelto_centavos)} devuelto`
                    : datos.descuentos_centavos
                      ? `${formatear(datos.descuentos_centavos)} en descuentos`
                      : "sin devoluciones"
                }
              />
              <Tarjeta
                titulo="Devoluciones"
                valor={formatear(datos.monto_devuelto_centavos)}
                pie={
                  datos.devoluciones
                    ? `${datos.devoluciones} cambio${datos.devoluciones === 1 ? "" : "s"} o devolucion${datos.devoluciones === 1 ? "" : "es"}`
                    : "ninguna"
                }
              />
              <Tarjeta
                titulo="Transacciones"
                valor={String(datos.transacciones)}
                pie={
                  datos.transacciones
                    ? `ticket promedio ${formatear(datos.ticket_promedio_centavos)}`
                    : "—"
                }
              />
              <Tarjeta
                titulo="Unidades"
                valor={String(datos.unidades)}
                pie={
                  datos.transacciones
                    ? `${(datos.unidades / datos.transacciones).toFixed(1)} por venta`
                    : "—"
                }
              />
              {/* Las anuladas, aparte: nunca entraron a las ventas. */}
              <Tarjeta
                titulo="Anuladas"
                valor={String(datos.anuladas)}
                pie={
                  datos.anuladas
                    ? formatear(datos.monto_anulado_centavos)
                    : "ninguna"
                }
                alerta={datos.anuladas > 0}
              />
            </div>

            {/* `shrink-0`: en una columna flex los hijos se encogen por defecto, y
                con `min-h-0` pueden bajar de su contenido. Mientras esta fue la
                última sección no se notó; al añadir la auditoría debajo, el
                grid cedió espacio y el gráfico se salió por encima de ella.
                La columna ya tiene `overflow-y-auto`: que scrollee la página. */}
            <div className="grid shrink-0 grid-cols-1 gap-3 lg:grid-cols-[1.6fr_1fr]">
              <Marco className="flex min-w-0 flex-col gap-3 p-6">
                <h2 className="titular text-[17px] font-semibold">
                  Ventas por hora
                </h2>
                <div className="flex h-[180px] items-end gap-2 pt-2">
                  {datos.horas.map((h) => {
                    const alto = (h.ventas_centavos / pico) * 100;
                    const esPico =
                      h.ventas_centavos === pico && h.ventas_centavos > 0;
                    return (
                      <div
                        key={h.hora}
                        className="flex h-full min-w-0 flex-1 flex-col items-center justify-end gap-1.5"
                        title={
                          h.transacciones
                            ? `${h.etiqueta} · ${h.transacciones} venta(s) · ${formatear(h.ventas_centavos)}`
                            : `${h.etiqueta} · sin ventas`
                        }
                      >
                        <div
                          className="w-full max-w-[38px] rounded-t-[2px]"
                          style={{
                            // Mínimo 2px: una barra de altura cero desaparece y
                            // «no se vendió» se vuelve indistinguible de «no
                            // hay dato». Son cosas distintas.
                            height: `${Math.max(alto, h.ventas_centavos ? 4 : 2)}%`,
                            background: esPico
                              ? "var(--pos-accent)"
                              : h.ventas_centavos
                                ? "var(--pos-muted)"
                                : "var(--pos-divider)",
                          }}
                        />
                        <span className="text-[12px] text-[var(--pos-600)]">
                          {h.hora}
                        </span>
                      </div>
                    );
                  })}
                </div>
                <p className="tabular text-[12px] text-[var(--pos-600)]">
                  Hora de la tienda. Las barras vacías son horas sin ventas, no
                  horas sin datos.
                </p>
              </Marco>

              <Marco className="flex flex-col gap-2 p-6">
                <h2 className="titular text-[17px] font-semibold">
                  {conFiltros ? "Más vendidos del periodo" : "Más vendidos hoy"}
                </h2>
                {datos.mas_vendidos.length === 0 && (
                  <p className="text-[13px] text-[var(--pos-600)]">
                    Todavía no se ha vendido nada.
                  </p>
                )}
                {datos.mas_vendidos.map((m) => (
                  <div
                    key={m.referencia}
                    className="flex items-center gap-3 border-b border-[var(--pos-divider)]/60 py-2 last:border-0"
                  >
                    <span className="titular w-6 shrink-0 text-[15px] font-bold text-[var(--pos-700)]">
                      {String(m.posicion).padStart(2, "0")}
                    </span>
                    <div className="min-w-0 flex-1">
                      <p className="truncate text-[13px] font-medium">
                        {m.nombre}
                        {m.color && (
                          <span className="ml-1.5 font-normal text-[var(--pos-600)]">
                            {m.color}
                          </span>
                        )}
                      </p>
                      <p className="tabular text-[12px] text-[var(--pos-600)]">
                        {m.referencia}
                      </p>
                    </div>
                    <div className="shrink-0 text-right">
                      <p className="tabular text-[13px] font-semibold">
                        {m.unidades} u
                      </p>
                      <p className="tabular text-[12px] text-[var(--pos-600)]">
                        {formatear(m.valor_centavos)}
                      </p>
                    </div>
                  </div>
                ))}
                {datos.mas_vendidos.length > 0 && (
                  <p className="tabular mt-1 text-[12px] text-[var(--pos-600)]">
                    Por unidades y agrupado por referencia: es lo que hay que
                    reponer.
                  </p>
                )}
              </Marco>
            </div>

            {/* VENTAS POR FIT. La categoría de la prenda —skinny, wide leg,
                flare— es lo que dice qué silueta se está moviendo y cuál hay
                que pedir. */}
            <Marco className="flex shrink-0 flex-col gap-2 p-6">
              <h2 className="titular text-[17px] font-semibold">Ventas por fit</h2>
              {datos.por_fit.length === 0 && (
                <p className="text-[13px] text-[var(--pos-600)]">
                  Sin ventas en este periodo.
                </p>
              )}
              {datos.por_fit.map((f) => (
                <button
                  key={f.categoria}
                  onClick={() => {
                    setDatos(null);
                    setFiltros((x) => ({
                      ...x,
                      categoria: x.categoria === f.categoria ? undefined : f.categoria,
                    }));
                  }}
                  title="Ver sólo este fit"
                  className={`flex items-center gap-3 border-b border-[var(--pos-divider)]/60 py-2 text-left last:border-0 hover:bg-[var(--pos-100)] ${
                    filtros.categoria === f.categoria ? "bg-[var(--pos-accent)]/10" : ""
                  }`}
                >
                  <span className="w-[150px] shrink-0 truncate text-[13px] font-medium">
                    {f.categoria}
                  </span>
                  <span className="relative h-2 min-w-0 flex-1 bg-[var(--pos-100)]">
                    <span
                      className="absolute inset-y-0 left-0 bg-[var(--pos-accent)]"
                      style={{ width: `${Math.max(f.participacion, 1)}%` }}
                    />
                  </span>
                  <span className="tabular w-[44px] shrink-0 text-right text-[12px] text-[var(--pos-600)]">
                    {f.participacion}%
                  </span>
                  <span className="tabular w-[56px] shrink-0 text-right text-[13px] font-semibold">
                    {f.unidades} u
                  </span>
                  <span className="tabular w-[110px] shrink-0 text-right text-[13px]">
                    {formatear(f.valor_centavos)}
                  </span>
                </button>
              ))}
              {datos.por_fit.length > 0 && (
                <p className="tabular mt-1 text-[12px] text-[var(--pos-600)]">
                  El porcentaje es sobre las unidades del periodo. Toca un fit
                  para ver sólo sus cifras.
                </p>
              )}
            </Marco>

            {datos.por_dia.length > 0 && (
              <Marco className="flex shrink-0 flex-col gap-1 p-6">
                <h2 className="titular mb-1 text-[17px] font-semibold">Día a día</h2>
                {datos.por_dia.map((d) => (
                  <div key={d.fecha}
                       className="tabular flex items-baseline gap-3 border-b border-[var(--pos-divider)]/60 py-1.5 text-[13px] last:border-0">
                    <span className="w-[130px] shrink-0">{fechaLarga(d.fecha)}</span>
                    <span className="flex-1 text-[12px] text-[var(--pos-600)]">
                      {d.transacciones} venta{d.transacciones === 1 ? "" : "s"} · {d.unidades} und
                    </span>
                    <span className="font-semibold">{formatear(d.ventas_centavos)}</span>
                  </div>
                ))}
              </Marco>
            )}

            <div className="shrink-0">
              <VentasDelTurno
                ventas={ventas}
                onReimprimir={reimprimir}
                onAnular={setAnulando}
                puedeAnular={puedeAnular}
                titulo="Ventas de hoy"
                vacio="Todavía no hay ventas hoy en esta tienda."
              />
            </div>

            {/* La auditoría vive AQUÍ y no en el rail: no es una pantalla de
                cajera. Quien la abre ya está mirando cómo va el día, y la
                consulta justo cuando algo de arriba no cuadra. */}
            <div className="shrink-0">
              <Auditoria tiendaId={TIENDA} />
            </div>
          </>
        )}
      </main>

      {/* La copia para la impresora cuelga de <body>: ver TirillaImpresa. */}
      <TirillaImpresa datos={tirilla} />

      {anulando && (
        <DialogoAnular
          venta={anulando}
          onCancelar={() => { setAnulando(null); setErrorAnular(null); }}
          onConfirmar={confirmarAnulacion}
          error={errorAnular}
          anulando={enviandoAnulacion}
        />
      )}
    </div>
  );
}

/** Fechas, horas y fit. Sin tocar nada, el panel es el de hoy. */
function FiltrosDelPanel({
  hoy, filtros, categorias, onCambiar,
}: {
  hoy: string;
  filtros: FiltrosPanel;
  categorias: string[];
  onCambiar: (f: FiltrosPanel) => void;
}) {
  // Las fechas se calculan a partir del «hoy» DE LA TIENDA que manda el
  // servidor, no del reloj del navegador.
  const mover = (dias: number) => {
    if (!hoy) return "";
    const [a, m, d] = hoy.split("-").map(Number);
    const f = new Date(a, m - 1, d + dias);
    return `${f.getFullYear()}-${String(f.getMonth() + 1).padStart(2, "0")}-${String(f.getDate()).padStart(2, "0")}`;
  };
  const rangos: { etiqueta: string; desde: string; hasta: string }[] = hoy ? [
    { etiqueta: "Hoy", desde: "", hasta: "" },
    { etiqueta: "Ayer", desde: mover(-1), hasta: mover(-1) },
    { etiqueta: "7 días", desde: mover(-6), hasta: hoy },
    { etiqueta: "Este mes", desde: `${hoy.slice(0, 8)}01`, hasta: hoy },
  ] : [];
  const activo = (r: { desde: string; hasta: string }) =>
    (filtros.desde ?? "") === r.desde && (filtros.hasta ?? "") === r.hasta;
  const campo = "h-9 border border-[var(--pos-divider)] bg-[var(--pos-surface)] px-2 text-[13px] text-[var(--pos-text)]";
  const horas = Array.from({ length: 24 }, (_, h) => h);
  const hayFiltros = Boolean(filtros.desde || filtros.hasta || filtros.categoria
    || filtros.horaDesde !== undefined || filtros.horaHasta !== undefined);

  return (
    <div className="flex shrink-0 flex-wrap items-end gap-x-4 gap-y-2">
      <div className="flex gap-1.5">
        {rangos.map((r) => (
          <button
            key={r.etiqueta}
            onClick={() => onCambiar({ ...filtros, desde: r.desde || undefined, hasta: r.hasta || undefined })}
            aria-pressed={activo(r)}
            className={`h-9 border px-3 text-[13px] ${
              activo(r)
                ? "border-[var(--pos-accent)] bg-[var(--pos-accent)]/10 text-[var(--pos-text)]"
                : "border-[var(--pos-divider)] bg-[var(--pos-surface)] text-[var(--pos-700)]"
            }`}
          >
            {r.etiqueta}
          </button>
        ))}
      </div>
      <label className="flex flex-col gap-0.5">
        <span className="kicker text-[var(--pos-600)]">Desde</span>
        <input type="date" value={filtros.desde ?? ""} max={hoy || undefined}
               onChange={(e) => onCambiar({ ...filtros, desde: e.target.value || undefined,
                                            hasta: filtros.hasta ?? (e.target.value ? hoy : undefined) })}
               className={campo} />
      </label>
      <label className="flex flex-col gap-0.5">
        <span className="kicker text-[var(--pos-600)]">Hasta</span>
        <input type="date" value={filtros.hasta ?? ""} max={hoy || undefined}
               onChange={(e) => onCambiar({ ...filtros, hasta: e.target.value || undefined })}
               className={campo} />
      </label>
      <label className="flex flex-col gap-0.5">
        <span className="kicker text-[var(--pos-600)]">Hora desde</span>
        <select value={filtros.horaDesde ?? ""} className={campo}
                onChange={(e) => onCambiar({ ...filtros, horaDesde: e.target.value === "" ? undefined : Number(e.target.value) })}>
          <option value="">Todo el día</option>
          {horas.map((h) => <option key={h} value={h}>{h}:00</option>)}
        </select>
      </label>
      <label className="flex flex-col gap-0.5">
        <span className="kicker text-[var(--pos-600)]">Hora hasta</span>
        <select value={filtros.horaHasta ?? ""} className={campo}
                onChange={(e) => onCambiar({ ...filtros, horaHasta: e.target.value === "" ? undefined : Number(e.target.value) })}>
          <option value="">Todo el día</option>
          {horas.map((h) => <option key={h} value={h}>{h}:59</option>)}
        </select>
      </label>
      <label className="flex flex-col gap-0.5">
        <span className="kicker text-[var(--pos-600)]">Fit</span>
        <select value={filtros.categoria ?? ""} className={campo}
                onChange={(e) => onCambiar({ ...filtros, categoria: e.target.value || undefined })}>
          <option value="">Todos</option>
          {categorias.map((c) => <option key={c} value={c}>{c}</option>)}
        </select>
      </label>
      {hayFiltros && (
        <button onClick={() => onCambiar({})}
                className="h-9 px-2 text-[13px] text-[var(--pos-700)] underline">
          Quitar filtros
        </button>
      )}
    </div>
  );
}

function Tarjeta({
  titulo,
  valor,
  pie,
  alerta,
}: {
  titulo: string;
  valor: string;
  pie: string;
  alerta?: boolean;
}) {
  return (
    <Marco className="flex flex-col gap-1 p-6">
      <span className="kicker text-[var(--pos-700)]">{titulo}</span>
      <span
        className={`titular text-[28px] font-bold leading-none ${
          alerta ? "text-[var(--pos-accent)]" : ""
        }`}
      >
        {valor}
      </span>
      <span className="tabular text-[12px] text-[var(--pos-600)]">{pie}</span>
    </Marco>
  );
}

/** `2026-08-12` → `mié, 12 ago`. Se construye a mano y no con `new Date(str)`
 *  porque eso interpreta la fecha en UTC y en Bogotá la corre un día atrás —
 *  justo el error que este panel existe para no cometer. */
function fechaLarga(iso: string): string {
  const [a, m, d] = iso.split("-").map(Number);
  return new Date(a, m - 1, d).toLocaleDateString("es-CO", {
    weekday: "short",
    day: "numeric",
    month: "short",
  });
}
