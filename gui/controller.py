import os
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import webbrowser
import zipfile
try:
    import winreg
except ImportError:
    winreg = None
from typing import Any, Callable

from PySide6.QtCore import QEvent, QObject, Qt, QThread, Signal, QTimer
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox, QProgressDialog, QSizePolicy, QSpacerItem

from core.services import SettingsHandler
from core.utils.constants import OUTPUT_SUFFIX
from gui.build_version import APP_BUILD_VERSION
from gui.process import GuiStitchProcess

if getattr(sys, 'frozen', False):
    _SCRIPT_DIR = os.path.join(sys._MEIPASS, "gui")
    _PROJECT_ROOT = sys._MEIPASS
else:
    _SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
    _PROJECT_ROOT = os.path.dirname(_SCRIPT_DIR)


def _load_app_version() -> str:
    env_version = os.getenv("ReadStitch_VERSION", os.getenv("ReadStitch_VERSION", "")).strip()
    if env_version:
        return env_version

    if APP_BUILD_VERSION and APP_BUILD_VERSION != "0.0.0":
        return APP_BUILD_VERSION

    try:
        commit_title = subprocess.check_output(
            ["git", "log", "-1", "--pretty=%s"],
            cwd=_PROJECT_ROOT,
            text=True,
            timeout=3,
        ).strip()
        match = re.search(r"\bv?(\d+\.\d+\.\d+)\b", commit_title)
        if match:
            return match.group(1)
    except Exception:
        pass

    return APP_BUILD_VERSION or "0.0.0"

WAIFU_ZIP_URL = (
    "https://github.com/ReadStitch/ReadStitch/releases/download/waifu2x/Waifu2X.zip"
)
WAIFU_INSTALL_DIR = "C:/Manhwa/Waifu2X"
WAIFU_EXE_PATH = os.path.join(WAIFU_INSTALL_DIR, "waifu2x-ncnn-vulkan.exe")
WAIFU_EXE_CPU_PATH = os.path.join(WAIFU_INSTALL_DIR, "waifu2x-ncnn-cpu.exe")
WAIFU_ARGS_JPG = "-i [stitched] -o [processed] -n 3 -s 1 -f jpg"
WAIFU_ARGS_WEBP = "-i [stitched] -o [processed] -n 3 -s 1 -f webp"
_WAIFU_CPU_SCRIPT = os.path.join(_PROJECT_ROOT, "scripts", "waifu2x_cpu.py")


def get_waifu_command(*, prefer_cpu: bool = False) -> tuple[str, str]:
    """Return (app, default_args) optimal for current system."""
    from core.utils.vulkan_check import is_vulkan_supported

    vulkan_supported, _ = is_vulkan_supported()
    has_vulkan = os.path.isfile(WAIFU_EXE_PATH)
    has_cpu = os.path.isfile(WAIFU_EXE_CPU_PATH)

    if not prefer_cpu and vulkan_supported and has_vulkan:
        return WAIFU_EXE_PATH, WAIFU_ARGS_JPG

    if has_cpu:
        return WAIFU_EXE_CPU_PATH, WAIFU_ARGS_JPG

    # Fallback to internal Python ONNX CPU engine
    return "internal:waifu2x_cpu", WAIFU_ARGS_JPG


def get_waifu_executable(*, prefer_cpu: bool = False) -> str:
    """Return the most suitable Waifu2X executable path based on hardware support and availability."""
    app, _ = get_waifu_command(prefer_cpu=prefer_cpu)
    return app
APP_NAME = "ReadStitch"
APP_VERSION = _load_app_version()
GITHUB_REPO = "ReadStitch/ReadStitch"
GITHUB_RELEASES_URL = f"https://github.com/{GITHUB_REPO}/releases/latest"
GITHUB_API_LATEST_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
AUTO_CHECK_UPDATES_ON_STARTUP = True
AUTO_UPDATE_ON_STARTUP = True


_CONTEXT_MENU_GUI = os.path.join(_PROJECT_ROOT, "ReadStitchGUI.py")
_ICON_FILE = os.path.join(_PROJECT_ROOT, "assets", "ReadStitchLogo.ico")

_REG_BASE_KEYS = (
    r"Software\Classes\Directory\shell\ReadStitch",
    r"Software\Classes\Directory\Background\shell\ReadStitch",
)

_LEGACY_REG_BASE_KEYS = (
    r"Software\Classes\Directory\shell\ReadStitch",
    r"Software\Classes\Directory\Background\shell\ReadStitch",
)

_CONTEXT_MENU_ENTRIES = (
    ("Redraw",        "Processar (Redraw)",            "redraw", False, None, True,  True),
    ("Type",          "Processar (Type)",              "type",   False, None, True,  True),
    ("RedrawWaifu",   "Processar (Redraw + Waifu2X)",  "redraw", True,  None, True,  True),
    ("TypeWaifu",     "Processar (Type + Waifu2X)",    "type",   True,  None, True,  True),
    ("WatermarkToggle", "Mudar Marcas d'agua",         None,     False, None,  False, False),
)

# ── Module-level state (set once by initialize_gui) ──────────────────────────
_main_window: Any = None
_settings: Any = None
_process_thread: "ProcessThread | None" = None
_folder_drop_filter: "FolderDropFilter | None" = None
_auto_close_on_finish: bool = False
_job_queue: list[dict] = []
_job_running: bool = False

_WATERMARK_KEYS = (
    "watermark_fullpage_enabled",
    "watermark_overlay_enabled",
    "watermark_header_enabled",
    "watermark_footer_enabled",
)


class FolderDropFilter(QObject):
    """Event filter that lets QLineEdit fields accept folder drag-and-drop.

    When the user drags a directory from the OS file explorer and drops it
    onto a registered line edit, the line edit text is replaced with the
    directory path. No visual hint is added; behavior-only.
    """

    def eventFilter(self, obj, event):  # type: ignore[override]
        etype = event.type()
        if etype not in (QEvent.Type.DragEnter, QEvent.Type.Drop):
            return super().eventFilter(obj, event)

        mime = event.mimeData()
        if not mime or not mime.hasUrls():
            return False

        for url in mime.urls():
            path = url.toLocalFile()
            if path and os.path.isdir(path):
                if etype == QEvent.Type.Drop:
                    obj.setText(path)
                event.acceptProposedAction()
                return True

        return False


class ProcessThread(QThread):
    progress = Signal(int, str)
    postProcessConsole = Signal(str)
    showWarning = Signal(str, str)
    showError = Signal(str, str)
    showInfo = Signal(str, str)

    def __init__(self, parent):
        super().__init__(parent)
        self._input_path = ""
        self._output_path = ""

    def configure(self, input_path: str, output_path: str) -> None:
        """Configure thread parameters before starting."""
        self._input_path = input_path
        self._output_path = output_path

    def run(self) -> None:
        if not self._input_path:
            return
        GuiStitchProcess().run_with_error_msgs(
            input_path=self._input_path,
            output_path=self._output_path,
            status_func=self.progress.emit,
            console_func=self.postProcessConsole.emit,
        )


