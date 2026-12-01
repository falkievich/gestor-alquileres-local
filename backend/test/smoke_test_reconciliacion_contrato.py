"""Corre sobre bases SQLite aisladas y simula la publicación del ICL."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, create_engine, select

from app import db
from app.main import app
from app.model.models import Contrato, HistorialAumento, RegistroMensual
from app.routers import aumentos, dashboard
from app.service import contrato_service, mes_service


class FechaPrueba(date):
    hoy = date(2026, 12, 15)

    @classmethod
    def today(cls):
        return cls.hoy


class ReconciliacionTest(unittest.TestCase):
    def setUp(self):
        self.recursos = ExitStack()
        self.addCleanup(self.recursos.close)
        ruta = Path(self.recursos.enter_context(tempfile.TemporaryDirectory())) / "prueba.sqlite"
        self.motor = create_engine(f"sqlite:///{ruta.as_posix()}", connect_args={"check_same_thread": False})
        self.recursos.callback(self.motor.dispose)
        self.recursos.enter_context(patch.object(db, "engine", self.motor))
        FechaPrueba.hoy = date(2026, 12, 15)
        for modulo in (mes_service, contrato_service, aumentos, dashboard):
            self.recursos.enter_context(patch.object(modulo, "date", FechaPrueba))
        self.recursos.enter_context(patch.object(mes_service, "_fetch_icl_bcra", side_effect=AssertionError("ICL sin simular")))
        self.cliente = self.recursos.enter_context(TestClient(app))
        self.cantidad = 0

    def contrato(self, **cambios):
        self.cantidad += 1
        depto = self.cliente.post("/departamentos/", json={"piso": "Piso 1", "codigo": str(self.cantidad)})
        inquilino = self.cliente.post("/inquilinos/", json={"nombre_apellido": "Inquilino de prueba"})
        datos = {
            "id_departamentos": depto.json()["id_departamentos"], "id_inquilinos": inquilino.json()["id_inquilinos"],
            "fecha_inicio": "2026-01-12", "fecha_fin": "2028-10-31", "fecha_ultimo_aumento": "2026-09-15",
            "alquiler_base_actual": 100000, "expensa_base_actual": 20000, "cobra_expensa": True,
            "porcentaje_aumento": 10, "periodicidad_aumento_meses": 3, "tipo_aumento": "MANUAL",
        }
        respuesta = self.cliente.post("/contratos/", json=datos | cambios)
        self.assertEqual(respuesta.status_code, 201, respuesta.text)
        return respuesta.json()["id_contratos"]

    def editar(self, ident, **cambios):
        return self.cliente.put(f"/contratos/{ident}", json=cambios)

    def filas(self, ident):
        respuesta = self.cliente.get("/dashboard/mes-actual")
        self.assertEqual(respuesta.status_code, 200, respuesta.text)
        return [fila for fila in respuesta.json() if fila["contrato"]["id_contratos"] == ident]

    def registro(self, ident, mes=None):
        return next(fila["registro"] for fila in self.filas(ident) if fila["mes"] == (mes or FechaPrueba.hoy.month))

    def eventos(self, ident):
        with Session(self.motor) as sesion:
            return sesion.exec(select(HistorialAumento).where(
                HistorialAumento.id_contratos == ident
            ).order_by(HistorialAumento.id_historial_aumentos)).all()

    def proximo(self, ident):
        return next(
            fila["proximo_aumento"] for fila in self.cliente.get("/aumentos/").json()
            if fila["contrato"]["id_contratos"] == ident
        )

    def pagar(self, registro):
        return self.cliente.post(f'/dashboard/registros/{registro["id_registros_mensuales"]}/pagado')

    def test_revertir_diciembre_sin_generar_enero_y_conservar_ajustes(self):
        ident = self.contrato(cobra_agua=True, cobra_luz=True, impuesto_fijo=2000)
        otro = self.contrato()
        inicial = self.registro(ident)
        registro_id = inicial["id_registros_mensuales"]
        self.cliente.post("/servicios/guardar", params={"id_registro": registro_id, "agua": 0, "luz": 3000})
        self.cliente.post(f"/dashboard/registros/{registro_id}/override", params={
            "alquiler_override": 109000, "expensa_override": 23000, "nota_override": "Acuerdo mensual"
        })

        respuesta = self.editar(ident, periodicidad_aumento_meses=4)
        self.assertEqual(respuesta.status_code, 200, respuesta.text)
        self.assertEqual(respuesta.json()["fecha_ultimo_aumento"], "2026-09-15")
        self.assertEqual(respuesta.json()["alquiler_base_actual"], 100000)
        self.assertEqual(respuesta.json()["expensa_base_actual"], 20000)
        diciembre = self.registro(ident)
        self.assertEqual(diciembre["id_registros_mensuales"], registro_id)
        self.assertEqual((diciembre["alquiler_calculado"], diciembre["expensa_calculada"]), (100000, 20000))
        self.assertEqual((diciembre["total"], diciembre["agua"], diciembre["luz"]), (137000, 0, 3000))
        self.assertEqual(diciembre["nota_override"], "Acuerdo mensual")
        self.assertIsNone(diciembre["porcentaje_aumento_usado"])
        self.assertEqual(self.eventos(ident)[0].estado, "ANULADO")
        self.assertEqual(self.eventos(otro)[0].estado, "PENDIENTE")
        self.assertEqual((self.proximo(ident)["proximo_anio"], self.proximo(ident)["proximo_mes"]), (2027, 1))
        self.assertEqual(self.editar(ident, reconciliar_pendiente=True).status_code, 200)
        self.assertEqual([h.mes for h in self.eventos(ident)], [12])

        FechaPrueba.hoy = date(2027, 1, 2)
        self.assertEqual(self.registro(ident)["alquiler_calculado"], 110000)
        self.registro(ident)
        self.assertEqual([(h.mes, h.estado) for h in self.eventos(ident)], [(12, "ANULADO"), (1, "PENDIENTE")])

    def test_reconciliar_configuracion_ya_guardada_en_un_contrato_legacy(self):
        ident = self.contrato()
        fila = self.registro(ident)
        with Session(self.motor) as sesion:
            contrato = sesion.get(Contrato, ident)
            contrato.periodicidad_aumento_meses = 4
            contrato.periodo_ultimo_aumento_debido = contrato.periodo_calendario_procesado = None
            contrato.origen_alquiler_id = contrato.origen_expensa_id = None
            registro = sesion.get(RegistroMensual, fila["id_registros_mensuales"])
            registro.origen_alquiler_id = registro.origen_expensa_id = None
            historial = sesion.exec(select(HistorialAumento)).one()
            historial.referencia_previa = historial.periodo_debido = None
            sesion.commit()

        respuesta = self.editar(ident, reconciliar_pendiente=True)
        self.assertEqual(respuesta.status_code, 409)
        self.assertEqual(respuesta.json()["detail"]["codigo"], "REFERENCIA_PREVIA_REQUERIDA")
        self.assertEqual(self.registro(ident)["total"], 132000)
        respuesta = self.editar(ident, reconciliar_pendiente=True, referencia_previa="2026-09")
        self.assertEqual(respuesta.status_code, 200, respuesta.text)
        self.assertIsNone(respuesta.json()["fecha_ultimo_aumento"])
        self.assertEqual(respuesta.json()["periodo_base_recuperado"], "2026-09-01")
        self.assertEqual(self.registro(ident)["total"], 120000)
        self.assertEqual(self.proximo(ident)["proximo_mes"], 1)

    def test_porcentaje_requiere_confirmar_un_cero_aplicado_manualmente(self):
        ident = self.contrato()
        registro = self.registro(ident)
        original = self.eventos(ident)[0]
        respuesta = self.cliente.patch(
            f"/aumentos/historial/{original.id_historial_aumentos}", json={"alquiler_aplicado": 100000}
        )
        self.assertEqual(respuesta.status_code, 200, respuesta.text)
        conflicto = self.editar(ident, porcentaje_aumento=15)
        self.assertEqual(conflicto.status_code, 409)
        detalle = conflicto.json()["detail"]
        self.assertEqual(detalle["importes"], {"alquiler": 100000})
        self.assertEqual(self.editar(
            ident, porcentaje_aumento=16, confirmacion_reemplazo=detalle["confirmacion"]
        ).status_code, 409)
        respuesta = self.editar(ident, porcentaje_aumento=15, confirmacion_reemplazo=detalle["confirmacion"])
        self.assertEqual(respuesta.status_code, 200, respuesta.text)
        self.assertEqual(self.editar(ident, porcentaje_aumento=15).status_code, 200)
        anterior, nuevo = self.eventos(ident)
        self.assertEqual((anterior.estado, anterior.porcentaje_alquiler_aplicado), ("ANULADO", 0))
        self.assertEqual((nuevo.estado, nuevo.alquiler_aplicado), ("PENDIENTE", 115000))
        self.assertEqual(self.pagar(registro).status_code, 200)
        self.assertEqual([evento.estado for evento in self.eventos(ident)], ["ANULADO", "CONSOLIDADO"])
        self.assertEqual(self.editar(ident, tipo_aumento="SIN_AUMENTO").status_code, 200)
        self.assertEqual(self.registro(ident)["alquiler_calculado"], 115000)
        self.assertEqual(self.cliente.post(
            f'/dashboard/registros/{registro["id_registros_mensuales"]}/override', params={"alquiler_override": 999}
        ).status_code, 409)
        self.assertEqual(self.editar(ident, fecha_inicio="2026-01-13").status_code, 409)

    def test_reemplazo_icl_espera_y_cuando_llega_corrige_el_registro_existente(self):
        ident = self.contrato()
        diciembre = self.registro(ident)
        id_diciembre = diciembre["id_registros_mensuales"]
        consultas = []

        def icl(inicio, fin):
            consultas.append((inicio, fin))
            if len(consultas) < 3:
                return [], None
            return [{"fecha": inicio.isoformat(), "valor": 100}, {"fecha": fin.isoformat(), "valor": 120}], None

        with patch.object(mes_service, "_fetch_icl_bcra", side_effect=icl):
            respuesta = self.editar(ident, tipo_aumento="ICL", porcentaje_aumento=0)
            self.assertEqual(respuesta.status_code, 200, respuesta.text)
            self.assertEqual(self.pagar(diciembre).status_code, 409)
            FechaPrueba.hoy = date(2027, 1, 15)
            filas = self.filas(ident)
            enero = next(fila for fila in filas if fila["mes"] == 1)
            self.assertTrue(enero["cobro_bloqueado_icl"])
            self.assertEqual(enero["registro"]["alquiler_calculado"], 100000)
            self.assertEqual(self.pagar(enero["registro"]).status_code, 409)
            filas = self.filas(ident)
            self.assertTrue(all(fila["registro"]["alquiler_calculado"] == 120000 for fila in filas))
            self.assertTrue(all(not fila["cobro_bloqueado_icl"] for fila in filas))
            self.assertEqual(self.registro(ident, 12)["id_registros_mensuales"], id_diciembre)
            self.assertEqual([evento.estado for evento in self.eventos(ident)], ["ANULADO", "PENDIENTE"])
            self.assertEqual(consultas, [(date(2026, 9, 1), date(2026, 11, 30))] * 3)

    def test_cambiar_de_icl_a_manual_y_luego_a_sin_aumento(self):
        ident = self.contrato(tipo_aumento="ICL", porcentaje_aumento=0)

        def icl(inicio, fin):
            return [{"fecha": inicio.isoformat(), "valor": 100}, {"fecha": fin.isoformat(), "valor": 135}], None

        with patch.object(mes_service, "_fetch_icl_bcra", side_effect=icl):
            self.assertEqual(self.registro(ident)["alquiler_calculado"], 135000)
        respuesta = self.editar(ident, tipo_aumento="MANUAL", porcentaje_aumento=10)
        self.assertEqual(respuesta.status_code, 200, respuesta.text)
        self.assertEqual(self.registro(ident)["alquiler_calculado"], 110000)
        respuesta = self.editar(ident, tipo_aumento="SIN_AUMENTO", periodicidad_aumento_meses=0)
        self.assertEqual(respuesta.status_code, 200, respuesta.text)
        self.assertEqual(self.registro(ident)["alquiler_calculado"], 100000)
        self.assertIsNone(self.proximo(ident)["proximo_mes"])
        self.assertEqual([evento.estado for evento in self.eventos(ident)], ["ANULADO", "ANULADO"])

    def test_reemplazar_icl_en_espera_por_manual_conserva_el_mes_original(self):
        ident = self.contrato()
        diciembre = self.registro(ident)
        with patch.object(mes_service, "_fetch_icl_bcra", return_value=([], None)):
            self.assertEqual(self.editar(ident, tipo_aumento="ICL", porcentaje_aumento=0).status_code, 200)
        FechaPrueba.hoy = date(2027, 1, 15)
        respuesta = self.editar(ident, tipo_aumento="MANUAL", porcentaje_aumento=15)
        self.assertEqual(respuesta.status_code, 200, respuesta.text)
        fila = self.registro(ident, 12)
        self.assertEqual(fila["id_registros_mensuales"], diciembre["id_registros_mensuales"])
        self.assertEqual(fila["alquiler_calculado"], 115000)
        self.assertEqual(self.pagar(fila).status_code, 200)

    def test_icl_tardio_usa_el_tramo_debido_y_conserva_la_cadencia(self):
        FechaPrueba.hoy = date(2027, 6, 5)
        ident = self.contrato(tipo_aumento="ICL", porcentaje_aumento=0, periodicidad_aumento_meses=4)
        consultas = []

        def icl(inicio, fin):
            consultas.append((inicio, fin))
            return [{"fecha": inicio.isoformat(), "valor": 100}, {"fecha": fin.isoformat(), "valor": 120}], None

        with patch.object(mes_service, "_fetch_icl_bcra", side_effect=icl):
            self.assertEqual(self.registro(ident)["alquiler_calculado"], 120000)
            self.assertEqual(self.registro(ident)["alquiler_calculado"], 120000)
            evento, = self.eventos(ident)
            self.assertEqual((evento.periodo_debido, evento.anio, evento.mes), (date(2027, 1, 1), 2027, 6))
            self.assertEqual(consultas, [(date(2026, 9, 1), date(2026, 12, 31))])
            self.assertEqual(self.proximo(ident)["proximo_mes"], 9)

    def test_icl_tardio_nunca_modifica_un_registro_ya_pagado(self):
        ident = self.contrato(tipo_aumento="ICL", porcentaje_aumento=0)
        with patch.object(mes_service, "_fetch_icl_bcra", return_value=([], None)):
            registro = self.registro(ident)
        self.assertEqual(self.pagar(registro).status_code, 200)
        self.assertTrue(self.registro(ident)["pagado"])
        self.assertEqual(self.eventos(ident), [])
        self.assertEqual(self.registro(ident)["alquiler_calculado"], 100000)

    def test_revertir_un_pendiente_atrasado_y_sus_dependientes(self):
        ident = self.contrato()
        self.registro(ident)
        FechaPrueba.hoy = date(2027, 1, 15)
        self.assertEqual(self.registro(ident)["total"], 132000)
        respuesta = self.editar(ident, periodicidad_aumento_meses=5)
        self.assertEqual(respuesta.status_code, 200, respuesta.text)
        self.assertEqual(self.proximo(ident)["proximo_mes"], 2)
        self.assertTrue(all(fila["total"] == 120000 for fila in self.filas(ident)))

    def test_un_pago_posterior_dependiente_bloquea_la_reversion(self):
        ident = self.contrato()
        self.registro(ident)
        FechaPrueba.hoy = date(2027, 1, 15)
        enero = self.registro(ident)
        self.assertEqual(self.pagar(enero).status_code, 200)
        self.assertEqual(self.editar(ident, periodicidad_aumento_meses=5).status_code, 409)
        self.assertEqual(self.eventos(ident)[0].estado, "PENDIENTE")
        self.assertEqual(self.registro(ident)["alquiler_calculado"], 110000)

    def test_anulado_posterior_no_bloquea_un_pendiente_anterior(self):
        ident = self.contrato()
        self.registro(ident)
        diciembre = self.eventos(ident)[0]
        FechaPrueba.hoy = date(2027, 3, 15)
        self.assertEqual(self.registro(ident)["alquiler_calculado"], 121000)
        ruta = f"/aumentos/historial/{diciembre.id_historial_aumentos}"
        self.assertEqual(self.cliente.patch(ruta, json={"alquiler_aplicado": 105000}).status_code, 409)
        self.assertEqual(self.editar(ident, periodicidad_aumento_meses=4).status_code, 200)
        self.assertEqual(self.proximo(ident)["proximo_mes"], 4)
        self.assertEqual(self.cliente.patch(ruta, json={"alquiler_aplicado": 105000}).status_code, 200)
        self.assertEqual(self.registro(ident)["alquiler_calculado"], 105000)

    def test_fecha_de_inicio_y_vencimiento_conservan_registros_fuera_de_vigencia(self):
        futuro = self.contrato(fecha_inicio="2026-12-30", fecha_ultimo_aumento=None, cobra_luz=True)
        self.assertEqual(self.filas(futuro), [])
        self.assertTrue(all(fila["contrato"]["id_contratos"] != futuro for fila in self.cliente.get("/servicios/pendientes").json()))
        ident = self.contrato(cobra_luz=True)
        registro = self.registro(ident)
        self.cliente.post("/servicios/guardar", params={"id_registro": registro["id_registros_mensuales"], "luz": 1500})
        respuesta = self.editar(ident, fecha_fin="2026-11-30")
        self.assertEqual(respuesta.status_code, 200, respuesta.text)
        self.assertEqual(self.eventos(ident)[0].estado, "ANULADO")
        self.assertEqual(self.filas(ident), [])
        self.assertEqual(self.pagar(registro).status_code, 409)
        with Session(self.motor) as sesion:
            guardado = sesion.get(RegistroMensual, registro["id_registros_mensuales"])
            self.assertEqual((guardado.luz, guardado.total), (1500, 121500))
        self.assertEqual(self.editar(ident, fecha_fin="2027-01-31").status_code, 200)
        self.assertEqual(self.registro(ident)["alquiler_calculado"], 110000)

    def test_banderas_historicas_con_cero_y_reactivacion(self):
        ident = self.contrato(tipo_aumento="SIN_AUMENTO", cobra_agua=True, cobra_luz=True)
        noviembre = RegistroMensual(
            id_contratos=ident, anio=2026, mes=11, alquiler_calculado=100000, agua=0, luz=3000,
            total=103000, pagado=True,
        )
        octubre = RegistroMensual(
            id_contratos=ident, anio=2026, mes=10, alquiler_calculado=100000, agua=1000, total=101000,
        )
        with Session(self.motor) as sesion:
            sesion.add_all([noviembre, octubre])
            sesion.commit()
        atrasado = next(fila for fila in self.filas(ident) if fila["mes"] == 10)
        self.assertEqual(atrasado["estado_servicios"], "OK")
        registro = self.registro(ident)
        ident_reg = registro["id_registros_mensuales"]
        self.cliente.post("/servicios/guardar", params={"id_registro": ident_reg, "agua": 0, "luz": 600})
        self.cliente.post(f"/dashboard/registros/{ident_reg}/override", params={"expensa_override": 21000, "nota_override": "Expensa acordada"})
        respuesta = self.editar(ident, cobra_agua=False, cobra_luz=False, cobra_expensa=False, impuesto_fijo=500)
        self.assertEqual(respuesta.status_code, 200, respuesta.text)
        diciembre = self.registro(ident)
        self.assertEqual((diciembre["agua"], diciembre["luz"], diciembre["expensa_override"]), (0, 600, 21000))
        self.assertEqual(diciembre["total"], 100500)
        self.assertEqual(self.registro(ident, 10)["total"], 101000)
        historial, = self.cliente.get("/dashboard/historial-pagos").json()
        self.assertEqual((historial["total"], historial["registro"]["agua"], historial["registro"]["cobra_agua"]), (103000, 0, True))
        with Session(self.motor) as sesion:
            self.assertIsNone(sesion.exec(select(RegistroMensual).where(RegistroMensual.pagado)).one().cobra_agua)
        self.assertEqual(self.editar(ident, cobra_agua=True, cobra_luz=True, cobra_expensa=True).status_code, 200)
        self.assertEqual(self.registro(ident)["total"], 122100)
        self.assertEqual(self.registro(ident)["nota_override"], "Expensa acordada")

    def test_cambio_de_referencia_reprograma_el_pendiente(self):
        ident = self.contrato()
        self.registro(ident)
        respuesta = self.editar(ident, fecha_ultimo_aumento="2026-10-12", alquiler_base_actual=120000)
        self.assertEqual(respuesta.status_code, 200, respuesta.text)
        self.assertEqual(self.registro(ident)["alquiler_calculado"], 120000)
        self.assertEqual(self.proximo(ident)["proximo_mes"], 1)

    def test_rollback_y_concurrencia(self):
        ident = self.contrato(cobra_luz=True)
        with ThreadPoolExecutor(max_workers=4) as pool:
            rutas = ["/dashboard/mes-actual", "/servicios/pendientes"] * 2
            self.assertEqual(list(pool.map(lambda ruta: self.cliente.get(ruta).status_code, rutas)), [200] * 4)
        self.assertEqual(len(self.eventos(ident)), 1)
        with Session(self.motor) as sesion:
            registro = sesion.exec(select(RegistroMensual)).one().model_dump()
        self.cliente.post("/servicios/guardar", params={"id_registro": registro["id_registros_mensuales"], "luz": 400})
        with patch.object(contrato_service, "_actualizar_dependientes", side_effect=RuntimeError("fallo simulado")):
            with self.assertRaisesRegex(RuntimeError, "fallo simulado"):
                self.editar(ident, porcentaje_aumento=25)
        self.assertEqual(len(self.eventos(ident)), 1)
        self.assertEqual(self.eventos(ident)[0].estado, "PENDIENTE")
        self.assertEqual(self.registro(ident)["total"], 132400)
        with patch.object(dashboard.crud_historial, "consolidar_pendiente", side_effect=RuntimeError("fallo al cobrar")):
            with self.assertRaisesRegex(RuntimeError, "fallo al cobrar"):
                self.pagar(registro)
        self.assertFalse(self.registro(ident)["pagado"])
        self.assertEqual(self.eventos(ident)[0].estado, "PENDIENTE")
        with ThreadPoolExecutor(max_workers=2) as pool:
            editar = pool.submit(self.editar, ident, porcentaje_aumento=15)
            pagar = pool.submit(self.pagar, registro)
            self.assertEqual((editar.result().status_code, pagar.result().status_code), (200, 200))
        pagado = self.registro(ident)
        consolidado, = [evento for evento in self.eventos(ident) if evento.estado == "CONSOLIDADO"]
        self.assertEqual(pagado["alquiler_calculado"], consolidado.alquiler_aplicado)
        self.assertEqual(pagado["porcentaje_aumento_usado"], consolidado.porcentaje_alquiler_aplicado)


class MigracionTest(unittest.TestCase):
    def test_reconstruye_el_unique_anterior_sin_perder_datos(self):
        anterior = """
        CREATE TABLE historial_aumentos (
            id_historial_aumentos INTEGER NOT NULL PRIMARY KEY,
            id_contratos INTEGER NOT NULL REFERENCES contratos(id_contratos),
            anio INTEGER NOT NULL, mes INTEGER NOT NULL, estado VARCHAR(20) NOT NULL,
            tipo_aumento VARCHAR(20) NOT NULL, alquiler_anterior INTEGER NOT NULL,
            alquiler_propuesto INTEGER NOT NULL, alquiler_aplicado INTEGER NOT NULL,
            porcentaje_alquiler_propuesto FLOAT NOT NULL, porcentaje_alquiler_aplicado FLOAT NOT NULL,
            expensa_anterior INTEGER, expensa_propuesta INTEGER, expensa_aplicada INTEGER,
            porcentaje_expensa_propuesto FLOAT, porcentaje_expensa_aplicado FLOAT,
            coeficiente_icl FLOAT, icl_inicial FLOAT, icl_final FLOAT, fecha_icl_inicial DATE, fecha_icl_final DATE,
            fecha_creacion DATETIME NOT NULL, fecha_actualizacion DATETIME NOT NULL, fecha_consolidacion DATETIME,
            CONSTRAINT uq_historial_contrato_periodo UNIQUE (id_contratos, anio, mes),
            CONSTRAINT ck_historial_mes_rango CHECK (mes >= 1 AND mes <= 12)
        )"""
        insertar = """
        INSERT INTO historial_aumentos (
            id_historial_aumentos,id_contratos,anio,mes,estado,tipo_aumento,
            alquiler_anterior,alquiler_propuesto,alquiler_aplicado,porcentaje_alquiler_propuesto,
            porcentaje_alquiler_aplicado,fecha_creacion,fecha_actualizacion
        ) VALUES (?,1,2026,?,?,'MANUAL',100,110,110,10,10,'2026-12-01','2026-12-01')
        """
        motor = create_engine("sqlite://")
        self.addCleanup(motor.dispose)
        with motor.begin() as conexion:
            conexion.exec_driver_sql(anterior)
            conexion.exec_driver_sql(insertar, (44, 12, "PENDIENTE"))
            conexion.exec_driver_sql(insertar, (30, 11, "CONSOLIDADO"))
            anteriores = conexion.exec_driver_sql("SELECT * FROM historial_aumentos ORDER BY id_historial_aumentos").all()
            columnas = [fila[1] for fila in conexion.exec_driver_sql("PRAGMA table_info(historial_aumentos)")]
        with patch.object(db, "engine", motor):
            db.create_db_and_tables()
            db.create_db_and_tables()
        with motor.begin() as conexion:
            copia = conexion.exec_driver_sql(
                f"SELECT {', '.join(columnas)} FROM historial_aumentos ORDER BY id_historial_aumentos"
            ).all()
            self.assertEqual(copia, anteriores)
            conexion.exec_driver_sql("UPDATE historial_aumentos SET estado='ANULADO' WHERE id_historial_aumentos=44")
            conexion.exec_driver_sql(insertar, (45, 12, "PENDIENTE"))
            conexion.exec_driver_sql(insertar, (46, 12, "ANULADO"))
            with self.assertRaises(IntegrityError):
                conexion.exec_driver_sql(insertar, (47, 12, "CONSOLIDADO"))
            with self.assertRaises(IntegrityError):
                conexion.exec_driver_sql(insertar, (48, 13, "PENDIENTE"))

    def test_rollback_del_ddl_y_unicidad_mensual(self):
        motor = create_engine("sqlite://")
        self.addCleanup(motor.dispose)
        with patch.object(db, "engine", motor):
            db.create_db_and_tables()
            with motor.begin() as conexion:
                conexion.exec_driver_sql("DROP INDEX uq_historial_contrato_periodo_vigente")
                conexion.exec_driver_sql(
                    "CREATE UNIQUE INDEX uq_portable_anterior ON historial_aumentos (id_contratos, anio, mes)"
                )
                conexion.exec_driver_sql(
                    "INSERT INTO registros_mensuales (id_contratos, anio, mes, alquiler_calculado, pagado, total) "
                    "VALUES (1, 2026, 12, 100, 0, 100)"
                )
            agregar_columnas = db._agregar_columnas

            def fallo(conexion, tabla, columnas):
                if tabla == "contratos":
                    raise RuntimeError("fallo después de reconstruir el historial")
                agregar_columnas(conexion, tabla, columnas)

            with patch.object(db, "_agregar_columnas", side_effect=fallo):
                with self.assertRaisesRegex(RuntimeError, "fallo después"):
                    db.create_db_and_tables()
            with motor.begin() as conexion:
                indice, = conexion.exec_driver_sql("PRAGMA index_list(historial_aumentos)").all()
                self.assertEqual(indice[1], "uq_portable_anterior")
                with self.assertRaises(IntegrityError):
                    conexion.exec_driver_sql(
                        "INSERT INTO registros_mensuales (id_contratos, anio, mes, alquiler_calculado, pagado, total) "
                        "VALUES (1, 2026, 12, 100, 0, 100)"
                    )
            db.create_db_and_tables()


if __name__ == "__main__":
    unittest.main(verbosity=2)
