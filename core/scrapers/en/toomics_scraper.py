import os
import re
import time
import logging
from typing import List, Dict, Optional
from ..base_scraper import BaseScraper
from core.utils.uc_manager import get_uc_driver

logger = logging.getLogger(__name__)

class ToomicsScraper(BaseScraper):
    def __init__(self):
        super().__init__()
        self.base_url = "https://toomics.com"
        self.headers['Referer'] = 'https://toomics.com/'
        self.credentials = None
        self.series_title = ""
        self.preferred_group = "Gratuitos"
        self._logged_in = False

    @property
    def name(self) -> str:
        return "Toomics"

    def _extract_lang(self, url: str) -> str:
        m = re.search(r'toomics\.com/([a-z]{2}(?:-[a-z]{2})?)/', url, re.IGNORECASE)
        return m.group(1) if m else "en"

    def _handle_age_verification(self, driver, target_url: str):
        try:
            if 'age_verification' in driver.current_url.lower():
                logger.info(f"[{self.name}] Tela de verificação de idade detectada. Aplicando bypass...")
                driver.execute_script(f"if (typeof Base !== 'undefined' && Base.setDisplay) {{ Base.setDisplay('A', '{target_url}'); }}")
                time.sleep(2.5)
            else:
                # Tratar modal in-page de verificação se estiver visível
                driver.execute_script('''
                    const yesBtn = Array.from(document.querySelectorAll('.modal a, .modal button, .popup a, .popup button'))
                        .find(el => el.innerText && el.innerText.trim().toLowerCase() === 'yes' && el.offsetParent !== null);
                    if (yesBtn) {
                        yesBtn.click();
                    }
                ''')
        except Exception as e:
            logger.warning(f"[{self.name}] Erro ao tentar bypass de verificação de idade: {e}")

    def _login_if_needed(self, driver, lang: str = "en"):
        if self._logged_in:
            return

        email, password = ("", "")
        if self.credentials:
            email, password = self.credentials
        if not email or not password:
            try:
                from core.services.settings_handler import SettingsHandler
                settings = SettingsHandler()
                email = email or settings.load("toomics_email", "") or ""
                password = password or settings.load("toomics_password", "") or ""
            except Exception:
                pass
        if not email or not password:
            return

        # Verificar se já possui cookies de autenticação válidos
        try:
            cookies = driver.get_cookies()
            if any(c['name'] == 'access_token' for c in cookies):
                self._logged_in = True
                logger.info(f"[{self.name}] Sessão autenticada ativa detectada nos cookies.")
                return
        except Exception:
            pass

        try:
            login_url = f"{self.base_url}/{lang}/index/login"
            logger.info(f"[{self.name}] Tentando realizar login em {login_url}...")
            driver.get(login_url)
            time.sleep(2.5)
            self._handle_age_verification(driver, login_url)

            # Preencher campos de login e disparar eventos DOM reais
            driver.execute_script('''
                const emailInput = document.querySelector('#user_id, input[name="user_id"]');
                const passInput = document.querySelector('#user_pw, input[name="user_pw"]');
                if (emailInput && passInput) {
                    emailInput.value = arguments[0];
                    emailInput.dispatchEvent(new Event('input', { bubbles: true }));
                    emailInput.dispatchEvent(new Event('change', { bubbles: true }));

                    passInput.value = arguments[1];
                    passInput.dispatchEvent(new Event('input', { bubbles: true }));
                    passInput.dispatchEvent(new Event('change', { bubbles: true }));
                }

                const submitBtn = document.querySelector('#login_frm button[type="submit"], button[type="submit"], .btn-login');
                if (submitBtn) {
                    submitBtn.click();
                } else {
                    const form = emailInput ? emailInput.closest('form') : null;
                    if (form) form.submit();
                }
            ''', email, password)
            # Aguarda o redirecionamento pós-login finalizar (evita race condition com driver.get seguinte)
            start_wait = time.time()
            while time.time() - start_wait < 10.0:
                cookies = driver.get_cookies()
                has_token = any(c['name'] == 'access_token' for c in cookies)
                current_url = (driver.current_url or '').lower()
                if '/index/login' not in current_url:
                    break
                if has_token and time.time() - start_wait >= 3.0:
                    break
                time.sleep(0.5)

            # Verificar se o login foi bem sucedido
            cookies = driver.get_cookies()
            has_token = any(c['name'] == 'access_token' for c in cookies)
            current_url = (driver.current_url or '').lower()

            if has_token or '/index/login' not in current_url:
                self._logged_in = True
                logger.info(f"[{self.name}] Login realizado com sucesso!")
            else:
                logger.warning(f"[{self.name}] Falha no login: credenciais rejeitadas ou página permaneceu no login.")
        except Exception as e:
            logger.warning(f"[{self.name}] Falha durante o processo de login: {e}")

    def _has_credentials(self) -> bool:
        email, password = ("", "")
        if self.credentials:
            email, password = self.credentials
        if not email or not password:
            try:
                from core.services.settings_handler import SettingsHandler
                settings = SettingsHandler()
                email = email or settings.load("toomics_email", "") or ""
                password = password or settings.load("toomics_password", "") or ""
            except Exception:
                pass
        return bool((email or "").strip() and (password or "").strip())

    def _fetch_episodes_http(self, series_url: str, lang: str):
        """Tenta listar os capítulos direto via HTTP (muito mais rápido que abrir o Chrome)."""
        try:
            import requests
            from bs4 import BeautifulSoup

            session = requests.Session()
            session.headers.update({
                "User-Agent": self.headers.get(
                    "User-Agent",
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                ),
                "Accept-Language": "en-US,en;q=0.9",
            })
            session.cookies.set("content_display", "A", domain="toomics.com")

            resp = session.get(series_url, timeout=25)
            if resp.status_code != 200:
                return None

            # Se redirecionou para verificação de idade, envia POST set_display=A e refaz
            if "age_verification" in (resp.url or "").lower():
                session.post(
                    f"{self.base_url}/{lang}/index/set_display",
                    data={"display": "A", "return_url": series_url},
                    headers={"Referer": resp.url, "X-Requested-With": "XMLHttpRequest"},
                    timeout=15,
                )
                resp = session.get(series_url, timeout=25)
                if resp.status_code != 200:
                    return None

            soup = BeautifulSoup(resp.text, "html.parser")
            items = soup.select("ol.list-ep li")
            if not items:
                return None

            # Captura título da série
            og = soup.select_one('meta[property="og:title"]')
            title = (og.get("content") if og else "") or (soup.title.string if soup.title else "") or ""
            title = title.replace("Toomics -", "").replace("- Toomics", "").strip()
            if title:
                self.series_title = title

            raw_episodes = []
            for li in items:
                link = li.select_one("a.js-episode-link") or li.select_one("a")
                num_el = li.select_one(".cell-num")
                onclick = (link.get("onclick") or "") if link else ""
                href = (link.get("href") or "") if link else ""
                is_lock = bool(li.select_one(".lock, .sp-lock, .coin-type5, em.cointype05")) or ("popupForStat" in onclick)
                raw_episodes.append({
                    "num": num_el.get_text(strip=True) if num_el else "",
                    "isLock": is_lock,
                    "onclick": onclick,
                    "href": href,
                })
            return raw_episodes
        except Exception as e:
            logger.debug(f"[{self.name}] Listagem HTTP rápida falhou, usando fallback Chrome: {e}")
            return None

    def get_chapter_groups(self, series_url: str) -> Dict[str, List[str]]:
        # Caso seja uma URL direta de capítulo/episódio
        if "/webtoon/detail/" in series_url:
            return {"Padrão": [series_url]}

        lang = self._extract_lang(series_url)

        # Via rápida: tenta listar episódios por HTTP puro (~1-3s, sem abrir Chrome)
        raw_episodes = self._fetch_episodes_http(series_url, lang)

        if not raw_episodes:
            driver = get_uc_driver()
            self._login_if_needed(driver, lang)

            logger.info(f"[{self.name}] Carregando página da série: {series_url}")
            toon_match = re.search(r'/toon/(\d+)', series_url)
            toon_id = toon_match.group(1) if toon_match else ""

            def _load_and_wait_episodes():
                driver.get(series_url)
                deadline = time.time() + 12.0
                while time.time() < deadline:
                    curr = (driver.current_url or '').lower()
                    if 'age_verification' in curr:
                        self._handle_age_verification(driver, series_url)
                        time.sleep(1.5)
                        continue
                    count = driver.execute_script("return document.querySelectorAll('ol.list-ep li').length;") or 0
                    if count > 0:
                        return count
                    time.sleep(0.5)
                self._handle_age_verification(driver, series_url)
                time.sleep(1.5)
                return driver.execute_script("return document.querySelectorAll('ol.list-ep li').length;") or 0

            ep_count = _load_and_wait_episodes()
            if ep_count == 0 or (toon_id and toon_id not in (driver.current_url or '')):
                logger.info(f"[{self.name}] Recarregando página da série (URL atual: {driver.current_url})...")
                _load_and_wait_episodes()

            # Captura o título da série
            try:
                page_info = driver.execute_script('''
                    const ogTitle = document.querySelector('meta[property="og:title"]')?.getAttribute('content') || '';
                    const h1 = document.querySelector('h1, h2.title, .ep-header h2, .ep-header .title')?.innerText || '';
                    return { ogTitle: ogTitle, h1: h1, title: document.title };
                ''')
                title = page_info.get('ogTitle') or page_info.get('h1') or page_info.get('title') or ''
                title = title.replace('Toomics -', '').replace('- Toomics', '').strip()
                if title:
                    self.series_title = title
                    logger.info(f"[{self.name}] Título identificado: {self.series_title}")
            except Exception as e:
                logger.debug(f"[{self.name}] Não foi possível obter título: {e}")

            # Extração dos episódios
            raw_episodes = driver.execute_script('''
                const items = Array.from(document.querySelectorAll('ol.list-ep li'));
                return items.map(li => {
                    const link = li.querySelector('a.js-episode-link') || li.querySelector('a');
                    const num = li.querySelector('.cell-num')?.innerText?.trim() || '';
                    const onclick = link ? (link.getAttribute('onclick') || '') : '';
                    const href = link ? (link.getAttribute('href') || '') : '';
                    const isLock = !!li.querySelector('.lock, .sp-lock, .coin-type5, em.cointype05') || onclick.includes('popupForStat');
                    return {
                        num: num,
                        isLock: isLock,
                        onclick: onclick,
                        href: href
                    };
                });
            ''')

        if not raw_episodes:
            raise Exception("Nenhum episódio encontrado na página do Toomics.")

        all_chapters = []
        free_chapters = []

        for ep in raw_episodes:
            onclick = ep.get('onclick', '')
            href = ep.get('href', '')
            ep_path = None

            # Extrai o caminho relativo ou absoluto para o detalhe
            match = re.search(r"(['\"])(/[^'\"]*webtoon/detail/[^'\"]+)\1", onclick)
            if match:
                ep_path = match.group(2)
            elif href and '/webtoon/detail/' in href:
                ep_path = href

            if ep_path:
                full_url = f"{self.base_url}{ep_path}" if ep_path.startswith('/') else ep_path
                all_chapters.append(full_url)
                if not ep.get('isLock', False):
                    free_chapters.append(full_url)

        def extract_num(url_str):
            m = re.search(r'/ep/(\d+(?:\.\d+)?)/', url_str)
            return float(m.group(1)) if m else 999999.0

        all_chapters.sort(key=extract_num)
        free_chapters.sort(key=extract_num)

        # Se houver capítulos bloqueados, prioriza "Todos" se o usuário tem login/credenciais
        if free_chapters and len(free_chapters) < len(all_chapters):
            if self._logged_in or self._has_credentials():
                self.preferred_group = "Todos"
                return {
                    "Todos": all_chapters,
                    "Gratuitos": free_chapters
                }
            else:
                self.preferred_group = "Gratuitos"
                return {
                    "Gratuitos": free_chapters,
                    "Todos (VIP)": all_chapters
                }

        self.preferred_group = "Padrão"
        return {"Padrão": all_chapters}

    def get_chapters(self, series_url: str) -> List[str]:
        groups = self.get_chapter_groups(series_url)
        if self.preferred_group in groups:
            return groups[self.preferred_group]
        first_key = list(groups.keys())[0]
        return groups[first_key]

    def get_chapter_images(self, chapter_url: str) -> List[str]:
        lang = self._extract_lang(chapter_url)
        driver = get_uc_driver()

        self._login_if_needed(driver, lang)

        logger.info(f"[{self.name}] Carregando capítulo: {chapter_url}")
        driver.get(chapter_url)
        time.sleep(2.5)

        self._handle_age_verification(driver, chapter_url)

        # Verificar se o servidor do Toomics retornou erro Cloudflare 5xx (ex.: 522/524)
        cf_err = driver.execute_script('''
            const t = (document.title || '') + ' ' + ((document.body && document.body.innerText) || '').slice(0, 400);
            const m = t.match(/Error code (5\\d\\d)/i);
            return m ? m[1] : '';
        ''')
        if cf_err:
            raise Exception(f"O servidor do Toomics está fora do ar/lento no momento (Cloudflare Error {cf_err}). Tente novamente em alguns minutos.")

        # Verificar se redirecionou para tela de login ou popup de registro
        current_url = driver.current_url.lower()
        if 'popup_type/register' in current_url or '/index/login' in current_url:
            raise Exception("Capítulo VIP bloqueado. É necessário estar logado com uma conta VIP do Toomics para acessar.")

        # Aguardar carregamento completo da página e estabilização das imagens no DOM
        prev_count = -1
        stable_ticks = 0
        for _ in range(30):  # até ~15s
            state = driver.execute_script('''
                const viewerImgs = document.querySelectorAll('#viewer-img img');
                const imgs = viewerImgs.length > 0
                    ? viewerImgs
                    : document.querySelectorAll('#viewer img, .viewer-img img, .viewer-body img, .viewer img, #contents img');
                const validCount = Array.from(imgs).filter(
                    img => img.getAttribute('data-src')
                        || img.getAttribute('data-original')
                        || (img.src && !img.src.startsWith('data:'))
                ).length;
                const hasLast = !!document.querySelector('#viewer-img img.last_image');
                return {
                    url: window.location.href.toLowerCase(),
                    readyState: document.readyState,
                    total: imgs.length,
                    validCount: validCount,
                    hasLast: hasLast
                };
            ''')
            cur_url = state.get('url', '')
            if 'popup_type/register' in cur_url or '/index/login' in cur_url:
                raise Exception("Capítulo VIP bloqueado. É necessário estar logado com uma conta VIP do Toomics para acessar.")
            if 'age_verification' in cur_url:
                time.sleep(0.5)
                continue

            valid_count = state.get('validCount', 0)
            ready = state.get('readyState') == 'complete'

            if ready and valid_count > 0:
                if state.get('hasLast') and valid_count == state.get('total'):
                    break
                if valid_count == prev_count:
                    stable_ticks += 1
                    if stable_ticks >= 2:
                        break
                else:
                    stable_ticks = 0
                prev_count = valid_count

            time.sleep(0.5)

        # Sincronizar User-Agent e Referer do capítulo para o download das imagens
        try:
            ua = driver.execute_script("return navigator.userAgent;")
            if ua:
                self.headers['User-Agent'] = ua
        except Exception:
            pass
        self.headers['Referer'] = chapter_url

        # Extrair links de imagens priorizando #viewer-img (contém apenas as fatias do capítulo)
        extract_result = driver.execute_script('''
            const viewerContainerImgs = Array.from(document.querySelectorAll('#viewer-img img'));
            const fromPrimary = viewerContainerImgs.length > 0;
            const elements = fromPrimary
                ? viewerContainerImgs
                : Array.from(document.querySelectorAll('#viewer img, .viewer-img img, .viewer-body img, .viewer img, #contents img'));

            const urls = elements.map(img => {
                const raw = img.getAttribute('data-src')
                    || img.getAttribute('data-original')
                    || (img.src && !img.src.startsWith('data:') ? img.src : null);
                return raw ? raw.trim() : null;
            });

            return { fromPrimary: fromPrimary, totalElements: elements.length, urls: urls };
        ''')

        from_primary = extract_result.get('fromPrimary', False)
        total_elements = extract_result.get('totalElements', 0)
        raw_urls = extract_result.get('urls', [])

        filtered = []
        seen = set()
        for img in raw_urls:
            if not isinstance(img, str) or not img:
                continue
            if img.startswith('//'):
                img = 'https:' + img
            elif img.startswith('/'):
                img = f"{self.base_url}{img}"
            if not img.startswith('http'):
                continue

            img_lower = img.lower()
            # Quando extraído de #viewer-img, não aplicar blacklist genérica de substrings
            # ('btn', 'icon', 'logo', etc.), pois o token Base64url de /toon-g/<token>
            # pode conter essas sequências aleatoriamente e causar falsos positivos.
            if from_primary:
                if '/assets/' in img_lower:
                    continue
            else:
                if '/assets/' in img_lower or 'thumb-g' in img_lower:
                    continue
                if '/toon-g/' not in img_lower:
                    if any(ign in img_lower for ign in ['logo', 'banner', 'icon', 'arrow', 'btn', 'thumb']):
                        continue
                if 'toon-g' not in img_lower and 'toomics' not in img_lower:
                    continue

            if img not in seen:
                seen.add(img)
                filtered.append(img)

        if not filtered:
            # Fallback para qualquer URL http encontrada se o filtro foi rigoroso demais
            for img in raw_urls:
                if isinstance(img, str) and img.startswith('http') and img not in seen:
                    seen.add(img)
                    filtered.append(img)

        if not filtered:
            raise Exception("Nenhuma imagem encontrada no capítulo do Toomics.")

        if from_primary and len(filtered) < total_elements:
            logger.warning(
                f"[{self.name}] Aviso: {total_elements} tags <img> em #viewer-img, mas apenas {len(filtered)} URLs válidas extraídas."
            )

        logger.info(f"[{self.name}] {len(filtered)} imagens encontradas.")
        return filtered