def initialize_gui(
    *,
    preset: str | None = None,
    input_path: str | None = None,
    waifu: bool = False,
    watermark: bool | None = None,
    autostart: bool = False,
) -> None:
    global _main_window, _settings, _process_thread
    global _folder_drop_filter, _auto_close_on_finish
    global _job_queue, _job_running

    ui_path = os.path.join(_SCRIPT_DIR, "layout.ui")
    if not os.path.exists(ui_path):
        raise RuntimeError(f"layout.ui not found at: {ui_path}")
    
    loader = QUiLoader()
    _main_window = loader.load(ui_path)
    if _main_window is None:
        raise RuntimeError(f"QUiLoader failed to load layout.ui. Error: {loader.errorString()}")
    _settings = SettingsHandler()

    default_app, default_args = get_waifu_command()
    _settings.save("postprocess_app", default_app)
    _settings.save("postprocess_args", default_args)

    _main_window.setWindowIcon(QIcon(_ICON_FILE))
    _main_window.setWindowTitle(f"{APP_NAME} v{APP_VERSION}")
    
    import sys
    if sys.platform == "win32":
        try:
            import ctypes
            hwnd = int(_main_window.winId())
            value = ctypes.c_int(1)
            # 20 for Windows 11, 19 for Windows 10
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(value), ctypes.sizeof(value))
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(value), ctypes.sizeof(value))
        except Exception:
            pass

    _on_load()
    _bind_signals()

    _folder_drop_filter = FolderDropFilter(_main_window)
    _main_window.inputField.setAcceptDrops(True)
    _main_window.inputField.installEventFilter(_folder_drop_filter)

    # Initialize Downloader Tab
    from gui.downloader_tab import setup_downloader_tab
    setup_downloader_tab(_main_window, _settings)

    _process_thread = ProcessThread(_main_window)
    _process_thread.progress.connect(_update_progress)
    _process_thread.postProcessConsole.connect(_update_console)
    _process_thread.showWarning.connect(lambda t, m: QMessageBox.warning(_main_window, t, m))
    _process_thread.showError.connect(lambda t, m: QMessageBox.critical(_main_window, t, m))
    _process_thread.showInfo.connect(lambda t, m: QMessageBox.information(_main_window, t, m))
    _process_thread.finished.connect(_maybe_auto_close)
    _process_thread.finished.connect(_maybe_start_next_job)

    _auto_close_on_finish = bool(autostart)
    _job_queue = []
    _job_running = False

    _main_window.show()

    if AUTO_CHECK_UPDATES_ON_STARTUP:
        # Delay slightly so UI is visible/responsive before network call.
        QTimer.singleShot(1200, _startup_update_check)

    if preset or input_path or waifu or (watermark is not None) or autostart:
        enqueue_job(
            preset=preset,
            input_path=input_path,
            waifu=waifu,
            watermark=watermark,
            autostart=autostart,
        )


def enqueue_job(
    *,
    preset: str | None = None,
    input_path: str | None = None,
    waifu: bool = False,
    watermark: bool | None = None,
    autostart: bool = True,
) -> None:
    global _auto_close_on_finish
    if _main_window is None:
        return

    _job_queue.append({
        "preset": preset,
        "input_path": input_path,
        "waifu": waifu,
        "watermark": watermark,
        "autostart": autostart,
    })

    if autostart:
        _auto_close_on_finish = True

    if not _job_running:
        _start_next_job()


def _start_next_job() -> None:
    global _job_running
    if not _job_queue:
        _job_running = False
        return

    job = _job_queue.pop(0)
    _job_running = True

    preset = job.get("preset")
    input_path = job.get("input_path")
    waifu = bool(job.get("waifu", False))
    watermark = job.get("watermark", None)
    autostart = bool(job.get("autostart", True))

    if preset:
        preset_lower = str(preset).strip().lower()
        if preset_lower == "type":
            _apply_type_preset()
        elif preset_lower == "redraw":
            _apply_redraw_preset()

    _settings.save("run_postprocess", waifu)
    _main_window.runProcessCheckbox.setChecked(waifu)

    if watermark is not None:
        _set_watermark_enabled(bool(watermark))

    if input_path:
        _main_window.inputField.setText(input_path)

    if autostart:
        set_watermark_confirmed_for_auto_process(True)
        QTimer.singleShot(0, _launch_process)


def _maybe_start_next_job() -> None:
    if _job_queue:
        QTimer.singleShot(0, _start_next_job)


def _maybe_auto_close() -> None:
    if _auto_close_on_finish and not _job_queue:
        QTimer.singleShot(250, QApplication.quit)


def _startup_update_check() -> None:
    _check_for_updates(silent_if_latest=True, auto_update=AUTO_UPDATE_ON_STARTUP)


_watermark_confirmed_for_auto_process = False


def set_watermark_confirmed_for_auto_process(val: bool = True) -> None:
    global _watermark_confirmed_for_auto_process
    _watermark_confirmed_for_auto_process = val


def is_watermark_confirmed_for_auto_process() -> bool:
    global _watermark_confirmed_for_auto_process
    return _watermark_confirmed_for_auto_process


def get_active_watermarks(main_window=None) -> list[str]:
    w = main_window or _main_window
    if w is None:
        return []
    active = []
    if hasattr(w, "watermarkFullpageEnabledCheckbox") and w.watermarkFullpageEnabledCheckbox.isChecked():
        active.append("Página Inteira")
    if hasattr(w, "watermarkOverlayEnabledCheckbox") and w.watermarkOverlayEnabledCheckbox.isChecked():
        active.append("Sobreposição")
    if hasattr(w, "watermarkHeaderEnabledCheckbox") and w.watermarkHeaderEnabledCheckbox.isChecked():
        active.append("Header (1ª imagem)")
    if hasattr(w, "watermarkFooterEnabledCheckbox") and w.watermarkFooterEnabledCheckbox.isChecked():
        active.append("Footer (última imagem)")
    return active


def confirm_active_watermarks(parent=None, action_description: str = "Deseja processar?") -> bool:
    p = parent or _main_window
    active = get_active_watermarks(p)
    if not active:
        return True

    items_text = "\n".join(f"• {item}" for item in active)
    question = action_description if action_description.endswith("?") else f"{action_description}?"

    msg = (
        f"Marcas d'água ativas:\n"
        f"{items_text}\n\n"
        f"{question}"
    )

    box = QMessageBox(p)
    box.setWindowTitle("Marca d'água")
    box.setIcon(QMessageBox.Icon.Question)
    box.setText(msg)
    btn_sim = box.addButton("Sim", QMessageBox.ButtonRole.YesRole)
    btn_nao = box.addButton("Não", QMessageBox.ButtonRole.NoRole)
    box.setDefaultButton(btn_nao)

    spacer = QSpacerItem(290, 0, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding)
    layout = box.layout()
    if layout:
        layout.addItem(spacer, layout.rowCount(), 0, 1, layout.columnCount())

    box.exec()

    return box.clickedButton() == btn_sim


def _is_any_watermark_enabled() -> bool:
    return any(bool(_settings.load(key)) for key in _WATERMARK_KEYS)


