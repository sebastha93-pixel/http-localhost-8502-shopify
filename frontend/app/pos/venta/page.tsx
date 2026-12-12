"use client";

/**
 * Pantalla de venta — reconstruida sobre el handoff de diseño.
 *
 * Layout del diseño: rail de 92px + columna principal + carrito de 360px.
 * Sistema "Industry" retemado: tema claro, Barlow, estética de plano.
 *
 * LO QUE SE CONSERVA DE LA IMPLEMENTACIÓN ANTERIOR, y por qué:
 *
 * **El escáner.** El handoff dice «busca por nombre o referencia» y no
 * menciona el lector. Pero todo el camino de los 30 segundos depende de que el
 * código de barras entre solo, sin un clic — y Producción ya imprime Code128
 * en cada etiqueta. El buscador mantiene el foco y una coincidencia exacta con
 * un SKU agrega la prenda sola.
 *
 * **El descuento con autorización.** El diseño lo pone como botones
 * 0/10/20% sin motivo ni firma. Eso quita el control anti-fraude: un descuento
 * sin rastro es la vía por la que se saca mercancía. Se conservan los chips
 * rápidos, pero por encima del tope siguen pidiendo motivo y PIN. El diseñador
 * no tenía por qué saberlo — es una regla de negocio, no una decisión visual.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useAuth } from "@/components/auth-provider";
import { Panel } from "@/components/pos/marco";
import { Rail } from "@/components/pos/rail";
import { RejillaReferencias } from "@/components/pos/rejilla-referencias";
import { CarritoPanel } from "@/components/pos/carrito-panel";
import { PanelCobro } from "@/components/pos/panel-cobro";
import { TicketCerrado } from "@/components/pos/ticket-cerrado";
import { DialogoDescuento } from "@/components/pos/dialogo-descuento";
import { DialogoCliente } from "@/components/pos/dialogo-cliente";
import { AbrirTurno } from "@/components/pos/abrir-turno";
import { EstadoConexion } from "@/components/pos/estado-conexion";
import { ElegirCaja } from "@/components/pos/elegir-caja";
import { ApiError } from "@/lib/api";
import { useCajaDelEquipo } from "@/lib/pos/caja-del-equipo";
import { corregirEscaneo } from "@/lib/pos/escaneo";
import {
  catalogoEnLinea,
  type Entrega,
  cerrarVenta,
  listarCatalogo,
  SobreElTope,
  abrirTurno,
  arrendarBloque,
  contextoCaja,
  turnoActual,
  type ContextoCaja,
  type Cliente,
  buscarClientes,
  buscarSaldos,
  type Referencia,
  type Turno,
  type Talla,
  type Ticket,
  type Tirilla as TirillaDatos,
} from "@/lib/pos/api";
import { nuevoUlid } from "@/lib/pos/ulid";
import { coloresDe, conPromocion, descuentoDeLinea, promoDeColores, regaloPendiente } from "@/lib/pos/promo";
import {
  confirmada,
  encolar,
  guardarCatalogo,
  guardarContexto,
  idDelEquipo,
  leerCatalogo,
  leerContexto,
  marcarContacto,
  ultimoContacto,
} from "@/lib/pos/almacen";
import { armarTirillaLocal } from "@/lib/pos/tirilla-local";
import { arrancarCola, sincronizar, usarNumerador } from "@/lib/pos/sincronizacion";
import { ivaDe } from "@/lib/pos/dinero";
import { claveDe, type LineaCarrito } from "@/lib/pos/carrito";
import { comoReferencias, ENTREGA_VACIA } from "@/lib/pos/envio";

// Ni la caja ni el turno se cablean en variables. La caja la aprende el equipo
// de su enlace (`caja-del-equipo.ts`); la tienda y el inventario salen de ella
// en el servidor; el turno se abre (o se reanuda) con el usuario que entró por
// el login del ERP.

type Fase = "vendiendo" | "cobrando" | "cerrada";

/**
 * El filtro que sin red hace el dispositivo.
 *
 * Es el mismo que el servidor resuelve con SQL: tokens que tienen que estar
 * TODOS, no la frase literal — nadie escribe el nombre exacto del catálogo.
 * Se busca sobre referencia, nombre, color y SKU, igual que `texto_busqueda`.
 */
/** «5 min», «2 h». Sin decimales: lo que importa es el orden de magnitud —si
 *  la foto es de hace cinco minutos se confía, si es de hace tres horas no. */
function antiguedad(desde: number): string {
  const min = Math.max(1, Math.round((Date.now() - desde) / 60000));
  if (min < 60) return `${min} min`;
  const h = Math.round(min / 60);
  return h < 24 ? `${h} h` : `${Math.round(h / 24)} d`;
}

function filtrar(
  referencias: Referencia[],
  consulta: string,
  categoria: string,
): Referencia[] {
  const tokens = consulta.trim().toLowerCase().split(/\s+/).filter(Boolean);
  return referencias.filter((r) => {
    if (categoria && categoria !== "Todo" && r.categoria !== categoria) return false;
    if (!tokens.length) return true;
    const texto = [r.referencia, r.nombre, r.color,
                   ...r.tallas.map((t) => t.sku),
                   ...r.tallas.map((t) => t.codigo_barras || "")]
      .join(" ").toLowerCase();
    return tokens.every((t) => texto.includes(t));
  });
}

/** Las tallas cuyo SKU —o el código impreso en la etiqueta, que no siempre es
 *  el mismo— es EXACTAMENTE lo leído. Se devuelven TODAS: si un código casa
 *  con dos prendas, agregar cualquiera sería adivinar con la clienta enfrente. */
function coincidencias(
  referencias: Referencia[],
  texto: string,
): { r: Referencia; t: Talla }[] {
  const casan: { r: Referencia; t: Talla }[] = [];
  for (const r of referencias) {
    for (const t of r.tallas) {
      if (t.sku.toUpperCase() === texto ||
          (t.codigo_barras || "").toUpperCase() === texto) {
        casan.push({ r, t });
      }
    }
  }
  return casan;
}

/**
 * Cuánto puede operar una caja sin hablar con el servidor.
 *
 * A las 4 h se avisa; a las 24 h no se deja cobrar más. No es capricho: cuanto
 * más tiempo pasa, más cosas se movieron a espaldas de esta caja —precios que
 * cambiaron, stock que se vendió en la otra, un turno que alguien cerró desde
 * el panel—. Un equipo desconectado una semana emitiendo tiquetes produce un
 * descuadre que después no se puede reconstruir.
 *
 * BLOQUEAR ES CARO Y AUN ASÍ ES LO CORRECTO: una caja parada se nota y se
 * arregla en el momento; una caja vendiendo con datos de la semana pasada no
 * se nota hasta el cierre contable.
 */
const HORAS_AVISO = 4;
const HORAS_BLOQUEO = 24;

