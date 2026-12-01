from datetime import date, datetime
from calendar import monthrange
from math import isfinite
from typing import Optional, Dict, Any, List, Tuple
from fastapi import HTTPException
from sqlmodel import Session
from app.db import iniciar_escritura
from app.model.models import Contrato, HistorialAumento, HistorialAumentoUpdate, RegistroMensual, RegistroMensualRead
from app.crud import historial_aumentos as crud_historial
from app.crud import registros as crud_registros

import httpx

BCRA_ICL_URL = "https://api.bcra.gob.ar/estadisticas/v4.0/Monetarias/40"


def get_mes_actual():
    hoy = date.today()
    return hoy.year, hoy.month


def _ultimo_dia_mes(anio: int, mes: int) -> date:
    return date(anio, mes, monthrange(anio, mes)[1])


def _fetch_icl_bcra(fecha_desde: date, fecha_hasta: date) -> Tuple[Optional[List[Dict]], Optional[str]]:
    """
    Consulta el ICL (variable 40) a la API del BCRA.
    Retorna (detalle_list, error_msg).
    """
    try:
        params = {
            "Desde": fecha_desde.strftime("%Y-%m-%d"),
            "Hasta": fecha_hasta.strftime("%Y-%m-%d"),
        }
        response = httpx.get(
            BCRA_ICL_URL,
            params=params,
            timeout=10,
            verify=False,
        )
        if response.status_code != 200:
            return None, f"BCRA API devolvió status {response.status_code}"
        data = response.json()
        results = data.get("results", [])
        if not results:
            return [], None
        detalle = results[0].get("detalle", [])
        return detalle, None
    except Exception as exc:
        return None, str(exc)


def _valor_icl_para_fecha(detalle: List[Dict], target_date: date) -> Optional[float]:
    """Obtiene el valor ICL para una fecha exacta del detalle."""
    target_str = target_date.strftime("%Y-%m-%d")
    for item in detalle:
        if (item.get("fecha") or "")[:10] == target_str:
            try:
                valor = float(item["valor"])
            except (KeyError, TypeError, ValueError):
                return None
            return valor if isfinite(valor) else None
    return None


def _ultima_fecha_disponible_icl(detalle: List[Dict]) -> Optional[date]:
    """Devuelve la última fecha publicada en el detalle del BCRA."""
    if not detalle:
        return None
    try:
        fechas = [date.fromisoformat(item["fecha"][:10])
                  for item in detalle if item.get("fecha")]
        return max(fechas) if fechas else None
    except Exception:
        return None


