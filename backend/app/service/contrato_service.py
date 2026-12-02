from datetime import date, datetime
from hashlib import sha256
import json
from math import isclose, isfinite

from fastapi import HTTPException
from sqlmodel import Session, select

from app.crud import historial_aumentos as historial_crud
from app.crud import registros as registros_crud
from app.model.models import Contrato, ContratoUpdate, HistorialAumento, RegistroMensual
from app.service import mes_service as mes


def _conflicto(mensaje: str):
    raise HTTPException(status_code=409, detail=mensaje)


def _validar(antes: Contrato, editado: Contrato, cambios: dict, registros, eventos):
    if antes.estado != "activo":
        _conflicto("El contrato está finalizado.")
    if any(campo in cambios for campo in ("alquiler_base_inicial", "expensa_base_inicial")):
        _conflicto("Los importes iniciales son históricos.")
    if (
        editado.fecha_inicio is None or editado.fecha_fin is None
        or editado.fecha_inicio > editado.fecha_fin
    ):
        raise HTTPException(status_code=422, detail="Las fechas de inicio y vencimiento no son válidas.")
    if (
        editado.tipo_aumento not in ("MANUAL", "ICL", "SIN_AUMENTO")
        or editado.periodicidad_aumento_meses is None or editado.periodicidad_aumento_meses < 0
        or editado.porcentaje_aumento is None or not isfinite(editado.porcentaje_aumento)
        or editado.porcentaje_aumento < 0
        or editado.alquiler_base_actual is None or editado.alquiler_base_actual < 0
        or any(getattr(editado, campo) is None for campo in ("cobra_expensa", "cobra_agua", "cobra_luz"))
    ):
        raise HTTPException(status_code=422, detail="Revisá los importes y la configuración contractual.")
    if (
        "fecha_ultimo_aumento" in cambios and editado.fecha_ultimo_aumento
        and not editado.fecha_inicio <= editado.fecha_ultimo_aumento <= date.today()
    ):
        raise HTTPException(status_code=422, detail="La fecha del último aumento debe estar entre el inicio y hoy.")
    confirmados = [fila for fila in registros if fila.pagado]
    consolidado = [evento for evento in eventos if evento.estado == "CONSOLIDADO"]
    if "fecha_inicio" in cambios and (confirmados or consolidado):
        _conflicto("La fecha de inicio está protegida porque el contrato tiene cobros o aumentos confirmados.")
    if "fecha_fin" in cambios:
        if any(mes.periodo_de(fila) > mes.mes_de(editado.fecha_fin) for fila in (*confirmados, *consolidado)):
            _conflicto("La vigencia propuesta excluye un cobro o aumento confirmado.")
    if "fecha_ultimo_aumento" in cambios and editado.fecha_ultimo_aumento and consolidado:
        if mes.mes_de(editado.fecha_ultimo_aumento) < mes.periodo_de(consolidado[-1]):
            _conflicto("La referencia ingresada es anterior al último aumento consolidado.")


