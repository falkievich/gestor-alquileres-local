from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Session, select
from app.db import get_session, iniciar_escritura
from app.crud import contratos as crud_contratos
from app.crud import registros as crud_registros
from app.service.mes_service import (
    get_mes_actual,
    calcular_estado_servicios,
    total_efectivo_registro,
    preparar_registro_mes,
    contrato_vigente_para_mes,
    contrato_preparable,
    mes_actual,
    registro_operable,
    servicio_editable,
    vista_registro,
)
from app.model.models import Contrato, ContratoRead, RegistroMensual
from typing import Optional

router = APIRouter(prefix="/servicios", tags=["servicios"])


@router.get("/pendientes")
def listar_pendientes(session: Session = Depends(get_session)):
    """
    Lista contratos activos que cobren agua/luz, del mes actual y de los meses
    atrasados sin cobrar: incluye los pendientes de cargar y los ya cargados,
    con un campo "estado" para diferenciarlos ("Pendiente" / "OK") y
    "atrasado" para marcar los de meses anteriores. Una fila sale del listado
    recién cuando se cobra el mes.
    """
    anio, mes = get_mes_actual()
    contratos = crud_contratos.get_contratos_activos(session)
    resultado = []

    for contrato in contratos:
        if not (contrato.cobra_agua or contrato.cobra_luz or contrato.periodo_recalculo_efectivo):
            continue
        # No preparar/mostrar meses posteriores al vencimiento del contrato
        # (el mes de fecha_fin sigue siendo válido).
        if not contrato_preparable(contrato, mes_actual()) and not contrato.periodo_recalculo_efectivo:
            continue
        # Genera el registro del mes si aún no existe (igual que el Dashboard),
        # así los servicios aparecen apenas se crea el contrato.
        registro, _ = preparar_registro_mes(session, contrato, anio, mes, omitir_fuera=True)
        if registro is None or registro.pagado:
            continue
        agua_editable = servicio_editable(contrato, registro, "agua")
        luz_editable = servicio_editable(contrato, registro, "luz")
        if not (agua_editable or luz_editable):
            continue
        estado = calcular_estado_servicios(contrato, registro)

        from app.model.models import Departamento, Inquilino
        dep = session.get(Departamento, contrato.id_departamentos)
        inq = session.get(Inquilino, contrato.id_inquilinos)
        resultado.append({
            "contrato": ContratoRead.model_validate(contrato),
            "registro": vista_registro(contrato, registro),
            "departamento": dep,
            "inquilino": inq,
            "estado": estado,
            "agua_editable": agua_editable,
            "luz_editable": luz_editable,
            "atrasado": False,
        })

    # Servicios atrasados: registros de meses anteriores sin cobrar. Igual que
    # el mes actual, siguen listados aunque ya tengan Agua/Luz cargados (para
    # poder corregir un monto mal cargado) y solo salen al cobrarse el mes.
    from sqlalchemy import or_
    from app.model.models import Departamento, Inquilino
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
        agua_editable = servicio_editable(contrato, reg_atrasado, "agua")
        luz_editable = servicio_editable(contrato, reg_atrasado, "luz")
        if not (agua_editable or luz_editable):
            continue
        estado = calcular_estado_servicios(contrato, reg_atrasado)
        dep = session.get(Departamento, contrato.id_departamentos)
        inq = session.get(Inquilino, contrato.id_inquilinos)
        resultado.append({
            "contrato": ContratoRead.model_validate(contrato),
            "registro": vista_registro(contrato, reg_atrasado),
            "departamento": dep,
            "inquilino": inq,
            "estado": estado,
            "agua_editable": agua_editable,
            "luz_editable": luz_editable,
            "atrasado": True,
        })

    return resultado


@router.post("/guardar")
def guardar_servicios(
    id_registro: int,
    agua: Optional[int] = None,
    luz: Optional[int] = None,
    session: Session = Depends(get_session)
):
    """Guarda (o edita) agua/luz en el registro mensual y recalcula el total."""
    iniciar_escritura(session)
    registro = crud_registros.get_registro_por_id(session, id_registro)
    if registro.pagado:
        raise HTTPException(
            status_code=400,
            detail="No se puede editar el servicio de un mes ya cobrado.")
    contrato = session.get(Contrato, registro.id_contratos)
    if not contrato:
        raise HTTPException(status_code=404, detail="Contrato no encontrado")
    if not registro_operable(contrato, registro):
        raise HTTPException(
            status_code=409,
            detail="No se pueden cargar servicios en un registro fuera de vigencia.")
    for servicio, monto in (("agua", agua), ("luz", luz)):
        if monto is not None:
            if not servicio_editable(contrato, registro, servicio):
                raise HTTPException(status_code=409, detail=f"El registro no cobra {servicio}.")
            setattr(registro, servicio, monto)
            setattr(registro, f"cobra_{servicio}", True)
    registro.total = total_efectivo_registro(registro)
    session.commit()
    session.refresh(registro)
    return registro
