# Etapas activas — estándar Binaural (2026-12-18)

Usadas en el paso 2 del modo búsqueda de `registrar-horas`. Editar esta lista
alcanza para cambiar el criterio — no hace falta tocar la lógica del skill.

## Tickets (`helpdesk.ticket`, etapa global — modelo `helpdesk.stage`)

"Activo" = asignado a la persona (`user_id`) Y la etapa (`stage_id.name`) NO
es ninguna de estas:

- New
- Respuesta Cliente
- Por Cotizar
- Por actualizar
- Solved
- Canceled
- En Producto
- Bolipuertos V14

Cualquier otra etapa (Diagnostico inicial, In Progress, Soporte Avanzado,
Configuración y ajustes, Desarrollo, Revisión técnica, Revision de Codigo
(PRs), Mejoras, Validación) cuenta como activa por defecto.

## Tareas (`project.task.type`, por proyecto — sin lista única en Odoo)

Las etapas de tarea viven por proyecto (cada proyecto tiene sus propios
registros de `project.task.type`), así que no hay una lista de ids común.
"Activa" = asignada a la persona (`user_ids`) Y el **nombre** de la etapa
(`stage_id.name`) no contiene ninguna de estas palabras (sin importar
mayúsculas ni acentos):

- Nuevo
- Backlog
- Pendiente
- Por Planificar
- Done
- Listo
- Cerrado
- Cancelado
- Bloqueado

## Cómo resolver "quién es la persona"

1. Llamar `ping` del conector Binaural MCP → devuelve el email del usuario
   autenticado (ej. `ruben@binauraldev.com`).
2. Buscar `res.users` por ese email para obtener su id numérico.
3. Usar ese id para filtrar `user_id` (ticket) / `user_ids` (tarea) en las
   búsquedas.

No hace falta que la persona configure nada de esto a mano: el conector ya
sabe quién es.
