# Automatizaciones, avisos inteligentes y compatibilidad con asistentes

La integración **no activa envíos externos por defecto**. Para recibir avisos cuando aparezcan turnos disponibles de **PF Cuts** o integrar consultas en Home Assistant Assist y asistentes domésticos (voz o mensajería), utiliza el evento local `planet_fitness_es_slot_available` y las acciones con respuesta de la integración.

## 1. Aviso inteligente cuando aparece un hueco de PF Cuts (sin spam)

El evento `planet_fitness_es_slot_available` incluye:

- Deduplicación persistida entre sondeos, recargas, reinicios y caídas de conexión.
- Re-calibrado silencioso si cambias los filtros o el modo de aviso en **Opciones** (no genera alertas falsas).
- Agrupación de varios huecos nuevos simultáneos en un único evento (`grouped: true`, `slots_count`, `slots`).
- Clasificación del motivo (`trigger_reason`: `released_slot`, `new_days_published` o `new_slot`).
- Exclusión automática de turnos pasados o que ya tengas reservados en **Mis reservas**.

> [!IMPORTANT]
> Para filtrar servicios de PF Cuts en plantillas usa siempre **identificadores estables** (`benefit_id`) o una **comparación insensible a mayúsculas/minúsculas** (`| lower`), ya que los clubes pueden publicar nombres como `PF Cuts Hombre`, `PF CUTS Mujer` o `PF CUTS HOMBRE`.

```yaml
alias: "Planet Fitness · Aviso inteligente PF Cuts"
mode: queued
trigger:
  - platform: event
    event_type: planet_fitness_es_slot_available
condition:
  - condition: template
    # Comparación insensible a mayúsculas/minúsculas (captura "PF Cuts Hombre", "PF CUTS Mujer", etc.)
    value_template: >-
      {% set svc = trigger.event.data.service_name | default('') | lower %}
      {{ 'pf cuts' in svc or 'pfcuts' in svc or 'peluquer' in svc }}
action:
  - action: persistent_notification.create
    data:
      title: >-
        {% if trigger.event.data.slots_count | default(1) > 1 %}
          {{ trigger.event.data.slots_count }} nuevos huecos de {{ trigger.event.data.service_name }}
        {% else %}
          Nuevo hueco de {{ trigger.event.data.service_name }}
        {% endif %}
      message: >-
        Club: {{ trigger.event.data.club_name }}
        Primer turno: {{ as_timestamp(trigger.event.data.start) | timestamp_custom('%d/%m %H:%M') }}
        Motivo: {{ trigger.event.data.trigger_reason | default('new_slot') }}
        Portal oficial: {{ trigger.event.data.booking_url }}
```

### Filtrar por un servicio concreto mediante identificador estable (`benefit_id`)

Si solo quieres avisos de un servicio específico (por ejemplo, `PF CUTS Mujer`), utiliza su `benefit_id` (visible en los atributos del sensor `Próximo hueco`):

```yaml
condition:
  - condition: template
    value_template: "{{ trigger.event.data.benefit_id | int(0) == 200002 }}"
```

## 2. Consultas para Home Assistant Assist y asistentes domésticos (voz / mensajería)

Las acciones de lectura están pensadas para devolver JSON limpio y comprensible en lenguaje natural:

### Estado general del club, horario y aforo (0 peticiones HTTP adicionales)

```yaml
alias: "Consultar estado del gimnasio (caché)"
sequence:
  - action: planet_fitness_es.get_club_status
    response_variable: estado_club
  - stop: "Estado del club consultado"
    response_variable: estado_club
```

### Consultar huecos de PF Cuts (con filtro horario o anteriores a tu próxima reserva)

```yaml
alias: "Consultar huecos PF Cuts mañana por la tarde"
sequence:
  - action: planet_fitness_es.check_availability
    data:
      horizon_days: 7
      time_from: "17:00"
      time_to: "21:00"
      use_cached: false
      before_next_booking: false
    response_variable: disponibilidad
  - stop: "Consulta completada"
    response_variable: disponibilidad
```

### Consultar estadísticas de asistencia del socio

```yaml
alias: "Consultar asistencia al gimnasio"
sequence:
  - action: planet_fitness_es.get_attendance_summary
    response_variable: asistencia
  - stop: "Resumen de asistencia consultado"
    response_variable: asistencia
```

## 3. Reservas y cancelaciones seguras (confirmación obligatoria)

Las acciones `planet_fitness_es.book_appointment`, `planet_fitness_es.book_class` y `planet_fitness_es.cancel_booking`:

1. Están **bloqueadas por defecto** hasta activar explícitamente **Permitir reservas y cancelaciones** en **Opciones**.
2. Exigen confirmación explícita (`confirm: true`), aceptación de condiciones (`acknowledged_terms: true`), nombre de club, servicio/clase, horario exacto, coste validado (`acknowledged_cost` con precisión `Decimal`) y moneda (`acknowledged_currency`, por defecto `EUR`).
3. Bloquean cualquier operación si el proveedor devuelve precio desconocido, si cambia el precio antes de escribir o si la política de cancelación es desconocida o está vencida.
4. Nunca reintentan escrituras dudosas y reconcilian siempre el resultado en **Mis reservas**, distinguiendo explícitamente entre:
   - `confirmed` (`confirmed: true`)
   - `already_exists` (`confirmed: true`)
   - `waiting_list` (`confirmed: false`, `waiting_list: true` — nunca se informa como plaza confirmada)
   - `pending` (`confirmed: false`)
   - `rejected` (`confirmed: false`)
   - `canceled` (`confirmed: true`)
   - `unknown_result` (`confirmed: false` — resultado indeterminado ante ambigüedad o error de red)