def _referencia_previa(antes, evento, eventos, indicada):
    referencia = evento.referencia_previa
    if referencia is not None and indicada is None:
        return referencia
    anterior = next((previo for previo in reversed(eventos) if previo is not evento), None)
    base_icl = evento.fecha_icl_inicial
    base_icl_utilizable = (
        base_icl is not None and mes.mes_de(antes.fecha_inicio) <= base_icl < mes.periodo_de(evento)
        and (anterior is None or base_icl >= (anterior.periodo_debido or mes.periodo_de(anterior)))
    )
    if indicada is None and not base_icl_utilizable:
        raise HTTPException(status_code=409, detail={
            "codigo": "REFERENCIA_PREVIA_REQUERIDA",
            "mensaje": "No se pudo verificar la referencia previa al aumento. Indicá la fecha, el mes o el inicio del contrato.",
            "periodo": mes.periodo_de(evento).isoformat(),
        })
    referencia = dict(referencia or {})
    if anterior:
        referencia.update(
            ultimo_aumento_anio=anterior.anio, ultimo_aumento_mes=anterior.mes,
            periodo_ultimo_aumento_debido=anterior.periodo_debido.isoformat() if anterior.periodo_debido else None,
            periodo_calendario_procesado=mes.periodo_de(anterior).isoformat(),
        )
    if indicada == "inicio":
        if anterior:
            _conflicto("Ya existe un aumento anterior. Indicá la referencia comprobada de ese período.")
        return referencia
    if indicada is None:
        # El tramo histórico ICL acredita el mes consultado, sin acreditar un día.
        referencia.update(
            periodo_base_recuperado=mes.mes_de(base_icl).isoformat(), periodo_ultimo_aumento_debido=None
        )
        return referencia
    try:
        fecha = date.fromisoformat(indicada if len(indicada) != 7 else f"{indicada}-01")
    except ValueError:
        raise HTTPException(status_code=422, detail="Usá AAAA-MM-DD, AAAA-MM o inicio como referencia.")
    if not mes.mes_de(antes.fecha_inicio) <= mes.mes_de(fecha) < mes.periodo_de(evento):
        _conflicto("La referencia previa debe estar entre el inicio y el mes anterior al aumento.")
    if anterior and mes.mes_de(fecha) < mes.periodo_de(anterior):
        _conflicto("La referencia previa es anterior a otro aumento vigente.")
    referencia.update(
        fecha_ultimo_aumento=indicada if len(indicada) != 7 else None,
        periodo_base_recuperado=fecha.isoformat() if len(indicada) == 7 else None,
        periodo_ultimo_aumento_debido=None, periodo_calendario_procesado=None,
    )
    return referencia


def _seleccionar_dependencias(antes, evento, registros, conceptos):
    periodo = mes.periodo_de(evento)
    propios = [registro for registro in registros if mes.periodo_de(registro) == periodo]
    if len(propios) != 1 or propios[0].pagado:
        _conflicto("El aumento debe tener un único registro mensual sin pagar.")
    if mes.referencia_sistema(antes) != periodo:
        _conflicto("La referencia vigente no coincide con el último aumento generado.")
    afectados = {}
    for concepto, (campo_aplicado, campo_anterior) in conceptos.items():
        aplicado = getattr(evento, campo_aplicado)
        anterior = getattr(evento, campo_anterior)
        if aplicado is None:
            continue
        origen = f"origen_{concepto}_id"
        if (
            getattr(antes, f"{concepto}_base_actual") != aplicado
            or getattr(antes, origen) not in (None, evento.id_historial_aumentos)
        ):
            _conflicto(f"No se puede verificar la base vigente de {concepto} antes de corregir el aumento.")
        campo_calculado = f"{concepto}_calculado" if concepto == "alquiler" else "expensa_calculada"
        afectados[concepto] = []
        for registro in registros:
            periodo_registro = mes.periodo_de(registro)
            if periodo_registro < periodo:
                continue
            origen_registro = getattr(registro, origen)
            calculado = getattr(registro, campo_calculado)
            if origen_registro == evento.id_historial_aumentos:
                depende = True
                if calculado != aplicado:
                    _conflicto("Un importe mensual no coincide con el aumento que figura como su origen.")
            elif periodo_registro == periodo:
                # Algunas filas anteriores a la migración recibieron solo el porcentaje (ICL tardío).
                depende = origen_registro is None and calculado in (aplicado, anterior)
                if not depende and concepto == "alquiler":
                    _conflicto("No se puede verificar el alquiler del registro mensual del aumento.")
            else:
                if origen_registro is None and calculado is not None:
                    _conflicto("No se pudo verificar la procedencia de un registro posterior al aumento.")
                depende = False
            if depende:
                if registro.pagado:
                    _conflicto("Hay un cobro posterior confirmado que depende de este aumento.")
                afectados[concepto].append(registro)
    return propios[0], afectados


