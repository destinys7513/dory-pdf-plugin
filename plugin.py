import copy
import hashlib
import os
import re
import time
from pathlib import Path
from urllib.parse import urlparse

import ffmpeg
import requests
from PIL import Image

import gradio as gr

from shared.utils.plugins import WAN2GPPlugin
from shared.utils.video_decode import resolve_media_binary


PLUGIN_ID = "Wan2GPPDFImport"
OUTPUT_DIR = Path("outputs") / "pdf_import"
MAX_RENDER_PAGES = 60
# Allows long PDFs to remain editable without truncating their extracted text.
MAX_PROMPT_CHARS = 120000
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}


def _safe_stem(path: str) -> str:
    stem = Path(path).stem or "document"
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", stem).strip("_") or "document"


def _parse_page_selection(selection: str, page_count: int) -> list[int]:
    """Parse 1-based page numbers and ranges such as '1-3, 5' into zero-based indexes."""
    selection = str(selection or "").strip()
    if not selection:
        return list(range(page_count))

    pages = []
    for token in re.split(r"[,;\s]+", selection):
        if not token:
            continue
        if re.fullmatch(r"\d+", token):
            start = end = int(token)
        else:
            match = re.fullmatch(r"(\d+)\s*-\s*(\d+)", token)
            if not match:
                raise ValueError(f"Formato de páginas no válido: '{token}'. Usa, por ejemplo, 1-3,5.")
            start, end = (int(match.group(1)), int(match.group(2)))
            if end < start:
                raise ValueError(f"Rango de páginas no válido: '{token}'.")
        if start < 1 or end > page_count:
            raise ValueError(f"La página debe estar entre 1 y {page_count}: '{token}'.")
        pages.extend(range(start - 1, end))

    unique_pages = list(dict.fromkeys(pages))
    if not unique_pages:
        raise ValueError("No se seleccionó ninguna página.")
    return unique_pages


def _load_pdf_module():
    try:
        import pymupdf as fitz  # PyMuPDF >= 1.26
    except ImportError:
        try:
            import fitz  # Compatibility with older PyMuPDF releases
        except ImportError as exc:
            raise RuntimeError(
                "Falta PyMuPDF. Instala las dependencias del plugin desde su requirements.txt."
            ) from exc
    return fitz


