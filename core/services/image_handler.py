"""Image loading and saving with controlled parallelism."""
import ctypes
import gc
import io
import os
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from multiprocessing import cpu_count

from PIL import Image as pil
from PIL import UnidentifiedImageError
from psd_tools import PSDImage

from ..models import WorkDirectory
from .global_logger import logFunc
from ..utils.constants import PHOTOSHOP_FILE_TYPES


_MAX_PIL_IMAGE_DIMENSION = 30000
# Limit workers to prevent system overload
_MAX_LOAD_WORKERS_LIMIT = 16
_MAX_PSD_LOAD_WORKERS_LIMIT = 3
_PSD_ESTIMATED_RAM_BYTES = int(1.5 * 1024 * 1024 * 1024)  # ~1.5 GB per concurrent PSD composite
_PSD_MIN_FREE_RAM_RESERVE_BYTES = int(1.5 * 1024 * 1024 * 1024)  # Keep ~1.5 GB headroom for OS/app
_MAX_SAVE_WORKERS_LIMIT = 20
_DEFAULT_TIMEOUT_SECONDS = 5  # 5 seconds per operation


def _get_available_memory_bytes() -> int | None:
    """Return available physical memory in bytes on Windows, or None if unavailable."""
    if os.name != "nt":
        return None
    try:
        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = _MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return int(status.ullAvailPhys)
    except Exception:
        return None
    return None


def _read_int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    value = (os.getenv(name) or "").strip()
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError:
        return default
    return max(minimum, min(parsed, maximum))


def _read_bool_env(name: str, default: bool = False) -> bool:
    value = (os.getenv(name) or "").strip().lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "on"}


def _should_fallback_from_jpeg(img: pil.Image) -> bool:
    return max(img.size) > _MAX_PIL_IMAGE_DIMENSION


def _decode_image(img_path: str, psd_first_layer_only: bool) -> pil.Image:
    """Decode a single image file (standard or PSD/PSB) into an RGB/RGBA PIL Image."""
    ext = os.path.splitext(img_path)[1].lower()
    if ext not in PHOTOSHOP_FILE_TYPES:
        image = pil.open(img_path)
        image.load()
    else:
        psd = PSDImage.open(img_path)
        try:
            if psd_first_layer_only and len(psd) > 0:
                image = psd[0].topil()
                if image is None and hasattr(psd[0], "composite"):
                    image = psd[0].composite()
            else:
                image = psd.topil()
                if image is None:
                    image = psd.composite()
        finally:
            # Release PSD layer buffers immediately before any further allocation
            del psd

    if image is None:
        raise ValueError(f"Unable to decode image: {img_path}")

    if image.mode not in ("RGB", "RGBA"):
        converted = image.convert("RGB")
        try:
            image.close()
        except Exception:
            pass
        image = converted

    return image


def _load_image_worker(args: tuple) -> tuple[bool, str, bytes | None, str | None, bool]:
    """Worker function to load a single image and return (ok, path, bytes, err, is_oom).

    Must be a module-level function so it is picklable by ProcessPoolExecutor.
    """
    img_path, psd_first_layer_only = args

    try:
        image = _decode_image(img_path, psd_first_layer_only)
        buf = io.BytesIO()
        image.save(buf, format="PNG", compress_level=1)
        try:
            image.close()
        except Exception:
            pass
        return True, img_path, buf.getvalue(), None, False
    except MemoryError as exc:
        gc.collect()
        return False, img_path, None, repr(exc), True
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        return False, img_path, None, str(exc), False
    except Exception as exc:
        return False, img_path, None, repr(exc), False