CONCEPTOS = {
    "alquiler": ("alquiler_aplicado", "alquiler_anterior"),
    "expensa": ("expensa_aplicada", "expensa_anterior"),
}


def _confirmar_manual(evento, conceptos, data, cambios):
    montos = {}
    for concepto in conceptos:
        aplicado = getattr(evento, CONCEPTOS[concepto][0])
        propuesto = evento.alquiler_propuesto if concepto == "alquiler" else evento.expensa_propuesta
        if aplicado is not None and (getattr(evento, f"ajuste_manual_{concepto}") or aplicado != propuesto):
            montos[concepto] = aplicado
    if not montos:
        return False
    informacion = {
        "id": evento.id_historial_aumentos, "revision": evento.fecha_actualizacion.isoformat(),
        "cambios": cambios, "referencia": data.referencia_previa, "conceptos": montos,
    }
    token = sha256(json.dumps(informacion, sort_keys=True, default=str).encode()).hexdigest()
    if token != data.confirmacion_reemplazo:
        raise HTTPException(status_code=409, detail={
            "codigo": "CONFIRMAR_REEMPLAZO",
            "mensaje": "La corrección reemplazará un importe aplicado manualmente en el aumento.",
            "periodo": mes.periodo_de(evento).isoformat(), "importes": montos, "confirmacion": token,
        })
    return True


def _anular(evento, motivo):
    evento.estado = "ANULADO"
    evento.fecha_anulacion = evento.fecha_actualizacion = datetime.now()
    evento.motivo_anulacion = motivo


def _actualizar_dependientes(contrato, registro, afectados, evento_nuevo):
    for concepto, filas in afectados.items():
        for fila in filas:
            calculado = "alquiler_calculado" if concepto == "alquiler" else "expensa_calculada"
            if concepto != "expensa" or fila.cobra_expensa is not False:
                setattr(fila, calculado, getattr(contrato, f"{concepto}_base_actual"))
            origen = getattr(contrato, f"origen_{concepto}_id")
            setattr(fila, f"origen_{concepto}_id", origen)
            fila.total = mes.total_efectivo_registro(fila)
    registro.porcentaje_aumento_usado = (
        evento_nuevo.porcentaje_alquiler_aplicado if evento_nuevo else None
    )


def _aplicar_cambios(contrato, cambios):
    for campo, valor in cambios.items():
        setattr(contrato, campo, valor)
    if "fecha_ultimo_aumento" in cambios:
        contrato.periodo_base_recuperado = None
        contrato.periodo_ultimo_aumento_debido = contrato.periodo_calendario_procesado = None
    for concepto in CONCEPTOS:
        if f"{concepto}_base_actual" in cambios:
            setattr(contrato, f"origen_{concepto}_id", 0)


def _sincronizar_abiertos(contrato, registros, cambios, conceptos_gestionados):
    for registro in registros:
        if (
            registro.pagado or mes.periodo_de(registro) < mes.mes_actual()
            or not mes.contrato_vigente_para_mes(contrato, registro.anio, registro.mes)
        ):
            continue
        modificado = False
        for concepto in ("expensa", "agua", "luz"):
            bandera = f"cobra_{concepto}"
            if bandera in cambios:
                setattr(registro, bandera, getattr(contrato, bandera))
                modificado = True
        for concepto in CONCEPTOS:
            if concepto in conceptos_gestionados:
                continue
            base = f"{concepto}_base_actual"
            if concepto == "expensa":
                if not contrato.cobra_expensa or not (base in cambios or "cobra_expensa" in cambios):
                    continue
            elif base not in cambios:
                continue
            campo = "alquiler_calculado" if concepto == "alquiler" else "expensa_calculada"
            setattr(registro, campo, getattr(contrato, base))
            setattr(registro, f"origen_{concepto}_id", getattr(contrato, f"origen_{concepto}_id"))
            modificado = True
        if "impuesto_fijo" in cambios:
            registro.impuesto = contrato.impuesto_fijo
            modificado = True
        if modificado:
            registro.total = mes.total_efectivo_registro(registro)


