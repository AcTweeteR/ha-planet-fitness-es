# Preguntas frecuentes, solución de problemas y privacidad

## Preguntas frecuentes (FAQ)

### ¿Por qué el aforo aparece como `No publicado por el club` en modo público?
En la mayoría de los clubes de Planet Fitness España, el portal `miembro.planetfitness.es` devuelve `utilization/reveal = false` cuando no hay sesión autenticada. Al iniciar sesión en **Modo socio** (puedes actualizar en el sitio usando **Reconfigurar**), los clubes que publican su aforo para socios devuelven tanto el porcentaje actual (`today`) como el perfil horario histórico semanal (`historic/week`).

### ¿El porcentaje de aforo indica el número exacto de personas?
No. El portal publica un porcentaje relativo de ocupación y, en algunos casos, un perfil horario histórico. La integración **nunca** convierte porcentajes en número de personas porque la capacidad máxima exacta del establecimiento no es pública. Las estimaciones históricas se marcan explícitamente con `is_estimate: true`.

### ¿Puedo mostrar mi código QR de acceso en Home Assistant?
No de forma oficial. El portal web `miembro.planetfitness.es` no expone ningún endpoint de pase QR para socios; la API de QR dinámico de Magicline (`GET /v1/customers/{customerId}/access-code`) está restringida a claves B2B (`x-api-key`) de operadores de gimnasios, y la aplicación oficial *Planet Fitness España II* no ofrece exportación a Apple Wallet ni Google Wallet. Para acceder físicamente al club utiliza siempre la aplicación oficial *Planet Fitness España II*.

### ¿Cómo paso de modo público a cuenta de socio sin duplicar entidades?
Abre **Ajustes → Dispositivos y servicios → Planet Fitness España → ⋮ → Reconfigurar**, selecciona **Cuenta de socio**, inicia sesión y confirma tu club y servicios. La integración actualiza la entrada existente sin duplicarla y conserva tus opciones.

### ¿Por qué no recibo avisos al instalar por primera vez o tras cambiar los filtros?
Es intencionado para evitar spam. La primera consulta memoriza los huecos ya existentes como línea base y cualquier cambio de filtros o recuperación tras un corte de red re-calibra la línea base en silencio. Los eventos `planet_fitness_es_slot_available` se disparan únicamente cuando aparecen huecos realmente nuevos (o liberados tras una cancelación).

### ¿Qué significa que `book_class` devuelva `outcome: waiting_list` y `confirmed: false`?
Que tu solicitud ha entrado en **lista de espera**, no en una plaza confirmada. La integración distingue estrictamente ambos estados para que ninguna automatización o asistente de voz te confirme por error una plaza que todavía está en espera.

## Solución de problemas

| Síntoma | Causa probable | Solución |
| --- | --- | --- |
| Error `401` o aviso de **Reautenticación necesaria** | Sesión o contraseña de `miembro.planetfitness.es` caducada o cambiada. | Haz clic en **Reconfigurar / Reautenticar** en la tarjeta de la integración en Home Assistant e introduce tus credenciales actualizadas. |
| Estado `Agenda no publicada` en PF Cuts | El club aún no ha abierto turnos en el horizonte consultado. | Aumenta `Horizonte de búsqueda` hasta 28 días o espera a que el club publique nuevos días (el evento te avisará automáticamente). |
| Estado `Sin huecos en la ventana` con `total_unfiltered_slots > 0` | Existen huecos, pero fuera de tu filtro de días o franja horaria. | Revisa `Días preferidos` y `Hora mínima / máxima` en **Opciones**. |
| `Error al reservar: Provider price is unknown` | El portal no incluyó información suficiente de precio o elegibilidad. | Por seguridad se bloquea la reserva automática; reserva manualmente desde el enlace `booking_portal_link`. |
| `Cancellation blocked: unknown policy` | El portal no devolvió la regla de cancelación completa. | Por seguridad no se cancela automáticamente sin conocer si hay penalización; cancela desde el portal oficial o la app. |
| Error temporal `429 Rate limit` | Demasiadas consultas en poco tiempo. | La integración respeta automáticamente `Retry-After`. Aumenta el intervalo de sondeo de PF Cuts en **Opciones** (recomendado: 10–15 min). |

## Política de privacidad

- **Destino único**: todas las peticiones HTTP se dirigen exclusivamente a `https://miembro.planetfitness.es` sobre TLS verificado.
- **Aislamiento de sesiones**: cada cuenta configurada utiliza su propio `CookieJar` aislado en memoria; nunca se comparten cookies entre cuentas ni con otras integraciones.
- **Sin datos personales en identificadores ni eventos**: los `unique_id`, estados, atributos, eventos y diagnósticos exportados omiten correos, contraseñas, nombres personales, números de socio, contratos, direcciones y datos bancarios.
- **Opt-in de datos sensibles**: el historial de asistencia y las escrituras de reservas están desactivados por defecto.

## Actualización y reversión

- **Actualización**: desde **Ajustes → Actualizaciones** (entidad `update.planet_fitness_espana` creada por Marketplace). Las migraciones de configuración (`v1 → v2 → v3`) son automáticas y conservan credenciales, opciones y nombres de entidades.
- **Reversión**: haz siempre una copia de seguridad de Home Assistant antes de actualizar. Si necesitas volver a una versión anterior con un esquema de configuración menor (`v3 → v2`), restaura la copia de seguridad de Home Assistant Core correspondiente.
