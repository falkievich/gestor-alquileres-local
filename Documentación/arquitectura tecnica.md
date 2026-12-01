# Arquitectura técnica — Depto Manager

Este documento explica CÓMO está implementado internamente el sistema.
El QUÉ (reglas de negocio funcionales) está en `especificacion funcional.md`,
el modelo de datos en `modelo de datos.md` y las convenciones visuales en
`convenciones ui.md`.

---

## Stack

### Frontend

| Pieza | Versión | Uso |
| --- | --- | --- |
| React | ^19 | UI |
| React DOM | ^19 | render |
| TypeScript | ~5.9 | lenguaje |
| Vite | ^8 (beta) | build tool y dev server |
| Tailwind CSS | ^4 | estilos (plugin `@tailwindcss/vite`) |
| Axios | ^1.x | HTTP client |
| Lucide React | ^0.577 | íconos |
| react-router-dom | ^7 | navegación por pestañas |

Build de producción: `tsc -b && vite build` → salida en `frontend/dist/` (la
sirve el backend FastAPI).

### Backend

| Pieza | Versión | Uso |
| --- | --- | --- |
| Python | 3.13 (embebido en el portable) | runtime |
| FastAPI | 0.111 | framework HTTP |
| SQLModel | 0.0.19 | ORM (models + Pydantic schemas) |
| SQLAlchemy | 2.0 (dependencia de SQLModel) | motor de acceso |
| Pydantic | 2.x | validación y schemas |
| Uvicorn | 0.29 | servidor ASGI |
| httpx | 0.27 | llamada a la API del BCRA |
| python-multipart | 0.0.9 | upload de adjuntos |
| aiofiles | 23.2.1 | I/O de archivos |

### Base de datos

- **SQLite** (archivo local) en `base_de_datos/alquileres.sqlite`.
- Acceso vía SQLModel/SQLAlchemy; `check_same_thread=False`.
- Sin servidor externo; el archivo es portable y copiable.

---

## Organización del código

```
backend/
├── app/
│   ├── main.py            # app FastAPI, CORS, routers, frontend estático, arranque portable
│   ├── db.py              # engine SQLite, rutas, create_db_and_tables + migraciones aditivas
│   ├── model/models.py    # tablas SQLModel + schemas Pydantic (Create/Update/Read)
│   ├── crud/              # acceso a datos por entidad (contratos, registros, historial_aumentos, ...)
│   ├── service/           # preparación mensual, aumentos y sincronización contractual
│   └── routers/           # endpoints por área
└── test/                  # smoke tests (scripts Python de verificación)

frontend/
├── src/
│   ├── App.tsx            # layout + rutas (BrowserRouter, NavLink por pestaña)
│   ├── index.css          # Tailwind + estilos de impresión + clase .modal-grande
│   ├── lib/
│   │   ├── api.ts         # axios (baseURL según entorno)
│   │   ├── types.ts       # interfaces, tipos de union, constantes (MESES, PISOS), helpers de formato
│   │   └── ui.tsx         # ModalShell, ToastProvider, Label/Asterisco, ErrorCamposModal
│   └── pages/             # Dashboard, Departamentos, Inquilinos, Contratos, Servicios, Aumentos
└── dist/                  # build de producción (servido por FastAPI en modo portable)
```

Responsabilidades:

