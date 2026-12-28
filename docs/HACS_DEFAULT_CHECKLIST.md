# Lista de preparación para el catálogo general (`hacs/default` / Home Assistant Marketplace)

> [!IMPORTANT]
> Este documento audita individualmente cada requisito oficial vigente de **Home Assistant Marketplace** (`https://contributors.home-assistant.io/marketplace/`) y `https://github.com/hacs/default`, y deja redactada la propuesta lista para enviar **solo cuando el mantenedor lo autorice expresamente**. No se ha enviado ninguna PR a repositorios de terceros.

## Auditoría punto por punto de requisitos oficiales

| Requisito | Fuente oficial | Estado | Evidencia verificada |
| --- | --- | --- | --- |
| Repositorio público en GitHub con historial real y actividad | Marketplace / `hacs/default` | Cumplido | `https://github.com/AcTweeteR/ha-planet-fitness-es` |
| Descripción y topics configurados en GitHub | `hacs/action` | Cumplido | Descripción en español + 7 topics relevantes |
| Issues habilitados + plantillas | `hacs/action` | Cumplido | `has_issues: true` + `.github/ISSUE_TEMPLATE/{bug,feature}.yml` |
| Licencia OSI aprobada + atribución de terceros | Marketplace | Cumplido | `LICENSE` (MIT) + `THIRD_PARTY.md` |
| `hacs.json` válido con filtro de país (`"country": "ES"`) y versión mínima HA | Marketplace (integración nacional) | Cumplido | `name: "Planet Fitness España"`, `country: "ES"`, `homeassistant: "2026.11.0"` |
| Un único dominio bajo `custom_components/` | `hassfest` / Marketplace | Cumplido | `custom_components/planet_fitness_es/` |
| `manifest.json` completo (`categories`, `connectivity`, `version`, `codeowners`, `documentation`, `issue_tracker`) | `hassfest` / Marketplace 2026.11+ | Cumplido | Validado en CI sin errores |
| Activos de marca locales originales (`brand/icon.png`, `brand/icon@2x.png`) | Marketplace 2026.11+ | Cumplido | Arte geométrico original sin logotipos registrados |
| `hacs/action` en verde sin controles ignorados (`ignore` vacío) | Marketplace | Cumplido | `All checks passed` en `.github/workflows/validate.yml` |
| `hassfest` en verde sin advertencias ni exclusiones | Marketplace | Cumplido | `Invalid integrations: 0` en CI |
| Releases semánticas estables con notas (`0.1.0`, `0.1.1`, `0.2.0`, `0.3.0`, `0.3.1`, `0.4.0`) | Marketplace | Cumplido | Publicadas con `.github/workflows/release.yml` |
| Documentación completa ES + EN, botones *My Home Assistant*, FAQ, privacidad y panel | Buenas prácticas Marketplace | Cumplido | `README.md`, `docs/README.en.md`, `docs/FAQ.md`, `docs/DASHBOARD.md`, `CHANGELOG.md` |
| Pruebas automatizadas en mínimo soportado y versión actual | Calidad | Cumplido | 71 pruebas en verde en HA Core `2026.11.3` y `2026.12.3` + Ruff |
| Revisión manual del equipo del catálogo general | Externo (`hacs/default`) | **Pendiente de envío y revisión externa** | La documentación oficial indica que la cola de revisión puede tardar varios meses; mientras tanto la instalación por enlace funciona sin límites. |

## Propuesta lista para enviar a `hacs/default` (cuando se autorice)

- **Repositorio destino**: `https://github.com/hacs/default`
- **Archivo**: `integration` (añadir `"AcTweeteR/ha-planet-fitness-es"` en orden alfabético).
- **Título sugerido de la PR**: `Adds new integration [AcTweeteR/ha-planet-fitness-es]`
- **Descripción sugerida**:
  > Community Home Assistant integration for **Planet Fitness España** (`country: ES`), connecting exclusively over verified HTTPS to `https://miembro.planetfitness.es`. Provides PF Cuts availability and lossless smart alerts, club opening hours (including holiday schedules), group classes, live/historic occupancy, optional member bookings with strict fail-closed pricing/cancellation checks, and bilingual ES/EN UI & documentation. Validated with `hassfest`, `hacs/action` (zero ignored checks), Ruff, and 71 automated tests on HA Core 2026.11 and 2026.12.
