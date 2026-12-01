import os
import time
import logging
import urllib.request
import urllib.error
import concurrent.futures

logger = logging.getLogger(__name__)


class BaseScraper:
    def __init__(self):
        self.headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'}

    def get_chapter_groups(self, series_url):
        # By default, returns a single "Padrão" (Default) group with all chapters
        return {"Padrão": self.get_chapters(series_url)}

    def get_chapters(self, series_url):
        raise NotImplementedError()

    def get_chapter_images(self, chapter_url):
        raise NotImplementedError()

    def download_image(self, url, output_path):
        req = urllib.request.Request(url, headers=self.headers)
        with urllib.request.urlopen(req, timeout=30) as response:
            with open(output_path, 'wb') as f:
                f.write(response.read())

    @staticmethod
    def _is_valid_image_bytes(data: bytes) -> bool:
        if not data or len(data) < 32:
            return False
        head = data.lstrip()[:20].lower()
        if head.startswith((b'<!doctype', b'<html', b'<?xml')):
            return False
        # Verifica truncamento em JPEG/PNG (comum em conexões chunked interrompidas)
        if data.startswith(b'\xff\xd8\xff'):
            if b'\xff\xd9' not in data[-64:]:
                return False
        elif data.startswith(b'\x89PNG\r\n\x1a\n'):
            if b'IEND' not in data[-32:]:
                return False
        return True

    def download_chapter(self, chapter_url, output_dir, chapter_name, max_workers=5):
        target_dir = os.path.join(output_dir, chapter_name)
        os.makedirs(target_dir, exist_ok=True)
        
        images = self.get_chapter_images(chapter_url)
        if not images:
            return 0
            
        def _download(args, max_retries=4):
            idx, url = args
            data = None
            last_err = None

            for attempt in range(max_retries):
                req = urllib.request.Request(url, headers=self.headers)
                try:
                    with urllib.request.urlopen(req, timeout=30) as response:
                        chunk = response.read()
                    if self._is_valid_image_bytes(chunk):
                        data = chunk
                        break
                    last_err = ValueError(f"Resposta inválida ou imagem truncada ({len(chunk)} bytes)")
                except urllib.error.HTTPError as e:
                    last_err = e
                    if e.code in (404, 410):
                        break
                except Exception as e:
                    last_err = e

                if attempt < max_retries - 1:
                    time.sleep(min(1.0 * (2 ** attempt), 6.0))

            if not data:
                logger.error(f"Erro ao baixar imagem #{idx + 1} ({url}): {last_err}")
                return None
                
            # Verifica magic bytes para obter a extensão real
            ext = 'jpg'
            if data.startswith(b'\x89PNG\r\n\x1a\n'):
                ext = 'png'
            elif data.startswith(b'\xff\xd8\xff'):
                ext = 'jpg'
            elif data.startswith(b'RIFF') and data[8:12] == b'WEBP':
                ext = 'webp'
            elif data[4:8] == b'ftyp' and b'avif' in data[8:12]:
                ext = 'avif'
            elif data.startswith(b'GIF87a') or data.startswith(b'GIF89a'):
                ext = 'gif'
                
            # Converter AVIF/WEBP para PNG para melhor compatibilidade no Windows
            if ext in ('avif', 'webp'):
                try:
                    from PIL import Image
                    import io
                    img = Image.open(io.BytesIO(data))
                    if img.mode not in ('RGB', 'RGBA'):
                        img = img.convert('RGBA')
                    buf = io.BytesIO()
                    img.save(buf, format='PNG')
                    data = buf.getvalue()
                    ext = 'png'
                except Exception as e:
                    logger.error(f"Erro ao converter {ext} para PNG: {e}")
                
            filename = f"{idx+1:03d}.{ext}"
            filepath = os.path.join(target_dir, filename)
            
            # Se já existir, ignora
            if not (os.path.exists(filepath) and os.path.getsize(filepath) == len(data)):
                with open(filepath, 'wb') as f:
                    f.write(data)
                    
            return filepath
            
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            results = list(executor.map(_download, enumerate(images)))

        # Segunda tentativa sequencial para eventuais falhas por concorrência/rate-limit
        failed = [(idx, images[idx]) for idx, res in enumerate(results) if res is None]
        if failed:
            logger.warning(
                f"[{chapter_name}] {len(failed)}/{len(images)} imagens falharam na primeira passagem. Retentando sequencialmente..."
            )
            for idx, url in failed:
                time.sleep(0.5)
                results[idx] = _download((idx, url), max_retries=3)

        saved_count = sum(1 for r in results if r is not None)
        still_failed = [idx + 1 for idx, r in enumerate(results) if r is None]
        if still_failed:
            logger.error(
                f"[{chapter_name}] {len(still_failed)}/{len(images)} imagens não puderam ser baixadas: {still_failed}"
            )

        return saved_count
