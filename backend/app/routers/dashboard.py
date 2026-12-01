from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Session, select
from typing import Optional
from datetime import date
from app.db import get_session, iniciar_escritura
from app.model.models import Contrato, RegistroMensual
from app.crud import contratos as crud_contratos
from app.crud import registros as crud_registros
from app.crud import historial_aumentos as crud_historial
from app.model.models import ContratoRead, DepartamentoRead, InquilinoRead
from app.service.mes_service import (
    get_mes_actual,
    preparar_registro_mes,
    calcular_estado_servicios,
    total_efectivo_registro,
    contrato_vigente_para_mes,
    contrato_preparable,
    corresponde_aumento,
    cobro_bloqueado_icl,
    mes_actual,
    periodo_de,
    registro_operable,
    vista_registro,
)

router = APIRouter(prefix="/dashboard", tags=["dashboard"])


@router.get("/mes-actual")
def get_dashboard(session: Session = Depends(get_session)):
    anio, mes = get_mes_actual()
    contratos = crud_contratos.get_contratos_activos(session)
    hoy = date.today()
    resultado = []

    for contrato in contratos:
        if not contrato_preparable(contrato, mes_actual()) and not contrato.periodo_recalculo_efectivo:
            continue

        # Aplica el aumento si corresponde y crea (o reutiliza) el registro
        # mensual con los valores congelados (misma lógica que Servicios).
        registro, _ = preparar_registro_mes(session, contrato, anio, mes, omitir_fuera=True)
        if registro is None:
            continue

        estado_servicios = calcular_estado_servicios(contrato, registro)

        vencido = contrato.fecha_fin < hoy

        from app.model.models import Departamento, Inquilino
        dep = session.get(Departamento, contrato.id_departamentos)
        inq = session.get(Inquilino, contrato.id_inquilinos)

        resultado.append({
            "contrato": ContratoRead.model_validate(contrato),
            "registro": vista_registro(contrato, registro),
            "departamento": DepartamentoRead.model_validate(dep) if dep else None,
            "inquilino": InquilinoRead.model_validate(inq) if inq else None,
            "estado_servicios": estado_servicios,
            "vencido": vencido,
            "anio": anio,
            "mes": mes,
            "total": registro.total if registro.pagado else total_efectivo_registro(registro),
            "cobro_bloqueado_icl": cobro_bloqueado_icl(contrato, registro),
            "atrasado": False,
        })

    # Cobros atrasados: registros de meses anteriores sin cobrar. Se listan
    # con sus montos históricos congelados (override ?? calculado), sin
    # preparar ni crear nada.
    from sqlalchemy import or_
    registros_atrasados = session.exec(
        select(RegistroMensual).where(
            RegistroMensual.pagado == False,  # noqa: E712
            or_(
                RegistroMensual.anio < anio,
                (RegistroMensual.anio == anio) & (RegistroMensual.mes < mes),
            ),
        ).order_by(
            RegistroMensual.anio.asc(), RegistroMensual.mes.asc()
        )
    ).all()

    for reg_atrasado in registros_atrasados:
        contrato = session.get(Contrato, reg_atrasado.id_contratos)
        if not contrato:
            continue
        # Solo contratos activos: los pendientes de contratos cerrados
        # permanecen en DB pero no reaparecen en las vistas operativas.
        if contrato.estado != 'activo' or not contrato_vigente_para_mes(contrato, reg_atrasado.anio, reg_atrasado.mes):
            continue
        from app.model.models import Departamento, Inquilino
        dep = session.get(Departamento, contrato.id_departamentos)
        inq = session.get(Inquilino, contrato.id_inquilinos)

        total_efectivo = total_efectivo_registro(reg_atrasado)

        estado_servicios = calcular_estado_servicios(contrato, reg_atrasado)

        resultado.append({
            "contrato": ContratoRead.model_validate(contrato),
            "registro": vista_registro(contrato, reg_atrasado),
            "departamento": DepartamentoRead.model_validate(dep) if dep else None,
            "inquilino": InquilinoRead.model_validate(inq) if inq else None,
            "estado_servicios": estado_servicios,
            "vencido": contrato.fecha_fin < hoy,
            "anio": reg_atrasado.anio,
            "mes": reg_atrasado.mes,
            "total": total_efectivo,
            "cobro_bloqueado_icl": cobro_bloqueado_icl(contrato, reg_atrasado),
            "atrasado": True,
        })

    return resultado


