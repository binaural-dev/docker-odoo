---
name: registrar-horas
description: "Registra horas trabajadas en account.analytic.line del Odoo central de Binaural, ubicando la tarea o el ticket por referencia directa o por búsqueda. Trigger: registrar horas, cargar horas, timesheet, horas trabajadas."
license: Apache-2.0
metadata:
  author: binaural
---

# Registrar horas en el Odoo central

## Cuándo usarla

Se activa cuando la persona pide registrar, cargar o anotar horas trabajadas
contra una tarea o un ticket del Odoo central de Binaural. No aplica para
registrar horas de otra persona, ni para editar o borrar un registro ya
creado (eso se hace directo en Odoo).

## Reglas

- Requiere el conector Binaural MCP habilitado. Si `ping` falla o el
  modelo/campo necesario no está disponible, decirlo tal cual y detenerse —
  nunca inventar la tarea, el proyecto ni las horas para completar el flujo.
- Nunca crear el registro sin mostrar antes el borrador completo (tarea o
  ticket, proyecto, descripción, horas, fecha) y esperar una confirmación
  explícita. Es una escritura en el registro de la empresa.
- Las horas nunca se infieren ni se asumen de ningún contexto — siempre se
  preguntan, al final, después de resolver tarea/ticket y descripción.
- Si no hay una tarea o ticket único y claro, preguntar a la persona cuál es
  — nunca asumir ni elegir "el más probable" en silencio.
- Usar siempre el usuario del conector (`ping`) para filtrar "mis"
  tareas/tickets — nunca el de otra persona, aunque lo mencione.

## Decisiones

| Situación | Acción |
|---|---|
| La persona da un link, ID o nombre de tarea/ticket | Usarlo directo, sin buscar |
| No da nada | Buscar `project.task` y `helpdesk.ticket` asignados al usuario del conector, en etapa "activa" — ver `references/etapas-activas.md` |
| La búsqueda da 0 resultados | Decirlo y pedir que la persona indique la tarea/ticket a mano |
| La búsqueda da 2 o más resultados | Mostrar la lista corta (nombre + proyecto/equipo) y preguntar cuál es — nunca elegir sola |
| La persona no dice nada sobre la descripción | Armarla resumiendo el trabajo real hecho, sin inventar detalle que no se hizo |
| La persona pide agregar o cambiar algo puntual | Incluirlo; si no es obvio si reemplaza o se suma a la descripción automática, preguntar |
| Hay que elegir el campo de vínculo | Es tarea → `task_id`. Es ticket → `helpdesk_ticket_id`. Nunca los dos a la vez |

## Pasos

1. Llamar `ping` al conector Binaural MCP. Si falla, avisar y parar ahí.
2. Resolver la tarea o el ticket (modo directo o búsqueda, según
   *Decisiones*). Si hay ambigüedad, preguntar antes de seguir.
3. Armar la descripción (automática o dirigida, según *Decisiones*).
4. Preguntar cuántas horas se van a registrar.
5. Mostrar el borrador completo: tarea/ticket + proyecto, descripción,
   horas, fecha (hoy si no se indica otra). Esperar un sí explícito.
6. Crear el `account.analytic.line` con `create_record`: `name`
   (descripción), `date`, `unit_amount` (horas), y `task_id` o
   `helpdesk_ticket_id` según corresponda. No setear a mano `user_id`,
   `employee_id`, `project_id` ni `company_id` — se completan solos a partir
   de la tarea/ticket y del usuario autenticado.
7. Confirmar que quedó creado, con el nombre de la tarea/ticket y las horas.

## Qué entrega

Un mensaje corto: qué tarea o ticket se usó, cuántas horas se cargaron, y que
el registro quedó creado — o, si el flujo se detuvo en una pregunta, qué
falta responder para continuar.

## Referencias

- `references/etapas-activas.md` — listas de exclusión de etapas (ticket y
  tarea) que definen "activa" para el modo búsqueda del paso 2. Editar esta
  lista alcanza para cambiar el criterio; no tocar la lógica del skill.