export default function PaginaVenta() {
  const caja = useCajaDelEquipo();
  if (caja.estado.fase !== "lista") return <ElegirCaja caja={caja} />;
  // `key`: otra caja es otra tienda. Nada del estado de la anterior —el
  // turno, el carrito, el bloque de números— puede sobrevivir al cambio.
  return (
    <PantallaVenta key={caja.estado.caja} CAJA={caja.estado.caja}
                   onOtraCaja={caja.olvidar} />
  );
}

function PantallaVenta({ CAJA, onOtraCaja }: {
  CAJA: string;
  onOtraCaja: () => void;
}) {
  const [consulta, setConsulta] = useState("");
  const [categoria, setCategoria] = useState("Todo");
  const [categorias, setCategorias] = useState<string[]>([]);
  const [referencias, setReferencias] = useState<Referencia[]>([]);
  const [lineas, setLineas] = useState<LineaCarrito[]>([]);
  const [fase, setFase] = useState<Fase>("vendiendo");
  // Se llega desde un cambio recién hecho con `?saldo=SF-00012`: el cobro
  // abre con «Saldo a favor» y ese código. Se lee de la dirección a mano —
  // `useSearchParams` obligaría a envolver la página en un Suspense.
  const [saldoInicial, setSaldoInicial] = useState<string | undefined>();
  useEffect(() => {
    const c = new URLSearchParams(window.location.search).get("saldo");
    if (c) setSaldoInicial(c.trim().toUpperCase());
  }, []);
  const [ticket, setTicket] = useState<Ticket | null>(null);
  // Sólo se llena cuando la venta se cerró SIN RED: es la tirilla armada aquí,
  // porque la del servidor no se puede pedir.
  const [tirillaLocal, setTirillaLocal] = useState<TirillaDatos | null>(null);
  const [aviso, setAviso] = useState<string | null>(null);
  const [descontando, setDescontando] = useState<string | null>(null);
  const [cliente, setCliente] = useState<Cliente | null>(null);
  // LLEGA DEL CAMBIO CON LA CLIENTA YA PUESTA. El saldo es de ella y la venta
  // tiene que ir a su nombre: se busca por el saldo y entra sola, para que a
  // la cajera sólo le quede añadir la prenda nueva.
  useEffect(() => {
    if (!saldoInicial) return;
    let vigente = true;
    (async () => {
      try {
        const saldo = (await buscarSaldos(saldoInicial))
          .find((x) => x.codigo === saldoInicial);
        if (!saldo?.cliente_id || !saldo.documento) return;
        const duena = (await buscarClientes(saldo.documento))
          .find((c) => c.id === saldo.cliente_id);
        if (vigente && duena) setCliente((actual) => actual ?? duena);
      } catch {
        /* sin red: la cajera la pone a mano, como siempre */
      }
    })();
    return () => { vigente = false; };
  }, [saldoInicial]);
  // Guarda el DOCUMENTO ya tecleado, no un booleano: quien abre el alta
  // acaba de buscar y no encontrar, y volver a pedirle el número sería
  // hacerle teclear dos veces lo mismo delante de la clienta.
  const [creandoCliente, setCreandoCliente] = useState<string | null>(null);
  const [turno, setTurno] = useState<Turno | null>(null);
  // El siguiente número del bloque. En una `ref` y no en `useState` porque se
  // consume DENTRO de `cobrar`: con estado, dos cobros seguidos leerían el
  // mismo valor antes de que React repinte, y las dos ventas saldrían con el
  // mismo número.
  const siguienteNumero = useRef<number | null>(null);
  const bloque = useRef<{ prefijo: string; hasta: number; desde: number } | null>(null);
  const pidiendoBloque = useRef(false);
  // Quién es este equipo. Sin esto, dos tabletas en la misma caja reciben el
  // MISMO bloque vigente y numeran desde el mismo punto.
  const equipo = useRef<string | null>(null);
  // De cuándo es el catálogo que se está mostrando. `null` = del servidor,
  // recién traído. Con valor = es la copia local y hay que decirlo: el stock
  // que se ve es una foto, y ofrecer lo que ya se vendió en la otra caja es la
  // peor conversación posible en el mostrador.
  const [catalogoDe, setCatalogoDe] = useState<number | null>(null);
  // EL CATÁLOGO ENTERO, EN MEMORIA. Una lectura de la pistola se resuelve
  // aquí, sin ir al servidor: el viaje de ida y vuelta por cada prenda era un
  // segundo largo con la clienta enfrente (medido en Arrayanes el primer día).
  // Se refresca cada vez que el servidor devuelve el catálogo sin filtros.
  const catalogoCompleto = useRef<Referencia[] | null>(null);
  // Horas desde el último contacto con el servidor. No es «hay red»: la caja
  // puede cobrar sin conexión una hora sin problema; lo que no puede es
  // seguir haciéndolo tres días.
  const [horasSinContacto, setHorasSinContacto] = useState(0);
  const [cargandoTurno, setCargandoTurno] = useState(true);
  const [abriendo, setAbriendo] = useState(false);
  const [errorTurno, setErrorTurno] = useState<string | null>(null);
  const [contexto, setContexto] = useState<ContextoCaja | null>(null);
  // La caja del enlace no existe en el servidor. No es falta de red: insistir
  // no la va a crear, y el equipo tiene que poder elegir otra.
  const [cajaDesconocida, setCajaDesconocida] = useState(false);
  const { user } = useAuth();
  // ── Venta con envío a domicilio ──
  // Una venta es TODA de mostrador o TODA con envío (diseño, 2026-11-13): el
  // interruptor no se mueve con prendas en el carrito.
  const [conEnvio, setConEnvio] = useState(false);
  // La entrega vive aquí y no en el cobro: un fallo al cobrar devuelve al
  // carrito, y volver a teclear la dirección delante de la clienta no.
  const [entrega, setEntrega] = useState<Entrega>(ENTREGA_VACIA);
  const [buscandoEnLinea, setBuscandoEnLinea] = useState(false);
  const ventaId = useRef<string>(nuevoUlid());
  const buscadorRef = useRef<HTMLInputElement>(null);

  // La tienda y el inventario salen de la CAJA, en el servidor. Eran tres
  // variables sueltas que podían contradecirse y vender contra otro stock.
  const TIENDA = contexto?.tienda_id ?? "";
  const UBICACION = contexto?.ubicacion_id ?? "";
  const configurado = Boolean(CAJA);
  const SESION = turno?.sesion_id ?? "";
  const TOPE = Number(turno?.tope_descuento_pct ?? 0);
  const CAJERA = turno?.cajera_nombre ?? "";

  // Al entrar, reanudar el turno abierto de esta caja si lo hay.
  // La cola de sincronización vive mientras viva la pantalla: al volver la
  // red vacía sola lo que se cobró sin ella.
  useEffect(() => {
    // La cola no puede pedir números por su cuenta —sin red no hay a quién—
    // así que se le presta el numerador del bloque, para poder renumerar una
    // venta cuyo número resultó estar tomado.
    usarNumerador(() => tomarNumero());
    return arrancarCola();
  }, []);

  useEffect(() => {
    if (!configurado) return;
    let vigente = true;
    (async () => {
      try {
        // El id del equipo primero: reanudar sin decir quién es haría que una
        // segunda tableta se llevara el bloque de la primera.
        const id = await idDelEquipo(nuevoUlid);
        equipo.current = id;
        const [t, ctx] = await Promise.all([
          turnoActual(CAJA, {
            id, nombre: `${CAJA} · ${navigator.platform || "equipo"}`,
          }),
          contextoCaja(CAJA),
        ]);
        if (!vigente) return;
        setTurno(t);
        if (t) cargarBloque(t);
        setContexto(ctx);
        // Se guarda para poder ABRIR TURNO sin red. En el contexto viajan las
        // denominaciones y los medios de pago: sin ellos la pantalla de
        // apertura sale con cero filas que contar y el POS no vende.
        void guardarContexto(ctx);
      } catch (e) {
        // SIN RED SE TRABAJA CON LA COPIA. Antes esto pintaba «Failed to
        // fetch» —el mensaje del navegador, en inglés— y dejaba la pantalla
        // de apertura sin billetes que contar: la cajera no podía ni empezar.
        if (e instanceof ApiError && e.status === 404) {
          if (vigente) setCajaDesconocida(true);
          return;
        }
        const guardado = await leerContexto<ContextoCaja>();
        if (!vigente) return;
        // La copia sólo sirve si es DE ESTA CAJA: la de otra traería los
        // medios de pago y el encabezado de otra tienda.
        if (guardado && guardado.caja_id === CAJA) {
          setContexto(guardado);
          setErrorTurno(null);
        } else {
          setErrorTurno(
            "Este equipo no ha hablado con el servidor todavía y no hay copia "
            + "local. Conéctalo a internet una vez para poder trabajar sin red "
            + "después.");
        }
      } finally {
        if (vigente) setCargandoTurno(false);
      }
    })();
    return () => { vigente = false; };
  }, [configurado, CAJA]);

  async function abrir(
    conteo: Record<number, number>,
    justificacion: string,
  ) {
    // Sin contexto no se sabe de qué tienda es la caja, y abrir el turno a
    // ciegas lo anotaría en ninguna.
    if (!TIENDA) {
      setErrorTurno("Esta caja todavía no sabe de qué tienda es. Conecta el "
                    + "equipo a internet y vuelve a entrar.");
      return;
    }
    setAbriendo(true);
    setErrorTurno(null);
    try {
      const abierto = await abrirTurno({
        sesion_id: nuevoUlid(), tienda_id: TIENDA, caja_id: CAJA,
        conteo_apertura: conteo,
        ...(justificacion ? { base_justificacion: justificacion } : {}),
        ...(equipo.current
          ? {
              dispositivo_id: equipo.current,
              dispositivo_nombre: `${CAJA} · ${navigator.platform || "equipo"}`,
            }
          : {}),
      });
      setTurno(abierto);
      cargarBloque(abierto);
    } catch (e) {
      setErrorTurno(e instanceof Error ? e.message : "No se pudo abrir el turno.");
    } finally {
      setAbriendo(false);
    }
  }
  const hayDialogo = Boolean(descontando || creandoCliente !== null);

  const agregar = useCallback((r: Referencia, t: Talla) => {
    setLineas((prev) => {
      // Se suma a la línea de ese código que AÚN NO tiene color. Si la que
      // hay ya lo tiene (el Bazar), la prenda entra en una línea nueva para
      // que lleve el suyo: una skinny roja y otra verde, en la misma venta.
      const i = prev.findIndex((l) => l.sku === t.sku && !l.color);
      const yaVa = prev.filter((l) => l.sku === t.sku).reduce((n, l) => n + l.cantidad, 0);
      // De la tienda en línea no se vende más de lo que hay: no hay prenda en
      // la mano que desmienta al sistema. (El servidor lo vuelve a mirar.)
      if (r.precio_lista_centavos !== undefined && t.disponible <= yaVa) {
        setAviso(t.disponible <= 0
          ? `La talla ${t.talla} está agotada en la tienda en línea.`
          : `De la talla ${t.talla} sólo hay ${t.disponible} en la tienda en línea.`);
        return prev;
      }
      if (i >= 0) {
        const copia = [...prev];
        copia[i] = { ...copia[i], cantidad: copia[i].cantidad + 1 };
        return copia;
      }
      return [
        ...prev,
        {
          sku: t.sku,
          ...(prev.some((l) => l.sku === t.sku) ? { clave: `${t.sku}#${nuevoUlid()}` } : {}),
          descripcion: r.nombre,
          talla: t.talla,
          cantidad: 1,
          // El de LA TALLA, no el de la referencia: con el de la referencia
          // la T16 de la 12608-1 salía a $139.900 en vez de $149.900 y el
          // servidor rechazaba el cobro (2026-11-23).
          precioConIva: t.precio_con_iva_centavos || r.precio_con_iva_centavos,
          tasaIva: Number(t.tasa_iva ?? r.tasa_iva),
          disponible: t.disponible,
        },
      ];
    });
  }, []);

  // ── Catálogo ───────────────────────────────────────────────────────────
  // ── Catálogo de la tienda en línea (venta con envío) ───────────────────
  //
  // SÓLO CON RED Y SIN COPIA LOCAL: la existencia de la web cambia a cada
  // minuto, y vender desde una foto vieja es venderle a la clienta lo que
  // Melonn ya no tiene.
  useEffect(() => {
    if (!conEnvio || !TIENDA) return;
    let vigente = true;
    const q = consulta.trim();
    if (q.length < 2) {
      setReferencias([]);
      return;
    }
    const temporizador = setTimeout(async () => {
      setBuscandoEnLinea(true);
      try {
        const refs = comoReferencias(await catalogoEnLinea(TIENDA, q));
        if (!vigente) return;
        setReferencias(refs);
        // El lector también sirve aquí: un SKU exacto con existencia entra solo.
        const leido = q.toUpperCase();
        if (leido.length >= 6) {
          const casan = coincidencias(refs, leido).filter((c) => c.t.disponible > 0);
          if (casan.length === 1) {
            agregar(casan[0].r, casan[0].t);
            setConsulta("");
          }
        }
      } catch (e) {
        if (!vigente) return;
        setReferencias([]);
        setAviso(e instanceof TypeError
          ? "Sin conexión no se puede vender con envío: la existencia de la "
            + "tienda en línea sólo se sabe preguntando."
          : e instanceof Error ? e.message : "No se pudo consultar la tienda en línea.");
      } finally {
        if (vigente) setBuscandoEnLinea(false);
      }
    }, 350);
    return () => {
      vigente = false;
      clearTimeout(temporizador);
    };
  }, [conEnvio, consulta, TIENDA, agregar]);

  useEffect(() => {
    if (!configurado || !turno || !UBICACION || conEnvio) return;
    let vigente = true;
    const temporizador = setTimeout(async () => {
      // PRIMERO LO QUE YA ESTÁ EN LA CAJA. Si lo leído es exactamente una
      // prenda del catálogo en memoria, entra de una vez y no se le pregunta
      // nada al servidor. La venta se valida allá al cobrar, así que un stock
      // de hace unos minutos aquí no puede colar una venta que no se pueda
      // hacer.
      const enMemoria = catalogoCompleto.current;
      const leido = consulta.trim().toUpperCase();
      if (enMemoria && leido.length >= 6) {
        const casan = coincidencias(enMemoria, leido);
        if (casan.length === 1) {
          agregar(casan[0].r, casan[0].t);
          setConsulta("");
          return;
        }
      }
      // Y la búsqueda a mano se pinta ya con lo local; el servidor la
      // refresca debajo cuando conteste.
      if (enMemoria && consulta.trim()) {
        setReferencias(filtrar(enMemoria, consulta, categoria));
      }

      let d: { referencias: Referencia[]; categorias: string[] };
      try {
        d = await listarCatalogo(UBICACION, consulta.trim(), categoria);
        if (!vigente) return;
        setCatalogoDe(null);
        void marcarContacto().catch(() => {});
        setHorasSinContacto(0);
        // Se guarda la copia SIN filtros: es la que sirve cuando no hay red, y
        // guardar lo filtrado dejaría a la cajera viendo tres referencias
        // porque justo antes de la caída había buscado «falda».
        if (!consulta.trim() && (!categoria || categoria === "Todo")) {
          catalogoCompleto.current = d.referencias;
          void guardarCatalogo(d).catch(() => {});
        }
      } catch (e) {
        if (!vigente) return;
        // SIN RED: la copia local. Sin esto, recargar sin conexión deja la
        // rejilla vacía y la caja no puede ni empezar una venta.
        const local = await leerCatalogo<Referencia>();
        if (!local) {
          setAviso(e instanceof Error ? e.message : "No se pudo leer el catálogo.");
          return;
        }
        setCatalogoDe(local.guardado_en);
        catalogoCompleto.current = local.referencias;
        const ultimo = await ultimoContacto();
        setHorasSinContacto(ultimo ? (Date.now() - ultimo) / 3_600_000 : 0);
        d = { referencias: filtrar(local.referencias, consulta, categoria),
              categorias: local.categorias };
      }

      if (!vigente) return;
      {
        setCategorias(d.categorias);
        setReferencias(d.referencias);

        // Un escaneo no es una búsqueda: si lo tecleado es EXACTAMENTE un SKU
        // —o el código impreso en la etiqueta, que no siempre es el mismo— la
        // prenda entra sola. Ése es el camino de los 30 segundos.
        //
        // SE MIRAN TODAS LAS COINCIDENCIAS, no la primera: si un código casa
        // con el SKU de una prenda y con la etiqueta de otra, agregar
        // cualquiera de las dos sería adivinar con la clienta enfrente. En ese
        // caso no se agrega nada y quedan las dos a la vista para tocar.
        const texto = consulta.trim().toUpperCase();
        if (texto.length >= 6) {
          const casan = coincidencias(d.referencias, texto);
          if (casan.length === 1) {
            agregar(casan[0].r, casan[0].t);
            setConsulta("");
          }
        }
      }
    }, 120);
    return () => {
      vigente = false;
      clearTimeout(temporizador);
    };
  }, [consulta, categoria, configurado, turno, agregar, UBICACION, conEnvio]);

  /** Prender o apagar la venta con envío. Con prendas en el carrito no se
   *  puede (el botón está apagado); al cambiar, la búsqueda empieza limpia. */
  function cambiarModo(envio: boolean) {
    if (lineas.length) return;
    setConEnvio(envio);
    setConsulta("");
    setReferencias([]);
    setAviso(null);
    if (!envio) setEntrega(ENTREGA_VACIA);
  }

  // El foco vive en el buscador para que el lector escriba sin un clic — pero
  // lo SUELTA cuando hay un diálogo encima, o el motivo del descuento termina
  // apareciendo en la caja de búsqueda. (Me pasó.)
  useEffect(() => {
    if (hayDialogo || fase !== "vendiendo") return;
    // EL CAMPO SE BUSCA EN CADA PASADA, no una sola vez. Antes se leía la
    // `ref` al montar el efecto y se guardaba: cuando esta pantalla aparece
    // todavía NO hay buscador —está la de abrir turno—, así que lo que se
    // guardaba era `null`, y el intervalo seguía enfocando la nada el resto
    // del día. El foco nunca llegaba al buscador y la pistola escribía en el
    // vacío: había que tocar el campo antes de cada escaneo. El camino de los
    // 30 segundos llevaba roto desde que el turno se abre en pantalla.
    const enfocar = () => {
      const el = buscadorRef.current;
      if (!el) return;
      const activo = document.activeElement;
      if (activo?.tagName === "INPUT" || activo?.tagName === "TEXTAREA") return;
      if (activo?.closest?.("[role=dialog]")) return;
      el.focus();
    };
    enfocar();
    const t = setInterval(enfocar, 800);
    return () => clearInterval(t);
  }, [hayDialogo, fase]);

  // El color de la etiqueta (el Bazar): tocar el mismo color lo quita.
  const cambiarColor = (clave: string, color: string) =>
    setLineas((prev) => prev.map((l) => claveDe(l) !== clave ? l
      : { ...l, color: l.color === color ? undefined : color }));

  const cambiarCantidad = (clave: string, cantidad: number) =>
    setLineas((prev) =>
      cantidad <= 0
        ? prev.filter((l) => claveDe(l) !== clave)
        : prev.map((l) => (claveDe(l) === clave ? { ...l, cantidad } : l)),
    );

  // ── Descuentos ─────────────────────────────────────────────────────────
  //
  // YA NO HAY FIRMA DE TERCEROS. Aquí vivía el diálogo del PIN: por encima del
  // tope, un supervisor tecleaba cuatro dígitos y el descuento pasaba. Se
  // quitó por decisión del negocio — una sola credencial, correo y contraseña.
  //
  // El tope pasa a ser un NO, no un «pide permiso». Se avisa antes de que la
  // cajera se comprometa con la clienta, y se dice cuál es la salida: que
  // entre alguien con más tope. El servidor lo comprueba igual contra la base
  // (el tope ya no viaja en la petición), así que esto es cortesía, no la
  // barrera.
  function aplicarDescuento(clave: string, pct: number, motivo: string) {
    setDescontando(null);
    if (pct > TOPE) {
      setAviso(
        `Un descuento del ${pct}% supera tu tope (${TOPE}%). Para aplicarlo tiene que entrar alguien con un tope mayor.`,
      );
      return;
    }
    setAviso(null);
    setLineas((prev) =>
      prev.map((l) =>
        claveDe(l) === clave
          ? { ...l, descuentoPct: pct, descuentoMotivo: motivo, autorizadoPor: null }
          : l,
      ),
    );
  }

  // ── La promoción ───────────────────────────────────────────────────────
  // «La segunda a $1.000» se aplica SOLA sobre lo que hay en el carrito.
  // `lineas` sigue siendo lo que la cajera puso; `conPromo` es lo que se
  // cobra, se muestra y se manda.
  // CON ENVÍO NO HAY PROMOCIONES DE TIENDA: lleva el precio de la web de ese
  // día, y nada más (Sebastián, 2026-11-17). El servidor las rechaza igual.
  const conPromo = useMemo(
    () => conEnvio ? lineas : conPromocion(lineas, contexto?.promociones?.length
      ? contexto.promociones : contexto?.promocion),
    [conEnvio, lineas, contexto?.promociones, contexto?.promocion]);
  const regalo = useMemo(
    () => conEnvio ? null : regaloPendiente(conPromo, contexto?.promociones),
    [conEnvio, conPromo, contexto?.promociones]);

  // ── Totales ────────────────────────────────────────────────────────────
  const totales = useMemo(() => {
    let total = 0;
    let iva = 0;
    let descuento = 0;
    for (const l of conPromo) {
      const sub = l.precioConIva * l.cantidad;
      const desc = descuentoDeLinea(l);
      const totalLinea = sub - desc;
      total += totalLinea;
      descuento += desc;
      // El IVA se LEE de cada línea (INV-V12). Por línea y no del total de la
      // venta: con dos tarifas distintas, derivarlo del total haría que la
      // exenta también pagara.
      iva += ivaDe(totalLinea, l.tasaIva);
    }
    return { base: total - iva, iva, descuento, total };
  }, [conPromo]);

  /** `datafono` es un identificador; en el papel va «Tarjeta». Sin red no se
   *  puede consultar la tabla de medios, así que se traduce con lo que la
   *  pantalla de cobro ya conoce. */
  function nombreDelMedio(id: string): string {
    return ({ efectivo: "Efectivo", datafono: "Tarjeta",
              transferencia: "Transferencia" } as Record<string, string>)[id]
           ?? id;
  }

  // ── Numeración ─────────────────────────────────────────────────────────
  //
  // El dispositivo numera DENTRO de su bloque, sin preguntar. Es lo que va a
  // permitir vender sin red; hoy ya evita el choque que producía
  // `Date.now() % 100000`, que se repite cada 100 segundos.
  function cargarBloque(t: Turno) {
    bloque.current = { prefijo: t.prefijo, desde: t.consecutivo_desde,
                       hasta: t.consecutivo_hasta };
    siguienteNumero.current = t.consecutivo_siguiente;
  }

  /** Toma el siguiente número y pide bloque nuevo al 80 %. */
  function tomarNumero(): string {
    const b = bloque.current;
    const n = siguienteNumero.current;
    if (!b || n === null) throw new Error("Esta caja no tiene numeración asignada.");
    if (n > b.hasta) {
      throw new Error("Se acabaron los números de esta caja. Vuelve a abrir el turno.");
    }
    siguienteNumero.current = n + 1;

    const consumido = (n - b.desde) / Math.max(1, b.hasta - b.desde);
    if (consumido >= 0.8 && !pidiendoBloque.current) {
      pidiendoBloque.current = true;
      // Sin `await`: pedir el bloque siguiente no puede meterse en los 30
      // segundos de la venta en curso. Si falla, se reintenta en la próxima.
      arrendarBloque(CAJA, equipo.current ?? undefined)
        .then((nuevo) => {
          bloque.current = { prefijo: nuevo.prefijo, desde: nuevo.desde,
                             hasta: nuevo.hasta };
          siguienteNumero.current = nuevo.siguiente;
        })
        .catch(() => {})
        .finally(() => { pidiendoBloque.current = false; });
    }
    return `${b.prefijo}-${n}`;
  }

  // ── Cierre ─────────────────────────────────────────────────────────────
  //
  // ESCRITURA ANTICIPADA: la venta se guarda en disco ANTES de intentar
  // mandarla. Lo natural sería al revés —intentar, y encolar si falla— pero
  // eso la pierde en la única ventana que importa: el instante entre que la
  // clienta paga y el servidor responde. Si ahí se va la luz, con el orden
  // natural no queda rastro; con este, la venta está en disco y sale sola.
  async function cobrar(
    // `referencia` viaja hasta el cuerpo de la venta: es el número de
    // aprobación del datáfono, de Addi o del QR, y sin él ese cobro no se
    // puede cuadrar después contra el informe del proveedor.
    pagos: {
      medio_pago_id: string;
      monto_centavos: number;
      es_efectivo: boolean;
      referencia?: string;
    }[],
  ) {
    if (horasSinContacto >= HORAS_BLOQUEO) {
      setAviso(
        `Esta caja lleva ${Math.floor(horasSinContacto)} horas sin conectarse. `
        + "No se puede seguir cobrando sin sincronizar: el stock y los precios "
        + "que ves son de hace demasiado. Conecta el equipo a internet.",
      );
      // Devolver la fase, o el panel de cobro se queda en «CERRANDO…» con el
      // botón muerto y la cajera sin forma de salir ni de leer el motivo, que
      // se pinta en el carrito.
      setFase("vendiendo");
      return;
    }
    setAviso(null);
    const numero = tomarNumero();
    const cuerpo = {
      venta_id: ventaId.current,
      numero,
        tienda_id: TIENDA,
        caja_id: CAJA,
        sesion_id: SESION,
        ubicacion_id: UBICACION,
        cliente_id: cliente?.id ?? null,
        lineas: conPromo.map((l) => ({
          sku: l.sku,
          cantidad: l.cantidad,
          precio_unitario_centavos: l.precioConIva,
          tasa_iva: String(l.tasaIva),
          descripcion: `${l.descripcion} · Talla ${l.talla}`,
          ...(l.descuentoPct
            ? {
                descuento_porcentaje: String(l.descuentoPct),
                descuento_motivo: l.descuentoMotivo,
              }
            : {}),
          // Sólo la marca: cuánto se descuenta lo calcula el servidor.
          ...(l.promocionId ? { promocion_id: l.promocionId } : {}),
          ...(l.promocionId && l.color ? { color: l.color } : {}),
        })),
      pagos,
      ...(conEnvio ? {
        canal: "envio",
        entrega: {
          destinatario: entrega.destinatario.trim(),
          telefono: entrega.telefono.replace(/\D/g, "").slice(-10),
          direccion: entrega.direccion.trim(),
          complemento: entrega.complemento.trim(),
          ciudad: entrega.ciudad.trim(),
          departamento: entrega.departamento.trim(),
        },
      } : {}),
    };

    if (conEnvio) {
      // CON ENVÍO NO HAY VENTA SIN RED, NI COLA. La existencia y el precio
      // se comprueban en la web al cobrar; sin conexión no hay cómo. Y no se
      // deja en la cola local: si se mandara sola más tarde, la clienta ya se
      // habría ido creyendo que no se hizo. Reintentar es seguro: el mismo
      // `venta_id` no crea dos ventas.
      try {
        const t = await cerrarVenta(cuerpo);
        setTicket(t);
        setFase("cerrada");
      } catch (e) {
        setAviso(e instanceof TypeError
          ? "No hubo conexión para cerrar la venta con envío. Revisa internet "
            + "y vuelve a cobrar: si ya alcanzó a entrar, no se repite."
          : e instanceof SobreElTope ? e.mensaje
          : e instanceof Error ? e.message : "No se pudo cerrar la venta.");
        setFase("vendiendo");
      }
      return;
    }

    try {
      await encolar({
        venta_id: ventaId.current, numero, cuerpo,
        creada_en: Date.now(), intentos: 0, estado: "en_cola",
      });
    } catch {
      // Sin disco no hay red de seguridad. Se sigue igual —negarse a vender
      // sería peor— pero la cajera tiene que saber que esta venta no
      // sobrevive a un corte de luz.
      setAviso("Este equipo no puede guardar la venta localmente. Si se corta "
               + "la luz antes de que el servidor responda, se pierde.");
    }

    try {
      const t = await cerrarVenta(cuerpo);
      await confirmada(ventaId.current).catch(() => {});
      setTicket(t);
      setFase("cerrada");
    } catch (e) {
      // Un rechazo del servidor —tope, número repetido— NO es una venta
      // pendiente: no va a entrar por insistir. Se saca de la cola y se le
      // dice a la cajera, que todavía tiene a la clienta enfrente.
      const rechazada =
        e instanceof SobreElTope ||
        (e instanceof Error && !(e instanceof TypeError));
      if (rechazada) {
        await confirmada(ventaId.current).catch(() => {});
        setAviso(e instanceof SobreElTope ? e.mensaje
                 : e instanceof Error ? e.message : "No se pudo cerrar la venta.");
        setFase("vendiendo");
        return;
      }
      // Falló la RED. La venta ya está en disco y sale sola: no se pierde y
      // la clienta no tiene que esperar a que vuelva internet.
      //
      // Y queda MARCADA como hecha sin conexión. Es la única forma de saber,
      // al cuadrar el turno, cuáles se cobraron sin poder comprobar el stock —
      // que son justo las que pueden haber vendido algo que ya no estaba.
      const cuerpoOffline = { ...cuerpo, origen: "fuera_de_linea" };
      await encolar({
        venta_id: ventaId.current, numero, cuerpo: cuerpoOffline,
        creada_en: Date.now(), intentos: 1, estado: "en_cola",
      }).catch(() => {});
      void sincronizar();
      // Y el papel se arma aquí: pedírselo al servidor sin conexión sólo gasta
      // el tiempo del timeout y acaba igual, con la clienta esperando.
      if (contexto) {
        setTirillaLocal(armarTirillaLocal({
          contexto, numero, cajera: CAJERA, lineas: conPromo,
          pagos: pagos.map((p) => ({
            nombre: nombreDelMedio(p.medio_pago_id),
            monto_centavos: p.monto_centavos,
            referencia: p.referencia ?? null,
          })),
          clienteNombre: cliente ? cliente.nombre : null,
          clienteDocumento: cliente
            ? `${cliente.tipo_documento} ${cliente.numero_documento}`
            : null,
        }));
      }
      // EL VUELTO SE CALCULA AQUÍ, igual que con red. Estaba fijo en cero: sin
      // conexión la pantalla de venta cerrada no decía cuánto devolver —el
      // papel sí—, y es el número que la cajera mira con el billete en la mano.
      const entregado = pagos.reduce((a, p) => a + p.monto_centavos, 0);
      setTicket({
        venta_id: ventaId.current, numero,
        total_centavos: totales.total, pagado_centavos: entregado,
        vuelto_centavos: Math.max(0, entregado - totales.total),
        iva_centavos: totales.iva,
        descuento_centavos: totales.descuento,
        estado_fiscal: "pendiente", duplicada: false,
        pendiente_de_envio: true,
      });
      setFase("cerrada");
    }
  }

  function nuevaVenta() {
    setLineas([]);
    setTicket(null);
    setConsulta("");
    setAviso(null);
    setCliente(null);
    // El saldo con el que se llegó era para ESA venta: la siguiente empieza
    // limpia, y la dirección también, o una recarga lo volvería a traer.
    setSaldoInicial(undefined);
    if (window.location.search.includes("saldo=")) {
      window.history.replaceState(null, "", window.location.pathname);
    }
    setTirillaLocal(null);
    // El modo se queda: la vendedora de la feria suele hacer varias con envío
    // seguidas. La dirección, no: es de la clienta anterior.
    setEntrega(ENTREGA_VACIA);
    ventaId.current = nuevoUlid();
    setFase("vendiendo");
  }

  // Quien recibe casi siempre es la clienta: se propone su nombre y celular
  // al entrar a cobrar, si todavía no se escribió nada.
  useEffect(() => {
    if (fase !== "cobrando" || !conEnvio || !cliente) return;
    setEntrega((e) => ({
      ...e,
      destinatario: e.destinatario || cliente.nombre,
      telefono: e.telefono || (cliente.telefono ?? ""),
    }));
  }, [fase, conEnvio, cliente]);

  useEffect(() => {
    function alTeclado(e: KeyboardEvent) {
      if (e.key === "F4" && lineas.length && fase === "vendiendo") {
        e.preventDefault();
        setFase("cobrando");
      }
      if (e.key === "Escape" && fase === "cobrando") setFase("vendiendo");
      if (e.key === "Enter" && fase === "cerrada") nuevaVenta();
    }
    window.addEventListener("keydown", alTeclado);
    return () => window.removeEventListener("keydown", alTeclado);
  });

  if (cajaDesconocida) {
    return (
      <SinVender titulo={`No existe la caja «${CAJA}»`} onOtraCaja={onOtraCaja}>
        El enlace con que se abrió este equipo apunta a una caja que el
        servidor no conoce. Puede ser un enlace mal copiado o una caja dada de
        baja.
      </SinVender>
    );
  }

  if (cargandoTurno) {
    return (
      <div className="flex min-h-screen items-center justify-center">
        <p className="text-[13px]" style={{ color: "var(--pos-600)" }}>
          Buscando el turno de esta caja…
        </p>
      </div>
    );
  }

  // Sin ubicación la caja no sabe de qué stock descontar. Se dice ANTES de
  // abrir el turno: abrirlo y descubrirlo al buscar la primera prenda es
  // haber contado el cajón para nada.
  if (contexto && !contexto.ubicacion_id) {
    return (
      <SinVender titulo={`${contexto.tienda_nombre} no tiene inventario`}
                 onOtraCaja={onOtraCaja}>
        La tienda existe pero no tiene una ubicación de inventario, así que
        esta caja no sabe de qué stock descontar. Hay que crearla en el
        servidor antes de vender.
      </SinVender>
    );
  }

  // Sin turno abierto no se puede vender: toda venta pertenece a un turno
  // (INV-V8), y es lo que hace que el arqueo cuadre al final del día.
  if (!turno) {
    return (
      <AbrirTurno
        tienda={contexto?.tienda_nombre ?? TIENDA}
        caja={contexto?.caja_nombre ?? CAJA}
        cajera={user?.nombre ?? "…"}
        base={contexto?.base_caja_centavos ?? null}
        denominaciones={contexto?.denominaciones ?? []}
        ocupadoPor={null}
        abriendo={abriendo}
        error={errorTurno}
        onAbrir={abrir}
        onCambiarCaja={onOtraCaja}
      />
    );
  }

  if (fase === "cerrada" && ticket) {
    return (
      <TicketCerrado ticket={ticket} onNueva={nuevaVenta}
                     tirillaLocal={tirillaLocal} conEnvio={conEnvio} />
    );
  }

  const hoy = new Date().toLocaleDateString("es-CO", {
    weekday: "short",
    day: "numeric",
    month: "short",
    year: "numeric",
  });

  return (
    <div className="flex h-screen">
      <Rail cajera={CAJERA} />

      <div className="flex min-w-0 flex-1 flex-col">
        <header
          className="flex items-baseline justify-between border-b px-6 py-4"
          style={{ borderColor: "var(--pos-divider)" }}
        >
          <h1 className="titular text-[20px]">Venta</h1>
          <div className="flex items-center gap-3">
            {horasSinContacto >= HORAS_AVISO && (
              <span
                role="status"
                className={`pos-tag ${
                  horasSinContacto >= HORAS_BLOQUEO ? "pos-tag-acento" : "pos-tag-neutro"
                }`}
              >
                {horasSinContacto >= HORAS_BLOQUEO
                  ? "Sin sincronizar · no se puede cobrar"
                  : `${Math.floor(horasSinContacto)} h sin sincronizar`}
              </span>
            )}
            {catalogoDe !== null && (
              // El stock de aquí es de hace un rato. Decir CUÁNTO es lo que
              // permite a la cajera decidir si confía o va a mirar la percha.
              <span
                role="status"
                className="border border-[var(--pos-800)]/30 rounded-[var(--pos-r-sm)] bg-[var(--pos-800)]/10 px-2.5 py-1 text-[12px] text-[var(--pos-900)]"
                title="Sin conexión: el stock puede haber cambiado"
              >
                Stock de hace {antiguedad(catalogoDe)}
              </span>
            )}
            {regalo && (
              // La pañoleta es una prenda de la percha: si no se escanea, no
              // sale del inventario y la clienta se va sin ella.
              <span role="status" className="pos-tag pos-tag-acento">
                {regalo.nombre} · escanea la {regalo.referencias[0]}
              </span>
            )}
            <EstadoConexion />
            <p className="text-[12px]" style={{ color: "var(--pos-600)" }}>
              {contexto?.tienda_nombre ?? TIENDA} · {CAJERA} · {hoy}
            </p>
            {/* LA CAJA, A LA VISTA Y CAMBIABLE. Era texto gris de 12px entre
                la tienda y la fecha: en Florida los dos computadores fueron
                «Caja 1» una semana entera y nadie lo vio. Con prendas en el
                carrito no se cambia —se perderían—. */}
            <button
              type="button"
              onClick={onOtraCaja}
              disabled={lineas.length > 0}
              title={lineas.length > 0
                ? "Termina o vacía la venta antes de cambiar de caja"
                : "Cambiar la caja de este computador"}
              className="pos-tag pos-tag-neutro text-[13px] font-semibold disabled:opacity-60"
            >
              {contexto?.caja_nombre ?? CAJA} · Cambiar
            </button>
          </div>
        </header>

        {(turno.otros_equipos ?? 0) > 0 && (
          <div
            role="alert"
            className="flex items-center justify-between gap-4 border-b px-6 py-3 text-[14px]"
            style={{
              borderColor: "var(--pos-divider)",
              background: "var(--pos-100)",
              color: "var(--pos-900)",
            }}
          >
            <span>
              <b>Otro computador también está vendiendo como {contexto?.caja_nombre ?? CAJA}</b>{" "}
              en este turno: sus ventas y las de este caen en el mismo arqueo.
              Si este computador es otra caja, cámbiala.
            </span>
            <button
              type="button"
              onClick={onOtraCaja}
              disabled={lineas.length > 0}
              className="pos-btn pos-btn-sec h-10 shrink-0 px-4 text-[14px] disabled:opacity-60"
            >
              Cambiar de caja
            </button>
          </div>
        )}

        {/* Las columnas viven en pos.css: llevan media query, y una pista
            `minmax(0, …)` — no `1fr` a secas, que no baja de su contenido
            min-content y hacía desbordar las tarjetas. */}
        <div className="pos-cuerpo min-h-0 flex-1">
          <section className="flex min-w-0 flex-col gap-3 overflow-hidden p-6">
            {contexto?.vende_con_envio && (
              <InterruptorEnvio
                activo={conEnvio}
                bloqueado={lineas.length > 0}
                onCambiar={cambiarModo}
              />
            )}
            <div className="pos-input flex h-11 items-center gap-2.5 px-3">
              <LupaIcono />
              <input
                ref={buscadorRef}
                value={consulta}
                onChange={(e) => setConsulta(corregirEscaneo(e.target.value))}
                placeholder={conEnvio
                  ? "Buscar en la tienda en línea: nombre o referencia"
                  : "Buscar por nombre o referencia"}
                aria-label={conEnvio ? "Buscar en la tienda en línea" : "Buscar producto"}
                autoComplete="off"
                spellCheck={false}
                // `h-full`: la caja se ve de 44px pero el input medía 22 y el
                // resto era relleno del contenedor. Tocar el borde superior no
                // enfocaba nada — un control que parece más grande de lo que
                // responde es peor que uno pequeño y honesto.
                className="h-full w-full bg-transparent text-[14px] outline-none placeholder:text-[var(--pos-muted)]"
              />
            </div>

            {!conEnvio && <div className="flex flex-wrap gap-2">
              {["Todo", ...categorias].map((c) => {
                const activo = categoria === c;
                return (
                  // PÍLDORA y en caja normal (v2). Antes eran rectángulos de
                  // esquina 12 con el texto en versalitas: a 11px y todo en
                  // mayúsculas, «CHAQUETAS» y «FALDAS» se distinguen por la
                  // silueta del bloque, no por la palabra. En caja normal se
                  // leen de un vistazo, que es lo único que se hace con ellas.
                  //
                  // El estado activo no se rellena de negro: tinte + borde de
                  // acento. Con cinco chips en fila, uno negro pesa más que el
                  // catálogo que hay debajo.
                  <button
                    key={c}
                    onClick={() => setCategoria(c)}
                    aria-pressed={activo}
                    className="h-11 rounded-[var(--pos-r-pill)] border px-4 text-[14px] font-medium transition-colors"
                    style={{
                      borderColor: activo ? "var(--pos-accent)" : "var(--pos-divider)",
                      background: activo ? "var(--pos-100)" : "var(--pos-surface)",
                      color: activo ? "var(--pos-800)" : "var(--pos-700)",
                    }}
                  >
                    {c}
                  </button>
                );
              })}
            </div>}

            <RejillaReferencias
              referencias={referencias}
              onElegir={agregar}
              enLinea={conEnvio}
              vacio={!conEnvio ? undefined
                : buscandoEnLinea ? "Buscando en la tienda en línea…"
                : consulta.trim().length < 2
                  ? "Escribe el nombre o la referencia de la prenda (al menos 2 letras)."
                  : "No está en la tienda en línea."}
            />
          </section>

          <aside className="min-h-0 p-6 pl-0">
            <Panel
              className="flex h-full flex-col p-4"
              style={{ background: "var(--pos-surface)" }}
            >
              {fase === "cobrando" ? (
                <PanelCobro
                  total={totales.total}
                  medios={contexto?.medios_pago ?? []}
                  emiteFactura={Boolean(contexto?.tiene_resolucion)}
                  saldoInicial={saldoInicial}
                  clienteId={cliente?.id ?? null}
                  entrega={conEnvio ? entrega : null}
                  onEntrega={setEntrega}
                  onCancelar={() => setFase("vendiendo")}
                  onConfirmar={cobrar}
                />
              ) : (
                <CarritoPanel
                  lineas={conPromo}
                  totales={totales}
                  aviso={aviso}
                  onCantidad={cambiarCantidad}
                  onDescuento={setDescontando}
                  colores={conEnvio ? [] : coloresDe(promoDeColores(contexto?.promociones))}
                  onColor={cambiarColor}
                  onCobrar={() => setFase("cobrando")}
                  cliente={cliente}
                  onAsignarCliente={setCliente}
                  onQuitarCliente={() => setCliente(null)}
                  onCrearCliente={setCreandoCliente}
                />
              )}
            </Panel>
          </aside>
        </div>
      </div>

      {creandoCliente !== null && (
        <DialogoCliente
          documentoInicial={creandoCliente}
          onCerrar={() => setCreandoCliente(null)}
          onAsignar={(c) => {
            setCliente(c);
            setCreandoCliente(null);
          }}
        />
      )}

      {descontando && (
        <DialogoDescuento
          sku={lineas.find((l) => claveDe(l) === descontando)?.sku ?? descontando}
          base={
            (lineas.find((l) => claveDe(l) === descontando)?.precioConIva ?? 0) *
            (lineas.find((l) => claveDe(l) === descontando)?.cantidad ?? 1)
          }
          tope={TOPE}
          onCancelar={() => setDescontando(null)}
          onAplicar={(pct, motivo) => aplicarDescuento(descontando, pct, motivo)}
        />
      )}
    </div>
  );
}