def _watermark_context_action_label() -> str:
    return "Desativar Marcas d'agua" if _is_any_watermark_enabled() else "Ativar Marcas d'agua"


def _set_watermark_enabled(enabled: bool) -> None:
    _settings.save("watermark_fullpage_enabled", enabled)
    _settings.save("watermark_overlay_enabled", enabled)
    _settings.save("watermark_header_enabled", enabled)
    _settings.save("watermark_footer_enabled", enabled)

    _main_window.watermarkFullpageEnabledCheckbox.setChecked(enabled)
    _main_window.watermarkOverlayEnabledCheckbox.setChecked(enabled)
    _main_window.watermarkHeaderEnabledCheckbox.setChecked(enabled)
    _main_window.watermarkFooterEnabledCheckbox.setChecked(enabled)

    _toggle_fullpage_options(enabled)
    _toggle_overlay_options(enabled)
    _toggle_header_options(enabled)
    _toggle_footer_options(enabled)


def _toggle_fullpage_options(enabled: bool) -> None:
    """Show/hide fullpage watermark options based on checkbox state."""
    def set_layout_visible(layout, visible, exclude_widget):
        """Recursively set visibility for all widgets in layout."""
        if not layout:
            return
        for i in range(layout.count()):
            item = layout.itemAt(i)
            if item:
                widget = item.widget()
                sublayout = item.layout()
                if widget and widget != exclude_widget:
                    widget.setVisible(visible)
                if sublayout:
                    set_layout_visible(sublayout, visible, exclude_widget)
    
    layout = _main_window.watermarkFullpageGroupBox.layout()
    set_layout_visible(layout, enabled, _main_window.watermarkFullpageEnabledCheckbox)


def _toggle_overlay_options(enabled: bool) -> None:
    """Show/hide overlay watermark options based on checkbox state."""
    def set_layout_visible(layout, visible, exclude_widget):
        """Recursively set visibility for all widgets in layout."""
        if not layout:
            return
        for i in range(layout.count()):
            item = layout.itemAt(i)
            if item:
                widget = item.widget()
                sublayout = item.layout()
                if widget and widget != exclude_widget:
                    widget.setVisible(visible)
                if sublayout:
                    set_layout_visible(sublayout, visible, exclude_widget)
    
    layout = _main_window.watermarkOverlayGroupBox.layout()
    set_layout_visible(layout, enabled, _main_window.watermarkOverlayEnabledCheckbox)


def _toggle_header_options(enabled: bool) -> None:
    """Show/hide header watermark options based on checkbox state."""
    _main_window.watermarkHeaderPathField.setVisible(enabled)
    _main_window.browseWatermarkHeaderButton.setVisible(enabled)


def _toggle_footer_options(enabled: bool) -> None:
    """Show/hide footer watermark options based on checkbox state."""
    _main_window.watermarkFooterPathField.setVisible(enabled)
    _main_window.browseWatermarkFooterButton.setVisible(enabled)


def _on_load() -> None:
    _main_window.statusField.setText("Aguardando...")
    _main_window.statusProgressBar.setValue(0)

    # Add logic to hide ActionGroupBox depending on tab
    def on_tab_changed(index):
        # Hide ActionGroupBox (Status Atual) when on post-processing (1) or downloader (3)
        if index in (1, 3):
            _main_window.ActionGroupBox.hide()
        else:
            _main_window.ActionGroupBox.show()
            
        # Força o QTabWidget a calcular seu tamanho apenas com a aba atual
        for i in range(_main_window.mainTabWidget.count()):
            widget = _main_window.mainTabWidget.widget(i)
            if i == index:
                widget.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
                widget.setMaximumSize(16777215, 16777215)
                widget.setMinimumSize(0, 0)
            else:
                widget.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
                widget.setMaximumSize(0, 0)
                
        # Atualiza a geometria e força a janela a encolher apenas na vertical, preservando a largura atual
        QApplication.processEvents()
        _main_window.resize(_main_window.width(), 0)
            
    _main_window.mainTabWidget.currentChanged.connect(on_tab_changed)
    
    # Initialize the correct state for the current tab
    on_tab_changed(_main_window.mainTabWidget.currentIndex())
    
    _main_window.heightField.setValue(_settings.load("split_height"))
    _main_window.runProcessCheckbox.setChecked(_settings.load("run_postprocess"))
    _main_window.runComicZipCheckbox.setChecked(_settings.load("run_comiczip"))
    _main_window.waifuOnlyCheckbox.setChecked(_settings.load("waifu_only"))
    
    last_preset = _settings.load("last_preset", default="type")
    if last_preset == "redraw":
        _main_window.redrawButton.setChecked(True)
    else:
        _main_window.typeButton.setChecked(True)
        
    _main_window.loginSiteCombo.setCurrentText(_settings.load("last_login_site"))
    def on_login_site_changed(text):
        if text == "Piccoma":
            _main_window.loginEmailInput.setText(_settings.load("piccoma_email"))
            _main_window.loginPassInput.setText(_settings.load("piccoma_password"))
        elif text == "Verdinha":
            _main_window.loginEmailInput.setText(_settings.load("verdinha_email"))
            _main_window.loginPassInput.setText(_settings.load("verdinha_password"))
        elif text == "Mediocretoons":
            _main_window.loginEmailInput.setText(_settings.load("mediocre_email"))
            _main_window.loginPassInput.setText(_settings.load("mediocre_password"))
        elif text == "Empreguetes":
            _main_window.loginEmailInput.setText(_settings.load("empreguetes_email"))
            _main_window.loginPassInput.setText(_settings.load("empreguetes_password"))
        elif text == "Tiraninha":
            _main_window.loginEmailInput.setText(_settings.load("tiraninha_email"))
            _main_window.loginPassInput.setText(_settings.load("tiraninha_password"))
        elif text == "Comikey":
            _main_window.loginEmailInput.setText(_settings.load("comikey_email"))
            _main_window.loginPassInput.setText(_settings.load("comikey_password"))
        elif text == "Blackout Comics":
            _main_window.loginEmailInput.setText(_settings.load("blackout_email"))
            _main_window.loginPassInput.setText(_settings.load("blackout_password"))
        elif text == "AniArgos":
            _main_window.loginEmailInput.setText(_settings.load("aniargos_email"))
            _main_window.loginPassInput.setText(_settings.load("aniargos_password"))
        elif text == "Asura Scans":
            _main_window.loginEmailInput.setText(_settings.load("asura_email"))
            _main_window.loginPassInput.setText(_settings.load("asura_password"))
        elif text == "TakeComic":
            _main_window.loginEmailInput.setText(_settings.load("takecomic_email"))
            _main_window.loginPassInput.setText(_settings.load("takecomic_password"))
        elif text == "KakaoPage":
            _main_window.loginEmailInput.setText(_settings.load("kakao_email"))
            _main_window.loginPassInput.setText(_settings.load("kakao_password"))
        elif text == "Toomics":
            _main_window.loginEmailInput.setText(_settings.load("toomics_email"))
            _main_window.loginPassInput.setText(_settings.load("toomics_password"))

    on_login_site_changed(_main_window.loginSiteCombo.currentText())
    _main_window.parallelProcessingCheckbox.setChecked(
        _settings.load("parallel_processing")
    )
    # Watermark settings
    _main_window.watermarkFullpageEnabledCheckbox.setChecked(_settings.load("watermark_fullpage_enabled"))
    _main_window.watermarkFullpagePathField.setText(_settings.load("watermark_fullpage_paths"))
    _main_window.watermarkFullpageThresholdSpin.setValue(int(_settings.load("watermark_fullpage_threshold", 200)))

    _main_window.watermarkFullpageMaxSpin.setValue(_settings.load("watermark_fullpage_max_per_page"))
    _main_window.watermarkFullpageInsertModeCheckbox.setChecked(_settings.load("watermark_fullpage_insert_mode"))
    _main_window.watermarkFullpageMinAreaSpin.setValue(_settings.load("watermark_fullpage_min_area_height"))
    _main_window.watermarkOverlayEnabledCheckbox.setChecked(_settings.load("watermark_overlay_enabled"))
    _main_window.watermarkOverlayPathField.setText(_settings.load("watermark_overlay_paths"))
    _main_window.watermarkOverlayPositionCombo.setCurrentIndex(_settings.load("watermark_overlay_position"))
    _main_window.watermarkOverlayOpacitySpin.setValue(_settings.load("watermark_overlay_opacity"))
    _main_window.watermarkOverlayScaleSpin.setValue(_settings.load("watermark_overlay_scale_pct"))
    _main_window.watermarkOverlayMaxSpin.setValue(_settings.load("watermark_overlay_max_per_page"))
    _main_window.watermarkHeaderEnabledCheckbox.setChecked(_settings.load("watermark_header_enabled"))
    _main_window.watermarkHeaderPathField.setText(_settings.load("watermark_header_paths"))
    _main_window.watermarkFooterEnabledCheckbox.setChecked(_settings.load("watermark_footer_enabled"))
    _main_window.watermarkFooterPathField.setText(_settings.load("watermark_footer_paths"))
    
    # Initialize visibility based on checkbox states
    _toggle_fullpage_options(_settings.load("watermark_fullpage_enabled"))
    _toggle_overlay_options(_settings.load("watermark_overlay_enabled"))
    _toggle_header_options(_settings.load("watermark_header_enabled"))
    _toggle_footer_options(_settings.load("watermark_footer_enabled"))


