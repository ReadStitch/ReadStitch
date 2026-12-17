import os
from PySide6.QtCore import QThread, Signal, QObject, Qt
from PySide6.QtWidgets import (
    QFileDialog, QMessageBox, QListWidgetItem, QComboBox, QCheckBox,
    QProgressBar, QLabel, QHBoxLayout, QWidget, QPushButton, QSpinBox,
    QFrame
)
from core.scrapers import get_scraper_for_url
from core.utils.uc_manager import UCManager

class FetchThread(QThread):
    finished = Signal(dict)
    error = Signal(str)
    progress = Signal(str)

    def __init__(self, url, language=None, credentials=None):
        super().__init__()
        self.url = url
        self.language = language
        self.scraper = get_scraper_for_url(url)
        self.scraper.credentials = credentials

    def run(self):
        try:
            import inspect
            sig = inspect.signature(self.scraper.get_chapter_groups)
            kwargs = {}
            if 'progress_callback' in sig.parameters:
                kwargs['progress_callback'] = self.progress.emit
            if 'language' in sig.parameters and self.language is not None:
                kwargs['language'] = self.language
            groups = self.scraper.get_chapter_groups(self.url, **kwargs)
            self.finished.emit(groups)
        except Exception as e:
            self.error.emit(str(e))
        finally:
            UCManager.get_instance().close()

class FetchLanguagesThread(QThread):
    finished = Signal(dict)
    
    def __init__(self, url):
        super().__init__()
        self.url = url
        self.scraper = get_scraper_for_url(url)
        
    def run(self):
        try:
            if hasattr(self.scraper, "get_available_languages"):
                langs = self.scraper.get_available_languages(self.url)
                self.finished.emit(langs)
        except Exception:
            pass
        finally:
            UCManager.get_instance().close()

class DownloadThread(QThread):
    progress = Signal(int, int) # current, total
    log = Signal(str)
    success = Signal(str)
    error = Signal(str)

    def __init__(self, chapters, output_dir, series_name, url, credentials=None):
        super().__init__()
        self.chapters = chapters
        self.output_dir = output_dir
        self.series_name = series_name
        self.scraper = get_scraper_for_url(url)
        self.scraper.credentials = credentials

    def run(self):
        try:
            total = len(self.chapters)
            if total == 1:
                base_path = self.output_dir
            else:
                base_path = os.path.join(self.output_dir, self.series_name)
            
            def clean_num(n_str):
                try:
                    f = float(n_str)
                    return str(int(f)) if f.is_integer() else str(f)
                except ValueError:
                    return n_str

            last_chap_name = ""
            successful_chapters = 0
            chapter_errors = []
            for i, chap_url in enumerate(self.chapters):
                import re
                
                # Remove fragmentos para nomeação correta
                clean_url = str(chap_url).split('#')[0]
                
                # Tentar pegar do parametro '?chapter=X' explicitamente
                import urllib.parse as urlparse
                parsed = urlparse.urlparse(clean_url)
                qs = urlparse.parse_qs(parsed.query)
                # Manga Livre usa hífens nos capítulos fracionados.
                if parsed.hostname == "mangalivre.blog":
                    manga_match = re.search(
                        r"/capitulo/[^/]*-capitulo-(\d+(?:[-.]\d+)*)/?$",
                        parsed.path, re.IGNORECASE
                    )
                    if manga_match:
                        qs["chapter"] = [manga_match.group(1).replace("-", ".")]
                if 'chapter' in qs:
                    raw_chap_name = f"Capitulo {clean_num(qs['chapter'][0])}"
                elif 'cap' in qs:
                    raw_chap_name = f"Capitulo {clean_num(qs['cap'][0])}"
                else:
                    # Tentar extrair o número do capítulo usando a url limpa
                    match = re.search(r'(?:chapter|capitulo|cap|ch|episode|ep)(?:_no)?(?:[-_=/\s]*)(\d+(?:\.\d+)?)', clean_url, re.IGNORECASE)
                    if match:
                        raw_chap_name = f"Capitulo {clean_num(match.group(1))}"
                    else:
                        basename = clean_url.split('?')[0].split('/')[-1]
                        match = re.search(r'^(\d+(?:\.\d+)?)$', basename)
                        if match:
                            raw_chap_name = f"Capitulo {clean_num(match.group(1))}"
                        else:
                            chap_parts = [p for p in clean_url.split('/') if p]
                            raw_chap_name = chap_parts[-1] if chap_parts else f"Capitulo_{i+1}"
                
                chap_name = re.sub(r'[\\/:*?"<>|]', '_', raw_chap_name)
                last_chap_name = chap_name
                self.log.emit(f"Baixando {chap_name}...")
                
                try:
                    count = self.scraper.download_chapter(chap_url, base_path, chap_name)
                    if count == 0:
                        raise Exception(f"Nenhuma imagem encontrada ou erro ao baixar {chap_name}.")
                    
                    successful_chapters += 1
                    self.log.emit(f"✓ {chap_name}: {count} imagens salvas.")
                except Exception as e:
                    err_msg = f"{chap_name}: {str(e)}"
                    chapter_errors.append(err_msg)
                    self.log.emit(f"⚠️ Erro em {chap_name}: {str(e)}. Pulando para o próximo...")
                    
                self.progress.emit(i + 1, total)

            if successful_chapters == 0:
                details = "\n".join(chapter_errors[:5]) if chapter_errors else "Nenhuma imagem foi baixada."
                self.error.emit(f"Nenhum capítulo pôde ser baixado:\n{details}")
                return
                
            if total == 1:
                final_path = os.path.join(self.output_dir, last_chap_name)
            else:
                final_path = base_path
                
            self.success.emit(final_path)
        except Exception as e:
            self.error.emit(str(e))
        finally:
            UCManager.get_instance().close()

