# Company Agent

### Un sistema local para coordinar trabajo con agentes de IA y dejar un expediente verificable

`company-agent` convierte un encargo en un plan de trabajo jerárquico, mueve las tareas según sus dependencias y registra cada entrega, revisión y decisión en SQLite. El proyecto combina trabajo asistido por Codex con un motor Python que valida contratos y conserva el historial.

> **Estado del proyecto:** versión `0.5.0`. Python 3.11 o posterior. El flujo de Codex opera sin llamadas remotas de IA desde Python.

---

## ¿Qué problema resuelve?

Cuando varios agentes colaboran en un proyecto, no basta con generar tareas: también hace falta saber qué puede avanzar, qué depende de qué, si una entrega cumple su contrato y quién autorizó una excepción.

Company Agent aporta esa capa de coordinación. Puedes definir un pliego y una WBS, asignar tareas a una estructura de departamentos y empleados, ejecutar turnos y revisar el expediente completo. Una base SQLite guarda el estado y la trazabilidad; los contratos JSON Schema y las puertas de revisión ayudan a controlar las entregas.

## Cómo funciona

```mermaid
flowchart LR
    A[Encargo y pliego] --> B[Plan y dependencias]
    B --> C[Revisión del Kick-Off]
    C --> D[Turno elegible]
    D --> E[Entrega JSON]
    E --> F[AUTHOR y QA_PASS]
    F -->|Aprobada| G[Desbloquea dependientes]
    F -->|Rechazada| H[Reintento o Consejo]
    H --> D
    G --> I[Informe auditable]
    H --> I
    subgraph Local
      J[(SQLite)]
      B -. plan .-> J
      D -. ejecución .-> J
      E -. versión y firmas .-> J
      I -. historial .-> J
    end
```

1. **Define el trabajo.** El Kick-Off reúne requisitos del usuario, propuestas, exclusiones, criterios de aceptación y riesgos. El plan especifica departamentos, empleados, tareas y dependencias.
2. **Revisa antes de ejecutar.** En el flujo estricto, el Kick-Off se detiene para que una persona revise y apruebe el plan.
3. **Avanza por turnos.** El motor reclama una tarea elegible y entrega el contexto necesario. Codex trabaja en los archivos y presenta una respuesta JSON.
4. **Valida y registra.** Las puertas comprueban entregas y contratos. Un rechazo conserva evidencia y puede llevar a un reintento o a una escalación para decisión humana.
5. **Cierra con un informe.** El informe reúne tareas, versiones, firmas, rondas críticas y escalaciones.

## Funcionalidades

- Planes jerárquicos con dependencias entre tareas y entregables.
- Kick-Off estructurado con perfiles `rapido`, `estandar` y `estudio`.
- Flujo de trabajo para Codex con reclamación y entrega por turnos.
- Persistencia local en SQLite, transacciones y migraciones de esquema.
- Validación de entregas mediante JSON Schema 2020-12.
- Puertas configurables, como `AUTHOR`, `QA_PASS`, `CRITIC_PASS` y `CEO_OK`.
- Reintentos, backoff, leases, presupuesto y recuperación de ejecuciones interrumpidas.
- Escalaciones al Consejo, con decisiones humanas registradas.
- Informes auditables en Markdown y JSON.
- Proveedor mock para ensayos reproducibles y compatibilidad local con endpoints OpenAI compatibles.

## Inicio rápido

### Requisitos