def _bind_signals() -> None:
    w = _main_window
    w.inputField.textChanged.connect(_input_field_changed)
    w.browseButton.clicked.connect(_browse_location)
    w.heightField.valueChanged.connect(
        lambda: _settings.save("split_height", w.heightField.value())
    )
    w.runProcessCheckbox.stateChanged.connect(
        lambda: _settings.save("run_postprocess", w.runProcessCheckbox.isChecked())
    )
    w.runComicZipCheckbox.stateChanged.connect(
        lambda: _settings.save("run_comiczip", w.runComicZipCheckbox.isChecked())
    )
    w.waifuOnlyCheckbox.stateChanged.connect(
        lambda: _settings.save("waifu_only", w.waifuOnlyCheckbox.isChecked())
    )
    def on_login_site_changed(text):
        _settings.save("last_login_site", text)
        if text == "Piccoma":
            _main_window.loginEmailInput.setText(_settings.load("piccoma_email"))
            _main_window.loginPassInput.setText(_settings.load("piccoma_password"))
        elif text == "Verdinha":
            _main_window.loginEmailInput.setText(_settings.load("verdinha_email"))
            _main_window.loginPassInput.setText(_settings.load("verdinha_password"))
        elif text == "Mediocretoons":
            _main_window.loginEmailInput.setText(_settings.load("mediocre_email"))
            _main_window.loginPassInput.setText(_settings.load("mediocre_password"))
        elif text == "Empreguetes":
            _main_window.loginEmailInput.setText(_settings.load("empreguetes_email"))
            _main_window.loginPassInput.setText(_settings.load("empreguetes_password"))
        elif text == "Tiraninha":
            _main_window.loginEmailInput.setText(_settings.load("tiraninha_email"))
            _main_window.loginPassInput.setText(_settings.load("tiraninha_password"))
        elif text == "Comikey":
            _main_window.loginEmailInput.setText(_settings.load("comikey_email"))
            _main_window.loginPassInput.setText(_settings.load("comikey_password"))
        elif text == "Blackout Comics":
            _main_window.loginEmailInput.setText(_settings.load("blackout_email"))
            _main_window.loginPassInput.setText(_settings.load("blackout_password"))
        elif text == "AniArgos":
            _main_window.loginEmailInput.setText(_settings.load("aniargos_email"))
            _main_window.loginPassInput.setText(_settings.load("aniargos_password"))
        elif text == "Asura Scans":
            _main_window.loginEmailInput.setText(_settings.load("asura_email"))
            _main_window.loginPassInput.setText(_settings.load("asura_password"))
        elif text == "KakaoPage":
            _main_window.loginEmailInput.setText(_settings.load("kakao_email"))
            _main_window.loginPassInput.setText(_settings.load("kakao_password"))
        elif text == "Toomics":
            _main_window.loginEmailInput.setText(_settings.load("toomics_email"))
            _main_window.loginPassInput.setText(_settings.load("toomics_password"))

    w.loginSiteCombo.currentTextChanged.connect(on_login_site_changed)

    def on_login_email_changed(text):
        site = w.loginSiteCombo.currentText()
        if site == "Piccoma":
            _settings.save("piccoma_email", text)
        elif site == "Verdinha":
            _settings.save("verdinha_email", text)
        elif site == "Mediocretoons":
            _settings.save("mediocre_email", text)
        elif site == "Empreguetes":
            _settings.save("empreguetes_email", text)
        elif site == "Tiraninha":
            _settings.save("tiraninha_email", text)
        elif site == "Comikey":
            _settings.save("comikey_email", text)
        elif site == "Blackout Comics":
            _settings.save("blackout_email", text)
        elif site == "AniArgos":
            _settings.save("aniargos_email", text)
        elif site == "Asura Scans":
            _settings.save("asura_email", text)
        elif site == "TakeComic":
            _settings.save("takecomic_email", text)
        elif site == "KakaoPage":
            _settings.save("kakao_email", text)
        elif site == "Toomics":
            _settings.save("toomics_email", text)

    def on_login_pass_changed(text):
        site = w.loginSiteCombo.currentText()
        if site == "Piccoma":
            _settings.save("piccoma_password", text)
        elif site == "Verdinha":
            _settings.save("verdinha_password", text)
        elif site == "Mediocretoons":
            _settings.save("mediocre_password", text)
        elif site == "Empreguetes":
            _settings.save("empreguetes_password", text)
        elif site == "Tiraninha":
            _settings.save("tiraninha_password", text)
        elif site == "Comikey":
            _settings.save("comikey_password", text)
        elif site == "Blackout Comics":
            _settings.save("blackout_password", text)
        elif site == "AniArgos":
            _settings.save("aniargos_password", text)
        elif site == "Asura Scans":
            _settings.save("asura_password", text)
        elif site == "TakeComic":
            _settings.save("takecomic_password", text)
        elif site == "KakaoPage":
            _settings.save("kakao_password", text)
        elif site == "Toomics":
            _settings.save("toomics_password", text)

    w.loginEmailInput.textChanged.connect(on_login_email_changed)
    w.loginPassInput.textChanged.connect(on_login_pass_changed)
    w.parallelProcessingCheckbox.stateChanged.connect(
        lambda: _settings.save("parallel_processing", w.parallelProcessingCheckbox.isChecked())
    )
    w.installWaifu2xButton.clicked.connect(lambda: _waifu2x_action(repair=False))
    w.repairWaifu2xButton.clicked.connect(lambda: _waifu2x_action(repair=True))
    w.installPlaywrightButton.clicked.connect(_install_playwright_action)
    w.installContextMenuButton.clicked.connect(_install_context_menu)
    w.removeContextMenuButton.clicked.connect(_remove_context_menu)
    w.typeButton.clicked.connect(_apply_type_preset)
    w.redrawButton.clicked.connect(_apply_redraw_preset)
    w.startProcessButton.clicked.connect(_launch_process)
    w.updateAppButton.clicked.connect(
        lambda: _check_for_updates(silent_if_latest=False, auto_update=False)
    )
    # Watermark signals
    w.watermarkFullpageEnabledCheckbox.stateChanged.connect(
        lambda: [
            _settings.save("watermark_fullpage_enabled", w.watermarkFullpageEnabledCheckbox.isChecked()),
            _toggle_fullpage_options(w.watermarkFullpageEnabledCheckbox.isChecked())
        ]
    )
    w.watermarkFullpagePathField.textChanged.connect(
        lambda: _settings.save("watermark_fullpage_paths", w.watermarkFullpagePathField.text())
    )
    w.watermarkFullpageThresholdSpin.valueChanged.connect(
        lambda val: _settings.save("watermark_fullpage_threshold", val)
    )
    w.watermarkFullpageMaxSpin.valueChanged.connect(
        lambda val: _settings.save("watermark_fullpage_max_per_page", val)
    )
    w.watermarkFullpageInsertModeCheckbox.stateChanged.connect(
        lambda: _settings.save("watermark_fullpage_insert_mode", w.watermarkFullpageInsertModeCheckbox.isChecked())
    )
    w.watermarkFullpageMinAreaSpin.valueChanged.connect(
        lambda val: _settings.save("watermark_fullpage_min_area_height", val)
    )
    w.watermarkOverlayEnabledCheckbox.stateChanged.connect(
        lambda: [
            _settings.save("watermark_overlay_enabled", w.watermarkOverlayEnabledCheckbox.isChecked()),
            _toggle_overlay_options(w.watermarkOverlayEnabledCheckbox.isChecked())
        ]
    )
    w.watermarkOverlayPathField.textChanged.connect(
        lambda: _settings.save("watermark_overlay_paths", w.watermarkOverlayPathField.text())
    )
    w.watermarkOverlayPositionCombo.currentIndexChanged.connect(
        lambda idx: _settings.save("watermark_overlay_position", idx)
    )
    w.watermarkOverlayOpacitySpin.valueChanged.connect(
        lambda val: _settings.save("watermark_overlay_opacity", val)
    )
    w.watermarkOverlayScaleSpin.valueChanged.connect(
        lambda val: _settings.save("watermark_overlay_scale_pct", val)
    )
    w.watermarkOverlayMaxSpin.valueChanged.connect(
        lambda val: _settings.save("watermark_overlay_max_per_page", val)
    )
    w.watermarkHeaderEnabledCheckbox.stateChanged.connect(
        lambda: [
            _settings.save("watermark_header_enabled", w.watermarkHeaderEnabledCheckbox.isChecked()),
            _toggle_header_options(w.watermarkHeaderEnabledCheckbox.isChecked())
        ]
    )
    w.watermarkHeaderPathField.textChanged.connect(
        lambda: _settings.save("watermark_header_paths", w.watermarkHeaderPathField.text())
    )
    w.watermarkFooterEnabledCheckbox.stateChanged.connect(
        lambda: [
            _settings.save("watermark_footer_enabled", w.watermarkFooterEnabledCheckbox.isChecked()),
            _toggle_footer_options(w.watermarkFooterEnabledCheckbox.isChecked())
        ]
    )

    w.watermarkFooterPathField.textChanged.connect(
        lambda: _settings.save("watermark_footer_paths", w.watermarkFooterPathField.text())
    )
    w.browseWatermarkFullpageButton.clicked.connect(lambda: _browse_images(w.watermarkFullpagePathField))
    w.browseWatermarkOverlayButton.clicked.connect(lambda: _browse_images(w.watermarkOverlayPathField))
    w.browseWatermarkHeaderButton.clicked.connect(lambda: _browse_images(w.watermarkHeaderPathField))
    w.browseWatermarkFooterButton.clicked.connect(lambda: _browse_images(w.watermarkFooterPathField))


