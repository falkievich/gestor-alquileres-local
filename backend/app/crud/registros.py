from typing import List, Optional
from fastapi import HTTPException
from sqlmodel import Session, select
from app.model.models import RegistroMensual, RegistroMensualCreate, RegistroMensualUpdate


def get_registro(session: Session, id_contrato: int, anio: int, mes: int) -> Optional[RegistroMensual]:
    registros = session.exec(
        select(RegistroMensual).where(
            RegistroMensual.id_contratos == id_contrato,
            RegistroMensual.anio == anio,
            RegistroMensual.mes == mes
        )
        .limit(2)
    ).all()
    if len(registros) > 1:
        raise HTTPException(status_code=409, detail="Hay registros duplicados para este contrato y período.")
    return registros[0] if registros else None


def get_registros_by_contrato(session: Session, id_contrato: int) -> List[RegistroMensual]:
    registros = session.exec(
        select(RegistroMensual).where(RegistroMensual.id_contratos == id_contrato)
    ).all()
    if len(registros) != len({(registro.anio, registro.mes) for registro in registros}):
        raise HTTPException(status_code=409, detail="Hay registros mensuales duplicados para este contrato.")
    return registros


def get_registro_por_id(session: Session, registro_id: int) -> RegistroMensual:
    registro = session.get(RegistroMensual, registro_id)
    if registro is None:
        raise HTTPException(status_code=404, detail="Registro no encontrado")
    get_registro(session, registro.id_contratos, registro.anio, registro.mes)
    return registro


def get_all_registros(session: Session) -> List[RegistroMensual]:
    return session.exec(select(RegistroMensual)).all()


def create_registro(session: Session, data: RegistroMensualCreate) -> RegistroMensual:
    registro = RegistroMensual.model_validate(data)
    session.add(registro)
    session.commit()
    session.refresh(registro)
    return registro


def update_registro(session: Session, id: int, data: RegistroMensualUpdate) -> Optional[RegistroMensual]:
    registro = session.get(RegistroMensual, id)
    if not registro:
        return None
    update_data = data.model_dump(exclude_unset=True)
    for key, val in update_data.items():
        setattr(registro, key, val)
    session.add(registro)
    session.commit()
    session.refresh(registro)
    return registro


def get_registros_by_anio_mes(session: Session, anio: int, mes: int) -> List[RegistroMensual]:
    return session.exec(
        select(RegistroMensual).where(
            RegistroMensual.anio == anio,
            RegistroMensual.mes == mes
        )
    ).all()
