# Planet Fitness España para Home Assistant

[![Validación](https://github.com/AcTweeteR/ha-planet-fitness-es/actions/workflows/validate.yml/badge.svg)](https://github.com/AcTweeteR/ha-planet-fitness-es/actions/workflows/validate.yml)
[![Licencia MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

Integración comunitaria para **Home Assistant** que conecta con el portal oficial de **Planet Fitness España** (`https://miembro.planetfitness.es/`) para consultar disponibilidad de **PF Cuts**, recibir avisos deduplicados de nuevos huecos, seguir horarios, clases, ocupación (cuando el club la publica) y gestionar tus reservas desde Home Assistant y asistentes domésticos.

> Proyecto independiente, sin afiliación a Planet Fitness, MySports, Sport Alliance ni Home Assistant.

<p align="center">
  <img src="custom_components/planet_fitness_es/brand/icon.png" alt="Icono original de Planet Fitness España para Home Assistant" width="128" />
</p>

## Funciones verificadas

| Función | Modo público (sin cuenta) | Modo socio (`miembro.planetfitness.es`) | Detalles |
| --- | --- | --- | --- |
| **PF Cuts** (huecos y estado) | Sí | Sí (incluye verificación de membresía) | Próximo hueco, nº de huecos en horizonte (hasta 28 días en bloques de ≤7), filtros por días y franja horaria, estado explícito y enlace oficial al portal. |
| **Avisos de nuevos huecos** | Sí | Sí | Evento `planet_fitness_es_slot_available` filtrado, deduplicado y persistido entre reinicios y cortes de red. |
| **Horarios de apertura** | Sí | Sí | Sensor binario `Club abierto`, horario de hoy y próximo cambio (CET/CEST). |
| **Clases colectivas** | Sí | Sí | Calendario `Clases del club` y sensor de próxima clase con plazas. |
| **Aforo actual / histórico** | Si el club lo publica | Si el club lo publica | Verifica `utilization/reveal`; separa `%` actual de perfil histórico, tendencia móvil y hora más tranquila, sin inventar personas. |
| **Mis reservas** | No | Sí | Calendario `Mis reservas` separado de clases y citas disponibles + acción `list_bookings`. |
| **Reservar / Cancelar** | No | Opcional (desactivado por defecto) | Opt-in explícito, validación previa, confirmación de club/servicio/horario/coste y verificación en `Mis reservas`. |
| **Historial de asistencia** | No | Opcional (deshabilitado por defecto) | Visitas 30 días, anuales, racha semanal y última fecha. |
| **QR de entrada** | No | No disponible vía web | Ver [matriz de capacidades](docs/CAPABILITY_MATRIX.md): usa la app oficial *Planet Fitness España II*. |

## Instalación desde Home Assistant Marketplace

1. Abre **Ajustes → Marketplace → Añadir desde enlace**.
2. Conecta tu cuenta de GitHub desde el asistente oficial si aún no está vinculada.
3. Añade la URL del repositorio: `https://github.com/AcTweeteR/ha-planet-fitness-es` (categoría **Integración**).
4. Instala la última versión estable y reinicia **Home Assistant Core** cuando lo solicite la interfaz.
5. Configura tu club (en modo público o con cuenta de socio) desde **Ajustes → Dispositivos y servicios → Añadir integración → Planet Fitness España**.

> **Requisito mínimo:** Home Assistant Core **2026.11.0** o posterior.
> **Actualizaciones:** al instalar desde Marketplace con GitHub conectado, Home Assistant crea automáticamente la entidad `update` y muestra las nuevas versiones y sus notas en **Ajustes → Actualizaciones**.

## Privacidad y datos conservados en Home Assistant

- Las credenciales (solo si eliges el modo socio) se almacenan cifradas/gestionadas por Home Assistant en `config_entries` (incluidas en copias de seguridad de HA) y únicamente se envían por HTTPS verificado a `https://miembro.planetfitness.es`.
- Los identificadores únicos (`unique_id`), estados, atributos, eventos y diagnósticos **nunca** almacenan correos, contraseñas, nombres personales, números de socio, direcciones privadas ni códigos QR.
- El historial de asistencia es opcional y sus entidades están deshabilitadas por defecto.

## Documentación

- [Matriz de capacidades y límites del proveedor](docs/CAPABILITY_MATRIX.md)
- [Automatizaciones y uso con asistentes domésticos](docs/AUTOMATIONS.md)
- [Publicación, actualizaciones A → B y reversión](docs/RELEASES.md)
- [Seguridad y privacidad](SECURITY.md) · [Contribuir](CONTRIBUTING.md) · [Procedencia de terceros](THIRD_PARTY.md)