class DownloaderController(QObject):
    def __init__(self, main_window, settings):
        super().__init__()
        self.w = main_window
        self.s = settings
        
        self.w.dlDirField.setText(self.s.load("download_dir"))
        
        # ── Seletor de idioma (MangaDex) ──────────────────────────────────────
        self.langWidget = QWidget()
        langLayout = QHBoxLayout(self.langWidget)
        langLayout.setContentsMargins(0, 0, 0, 0)
        langLayout.setSpacing(8)
        langLayout.addWidget(QLabel("Idioma:"))
        self.langCombo = QComboBox()
        # Importa os idiomas do scraper
        from core.scrapers.en.mangadex_scraper import MangadexScraper
        self._mangadex_langs = MangadexScraper.SUPPORTED_LANGUAGES
        self.langCombo.addItems(list(self._mangadex_langs.keys()))
        self.langCombo.setCurrentText("Auto (pt-br → pt → en)")
        langLayout.addWidget(self.langCombo)
        self.langWidget.setVisible(False)
        self.w.downloaderGroupBox.layout().insertWidget(1, self.langWidget)

        # Add checkbox for auto-processing
        self.dlAutoProcessCheckbox = QCheckBox("Processar automaticamente após baixar (Stitch)")
        self.dlAutoProcessCheckbox.setChecked(True)
        self.w.downloaderGroupBox.layout().insertWidget(3, self.dlAutoProcessCheckbox)
        
        # Add Group ComboBox with Label
        self.groupWidget = QWidget()
        self.groupLayout = QHBoxLayout(self.groupWidget)
        self.groupLayout.setContentsMargins(0, 0, 0, 0)
        self.groupLabel = QLabel("Selecione o Grupo de Tradução:")
        self.dlGroupCombo = QComboBox()
        self.groupLayout.addWidget(self.groupLabel)
        self.groupLayout.addWidget(self.dlGroupCombo)
        self.groupWidget.setVisible(False)
        self.w.downloaderGroupBox.layout().insertWidget(4, self.groupWidget)
        self.dlGroupCombo.currentTextChanged.connect(self.on_group_changed)
        
        # Add specific progress bar and label for downloader
        self.dlStatusLabel = QLabel("")
        self.dlProgressBar = QProgressBar()
        self.dlProgressBar.setValue(0)
        self.dlProgressBar.setVisible(False)
        self.dlStatusLabel.setVisible(False)
        self.w.downloaderGroupBox.layout().addWidget(self.dlStatusLabel)
        self.w.downloaderGroupBox.layout().addWidget(self.dlProgressBar)
        
        self.w.dlDirBrowseButton.clicked.connect(self.browse_dir)
        self.w.dlFetchButton.clicked.connect(self.fetch_chapters)
        self.w.dlDownloadButton.clicked.connect(self.start_download)
        
        self.fetch_thread = None
        self.download_thread = None
        self.current_groups = {}

        # ── Barra de ações: Selecionar Todos + Intervalo ──────────────────────
        self.actionBarWidget = QWidget()
        self.actionBarWidget.setMinimumHeight(36)
        actionBarLayout = QHBoxLayout(self.actionBarWidget)
        actionBarLayout.setContentsMargins(0, 2, 0, 2)
        actionBarLayout.setSpacing(8)

        # Botão Selecionar Todos
        self.btnSelectAll = QPushButton("Selecionar Todos")
        self.btnSelectAll.clicked.connect(self._select_all_chapters)
        actionBarLayout.addWidget(self.btnSelectAll)

        # Separador vertical
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.VLine)
        sep.setFrameShadow(QFrame.Shadow.Sunken)
        actionBarLayout.addWidget(sep)

        # Intervalo de capítulos
        actionBarLayout.addWidget(QLabel("Intervalo:"))
        self.spinFrom = QSpinBox()
        self.spinFrom.setMinimum(0)
        self.spinFrom.setMaximum(9999)
        self.spinFrom.setMinimumWidth(80)
        self.spinFrom.setValue(0)
        actionBarLayout.addWidget(self.spinFrom)
        actionBarLayout.addWidget(QLabel("até"))
        self.spinTo = QSpinBox()
        self.spinTo.setMinimum(0)
        self.spinTo.setMaximum(9999)
        self.spinTo.setMinimumWidth(80)
        self.spinTo.setValue(0)
        actionBarLayout.addWidget(self.spinTo)

        btnApplyRange = QPushButton("Aplicar")
        btnApplyRange.clicked.connect(self._apply_range)
        actionBarLayout.addWidget(btnApplyRange)

        actionBarLayout.addStretch()

        # Insere logo abaixo do campo de pasta (índice 2 = após URL e pasta)
        self.w.downloaderGroupBox.layout().insertWidget(2, self.actionBarWidget)

        # ── Botão de Resolver Proteção Cloudflare ────────────────────────────
        self.cfBypassWidget = QWidget()
        cfLayout = QHBoxLayout(self.cfBypassWidget)
        cfLayout.setContentsMargins(0, 0, 0, 0)
        cfLayout.setSpacing(8)
        self.cfBypassBtn = QPushButton("🛡 Resolver Proteção Cloudflare")
        self.cfBypassBtn.setToolTip(
            "Abre o navegador para você resolver o captcha do Cloudflare manualmente. "
            "Após resolver, os cookies são salvos automaticamente."
        )
        self.cfBypassBtn.clicked.connect(self._solve_cloudflare)
        cfLayout.addWidget(self.cfBypassBtn)
        self.cfBypassWidget.setVisible(False)
        self.w.downloaderGroupBox.layout().insertWidget(2, self.cfBypassWidget)

        # Auto-detect site from URL when user pastes/types in the URL field
        self.w.dlUrlField.textChanged.connect(self._auto_detect_site)

    def _auto_detect_site(self, url: str):
        """Detecta o site pela URL e muda o combo de credenciais automaticamente."""
        url_lower = url.lower()
        is_mangadex = "mangadex" in url_lower
        is_cloudflare_site = "manhastro.net" in url_lower
        self.langWidget.setVisible(is_mangadex)
        self.cfBypassWidget.setVisible(is_cloudflare_site)
        
        if is_mangadex:
            self.langCombo.clear()
            self.langCombo.addItem("Carregando idiomas...")
            self.langCombo.setEnabled(False)
            
            self.fetch_lang_thread = FetchLanguagesThread(url)
            self.fetch_lang_thread.finished.connect(self.on_languages_fetched)
            self.fetch_lang_thread.start()

        if "piccoma" in url_lower:
            site = "Piccoma"
        elif "verdinha" in url_lower or "reaperscans" in url_lower or "greenscans" in url_lower:
            site = "Verdinha"
        elif "mediocre" in url_lower or "mediocrescan" in url_lower or "laranjatoons" in url_lower:
            site = "Mediocretoons"
        elif "empreguetes" in url_lower:
            site = "Empreguetes"
        elif "tiraninha" in url_lower:
            site = "Tiraninha"
        elif "blackoutcomics" in url_lower:
            site = "Blackout Comics"
        elif "tiamanhwa" in url_lower:
            site = "Tia Manhwa"
        elif "takecomic" in url_lower:
            site = "TakeComic"
        elif "kakao.com" in url_lower:
            site = "KakaoPage"
        elif "toomics.com" in url_lower:
            site = "Toomics"
        elif "ridibooks.com" in url_lower:
            site = "Ridibooks"
        elif "asura" in url_lower:
            site = "Asura Scans"
        else:
            site = None

        if not url.strip():
            self.dlStatusLabel.setVisible(False)
        else:
            self.dlStatusLabel.setVisible(True)
            scraper = get_scraper_for_url(url)
            scraper_name = scraper.__class__.__name__.replace("Scraper", "")
            if scraper_name == "Asura" and "asura" not in url_lower and "flame" not in url_lower:
                self.dlStatusLabel.setText("⚠️ Link não reconhecido nativamente. Tentando usar a engine Genérica (Madara/Asura).")
            else:
                self.dlStatusLabel.setText(f"✅ Site identificado: {scraper_name}")

        if site is None:
            return

        combo = self.w.loginSiteCombo
        idx = combo.findText(site)
        if idx >= 0 and combo.currentIndex() != idx:
            combo.setCurrentIndex(idx)  # Isso vai disparar on_login_site_changed automaticamente

    def on_languages_fetched(self, langs_dict):
        self.langCombo.clear()
        self.langCombo.setEnabled(True)
        self._mangadex_langs = langs_dict
        self.langCombo.addItems(list(self._mangadex_langs.keys()))
        if "Auto (pt-br → pt → en)" in self._mangadex_langs:
            self.langCombo.setCurrentText("Auto (pt-br → pt → en)")
        elif self._mangadex_langs:
            self.langCombo.setCurrentIndex(0)

    def _solve_cloudflare(self):
        """Abre o navegador Playwright para o usuário resolver o desafio do Cloudflare."""
        from core.cloudflare_bypass import solve_cloudflare

        url = self.w.dlUrlField.text().strip()
        if not url:
            url = "https://manhastro.net"

        # Extrai apenas a origem (sem o caminho do manga)
        import re
        match = re.match(r'(https?://[^/]+)', url)
        origin_url = match.group(1) if match else url

        self.cfBypassBtn.setEnabled(False)
        self.cfBypassBtn.setText("⏳ Aguardando verificação...")
        self.dlStatusLabel.setVisible(True)
        self.dlStatusLabel.setText("🛡 Navegador aberto! Resolva o captcha e aguarde a janela fechar.")

        # Use a QTimer to safely update the GUI from the bypass thread
        _btn = self.cfBypassBtn
        _lbl = self.dlStatusLabel

        def on_success(domain, cookies):
            from PySide6.QtCore import QTimer
            def _update():
                _btn.setText("🛡 Resolver Proteção Cloudflare")
                _btn.setEnabled(True)
                _lbl.setText(f"✅ Proteção resolvida! Cookies salvos para {domain}.")
            QTimer.singleShot(0, _update)

        def on_error(msg):
            from PySide6.QtCore import QTimer
            def _update():
                _btn.setText("🛡 Resolver Proteção Cloudflare")
                _btn.setEnabled(True)
                _lbl.setText(f"❌ Erro: {msg}")
            QTimer.singleShot(0, _update)

        solve_cloudflare(origin_url, on_success=on_success, on_error=on_error)



    def _select_all_chapters(self):
        """Toggle: seleciona todos ou desmarca todos, alternando o label do botão."""
        count = self.w.dlChapterList.count()
        all_selected = all(
            self.w.dlChapterList.item(i).isSelected() for i in range(count)
        ) if count > 0 else False

        if all_selected:
            # Desmarcar todos
            for i in range(count):
                self.w.dlChapterList.item(i).setSelected(False)
            self.btnSelectAll.setText("Selecionar Todos")
        else:
            # Selecionar todos
            for i in range(count):
                self.w.dlChapterList.item(i).setSelected(True)
            self.btnSelectAll.setText("Desmarcar Todos")

    def _apply_range(self):
        """Seleciona apenas os capítulos dentro do intervalo definido."""
        from_num = self.spinFrom.value()
        to_num = self.spinTo.value()
        import re
        for i in range(self.w.dlChapterList.count()):
            item = self.w.dlChapterList.item(i)
            # Extrai o número do nome exibido (ex: "Capítulo 5" → 5)
            m = re.search(r'(\d+(?:\.\d+)?)', item.text())
            if m:
                num = float(m.group(1))
                item.setSelected(from_num <= num <= to_num)
            else:
                item.setSelected(False)

    def browse_dir(self):
        d = QFileDialog.getExistingDirectory(self.w, "Selecionar Pasta de Downloads", self.w.dlDirField.text())
        if d:
            self.w.dlDirField.setText(d)
            self.s.save("download_dir", d)

    def fetch_chapters(self):
        url = self.w.dlUrlField.text().strip()
        if not url:
            QMessageBox.warning(self.w, "Aviso", "Por favor, insira a URL da série.")
            return

        self.w.dlFetchButton.setEnabled(False)
        self.w.dlFetchButton.setText("Buscando...")
        self.w.dlChapterList.clear()
        self.dlGroupCombo.clear()
        self.groupWidget.setVisible(False)
        self.w.dlDownloadButton.setEnabled(False)
        self.btnSelectAll.setText("Selecionar Todos")  # reseta o toggle
        
        self.dlStatusLabel.setVisible(True)
        self.dlStatusLabel.setText("Buscando capítulos...")
        self.dlProgressBar.setVisible(False)

        # Capturar credenciais de login caso existam
        email = self.w.loginEmailInput.text().strip()
        password = self.w.loginPassInput.text().strip()
        credentials = (email, password) if (email and password) else None

        self.fetch_thread = FetchThread(url, language=self._get_selected_language(), credentials=credentials)
        self.fetch_thread.finished.connect(self.on_fetch_success)
        self.fetch_thread.error.connect(self.on_fetch_error)
        self.fetch_thread.progress.connect(lambda msg: self.dlStatusLabel.setText(msg))
        self.fetch_thread.start()

    def _get_selected_language(self):
        """Retorna o código de idioma selecionado se o widget estiver visível (MangaDex)."""
        if self.langWidget.isVisible():
            label = self.langCombo.currentText()
            return self._mangadex_langs.get(label, "auto")
        return None

    def on_fetch_success(self, groups_dict):
        self.w.dlFetchButton.setEnabled(True)
        self.w.dlFetchButton.setText("Buscar Capítulos")
        
        if not groups_dict:
            self.dlStatusLabel.setText("Nenhum capítulo encontrado.")
            return
            
        self.current_groups = groups_dict
        
        if len(groups_dict) > 1:
            self.groupWidget.setVisible(True)
            keys = list(groups_dict.keys())
            self.dlGroupCombo.addItems(keys)
            
            # Auto-selecionar o grupo preferido pelo scraper se definido, senao o maior
            preferred = getattr(self.fetch_thread.scraper, "preferred_group", None) if hasattr(self, 'fetch_thread') else None
            if preferred and preferred in keys:
                idx = keys.index(preferred)
            else:
                largest_group = max(groups_dict.keys(), key=lambda k: len(groups_dict[k]))
                idx = keys.index(largest_group)
            self.dlGroupCombo.setCurrentIndex(idx)
        else:
            self.groupWidget.setVisible(False)
            group_name = list(groups_dict.keys())[0]
            self.dlGroupCombo.addItem(group_name)
            # Atualiza o spin de intervalo com o total
            total = len(groups_dict[group_name])
            self.spinFrom.setValue(1)
            self.spinTo.setMaximum(max(total, 9999))
            self.spinTo.setValue(total)
            
        self._fetched_series_title = getattr(self.fetch_thread.scraper, "series_title", "") if hasattr(self, 'fetch_thread') else ""
        self.w.dlDownloadButton.setEnabled(True)

    def on_group_changed(self, group_name):
        self.w.dlChapterList.clear()
        if not group_name or group_name not in self.current_groups:
            return
            
        chapters = self.current_groups[group_name]
        self.dlStatusLabel.setText(f"{len(chapters)} capítulos encontrados no grupo '{group_name}'.")
        
        import re
        def format_chapter_name(url):
            import urllib.parse as urlparse
            url_str = str(url).rstrip('/')
            
            def clean_num(n_str):
                try:
                    f = float(n_str)
                    return str(int(f)) if f.is_integer() else str(f)
                except ValueError:
                    return n_str
            
            # Remove fragmentos
            clean_url = url_str.split('#')[0]
            
            # Tenta pegar do parametro '?chapter=X' explicitamente
            parsed = urlparse.urlparse(clean_url)
            qs = urlparse.parse_qs(parsed.query)
            # Manga Livre usa hífens nos capítulos fracionados.
            if parsed.hostname == "mangalivre.blog":
                manga_match = re.search(
                    r"/capitulo/[^/]*-capitulo-(\d+(?:[-.]\d+)*)/?$",
                    parsed.path, re.IGNORECASE
                )
                if manga_match:
                    qs["chapter"] = [manga_match.group(1).replace("-", ".")]
            if 'chapter' in qs:
                return f"Capítulo {clean_num(qs['chapter'][0])}"
            if 'cap' in qs:
                return f"Capítulo {clean_num(qs['cap'][0])}"
            
            # Tentar extrair o número do capítulo a partir de formatações na URL inteira (incluindo query)
            match = re.search(r'(?:chapter|capitulo|cap|ch|episode|ep)(?:_no)?(?:[-_=/\s]*)(\d+(?:\.\d+)?)', clean_url, re.IGNORECASE)
            if match:
                return f"Capítulo {clean_num(match.group(1))}"
                
            basename = clean_url.split('?')[0].split('/')[-1]
                
            # Se a string inteira for só um número
            match = re.search(r'^(\d+(?:\.\d+)?)$', basename)
            if match:
                return f"Capítulo {clean_num(match.group(1))}"
                
            # Fallback
            return basename.capitalize()
            
        for chap in chapters:
            chap_name = format_chapter_name(chap)
            item = QListWidgetItem(chap_name)
            item.setData(Qt.UserRole, str(chap))
            self.w.dlChapterList.addItem(item)
            # Removido: item.setSelected(True) para não marcar todos por padrão

    def on_fetch_error(self, err):
        self.w.dlFetchButton.setEnabled(True)
        self.w.dlFetchButton.setText("Buscar Capítulos")
        self.dlStatusLabel.setText("Erro ao buscar.")
        QMessageBox.critical(self.w, "Erro", f"Erro ao buscar capítulos:\n{err}")

    def start_download(self):
        selected = [item.data(Qt.UserRole) for item in self.w.dlChapterList.selectedItems()]
        if not selected:
            QMessageBox.warning(self.w, "Aviso", "Selecione pelo menos um capítulo para baixar.")
            return
            
        out_dir = self.w.dlDirField.text().strip()
        if not out_dir:
            QMessageBox.warning(self.w, "Aviso", "Por favor, selecione uma pasta de destino.")
            return

        if self.dlAutoProcessCheckbox.isChecked():
            from gui.controller import confirm_active_watermarks, set_watermark_confirmed_for_auto_process
            if not confirm_active_watermarks(self.w, action_description="Deseja baixar e processar?"):
                return
            set_watermark_confirmed_for_auto_process(True)
        else:
            from gui.controller import set_watermark_confirmed_for_auto_process
            set_watermark_confirmed_for_auto_process(False)

        url = self.w.dlUrlField.text().strip()
        if getattr(self, "_fetched_series_title", None):
            series_name = self._fetched_series_title
        else:
            clean_url = url.split('?')[0].strip('/')
            parts = [p for p in clean_url.split('/') if p]
            
            if "chapter" in parts:
                idx = parts.index("chapter")
                series_name = parts[idx - 1] if idx > 0 else parts[-1]
            elif parts and parts[-1] in ('list', 'viewer') and len(parts) > 1:
                series_name = parts[-2]
            else:
                series_name = parts[-1] if parts else "Download"
            
        import re
        # Remove sufixos hexadecimais como -7b57f74d
        series_name = re.sub(r'-[a-f0-9]{8,12}$', '', series_name)
        # Troca hífens e underscores por espaços
        series_name = series_name.replace('-', ' ').replace('_', ' ')
        # Coloca as primeiras letras maiúsculas
        series_name = series_name.title()
        series_name = re.sub(r'[\\/:*?"<>|]', '_', series_name)

        self.w.dlDownloadButton.setEnabled(False)
        self.w.dlDownloadButton.setText("Baixando...")
        
        self.dlProgressBar.setVisible(True)
        self.dlStatusLabel.setVisible(True)
        self.dlProgressBar.setMaximum(len(selected))
        self.dlProgressBar.setValue(0)
        self.dlStatusLabel.setText("Iniciando download...")

        # Capturar credenciais de login caso existam
        email = self.w.loginEmailInput.text().strip()
        password = self.w.loginPassInput.text().strip()
        credentials = (email, password) if (email and password) else None

        self.download_thread = DownloadThread(selected, out_dir, series_name, url, credentials=credentials)
        self.download_thread.progress.connect(self.on_dl_progress)
        self.download_thread.log.connect(self.on_dl_log)
        self.download_thread.success.connect(self.on_dl_success)
        self.download_thread.error.connect(self.on_dl_error)
        self.download_thread.start()

    def on_dl_progress(self, current, total):
        self.dlProgressBar.setValue(current)

    def on_dl_log(self, msg):
        self.dlStatusLabel.setText(msg)

    def on_dl_success(self, final_path):
        self.w.dlDownloadButton.setEnabled(True)
        self.w.dlDownloadButton.setText("Baixar Capítulos Selecionados")
        self.dlStatusLabel.setText("Download concluído!")
        
        if self.dlAutoProcessCheckbox.isChecked():
            self.w.inputField.setText(final_path)
            # Make sure parallel processing is enabled to process all downloaded chapters
            self.w.parallelProcessingCheckbox.setChecked(True)
            self.s.save("parallel_processing", True)
            
            self.w.mainTabWidget.setCurrentIndex(0) # Go to basic tab
            self.w.startProcessButton.click()
        else:
            from gui.controller import set_watermark_confirmed_for_auto_process
            set_watermark_confirmed_for_auto_process(False)
            QMessageBox.information(self.w, "Sucesso", "Todos os capítulos selecionados foram baixados com sucesso!")

    def on_dl_error(self, err):
        from gui.controller import set_watermark_confirmed_for_auto_process
        set_watermark_confirmed_for_auto_process(False)
        self.w.dlDownloadButton.setEnabled(True)
        self.w.dlDownloadButton.setText("Baixar Capítulos Selecionados")
        self.dlStatusLabel.setText("Erro no download.")
        QMessageBox.critical(self.w, "Erro", f"Erro durante o download:\n{err}")

def setup_downloader_tab(main_window, settings):
    # Store reference so it's not garbage collected
    main_window._downloader_controller = DownloaderController(main_window, settings)
    
    # Tab changed logic moved to controller.py
