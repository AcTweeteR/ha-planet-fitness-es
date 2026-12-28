# Panel Lovelace de ejemplo (100 % nativo de Home Assistant)

Este panel utiliza exclusivamente tarjetas nativas de Home Assistant (`sections`, `tile`, `gauge`, `history-graph`, `markdown`, `calendar`, `entities`), sin dependencias obligatorias de tarjetas de terceros. Funciona en **iPhone, tablet y escritorio**, se adapta automáticamente a los modos **claro y oscuro**, y degrada de forma limpia cuando las entidades opcionales están deshabilitadas o el club está cerrado.

> [!NOTE]
> Sustituye `planet_fitness_club_demo_madrid` y `pf_cuts_hombre` por los nombres de entidad de tu propio club (visibles en **Ajustes → Dispositivos y servicios → Planet Fitness España**). En pantallas compartidas, puedes omitir las secciones de *Mis reservas* y *Actividad* para proteger tus datos personales.

```yaml
title: Planet Fitness
type: sections
max_columns: 3
sections:
  - type: grid
    cards:
      - type: heading
        heading: Estado del gimnasio
        icon: mdi:dumbbell
      - type: tile
        entity: binary_sensor.planet_fitness_club_demo_madrid_club_open
        name: Gimnasio
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_today_opening_hours
        name: Horario de hoy
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_next_opening_or_closing
        name: Próximo cambio
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_pf_cuts_last_successful_check
        name: Última comprobación
      - type: markdown
        content: >-
          {% set h = 'sensor.planet_fitness_club_demo_madrid_today_opening_hours' %}
          {% if state_attr(h, 'special_hours_today') %}
          > **Horario especial hoy:** {{ states(h) }} (motivo: {{ state_attr(h, 'special_hours_reason') }})
          {% else %}
          Horario habitual activo ({{ states(h) }}).
          {% endif %}

          [Abrir portal oficial](https://miembro.planetfitness.es/selfservice/overview) ·
          *Acceso QR físico mediante la app oficial Planet Fitness España II.*

  - type: grid
    cards:
      - type: heading
        heading: Aforo actual y previsión
        icon: mdi:account-group
      - type: gauge
        entity: sensor.planet_fitness_club_demo_madrid_current_occupancy
        name: Aforo actual (medición real)
        min: 0
        max: 100
        needle: true
        severity:
          green: 0
          yellow: 38
          red: 72
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_occupancy_level
        name: Nivel de ocupación
      - type: history-graph
        title: Evolución reciente (medición real)
        hours_to_show: 12
        entities:
          - entity: sensor.planet_fitness_club_demo_madrid_current_occupancy
            name: Aforo (%)
      - type: markdown
        title: Histórico y mejor franja (estimaciones)
        content: >-
          {% set occ = 'sensor.planet_fitness_club_demo_madrid_current_occupancy' %}
          {% set status = state_attr(occ, 'data_status') %}
          {% set cur_hist = state_attr(occ, 'historic_current_hour_percentage') %}
          {% set cmp = state_attr(occ, 'vs_historic_status') %}
          {% set delta = state_attr(occ, 'vs_historic_delta') %}
          {% set trend = state_attr(occ, 'trend') %}
          {% set b1 = state_attr(occ, 'best_1h_window_today') %}
          {% set b2 = state_attr(occ, 'best_window_today') %}
          {% set btom = state_attr(occ, 'best_window_tomorrow') %}
          {% set up = state_attr(occ, 'upcoming_expected_hourly') or [] %}
          - **Estado medición:** `{{ status | default('desconocido') }}`
          - **Tendencia real:** {{ trend | default('sin tendencia suficiente aún') }}
          {% if cur_hist is not none %}
          - **Referencia histórica a esta hora:** ~{{ cur_hist }} % ({% if delta is not none %}{{ '%+d' | format(delta) }} pts · {{ cmp }}{% else %}sin comparación en directo{% endif %})
          {% endif %}
          {% if b1 %}
          - **Mejor hora hoy *(estimado)*:** **{{ b1.label }}** (~{{ b1.average_percentage }} %)
          {% endif %}
          {% if b2 %}
          - **Mejor franja 2 h hoy *(estimado)*:** **{{ b2.label }}** (~{{ b2.average_percentage }} %)
          {% endif %}
          {% if btom %}
          - **Mejor franja mañana *(estimado)*:** **{{ btom.label }}** (~{{ btom.average_percentage }} %)
          {% endif %}
          {% if up %}
          - **Próximas horas *(estimación histórica)*:** {% for h in up %}{{ '%02d:00' | format(h.hour) }} (~{{ h.percentage }} %){% if not loop.last %}, {% endif %}{% endfor %}
          {% endif %}

  - type: grid
    cards:
      - type: heading
        heading: Búsquedas activas y actividad reciente
        icon: mdi:radar
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_active_watches
        name: Búsquedas activas
        icon: mdi:radar
      - type: markdown
        title: Vigilancia autónoma (0 IA)
        content: >-
          {% set w_ent = 'sensor.planet_fitness_club_demo_madrid_active_watches' %}
          {% set watches = state_attr(w_ent, 'watches') or [] %}
          {% set poll = state_attr(w_ent, 'poll_interval_minutes') | default(15) %}
          Frecuencia adaptativa actual: **cada {{ poll }} min**
          {% if watches %}
          {% for w in watches %}
          - **{{ w.label }}** · `{{ w.mode }}` · `{{ w.status }}`
            📅 {{ w.start_date }} → {{ w.end_date }} · 🕓 {{ w.time_from }}-{{ w.time_to }} · Huecos: **{{ w.matches_count }}** · Auto-reserva: **{{ 'Sí' if w.auto_book_authorized else 'No' }}**
          {% endfor %}
          {% else %}
          No hay búsquedas activas en este momento.
          {% endif %}
      - type: markdown
        title: Actividad reciente
        content: >-
          {% set acts = state_attr('sensor.planet_fitness_club_demo_madrid_active_watches', 'recent_activity') or [] %}
          {% if acts %}
          {% for a in acts | reverse %}
          - `{{ a.event }}` **{{ a.label }}** — {{ a.summary }}
          {% endfor %}
          {% else %}
          Sin actividad reciente registrada.
          {% endif %}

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
        name: Huecos disponibles
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_pf_cuts_hombre_next_slot
        name: Próximo hueco
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_pf_cuts_hombre_status
        name: Estado de la agenda
      - type: markdown
        title: Disponibilidad y reserva oficial
        content: >-
          {% set cuts = 'sensor.planet_fitness_club_demo_madrid_pf_cuts_hombre_next_slot' %}
          {% set slots = state_attr(cuts, 'next_slots') or [] %}
          Hoy: **{{ state_attr(cuts, 'slots_today') | default(0) }}** ·
          Mañana: **{{ state_attr(cuts, 'slots_tomorrow') | default(0) }}** ·
          7 días: **{{ state_attr(cuts, 'slots_next_7d') | default(0) }}** ·
          14 días: **{{ state_attr(cuts, 'slots_next_14d') | default(0) }}**

          {% if slots %}
          {% for s in slots[:5] %}
          - {{ as_timestamp(s.start) | timestamp_custom('%a %d/%m · %H:%M') }}
          {% endfor %}
          {% else %}
          Sin huecos compatibles en la ventana actual.
          {% endif %}

          {% set link = state_attr(cuts, 'booking_portal_link') %}
          {% if link %}[Reservar en portal oficial]({{ link }}){% endif %}

  - type: grid
    cards:
      - type: heading
        heading: Mis reservas y clases
        icon: mdi:calendar-check
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_next_booking
        name: Próxima reserva
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_upcoming_bookings
        name: Reservas activas
      - type: tile
        entity: sensor.planet_fitness_club_demo_madrid_next_class
        name: Próxima clase
      - type: calendar
        initial_view: listWeek
        entities:
          - calendar.planet_fitness_club_demo_madrid_my_bookings
          - calendar.planet_fitness_club_demo_madrid_club_classes

  - type: grid
    cards:
      - type: heading
        heading: Actividad y asistencia (opcional)
        icon: mdi:fire
      - type: entities
        entities:
          - entity: sensor.planet_fitness_club_demo_madrid_visits_this_week
            name: Esta semana
          - entity: sensor.planet_fitness_club_demo_madrid_visits_last_30_days
            name: Últimos 30 días
          - entity: sensor.planet_fitness_club_demo_madrid_visits_this_year
            name: Este año
          - entity: sensor.planet_fitness_club_demo_madrid_weekly_visit_streak
            name: Racha semanal
          - entity: sensor.planet_fitness_club_demo_madrid_last_visit
            name: Última visita
          - entity: sensor.planet_fitness_club_demo_madrid_days_since_last_visit
            name: Días desde la última visita
```
