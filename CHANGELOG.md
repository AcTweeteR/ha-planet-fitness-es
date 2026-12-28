# Changelog · Planet Fitness España para Home Assistant

Todos los cambios relevantes de este proyecto se documentan en este archivo siguiendo [Versionado Semántico](https://semver.org/lang/es/).

## [0.4.0] — Blindaje fail-closed, cola de avisos sin pérdida, confirmaciones únicas y aforo mejorado

### Correcciones críticas (P0 / P1)
- **Lista blanca de políticas de cancelación (`async_get_cancellation_rule`)**: bloquea políticas desconocidas (`UNKNOWN_NEW_RULE`), respuestas sin `cancelationType`, fechas límite vencidas y comisiones sin importe `Decimal` o moneda ISO válida (`incomplete_info` / `unknown_policy`). Las cancelaciones con penalización requieren confirmación exacta de importe y moneda.
- **Prevención de falsas confirmaciones (`_find_matching_booking`, `async_get_bookings`)**: los estados ausentes pasan a `UNKNOWN` (nunca `BOOKED`); identificadores comparables contradictorios devuelven `contradictory` (`outcome=unknown_result`, `confirmed=False`); exclusión de reservas preexistentes, reintentos acotados de solo lectura para consistencia eventual y protección ante listas truncadas (`partial_bookings_list`).
- **Precios estrictos sin redondeo (`_parse_pricing_info`)**: `{"usable": true}` o estados desconocidos pasan a `unknown` (bloquea escritura automática); añade `contingent_required` y `not_available`; elimina el fallback a `EUR` para importes con moneda desconocida y preserva la precisión exacta `Decimal`.
- **Cola persistida en enfriamiento (`CutsCoordinator`)**: los huecos nuevos detectados durante el enfriamiento se conservan en `pending_keys` (sobreviviendo a reinicios), se revalidan al vencer el enfriamiento y se entregan agrupados sin perder oportunidades relevantes.

### Nuevas funcionalidades
- **Flujo seguro de confirmación en dos pasos**: acciones `prepare_operation` y `execute_confirmed_operation` con token de un solo uso, caducidad configurable, vinculación a `requester_id` y `chat_id` y revalidación en vivo.
- **Búsquedas temporales deduplicadas**: acciones `create_watch`, `list_watches`, `cancel_watch` y evento `planet_fitness_es_watch_matched`.
- **Aforo verificado con club abierto**: separación de barras observadas hoy frente a rellenos futuros del portal, detección de horarios especiales/festivos, mejores franjas de 1 h / 2 h / mañana y lista `upcoming_classes` en `get_club_status`.
- **Consultas PF Cuts ampliadas**: `end_date`, `after_datetime`, `exclude_booked`, `group_consecutive` y `last_slot_of_first_day`.

## [0.3.1] — Ciclo de vida nativo de sesiones aiohttp en Home Assistant

### Correcciones
- **Eliminado aviso de `homeassistant.helpers.frame` al recargar la integración**: las sesiones aisladas creadas con `async_create_clientsession` utilizan el `auto_cleanup=True` nativo de Home Assistant en la configuración de entradas y `detach()` (en lugar de `session.close()`) en sesiones temporales del asistente de configuración, conservando intacto el aislamiento de cookies por entrada y la limpieza de tokens/caché en memoria.

## [0.3.0] — Auditoría integral, blindaje de reservas, avisos inteligentes y aforo histórico

### Seguridad y fiabilidad en reservas y cancelaciones (correcciones de auditoría)
- **Identificación inequívoca de reservas (`_find_matching_booking`)**: prioriza `booking_id`, `studio_id`, `benefit_id` / `course_id`, tipo de servicio, título normalizado y `resource_ids`; nunca confirma una reserva solo por coincidencia horaria. Distingue explícitamente `already_exists`, `confirmed`, `waiting_list`, `pending`, `rejected`, `canceled` y `unknown_result`.
- **Precio estricto con `Decimal` y validación de moneda**: nunca interpreta un precio desconocido como gratuito (`0.00`); diferencia `free`, `included_in_membership`, `paid` y `unknown`, rechaza importes negativos o no finitos y re-verifica el precio justo antes de reservar.
- **Política de cancelación fail-closed (`async_get_cancellation_rule`)**: clasifica `allowed`, `allowed_with_penalty`, `forbidden`, `deadline_expired`, `unknown_policy` y `communication_error`. Bloquea cancelaciones si falta `numeric_id` o si la política es incompleta, y nunca interpreta un error de red en la reconciliación como cancelación confirmada.
- **Paridad completa en `book_class`**: valida horario, club, aforo, precio `Decimal` y moneda, evita duplicados y nunca comunica una entrada en lista de espera (`waiting_list`) como plaza confirmada.
- **Normalización Unicode e insensible a mayúsculas**: corrige el filtrado de PF Cuts (`PF Cuts Hombre`, `PF CUTS Mujer`, `PF CUTS HOMBRE`, acentos y espacios) tanto en el código como en los ejemplos de `docs/AUTOMATIONS.md`.
- **Sesiones HTTP aisladas por entrada**: cada entrada crea su propio `aiohttp.CookieJar` y lo cierra limpiamente al descargar o fallar el arranque; evita fugas de cookies entre cuentas y tormentas de re-login ante 401 concurrentes.

### Nuevas funcionalidades y mejoras
- **Sistema inteligente de avisos sin spam**: 5 modos de aviso (`preferred`, `any`, `before_next_booking`, `next_days`, `best_only`), agrupación de múltiples huecos en un único evento, enfriamiento configurable (`alert_cooldown_minutes`), re-calibrado silencioso al cambiar filtros o recuperarse de cortes de red, exclusión de turnos pasados o ya reservados y clasificación `trigger_reason` (`released_slot`, `new_days_published`, `new_slot`).
- **Aforo histórico y rendimiento**: corrige el parseo de `utilization/v2/historic/week` (`HH:MM:SS`), añade niveles `very_high` y `closed`, omite consultas live de ocupación cuando el club está cerrado, expone comparación frente al histórico habitual (`vs_historic_status`), mejor franja horaria (`best_window_today`) y previsión de próximas horas estimadas, y añade caché de 6 horas para metadatos estáticos del club.
- **Optimización para Raspberry Pi / Recorder**: elimina atributos volátiles redundantes de sensores frecuentes y añade `async_track_point_in_time` para cambios exactos de apertura/cierre al minuto.
- **Acciones para Home Assistant Assist y asistentes domésticos**: nuevas acciones de lectura `planet_fitness_es.get_club_status` (0 peticiones HTTP, en caché) y `planet_fitness_es.get_attendance_summary`, además de `use_cached` y `before_next_booking` en `check_availability`.
- **Nuevas entidades opcionales (deshabilitadas por defecto)**: calendario `Huecos disponibles PF Cuts`, sensores `Visitas (esta semana)`, `Días desde la última visita` y `Plan de membresía`.
- **Experiencia de usuario**: actualización in-place de **modo público → cuenta de socio** y cambio de club en **Reconfigurar** sin perder configuración ni duplicar entradas; selectores traducidos (ES/EN); documentación bilingüe, panel Lovelace 100 % nativo y FAQ.
- **Migración automática `v2 → v3`** y limpieza de almacenamiento en `async_remove_entry`.

## [0.2.0] — Filtros de horarios PF Cuts y tendencia de ocupación
- Filtros por días de la semana y franja horaria en Opciones y en `check_availability`.
- Tendencia móvil de ocupación (`rising` / `falling` / `steady`) y hora más tranquila restante del día.
- Migración automática `v1 → v2`.

## [0.1.1] — Compatibilidad con CloudFront
- Añadida cabecera `User-Agent` estándar en `PlanetFitnessClient` para evitar bloqueos HTTP 403 de CloudFront hacia el cliente HTTP por defecto de Home Assistant.

## [0.1.0] — Versión inicial
- Descubrimiento dinámico de clubes y servicios PF Cuts en `https://miembro.planetfitness.es/`.
- Sensores de PF Cuts, horarios de club, clases colectivas, ocupación, Mis reservas, historial opcional y evento deduplicado `planet_fitness_es_slot_available`.