def _browse_images(target_field) -> None:
    """Open a file dialog to select one or more image files and set to the target field."""
    files, _ = QFileDialog.getOpenFileNames(
        _main_window,
        "Selecionar imagens",
        os.path.expanduser("~"),
        "Images (*.png *.jpg *.jpeg *.webp *.bmp)",
    )
    if files:
        target_field.setText(";".join(files))


def _input_field_changed() -> None:
    path = (_main_window.inputField.text() or "").strip()
    if path and os.path.exists(path):
        _settings.save("last_browse_location", path)


def _browse_location() -> None:
    start = _settings.load("last_browse_location")
    if not start or not os.path.exists(start):
        start = os.path.expanduser("~")
    dialog = QFileDialog(_main_window, "Select Input Directory Files", start)
    dialog.setFileMode(QFileDialog.FileMode.Directory)
    if dialog.exec() == QDialog.DialogCode.Accepted:
        selected = dialog.selectedFiles()[0] or ""
        _main_window.inputField.setText(selected)


def _save_preset(values: dict) -> None:
    """Persist a dict of setting key→value pairs and sync the height spinner."""
    for key, val in values.items():
        _settings.save(key, val)
    if "split_height" in values:
        _main_window.heightField.setValue(values["split_height"])


def _apply_type_preset() -> None:
    _save_preset({
        "output_type": ".webp",
        "lossy_quality": 100,
        "enforce_type": 2,
        "enforce_width": 800,
        "detector_type": 0,
        "postprocess_args": WAIFU_ARGS_WEBP,
        "last_preset": "type",
    })


def _apply_redraw_preset() -> None:
    _save_preset({
        "output_type": ".jpg",
        "lossy_quality": 100,
        "enforce_type": 2,
        "enforce_width": 800,
        "detector_type": 1,
        "sensitivity": 100,
        "scan_step": 10,
        "ignorable_pixels": 0,
        "postprocess_args": WAIFU_ARGS_JPG,
        "last_preset": "redraw",
    })