def _calcular_icl_aumento(
    contrato: Contrato,
    base_anio: int,
    base_mes: int,
    proximo_anio: int,
    proximo_mes: int,
) -> Dict[str, Any]:
    """
    Calcula el factor de aumento ICL para el período que finaliza justo antes
    de que entre en vigencia el nuevo valor.

    Regla de negocio:
    ─────────────────────────────────────────────────────────────────────
    El período a consultar en la API del BCRA es exactamente el tramo que
    transcurre desde la base del último aumento hasta el día anterior al
    inicio del nuevo período de vigencia:

      · desde  = 1º día del mes base  (ej. 01/03/2026)
      · hasta  = último día del mes anterior al nuevo período (ej. 30/06/2026)

    El ICL inicial es el valor publicado el día 'desde'.
    El ICL final   es el valor publicado el día 'hasta'.

    Fórmula:
      Coeficiente  = ICL_final / ICL_inicial
      Nuevo alquiler = Alquiler_actual × Coeficiente

    Si la API todavía no publicó el valor para 'hasta', se devuelve un
    estado pendiente indicando la última fecha disponible y los días
    aproximados que faltan para completar el período.
    ─────────────────────────────────────────────────────────────────────
    """
    # El período a consultar termina el último día del mes anterior al inicio de vigencia
    if proximo_mes == 1:
        fin_periodo_anio = proximo_anio - 1
        fin_periodo_mes = 12
    else:
        fin_periodo_anio = proximo_anio
        fin_periodo_mes = proximo_mes - 1

    fecha_desde = date(base_anio, base_mes, 1)
    fecha_hasta = _ultimo_dia_mes(fin_periodo_anio, fin_periodo_mes)

    hoy = date.today()

    # Consultar el período objetivo completo. El BCRA puede publicar
    # algunos días por adelantado respecto a la fecha del sistema.
    detalle, error = _fetch_icl_bcra(fecha_desde, fecha_hasta)

    if error or detalle is None:
        return {
            "icl_pendiente": True,
            "icl_error": error or "Sin datos del BCRA",
            "ultima_fecha_disponible_bcra": None,
            "dias_faltantes": None,
        }

    ultima_disponible = _ultima_fecha_disponible_icl(detalle)

    # Verificar si ya está disponible el valor para fecha_hasta
    if fecha_hasta > hoy or _valor_icl_para_fecha(detalle, fecha_hasta) is None:
        dias_faltantes = (fecha_hasta - (ultima_disponible or hoy)
                          ).days if ultima_disponible else None
        return {
            "icl_pendiente": True,
            "icl_error": None,
            "ultima_fecha_disponible_bcra": ultima_disponible.isoformat() if ultima_disponible else None,
            "dias_faltantes": max(dias_faltantes, 0) if dias_faltantes is not None else None,
        }

    # Valor inicial: si no tenemos exactamente fecha_desde, tomar el primer valor disponible
    icl_inicial = _valor_icl_para_fecha(detalle, fecha_desde)
    if icl_inicial is None:
        try:
            sorted_detalle = sorted(detalle, key=lambda x: x.get("fecha", ""))
            icl_inicial = float(
                sorted_detalle[0]["valor"]) if sorted_detalle else None
        except Exception:
            icl_inicial = None

    icl_final = _valor_icl_para_fecha(detalle, fecha_hasta)

    if icl_inicial is None or icl_final is None or not isfinite(icl_inicial) or icl_inicial == 0:
        return {
            "icl_pendiente": True,
            "icl_error": "No se encontraron valores ICL para las fechas requeridas",
            "ultima_fecha_disponible_bcra": ultima_disponible.isoformat() if ultima_disponible else None,
            "dias_faltantes": None,
        }

    coeficiente = round(icl_final / icl_inicial, 6)
    porcentaje = round((coeficiente - 1) * 100, 2)
    alquiler_nuevo = round(contrato.alquiler_base_actual * coeficiente)
    expensa_nueva = (
        round(contrato.expensa_base_actual * coeficiente)
        if contrato.cobra_expensa and contrato.expensa_base_actual is not None
        else None
    )

    return {
        "icl_pendiente": False,
        "icl_error": None,
        "ultima_fecha_disponible_bcra": ultima_disponible.isoformat() if ultima_disponible else None,
        "dias_faltantes": 0,
        "icl_inicial": icl_inicial,
        "icl_final": icl_final,
        "fecha_icl_inicial": fecha_desde.isoformat(),
        "fecha_icl_final": fecha_hasta.isoformat(),
        "icl_coeficiente": coeficiente,
        "porcentaje": porcentaje,
        "alquiler_nuevo": alquiler_nuevo,
        "expensa_nueva": expensa_nueva,
        "expensa_actual": contrato.expensa_base_actual,
    }



def mes_de(fecha: date) -> date:
    return fecha.replace(day=1)


def sumar_meses(periodo: date, cantidad: int) -> date:
    anio, mes = divmod(periodo.year * 12 + periodo.month - 1 + cantidad, 12)
    return date(anio, mes + 1, 1)


def meses_entre(inicio: date, fin: date) -> int:
    return (fin.year - inicio.year) * 12 + fin.month - inicio.month


def mes_actual() -> date:
    return date(*get_mes_actual(), 1)


def periodo_de(fila) -> date:
    return date(fila.anio, fila.mes, 1)


def referencia_sistema(contrato: Contrato) -> Optional[date]:
    if contrato.ultimo_aumento_anio is not None and contrato.ultimo_aumento_mes is not None:
        return date(contrato.ultimo_aumento_anio, contrato.ultimo_aumento_mes, 1)
    return None


def periodo_base(contrato: Contrato) -> date:
    return mes_de(
        contrato.periodo_ultimo_aumento_debido or contrato.fecha_ultimo_aumento
        or contrato.periodo_base_recuperado or referencia_sistema(contrato) or contrato.fecha_inicio
    )