@router.get("/historial-pagos")
def get_historial_pagos(
    anio: Optional[int] = None,
    mes: Optional[int] = None,
    id_inquilinos: Optional[int] = None,
    session: Session = Depends(get_session)
):
    from sqlmodel import select
    from app.model.models import Departamento, Inquilino, Contrato

    query = select(RegistroMensual).where(RegistroMensual.pagado == True)
    if anio:
        query = query.where(RegistroMensual.anio == anio)
    if mes:
        query = query.where(RegistroMensual.mes == mes)

    registros = session.exec(query).all()

    resultado = []
    for reg in registros:
        contrato = session.get(Contrato, reg.id_contratos)
        if not contrato:
            continue
        if id_inquilinos and contrato.id_inquilinos != id_inquilinos:
            continue
        dep = session.get(Departamento, contrato.id_departamentos)
        inq = session.get(Inquilino, contrato.id_inquilinos)
        resultado.append({
            "registro": vista_registro(contrato, reg),
            "contrato": ContratoRead.model_validate(contrato),
            "departamento": DepartamentoRead.model_validate(dep) if dep else None,
            "inquilino": InquilinoRead.model_validate(inq) if inq else None,
            "anio": reg.anio,
            "mes": reg.mes,
            "total": reg.total,
        })

    # Orden: más nuevo al más viejo
    resultado.sort(key=lambda x: (x["anio"], x["mes"]), reverse=True)
    return resultado


@router.post("/registros/{id_registro}/pagado")
def marcar_pagado(id_registro: int, session: Session = Depends(get_session)):
    iniciar_escritura(session)
    registro = crud_registros.get_registro_por_id(session, id_registro)
    if registro.pagado:
        return registro
    contrato = session.get(Contrato, registro.id_contratos)
    if not contrato:
        raise HTTPException(status_code=404, detail="Contrato no encontrado")
    # Un mes posterior al vencimiento del contrato no se puede cobrar.
    if not registro_operable(contrato, registro):
        raise HTTPException(
            status_code=409,
            detail="No se puede cobrar un registro fuera de vigencia.")
    if cobro_bloqueado_icl(contrato, registro):
        raise HTTPException(status_code=409, detail="El cobro espera el recálculo del aumento ICL.")
    if (
        contrato.tipo_aumento == "MANUAL" and periodo_de(registro) == mes_actual()
        and corresponde_aumento(contrato, registro.anio, registro.mes)
        and not crud_historial.get_by_contrato_periodo(session, contrato.id_contratos, registro.anio, registro.mes)
    ):
        raise HTTPException(status_code=409, detail="Actualizá el Dashboard para preparar el aumento antes de cobrar.")
    estado_servicios = calcular_estado_servicios(contrato, registro)
    if estado_servicios != "OK":
        raise HTTPException(
            status_code=400, detail="No se puede marcar pagado: servicios pendientes")
    registro.total = total_efectivo_registro(registro)
    registro.pagado = True
    crud_historial.consolidar_pendiente(
        session, registro.id_contratos, registro.anio, registro.mes)

    session.commit()
    session.refresh(registro)
    return registro


@router.post("/registros/{id_registro}/override")
def override_registro(
    id_registro: int,
    alquiler_override: Optional[int] = None,
    expensa_override: Optional[int] = None,
    nota_override: Optional[str] = None,
    session: Session = Depends(get_session)
):
    iniciar_escritura(session)
    registro = crud_registros.get_registro_por_id(session, id_registro)
    if registro.pagado:
        raise HTTPException(status_code=409, detail="El registro ya está pagado.")
    contrato = session.get(Contrato, registro.id_contratos)
    if not contrato:
        raise HTTPException(status_code=404, detail="Contrato no encontrado")
    if not registro_operable(contrato, registro):
        raise HTTPException(
            status_code=409,
            detail="No se puede ajustar un registro fuera de vigencia.")
    registro.alquiler_override = alquiler_override
    if registro.cobra_expensa is not False:
        registro.expensa_override = expensa_override
    registro.nota_override = nota_override
    registro.total = total_efectivo_registro(registro)
    session.commit()
    session.refresh(registro)
    return registro
