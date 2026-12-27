# Panel Lovelace de ejemplo (100 % nativo de Home Assistant)

Este panel utiliza exclusivamente tarjetas nativas de Home Assistant (`sections`, `tile`, `markdown`, `calendar`, `entities`), sin dependencias de tarjetas de terceros. Funciona en **móvil, tablet y escritorio** y se adapta automáticamente a los modos **claro y oscuro**.

> [!NOTE]
> Sustituye `planet_fitness_club_demo_madrid` y `pf_cuts_hombre` por los nombres de entidad de tu propio club (puedes copiarlos desde **Ajustes → Dispositivos y servicios → Planet Fitness España**).

```yaml
title: Planet Fitness
type: sections
max_columns: 3
sections:
  - type: grid
    cards:
      - type: heading
        heading: Estado del club y aforo
        icon: mdi:dumbbell
      - type: tile
        entity: binary_sensor.planet_fitness_club_demo_madrid_club_open
        name: Gimnasio
        show_entity_picture: false
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_today_opening_hours
        name: Horario de hoy
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_next_opening_or_closing
        name: Próximo cambio
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_current_occupancy
        name: Aforo actual
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_occupancy_level
        name: Nivel de ocupación
      - type: markdown
        title: Recomendación de horario
        content: >-
          {% set occ = 'sensor.planet_fitness_club_demo_madrid_current_occupancy' %}
          {% set best = state_attr(occ, 'best_window_today') %}
          {% set cmp = state_attr(occ, 'vs_historic_status') %}
          {% set trend = state_attr(occ, 'trend') %}
          - **Tendencia actual:** {{ trend | default('sin tendencia aún') }}
          - **Frente a lo habitual:** {{ cmp | default('sin comparación histórica') }}
          {% if best %}
          - **Mejor franja estimada hoy:** **{{ best.label }}** (~{{ best.average_percentage }} % histórico)
          {% else %}
          - **Mejor franja estimada hoy:** No disponible para el resto del día
          {% endif %}
          - [Abrir portal oficial](https://miembro.planetfitness.es/selfservice/overview)

  - type: grid
    cards:
      - type: heading
        heading: PF Cuts (Peluquería)
        icon: mdi:content-cut
      - type: tile
        entity: binary_sensor.planet_fitness_club_demo_madrid_pf_cuts_hombre_available
        name: PF Cuts disponible
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_pf_cuts_hombre_available_slots
        name: Huecos libres
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_pf_cuts_hombre_next_slot
        name: Próximo hueco
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_pf_cuts_hombre_status
        name: Estado de la agenda
      - type: markdown
        title: Próximos turnos disponibles
        content: >-
          {% set cuts = 'sensor.planet_fitness_club_demo_madrid_pf_cuts_hombre_next_slot' %}
          {% set slots = state_attr(cuts, 'next_slots') or [] %}
          Hoy: **{{ state_attr(cuts, 'slots_today') | default(0) }}** ·
          Mañana: **{{ state_attr(cuts, 'slots_tomorrow') | default(0) }}** ·
          7 días: **{{ state_attr(cuts, 'slots_next_7d') | default(0) }}**

          {% if slots %}
          {% for s in slots[:5] %}
          - {{ as_timestamp(s.start) | timestamp_custom('%a %d/%m · %H:%M') }}
          {% endfor %}
          {% else %}
          No hay huecos compatibles en la ventana configurada.
          {% endif %}

          {% set link = state_attr(cuts, 'booking_portal_link') %}
          {% if link %}
          [Reservar en portal oficial]({{ link }})
          {% endif %}
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_pf_cuts_last_successful_check
        name: Última actualización

  - type: grid
    cards:
      - type: heading
        heading: Reservas, clases y asistencia
        icon: mdi:calendar-check
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_next_booking
        name: Próxima reserva
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_upcoming_bookings
        name: Reservas próximas
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_next_class
        name: Próxima clase
      - type: calendar
        initial_view: listWeek
        entities:
          - calendar.planet_fitness_club_demo_madrid_my_bookings
          - calendar.planet_fitness_club_demo_madrid_club_classes
      - type: entities
        title: Asistencia (opcional)
        entities:
          - entity: sensor.planet_fitness_club_demo_madrid_visits_this_week
            name: Esta semana
          - entity: sensor.planet_fitness_club_demo_madrid_visits_last_30_days
            name: Últimos 30 días
          - entity: sensor.planet_fitness_club_demo_madrid_visits_this_year
            name: Este año
          - entity: sensor.planet_fitness_club_demo_madrid_weekly_visit_streak
            name: Racha semanal
          - entity: sensor.planet_fitness_club_demo_madrid_days_since_last_visit
            name: Días desde última visita
```
