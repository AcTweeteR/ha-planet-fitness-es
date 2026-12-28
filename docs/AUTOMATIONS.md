# Automatizaciones, avisos inteligentes y confirmaciones para asistentes

La integración **no activa envíos externos por defecto**. Para recibir avisos cuando aparezcan turnos disponibles de **PF Cuts**, configurar búsquedas temporales o integrar consultas y reservas seguras en Home Assistant Assist y asistentes domésticos (voz o mensajería), utiliza los eventos y acciones de la integración.

## 1. Aviso inteligente sin spam (cola sin pérdida durante enfriamiento)

El evento `planet_fitness_es_slot_available` incluye:

- Deduplicación persistida entre sondeos, recargas, reinicios y cortes de red.
- **Cola pendiente sin pérdida durante el enfriamiento**: si aparece una cita nueva (o mejor) mientras el enfriamiento está activo, se retiene en `pending_keys`, sobrevive a reinicios y se entrega agrupada al finalizar el periodo de enfriamiento (`delayed_by_cooldown: true`) tras verificar que sigue disponible.
- Re-calibrado silencioso si cambias los filtros o el modo de aviso en **Opciones**.
- Exclusión automática de turnos pasados o que ya tengas reservados en **Mis reservas**.

> [!IMPORTANT]
> Para filtrar servicios de PF Cuts en plantillas usa siempre **identificadores estables** (`benefit_id`) o una **comparación insensible a mayúsculas/minúsculas** (`| lower`), ya que los clubes publican variantes como `PF Cuts Hombre`, `PF CUTS Mujer` o `PF CUTS HOMBRE`.

```yaml
alias: "Planet Fitness · Aviso inteligente PF Cuts"
mode: queued
trigger:
  - platform: event
    event_type: planet_fitness_es_slot_available
condition:
  - condition: template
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

## 2. Búsquedas autónomas persistentes en HAOS (0 consumo periódico de IA)

La integración ejecuta toda la vigilancia de disponibilidad localmente en Home Assistant OS mediante `create_watch` y el coordinador compartido (hasta 10 búsquedas sobre el mismo club/servicio comparten **una sola consulta HTTP** por ciclo, con frecuencia adaptativa `15 / 10 / 5 min`).

Modalidades disponibles:
- `notify_only`: avisa cuando aparecen huecos compatibles.
- `notify_and_select`: presenta opciones numeradas (`1..N`) congeladas en un contexto persistente y permite elegir respondiendo localmente (`handle_reply`, 0 llamadas a IA).
- `auto_book`: reserva automáticamente una única cita compatible si existe autorización anticipada explícita (`authorize_auto_book: true`) y `allow_auto_booking` está activado en Opciones.
- `better_slot`: busca turnos anteriores a tu próxima reserva y propone alternativas sin cancelar automáticamente la reserva existente.

```yaml
action: planet_fitness_es.create_watch
data:
  label: "Corte por la tarde"
  start_date: "2027-01-15"
  end_date: "2027-01-15"
  time_from: "16:00"
  time_to: "18:00"
  match_mode: full
  mode: notify_and_select
  preference: earliest
  requester_id: "usuario_autorizado"
  chat_id: "chat_familiar"
```

### Envío automático de avisos sin invocar ningún modelo de IA

Todos los eventos `planet_fitness_es_watch_matched`, `planet_fitness_es_watch_booked`, `planet_fitness_es_watch_action_required`, `planet_fitness_es_watch_unknown_result` y `planet_fitness_es_watch_expired` incluyen `message_text` ya redactado localmente en Python:

```yaml
alias: "Planet Fitness · Avisos autónomos de búsquedas (0 IA)"
mode: queued
trigger:
  - platform: event
    event_type:
      - planet_fitness_es_watch_matched
      - planet_fitness_es_watch_booked
      - planet_fitness_es_watch_action_required
      - planet_fitness_es_watch_unknown_result
      - planet_fitness_es_watch_expired
action:
  - action: persistent_notification.create
    data:
      title: "Planet Fitness · {{ trigger.event.data.label | default('Búsqueda') }}"
      message: "{{ trigger.event.data.message_text }}"
```

### Respuesta determinista local (`handle_reply`, 0 IA)

En automatizaciones de mensajería, llama primero a `planet_fitness_es.handle_reply` pasando `text`, la identidad verificada del remitente (`requester_id`), `chat_id` y `message_id`. Si `handled` es `true`, responde con `reply_message` (cuando exista) y detén la automatización sin invocar al asistente de IA; si es `false`, deja pasar el mensaje normalmente.

## 3. Flujo seguro de confirmación en dos pasos para asistentes (voz / mensajería)

1. **Paso 1 (`planet_fitness_es.prepare_operation`)**: valida en vivo disponibilidad, precio exacto `Decimal` o política de cancelación **sin modificar nada** y genera un `confirmation_token` de un solo uso con caducidad corta (30–900 s), vinculado estrictamente a `requester_id` y `chat_id`.
2. **Paso 2 (`planet_fitness_es.execute_confirmed_operation`)**: solo tras confirmación explícita del mismo solicitante en el mismo chat, consume atómicamente el token (bloqueando repeticiones o confirmaciones caducadas), revalida precio/disponibilidad/política en vivo y ejecuta la operación reconciliando el resultado real en **Mis reservas**.

```yaml
# Paso 1: preparar confirmación
action: planet_fitness_es.prepare_operation
data:
  operation_type: book_appointment
  requester_id: "usuario_autorizado"
  chat_id: "chat_familiar"
  benefit_id: 200001
  start_datetime: "2027-01-07T18:20:00+01:00"
  end_datetime: "2027-01-07T18:40:00+01:00"
response_variable: preparacion

# Paso 2 (tras confirmación explícita del usuario)
action: planet_fitness_es.execute_confirmed_operation
data:
  confirmation_token: "{{ preparacion.confirmation_token }}"
  requester_id: "usuario_autorizado"
  chat_id: "chat_familiar"
  confirm: true
response_variable: resultado
```

## 4. Consultas de lectura para asistentes (0 peticiones HTTP adicionales en caché)

- `planet_fitness_es.get_club_status`: devuelve en caché el estado abierto/cerrado, horario de hoy y especiales, aforo actual, tendencia, comparación histórica, mejores franjas (1 h, 2 h, mañana), próximas clases, próxima reserva y resumen de PF Cuts.
- `planet_fitness_es.check_availability`: admite `use_cached: true`, `start_date`, `end_date`, `after_datetime`, `weekdays`, `time_from`, `time_to`, `before_next_booking`, `exclude_booked` y `group_consecutive`.
- `planet_fitness_es.list_bookings` y `planet_fitness_es.get_attendance_summary`: reservas activas y estadísticas de asistencia.