def _download_and_extract_waifu2x(*, repair: bool) -> None:
    if repair and os.path.isdir(WAIFU_INSTALL_DIR):
        shutil.rmtree(WAIFU_INSTALL_DIR, ignore_errors=True)

    os.makedirs(WAIFU_INSTALL_DIR, exist_ok=True)

    tmp_dir = tempfile.mkdtemp(prefix="ReadStitch-waifu2x-")
    zip_path = os.path.join(tmp_dir, "Waifu2X.zip")
    try:
        urllib.request.urlretrieve(WAIFU_ZIP_URL, zip_path)
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(WAIFU_INSTALL_DIR)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    has_vulkan = os.path.isfile(WAIFU_EXE_PATH)
    has_cpu = os.path.isfile(WAIFU_EXE_CPU_PATH)
    if not has_vulkan and not has_cpu:
        raise FileNotFoundError(
            f"Nenhum executável do Waifu2X encontrado em: {WAIFU_INSTALL_DIR}"
        )

    app, args = get_waifu_command()
    _settings.save("postprocess_app", app)
    _settings.save("postprocess_args", args)


def _waifu2x_action(*, repair: bool) -> None:
    label = "Reparado" if repair else "Instalado com sucesso!"
    try:
        _download_and_extract_waifu2x(repair=repair)
        QMessageBox.information(_main_window, "Waifu2X", f"Waifu2X {label}")
    except Exception:
        action = "reparar" if repair else "instalar"
        QMessageBox.critical(_main_window, "Waifu2X", f"Falha ao {action}")


def _install_playwright_action() -> None:
    QMessageBox.information(_main_window, "Playwright", "O download do navegador interno pode demorar alguns minutos. A interface vai travar durante o processo.\nPor favor, aguarde o aviso de conclusão!")
    try:
        from playwright._impl._driver import compute_driver_executable, get_driver_env
        driver = compute_driver_executable()
        cmd = list(driver) if isinstance(driver, tuple) else [driver]
        cmd.extend(["install", "chromium"])
        subprocess.check_call(
            cmd,
            env=get_driver_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        QMessageBox.information(_main_window, "Playwright", "Dependências do baixador instaladas com sucesso!")
    except Exception as exc:
        QMessageBox.critical(_main_window, "Playwright", f"Falha ao instalar dependências:\n{exc}")


def _pythonw_path() -> str:
    exe = sys.executable
    if exe.lower().endswith("python.exe"):
        pythonw = exe[: -len("python.exe")] + "pythonw.exe"
        if os.path.isfile(pythonw):
            return pythonw
    return exe


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _set_reg_command(
    root_path: str, name: str, command: str, icon_val: str | None = None,
) -> None:
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, root_path) as key:
        winreg.SetValueEx(key, None, 0, winreg.REG_SZ, name)
        if icon_val:
            winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, icon_val)
    with winreg.CreateKey(
        winreg.HKEY_CURRENT_USER, root_path + "\\command"
    ) as cmd_key:
        winreg.SetValueEx(cmd_key, None, 0, winreg.REG_SZ, command)


def _build_context_command(
    base_exe: str,
    preset: str | None,
    waifu: bool,
    watermark: bool | None,
    autostart: bool,
    include_input: bool,
    toggle_watermark: bool,
) -> str:
    parts = [f'"{base_exe}"']
    if include_input:
        parts.append('--input "%V"')
    if preset:
        parts.append(f"--preset {preset}")
    if waifu:
        parts.append("--waifu")
    if toggle_watermark:
        parts.append("--toggle-watermark")
    if watermark is not None:
        parts.append(f"--set-watermark {'on' if watermark else 'off'}")
    if autostart:
        parts.append("--autostart")
    return " ".join(parts)


def _install_context_menu() -> None:
    if winreg is None:
        QMessageBox.information(
            _main_window,
            "Menu de Contexto",
            "A integração com o menu de contexto só está disponível no Windows.",
        )
        return
    try:
        icon_val: str | None = None
        if _is_frozen():
            base_exe = sys.executable
            icon_val = f"{base_exe},0"
        else:
            if not os.path.isfile(_CONTEXT_MENU_GUI):
                raise FileNotFoundError(f"Missing GUI script: {_CONTEXT_MENU_GUI}")
            python = _pythonw_path()
            base_exe = f'{python}" "{_CONTEXT_MENU_GUI}'
            if os.path.isfile(_ICON_FILE):
                icon_val = _ICON_FILE

        # Cleanup old product naming to avoid duplicate context menus.
        for legacy_key in _LEGACY_REG_BASE_KEYS:
            _delete_reg_tree(winreg.HKEY_CURRENT_USER, legacy_key)

        for base in _REG_BASE_KEYS:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base) as k:
                winreg.SetValueEx(k, "MUIVerb", 0, winreg.REG_SZ, APP_NAME)
                winreg.SetValueEx(k, "SubCommands", 0, winreg.REG_SZ, "")
                if icon_val:
                    winreg.SetValueEx(k, "Icon", 0, winreg.REG_SZ, icon_val)

            # Ensure old entries are removed when menu layout changes.
            _delete_reg_tree(winreg.HKEY_CURRENT_USER, base + "\\shell")

            for reg_name, label, preset, waifu, watermark, autostart, include_input in _CONTEXT_MENU_ENTRIES:
                effective_label = _watermark_context_action_label() if reg_name == "WatermarkToggle" else label
                cmd = _build_context_command(
                    base_exe,
                    preset,
                    waifu,
                    watermark,
                    autostart,
                    include_input,
                    reg_name == "WatermarkToggle",
                )
                _set_reg_command(
                    base + "\\shell\\" + reg_name, effective_label, cmd, icon_val,
                )

        QMessageBox.information(
            _main_window,
            "Sucesso",
            "O menu de contexto foi instalado com sucesso!\n\n"
            "Clique com o botão direito em uma pasta para ver as opções.",
        )
    except Exception as exc:
        QMessageBox.critical(
            _main_window, APP_NAME,
            f"Falha ao adicionar no Registro: {exc}",
        )


def _delete_reg_tree(root: int, sub_key: str) -> None:
    """Recursively delete a registry key tree (best-effort)."""
    try:
        with winreg.OpenKey(
            root, sub_key, 0, winreg.KEY_READ | winreg.KEY_WRITE
        ) as k:
            while True:
                try:
                    child = winreg.EnumKey(k, 0)
                except OSError:
                    break
                _delete_reg_tree(root, sub_key + "\\" + child)
    except FileNotFoundError:
        return
    winreg.DeleteKey(root, sub_key)


def _remove_context_menu() -> None:
    if winreg is None:
        return
    try:
        for key in (*_REG_BASE_KEYS, *_LEGACY_REG_BASE_KEYS):
            _delete_reg_tree(winreg.HKEY_CURRENT_USER, key)
        QMessageBox.information(
            _main_window, APP_NAME, "Menu de contexto removido!",
        )
    except Exception as exc:
        QMessageBox.critical(
            _main_window, APP_NAME,
            f"Falha ao remover do Registro: {exc}",
        )