- **routers/** — endpoints HTTP, validaciones de entrada, códigos de error.
  La lógica de negocio pesada vive en `service/mes_service.py` (aumentos, ICL,
  registros, vigencia) y en `service/contrato_service.py` (sincronización
  al editar). El cierre sigue en `crud/contratos.py`.
- **crud/** — persistencia con SQLModel; usan `model_dump(exclude_unset=True)`
  para updates parciales.
- **model/models.py** — cada tabla define además sus schemas `*Create`,
  `*Update` y `*Read` de Pydantic.
- **db.py** — crea la carpeta y el archivo de DB, `SQLModel.metadata.create_all`
  y migraciones aditivas de columnas al arrancar.

### Servido del frontend

- `main.py` monta `/assets` con StaticFiles y un catch-all `GET /{path}` que
  sirve los archivos de `frontend/dist` (fallback a `index.html`, SPA).
- En desarrollo, Vite corre en 5173 con CORS para `localhost:5173/3000`.
- La API expone además `GET /health` y la documentación automática en
  `http://localhost:8000/docs`.

---

## Flujo mensual de registros

Dashboard y Servicios llaman a `preparar_registro_mes()` para el período
actual. El servicio verifica el inicio, el vencimiento y el estado del
contrato. El mes de vencimiento sigue incluido. Si hay un aumento aplicable,
crea el evento o actualiza el registro existente antes de confirmar la
transacción. Puede retomar un reemplazo ICL del período original aunque haya
cambiado el mes.

`total_efectivo_registro()` calcula el total sobre los importes efectivos.
Los overrides son valores absolutos y tienen prioridad sobre el calculado.
Los conceptos desactivados quedan fuera del total aunque sus importes se
conserven. Para pagados, las vistas usan el total persistido y los importes
del propio registro. Una bandera histórica desconocida no se completa a
partir del contrato actual. La presencia de un monto, incluido cero,
permite mostrar ese concepto.

Los atrasados de contratos activos y dentro de vigencia se listan con
`atrasado: true`. Consultarlos no crea meses anteriores. Los endpoints de
cobro, ajustes y Servicios validan la vigencia del registro antes de
escribir. Los registros mensuales pagados quedan protegidos.

### Sincronización de una edición

`crud/contratos.py` delega en `service/contrato_service.py`. El servicio
compara campos efectivos y reúne los registros y aumentos del contrato.
Sincroniza los campos afectados y el total sin alterar ajustes absolutos
ni notas. Una corrección exclusiva de base conserva los importes atrasados
y puede recalcular el pendiente del mes actual con su factor vigente.

`PUT /contratos/{id}` acepta estos campos adicionales.

| Campo | Uso |
| --- | --- |
| `reconciliar_pendiente` | Evalúa el pendiente con la configuración guardada, incluso si el resto del cuerpo está vacío. |
| `referencia_previa` | Informa una referencia comprobada en formato `AAAA-MM-DD`, `AAAA-MM` o `inicio` si faltan datos anteriores. |
| `confirmacion_reemplazo` | Devuelve el token del conflicto cuando se confirma reemplazar un importe aplicado manualmente. |

La respuesta de éxito conserva el esquema de contrato. Si falta la
referencia o la corrección desplaza un importe manual, el `409` incluye
un código para presentar el paso correspondiente en el editor. Cambiar la
configuración o el evento invalida una confirmación incompatible.

La reversión toma los importes anteriores del evento y verifica cuáles
registros dependen de ellos. Un evento nuevo conserva una instantánea de la
referencia previa y enlaza sus importes por concepto. Una fila anterior a
la migración requiere evidencia suficiente. La igualdad de montos en un
mes posterior no basta para atribuirle el origen. Un cobro dependiente
confirmado, un evento posterior vigente o una procedencia ambigua impiden
la reversión. Un registro que queda fuera de vigencia permanece guardado.

## Aumentos

### Calendario y aplicación

`proximo_periodo()` comparte el calendario entre generación y proyección.
Parte del período contractual del último evento, de una referencia
anterior verificable o del inicio. Las fechas del evento efectivo se
conservan por separado. La generación permite como máximo un vencimiento
atrasado por mes en curso. Para el siguiente ciclo avanza por la secuencia
contractual hasta el primer vencimiento posterior al mes procesado.
`SIN_AUMENTO`, periodicidad cero y `MANUAL` con porcentaje cero no generan
eventos automáticos.

Al preparar el mes, el servicio guarda una propuesta vigente, actualiza
las bases y modifica o crea el registro mensual. Un registro ya pagado
impide aplicar un aumento en ese período. Las filas `ANULADO` preservan el
estado de auditoría del evento retirado y quedan fuera de las consultas
operativas, también al buscar un aumento posterior o un evento para pagar.

El `PATCH` de un pendiente conserva la propuesta y cambia el importe
aplicado. Actualiza solo los conceptos editados y los registros posteriores
abiertos que derivan del evento. Para datos anteriores a la migración, la
edición directa del aumento conserva la compatibilidad con registros
posteriores cuyo calculado todavía coincide con el aplicado previo.
El pago de su registro consolida el evento mediante el mismo commit que
marca el registro pagado.

### Transacciones

SQLite usa `BEGIN IMMEDIATE` para serializar la lectura y escritura de
dependencias. La edición, la preparación mensual y el pago tienen un
commit por operación. Si se necesita ICL, se libera el bloqueo antes de
consultar el BCRA y se vuelve a planificar bajo bloqueo usando el tramo
solicitado. Una espera ICL que nace de una corrección persiste el período
debido y, si se debe reemplazar un cobro en su mismo mes, el período
efectivo. Dashboard comunica los cobros bloqueados por esa espera.

## ICL técnico

- Endpoint del BCRA: `https://api.bcra.gob.ar/estadisticas/v4.0/Monetarias/40`
  (variable monetaria 40 = ICL). Parámetros `Desde` / `Hasta` en `YYYY-MM-DD`.
- `_fetch_icl_bcra(fecha_desde, fecha_hasta)`: GET httpx con **timeout 10 s** y
  `verify=False` (sin verificar el certificado del BCRA); parsea
  `results[0].detalle[]` con items `{fecha, valor}`.
- `_calcular_icl_aumento(contrato, base_anio, base_mes, proximo_anio,
  proximo_mes)`:
  - El tramo empieza el primer día del mes que se obtiene al restar la
    periodicidad al período debido. Termina el último día del mes anterior
    a ese vencimiento.
  - **condiciones de `icl_pendiente`:** error de API; `fecha_hasta` posterior
    a la fecha del sistema; falta el valor publicado para `fecha_hasta`; o
    falta el inicial (con fallback: si no existe valor en la fecha exacta, se
    usa el primer valor publicado del rango).
  - resultado: `coeficiente = icl_final / icl_inicial` (redondeo a 6
    decimales), `porcentaje`, `alquiler_nuevo = round(base_actual *
    coeficiente)`, `expensa_nueva` si cobra expensa, `fecha_icl_inicial/final`,
    `ultima_fecha_disponible_bcra` y `dias_faltantes`.
- `calcular_proximo_aumento()` lo integra con los flags de UI:
  `icl_calculado = fecha_vigencia > hoy` (calculado pero no vigente todavía);
  `icl_aplicable = fecha_vigencia <= hoy`.
- **Persistencia:** al aplicarse el aumento, `historial_aumentos` congela
  `icl_inicial`, `icl_final`, `coeficiente_icl`, `fecha_icl_inicial`,
  `fecha_icl_final`. MANUAL deja esos campos NULL; expensa NULL si no cobra.
- Errores: cualquier problema (status != 200, JSON vacío, excepción) se
  transforma en "pendiente" con mensaje. Si proviene de una corrección,
  el registro queda bloqueado hasta completar el reemplazo.

---

## Endpoints principales

- Dashboard:
  - `GET /dashboard/mes-actual` — cobros del mes + atrasados (flag `atrasado`).
  - `GET /dashboard/historial-pagos?anio&mes&id_inquilinos` — pagados,
    orden descendente (más nuevo primero).
  - `POST /dashboard/registros/{id}/pagado` confirma el cobro y consolida el
    aumento. Devuelve 400 por servicios requeridos sin cargar y 409 por
    vigencia o recálculo ICL pendiente.
  - `POST /dashboard/registros/{id}/override` ajusta un registro abierto y
    vigente.
- Servicios:
  - `GET /servicios/pendientes` — contratos activos con agua/luz, mes actual
    + atrasados.
  - `POST /servicios/guardar?id_registro&agua&luz` — 400 si pagado, 409 fuera
    de vigencia.
- Contratos: `GET/POST /contratos/`, `GET/PUT/DELETE /contratos/{id}`,
  `GET /contratos/{id}/tiene-pagos`, `POST /contratos/{id}/cerrar`,
  `POST/GET /contratos/{id}/archivo` (PDF/DOCX).
- Aumentos: `GET /aumentos/` (próximos), `GET /aumentos/historial?estado=...`
  (fuente de verdad), `PATCH /aumentos/historial/{id}` (modificar pendiente).
- Backup: `POST /backup/` y `GET /backup/` (carpeta `backups/`).

---

## Pendientes anteriores: técnica y flags

- Dashboard: la respuesta marca `atrasado: True` en los registros anteriores;
  el frontend separa `atrasados` / `actuales` y compone las filas como
  `[...atrasados, ...actuales]` (antiguos → recientes primero). También
  calcula el encabezado del mes con los registros "frescos".
- Aumentos: `GET /aumentos/historial` calcula por fila
  `atrasado = (anio, mes) < hoy` y
  `se_puede_modificar` requiere vigencia y que no haya otro aumento activo
  posterior ni un reemplazo ICL por resolver.
- Acciones por fila usan dos ids distintos por diseño:
  - `id_registros_mensuales` para operaciones de cobro/override/servicios
    (la fila es un registro mensual);
  - `id_historial_aumentos` para modificar un aumento PENDIENTE
    (la fila es un evento del historial).
- El frontend ofrece el pago cuando el registro sigue abierto, los
  servicios están listos y el campo `cobro_bloqueado_icl` es falso. La
  selección masiva de ajustes excluye los atrasados.

---

## Integridad, migraciones y compatibilidad

- El arranque crea o migra las tablas dentro de una transacción SQLite.
  Las columnas nuevas son aditivas y no se rellenan datos históricos por
  aproximación.
- En bases con el `UNIQUE` global de `historial_aumentos`, la migración
  reconstruye la tabla, verifica la copia de los datos y conserva sus IDs.
  Instala un índice único parcial por contrato y período para
  `PENDIENTE` y `CONSOLIDADO`, junto con el `CHECK` de mes.
- La unicidad mensual cuenta con un índice por contrato y período. Si se
  detectan duplicados heredados, se conservan las filas, se informa el
  conflicto y la capa de servicio protege las operaciones afectadas.
- `ultimo_aumento_anio/mes` y `porcentaje_aumento_usado` se mantienen por
  compatibilidad. El historial vigente identifica la propuesta y su estado.
- SQLite usa las claves foráneas declaradas como referencias del modelo.
  Las rutas verifican las dependencias que se modifican.
