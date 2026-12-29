---
name: company-agent
description: Opera proyectos con Codex y company-agent 0.5.0 usando un ERP SQLite auditable, Kick-Off obligatorio y revisiones independientes.
---

# Operar company-agent 0.5.0 desde Codex

**Regla de trabajo.** Codex diseña, implementa y verifica los artefactos del proyecto. Python administra SQLite, valida contratos y registra puertas. No llames APIs de IA desde Python, no solicites claves y usa un turno de Codex cada vez.

## Flujo diario obligatorio

El ciclo es `init -> doctor -> kickoff/plan -> review/approve board -> siguiente -> critic/polish -> report -> close`.

1. Sitúate en la raíz del proyecto objetivo. Usa únicamente `.company-agent/erp.db` y pasa `--db` en cada comando. No sobrescribas expedientes de otros proyectos.
2. Inicializa y comprueba la instalación y la migración:

```powershell
$installed = Get-Command company-agent -CommandType Application -ErrorAction SilentlyContinue
if ($installed) {
  $c = $installed.Source
} elseif (Test-Path (Join-Path (Get-Location) ".venv/Scripts/company-agent.exe")) {
  $c = (Resolve-Path (Join-Path (Get-Location) ".venv/Scripts/company-agent.exe")).Path
} else {
  $c = "C:\Users\mjriezu\OneDrive - e-ms arquitectos\Escritorio\Multinacional\.venv\Scripts\company-agent.exe"
}
if (-not (Test-Path -LiteralPath $c)) { throw "No encuentro company-agent; ejecuta doctor con la ruta del ejecutable disponible." }
$db = Join-Path (Get-Location) ".company-agent/erp.db"
& $c --db $db init
& $c --db $db doctor
```

3. Diseña un pliego propio de Producto/Diseño. Separa lo solicitado, las mejoras propuestas por el equipo, lo excluido, criterios verificables y riesgos con mitigación. Construye una WBS atómica con ramas paralelas y hitos `kickoff`, `mvp`, `pulido` y `cierre`. En perfil `estudio` parte de 20 tareas como mínimo; `estandar` exige 12 y `rapido` 3. No conviertas el prompt del usuario directamente en el plan.

Ejemplo de encargo para iniciar un producto nuevo:

> Encargo: Crea una aplicación local de inventario para 10 000 referencias. El usuario debe importar CSV, corregir errores por fila, buscar y filtrar, y exportar CSV reproducible. Propón además accesibilidad completa por teclado, recuperación de archivos corruptos, métricas de rendimiento, validación de datos límite y pruebas de permisos. Excluye nube, pagos y sincronización. Aceptación: importación de 10 000 filas en menos de 3 segundos en el equipo objetivo, navegación de los flujos principales por teclado y exportación estable. Riesgo: CSV malformado; mitigación: parser estricto y reporte de fila.

4. Guarda `.company-agent/kickoff.json` con este formato base. Completa `plan` con las listas reales; el objeto siguiente es solo la forma del pliego, no un plan válido vacío.

```json
{
  "perfil": "estudio",
  "pliego": {
    "requisitos_usuario": ["Aplicación local de inventario"],
    "requisitos_propuestos": ["Accesibilidad por teclado", "Rendimiento con 10000 filas", "Recuperación ante archivos corruptos"],
    "no_alcance": ["Sin nube", "Sin pagos"],
    "criterios_aceptacion": ["Importación menor a 3 s", "Exportación CSV reproducible"],
    "riesgos": [{"riesgo": "CSV malformado", "mitigacion": "Parser estricto y reporte de fila"}]
  },
  "plan": {"departments": [], "employees": [], "tasks": [], "dependencies": []}
}
```

Importa el Kick-Off y detén la producción para revisión explícita del usuario:

```powershell
& $c --db $db kickoff --archivo .company-agent/kickoff.json --perfil estudio --stop-after-kickoff
& $c --db $db consejo
```

Presenta el pliego, la cantidad de tareas, las ramas y los hitos. Espera la aprobación humana y registra exactamente esa decisión:

```powershell
& $c --db $db aprobar-kickoff
```

5. Reclama un turno y lee el objeto completo. Si devuelve `AWAITING_BOARD`, `IDLE` o una escalación, detén esa rama y consulta al usuario.

```powershell
$turno = & $c --db $db siguiente | ConvertFrom-Json
$turno | ConvertTo-Json -Depth 100
```

Trabaja en los archivos reales del proyecto. El payload de respuesta debe satisfacer el schema y declarar archivos comprobables en `artefactos`, por ejemplo `{"artefactos":[{"ruta":"src/app.py","sha256":"..."}]}`. Calcula el SHA-256 en disco después de escribir el archivo. La entrega se escribe con exactamente `informe_humano`, `payload_json` y `tipo_esquema`:

```powershell
& $c --db $db entregar --run-id $turno.run_id --archivo .company-agent/respuesta.json
```

Los archivos anteriores a `runs.started_at` se marcan `IMPORTED` / `PREEXISTENTE`; no los presentes como producción nueva. Solo usa `audit_existing: true` si la tarea es una auditoría explícita de esos archivos.

6. Atiende `CRITIC_PASS` y los rechazos con otra ronda de corrección y verificación. `quality_reviews` conserva el número de ronda, puntuaciones, issues y veredicto. Atiende escalaciones antes de reintentar. No cierres el proyecto con gates o casos abiertos.
7. `CEO_OK` queda en espera de una decisión BOARD por defecto. No firmes como autor. Solo usa el flag global explícito `--allow-mock-ceo` si el usuario pidió una firma simulada; esta queda marcada `SIMULADO`.
8. Genera el informe auditable en Markdown y JSON, revisa el diff entre versiones y cierra solo cuando el Consejo y el usuario estén conformes:

```powershell
& $c --db $db report --json .company-agent/report.json --markdown .company-agent/report.md
& $c --db $db estado
& $c --db $db consejo
& $c --db $db close
```

## Diagnóstico y compatibilidad

`doctor` informa versión exacta, paquete activo, ejecutable en PATH, instalaciones Python detectables, `PRAGMA user_version` y comprobación de claves foráneas. Si muestra otra ruta antes que el entorno del proyecto, invoca el ejecutable absoluto.

`init` migra bases v2/v3 a esquema v4 sin recrear tablas de negocio. La migración es idempotente. Conserva una copia antes de una actualización operativa. `report` genera el resumen desde el ERP: planning_runs, cronología por empleado/departamento, artefactos PRODUCIDO/IMPORTED, rondas críticas, versiones, firmas simuladas/reales y escalaciones.

`close` marca el expediente como cerrado solo si todas las tareas están DONE y no quedan escalaciones abiertas. No se pueden reclamar turnos una vez cerrado.

Perfiles disponibles: `rapido`, `estandar` y `estudio`. Ajusta el JSON de Kick-Off y selecciona `--perfil`; no edites SQLite manualmente. El flag anti-mock está apagado por defecto. Para un ensayo simulado:

```powershell
& $c --db $db --allow-mock-ceo siguiente
```

El flag debe usarse de manera consistente en las invocaciones donde se ejecute el motor. Informa en el reporte que la aprobación fue simulada.