/** Esta caja no puede vender, dicho con la salida a la vista: quedarse con
 *  un equipo que apunta a una caja inservible no puede requerir soporte. */
function SinVender({ titulo, children, onOtraCaja }: {
  titulo: string;
  children: React.ReactNode;
  onOtraCaja: () => void;
}) {
  return (
    <div className="flex min-h-screen items-center justify-center p-8">
      <Panel className="max-w-lg p-6" style={{ background: "var(--pos-surface)" }}>
        <p className="titular text-[18px]">{titulo}</p>
        <p className="mt-3 text-[14px]" style={{ color: "var(--pos-700)" }}>
          {children}
        </p>
        <button
          type="button"
          onClick={onOtraCaja}
          className="pos-btn pos-btn-sec mt-5 h-12 px-4 text-[15px]"
        >
          Elegir otra caja
        </button>
      </Panel>
    </div>
  );
}

/** «Con envío a domicilio». Grande y con texto, no un interruptor de
 *  sistema: es la decisión que cambia de dónde sale la prenda, quién la
 *  despacha y qué se le promete a la clienta. */
function InterruptorEnvio({ activo, bloqueado, onCambiar }: {
  activo: boolean;
  bloqueado: boolean;
  onCambiar: (envio: boolean) => void;
}) {
  return (
    <div className="flex flex-wrap items-center gap-3">
      <div role="radiogroup" aria-label="Tipo de venta"
           className="inline-flex rounded-[var(--pos-r-pill)] border border-[var(--pos-divider)] bg-[var(--pos-surface)] p-1">
        {[
          { valor: false, texto: "En la tienda" },
          { valor: true, texto: "Con envío a domicilio" },
        ].map((o) => (
          <button
            key={o.texto}
            type="button"
            role="radio"
            aria-checked={activo === o.valor}
            disabled={bloqueado && activo !== o.valor}
            onClick={() => onCambiar(o.valor)}
            className="h-11 rounded-[var(--pos-r-pill)] px-4 text-[14px] font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50"
            style={activo === o.valor
              ? { background: "var(--pos-accent)", color: "var(--pos-surface)" }
              : { color: "var(--pos-700)" }}
          >
            {o.texto}
          </button>
        ))}
      </div>
      <p className="text-[12px] leading-snug" style={{ color: "var(--pos-600)" }}>
        {bloqueado
          ? "Una venta es toda en la tienda o toda con envío: vacía el carrito para cambiar."
          : activo
            ? "Se vende lo de la tienda en línea, al precio de la web, y lo despacha Melonn sin costo de envío."
            : null}
      </p>
    </div>
  );
}

function LupaIcono() {
  return (
    <svg
      width="18"
      height="18"
      viewBox="0 0 24 24"
      fill="none"
      stroke="var(--pos-muted)"
      strokeWidth={1.5}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden
    >
      <circle cx="11" cy="11" r="8" />
      <path d="m21 21-4.3-4.3" />
    </svg>
  );
}