def _rebasar(session, contrato, antes, evento, registros, cambios, data, conceptos):
    registro, afectados = _seleccionar_dependencias(antes, evento, registros, conceptos)
    reemplazar = _confirmar_manual(evento, conceptos, data, cambios)
    nuevo = evento
    if reemplazar:
        nuevo = HistorialAumento(**evento.model_dump(exclude={"id_historial_aumentos"}))
        nuevo.fecha_creacion = datetime.now()
        _anular(evento, "Corrección de bases o expensa del contrato")
        session.flush()
    _aplicar_cambios(contrato, cambios)
    for concepto, (campo_aplicado, campo_anterior) in conceptos.items():
        anterior = getattr(contrato, f"{concepto}_base_actual")
        if concepto == "expensa" and not contrato.cobra_expensa:
            anterior = None
        campo_propuesta = "alquiler_propuesto" if concepto == "alquiler" else "expensa_propuesta"
        porcentaje = nuevo.porcentaje_alquiler_propuesto if anterior is not None else None
        factor = nuevo.coeficiente_icl or (1 + nuevo.porcentaje_alquiler_propuesto / 100)
        propuesto = round(anterior * factor) if anterior is not None else None
        for campo, valor in (
            (campo_anterior, anterior), (campo_propuesta, propuesto), (campo_aplicado, propuesto),
            (f"porcentaje_{concepto}_propuesto", porcentaje), (f"porcentaje_{concepto}_aplicado", porcentaje),
            (f"ajuste_manual_{concepto}", False),
        ):
            setattr(nuevo, campo, valor)
        if anterior is not None:
            setattr(contrato, f"{concepto}_base_actual", propuesto)
        if concepto == "expensa" and nuevo.expensa_aplicada is not None and not afectados.get("expensa"):
            afectados["expensa"] = [registro]
        referencia = dict(nuevo.referencia_previa) if nuevo.referencia_previa is not None else None
        if referencia is not None:
            referencia[f"origen_{concepto}_id"] = 0
            nuevo.referencia_previa = referencia
    nuevo.fecha_actualizacion = datetime.now()
    session.add(nuevo)
    session.flush()
    for concepto in conceptos:
        aplicado = getattr(nuevo, CONCEPTOS[concepto][0])
        setattr(contrato, f"origen_{concepto}_id", nuevo.id_historial_aumentos if aplicado is not None else 0)
    if reemplazar:
        for fila in (contrato, *registros):
            for concepto in CONCEPTOS:
                campo = f"origen_{concepto}_id"
                if concepto not in conceptos and getattr(fila, campo) == evento.id_historial_aumentos:
                    if not isinstance(fila, RegistroMensual) or not fila.pagado:
                        setattr(fila, campo, nuevo.id_historial_aumentos)
    _actualizar_dependientes(contrato, registro, afectados, nuevo)


