"""Directory exploration service for finding image directories."""
import logging
import os

from natsort import natsorted

from ..models import WorkDirectory
from ..utils.constants import OUTPUT_SUFFIX, POSTPROCESS_SUFFIX, SUPPORTED_IMG_TYPES
from ..utils.errors import DirectoryException
from .global_logger import logFunc

logger = logging.getLogger(__name__)

_FORMAT_PRIORITY: dict[str, int] = {
    ".psd": 5,
    ".psb": 5,
    ".png": 4,
    ".webp": 3,
    ".jpg": 2,
    ".jpeg": 2,
    ".jfif": 2,
}


class DirectoryExplorer:
    """Explores directories to find image files for processing."""

    def run(
        self,
        input: str,
        *,
        output: str | None = None,
        postprocess: str | None = None,
    ) -> list[WorkDirectory]:
        """Find all work directories containing images.
        
        Args:
            input: Input directory path
            output: Optional output directory path
            postprocess: Optional postprocess directory path
            
        Returns:
            List of WorkDirectory objects with image files
        """
        main_directory = self._get_main_directory(input, output, postprocess)
        return self._explore_directories(main_directory)

    @logFunc(inclass=True)
    def _get_main_directory(
        self,
        input_path: str,
        output_path: str | None,
        postprocess_path: str | None,
    ) -> WorkDirectory:
        """Create the main WorkDirectory from input paths."""
        if not input_path:
            raise DirectoryException("Missing Input Directory")
        
        abs_input = os.path.abspath(input_path)
        abs_output = output_path or (abs_input + OUTPUT_SUFFIX)
        abs_postprocess = postprocess_path or (abs_input + POSTPROCESS_SUFFIX)
        
        return WorkDirectory(abs_input, abs_output, abs_postprocess)

    @staticmethod
    def _deduplicate_by_stem(dir_root: str, img_files: list[str]) -> list[str]:
        """Deduplicate images sharing the same filename stem across formats.

        Keeps the file with the highest (mtime, format_priority) and logs a
        warning listing skipped duplicate-format files.
        """
        grouped: dict[str, list[str]] = {}
        for f in img_files:
            stem = os.path.splitext(f)[0].lower()
            grouped.setdefault(stem, []).append(f)

        selected: list[str] = []
        for candidates in grouped.values():
            if len(candidates) == 1:
                selected.append(candidates[0])
                continue

            def _rank(filename: str) -> tuple[float, int]:
                full_path = os.path.join(dir_root, filename)
                try:
                    mtime = os.path.getmtime(full_path)
                except OSError:
                    mtime = 0.0
                ext = os.path.splitext(filename)[1].lower()
                return (mtime, _FORMAT_PRIORITY.get(ext, 1))

            ranked = sorted(candidates, key=_rank, reverse=True)
            kept = ranked[0]
            skipped = ranked[1:]
            logger.warning(
                "Duplicate page format detected in '%s': keeping '%s', skipping %s",
                dir_root,
                kept,
                ", ".join(repr(s) for s in skipped),
            )
            selected.append(kept)

        return natsorted(selected)

    @logFunc(inclass=True)
    def _explore_directories(self, main_dir: WorkDirectory) -> list[WorkDirectory]:
        """Recursively find all directories containing supported images."""
        work_directories: list[WorkDirectory] = []
        output_suffix_lower = OUTPUT_SUFFIX.lower()
        postprocess_suffix_lower = POSTPROCESS_SUFFIX.lower()
        
        for dir_root, dir_names, files in os.walk(main_dir.input_path, topdown=True):
            dir_names[:] = [
                d for d in dir_names
                if not d.lower().endswith((output_suffix_lower, postprocess_suffix_lower))
            ]
            img_files = [
                f for f in files
                if f.lower().endswith(SUPPORTED_IMG_TYPES)
            ]
            
            if not img_files:
                continue
                
            img_files = self._deduplicate_by_stem(dir_root, img_files)
            rel_root = os.path.relpath(dir_root, main_dir.input_path)
            
            directory = WorkDirectory(
                input=dir_root,
                output=os.path.join(main_dir.output_path, rel_root),
                postprocess=os.path.join(main_dir.postprocess_path, rel_root),
            )
            directory.input_files = img_files
            work_directories.append(directory)
        
        if not work_directories:
            raise DirectoryException("No valid work directories were found!")
        
        return work_directories