class ImageHandler:
    """Handles image loading and saving with controlled parallelism."""

    def __init__(self, max_workers: int | None = None) -> None:
        # Load/decode workers are moderate; save workers can be higher for I/O throughput.
        cpu = cpu_count() or 2
        default_load_workers = min(cpu, _MAX_LOAD_WORKERS_LIMIT)
        self.max_workers = min(max_workers or default_load_workers, _MAX_LOAD_WORKERS_LIMIT)

        load_workers_env = (os.getenv("ReadStitch_LOAD_WORKERS") or "").strip()
        if load_workers_env:
            try:
                configured_load = int(load_workers_env)
            except ValueError:
                configured_load = self.max_workers
            self.max_workers = max(1, min(configured_load, _MAX_LOAD_WORKERS_LIMIT))

        save_workers_env = (os.getenv("ReadStitch_SAVE_WORKERS") or "").strip()
        if save_workers_env:
            try:
                configured = int(save_workers_env)
            except ValueError:
                configured = self.max_workers
            self.save_workers = max(1, min(configured, _MAX_SAVE_WORKERS_LIMIT))
        else:
            auto_save_workers = max(self.max_workers * 2, min(cpu * 2, _MAX_SAVE_WORKERS_LIMIT))
            self.save_workers = max(1, min(auto_save_workers, _MAX_SAVE_WORKERS_LIMIT))

        # Encoding knobs: lowering encode complexity often improves save time more than adding threads.
        fast_save = _read_bool_env("ReadStitch_FAST_SAVE", default=False)
        default_jpeg_subsampling = 2 if fast_save else 0
        default_webp_method = 0 if fast_save else 4

        self.jpeg_subsampling = _read_int_env(
            "ReadStitch_JPEG_SUBSAMPLING",
            default=default_jpeg_subsampling,
            minimum=0,
            maximum=2,
        )
        self.webp_method = _read_int_env(
            "ReadStitch_WEBP_METHOD",
            default=default_webp_method,
            minimum=0,
            maximum=6,
        )
        self.png_compress_level = _read_int_env(
            "ReadStitch_PNG_COMPRESS_LEVEL",
            default=0,
            minimum=0,
            maximum=9,
        )

    def _resolve_load_workers(self, img_paths: list[str]) -> int:
        """Choose a safe number of load workers, throttling PSD/PSB folders by RAM."""
        if not img_paths:
            return 1

        workers = max(1, min(self.max_workers, len(img_paths)))
        has_psd = any(
            os.path.splitext(p)[1].lower() in PHOTOSHOP_FILE_TYPES
            for p in img_paths
        )
        if not has_psd:
            return workers

        psd_limit = _read_int_env(
            "ReadStitch_PSD_LOAD_WORKERS",
            default=_MAX_PSD_LOAD_WORKERS_LIMIT,
            minimum=1,
            maximum=_MAX_LOAD_WORKERS_LIMIT,
        )
        workers = min(workers, psd_limit)

        avail_bytes = _get_available_memory_bytes()
        if avail_bytes is not None:
            usable = max(0, avail_bytes - _PSD_MIN_FREE_RAM_RESERVE_BYTES)
            ram_workers = max(1, usable // _PSD_ESTIMATED_RAM_BYTES)
            workers = min(workers, ram_workers)

        return max(1, workers)

    @staticmethod
    def _decode_sequential_into(
        indices: list[int],
        img_paths: list[str],
        images: list[pil.Image | None],
        errors: list[str],
        psd_first_layer_only: bool,
    ) -> None:
        """Decode the given indices one by one in-process to minimize peak RAM."""
        for idx in indices:
            path = img_paths[idx]
            is_psd = os.path.splitext(path)[1].lower() in PHOTOSHOP_FILE_TYPES
            try:
                images[idx] = _decode_image(path, psd_first_layer_only)
            except (UnidentifiedImageError, OSError, ValueError) as exc:
                errors.append(f"{path}: {exc}")
            except Exception as exc:
                errors.append(f"{path}: {exc!r}")
            finally:
                if is_psd:
                    gc.collect()

    @logFunc(inclass=True)
    def load(
        self,
        workdirectory: WorkDirectory,
        psd_first_layer_only: bool = False,
    ) -> list[pil.Image]:
        """Load all images in *workdirectory* with memory-aware parallelism.

        Uses ProcessPoolExecutor for multi-worker decoding (PSD compositing is
        CPU-bound and holds the GIL), throttles concurrency for PSD/PSB folders
        based on available RAM, and falls back to sequential in-process loading
        for any file that hits MemoryError or worker crash.
        Raises RuntimeError if any file is invalid/corrupted.
        """
        img_paths = [
            os.path.join(workdirectory.input_path, f)
            for f in workdirectory.input_files
        ]

        images: list[pil.Image | None] = [None] * len(img_paths)
        errors: list[str] = []

        effective_workers = self._resolve_load_workers(img_paths)

        if effective_workers <= 1:
            self._decode_sequential_into(
                list(range(len(img_paths))),
                img_paths,
                images,
                errors,
                psd_first_layer_only,
            )
        else:
            worker_args = [(path, psd_first_layer_only) for path in img_paths]
            path_to_idx = {path: i for i, path in enumerate(img_paths)}
            oom_retry_indices: set[int] = set()
            failed_non_oom_indices: set[int] = set()
            pool_broken = False

            try:
                with ProcessPoolExecutor(max_workers=effective_workers) as executor:
                    futures = {
                        executor.submit(_load_image_worker, arg): idx
                        for idx, arg in enumerate(worker_args)
                    }
                    for fut in as_completed(futures):
                        idx = futures[fut]
                        try:
                            ok, path, img_bytes, err, is_oom = fut.result()
                            if ok and img_bytes is not None:
                                target_idx = path_to_idx[path]
                                images[target_idx] = pil.open(io.BytesIO(img_bytes))
                                images[target_idx].load()
                            elif is_oom:
                                oom_retry_indices.add(path_to_idx[path])
                            else:
                                failed_non_oom_indices.add(path_to_idx[path])
                                errors.append(f"{path}: {err}")
                        except BrokenProcessPool:
                            pool_broken = True
                            break
                        except Exception as exc:
                            oom_retry_indices.add(idx)
            except BrokenProcessPool:
                pool_broken = True

            if pool_broken:
                for i in range(len(img_paths)):
                    if images[i] is None and i not in failed_non_oom_indices:
                        oom_retry_indices.add(i)

            if oom_retry_indices:
                # Worker processes have exited; reclaim memory before retrying 1 by 1
                gc.collect()
                self._decode_sequential_into(
                    sorted(oom_retry_indices),
                    img_paths,
                    images,
                    errors,
                    psd_first_layer_only,
                )

        if errors:
            # Close any successfully loaded images before raising
            for img in images:
                if img is not None:
                    try:
                        img.close()
                    except Exception:
                        pass
            raise RuntimeError(
                "Invalid/corrupted image detected. Folder processing aborted.\n"
                + "\n".join(errors[:10])
            )

        valid = [img for img in images if img is not None]
        if not valid:
            raise RuntimeError("No valid images could be decoded in this folder.")

        return valid

    @logFunc(inclass=True)
    def save(
        self,
        workdirectory: WorkDirectory,
        img_obj: pil.Image,
        img_iteration: int = 1,
        img_format: str = ".png",
        quality: int = 100,
    ) -> str:
        os.makedirs(workdirectory.output_path, exist_ok=True)
        effective_format = img_format
        if img_format.lower() in (".jpg", ".jpeg") and _should_fallback_from_jpeg(img_obj):
            effective_format = ".png"

        file_name = f"{img_iteration:02}{effective_format}"
        full_path = os.path.join(workdirectory.output_path, file_name)

        if effective_format in PHOTOSHOP_FILE_TYPES:
            PSDImage.frompil(img_obj).save(full_path)
        else:
            if effective_format.lower() in (".jpg", ".jpeg"):
                img_obj.save(full_path, quality=quality, subsampling=self.jpeg_subsampling, optimize=False)
            elif effective_format.lower() == ".webp":
                img_obj.save(full_path, quality=quality, method=self.webp_method)
            elif effective_format.lower() == ".png":
                img_obj.save(full_path, compress_level=self.png_compress_level)
            else:
                img_obj.save(full_path)
            img_obj.close()

        workdirectory.output_files.append(file_name)
        return file_name

    def save_all(
        self,
        workdirectory: WorkDirectory,
        img_objs: list[pil.Image],
        img_format: str = ".png",
        quality: int = 100,
    ) -> WorkDirectory:
        """Save all images using threads (I/O-bound, no serialization overhead)."""
        os.makedirs(workdirectory.output_path, exist_ok=True)

        def _effective_format_for(img: pil.Image) -> str:
            if img_format.lower() in (".jpg", ".jpeg") and _should_fallback_from_jpeg(img):
                return ".png"
            return img_format

        file_names: list[str] = [
            f"{i + 1:02}{_effective_format_for(img)}" for i, img in enumerate(img_objs)
        ]
        full_paths = [os.path.join(workdirectory.output_path, fn) for fn in file_names]

        def _save_one(img: pil.Image, path: str) -> None:
            ext = os.path.splitext(path)[1].lower()
            if ext in PHOTOSHOP_FILE_TYPES:
                PSDImage.frompil(img).save(path)
            else:
                if ext in (".jpg", ".jpeg"):
                    img.save(path, quality=quality, subsampling=self.jpeg_subsampling, optimize=False)
                elif ext == ".webp":
                    img.save(path, quality=quality, method=self.webp_method)
                elif ext == ".png":
                    img.save(path, compress_level=self.png_compress_level)
                else:
                    img.save(path)
            img.close()

        save_pool_workers = max(1, min(self.save_workers, len(img_objs)))

        with ThreadPoolExecutor(max_workers=save_pool_workers) as executor:
            futures = [
                executor.submit(_save_one, img, path)
                for img, path in zip(img_objs, full_paths)
            ]
            for fut in as_completed(futures):
                fut.result()

        workdirectory.output_files.extend(file_names)
        return workdirectory