class PDFImportPlugin(WAN2GPPlugin):
    def __init__(self):
        super().__init__()
        self.name = "DORY PDF plug in"
        self.version = "0.4.1"
        self.description = "Import PDFs, generate one task per page, and assemble ordered results into a video sequence."
        self.type = ["app"]
        self._ocr_engines = {}

    def setup_ui(self):
        self.request_component("state")
        self.request_component("refresh_form_trigger")
        self.request_component("main_tabs")
        self.request_global("get_current_model_settings")
        self.request_global("get_state_model_type")
        self.request_global("get_model_def")
        self.add_tab(
            tab_id=PLUGIN_ID,
            label="PDF Import",
            component_constructor=self.create_ui,
        )

    def _load_ocr_engine(self, language):
        language = str(language or "es").strip().lower()
        language = {"latin": "es"}.get(language, language)
        if language in self._ocr_engines:
            return self._ocr_engines[language]
        try:
            from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR
        except ImportError as exc:
            raise RuntimeError(
                "Falta RapidOCR. Instala las dependencias del plugin desde requirements.txt."
            ) from exc
        language_value = getattr(LangRec, language.upper(), language)
        params = {"Rec.lang_type": language_value}
        if language == "cyrillic":
            params.update({
                "Rec.ocr_version": OCRVersion.PPOCRV5,
                "Rec.model_type": ModelType.MOBILE,
            })
        self._ocr_engines[language] = RapidOCR(params=params)
        return self._ocr_engines[language]

    def _ocr_image_file(self, image_path, language):
        result = self._load_ocr_engine(language)(str(image_path))
        texts = getattr(result, "txts", None) or ()
        return "\n".join(str(text).strip() for text in texts if str(text).strip())

    @staticmethod
    def _download_pdf(pdf_url):
        pdf_url = str(pdf_url or "").strip()
        parsed = urlparse(pdf_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise gr.Error("La URL debe comenzar por http:// o https://.")

        download_dir = OUTPUT_DIR / "downloads"
        download_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(pdf_url.encode("utf-8")).hexdigest()[:12]
        filename = _safe_stem(Path(parsed.path).name or "document")
        target = download_dir / f"{filename}_{digest}.pdf"
        if target.is_file() and target.stat().st_size > 0:
            return str(target)

        try:
            response = requests.get(pdf_url, timeout=60, stream=True)
            response.raise_for_status()
            content_length = int(response.headers.get("content-length") or 0)
            if content_length > 100 * 1024 * 1024:
                raise gr.Error("El PDF supera el límite de 100 MB.")
            total = 0
            with target.open("wb") as writer:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > 100 * 1024 * 1024:
                        writer.close()
                        target.unlink(missing_ok=True)
                        raise gr.Error("El PDF supera el límite de 100 MB.")
                    writer.write(chunk)
        except gr.Error:
            raise
        except Exception as exc:
            target.unlink(missing_ok=True)
            raise gr.Error(f"No se pudo descargar el PDF: {exc}") from exc

        try:
            with target.open("rb") as reader:
                if reader.read(5) != b"%PDF-":
                    target.unlink(missing_ok=True)
                    raise gr.Error("La URL no devuelve un archivo PDF válido.")
        except gr.Error:
            raise
        except Exception as exc:
            target.unlink(missing_ok=True)
            raise gr.Error(f"No se pudo validar el PDF descargado: {exc}") from exc
        return str(target)

    def _extract_pdf(self, pdf_path, pdf_url, page_selection, dpi, extract_text, render_pages, ocr_scanned, ocr_language):
        if not pdf_path and not pdf_url:
            raise gr.Error("Selecciona un PDF local o introduce una URL.")
        if not extract_text and not render_pages and not ocr_scanned:
            raise gr.Error("Activa extracción de texto, OCR, renderizado de páginas o varios.")

        fitz = _load_pdf_module()
        pdf_path = str(pdf_path or "").strip() or self._download_pdf(pdf_url)
        try:
            document = fitz.open(pdf_path)
        except Exception as exc:
            raise gr.Error(f"No se pudo abrir el PDF: {exc}") from exc

        try:
            page_indexes = _parse_page_selection(page_selection, document.page_count)
            selected_indexes = page_indexes
            if render_pages and len(selected_indexes) > MAX_RENDER_PAGES:
                selected_indexes = selected_indexes[:MAX_RENDER_PAGES]

            rendered_paths = []
            page_prompt_rows = []
            ocr_page_count = 0
            needs_page_images = render_pages or ocr_scanned
            page_image_paths = {}
            if needs_page_images:
                OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
                scale = max(0.5, min(float(dpi or 144) / 72.0, 4.0))
                matrix = fitz.Matrix(scale, scale)
                stem = _safe_stem(pdf_path)
                for page_index in selected_indexes:
                    output_path = OUTPUT_DIR / f"{stem}_page_{page_index + 1:04d}.png"
                    pixmap = document.load_page(page_index).get_pixmap(matrix=matrix, alpha=False)
                    pixmap.save(str(output_path))
                    page_image_paths[page_index] = output_path
                    if render_pages:
                        rendered_paths.append(str(output_path))

            text_parts = []
            if extract_text:
                for page_index in page_indexes:
                    page = document.load_page(page_index)
                    page_text = page.get_text("text").strip()
                    if not page_text and ocr_scanned and page_index in page_image_paths:
                        try:
                            page_text = self._ocr_image_file(page_image_paths[page_index], ocr_language).strip()
                            if page_text:
                                ocr_page_count += 1
                        except Exception as exc:
                            raise gr.Error(
                                f"OCR falló en la página {page_index + 1}: {exc}"
                            ) from exc
                    if page_text:
                        source = "OCR" if not page.get_text("text").strip() else "PDF"
                        text_parts.append(f"[Página {page_index + 1} · {source}]\n{page_text}")
                    if page_index in selected_indexes:
                        page_prompt = page_text or f"Crea una imagen o vídeo inspirado en la página {page_index + 1} del documento."
                        page_prompt_rows.append([page_index + 1, page_prompt[:12000]])

            if not page_prompt_rows:
                page_prompt_rows = [
                    [page_index + 1, f"Crea una imagen o vídeo inspirado en la página {page_index + 1} del documento."]
                    for page_index in selected_indexes
                ]
            extracted_text = "\n\n".join(text_parts)
            if len(extracted_text) > MAX_PROMPT_CHARS:
                extracted_text = extracted_text[:MAX_PROMPT_CHARS].rstrip() + "\n\n[Texto recortado]"
        finally:
            document.close()

        if not extracted_text and extract_text:
            extracted_text = "[No se encontró texto en las páginas seleccionadas. Revisa la calidad del escaneo o usa las páginas como imágenes. ]"

        rendered_note = ""
        if render_pages and len(page_indexes) > len(selected_indexes):
            rendered_note = f" Se renderizaron solo las primeras {MAX_RENDER_PAGES} páginas seleccionadas."
        ocr_note = f" OCR aplicado en {ocr_page_count} página(s)." if ocr_page_count else ""
        status = (
            f"Procesado: {len(page_indexes)} página(s), "
            f"{len(rendered_paths)} imagen(es) renderizada(s).{ocr_note}{rendered_note}"
        )
        return extracted_text, extracted_text, rendered_paths, rendered_paths, page_prompt_rows, status

    def _import_prompt(self, prompt_text, state):
        prompt_text = str(prompt_text or "").strip()
        if not prompt_text or prompt_text.startswith("["):
            raise gr.Error("No hay texto útil para importar como prompt.")
        settings = self.get_current_model_settings(state)
        if not isinstance(settings, dict):
            raise gr.Error("No se pudo acceder a la configuración actual de Wan2GP.")
        settings["prompt"] = prompt_text
        return time.time(), "Texto importado al prompt del generador."

    def _import_images(self, image_paths, state):
        if not image_paths:
            raise gr.Error("Primero renderiza al menos una página del PDF.")
        settings = self.get_current_model_settings(state)
        if not isinstance(settings, dict):
            raise gr.Error("No se pudo acceder a la configuración actual de Wan2GP.")

        model_type = self.get_state_model_type(state)
        model_def = self.get_model_def(model_type) or {}
        if model_def.get("image_ref_choices"):
            settings["image_refs"] = list(image_paths)
            current_prompt_type = str(settings.get("video_prompt_type") or "")
            if "I" not in current_prompt_type:
                settings["video_prompt_type"] = current_prompt_type + "I"
            return time.time(), f"{len(image_paths)} página(s) importada(s) como imágenes de referencia."

        if "S" in str(model_def.get("image_prompt_types_allowed") or ""):
            settings["image_start"] = list(image_paths)
            current_prompt_type = str(settings.get("image_prompt_type") or "")
            if "S" not in current_prompt_type:
                settings["image_prompt_type"] = current_prompt_type + "S"
            return time.time(), f"{len(image_paths)} página(s) importada(s) como imágenes iniciales."

        raise gr.Error(
            "El modelo actual no declara imágenes de referencia ni imágenes iniciales."
        )

    def _build_page_task_settings(self, prompt_text, image_path, state):
        model_type = self.get_state_model_type(state)
        model_def = self.get_model_def(model_type) or {}
        settings = copy.deepcopy(self.get_current_model_settings(state))
        settings["prompt"] = str(prompt_text or "").strip()
        settings["repeat_generation"] = 1
        settings["batch_size"] = 1
        settings.pop("image_refs", None)
        settings.pop("image_start", None)

        if model_def.get("image_ref_choices"):
            settings["image_refs"] = [str(image_path)]
            prompt_type = str(settings.get("video_prompt_type") or "")
            settings["video_prompt_type"] = prompt_type if "I" in prompt_type else prompt_type + "I"
            return settings

        if "S" in str(model_def.get("image_prompt_types_allowed") or ""):
            settings["image_start"] = [str(image_path)]
            prompt_type = str(settings.get("image_prompt_type") or "")
            settings["image_prompt_type"] = prompt_type if "S" in prompt_type else prompt_type + "S"
            return settings

        raise gr.Error(
            "El modelo actual no admite imágenes de referencia ni imágenes iniciales para generar por página."
        )

    def _generate_pages(self, prompt_text, image_paths, page_prompt_rows, state, api_session, progress=gr.Progress(track_tqdm=False)):
        prompt_text = str(prompt_text or "").strip()
        image_paths = list(image_paths or [])
        page_prompt_rows = list(page_prompt_rows or [])
        if not prompt_text or prompt_text.startswith("["):
            raise gr.Error("Escribe un prompt válido antes de generar.")
        if not image_paths:
            raise gr.Error("Procesa el PDF y renderiza páginas antes de generar.")

        tasks = []
        for index, image_path in enumerate(image_paths[:MAX_RENDER_PAGES]):
            page_prompt = prompt_text
            if index < len(page_prompt_rows):
                row = page_prompt_rows[index]
                if isinstance(row, (list, tuple)) and len(row) > 1 and str(row[1] or "").strip():
                    page_prompt = str(row[1]).strip()
            tasks.append(self._build_page_task_settings(page_prompt, image_path, state))

        class GenerationCallbacks:
            def on_status(self, status):
                progress(desc=str(status or "Generando..."))

            def on_progress(self, update):
                ratio = max(0.0, min(1.0, float(getattr(update, "progress", 0)) / 100.0))
                progress(ratio, desc=str(getattr(update, "status", "Generando...")))

        try:
            job = api_session.submit_manifest(tasks, callbacks=GenerationCallbacks())
            self._active_generation_job = job
            result = job.result()
        finally:
            self._active_generation_job = None

        if result.success:
            return result.generated_files, result.generated_files, f"Generación terminada: {len(result.generated_files)} resultado(s), uno por página."
        errors = list(result.errors or [])
        message = str(errors[0]) if errors else "Wan2GP no devolvió resultados."
        raise gr.Error(message)

    @staticmethod
    def _normalize_media_paths(media_paths):
        normalized = []
        for item in media_paths or []:
            if isinstance(item, (list, tuple)):
                item = item[0] if item else ""
            elif isinstance(item, dict):
                item = item.get("path") or item.get("name") or ""
            path = str(item or "").strip()
            if path:
                normalized.append(path)
        return normalized

    @staticmethod
    def _probe_media_size(path):
        if Path(path).suffix.lower() in IMAGE_EXTENSIONS:
            with Image.open(path) as image:
                return int(image.width), int(image.height)
        probe = ffmpeg.probe(path, cmd=resolve_media_binary("ffprobe"))
        video_stream = next(
            (stream for stream in probe.get("streams", []) if stream.get("codec_type") == "video"),
            None,
        )
        if video_stream is None:
            raise ValueError(f"No se encontró una pista de vídeo en {Path(path).name}.")
        return int(video_stream.get("width") or 0), int(video_stream.get("height") or 0)

    def _assemble_sequence(self, media_paths, image_duration, fps):
        media_paths = self._normalize_media_paths(media_paths)
        if not media_paths:
            raise gr.Error("Primero genera los resultados por página.")
        image_duration = max(0.5, min(float(image_duration or 3.0), 30.0))
        fps = max(8, min(int(fps or 24), 60))
        for path in media_paths:
            if not os.path.isfile(path):
                raise gr.Error(f"No se encontró el resultado: {path}")

        try:
            target_width, target_height = self._probe_media_size(media_paths[0])
            if target_width <= 0 or target_height <= 0:
                raise ValueError("No se pudieron leer las dimensiones del primer resultado.")
            target_width -= target_width % 2
            target_height -= target_height % 2
            if target_width < 2 or target_height < 2:
                raise ValueError("Las dimensiones del vídeo deben ser mayores que 2 píxeles.")

            video_streams = []
            ffmpeg_binary = resolve_media_binary("ffmpeg")

            for path in media_paths:
                if Path(path).suffix.lower() in IMAGE_EXTENSIONS:
                    input_stream = ffmpeg.input(
                        path,
                        loop=1,
                        framerate=fps,
                        t=image_duration,
                    )
                else:
                    input_stream = ffmpeg.input(path)
                video = input_stream.video.filter("fps", fps=fps)
                video = video.filter(
                    "scale",
                    target_width,
                    target_height,
                    force_original_aspect_ratio="decrease",
                )
                video = video.filter(
                    "pad",
                    target_width,
                    target_height,
                    "(ow-iw)/2",
                    "(oh-ih)/2",
                    color="black",
                )
                video_streams.append(video.filter("setsar", 1).filter("setpts", "PTS-STARTPTS"))

            joined = ffmpeg.concat(*video_streams, v=1, a=0).node[0]
            output_path = OUTPUT_DIR / f"pdf_sequence_{int(time.time())}_{len(media_paths)}pages.mp4"
            output = ffmpeg.output(
                joined,
                str(output_path),
                vcodec="libx264",
                pix_fmt="yuv420p",
                r=fps,
                movflags="+faststart",
            ).overwrite_output()
            run_kwargs = {"cmd": ffmpeg_binary} if ffmpeg_binary else {}
            output.run(capture_stdout=True, capture_stderr=True, **run_kwargs)
        except gr.Error:
            raise
        except ffmpeg.Error as exc:
            stderr = getattr(exc, "stderr", b"")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="ignore")
            raise gr.Error(f"No se pudo unir la secuencia: {str(stderr or exc).strip()}") from exc
        except Exception as exc:
            raise gr.Error(f"No se pudo unir la secuencia: {exc}") from exc

        if not output_path.is_file() or output_path.stat().st_size == 0:
            raise gr.Error("FFmpeg no creó el vídeo secuencial.")
        return str(output_path), f"Secuencia creada con {len(media_paths)} resultado(s). Las imágenes duran {image_duration:g} s."

    def _cancel_generation(self):
        job = getattr(self, "_active_generation_job", None)
        if job is not None and not job.done:
            job.cancel()
            return "Cancelación solicitada..."
        return "No hay una generación activa."

    def create_ui(self, api_session):
        gr.Markdown(
            "## Importar PDF\n"
            "Extrae texto, aplica OCR a páginas escaneadas, y convierte páginas del PDF en imágenes de referencia. "
            "También puedes descargar el PDF desde una URL y generar una tarea independiente por página."
        )
        with gr.Row():
            pdf_file = gr.File(
                label="Archivo PDF local",
                file_types=[".pdf"],
                type="filepath",
            )
            pdf_url = gr.Textbox(
                label="O URL del PDF",
                placeholder="https://ejemplo.com/documento.pdf",
            )
            page_selection = gr.Textbox(
                label="Páginas",
                value="1-5",
                placeholder="Vacío = todas; ejemplos: 1-3,5,8",
            )
            dpi = gr.Slider(
                minimum=72,
                maximum=288,
                value=144,
                step=12,
                label="Resolución de páginas (DPI)",
            )

        with gr.Row():
            extract_text = gr.Checkbox(label="Extraer texto", value=True)
            ocr_scanned = gr.Checkbox(label="OCR de páginas escaneadas", value=True)
            ocr_language = gr.Dropdown(
                label="Idioma OCR",
                choices=[
                    ("Español", "es"),
                    ("English", "en"),
                    ("Français", "fr"),
                    ("Deutsch", "german"),
                    ("Italiano", "it"),
                    ("中文", "ch"),
                    ("日本語", "japan"),
                    ("한국어", "korean"),
                    ("Русский", "cyrillic"),
                ],
                value="es",
            )
            render_pages = gr.Checkbox(label="Renderizar páginas a imágenes", value=True)
            extract_button = gr.Button("Procesar PDF", variant="primary")

        status = gr.Markdown("Selecciona un PDF y pulsa **Procesar PDF**.")
        extracted_text = gr.Textbox(
            label="Texto extraído",
            lines=20,
            max_length=MAX_PROMPT_CHARS,
            placeholder="El texto completo del PDF aparecerá aquí...",
        )
        prompt_text = gr.Textbox(
            label="Prompt que se importará (editable)",
            lines=12,
            max_length=MAX_PROMPT_CHARS,
            placeholder="Edita aquí el prompt antes de enviarlo al generador...",
        )
        rendered_pages = gr.Gallery(
            label="Páginas renderizadas",
            columns=4,
            height=420,
            object_fit="contain",
        )
        rendered_paths_state = gr.State([])
        page_prompts = gr.Dataframe(
            headers=["Página", "Prompt"],
            datatype=["number", "str"],
            type="array",
            label="Prompts por página (editables antes de generar)",
            interactive=True,
            wrap=True,
        )

        with gr.Row():
            import_prompt_button = gr.Button("Usar texto como prompt")
            import_images_button = gr.Button("Usar páginas como referencias / inicio")
            generate_pages_button = gr.Button("Generar una tarea por página", variant="primary")
            cancel_generation_button = gr.Button("Cancelar generación")
            open_generator_button = gr.Button("Abrir Media Generator")
        generation_files = gr.Files(
            label="Resultados generados por página",
            file_count="multiple",
            type="filepath",
        )
        generated_paths_state = gr.State([])
        with gr.Row():
            image_duration = gr.Slider(
                minimum=0.5,
                maximum=30,
                value=3,
                step=0.5,
                label="Duración de cada imagen (segundos)",
            )
            assembly_fps = gr.Slider(
                minimum=8,
                maximum=60,
                value=24,
                step=1,
                label="FPS del vídeo secuencial",
            )
            assemble_button = gr.Button("Unir resultados en vídeo secuencial", variant="primary")
        assembled_video = gr.Video(label="Vídeo secuencial", interactive=False)

        def generate_pages(prompt_value, image_values, page_prompt_values, state_value, progress=gr.Progress(track_tqdm=False)):
            return self._generate_pages(prompt_value, image_values, page_prompt_values, state_value, api_session, progress)

        extract_button.click(
            fn=self._extract_pdf,
            inputs=[pdf_file, pdf_url, page_selection, dpi, extract_text, render_pages, ocr_scanned, ocr_language],
            outputs=[extracted_text, prompt_text, rendered_pages, rendered_paths_state, page_prompts, status],
        )
        import_prompt_button.click(
            fn=self._import_prompt,
            inputs=[prompt_text, self.state],
            outputs=[self.refresh_form_trigger, status],
        )
        import_images_button.click(
            fn=self._import_images,
            inputs=[rendered_paths_state, self.state],
            outputs=[self.refresh_form_trigger, status],
        )
        generate_pages_button.click(
            fn=generate_pages,
            inputs=[prompt_text, rendered_paths_state, page_prompts, self.state],
            outputs=[generation_files, generated_paths_state, status],
        )
        assemble_button.click(
            fn=self._assemble_sequence,
            inputs=[generated_paths_state, image_duration, assembly_fps],
            outputs=[assembled_video, status],
        )
        cancel_generation_button.click(
            fn=self._cancel_generation,
            outputs=[status],
            queue=False,
        )
        open_generator_button.click(
            fn=self.goto_media_tab,
            inputs=[self.state],
            outputs=[self.main_tabs],
        )
