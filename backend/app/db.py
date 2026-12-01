from sqlmodel import Session, create_engine, SQLModel
from sqlalchemy.schema import CreateTable
import logging
import os

# backend/app/db.py -> goes up to backend/ then to project root
BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROJECT_DIR = os.path.dirname(BACKEND_DIR)
DB_DIR = os.path.join(PROJECT_DIR, "base_de_datos")
DB_PATH = os.path.join(DB_DIR, "alquileres.sqlite")

os.makedirs(DB_DIR, exist_ok=True)

DATABASE_URL = f"sqlite:///{DB_PATH}"

engine = create_engine(
    DATABASE_URL,
    echo=False,
    connect_args={"check_same_thread": False},
)


def create_db_and_tables():
    with engine.begin() as conn:
        # Iniciar explícitamente la transacción también para las sentencias DDL.
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        SQLModel.metadata.create_all(conn)
        _migrar_esquema(conn)


def _columnas(conn, tabla):
    return {row[1] for row in conn.exec_driver_sql(f'PRAGMA table_info("{tabla}")')}


def _agregar_columnas(conn, tabla, nombres):
    actuales = _columnas(conn, tabla)
    modelo = SQLModel.metadata.tables[tabla]
    for nombre in nombres:
        if nombre not in actuales:
            tipo = modelo.c[nombre].type.compile(dialect=conn.dialect)
            conn.exec_driver_sql(f'ALTER TABLE "{tabla}" ADD COLUMN "{nombre}" {tipo}')


def _migrar_historial(conn):
    nombre = "historial_aumentos"
    tabla = SQLModel.metadata.tables[nombre]
    indices_anteriores = set()
    for _, indice, unico, _, parcial in conn.exec_driver_sql(f"PRAGMA index_list({nombre})"):
        if unico and not parcial:
            columnas = conn.exec_driver_sql("SELECT name FROM pragma_index_info(?)", (indice,)).scalars()
            if list(columnas) == ["id_contratos", "anio", "mes"]:
                indices_anteriores.add(indice)

    if indices_anteriores:
        anteriores = _columnas(conn, nombre)
        if not anteriores <= set(tabla.c.keys()):
            raise RuntimeError("El historial contiene columnas desconocidas. Se conservó la base original.")
        extra = conn.exec_driver_sql(
            "SELECT name, sql FROM sqlite_master WHERE tbl_name = ? AND type IN ('trigger', 'index') "
            "AND sql IS NOT NULL", (nombre,)
        ).all()
        temporal = "historial_aumentos_nuevo"
        ddl = str(CreateTable(tabla).compile(dialect=conn.dialect))
        conn.exec_driver_sql(ddl.replace(f"CREATE TABLE {nombre} ", f"CREATE TABLE {temporal} ", 1))
        columnas = ", ".join(f'"{col.name}"' for col in tabla.c if col.name in anteriores)
        conn.exec_driver_sql(f"INSERT INTO {temporal} ({columnas}) SELECT {columnas} FROM {nombre}")
        copia_distinta = conn.exec_driver_sql(
            f"SELECT {columnas} FROM {nombre} EXCEPT SELECT {columnas} FROM {temporal}"
        ).first()
        if copia_distinta is not None:
            raise RuntimeError("La copia del historial no coincide con el original.")
        conn.exec_driver_sql(f"DROP TABLE {nombre}")
        conn.exec_driver_sql(f"ALTER TABLE {temporal} RENAME TO {nombre}")
        for nombre_extra, ddl_extra in extra:
            if nombre_extra not in indices_anteriores:
                conn.exec_driver_sql(ddl_extra)
    else:
        _agregar_columnas(conn, nombre, (
            "periodo_debido", "referencia_previa", "ajuste_manual_alquiler",
            "ajuste_manual_expensa", "fecha_anulacion", "motivo_anulacion",
        ))
    for indice in tabla.indexes:
        indice.create(conn, checkfirst=True)


def _migrar_esquema(conn):
    _migrar_historial(conn)
    _agregar_columnas(conn, "contratos", (
        "alquiler_base_inicial", "expensa_base_inicial", "impuesto_fijo",
        "periodo_base_recuperado", "periodo_ultimo_aumento_debido", "periodo_calendario_procesado",
        "periodo_recalculo_debido", "periodo_recalculo_efectivo",
        "origen_alquiler_id", "origen_expensa_id",
    ))
    _agregar_columnas(conn, "registros_mensuales", (
        "impuesto", "cobra_expensa", "cobra_agua", "cobra_luz",
        "origen_alquiler_id", "origen_expensa_id",
    ))
    duplicado = conn.exec_driver_sql(
        "SELECT 1 FROM registros_mensuales GROUP BY id_contratos, anio, mes HAVING count(*) > 1 LIMIT 1"
    ).first()
    if duplicado:
        logging.getLogger(__name__).warning(
            "Hay períodos mensuales duplicados heredados. Las operaciones sobre esos períodos se bloquearán."
        )
    else:
        for indice in SQLModel.metadata.tables["registros_mensuales"].indexes:
            indice.create(conn, checkfirst=True)


def iniciar_escritura(session: Session):
    """Serializa la lectura y modificación de dependencias en SQLite."""
    conn = session.connection()
    if not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN IMMEDIATE")


def get_session():
    with Session(engine) as session:
        yield session
