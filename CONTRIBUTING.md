# Contribuir

Trabaja en una rama y abre una PR contra main. Explica qué se ha validado en un entorno de prueba y qué queda pendiente. Conserva los identificadores de entidades y prueba las migraciones. No uses cuentas reales en CI. Revisa el diff completo antes de publicarlo.

Ejecuta `python3 scripts/check.py` y los tests del componente si ya existe. Al introducir el componente, añade `requirements-test.txt` con las dependencias de prueba compatibles con Core, pruebas pytest, icono original, traducciones y notas en `releases/X.Y.Z.md`. Asegúrate de que la matriz de Python de CI coincide con las versiones de Core soportadas.

Para reutilizar código ajeno registra origen, revisión, ficheros, licencia y modificaciones en THIRD_PARTY.md. Conserva los avisos y licencias aplicables. Consulta [el procedimiento de publicación](docs/RELEASES.md).
