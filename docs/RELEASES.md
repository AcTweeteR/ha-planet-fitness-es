# Publicación y diagnóstico de actualizaciones

## Preparar una versión

1. Mantén un único directorio distribuible, `custom_components/planet_fitness_es/`. Todos sus recursos deben viajar ahí. Conserva `hacs.json` en la raíz y revisa el mínimo de Core contra pruebas reales. No se usa un ZIP personalizado.
2. En una rama, incrementa `version` en el manifest a X.Y.Z y crea `releases/X.Y.Z.md` con cambios reales, compatibilidad, posibles migraciones, reinicio y reversión. Actualiza el README. Para una versión estable no uses prefijo v ni sufijos.
3. Ejecuta `python3 scripts/check.py --release X.Y.Z`, pruebas pytest, validación HACS y hassfest. Antes del primer componente, Validate solo comprueba la preparación. El flujo de publicación rechaza un árbol sin componente.
4. Revisa y fusiona en main. Desde Actions ejecuta **Publish stable release** en main indicando X.Y.Z, o ejecuta `gh workflow run release.yml --ref main -f version=X.Y.Z` desde el clon autorizado. No crees el tag manualmente. El flujo vuelve a validar, rechaza reutilizar etiquetas y publica la revisión validada junto con sus notas.
5. Comprueba el resultado en Actions y Releases. Verifica que latest, tag, SHA y manifest coinciden y que la versión publicada incluye hacs.json. Si una publicación ya existe y falla la comprobación final, revisa el estado antes de reintentar. Corrige una versión publicada con otra superior. No muevas tags.

## Prueba de aceptación A → B

Instala A desde el enlace del repositorio en Marketplace, configura el componente y anota localmente el identificador real de su entidad update. Comprueba installed_version=A, latest_version=A y estado off. Guarda una copia recuperable antes de modificar el entorno. Publica B con una mejora comprobada. Si B ya existe puedes instalar A desde el selector para comprobar la oferta de B. El segundo método no prueba el sondeo periódico.

Con GitHub conectado, los repositorios personalizados se comprueban al inicio de Home Assistant y cada 48 horas. El catálogo general se consulta cada 6 horas. Registra el modo real de detección. Verifica estado on, installed_version=A, latest_version=B, notas y aparición en Actualizaciones. No simules estados. Instala B desde Marketplace, aplica el reinicio de Core indicado por Home Assistant en una ventana autorizada y verifica B/B, off, mismos identificadores, configuración y datos frescos. No hace falta reiniciar el equipo anfitrión.

Si no aparece B, revisa conexión GitHub, límites, disponibilidad de la entidad, versión omitida, canal de preversiones, compatibilidad mínima, releases publicadas y hacs.json en ambos tags. No añadas un segundo actualizador. Para volver atrás, usa el selector de versiones si los datos son compatibles. Si no, restaura la copia previa según el procedimiento autorizado. Verifica la recuperación del componente y del resto del sistema.

## Referencias

- [Publicación de versiones](https://contributors.home-assistant.io/marketplace/guides/releases/)
- [Formato de hacs.json](https://contributors.home-assistant.io/marketplace/reference/hacs-json/)
- [Controles de validación](https://contributors.home-assistant.io/marketplace/reference/validation/)
- [Instalación, conexión y actualizaciones](https://www.home-assistant.io/integrations/marketplace/)
