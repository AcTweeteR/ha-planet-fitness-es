# Changelog · Planet Fitness España para Home Assistant

Todos los cambios relevantes de este proyecto se documentan en este archivo siguiendo [Versionado Semántico](https://semver.org/lang/es/).

## [0.6.3] — Compatibilidad con el esquema real de reservas activas de Magicline (`/v1/aggregated/calendaritems/current`)

### Correcciones
- **Identificadores compuestos `<tenant>:<id>` en `Mis reservas` (`api.py`, `services.py`)**: el portal real de Planet Fitness España devuelve `uuid: "<tenant>:<id>"` junto al `id` numérico positivo. `_booking_identifiers` acepta el prefijo de tenant validado y comprueba la coherencia numérica estricta frente a `id`/`calendarItemId` (siguiendo rechazando contradicciones, rutas relativas y valores malformados); `prepare_operation` y `cancel_booking` resuelven tanto el `booking_id` completo como su `numeric_id` unívoco.
- **Estado real de reservas activas y lista de espera en `calendaritems/current` (`api.py`)**: interpreta de forma *fail-closed* la combinación real del proveedor (`onWaitingList: false` + `participantStatus: "UNSET"`/`"PLANNED"`/`"BOOKED"` → `BOOKED`; `onWaitingList: true` → `WAITING_LIST`; estados cancelados → `CANCELED`), manteniendo `UNKNOWN` cuando faltan todos los indicadores de estado y descartando contradicciones como registros incompletos (`skipped_records`).
- **Enriquecimiento con caché de `SINGLE` y reconciliación (`api.py`, `reconciliation.py`)**: añade `"single"` a `_APPOINTMENT_TYPES` y enriquece `benefit_id`, `cancelable` y `calendarItemStatus` desde `/nox/v1/calendar/{id}` (con caché acotada en memoria de 30 min) para citas individuales `SINGLE` que omiten `benefitId` en el listado agregado.

## [0.6.2] — Reservas interactivas confirmadas para servicios `MEMBER_ONLY` sin importe en portal y búsqueda por nombre

### Correcciones
- **Soporte interactivo honesto para `MEMBER_ONLY` sin precio en portal (`models.py`, `api.py`, `services.py`, `watches.py`)**: Planet Fitness España devuelve en producción `bookingInfo={"state": "MEMBER_ONLY", "money": null, "priceAndTaxInformation": null, "usable": true}` (sin clave `consumesContingent`) en PF Cuts. Mantiene `classification=unknown` / `is_bookable_cost_known=False` y sigue bloqueando `auto_book` desatendido, pero habilita el flujo interactivo con confirmación explícita del usuario (`prepare_operation` → `execute_confirmed_operation`, `book_appointment` con `acknowledged_member_terms=true` y selección manual en `notify_and_select`) mostrando de forma transparente que el portal no indica importe ni si consume cupo, y abortando si aparece cualquier importe antes de escribir.
- **Usabilidad para asistentes y lenguaje natural (`services.py`, `services.yaml`)**: `check_availability` admite filtro opcional `service_name`, y `prepare_operation` resuelve `benefit_id` desde `service_name` y `end_datetime` desde un turno único por `start_datetime` comparando instantes UTC.

## [0.6.1] — Barrera de despacho único, verificación de identidad del socio y evidencia estricta de precios y ofertas

### Correcciones críticas (P0 / P1)
- **Barrera transaccional unificada de despacho único (`services.py`, `watches.py`, `__init__.py`)**: unifica en `_journaled` y `_dispatch_gate` todas las rutas de escritura (reservas directas de citas, clases, cancelaciones, selecciones de oferta y `auto_book`) bajo bloqueo de cuenta (`account_hash`), persistiendo `direct_pending` y `recent_writes` antes de escribir con comprobación real en disco; evita que una lista vacía tras enviar una reserva se interprete como rechazo, preserva el bloqueo tras recargar la integración, marca `watches.closing = True` al descargar la entrada y reintenta la reconciliación de solo lectura con retroceso exponencial sobre reservas pendientes y directas.
- **Verificación estricta de identidad de socio y evidencia del proveedor (`api.py`, `models.py`, `__init__.py`)**: verifica `/v1/me/info` frente a `expected_account_hash` (compartido y cacheado hasta re-login) antes de escrituras y reconciliación; endurece `_parse_pricing_info` para no asumir que `MEMBER_ONLY` sin importe explícito ni `consumesContingent: false` demuestra gratuidad o uso ilimitado; rechaza identificadores no positivos/contradictorios, listas de recursos malformadas y turnos sin `bookable: true` explícito como candidatos reservables (conservando los informativos en solo lectura).
- **Endurecimiento de ofertas, notificaciones obsoletas y parser conversacional (`watches.py`, `services.py`, `reply_parser.py`, `coordinator.py`)**: valida la pertenencia y coherencia completa de cada `SelectionContext` frente al horario, zona horaria y claves de turno; caduca automáticamente notificaciones `watch_matched` obsoletas tras pausas, cancelaciones o desaparición de huecos; reevalúa búsquedas también al recuperarse de errores de red y elimina palabras cortas propensas a falsos positivos (`no`, `espera`, `otra`, `paso`, `cancela`, `pausa`, `reanuda`, `más …`) del parser determinista.

## [0.6.0] — Blindaje de reconciliación, referencias inmutables de oferta, matriz maestra de permisos y cola persistente de avisos

### Correcciones críticas (P0 / P1)
- **Motor único de reconciliación y recuperación tras reinicio (`reconciliation.py`, `watches.py`, `services.py`)**: unifica la verificación de reservas vivas y recuperadas tras reinicios (`async_reconcile_in_progress`), eliminando falsas confirmaciones en `PENDING`, `WAITING_LIST`, `UNKNOWN` o registros incompletos/contradictorios; retira alias no verificados (`ACTIVE`, `CHECKED_IN`, `ATTENDED`) de `BookingStatus.BOOKED` y exige coincidencia estricta de `resource_ids`, club, servicio, tipo e instante UTC (seguro ante cambio de hora DST).
- **Selección inequívoca por WhatsApp, mensajes citados y referencias locales (`watches.py`, `services.py`, `reply_parser.py`)**: cada lista presentada conserva su `SelectionContext` inmutable en `selection_history` con referencia corta local (`P1`, `P2`…); responder citando un mensaje antiguo resuelve únicamente esa lista (nunca cae a la más reciente), citar un mensaje ajeno o sin contexto no ejecuta ninguna reserva, y las horas repetidas en días distintos (`16:40` en dos días) solicitan aclaración explícita.
- **Máquina de estados conservadora y prevención de reservas duplicadas**: persiste `BOOKING_IN_PROGRESS` con evidencia completa antes de cualquier escritura (si falla el disco antes de escribir, aborta); cualquier excepción posterior, `CancelledError` o `UNKNOWN_RESULT` conserva `pending_booking` y bloquea nuevos intentos automáticos y manuales hasta reconciliación de solo lectura.
- **Protección de transporte HTTP y concurrencia (`api.py`, `services.py`, `coordinator.py`)**: bloquea redirecciones (`allow_redirects=False`) y reintentos silenciosos de transporte en `POST`/`DELETE` mediante middleware de un solo disparo; corrige deadlock al reautenticar 401 concurrentes fuera del semáforo; mantiene fetches compartidos ante cancelación de un waiter; respeta `Retry-After` en segundos o fecha HTTP incluso en refresco manual; reclama `message_id` atómicamente bajo bloqueo y revalida contexto dentro de `_write_lock`.
- **Matriz maestra de permisos y validación económica estricta (`coordinator.py`, `api.py`, `watches.py`)**: `allow_booking_writes` actúa como permiso maestro obligatorio para todas las escrituras (incluidas `allow_auto_booking` y `allow_contingent_booking`); `PreAuthorization.check_valid` verifica todos los campos almacenados (cuenta, club, servicio, fechas, días, horario, coste, moneda, contingente, titular y chat); `select_watch_slot` exige `confirm=true` explícito.
- **Cola persistente de entrega de avisos (`list_notifications`, `acknowledge_notification`, `Store v3`)**: persiste cada aviso de búsqueda con estado (`pending`, `accepted_by_bridge`, `delivered`, `failed`, `expired`), caduca automáticamente ofertas vencidas para evitar envíos tardíos tras reconexión del puente, migra `Store v1/v2 → v3` sin reactivar autorizaciones caducadas ni inseguras y mide intervalos adaptativos por tiempo real restante (sensible a DST).

## [0.5.1] — Migración automática del almacén de búsquedas (`v1 -> v2`)

### Correcciones
- **Migración transparente de `watches` desde `0.4.0` (`_WatchStore._async_migrate_func`)**: evita `NotImplementedError` en `homeassistant.helpers.storage` al actualizar instalaciones `0.4.0` que ya tenían un almacén `v1` de búsquedas temporales en disco.

## [0.5.0] — Vigilancia autónoma persistente en HAOS, reserva automática anticipada y selección determinista sin IA

### Correcciones críticas (P0 / P1)
- **Prevención de falsas cancelaciones confirmadas (`_do_cancel_booking`, `async_get_bookings_detailed`)**: nuevo `BookingsFetchResult` inmutable que conserva todos los identificadores en crudo (incluso en registros incompletos sin `endDateTime`), contabiliza `skipped_records`, detecta paginación/truncado y devuelve `unknown_result` ante cualquier duda tras reconciliación acotada de solo lectura.
- **Separación estricta entre coste monetario y consumo de prestaciones (`_parse_pricing_info`, `_validate_acknowledged_price`)**: cualquier indicador de bono/contingente (`USAGE_REQUIRES_CONTINGENT`, `requiresContingent`, `voucherRequired`, etc.) exige confirmación explícita (`acknowledged_contingent=true`) aunque el importe monetario sea `0,00 EUR`.
- **Resúmenes completos de confirmación (`prepare_operation`)**: `book_class`, `book_appointment` y `cancel_booking` muestran siempre club, servicio/clase, fecha, hora inicio-fin, duración, precio exacto y moneda, aviso de consumo de prestación, lista de espera y penalización.
- **Franja horaria completa y caducidad en zona horaria del club (`SlotFilter`, `compute_watch_expiry`)**: por defecto (`match_mode="full"`), la cita completa (inicio y fin) debe caber dentro de la franja solicitada (con modo alternativo `start_only`, ventanas nocturnas, `Europe/Madrid`, `Atlantic/Canary` y cambio de año); las búsquedas caducan exactamente cuando deja de caber un turno válido en la zona horaria del club sin truncarse a 72 h.

### Nuevas funcionalidades
- **Búsquedas autónomas persistentes en HAOS (0 consumo periódico de IA)**: modalidades `notify_only`, `notify_and_select`, `auto_book` y `better_slot`, persistencia `Store`, recuperación segura tras reinicio durante `BOOKING_IN_PROGRESS`, preferencias deterministas (`earliest`, `latest`, `nearest_time`, `before_next_booking`, `preferred_days`) y sensor `Búsquedas activas` (`active_watches`) con historial acotado sin PII.
- **Autorización anticipada delimitada y revocable**: vinculada a solicitante, cuenta, chat, club, servicio, fechas, franja, coste máximo, moneda, contingente y límite de 1 reserva, gobernada por permisos granulares en Opciones (`allow_booking_writes`, `allow_auto_booking`, `allow_contingent_booking`, todos desactivados por defecto).
- **Contexto conversacional persistente y parser determinista (`handle_reply`)**: congela opciones numeradas (`1..N`), interpreta respuestas cortas en español sin invocar ningún LLM, deduplica mensajes por `message_id`, desambigua múltiples búsquedas y bloquea respuestas de remitentes no titulares.
- **Gestión completa de búsquedas y frecuencia adaptativa**: acciones `get_watch`, `update_watch`, `pause_watch`, `resume_watch`, `cancel_all_watches`, `get_watch_matches`, `select_watch_slot`, `authorize_auto_booking`, `revoke_auto_booking`, `get_watch_history` y `handle_reply`; frecuencia adaptativa (`15 / 10 / 5 min`) y coalescencia HTTP (10 búsquedas equivalentes comparten una única petición por ciclo).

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
