# Automatizaciones y compatibilidad con asistentes domésticos

La integración **no activa envíos externos por defecto**. Para recibir avisos cuando aparezcan turnos disponibles de **PF Cuts** o consultar datos desde Home Assistant Assist o asistentes domésticos conectados (como WhatsApp / Alfred), utiliza el evento local `planet_fitness_es_slot_available` y las acciones con respuesta de la integración.

## 1. Aviso local en Home Assistant cuando aparece un hueco de PF Cuts

El evento `planet_fitness_es_slot_available` está deduplicado por club, servicio, inicio UTC y recurso, y persiste su estado entre sondeos, recargas, reinicios y cortes de red. No contiene datos personales ni enlaces privados.

```yaml
alias: "Planet Fitness · Aviso de hueco PF Cuts"
mode: queued
trigger:
  - platform: event
    event_type: planet_fitness_es_slot_available
condition:
  - condition: template
    value_template: "{{ 'PF Cuts' in trigger.event.data.service_name }}"
action:
  - action: persistent_notification.create
    data:
      title: "Nuevo hueco {{ trigger.event.data.service_name }}"
      message: >-
        Club: {{ trigger.event.data.club_name }}
        Turno: {{ as_timestamp(trigger.event.data.start) | timestamp_custom('%d/%m %H:%M') }}
        Portal oficial: {{ trigger.event.data.booking_url }}
```

## 2. Ejemplo de integración con asistente doméstico (Assist / WhatsApp)

Puedes exponer un script o automatización que invoque las acciones de lectura con respuesta (`planet_fitness_es.check_availability` y `planet_fitness_es.list_bookings`) para que tu asistente responda en lenguaje natural sin exponer credenciales ni realizar escrituras accidentales:

```yaml
alias: "Consultar huecos PF Cuts (lectura)"
sequence:
  - action: planet_fitness_es.check_availability
    data:
      horizon_days: 14
    response_variable: disponibilidad
  - stop: "Consulta completada"
    response_variable: disponibilidad
```

## 3. Reservas y cancelaciones seguras

Las acciones `planet_fitness_es.book_appointment`, `planet_fitness_es.book_class` y `planet_fitness_es.cancel_booking`:

1. Están **bloqueadas por defecto** hasta activar explícitamente **Permitir reservas y cancelaciones** en las opciones de la integración.
2. Exigen confirmación explícita (`confirm: true`), aceptación de condiciones (`acknowledged_terms: true`) y coincidencia exacta de club, servicio, fecha/hora y coste.
3. No reintentan escrituras dudosas y siempre contrastan el resultado real contra **Mis reservas** antes de confirmar éxito.