def proximo_periodo(contrato: Contrato) -> Optional[date]:
    intervalo = contrato.periodicidad_aumento_meses
    if contrato.tipo_aumento == "SIN_AUMENTO" or intervalo <= 0:
        return None
    if contrato.tipo_aumento == "MANUAL" and contrato.porcentaje_aumento <= 0:
        return None
    proximo = sumar_meses(periodo_base(contrato), intervalo)
    limite = contrato.periodo_calendario_procesado if contrato.periodo_ultimo_aumento_debido else None
    if limite and proximo <= limite:
        proximo = sumar_meses(proximo, (meses_entre(proximo, limite) // intervalo + 1) * intervalo)
    return proximo


CAMPOS_FECHA_REFERENCIA = (
    "fecha_ultimo_aumento", "periodo_base_recuperado",
    "periodo_ultimo_aumento_debido", "periodo_calendario_procesado",
)
CAMPOS_REFERENCIA = (
    *CAMPOS_FECHA_REFERENCIA, "ultimo_aumento_anio", "ultimo_aumento_mes",
    "origen_alquiler_id", "origen_expensa_id",
)


def guardar_referencia(contrato: Contrato) -> dict:
    valores = {}
    for campo in CAMPOS_REFERENCIA:
        valor = getattr(contrato, campo)
        valores[campo] = valor.isoformat() if valor is not None and campo in CAMPOS_FECHA_REFERENCIA else valor
    return valores


def restaurar_referencia(contrato: Contrato, valores: dict):
    for campo in CAMPOS_REFERENCIA:
        valor = valores.get(campo)
        setattr(contrato, campo, date.fromisoformat(valor) if valor and campo in CAMPOS_FECHA_REFERENCIA else valor)


def contrato_vigente_para_mes(contrato: Contrato, anio: int, mes: int) -> bool:
    return mes_de(contrato.fecha_inicio) <= date(anio, mes, 1) <= mes_de(contrato.fecha_fin)


def contrato_preparable(contrato: Contrato, periodo: date) -> bool:
    return (
        contrato.estado == "activo" and contrato.fecha_inicio <= date.today()
        and periodo <= mes_actual() and contrato_vigente_para_mes(contrato, periodo.year, periodo.month)
    )


def registro_operable(contrato: Contrato, registro: RegistroMensual) -> bool:
    return (
        contrato.fecha_inicio <= date.today() and periodo_de(registro) <= mes_actual()
        and contrato_vigente_para_mes(contrato, registro.anio, registro.mes)
    )


def corresponde_aumento(contrato: Contrato, anio: int, mes: int) -> bool:
    periodo = date(anio, mes, 1)
    debido = proximo_periodo(contrato)
    return debido is not None and debido <= periodo and contrato_preparable(contrato, periodo)


def total_efectivo_registro(registro: RegistroMensual) -> int:
    alquiler = registro.alquiler_override if registro.alquiler_override is not None else registro.alquiler_calculado
    expensa = registro.expensa_override if registro.expensa_override is not None else registro.expensa_calculada
    conceptos = (
        expensa if registro.cobra_expensa is not False else None,
        registro.agua if registro.cobra_agua is not False else None,
        registro.luz if registro.cobra_luz is not False else None,
        registro.impuesto,
    )
    return alquiler + sum(valor for valor in conceptos if valor is not None)


def cobra_servicio(contrato: Contrato, registro: RegistroMensual, servicio: str) -> bool:
    bandera = getattr(registro, f"cobra_{servicio}")
    if bandera is not None:
        return bandera
    if getattr(registro, servicio) is not None:
        return True
    return not registro.pagado and periodo_de(registro) == mes_actual() and getattr(contrato, f"cobra_{servicio}")


def servicio_editable(contrato: Contrato, registro: RegistroMensual, servicio: str) -> bool:
    bandera = f"cobra_{servicio}"
    return cobra_servicio(contrato, registro, servicio) or (
        getattr(registro, bandera) is None and getattr(contrato, bandera)
    )


def calcular_estado_servicios(contrato: Contrato, registro: RegistroMensual) -> str:
    pendientes = any(
        cobra_servicio(contrato, registro, servicio) and getattr(registro, servicio) is None
        for servicio in ("agua", "luz")
    )
    return "Pendiente" if pendientes else "OK"


def vista_registro(contrato: Contrato, registro: RegistroMensual) -> RegistroMensualRead:
    vista = RegistroMensualRead.model_validate(registro)
    vista.cobra_agua = cobra_servicio(contrato, registro, "agua")
    vista.cobra_luz = cobra_servicio(contrato, registro, "luz")
    if vista.cobra_expensa is None:
        vista.cobra_expensa = (
            vista.expensa_override is not None or vista.expensa_calculada is not None
            or (not registro.pagado and periodo_de(registro) == mes_actual() and contrato.cobra_expensa)
        )
    return vista


class _ConsultaICL(Exception):
    def __init__(self, contrato: Contrato, base: date, debido: date):
        self.contrato = contrato
        self.base = base
        self.debido = debido


def operacion_mensual(session: Session, operacion):
    """Repite la planificación con los índices obtenidos fuera de la transacción."""
    datos = {}
    for _ in range(4):
        iniciar_escritura(session)
        try:
            resultado = operacion(datos)
            session.commit()
            return resultado
        except _ConsultaICL as consulta:
            session.rollback()
            base, debido = consulta.base, consulta.debido
            datos[base, debido] = _calcular_icl_aumento(
                consulta.contrato, base.year, base.month, debido.year, debido.month
            )
        except Exception:
            session.rollback()
            raise
    raise HTTPException(status_code=409, detail="El contrato cambió durante la consulta del ICL. Volvé a intentar.")


def crear_propuesta(
    contrato: Contrato, efectivo: date, debido: Optional[date], datos: dict, *, referencia: Optional[dict]
) -> Tuple[Optional[HistorialAumento], bool]:
    icl = None
    if contrato.tipo_aumento == "ICL":
        if debido is None:
            raise HTTPException(status_code=409, detail="Falta el período contractual del ICL.")
        base = sumar_meses(debido, -contrato.periodicidad_aumento_meses)
        if (base, debido) not in datos:
            raise _ConsultaICL(Contrato.model_validate(contrato.model_dump(exclude={'archivo_blob'})), base, debido)
        icl = datos[base, debido]
        if icl["icl_pendiente"]:
            return None, True
        factor = icl["icl_coeficiente"]
    else:
        factor = 1 + contrato.porcentaje_aumento / 100
    anterior = contrato.alquiler_base_actual
    expensa = contrato.expensa_base_actual if contrato.cobra_expensa else None
    propuesto = round(anterior * factor)
    expensa_propuesta = round(expensa * factor) if expensa is not None else None
    if propuesto < anterior or (expensa_propuesta is not None and expensa_propuesta < expensa):
        return None, False
    porcentaje = (factor - 1) * 100 if icl else contrato.porcentaje_aumento
    porcentaje_expensa = porcentaje if expensa_propuesta is not None else None
    return HistorialAumento(
        id_contratos=contrato.id_contratos, anio=efectivo.year, mes=efectivo.month,
        tipo_aumento=contrato.tipo_aumento, periodo_debido=debido, referencia_previa=referencia,
        alquiler_anterior=anterior, alquiler_propuesto=propuesto, alquiler_aplicado=propuesto,
        porcentaje_alquiler_propuesto=porcentaje, porcentaje_alquiler_aplicado=porcentaje,
        expensa_anterior=expensa, expensa_propuesta=expensa_propuesta, expensa_aplicada=expensa_propuesta,
        porcentaje_expensa_propuesto=porcentaje_expensa, porcentaje_expensa_aplicado=porcentaje_expensa,
        ajuste_manual_alquiler=False, ajuste_manual_expensa=False,
        coeficiente_icl=icl["icl_coeficiente"] if icl else None,
        icl_inicial=icl["icl_inicial"] if icl else None,
        icl_final=icl["icl_final"] if icl else None,
        fecha_icl_inicial=date.fromisoformat(icl["fecha_icl_inicial"]) if icl else None,
        fecha_icl_final=date.fromisoformat(icl["fecha_icl_final"]) if icl else None,
    ), False


def aplicar_propuesta(session: Session, contrato: Contrato, historial: HistorialAumento, procesado: date):
    session.add(historial)
    session.flush()
    contrato.alquiler_base_actual = historial.alquiler_aplicado
    contrato.origen_alquiler_id = historial.id_historial_aumentos
    if historial.expensa_aplicada is not None:
        contrato.expensa_base_actual = historial.expensa_aplicada
        contrato.origen_expensa_id = historial.id_historial_aumentos
    contrato.fecha_ultimo_aumento = periodo_de(historial)
    contrato.ultimo_aumento_anio, contrato.ultimo_aumento_mes = historial.anio, historial.mes
    contrato.periodo_ultimo_aumento_debido = historial.periodo_debido
    contrato.periodo_calendario_procesado = procesado if historial.periodo_debido else None
    session.add(contrato)


def _registro_del_mes(session: Session, contrato: Contrato, periodo: date) -> RegistroMensual:
    registro = crud_registros.get_registro(session, contrato.id_contratos, periodo.year, periodo.month)
    if registro is not None:
        return registro
    registro = RegistroMensual(
        id_contratos=contrato.id_contratos, anio=periodo.year, mes=periodo.month,
        alquiler_calculado=contrato.alquiler_base_actual,
        expensa_calculada=contrato.expensa_base_actual if contrato.cobra_expensa else None,
        cobra_expensa=contrato.cobra_expensa, cobra_agua=contrato.cobra_agua, cobra_luz=contrato.cobra_luz,
        origen_alquiler_id=contrato.origen_alquiler_id, origen_expensa_id=contrato.origen_expensa_id,
        impuesto=contrato.impuesto_fijo, total=0,
    )
    registro.total = total_efectivo_registro(registro)
    session.add(registro)
    return registro


def preparar_aumento(session: Session, contrato: Contrato, periodo: date, datos: dict) -> Optional[float]:
    reintento = contrato.periodo_recalculo_efectivo
    efectivo = reintento or periodo
    debido = contrato.periodo_recalculo_debido or proximo_periodo(contrato)
    if debido is None or debido > efectivo or not contrato_preparable(contrato, efectivo):
        return None
    registro = crud_registros.get_registro(session, contrato.id_contratos, efectivo.year, efectivo.month)
    if (registro and registro.pagado) or crud_historial.get_by_contrato_periodo(
        session, contrato.id_contratos, efectivo.year, efectivo.month
    ):
        return None
    if reintento and registro is None:
        raise HTTPException(status_code=409, detail="Falta el registro mensual pendiente de recalcular con ICL.")
    historial, esperar = crear_propuesta(contrato, efectivo, debido, datos, referencia=guardar_referencia(contrato))
    if esperar:
        return None
    if contrato.periodo_recalculo_debido:
        contrato.periodo_recalculo_debido = contrato.periodo_recalculo_efectivo = None
    if historial is None:
        return None
    origen_alquiler, origen_expensa = contrato.origen_alquiler_id, contrato.origen_expensa_id
    alquiler_anterior, expensa_anterior = contrato.alquiler_base_actual, contrato.expensa_base_actual
    aplicar_propuesta(session, contrato, historial, max(efectivo, periodo))
    registro = registro or _registro_del_mes(session, contrato, efectivo)
    registro.alquiler_calculado = historial.alquiler_aplicado
    registro.origen_alquiler_id = historial.id_historial_aumentos
    if historial.expensa_aplicada is not None and registro.cobra_expensa is not False:
        registro.expensa_calculada = historial.expensa_aplicada
        registro.origen_expensa_id = historial.id_historial_aumentos
    registro.porcentaje_aumento_usado = historial.porcentaje_alquiler_aplicado
    registro.total = total_efectivo_registro(registro)
    if reintento:
        for posterior in crud_registros.get_registros_by_contrato(session, contrato.id_contratos):
            if posterior.pagado or periodo_de(posterior) <= efectivo:
                continue
            cambio = False
            if posterior.origen_alquiler_id == origen_alquiler and posterior.alquiler_calculado == alquiler_anterior:
                posterior.alquiler_calculado = historial.alquiler_aplicado
                posterior.origen_alquiler_id = historial.id_historial_aumentos
                cambio = True
            if (
                historial.expensa_aplicada is not None and posterior.cobra_expensa is not False
                and posterior.origen_expensa_id == origen_expensa and posterior.expensa_calculada == expensa_anterior
            ):
                posterior.expensa_calculada = historial.expensa_aplicada
                posterior.origen_expensa_id = historial.id_historial_aumentos
                cambio = True
            if cambio:
                posterior.total = total_efectivo_registro(posterior)
    return round(historial.porcentaje_alquiler_aplicado, 10)


def get_or_create_registro(session: Session, contrato: Contrato, anio: int, mes: int) -> RegistroMensual:
    iniciar_escritura(session)
    session.refresh(contrato)
    registro = _registro_del_mes(session, contrato, date(anio, mes, 1))
    session.commit()
    return registro


def preparar_registro_mes(
    session: Session, contrato: Contrato, anio: int, mes: int, *, omitir_fuera: bool = False
) -> Tuple[Optional[RegistroMensual], Optional[float]]:
    periodo = date(anio, mes, 1)

    def preparar(datos):
        session.refresh(contrato)
        if not contrato_preparable(contrato, periodo):
            if contrato.periodo_recalculo_efectivo and contrato.estado == "activo":
                preparar_aumento(session, contrato, periodo, datos)
            if omitir_fuera:
                return None, None
            raise HTTPException(status_code=409, detail="El registro está fuera de la vigencia del contrato.")
        porcentaje = preparar_aumento(session, contrato, periodo, datos)
        return _registro_del_mes(session, contrato, periodo), porcentaje

    return operacion_mensual(session, preparar)


def aplicar_aumento_si_corresponde(session: Session, contrato: Contrato, anio: int, mes: int) -> Optional[float]:
    def aplicar(datos):
        session.refresh(contrato)
        return preparar_aumento(session, contrato, date(anio, mes, 1), datos)

    return operacion_mensual(session, aplicar)


def cobro_bloqueado_icl(contrato: Contrato, registro: RegistroMensual) -> bool:
    if contrato.tipo_aumento != "ICL" or contrato.periodo_recalculo_debido is None:
        return False
    efectivo = contrato.periodo_recalculo_efectivo or mes_actual()
    return periodo_de(registro) >= efectivo


def modificar_aumento_pendiente(
    session: Session, id_historial_aumentos: int, data: HistorialAumentoUpdate
) -> RegistroMensual:
    iniciar_escritura(session)
    historial = session.get(HistorialAumento, id_historial_aumentos)
    if historial is None:
        raise HTTPException(status_code=404, detail="Aumento no encontrado")
    if historial.estado == "CONSOLIDADO":
        raise HTTPException(status_code=409, detail="El aumento está CONSOLIDADO y no puede modificarse.")
    if historial.estado != "PENDIENTE":
        raise HTTPException(status_code=409, detail="Solo se pueden modificar aumentos PENDIENTES.")
    if crud_historial.existe_posterior(session, historial.id_contratos, historial.anio, historial.mes):
        raise HTTPException(
            status_code=409,
            detail="No se puede modificar un aumento de un mes anterior al último aumento generado del contrato",
        )
    contrato = session.get(Contrato, historial.id_contratos)
    if contrato is None:
        raise HTTPException(status_code=404, detail="Contrato no encontrado")
    if contrato.estado != "activo":
        raise HTTPException(status_code=409, detail="El contrato está finalizado.")
    if not contrato_vigente_para_mes(contrato, historial.anio, historial.mes):
        raise HTTPException(status_code=409, detail="El aumento está fuera de la vigencia del contrato.")
    if contrato.periodo_recalculo_debido:
        raise HTTPException(status_code=409, detail="Hay un aumento posterior pendiente de recalcular.")
    registro = crud_registros.get_registro(session, historial.id_contratos, historial.anio, historial.mes)
    if registro is None or registro.pagado:
        raise HTTPException(status_code=409, detail="El aumento debe tener un registro mensual sin pagar.")

    conceptos = []
    if data.alquiler_aplicado is not None:
        conceptos.append(("alquiler", "alquiler_aplicado", data.alquiler_aplicado))
    if data.expensa_aplicada is not None:
        conceptos.append(("expensa", "expensa_aplicada", data.expensa_aplicada))
    if not conceptos:
        raise HTTPException(status_code=400, detail="Debe indicar al menos un monto a aplicar")

    posteriores = crud_registros.get_registros_by_contrato(session, historial.id_contratos)
    for concepto, aplicado, monto in conceptos:
        anterior = getattr(historial, f"{concepto}_anterior")
        if anterior is None:
            raise HTTPException(status_code=400, detail="El aumento no tiene expensa")
        if monto < anterior:
            raise HTTPException(status_code=400, detail=f"El nuevo monto de {concepto} no puede ser inferior al monto anterior")

        calculado = "alquiler_calculado" if concepto == "alquiler" else "expensa_calculada"
        base = f"{concepto}_base_actual"
        origen = f"origen_{concepto}_id"
        monto_previo = getattr(historial, aplicado)
        evento_id = historial.id_historial_aumentos
        legacy = historial.referencia_previa is None
        if getattr(contrato, origen) == evento_id or (legacy and getattr(contrato, base) == monto_previo):
            if concepto != "expensa" or contrato.cobra_expensa:
                setattr(contrato, base, monto)
                setattr(contrato, origen, evento_id)
        setattr(historial, aplicado, monto)
        setattr(historial, f"ajuste_manual_{concepto}", True)
        porcentaje = round((monto - anterior) / anterior * 100, 2) if anterior else 0.0
        setattr(historial, f"porcentaje_{concepto}_aplicado", porcentaje)
        if concepto == "alquiler":
            registro.porcentaje_aumento_usado = porcentaje
        for fila in posteriores:
            if fila.pagado or periodo_de(fila) < periodo_de(historial):
                continue
            if concepto == "expensa" and fila.cobra_expensa is False:
                continue
            coincide_legacy = getattr(fila, origen) is None and getattr(fila, calculado) == monto_previo
            if fila is registro or getattr(fila, origen) == evento_id or (legacy and coincide_legacy):
                setattr(fila, calculado, monto)
                setattr(fila, origen, evento_id)
                fila.total = total_efectivo_registro(fila)

    historial.fecha_actualizacion = datetime.now()
    session.commit()
    session.refresh(registro)
    return registro


def calcular_proximo_aumento(contrato: Contrato) -> Dict[str, Any]:
    tipo = contrato.tipo_aumento
    proximo = contrato.periodo_recalculo_debido or proximo_periodo(contrato)
    resultado = {
        "proximo_anio": proximo.year if proximo else None,
        "proximo_mes": proximo.month if proximo else None,
        "alquiler_actual": contrato.alquiler_base_actual,
        "expensa_actual": contrato.expensa_base_actual if contrato.cobra_expensa else None,
        "alquiler_nuevo": None,
        "requires_fecha_ultimo": False,
        "tipo_aumento": tipo,
        "aumento_fuera_de_contrato": False,
    }
    if proximo is None:
        return resultado
    resultado["fecha_vigencia"] = proximo.isoformat()
    resultado["aumento_fuera_de_contrato"] = proximo > mes_de(contrato.fecha_fin)
    if resultado["aumento_fuera_de_contrato"]:
        return resultado
    if tipo == "ICL":
        base = sumar_meses(proximo, -contrato.periodicidad_aumento_meses)
        resultado.update(_calcular_icl_aumento(contrato, base.year, base.month, proximo.year, proximo.month))
        disponible = not resultado["icl_pendiente"]
        resultado["icl_calculado"] = disponible and proximo > date.today()
        resultado["icl_aplicable"] = disponible and proximo <= date.today()
    else:
        factor = 1 + contrato.porcentaje_aumento / 100
        resultado["alquiler_nuevo"] = round(contrato.alquiler_base_actual * factor)
        resultado["expensa_nueva"] = (
            round(contrato.expensa_base_actual * factor)
            if contrato.cobra_expensa and contrato.expensa_base_actual is not None else None
        )
        resultado["porcentaje"] = contrato.porcentaje_aumento
        resultado["icl_pendiente"] = False
    return resultado
