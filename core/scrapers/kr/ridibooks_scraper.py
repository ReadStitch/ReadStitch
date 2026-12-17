import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse as urlparse
import urllib.request
from typing import Dict, List, Optional, Tuple

from ..base_scraper import BaseScraper

logger = logging.getLogger(__name__)


class RidibooksScraper(BaseScraper):
    """Scraper para o site Ridibooks (ridibooks.com)."""

    @property
    def name(self) -> str:
        return "Ridibooks"

    def __init__(self):
        super().__init__()
        self.base_url = "https://ridibooks.com"
        self.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Referer": "https://ridibooks.com/",
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        })
        self.credentials: Optional[Tuple[str, str]] = None
        self.series_title: str = ""
        self.preferred_group: str = "Disponíveis"
        self._cookie_header: str = ""
        self._login_attempted: bool = False

    @staticmethod
    def _extract_book_id(url: str) -> str:
        """Extrai o book_id numérico de qualquer URL do Ridibooks."""
        if not url:
            raise ValueError("URL vazia fornecida para o Ridibooks.")

        # Ex: https://ridibooks.com/books/3776003633/view ou /books/3776003633
        m = re.search(r"/books/(\d+)", url)
        if m:
            return m.group(1)

        # Ex: https://ridibooks.com/v2/Detail?id=3776003633
        parsed = urlparse.urlparse(url)
        qs = urlparse.parse_qs(parsed.query)
        for key in ("id", "b_id", "book_id"):
            if key in qs and qs[key] and qs[key][0].isdigit():
                return qs[key][0]

        raise ValueError(f"URL inválida do Ridibooks: book_id não encontrado em '{url}'.")

    def _get_credentials(self) -> Tuple[str, str]:
        email, password = "", ""
        if self.credentials:
            email, password = self.credentials
        if not email or not password:
            try:
                from core.services.settings_handler import SettingsHandler
                settings = SettingsHandler()
                email = email or settings.load("ridibooks_email", "") or ""
                password = password or settings.load("ridibooks_password", "") or ""
            except Exception:
                pass
        return email.strip(), password.strip()

    def _request_json(
        self,
        url: str,
        payload: Optional[dict] = None,
        extra_headers: Optional[dict] = None,
        timeout: int = 20,
    ) -> Tuple[int, dict]:
        headers = dict(self.headers)
        if self._cookie_header:
            headers["Cookie"] = self._cookie_header
        if extra_headers:
            headers.update(extra_headers)

        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")

        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="ignore")
            try:
                parsed = json.loads(raw) if raw else {}
            except Exception:
                parsed = {"message": raw[:300]}
            return e.code, parsed

    def _login_if_needed(self, progress_callback=None) -> bool:
        """Realiza login via navegador UC caso credenciais estejam configuradas."""
        if self._cookie_header:
            return True
        if self._login_attempted:
            return False

        email, password = self._get_credentials()
        if not email or not password:
            return False

        self._login_attempted = True
        try:
            from core.utils.uc_manager import get_uc_driver
            from selenium.webdriver.common.by import By
            from selenium.webdriver.support.ui import WebDriverWait
            from selenium.webdriver.support import expected_conditions as EC

            if progress_callback:
                progress_callback("Autenticando no Ridibooks...")

            profile_dir = os.path.abspath(
                os.path.join(os.path.dirname(__file__), "..", "..", "..", "ridibooks_profile_uc")
            )
            driver = get_uc_driver(profile_dir=profile_dir)

            # Verifica se já há sessão ativa no perfil persistente
            driver.get("https://ridibooks.com/")
            time.sleep(2.0)

            def _extract_cookies(drv) -> str:
                cookies = drv.get_cookies()
                pairs = [f"{c['name']}={c['value']}" for c in cookies if c.get("name")]
                return "; ".join(pairs)

            def _has_auth_cookie(drv) -> bool:
                names = {c.get("name", "") for c in drv.get_cookies()}
                return bool(names & {"ridi-at", "ridi-rt", "PHPSESSID"}) and (
                    "ridi-at" in names or "ridi-rt" in names
                )

            if not _has_auth_cookie(driver):
                driver.get("https://ridibooks.com/account/login")
                try:
                    user_input = WebDriverWait(driver, 15).until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, 'input[name="username"]'))
                    )
                    pass_input = driver.find_element(By.CSS_SELECTOR, 'input[name="password"]')

                    user_input.clear()
                    user_input.send_keys(email)
                    pass_input.clear()
                    pass_input.send_keys(password)

                    submit_btn = driver.find_element(By.CSS_SELECTOR, 'button[type="submit"]')
                    submit_btn.click()

                    # Aguarda redirecionamento pós-login (ou resolução de captcha manual)
                    start = time.time()
                    while time.time() - start < 45:
                        if _has_auth_cookie(driver) or "/account/login" not in driver.current_url:
                            break
                        time.sleep(1.0)
                except Exception as e:
                    logger.warning(f"[{self.name}] Erro ao preencher formulário de login: {e}")

            if _has_auth_cookie(driver):
                self._cookie_header = _extract_cookies(driver)
                logger.info(f"[{self.name}] Sessão autenticada com sucesso.")
                if progress_callback:
                    progress_callback("Login no Ridibooks concluído!")
                return True

            logger.warning(f"[{self.name}] Não foi possível confirmar o login no Ridibooks.")
            return False
        except Exception as e:
            logger.warning(f"[{self.name}] Falha ao autenticar no Ridibooks: {e}")
            return False

    def _fetch_book_meta(self, book_id: str) -> dict:
        status, data = self._request_json(f"https://book-api.ridibooks.com/books/{book_id}")
        if status == 200 and isinstance(data, dict):
            series_title = (
                data.get("series", {}).get("property", {}).get("title")
                or data.get("title", {}).get("main")
                or ""
            )
            if series_title:
                self.series_title = series_title.strip()
            return data
        return {}

    def _fetch_all_episodes(self, book_id: str, progress_callback=None) -> List[dict]:
        episodes: List[dict] = []
        offset = 0
        limit = 100
        total_count: Optional[int] = None

        while True:
            api_url = (
                f"https://api.ridibooks.com/v2/books/{book_id}/episodes"
                f"?order_type=buy&sort=asc&offset={offset}&limit={limit}"
            )
            status, body = self._request_json(api_url)
            if status != 200 or not body.get("success"):
                break

            data = body.get("data") or {}
            items = data.get("items") or []
            if total_count is None:
                total_count = data.get("totalCount")

            if not items:
                break

            episodes.extend(items)
            if progress_callback and total_count:
                progress_callback(f"Carregando capítulos ({len(episodes)}/{total_count})...")

            offset += len(items)
            if total_count is not None and offset >= total_count:
                break
            if len(items) < limit:
                break

        return episodes

    @staticmethod
    def _format_episode_url(ep_id: str, volume) -> str:
        if volume is not None and str(volume).strip() != "":
            return f"https://ridibooks.com/books/{ep_id}/view?chapter={volume}"
        return f"https://ridibooks.com/books/{ep_id}/view"

    def get_chapter_groups(self, series_url: str, progress_callback=None) -> Dict[str, List[str]]:
        if not series_url.startswith("http"):
            series_url = "https://" + series_url

        book_id = self._extract_book_id(series_url)
        logger.info(f"[{self.name}] Buscando capítulos para book_id={book_id} ({series_url})")

        # Se o usuário configurou credenciais, autentica para refletir capítulos comprados/alugados
        email, password = self._get_credentials()
        if email and password:
            self._login_if_needed(progress_callback=progress_callback)

        if progress_callback:
            progress_callback("Obtendo informações da obra no Ridibooks...")

        meta = self._fetch_book_meta(book_id)
        series_id = (meta.get("series") or {}).get("id") or book_id

        episodes = self._fetch_all_episodes(series_id, progress_callback=progress_callback)
        if not episodes and series_id != book_id:
            episodes = self._fetch_all_episodes(book_id, progress_callback=progress_callback)

        if not episodes:
            # Livro único / sem lista de episódios — retorna o próprio book_id
            vol = (meta.get("series") or {}).get("volume") or 1
            single_url = self._format_episode_url(book_id, vol)
            logger.info(f"[{self.name}] Nenhum episódio de série encontrado; retornando livro único: {single_url}")
            return {"Padrão": [single_url]}

        all_urls: List[str] = []
        available_urls: List[str] = []

        for idx, ep in enumerate(episodes, start=1):
            ep_id = str(ep.get("id") or "")
            if not ep_id:
                continue
            vol = ep.get("volume")
            if vol is None:
                vol = idx
            ep_url = self._format_episode_url(ep_id, vol)
            all_urls.append(ep_url)
            if ep.get("canView", False):
                available_urls.append(ep_url)

        logger.info(
            f"[{self.name}] Encontrados {len(all_urls)} capítulos ({len(available_urls)} disponíveis)."
        )

        if available_urls and len(available_urls) < len(all_urls):
            self.preferred_group = "Disponíveis"
            return {
                "Disponíveis": available_urls,
                "Todos": all_urls,
            }

        self.preferred_group = "Padrão"
        return {"Padrão": all_urls}

    def get_chapters(self, series_url: str, progress_callback=None) -> List[str]:
        groups = self.get_chapter_groups(series_url, progress_callback=progress_callback)
        if "Todos" in groups:
            return groups["Todos"]
        return next(iter(groups.values()), [])

    def get_chapter_images(self, chapter_url: str) -> List[str]:
        book_id = self._extract_book_id(chapter_url)
        logger.info(f"[{self.name}] Buscando imagens do capítulo book_id={book_id}")

        generate_url = "https://ridibooks.com/api/web-viewer/generate"
        extra_headers = {
            "Origin": "https://ridibooks.com",
            "Referer": f"https://ridibooks.com/books/{book_id}/view",
        }

        status, body = self._request_json(
            generate_url,
            payload={"book_id": book_id},
            extra_headers=extra_headers,
        )

        # Se falhou por falta de autenticação e há credenciais configuradas, tenta login e refaz
        if (status in (401, 403) or not body.get("success")) and not self._cookie_header:
            if self._login_if_needed():
                status, body = self._request_json(
                    generate_url,
                    payload={"book_id": book_id},
                    extra_headers=extra_headers,
                )

        if status != 200 or not body.get("success"):
            err_msg = body.get("message") or f"HTTP {status}"
            err_code = (body.get("error") or {}).get("code", "")
            if status in (401, 403) or err_code == "INVALID_ACCESS":
                raise Exception(
                    f"Capítulo bloqueado no Ridibooks (book_id={book_id}). "
                    f"Verifique se o capítulo é gratuito ou faça login com uma conta que tenha acesso."
                )
            raise Exception(f"Falha ao obter páginas do Ridibooks ({err_msg}).")

        data = body.get("data") or {}
        pages = data.get("pages") or []
        images = [p["src"] for p in pages if isinstance(p, dict) and p.get("src")]

        logger.info(f"[{self.name}] Encontradas {len(images)} imagens para book_id={book_id}")
        return images
