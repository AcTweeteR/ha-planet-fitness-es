# Lista de preparación para el catálogo general (`hacs/default`)

> [!IMPORTANT]
> Este documento prepara la propuesta para el catálogo oficial de Home Assistant Marketplace (`hacs/default`), **sin enviarla** hasta recibir autorización expresa del mantenedor. La distribución mediante **Añadir desde enlace** funciona de manera totalmente independiente.

## Comprobaciones de requisitos del catálogo

| Requisito | Estado | Evidencia |
| --- | --- | --- |
| Repositorio público en GitHub | Cumplido | `https://github.com/AcTweeteR/ha-planet-fitness-es` |
| Descripción y topics configurados | Cumplido | Descripción en español + 7 topics relevantes |
| Issues habilitados | Cumplido | `has_issues: true` con plantillas `bug.yml` y `feature.yml` |
| Licencia OSI aprobada | Cumplido | `LICENSE` (MIT) + atribuciones en `THIRD_PARTY.md` |
| `hacs.json` en raíz (formato estándar sin ZIP propio) | Cumplido | `name`, `country: "ES"`, `homeassistant: "2026.11.0"` |
| Un único dominio bajo `custom_components/` | Cumplido | `custom_components/planet_fitness_es/` |
| `manifest.json` completo con `categories`, `connectivity`, `version`, `codeowners`, `documentation`, `issue_tracker` | Cumplido | Validado por `hassfest` (`Invalid integrations: 0`) |
| Icono original en `brand/icon.png` y `brand/icon@2x.png` | Cumplido | Arte geométrico original sin logotipos registrados |
| Validación `hacs/action` sin controles omitidos (`ignore` vacío) | Cumplido | `All (10) checks passed` en GitHub Actions |
| Releases estables publicadas con etiquetas `X.Y.Z` y notas | Cumplido | Publicadas mediante `.github/workflows/release.yml` |
| README con documentación clara e imagen | Cumplido | `README.md`, `docs/CAPABILITY_MATRIX.md`, `docs/AUTOMATIONS.md` |
| Pruebas automáticas y compatibilidad mínima verificada | Cumplido | `pytest` en Core `2026.11.3` y `2026.12.3` |

## Propuesta lista para enviar (cuando se autorice)

- **Repositorio destino**: `https://github.com/hacs/default`
- **Archivo a editar**: `integration` (añadir `"AcTweeteR/ha-planet-fitness-es"` en orden alfabético).
- **Nota**: al entrar en el catálogo general, la comprobación periódica de actualizaciones pasa de cada 48 horas (repositorio personalizado) a cada 6 horas vía catálogo.