def _corregir_evento(session, contrato, antes, editado, evento, eventos, registros, cambios, data, indices):
    efectivo = mes.periodo_de(evento)
    calendario = bool({"periodicidad_aumento_meses", "fecha_inicio", "fecha_ultimo_aumento"} & cambios.keys())
    calendario = calendario or data.reconciliar_pendiente
    vigente = mes.contrato_vigente_para_mes(editado, evento.anio, evento.mes)
    tipo_cambio = evento.tipo_aumento != editado.tipo_aumento
    factor_cambio = editado.tipo_aumento == "MANUAL" and not isclose(
        evento.porcentaje_alquiler_propuesto, editado.porcentaje_aumento, abs_tol=1e-8
    )
    deshabilitado = (
        editado.tipo_aumento == "SIN_AUMENTO" or editado.periodicidad_aumento_meses == 0
        or (editado.tipo_aumento == "MANUAL" and editado.porcentaje_aumento == 0)
    )
    revisar_tipo = bool({"tipo_aumento", "porcentaje_aumento"} & cambios.keys()) or data.reconciliar_pendiente
    reemplazar = revisar_tipo and (tipo_cambio or factor_cambio or deshabilitado)
    debido = evento.periodo_debido
    referencia = evento.referencia_previa
    if calendario or not vigente or (reemplazar and (deshabilitado or editado.tipo_aumento == "ICL")):
        indicada = data.referencia_previa
        if indicada is None and "fecha_ultimo_aumento" in cambios and cambios["fecha_ultimo_aumento"]:
            indicada = cambios["fecha_ultimo_aumento"].isoformat()
        referencia = _referencia_previa(antes, evento, eventos, indicada)
        mes.restaurar_referencia(editado, referencia)
        _aplicar_cambios(editado, cambios)
        debido = mes.proximo_periodo(editado)
    mover = debido is not None and (
        debido > efectivo or (calendario and debido < efectivo and debido != evento.periodo_debido)
    )
    rehacer_icl = calendario and not mover and evento.tipo_aumento == "ICL" and debido != evento.periodo_debido
    retirar = not vigente or mover or (deshabilitado and (calendario or reemplazar))
    if not (retirar or reemplazar or rehacer_icl):
        if calendario and referencia is not None:
            evento.referencia_previa = mes.guardar_referencia(editado)
            evento.periodo_debido = debido
            contrato.periodo_ultimo_aumento_debido = debido
            contrato.periodo_calendario_procesado = antes.periodo_calendario_procesado or efectivo
            cambios = {campo: valor for campo, valor in cambios.items() if campo != "fecha_ultimo_aumento"}
        conceptos = {
            concepto: campos for concepto, campos in CONCEPTOS.items()
            if f"{concepto}_base_actual" in cambios or (concepto == "expensa" and "cobra_expensa" in cambios)
        }
        if conceptos and efectivo >= mes.mes_actual():
            _rebasar(session, contrato, antes, evento, registros, cambios, data, conceptos)
            return conceptos.keys()
        _aplicar_cambios(contrato, cambios)
        return ()

    registro, afectados = _seleccionar_dependencias(antes, evento, registros, CONCEPTOS)
    _confirmar_manual(evento, CONCEPTOS, data, cambios)
    if referencia is not None:
        mes.restaurar_referencia(contrato, referencia)
    contrato.alquiler_base_actual = evento.alquiler_anterior
    if evento.expensa_aplicada is not None:
        contrato.expensa_base_actual = evento.expensa_anterior
    _aplicar_cambios(contrato, cambios)
    if referencia is None:
        contrato.origen_alquiler_id = 0
        if evento.expensa_aplicada is not None:
            contrato.origen_expensa_id = 0
    contrato.periodo_recalculo_debido = contrato.periodo_recalculo_efectivo = None
    nuevo = None
    if not retirar:
        nueva_referencia = mes.guardar_referencia(contrato) if referencia is not None else None
        nuevo, esperar = mes.crear_propuesta(contrato, efectivo, debido, indices, referencia=nueva_referencia)
        if esperar:
            contrato.periodo_recalculo_debido, contrato.periodo_recalculo_efectivo = debido, efectivo
    elif mover and contrato.tipo_aumento == "ICL" and debido <= mes.mes_actual() and vigente:
        contrato.periodo_recalculo_debido = debido

    _anular(evento, "Corrección del calendario o la configuración del contrato")
    if nuevo:
        session.flush()
        mes.aplicar_propuesta(session, contrato, nuevo, max(efectivo, antes.periodo_calendario_procesado or efectivo))
        if nuevo.expensa_aplicada is not None and not afectados.get("expensa"):
            afectados["expensa"] = [registro]
    _actualizar_dependientes(contrato, registro, afectados, nuevo)
    return afectados.keys()


