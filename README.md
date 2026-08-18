# DORY PDF plug in

Plugin público para [Wan2GP](https://github.com/deepbeepmeep/Wan2GP) creado por **[@destinys7513](https://github.com/destinys7513)**.

Permite importar documentos PDF y utilizarlos como fuente para generación de imágenes y vídeos:

- PDF local o descargado desde una URL `http://` / `https://`.
- Extracción de texto seleccionable, con entrada editable de hasta 120.000 caracteres.
- OCR automático para páginas escaneadas mediante RapidOCR.
- Selector de idioma OCR.
- Renderizado de páginas a imágenes PNG.
- Prompts independientes y editables para cada página.
- Una tarea de generación independiente por página.
- Montaje secuencial de imágenes y vídeos en un MP4 final.

## Instalación fácil desde Wan2GP

1. Abre Wan2GP y entra en **Plugin Manager**.
2. Selecciona **Install plugin from URL**.
3. Pega esta URL:

   `https://github.com/destinys7513/dory-pdf-plugin`

4. Activa **DORY PDF plug in** y reinicia Wan2GP.
5. Si tu instalación no instala dependencias automáticamente, ejecuta desde la carpeta de Wan2GP:

   ```bash
   python -m pip install -r plugins/dory-pdf-plugin/requirements.txt
   ```

   En instalaciones que clonan este repositorio dentro de `plugins/`, el plugin puede conservar el nombre de carpeta descargado por el gestor. Si lo instalas manualmente, coloca el contenido en `plugins/wan2gp-pdf-import/` y activa ese ID en la configuración.

## Uso

1. Abre la pestaña **PDF Import**.
2. Sube un PDF o pega su URL.
3. Selecciona las páginas, activa OCR/renderizado y pulsa **Procesar PDF**.
4. Edita el prompt general o los prompts individuales por página.
5. Pulsa **Generar una tarea por página**.
6. Cuando existan resultados, configura la duración de imágenes y FPS.
7. Pulsa **Unir resultados en vídeo secuencial** para crear el MP4 final.

Las imágenes usan la duración configurada. Los vídeos conservan su duración y se normalizan a la resolución/FPS de la secuencia. El montaje final no copia las pistas de audio de los resultados.

## Dependencias

- PyMuPDF
- RapidOCR
- FFmpeg y ffprobe, proporcionados por Wan2GP o disponibles en el sistema

## Créditos

**DORY PDF plug in** fue creado por **destinys7513** para la comunidad de Wan2GP.

## Licencia

Publicado bajo la licencia MIT. Consulta [`LICENSE`](LICENSE).
