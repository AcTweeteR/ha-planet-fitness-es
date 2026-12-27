# Lista de preparación para el catálogo general (`hacs/default` / Home Assistant Marketplace)

> [!IMPORTANT]
> Este documento verifica todos los requisitos vigentes de **Home Assistant Marketplace** (`contributors.home-assistant.io/marketplace/guides/catalog/`) y `hacs/default`, **sin enviar todavía ninguna solicitud a repositorios de terceros** hasta recibir autorización expresa del mantenedor. Mientras tanto, la instalación mediante **Añadir desde enlace** y el botón *My Home Assistant* funcionan de forma totalmente operativa.

## Comprobación de requisitos oficiales vigentes

| Requisito | Fuente oficial | Estado | Evidencia en el repositorio |
| --- | --- | --- | --- |
| Repositorio público en GitHub | Marketplace / `hacs/default` | Cumplido | `https://github.com/AcTweeteR/ha-planet-fitness-es` |
| Descripción y topics configurados en GitHub | `hacs/action` | Cumplido | Descripción en español + topics relevantes |
| Issues habilitados + plantillas | `hacs/action` | Cumplido | `has_issues: true` con `.github/ISSUE_TEMPLATE/bug.yml` y `feature.yml` |
| Licencia OSI aprobada | Marketplace | Cumplido | `LICENSE` (MIT) + atribuciones en `THIRD_PARTY.md` |
| `hacs.json` en raíz (formato estándar sin ZIP propio) | Marketplace | Cumplido | `name`, `country: "ES"`, `homeassistant: "2026.11.0"` |
| Un único dominio bajo `custom_components/` | `hassfest` / Marketplace | Cumplido | `custom_components/planet_fitness_es/` |
| `manifest.json` completo (`categories`, `connectivity`, `version`, `codeowners`, `documentation`, `issue_tracker`) | `hassfest` / Marketplace 2026.11+ | Cumplido | Validado en CI sin errores |
| Activos de marca locales originales (`brand/icon.png`, `brand/icon@2x.png`) | Marketplace 2026.11+ | Cumplido | Arte geométrico original sin logotipos registrados |
| `hacs/action` en verde sin controles ignorados (`ignore` vacío) | Marketplace | Cumplido | `All checks passed` en `.github/workflows/validate.yml` |
| `hassfest` en verde sin advertencias ni exclusiones | Marketplace | Cumplido | `Invalid integrations: 0` en CI |
| Releases estables con etiquetas semánticas `X.Y.Z` y notas de versión | Marketplace | Cumplido | Publicadas mediante `.github/workflows/release.yml` (`0.1.0`, `0.1.1`, `0.2.0`, `0.3.0`) |
| Documentación completa (ES + EN), botones *My Home Assistant*, FAQ y privacidad | Buenas prácticas Marketplace | Cumplido | `README.md`, `docs/README.en.md`, `docs/FAQ.md`, `docs/DASHBOARD.md`, `CHANGELOG.md` |
| Pruebas automatizadas en mínimo soportado y versión actual | Calidad | Cumplido | `pytest` (54 pruebas) en Core `2026.11.3` y `2026.12.3` + Ruff |
| Revisión manual de mantenedores del catálogo | Externo (`hacs/default`) | **Pendiente de envío y revisión externa** | La documentación oficial advierte de que las solicitudes al catálogo general pueden tardar varios meses en revisarse; no depende del código del repositorio. |

## Pasos listos para cuando se autorice el envío

1. Hacer fork de `https://github.com/hacs/default`.
2. Añadir `"AcTweeteR/ha-planet-fitness-es"` en orden alfabético dentro del archivo `integration`.
3. Abrir una Pull Request en `hacs/default` completando su checklist oficial y verificar que los checks automáticos de `hacs/default` pasan en verde.
4. Una vez aceptada, cualquier usuario podrá encontrar **Planet Fitness España** directamente en el buscador del catálogo general de Home Assistant Marketplace (y el intervalo de comprobación de actualizaciones pasará de 48 h a 6 h).