def _update_progress(percentage: int, message: str) -> None:
    _main_window.statusField.setText(message)
    _main_window.statusField.setToolTip(message)
    _main_window.statusProgressBar.setValue(percentage)


def _update_console(message: str) -> None:
    _main_window.processConsoleField.append(message)


def _version_tuple(version: str) -> tuple[int, ...]:
    cleaned = (version or "").strip()
    if cleaned.lower().startswith("v"):
        cleaned = cleaned[1:]
    parts = [int(part) for part in re.findall(r"\d+", cleaned)]
    if not parts:
        return (0,)
    return tuple(parts)


def _fetch_latest_release() -> dict:
    request = urllib.request.Request(
        GITHUB_API_LATEST_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": APP_NAME,
        },
    )

    with urllib.request.urlopen(request, timeout=10) as response:
        payload = response.read().decode("utf-8")
        return json.loads(payload)


def _pick_release_zip_asset_url(release_data: dict) -> str | None:
    assets = release_data.get("assets") or []
    for asset in assets:
        name = str(asset.get("name") or "").lower()
        url = str(asset.get("browser_download_url") or "").strip()
        if name.endswith(".zip") and url:
            return url
    return None


def _download_file(
    url: str,
    target_path: str,
    progress_callback: Callable[[int, int], None] | None = None,
    max_retries: int = 3,
) -> None:
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            request = urllib.request.Request(
                url,
                headers={
                    "Accept": "application/octet-stream",
                    "User-Agent": APP_NAME,
                },
            )
            with urllib.request.urlopen(request, timeout=60) as response:
                total_bytes = 0
                content_length = response.headers.get("Content-Length")
                if content_length:
                    try:
                        total_bytes = int(content_length)
                    except (TypeError, ValueError):
                        total_bytes = 0

                bytes_read = 0
                with open(target_path, "wb") as out:
                    while True:
                        chunk = response.read(1024 * 256)
                        if not chunk:
                            break
                        out.write(chunk)
                        bytes_read += len(chunk)
                        if progress_callback:
                            progress_callback(bytes_read, total_bytes)
            return  # success
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code in (404, 502, 503) and attempt < max_retries:
                wait = 5 * (attempt + 1)  # 5s, 10s, 15s
                if progress_callback:
                    progress_callback(-1, -1)
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt < max_retries:
                wait = 5 * (attempt + 1)
                time.sleep(wait)
                continue
            raise
    if last_exc:
        raise last_exc


