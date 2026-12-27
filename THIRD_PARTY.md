# Procedencia y licencias de terceros

Todo el código propio de este repositorio se publica bajo licencia **MIT** ([LICENSE](LICENSE)). A continuación se registra la auditoría de los cuatro repositorios de referencia consultados, qué patrones compatibles se han adaptado con atribución y qué partes se han descartado explícitamente por ser incompatibles con España.

| Proyecto de referencia | Revisión consultada | Licencia | Uso en este proyecto | Motivo / Detalle |
| --- | --- | --- | --- | --- |
| [JonasJoKuJonas/homeassistant-MySports](https://github.com/JonasJoKuJonas/homeassistant-MySports) | `ae995e4a1e7dfa45b9df45d102bda3b7a357d80c` (2026-12-07) | MIT (Copyright 2026 Jonas) | **Adaptado conceptualmente** en `custom_components/planet_fitness_es/api.py` | Convenciones de sesión MySports/Magicline (`POST /login`, `GET /v1/me/info`, `X-Nox-Client-Type: WEB`, `/nox/v1/studios/{id}/utilization/v2/active-checkin`, `/nox/v2/bookableitems/courses/with-canceled`). Reescrito por completo a `aiohttp` asíncrono contra `https://miembro.planetfitness.es` con descubrimiento dinámico de `/whitelabelconfigs/web` y `X-Tenant`. No se conecta a `www.mysports.com`. |
| [dancmorgan/pfau-occupancy-ha](https://github.com/dancmorgan/pfau-occupancy-ha) | `de93cca375beb5ddab55f6e85de4bba6b5905356` (2026-11-07) | MIT (Copyright 2026 Dan Morgan) | **Adaptado** en `custom_components/planet_fitness_es/hours.py` y `trend.py` | Evaluación de horarios semanales con cambio de hora (DST) y cruce de medianoche (`hours.py`) y regresión lineal móvil con banda muerta e histéresis para tendencia de ocupación (`trend.py`). Descartados el cliente PyPI australiano `pfau-occupancy` y `clubs.yaml`. |
| [sharpsan/planet_fitness_ha](https://github.com/sharpsan/planet_fitness_ha) | `32f18b5c17d5409dc2d6847320f5d592aa1e13fd` (2026-12-21) | MIT (Copyright 2026 sharpsan) | **Adaptado** en `custom_components/planet_fitness_es/diagnostics.py` y `requirements-test.txt` | Estructura de redacción estricta de diagnósticos y configuración de pruebas con `pytest-homeassistant`. Descartados el cliente Auth0 US (`api.planetfitness.com/mobile`), facturación y códigos postales de EE. UU. |
| [SiloCityLabs/pf-hacs](https://github.com/SiloCityLabs/pf-hacs) | `d82f17717a5d7c1ad5184e2c9bea9d9aa8e51b15` (2026-08-27) | Apache-2.0 | **No importado** | Basado en Auth0 US y generación local de QR TOTP incompatible con Planet Fitness España (Magicline). No se incorpora código ni dependencias de este repositorio. |

## Avisos MIT conservados

Las adaptaciones parciales indicadas arriba conservan la licencia MIT compatible con este proyecto:

- `homeassistant-MySports`: Copyright (c) 2026 Jonas (MIT License).
- `pfau-occupancy-ha`: Copyright (c) 2026 Dan Morgan (MIT License).
- `planet_fitness_ha`: Copyright (c) 2026 sharpsan (MIT License).