def editar_contrato(session: Session, ident: int, data: ContratoUpdate):
    solicitados = data.model_dump(
        exclude_unset=True, exclude={"reconciliar_pendiente", "referencia_previa", "confirmacion_reemplazo"}
    )

    def editar(indices):
        contrato = session.get(Contrato, ident, populate_existing=True)
        if contrato is None:
            return None
        valores = contrato.model_dump(exclude={"archivo_blob"})
        antes = Contrato.model_validate(valores)
        cambios = {campo: valor for campo, valor in solicitados.items() if getattr(antes, campo) != valor}
        if (
            "fecha_ultimo_aumento" in solicitados and solicitados["fecha_ultimo_aumento"] is None
            and antes.periodo_base_recuperado
        ):
            cambios["fecha_ultimo_aumento"] = None
        if not cambios and not data.reconciliar_pendiente:
            return contrato
        registros = list(registros_crud.get_registros_by_contrato(session, ident))
        eventos = session.exec(select(HistorialAumento).where(
            HistorialAumento.id_contratos == ident,
            HistorialAumento.estado.in_(historial_crud.ESTADOS_VIGENTES),
        ).order_by(HistorialAumento.anio, HistorialAumento.mes)).all()
        editado = Contrato(**(valores | cambios))
        _validar(antes, editado, cambios, registros, eventos)
        ultimo = eventos[-1] if eventos else None
        if ultimo and ultimo.estado == "PENDIENTE" and mes.periodo_de(ultimo) == mes.mes_actual():
            for concepto, (campo_aplicado, campo_anterior) in CONCEPTOS.items():
                campo = f"{concepto}_base_actual"
                if (
                    campo in cambios and getattr(antes, campo) == getattr(ultimo, campo_aplicado)
                    and cambios[campo] == getattr(ultimo, campo_anterior)
                ):
                    del cambios[campo]
            if not cambios and not data.reconciliar_pendiente:
                return contrato
        pendientes = [evento for evento in eventos if evento.estado == "PENDIENTE"]
        for evento in pendientes:
            if evento is not ultimo and not mes.contrato_vigente_para_mes(editado, evento.anio, evento.mes):
                _conflicto("La corrección afectaría un pendiente anterior a otro aumento vigente.")
        aplicar_reemplazo_manual = False
        if ultimo and ultimo.estado == "PENDIENTE" and not antes.periodo_recalculo_debido:
            gestionados = _corregir_evento(
                session, contrato, antes, editado, ultimo, eventos, registros, cambios, data, indices
            )
        else:
            if data.reconciliar_pendiente and pendientes and not antes.periodo_recalculo_debido:
                _conflicto("Hay un aumento posterior que impide reconciliar este pendiente.")
            gestionados = ()
            _aplicar_cambios(contrato, cambios)
            if contrato.periodo_recalculo_debido:
                recalculo = mes.proximo_periodo(contrato)
                if (
                    recalculo != antes.periodo_recalculo_debido
                    or recalculo is None
                    or (contrato.periodo_recalculo_efectivo and not mes.contrato_vigente_para_mes(
                        contrato, contrato.periodo_recalculo_efectivo.year, contrato.periodo_recalculo_efectivo.month
                    ))
                ):
                    contrato.periodo_recalculo_debido = contrato.periodo_recalculo_efectivo = None
                elif contrato.periodo_recalculo_efectivo and contrato.tipo_aumento == "MANUAL":
                    aplicar_reemplazo_manual = True
        _sincronizar_abiertos(contrato, registros, cambios, gestionados)
        if aplicar_reemplazo_manual:
            mes.preparar_aumento(session, contrato, mes.mes_actual(), indices)
        return contrato

    return mes.operacion_mensual(session, editar)
