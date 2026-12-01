from typing import List, Optional
from sqlmodel import Session, select
from app.model.models import (
    Contrato, ContratoCreate, ContratoUpdate,
    Departamento, Inquilino
)
from fastapi import HTTPException
from app.db import iniciar_escritura
from app.service.contrato_service import editar_contrato


def get_contratos(session: Session) -> List[Contrato]:
    return session.exec(select(Contrato).order_by(Contrato.id_contratos.desc())).all()


def get_contrato(session: Session, id: int) -> Optional[Contrato]:
    return session.get(Contrato, id)


def get_contratos_activos(session: Session) -> List[Contrato]:
    return session.exec(
        select(Contrato).where(Contrato.estado == "activo")
    ).all()


def create_contrato(session: Session, data: ContratoCreate) -> Contrato:
    # Verificar no haya 2 contratos activos para mismo departamento
    existing = session.exec(
        select(Contrato).where(
            Contrato.id_departamentos == data.id_departamentos,
            Contrato.estado == "activo"
        )
    ).first()
    if existing:
        raise HTTPException(
            status_code=400,
            detail="Ya existe un contrato activo para este departamento."
        )
    contrato = Contrato.model_validate(data)
    contrato.origen_alquiler_id = contrato.origen_expensa_id = 0
    # Los montos iniciales son históricos: si no vienen informados
    # (contrato nuevo, no "en curso"), arrancan con el valor actual.
    if contrato.alquiler_base_inicial is None:
        contrato.alquiler_base_inicial = contrato.alquiler_base_actual
    if contrato.cobra_expensa and contrato.expensa_base_inicial is None:
        contrato.expensa_base_inicial = contrato.expensa_base_actual
    session.add(contrato)
    # Marcar departamento como ocupado
    dep = session.get(Departamento, data.id_departamentos)
    if dep:
        dep.esta_ocupado = True
        session.add(dep)
    session.commit()
    session.refresh(contrato)
    return contrato


def update_contrato(session: Session, id: int, data: ContratoUpdate) -> Optional[Contrato]:
    return editar_contrato(session, id, data)


def cerrar_contrato(session: Session, id: int) -> Optional[Contrato]:
    iniciar_escritura(session)
    contrato = session.get(Contrato, id)
    if not contrato:
        return None
    contrato.estado = "finalizado"
    session.add(contrato)

    # Revisar si el departamento tiene otros contratos activos
    otros_activos_dep = session.exec(
        select(Contrato).where(
            Contrato.id_departamentos == contrato.id_departamentos,
            Contrato.estado == "activo",
            Contrato.id_contratos != id
        )
    ).first()
    if not otros_activos_dep:
        dep = session.get(Departamento, contrato.id_departamentos)
        if dep:
            dep.esta_ocupado = False
            session.add(dep)

    # Revisar si el inquilino tiene otros contratos activos
    otros_activos_inq = session.exec(
        select(Contrato).where(
            Contrato.id_inquilinos == contrato.id_inquilinos,
            Contrato.estado == "activo",
            Contrato.id_contratos != id
        )
    ).first()
    if not otros_activos_inq:
        inq = session.get(Inquilino, contrato.id_inquilinos)
        if inq:
            inq.es_actual = False
            session.add(inq)

    session.commit()
    session.refresh(contrato)
    return contrato


def update_blob(session: Session, id: int, blob: bytes, nombre: str) -> Optional[Contrato]:
    contrato = session.get(Contrato, id)
    if not contrato:
        return None
    contrato.archivo_blob = blob
    contrato.archivo_nombre = nombre
    session.add(contrato)
    session.commit()
    session.refresh(contrato)
    return contrato


def delete_contrato(session: Session, id: int) -> bool:
    contrato = session.get(Contrato, id)
    if not contrato:
        return False
    session.delete(contrato)
    session.commit()
    return True
