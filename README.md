# Planet Fitness España para Home Assistant

[![Validación CI](https://github.com/AcTweeteR/ha-planet-fitness-es/actions/workflows/validate.yml/badge.svg)](https://github.com/AcTweeteR/ha-planet-fitness-es/actions/workflows/validate.yml)
[![Última versión](https://img.shields.io/github/v/release/AcTweeteR/ha-planet-fitness-es?label=versi%C3%B3n)](https://github.com/AcTweeteR/ha-planet-fitness-es/releases/latest)
[![Home Assistant mínimo](https://img.shields.io/badge/Home%20Assistant-2026.11%2B-41BDF5?logo=home-assistant&logoColor=white)](https://www.home-assistant.io/)
[![Licencia MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

> **English documentation:** [docs/README.en.md](docs/README.en.md)

Integración comunitaria e independiente para **Home Assistant** que conecta exclusivamente por HTTPS verificado con el portal oficial de **Planet Fitness España** (`https://miembro.planetfitness.es/`) para vigilar disponibilidad de **PF Cuts**, recibir avisos inteligentes sin spam, consultar horarios, clases, ocupación actual e histórica, y gestionar reservas desde Home Assistant y asistentes de voz o mensajería.

> Proyecto independiente, sin afiliación, patrocinio ni respaldo de Planet Fitness, MySports, Sport Alliance ni Home Assistant.

<p align="center">
  <img src="custom_components/planet_fitness_es/brand/icon.png" alt="Icono original de Planet Fitness España para Home Assistant" width="128" />
</p>

<p align="center">
  <a href="https://my.home-assistant.io/redirect/marketplace_repository/?owner=AcTweeteR&repository=ha-planet-fitness-es&category=integration" target="_blank" rel="noreferrer">
    <img src="https://my.home-assistant.io/badges/marketplace_repository.svg" alt="Abrir repositorio en Home Assistant Marketplace" />
  </a>
  <a href="https://my.home-assistant.io/redirect/config_flow_start/?domain=planet_fitness_es" target="_blank" rel="noreferrer">
    <img src="https://my.home-assistant.io/badges/config_flow_start.svg" alt="Añadir integración en Home Assistant" />
  </a>
</p>

## Requisitos mínimos

- **Home Assistant Core**: `2026.11.0` o superior (probado en `2026.11.3` y `2026.12.2` / `2026.12.3`).
- **Home Assistant Marketplace** con cuenta de GitHub conectada para recibir notificaciones de actualización nativas.
- **Sin dependencias externas**: funciona únicamente con las bibliotecas integradas de Home Assistant (`aiohttp`), sin contenedores, navegadores ni servidores auxiliares.

## Tabla de compatibilidad: Modo público vs. Modo socio

| Funcionalidad | Modo público (sin cuenta) | Modo socio (`miembro.planetfitness.es`) | Notas y límites del proveedor |
| --- | --- | --- | --- |
| **PF Cuts (próximo hueco, conteo y estado)** | Sí | Sí (incluye elegibilidad de membresía) | Horizonte hasta 28 días en bloques de ≤7 días, desglose hoy / mañana / 7d / 14d, filtros por días y franja horaria, enlace oficial al portal. |
| **Avisos inteligentes y búsquedas autónomas (0 IA)** | Sí (solo aviso) | Sí (aviso, selección o reserva automática opt-in) | Vigilancia 100 % local en HAOS (`notify_only`, `notify_and_select`, `auto_book`, `better_slot`), 0 llamadas periódicas a IA, frecuencia adaptativa `15/10/5 min`, coalescencia HTTP (10 búsquedas = 1 petición), franja horaria completa y caducidad en zona local. |
| **Calendario de huecos PF Cuts** | Opcional | Opcional | Entidad `calendar` deshabilitada por defecto para ver los turnos libres en el calendario de HA. |
| **Horarios de apertura y cierre** | Sí | Sí | Transiciones exactas al minuto en zona local del club (`Europe/Madrid`, `Atlantic/Canary`, etc.), cambios CET/CEST y festivos. |
| **Clases colectivas** | Sí | Sí | Calendario `Clases del club` y sensor de próxima clase con plazas y lista de espera. |
| **Aforo actual, tendencia e histórico** | Si el club lo publica en abierto | Sí (en clubes con `utilization/reveal=true`) | Porcentaje real actual, umbrales del club, barras observadas separadas de rellenos futuros, tendencia móvil, comparación histórica y mejores franjas estimadas (1 h, 2 h, mañana). |
| **Mis reservas** | No | Sí | Calendario `Mis reservas` separado de clases y huecos libres + acción `list_bookings`. |
| **Reservar y cancelar citas o clases** | No | Opcional (desactivado por defecto) | Requiere opt-in en Opciones, confirmación explícita de club, servicio, horario, importe exacto (`Decimal`) y moneda, validación de política de cancelación y reconciliación en `Mis reservas`. |
| **Resumen de membresía** | No | Opcional (deshabilitado por defecto) | Plan activo y fecha de renovación (sin datos bancarios ni personales). |
| **Historial de asistencia** | No | Opcional (deshabilitado por defecto) | Visitas esta semana, 30 días, anuales, racha semanal, última visita y días transcurridos. |
| **QR de acceso al gimnasio** | No | No disponible vía portal web | Limitación del proveedor: usa la app oficial *Planet Fitness España II*. Ver [matriz de capacidades](docs/CAPABILITY_MATRIX.md). |

## Instalación

### Desde Home Assistant Marketplace (recomendado)

1. Pulsa el botón **Abrir repositorio en Home Assistant Marketplace** superior, o abre **Ajustes → Marketplace → Añadir desde enlace**.
2. Añade `https://github.com/AcTweeteR/ha-planet-fitness-es` (categoría **Integración**).
3. Instala la última versión estable y reinicia **Home Assistant Core** cuando lo indique la interfaz.
4. Ve a **Ajustes → Dispositivos y servicios → Añadir integración → Planet Fitness España**.

### Configuración y reconfiguración sin pérdida de datos

- El asistente descubre dinámicamente todos los clubes de España y los servicios reservables (como *PF Cuts Hombre* / *PF CUTS Mujer*) sin identificadores fijos.
- Puedes **pasar de modo público a cuenta de socio**, cambiar de gimnasio o modificar los servicios supervisados desde **Ajustes → Dispositivos y servicios → Planet Fitness España → Reconfigurar** sin duplicar entradas ni perder tus opciones.
- Si tu sesión de socio caduca, Home Assistant abre automáticamente el flujo de **Reautenticación** desde la interfaz.

## Entidades disponibles

| Plataforma | Entidad | Por defecto | Descripción |
| --- | --- | --- | --- |
| `binary_sensor` | `Club abierto` | Activada | Indica en tiempo exacto si el gimnasio está abierto. |
| `binary_sensor` | `{servicio} disponible` | Activada | `on` cuando hay turnos compatibles en el horizonte. |
| `sensor` | `Próximo hueco {servicio}` | Activada | Fecha/hora del siguiente turno + atributos (`slots_today`, `slots_tomorrow`, `slots_next_7d`, `slots_next_14d`, `pricing`, `next_slots`, `booking_portal_link`). |
| `sensor` | `Huecos disponibles {servicio}` | Activada | Total de huecos compatibles en el horizonte. |
| `sensor` | `Estado agenda {servicio}` | Activada | `available`, `no_slots`, `agenda_not_published`, `club_closed`, `service_not_included`. |
| `sensor` | `Última comprobación correcta PF Cuts` | Activada (diagnóstico) | Marca temporal del último sondeo exitoso. |
| `sensor` | `Búsquedas activas` | Activada | Número de búsquedas autónomas vigentes, frecuencia adaptativa e historial acotado (sin PII). |
| `sensor` | `Aforo actual` | Activada | Porcentaje de ocupación actual + tendencia, comparación histórica, mejor franja horaria y previsión histórica (estimada). |
| `sensor` | `Nivel de ocupación` | Activada | `low`, `normal`, `high`, `very_high`, `closed`, `not_published`. |
| `sensor` | `Entradas activas` | Deshabilitada | Recuento de entradas activas solo si el club lo expone explícitamente. |
| `sensor` | `Horario de hoy` | Activada | Franja de apertura local del día actual. |
| `sensor` | `Próxima apertura o cierre` | Activada | Marca temporal exacta del siguiente cambio de horario. |
| `sensor` | `Próxima clase` | Activada | Inicio de la próxima clase colectiva con plazas y aforo. |
| `sensor` | `Próxima reserva` / `Reservas próximas` | Activada (socio) | Próxima reserva confirmada y conteo activo de `Mis reservas`. |
| `sensor` | `Plan de membresía` | Deshabilitada (socio) | Nombre del plan y fecha de renovación (sin datos bancarios). |
| `sensor` | `Visitas (semana / 30d / año)`, `Racha semanal`, `Última visita`, `Días desde última visita` | Deshabilitadas (socio + opt-in) | Estadísticas privadas de asistencia. |
| `calendar` | `Clases del club` | Activada | Horario de clases colectivas del club. |
| `calendar` | `Mis reservas` | Activada (socio) | Únicamente tus reservas personales. |
| `calendar` | `Huecos disponibles PF Cuts` | Deshabilitada | Turnos libres de PF Cuts en vista de calendario. |

## Acciones de Home Assistant (compatibles con Assist y asistentes domésticos)

| Acción | Tipo | Descripción |
| --- | --- | --- |
| `planet_fitness_es.check_availability` | Lectura (con respuesta) | Consulta huecos de PF Cuts con filtros (`weekdays`, `time_from`, `time_to`, `before_next_booking`) y opción `use_cached: true` (0 peticiones HTTP). |
| `planet_fitness_es.get_club_status` | Lectura (con respuesta) | Resumen instantáneo en caché (0 peticiones HTTP): estado abierto/cerrado, horario, aforo, tendencia, mejor franja horaria, próxima clase, próxima reserva y PF Cuts. |
| `planet_fitness_es.list_bookings` | Lectura (con respuesta) | Lista las reservas activas de `Mis reservas` (solo modo socio). |
| `planet_fitness_es.get_attendance_summary` | Lectura (con respuesta) | Estadísticas de asistencia semanal, 30 días, anual, racha y días desde la última visita (solo modo socio). |
| `planet_fitness_es.book_appointment` | Escritura (opt-in) | Reserva cita individual con validación estricta de club, servicio, horario, coste `Decimal`, moneda y reconciliación en `Mis reservas`. |
| `planet_fitness_es.book_class` | Escritura (opt-in) | Reserva clase colectiva con validación de horario, aforo, precio y distinción estricta entre plaza confirmada (`confirmed`) y lista de espera (`waiting_list`). |
| `planet_fitness_es.cancel_booking` | Escritura (opt-in) | Cancela una reserva propia tras validar titularidad y lista blanca *fail-closed* de políticas de cancelación (bloquea ante política desconocida, incompleta o vencida). |
| `planet_fitness_es.prepare_operation` / `execute_confirmed_operation` | Confirmación segura (opt-in) | Flujo en dos pasos con token de un solo uso, caducidad corta y vinculación a solicitante/chat + revalidación en vivo de precio y disponibilidad. |
| `planet_fitness_es.create_watch` / `update_watch` / `list_watches` / `get_watch` / `pause_watch` / `resume_watch` / `cancel_watch` / `cancel_all_watches` | Vigilancia autónoma (0 IA) | Gestiona búsquedas persistentes (`notify_only`, `notify_and_select`, `auto_book`, `better_slot`) con caducidad en zona horaria local y preferencias deterministas. |
| `planet_fitness_es.get_watch_matches` / `select_watch_slot` / `authorize_auto_booking` / `revoke_auto_booking` / `get_watch_history` / `handle_reply` | Selección y autorización | Selección numerada congelada, autorización anticipada revocable, historial acotado y parser determinista local de respuestas cortas sin invocar IA. |

## Privacidad y seguridad

- Cada entrada de configuración utiliza su propia sesión HTTP aislada con `CookieJar` independiente para evitar mezcla de sesiones entre varias cuentas.
- Las credenciales solo se envían por HTTPS verificado a `https://miembro.planetfitness.es` y nunca aparecen en `unique_id`, entidades, eventos, registros ni diagnósticos exportados.
- El historial de asistencia y las operaciones de reserva/cancelación están desactivados por defecto.

## Documentación completa

- [Documentación en inglés (English README)](docs/README.en.md)
- [Automatizaciones, avisos inteligentes y asistentes (Assist / WhatsApp)](docs/AUTOMATIONS.md)
- [Ejemplo de panel Lovelace 100 % nativo (móvil, tablet y escritorio)](docs/DASHBOARD.md)
- [Matriz de capacidades y límites del proveedor](docs/CAPABILITY_MATRIX.md)
- [Preguntas frecuentes, solución de problemas y privacidad](docs/FAQ.md)
- [Historial de cambios (CHANGELOG)](CHANGELOG.md)
- [Publicación, actualizaciones y reversión](docs/RELEASES.md)
- [Preparación para catálogo general (`hacs/default`)](docs/HACS_DEFAULT_CHECKLIST.md)
- [Seguridad](SECURITY.md) · [Contribuir](CONTRIBUTING.md) · [Créditos y licencias de terceros](THIRD_PARTY.md)