def _resolve_payload_dir(payload_dir: str, exe_name: str) -> str:
    """Find extracted payload root that actually contains the target executable."""
    direct_exe = os.path.join(payload_dir, exe_name)
    if os.path.isfile(direct_exe):
        return payload_dir

    candidates: list[tuple[int, str]] = []
    for root, _, files in os.walk(payload_dir):
        if exe_name in files:
            rel = os.path.relpath(root, payload_dir)
            depth = 0 if rel == "." else rel.count(os.sep) + 1
            candidates.append((depth, root))

    if not candidates:
        return payload_dir

    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def _run_external_updater(*, staged_dir: str, payload_dir: str, app_dir: str, exe_name: str) -> None:
    updater_cmd = os.path.join(staged_dir, "apply_update.cmd")
    current_pid = os.getpid()

    log_file = os.path.join(app_dir, "updater.log")
    lines = [
        "@echo off",
        "setlocal",
        f"set TARGET_PID={current_pid}",
        f"set STAGED_DIR={staged_dir}",
        f"set PAYLOAD_DIR={payload_dir}",
        f"set APP_DIR={app_dir}",
        f"set EXE_NAME={exe_name}",
        f"set LOG_FILE={log_file}",
        "echo Iniciando atualizacao... > \"%LOG_FILE%\"",
        "echo Aguardando app fechar... >> \"%LOG_FILE%\"",
        ":wait_loop",
        'tasklist /FI "PID eq %TARGET_PID%" | findstr /I "%TARGET_PID%" >nul',
        "if %ERRORLEVEL%==0 (",
        "  timeout /t 1 /nobreak >nul",
        "  goto wait_loop",
        ")",
        "echo Aplicando arquivos de atualizacao... >> \"%LOG_FILE%\"",
        'robocopy "%PAYLOAD_DIR%" "%APP_DIR%" /E /R:10 /W:2 /NP >> \"%LOG_FILE%\" 2>&1',
        "if %ERRORLEVEL% GEQ 8 (",
        "  echo Erro ao copiar arquivos. Iniciando versao anterior... >> \"%LOG_FILE%\"",
        "  goto start_old",
        ")",
        'if exist "%PAYLOAD_DIR%\\_internal\\" (',
        '  echo Limpando arquivos legados da raiz... >> "%LOG_FILE%"',
        '  for /f "delims=" %%I in (\'dir /b "%PAYLOAD_DIR%\\_internal" 2^>nul\') do (',
        '    if /I not "%%I"=="%EXE_NAME%" if /I not "%%I"=="_internal" (',
        '      if exist "%APP_DIR%\\%%I\\" (',
        '        rmdir /s /q "%APP_DIR%\\%%I" 2>nul',
        '      ) else if exist "%APP_DIR%\\%%I" (',
        '        del /f /q "%APP_DIR%\\%%I" 2>nul',
        "      )",
        "    )",
        "  )",
        ")",
        "echo Atualizacao concluida! Iniciando nova versao... >> \"%LOG_FILE%\"",
        'if exist "%APP_DIR%\\%EXE_NAME%" (',
        '  echo Executando: start "" "%APP_DIR%\\%EXE_NAME%" >> \"%LOG_FILE%\"',
        '  start \"\" \"%APP_DIR%\\%EXE_NAME%\"',
        ") else (",
        '  echo Erro: Executavel "%APP_DIR%\\%EXE_NAME%" nao encontrado! >> \"%LOG_FILE%\"',
        ")",
        "goto cleanup",
        ":start_old",
        'if exist "%APP_DIR%\\%EXE_NAME%" start "" "%APP_DIR%\\%EXE_NAME%"',
        ":cleanup",
        "echo Limpando arquivos temporarios... >> \"%LOG_FILE%\"",
        'timeout /t 2 /nobreak >nul',
        'rmdir /s /q "%STAGED_DIR%" 2>nul',
        "echo Atualizacao finalizada. >> \"%LOG_FILE%\"",
    ]
    with open(updater_cmd, "w", encoding="utf-8", newline="\r\n") as f:
        f.write("\r\n".join(lines) + "\r\n")

    subprocess.Popen(
        ["cmd", "/c", updater_cmd],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


def _self_update_from_release(release_data: dict) -> tuple[bool, str]:
    if not _is_frozen():
        return False, "Autoatualizacao automatica so esta disponivel no app compilado (.exe)."

    asset_url = _pick_release_zip_asset_url(release_data)
    if not asset_url:
        return False, "Nenhum arquivo .zip foi encontrado na release mais recente."

    app_dir = os.path.dirname(sys.executable)
    exe_path = sys.executable
    if not os.path.isdir(app_dir) or not os.path.isfile(exe_path):
        return False, "Falha ao localizar o diretorio do app para atualizar."

    update_root = tempfile.mkdtemp(prefix="ReadStitch-update-")
    payload_dir = os.path.join(update_root, "payload")
    os.makedirs(payload_dir, exist_ok=True)
    zip_path = os.path.join(update_root, "update.zip")
    exe_name = os.path.basename(exe_path)

    progress = QProgressDialog("Baixando atualizacao...", "", 0, 1000, _main_window)
    progress.setWindowTitle("Atualizacao - Disponivel")
    progress.setWindowModality(Qt.WindowModality.WindowModal)
    progress.setAutoClose(False)
    progress.setMinimumDuration(0)
    progress.setCancelButton(None)
    progress.show()

    def _on_progress(received: int, total: int) -> None:
        if received == -1 and total == -1:
            # Retry signal from _download_file
            progress.setRange(0, 0)
            progress.setLabelText(
                "Arquivo ainda não disponível no servidor. Tentando novamente..."
            )
            QApplication.processEvents()
            return
        if total > 0:
            scaled = int((received / total) * 1000)
            progress.setRange(0, 1000)
            progress.setValue(min(1000, scaled))
            progress.setLabelText(
                f"Baixando atualizacao... {received // (1024 * 1024)}MB / {total // (1024 * 1024)}MB"
            )
        else:
            progress.setRange(0, 0)
            progress.setLabelText("Baixando atualizacao...")

        QApplication.processEvents()

    try:
        _download_file(asset_url, zip_path, progress_callback=_on_progress)

        progress.setRange(0, 1000)
        progress.setValue(1000)
        progress.setLabelText("Extraindo pacote de atualizacao...")
        QApplication.processEvents()

        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(payload_dir)

        resolved_payload = _resolve_payload_dir(payload_dir, exe_name)
        if not os.path.isfile(os.path.join(resolved_payload, exe_name)):
            raise FileNotFoundError(
                f"Executavel '{exe_name}' nao encontrado no pacote de atualizacao."
            )
    except urllib.error.HTTPError as exc:
        progress.close()
        shutil.rmtree(update_root, ignore_errors=True)
        if exc.code == 404:
            return False, (
                "O arquivo de atualização ainda não está disponível no servidor.\n"
                "O build pode estar em andamento. Tente novamente em alguns minutos."
            )
        return False, f"Falha ao baixar a atualizacao (HTTP {exc.code}): {exc}"
    except Exception as exc:
        progress.close()
        shutil.rmtree(update_root, ignore_errors=True)
        return False, f"Falha ao baixar/extrair a atualizacao: {exc}"

    progress.setLabelText("Atualizacao pronta. Reiniciando app...")
    QApplication.processEvents()
    progress.close()

    _run_external_updater(
        staged_dir=update_root,
        payload_dir=resolved_payload,
        app_dir=app_dir,
        exe_name=exe_name,
    )
    return True, "Atualizacao iniciada. Aplicando arquivos..."


def _check_for_updates(*, silent_if_latest: bool = False, auto_update: bool = False) -> None:
    if not _is_frozen() and os.path.isdir(os.path.join(_PROJECT_ROOT, ".git")):
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.check_call(["git", "fetch"], cwd=_PROJECT_ROOT, timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
            local_hash = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=_PROJECT_ROOT, text=True, creationflags=flags).strip()
            upstream_hash = subprocess.check_output(["git", "rev-parse", "@{u}"], cwd=_PROJECT_ROOT, text=True, creationflags=flags).strip()
            merge_base = subprocess.check_output(["git", "merge-base", "HEAD", "@{u}"], cwd=_PROJECT_ROOT, text=True, creationflags=flags).strip()
            
            if local_hash != upstream_hash and merge_base != upstream_hash:
                if auto_update:
                    subprocess.check_call(["git", "reset", "--hard", "HEAD"], cwd=_PROJECT_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
                    subprocess.check_call(["git", "pull"], cwd=_PROJECT_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
                    os.execv(sys.executable, [sys.executable] + sys.argv)
                else:
                    reply = QMessageBox.question(
                        _main_window,
                        "Nova Atualização do Git",
                        "Há uma nova atualização no repositório. Deseja forçar a atualização e reiniciar agora?",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
                    )
                    if reply == QMessageBox.StandardButton.Yes:
                        subprocess.check_call(["git", "reset", "--hard", "HEAD"], cwd=_PROJECT_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
                        subprocess.check_call(["git", "pull"], cwd=_PROJECT_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
                        os.execv(sys.executable, [sys.executable] + sys.argv)
                return
            else:
                if not silent_if_latest:
                    QMessageBox.information(_main_window, "Atualização", "O projeto já está na versão mais recente do Git.")
                return
        except Exception as e:
            if not silent_if_latest:
                QMessageBox.warning(_main_window, "Erro", f"Erro ao verificar atualizações do Git:\n{e}")
            return

    try:
        latest_release = _fetch_latest_release()
    except Exception:
        if silent_if_latest:
            return
        QMessageBox.warning(
            _main_window,
            "Aviso",
            "Não foi possível verificar atualizações agora.",
        )
        return

    latest_tag = str(latest_release.get("tag_name") or "").strip()
    latest_name = str(latest_release.get("name") or latest_tag or "ultima release")
    latest_url = str(latest_release.get("html_url") or GITHUB_RELEASES_URL)

    if _version_tuple(latest_tag) > _version_tuple(APP_VERSION):
        if auto_update and _is_frozen():
            success, msg = _self_update_from_release(latest_release)
            if success:
                QApplication.quit()
                os._exit(0)
            return

        reply = QMessageBox.question(
            _main_window,
            "Nova Atualização Disponível!",
            f"Uma nova versão ({latest_tag or latest_name}) está disponível.\n"
            "Deseja atualizar agora?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply == QMessageBox.StandardButton.Yes:
            if _is_frozen():
                success, msg = _self_update_from_release(latest_release)
                if not success:
                    QMessageBox.warning(_main_window, "Aviso", msg)
                else:
                    QApplication.quit()
                    os._exit(0)
            else:
                try:
                    webbrowser.open(latest_url, new=2)
                except Exception:
                    QMessageBox.warning(
                        _main_window,
                        "Aviso",
                        f"Não foi possível abrir o navegador.\nAcesse manualmente:\n{latest_url}",
                    )
        return

    if silent_if_latest:
        return

    QMessageBox.information(
        _main_window,
        "Atualização",
        f"Você já está na versão mais recente ({APP_VERSION}).",
    )


def _launch_process() -> None:
    if _process_thread is None:
        return

    if _process_thread.isRunning():
        return

    global _watermark_confirmed_for_auto_process
    if _watermark_confirmed_for_auto_process:
        _watermark_confirmed_for_auto_process = False
    else:
        if not confirm_active_watermarks(_main_window, action_description="Deseja processar?"):
            return

    _main_window.processConsoleField.clear()

    input_path = (_main_window.inputField.text() or "").strip()
    output_path = input_path + OUTPUT_SUFFIX if input_path else ""

    _process_thread.configure(input_path=input_path, output_path=output_path)
    _process_thread.start()
