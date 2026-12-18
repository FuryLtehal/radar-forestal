# Radar Forestal

Prototipo web de evaluación orientativa de parcelas, vegetación y exposición al fuego.

## Uso

Abre `index.html` en un navegador. La aplicación carga Leaflet y las capas del mapa desde servicios externos, por lo que necesita conexión a internet.

La página incluye dibujo de parcelas, anillos de referencia, presets para Occitanie y Aragón, cambio de idioma (español/francés) y exportación a PDF. Cuando las fuentes están disponibles, NDVI y métricas LiDAR proceden de datos públicos. El análisis es experimental y no constituye una evaluación técnica, legal ni un índice de riesgo de incendio calibrado.

## Publicación

GitHub Pages publica la carpeta raíz de la rama `main` en [furyltehal.github.io/radar-forestal](https://furyltehal.github.io/radar-forestal/). Cada actualización de `main` se refleja en el sitio.

## Trabajos asíncronos LiDAR

El botón de análisis envía el polígono a `.github/workflows/lidar-job.yml`. GitHub Actions valida la geometría, calcula área y buffers, consulta escenas Sentinel-2 L2A mediante STAC y publica el estado en `jobs/<job_id>.json` y `jobs/latest.json`. El navegador lee el resultado sin guardar el token.

Para pruebas personales, el formulario solicita un Fine-grained PAT limitado a este repositorio con permiso **Actions: write**. No incrustes ni compartas ese token; para permitir que visitantes anónimos inicien trabajos se necesita un intermediario seguro, como un Worker con el token guardado como secreto. El workflow recibe el GeoJSON y los JSON de estado son públicos e incluyen la caja y el centroide; no envíes ubicaciones sensibles.

El cálculo NDVI usa la escena más reciente con nubosidad limitada. En Francia, IGN ofrece metadatos espaciales de LiDAR HD y COPC LAZ públicos; el trabajo recorta los puntos dentro de la parcela y resume elevaciones, puntos de suelo y vegetación. En España, el catálogo CNIG identifica las teselas de la primera cobertura PNOA (2008–2015); el trabajo obtiene sus COPC LAZ de la [réplica pública Flai Open LiDAR Data](https://open-lidar-data.s3.eu-central-1.amazonaws.com/) y procesa los puntos localmente en Actions. La atribución del resultado identifica los datos IGN/CNIG y la licencia CC BY 4.0. Esta cobertura es histórica y no representa una actualización reciente; no se intenta eludir las restricciones de descarga del CNIG. Por límites del runner, ambos recortes se restringen a 50 ha, 200 ha de caja envolvente, 8 teselas y 5 millones de puntos. El índice de riesgo y los factores de combustible no se calculan ni se presentan como datos reales.
