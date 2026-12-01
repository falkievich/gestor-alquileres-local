---
name: generate-commit
description: Genera un título Conventional Commits y una descripción de los cambios locales todavía no comiteados, listos para copiar.
disable-model-invocation: true
---

# Generate Commit

## Objetivo

Generar únicamente en el chat un título y una descripción de commit basados en los cambios locales todavía no comiteados.

El usuario realizará el commit manualmente.

## Restricciones

- NO ejecutar `git add`, `git commit`, `git push` ni ningún comando que modifique el repositorio.
- NO modificar, crear ni eliminar archivos.
- Analizar únicamente cambios sin comitear: staged, unstaged y archivos nuevos (incluidos los untracked relevantes).
- NO incluir cambios que ya estén comiteados.
- NO inventar información ni atribuir comportamientos no comprobados.
- Responder únicamente con el commit listo para copiar.

## Minimizar tokens

Aprovechar primero el contexto reciente del chat para entender qué se implementó, pero confirmar todo con los cambios reales del repositorio.

Priorizar estos comandos de solo lectura:

`git status --short`

`git diff --stat`

`git diff --cached --stat`

Después revisar únicamente los diffs necesarios:

`git diff --unified=1`

`git diff --cached --unified=1`

Los archivos untracked no aparecen en `git diff`: leer su contenido cuando sea necesario para describirlos.

Leer archivos completos únicamente cuando el diff no sea suficiente o el archivo sea nuevo.

NO recorrer ni analizar todo el proyecto.

## Título

Usar la convención Conventional Commits:

`tipo(alcance-opcional): descripción breve`

Reglas:

- Elegir el tipo según el cambio principal realizado; no usar siempre el mismo prefijo.
- Tipos habituales: `feat` (funcionalidad), `fix` (corrección), `refactor` (reestructuración sin cambio funcional), `perf` (rendimiento), `docs` (documentación), `style` (formato o estilo sin cambios funcionales), `test` (pruebas), `build` (build/dependencias), `ci` (integración continua), `chore` (mantenimiento).
- Usar `feat`, no `feature/`. Los prefijos `feature/` y `bugfix/` corresponden habitualmente a nombres de ramas.
- El alcance `(scope)` es opcional. Usarlo solo cuando identifique claramente un módulo o componente, por ejemplo `feat(voces):`.
- Redactar la descripción en español, en minúsculas, con un verbo de acción en presente de valor imperativo: `agrega`, `corrige`, `simplifica`, `unifica`, `actualiza`.
- Sin punto final, sin CamelCase ni PascalCase en la descripción, salvo nombres técnicos propios cuando sean necesarios.
- Priorizar un título de 50 caracteres o menos en total; superar ligeramente ese límite solo si es imprescindible para mantener claridad.
- Si se modificaron muchas áreas, resumir el propósito o cambio predominante en vez de enumerar funcionalidades en el título. Explicar los detalles en el cuerpo.
- Elegir un solo tipo representativo. No inventar varios prefijos para un mismo commit.

Ejemplos:

`feat(voces): agrega selección jurídica con llm`

`fix(api): corrige errores de respuesta json`

`refactor(llm): reorganiza servicios por módulo`

`docs: actualiza documentación de arquitectura`

## Descripción

Usar encabezados de área solo cuando correspondan a los archivos modificados, por ejemplo `BACKEND`, `FRONTEND`, `INFRAESTRUCTURA`, `DOCUMENTACIÓN`.

Debajo de cada área, indicar cada archivo o grupo de archivos modificados y resumir sus cambios.

- Mantener las rutas completas.
- Si un archivo es nuevo, agregar `(nuevo)`.
- Se pueden agrupar archivos cuando hayan recibido cambios relacionados o equivalentes.
- Para cada archivo o grupo, usar normalmente entre 1 y 4 líneas de cambios, según su importancia.
- Explicar qué cambió y, cuando aporte valor, para qué.
- Mantener un nivel técnico intermedio y mencionar funciones, clases o variables cuando sea relevante.
- Priorizar cambios funcionales, de arquitectura, validación y configuración; evitar detalles triviales, redundancias y explicaciones línea por línea.
- No dedicar apartados a tests salvo que constituyan el propósito principal del commit.
- Terminar con `RESULTADO` y entre 2 y 4 líneas que sinteticen las consecuencias principales, sin prometer beneficios no verificables.

## Formato de salida obligatorio

IMPORTANTE: La respuesta completa debe ir dentro de UN ÚNICO bloque de código Markdown con etiqueta `md`, usando delimitadores de triple acento grave. Es obligatorio incluso si el chat del IDE normalmente renderiza Markdown.

El bloque de código debe permitir copiar el contenido literalmente, conservando los guiones `- `, rutas, saltos de línea y espacios. No presentar listas renderizadas fuera del bloque.

Reglas:

- NO usar negritas, cursivas, tablas ni emojis dentro del commit.
- NO usar `*` ni `•` como viñetas: cada cambio comienza literalmente con `- `.
- NO agregar comentarios, explicaciones ni introducciones antes o después del bloque.
- Escribir el título como primera línea y dejar una línea en blanco antes del cuerpo.
- Escribir los encabezados de sección y rutas como texto simple, sin `#`.
- Conservar nombres técnicos literales cuando sea importante, sin necesidad de rodearlos de backticks dentro del bloque.

Ejemplo de respuesta (todo dentro de un único bloque `md`):

~~~md
feat(voces): agrega selección jurídica con llm

BACKEND

app/services/voces/seleccion_service.py (nuevo)
- Incorpora selección de voces jurídicas a partir de candidatos detectados.
- Valida las evidencias y la clasificación devueltas por el modelo.

app/routers/voces.py
- Integra la selección jurídica con el endpoint existente.
- Incorpora derivación al proveedor de desborde cuando corresponde.

DOCUMENTACIÓN

README.md
- Actualiza la documentación de la nueva funcionalidad.

RESULTADO
- Selección de voces con contexto jurídico y validación estructurada.
- Integración con la infraestructura LLM existente.
~~~