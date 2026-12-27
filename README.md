# Planet Fitness España para Home Assistant

[![Validación](https://github.com/AcTweeteR/ha-planet-fitness-es/actions/workflows/validate.yml/badge.svg)](https://github.com/AcTweeteR/ha-planet-fitness-es/actions/workflows/validate.yml)
[![Licencia MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**En desarrollo.** Este repositorio contiene la preparación del proyecto. Todavía no hay una integración instalable. Espera a la [primera versión estable](https://github.com/AcTweeteR/ha-planet-fitness-es/releases) antes de añadirlo. Proyecto independiente, sin afiliación a Planet Fitness, MySports, Sport Alliance ni Home Assistant.

## Qué queremos resolver

La prioridad es saber cuándo queda una cita de peluquería y poder abrir la reserva del club desde Home Assistant. El portal español separa las citas de PF Cuts de las clases. El registro de entradas también es distinto de la acreditación digital para acceder al gimnasio.

| Función prevista | Criterio para ofrecerla |
| --- | --- |
| PF Cuts | Disponibilidad verificable por club, servicio y fecha. Si solo existe un enlace, se indicará expresamente. |
| Mis reservas y clases | Calendarios separados con zona horaria del club y cambios sincronizados. |
| Ocupación | Diferenciar el porcentaje actual del perfil horario habitual. |
| Asistencia | Historial privado y opcional. |
| Reservar o cancelar | Solo si el proveedor habilita esa operación para el socio y se confirma su resultado. |

## Instalación y actualizaciones previstas

Una vez publicada la primera versión, abre **Ajustes → Marketplace → Añadir desde enlace**, conecta GitHub desde el asistente oficial y añade `https://github.com/AcTweeteR/ha-planet-fitness-es` como integración. Instala la versión estable y sigue las indicaciones de Home Assistant. Si hace falta, termina desde **Ajustes → Dispositivos y servicios → Añadir integración**.

El objetivo inicial es Core 2026.11 o posterior. Se confirmará con pruebas antes de publicar. Para recibir avisos instala desde Marketplace y conserva la conexión con GitHub. Comprueba la entidad de actualización en **Ajustes → Actualizaciones** cuando haya una versión nueva. Una instalación por copia manual no queda gestionada por Marketplace.

- [Cómo publicar, comprobar una actualización y volver atrás](docs/RELEASES.md)
- [Seguridad y privacidad](SECURITY.md) · [Contribuir](CONTRIBUTING.md) · [Proyectos de referencia](THIRD_PARTY.md)
- [Documentación oficial de Marketplace](https://www.home-assistant.io/integrations/marketplace/)