- Python 3.11 o posterior
- SQLite con soporte para funciones JSON
- [uv](https://docs.astral.sh/uv/) (recomendado) o un instalador compatible con `pyproject.toml`

### Instalar desde el código fuente

```powershell
uv venv
uv pip install -e ".[test]"
```

En Linux o macOS también puedes activar `.venv` y ejecutar `pip install -e '.[test]'`.

### Ejecutar el Piloto Cero

El piloto usa el proveedor mock y una base local. Desde PowerShell:

```powershell
$env:COMPANY_DB = ".company-agent/piloto.sqlite3"
company-agent init
company-agent piloto
company-agent tick -n 10
company-agent estado
company-agent informe
```

En el piloto, las tareas de catálogo e integración alimentan un hito. El ejemplo incluye una entrega rechazada por QA, reintentos y una escalación que se resuelve desde el Consejo.

## Usar el flujo de Codex

La instalación incluye [SKILL.md](SKILL.md), con el procedimiento completo para usar el framework desde Codex. En resumen:

```powershell
$db = Join-Path (Get-Location) ".company-agent/erp.db"
company-agent --db $db init
company-agent --db $db doctor
company-agent --db $db kickoff --archivo .company-agent/kickoff.json --perfil estudio --stop-after-kickoff
company-agent --db $db consejo
```

Después de revisar el pliego y el plan, registra la aprobación humana y procesa turnos:

```powershell
company-agent --db $db aprobar-kickoff
$turno = company-agent --db $db siguiente | ConvertFrom-Json
$turno | ConvertTo-Json -Depth 100
```

Codex trabaja con el contexto del turno y guarda una respuesta en `.company-agent/respuesta.json`, con esta forma:

```json
{
  "informe_humano": "Se completó y verificó la tarea.",
  "payload_json": { "resultado": "ok" },
  "tipo_esquema": "hito"
}
```

Entrega usando el `run_id` devuelto por `siguiente`:

```powershell
company-agent --db $db entregar --run-id $turno.run_id --archivo .company-agent/respuesta.json
company-agent --db $db estado
company-agent --db $db report --json .company-agent/report.json --markdown .company-agent/report.md
```

Repite `siguiente` y `entregar` para los turnos elegibles. Si aparece `AWAITING_BOARD`, consulta `consejo` y espera la decisión humana antes de resolver la escalación. `IDLE` significa que no hay trabajo elegible en ese momento; revisa el estado y las escalaciones antes de cerrar.

> La CLI busca por defecto `.company-agent/erp.db` desde el directorio actual. En proyectos reales, usa una base distinta por proyecto y pasa `--db` en cada comando. No subas la carpeta `.company-agent/`: puede contener datos privados del expediente.

## Comandos principales

| Comando | Para qué sirve |
| --- | --- |
| `init` | Crear o migrar el esquema SQLite. |
| `doctor` | Revisar instalación, ejecutable activo y esquema. |
| `kickoff` | Registrar el pliego y el plan inicial. |
| `aprobar-kickoff` | Registrar la aprobación humana del Kick-Off. |
| `siguiente` / `entregar` | Reclamar un turno para Codex y registrar la respuesta. |
| `piloto` | Crear el Piloto Cero reproducible. |
| `planificar` / `importar-plan` | Crear o validar un plan. |
| `tick` | Ejecutar tareas con el proveedor configurado. |
| `estado` / `ejecucion` / `entrega` | Consultar tareas, intentos, entregas y firmas. |
| `bloqueadas` / `desbloquear` | Inspeccionar bloqueos de datos y reactivar una tarea tras verificarla. |
| `consejo` / `resolver` | Consultar escalaciones y registrar decisiones humanas. |
| `presupuesto` | Consultar o ajustar topes de consumo. |
| `informe` / `report` | Consultar o exportar el informe acumulado. |
| `close` | Cerrar el expediente si todas las tareas están completas y no hay escalaciones abiertas. |

Consulta todos los argumentos con:

```powershell
company-agent --help
company-agent kickoff --help
```

## Arquitectura

```text
src/company_agent/
├── agents/   Planes de ejemplo y roles de agente
├── cli/      Comandos, Consejo, entregas e informes
├── core/     Planificación, contratos, estado y motores de ejecución
├── db/       Esquema SQLite, conexiones y repositorios
├── gates/    Puertas de auditoría y validación
└── llm/      Proveedores mock y compatibilidad OpenAI
```

El motor y el proveedor se pueden usar por separado. En el modo Codex, Python administra el plan, el estado, la validación y la persistencia; Codex produce el trabajo en la sesión. En el modo `tick`, el proceso Python puede usar el proveedor mock o un endpoint local configurado.

## Configuración

Las opciones se leen desde las variables de entorno del proceso. `.env.example` documenta los valores disponibles; el programa no carga archivos `.env` automáticamente.

| Variable | Valor predeterminado | Descripción |
| --- | --- | --- |
| `COMPANY_DB` | `.company-agent/erp.db` | Ruta de la base SQLite. |
| `COMPANY_PROVIDER` | `mock` | Proveedor `mock` u `openai`. |
| `COMPANY_GLOBAL_MICRO` | `1000000` | Tope global inicial en microunidades. |
| `COMPANY_DAILY_MICRO` | `100000` | Tope diario inicial en microunidades. |
| `COMPANY_LEASE_SECONDS` | `3600` en Codex; `120` en tick | Duración de la reclamación de tarea. |
| `COMPANY_BACKOFF_SECONDS` | `0` | Espera entre rechazos funcionales. |
| `COMPANY_MAX_TASKS` | `50` | Límite de tareas en un plan. |
| `COMPANY_MAX_DEPTH` | `5` | Profundidad máxima del árbol organizativo. |

Para el adaptador compatible con OpenAI, revisa las variables adicionales en `.env.example`. Las llamadas remotas no están habilitadas en el flujo de Codex; ese flujo no solicita ni utiliza claves de API.

## Auditoría y límites

- Las entregas, firmas, intentos, decisiones y costes registrados se conservan en SQLite.
- El SHA-256 de una entrega sirve para comprobar integridad; no certifica quién la produjo.
- Los costes `0` del modo Codex indican que la aplicación no registró una llamada facturable desde Python. No representan el uso ni las cuotas de una suscripción de Codex.
- La ejecución de una llamada externa puede repetirse si el proceso se interrumpe antes de persistir la respuesta. El sistema no promete ejecución exactamente una vez.
- `CEO_OK` espera una decisión BOARD de forma predeterminada. `--allow-mock-ceo` permite una firma simulada, que queda identificada como `SIMULADO`.
- El archivo SQLite puede contener prompts, instrucciones y datos del proyecto. Protégelo junto con sus copias de seguridad.

## Desarrollo

Instala dependencias de desarrollo y ejecuta la suite:

```powershell
uv pip install -e ".[test]"
python -m pytest -q
```

## Licencia

Este repositorio todavía no incluye un archivo de licencia. Añade una licencia antes de presentarlo como reutilizable por terceros.

---

**Hecho para experimentar con coordinación multiagente, ejecución controlada y trazabilidad local.**
