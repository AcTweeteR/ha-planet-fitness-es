# Matriz de capacidades · Planet Fitness España

Investigación contrastada frente al portal oficial `https://miembro.planetfitness.es/` (plataforma white-label Magicline / MySports Selfservice, descubrimiento dinámico en `/whitelabelconfigs/web`) y la documentación pública de Sport Alliance / Magicline Open API.

> [!NOTE]
> Ninguna clave de administrador de club (`x-api-key` de la Open API B2B de Magicline) ni secreto de la app móvil se utiliza ni se solicita. Todas las llamadas se realizan exclusivamente por HTTPS verificado contra `https://miembro.planetfitness.es`.

| Función | Fuente / Endpoint verificado | Permiso | Método | Unidad / Zona | Estado en integración | Limitaciones comprobadas |
| --- | --- | --- | --- | --- | --- | --- |
| Descubrimiento de tenant y grupo | `GET /whitelabelconfigs/web` | Público | `GET` | JSON (`tenantName`, `publicFacilityGroup`) | Implementado | Descubrimiento dinámico en tiempo de ejecución. |
| Catálogo de clubes en España | `GET /nox/public/v1/studios` | Público | `GET` | Lista de clubes (`zoneId`, ej. `Europe/Madrid`) | Implementado | Sin identificadores fijos en código. |
| Detalle del club y horarios | `GET /nox/public/v1/studios/{studioId}` | Público | `GET` | `openingHours` + `closingHoursDtos` (zona del club) | Implementado | Incluye cambios de hora CET/CEST y cierre en `00:00:00`. |
| Servicios reservables (PF Cuts) | `GET /nox/public/v1/bookableitems/benefits` (o `/nox/v1/...`) | Público o Socio | `GET` | Duración en minutos, `bookingInfo.usable` | Implementado | Descubrimiento dinámico por club (`PF Cuts Hombre`, `PF CUTS Mujer`, etc.). |
| Disponibilidad de turnos PF Cuts | `GET /nox/{public/}v4/bookable-items/single-appointment-benefit/{benefitId}` + `/next-available` | Público o Socio | `GET` | `ZonedDateTime` en zona del club | Implementado | Límite del proveedor: máximo 7 días por consulta (la integración divide automáticamente horizontes de hasta 28 días en bloques de ≤7 días). En modo público no refleja elegibilidad de membresía (`usable`). |
| Enlace oficial a reserva de cita | `https://miembro.planetfitness.es/appointment/{benefitId}` | Web oficial | Enlace HTTPS | URL sin secretos ni parámetros privados | Implementado (atributo `booking_portal_link`) | Validado estrictamente contra el host oficial. |
| Avisos de nuevos huecos | Evento local `planet_fitness_es_slot_available` | Local HA | Bus de eventos | Clave estable `club:servicio:inicio_utc:recursos` | Implementado | Deduplicación persistida entre sondeos, recargas, reinicios y caídas de red; detecta desaparición y reaparición. Sin envíos externos por defecto. |
| Clases colectivas y horarios | `GET /nox/{public/}v2/bookableitems/courses/with-canceled` | Público o Socio | `GET` | Calendario en zona del club, plazas `booked/max` | Implementado | Calendario independiente de `Mis reservas`. |
| Aforo actual e histórico | `GET /nox/{public/}v1/studios/{studioId}/utilization/reveal`, `v2/today`, `v2/historic/week`, `v2/active-checkin`, `v2/indicator/limits` | Público o Socio (según club) | `GET` | `%` (`today` = real actual; `historic/week` = perfil horario habitual) | Implementado | En los clubes españoles comprobados en modo público, `utilization/reveal` devuelve `false` (el club no publica aforo sin sesión o lo tiene desactivado). Cuando está oculto, el estado es `not_published` y nunca se inventan personas ni porcentajes. |
| Inicio de sesión de socio | `POST /login` + `GET /v1/me/info` | Socio | `POST` / `GET` | Sesión HTTPS (cookies/token en memoria) | Implementado | Credenciales enviadas únicamente a `miembro.planetfitness.es`. Nunca se guardan nombre, correo ni número de socio en `unique_id`, estados ni diagnósticos. |
| Mis reservas | `GET /v1/aggregated/calendaritems/current` (respaldo `/nox/v1/calendar/current`) | Socio | `GET` | Calendario en zona del club | Implementado | Separado de clases y de citas disponibles. |
| Reservar cita / clase | `POST /nox/v1/calendar/booksingle` y `POST /nox/v1/calendar/bookcourse` | Socio + opt-in explícito | `POST` (sin reintentos automáticos) | Confirmación verificada en `Mis reservas` | Implementado (desactivado por defecto) | Requiere activar `Permitir reservas y cancelaciones` en opciones + confirmación explícita de club, servicio, horario, coste y condiciones. Validado con dobles de prueba (sin reservas reales en CI). |
| Cancelar reserva propia | `GET /nox/v1/calendar/{id}/cancelationruleinfo` + `DELETE /v1/aggregated/calendaritems/{uuid}` | Socio + opt-in explícito | `GET` + `DELETE` (sin reintentos) | Verificación de titularidad y borrado en `Mis reservas` | Implementado (desactivado por defecto) | Bloquea cancelaciones fuera de plazo si el servidor informa `CANCELATION_AFTER_LATEST_NOT_POSSIBLE`. |
| Historial de asistencia y estadísticas | `GET /nox/v1/studios/checkin/history/report` | Socio + opt-in | `GET` | Conteo 30 días, anual, racha semanal, última fecha | Implementado (deshabilitado por defecto) | Entidades deshabilitadas por defecto en el registro por privacidad. |
| QR de acceso dinámico al club | Open API B2B `GET /v1/customers/{customerId}/access-code` (`x-api-key` de centro) / App oficial | No disponible para cuenta web de socio | N/A | N/A | **No implementado por limitación del proveedor** | El portal web `miembro.planetfitness.es` no expone ningún endpoint de pase QR (la única referencia QR en su bundle corresponde a la pasarela de pago Adyen). La Open API documentada exige clave B2B habilitada por el club. **Alternativa:** usar la aplicación móvil oficial *Planet Fitness España II* para el acceso físico al gimnasio. |

## Referencias consultadas

- [Magicline Open API · General Information](https://developer.sportalliance.com/apis/magicline/openapi/general-information)
- [Magicline Open API · Working with appointments](https://developer.sportalliance.com/apis/magicline/usecases/appointments)
- [Magicline Open API · Working with dynamic QR code access](https://developer.sportalliance.com/apis/magicline/usecases/dynamic-qr-access-code)
- [Home Assistant Marketplace · Documentación de usuario](https://www.home-assistant.io/integrations/marketplace/)
- [Home Assistant Contributors · Marketplace Guides](https://contributors.home-assistant.io/marketplace/guides/releases/)
